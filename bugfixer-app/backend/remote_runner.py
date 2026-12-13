# backend/remote_runner.py
"""Clone -> verify -> push -> PR on a host with no shell and no gh CLI (e.g. Render).

- The customer's GitHub token is used only in memory for one run. It is handed to git
  through a GIT_ASKPASS helper via the git subprocess environment (never in argv, the
  remote URL or .git/config) and to the GitHub REST API as a Bearer header.
- The customer's check command and dependency install run with a whitelisted environment,
  so the token and server secrets (XAI_API_KEY, BUGFIXER_ADMIN_TOKEN, ...) are not visible to them.
- All text that leaves this module (reasons, test output) is passed through redact().
- The temp clone is always deleted.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from pr_runner import PRResult, _tail, gated_verify_patch

CLONE_TIMEOUT = int(os.getenv("BUGFIXER_CLONE_TIMEOUT", "180"))
PUSH_TIMEOUT = int(os.getenv("BUGFIXER_PUSH_TIMEOUT", "120"))
INSTALL_TIMEOUT = int(os.getenv("BUGFIXER_INSTALL_TIMEOUT", "300"))

REPO_URL_RE = re.compile(
    r"^(?:https?://(?:www\.)?github\.com/|git@github\.com:|(?:www\.)?github\.com/)"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:[/#?].*)?$",
    re.I,
)
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,255}$")
SECRET_RE = re.compile(r"\b(?:github_pat_[A-Za-z0-9_]{10,}|gh[pousr]_[A-Za-z0-9]{20,})")
URL_CRED_RE = re.compile(r"(https?://)[^/@\s]+@")
SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "SYSTEMROOT")
ASKPASS = '#!/bin/sh\ncase "$1" in\n  Username*) echo "x-access-token" ;;\n  *) echo "$BUGFIXER_GIT_TOKEN" ;;\nesac\n'


@dataclass
class RemoteResult:
    status: str  # pr_ready | verified | failed
    reason: str
    test_result: str = ""
    pr_url: str = ""
    commit: str = ""


# ---------------------------------------------------------------- helpers


def git_base() -> str:
    return os.getenv("BUGFIXER_GIT_BASE", "https://github.com").rstrip("/")


def api_base() -> str:
    return os.getenv("GITHUB_API_URL", "https://api.github.com").rstrip("/")


def push_enabled() -> bool:
    """Push + PR is on by default for the remote path; BUGFIXER_ALLOW_PUSH=0 turns it off."""
    return os.getenv("BUGFIXER_ALLOW_PUSH", "1").strip().lower() not in ("0", "false", "no", "off")


def normalize_repo(repo: str) -> str:
    """Accept owner/name or a GitHub URL (https, ssh, .git, /tree/...) and return owner/name."""
    r = (repo or "").strip()
    m = REPO_URL_RE.match(r)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    return r[:-4] if r.endswith(".git") else r


def valid_token(token: str) -> bool:
    return bool(TOKEN_RE.match(token or ""))


def redact(text: str, *secrets: str) -> str:
    text = text or ""
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    text = SECRET_RE.sub("***", text)
    return URL_CRED_RE.sub(r"\1***@", text)


def safe_env(home: str) -> dict:
    """Minimal environment for git and customer code: no tokens, no server secrets."""
    env = {k: os.environ[k] for k in SAFE_ENV_KEYS if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = home
    return env


def git_env(token: str, tmp: str) -> dict:
    askpass = os.path.join(tmp, "askpass.sh")
    Path(askpass).write_text(ASKPASS)
    os.chmod(askpass, stat.S_IRWXU)
    env = safe_env(tmp)
    env.update({
        "GIT_ASKPASS": askpass,
        "BUGFIXER_GIT_TOKEN": token,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    return env


def classify_git_error(stage: str, stderr: str) -> str:
    s = (stderr or "").lower()
    if stage == "clone" and "remote branch" in s and "not found" in s:
        return "clone_failed:branch_not_found"
    if "write access" in s or "permission to" in s or "403" in s:
        return f"{stage}_failed:no_write_access" if stage == "push" else f"{stage}_failed:forbidden"
    if "authentication failed" in s or "invalid username or" in s or "could not read username" in s or "401" in s:
        return f"{stage}_failed:auth"
    if "protected branch" in s:
        return f"{stage}_failed:protected_branch"
    if "not found" in s or "does not appear to be a git repository" in s or "does not exist" in s:
        return f"{stage}_failed:repo_not_found_or_no_access"
    if "could not resolve host" in s or "unable to access" in s:
        return f"{stage}_failed:network"
    return f"{stage}_failed"


def _git(args: list[str], env: dict, cwd: str | None = None, timeout: int = 120):
    return subprocess.run(
        ["git", "-c", "credential.helper=", *args],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout,
    )


def clone_repo(repo: str, branch: str, dest: str, env: dict) -> tuple[bool, str, str]:
    url = f"{git_base()}/{repo}.git"
    try:
        r = _git(["clone", "--depth", "1", "--single-branch", "--no-tags", "--branch", branch, url, dest],
                 env, timeout=CLONE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, "clone_failed:timeout", ""
    if r.returncode != 0:
        return False, classify_git_error("clone", r.stderr), _tail(r.stderr, 1500)
    return True, "cloned", ""


def install_hook(tmp: str) -> Callable[[str], tuple[dict, str]]:
    """Best-effort: pip install -r requirements.txt into a per-run target dir, then build the check env."""

    def prepare(worktree: str) -> tuple[dict, str]:
        env = safe_env(tmp)
        bindir = os.path.dirname(sys.executable)
        env["PATH"] = bindir + os.pathsep + env["PATH"]
        req = Path(worktree) / "requirements.txt"
        if not req.is_file():
            return env, "deps: no requirements.txt"
        target = os.path.join(tmp, "site")
        try:
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check",
                 "--no-input", "--target", target, "-r", str(req)],
                cwd=worktree, env=env, capture_output=True, text=True, timeout=INSTALL_TIMEOUT,
            )
            note = "deps: installed requirements.txt" if r.returncode == 0 else \
                "deps: install_failed (continuing)\n" + _tail(r.stderr, 1200)
        except subprocess.TimeoutExpired:
            note = f"deps: install_timeout after {INSTALL_TIMEOUT}s (continuing)"
        if os.path.isdir(target):
            env["PYTHONPATH"] = target
            env["PATH"] = os.path.join(target, "bin") + os.pathsep + env["PATH"]
        return env, note

    return prepare


# ---------------------------------------------------------------- GitHub REST


def _client(token: str) -> httpx.Client:
    return httpx.Client(
        base_url=api_base(),
        timeout=30.0,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bugfixer",
        },
    )


def open_or_update_pr_api(repo: str, base: str, fix_branch: str, token: str, title: str, body: str) -> PRResult:
    owner = repo.split("/")[0]
    try:
        with _client(token) as c:
            r = c.get(f"/repos/{repo}/pulls", params={"head": f"{owner}:{fix_branch}", "state": "open", "per_page": 10})
            if r.status_code != 200:
                return PRResult("failed", f"pr_lookup_failed:http_{r.status_code}", "", fix_branch)
            prs = [p for p in r.json() if (p.get("head") or {}).get("ref") == fix_branch]
            if prs:
                pr = prs[0]
                u = c.patch(f"/repos/{repo}/pulls/{pr['number']}", json={"body": body})
                reason = "existing_pr_updated" if u.status_code == 200 else f"existing_pr_found_body_update_failed:http_{u.status_code}"
                return PRResult("updated", reason, pr.get("html_url", ""), fix_branch)
            cr = c.post(f"/repos/{repo}/pulls", json={
                "title": title, "head": fix_branch, "base": base, "body": body, "maintainer_can_modify": True,
            })
            if cr.status_code == 201:
                return PRResult("created", "pr_created", cr.json().get("html_url", ""), fix_branch)
            return PRResult("failed", f"pr_create_failed:http_{cr.status_code}", "", fix_branch)
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return PRResult("failed", f"pr_api_error:{type(e).__name__}", "", fix_branch)


# ---------------------------------------------------------------- pipeline


def run_remote(
    repo: str,
    branch: str,
    patch_diff: str,
    fix_branch: str,
    token: str,
    check_command: str,
    title: str,
    make_body: Callable[[str], str],
    run_id: str = "remote",
    error_text: str = "",
) -> RemoteResult:
    """Shallow-clone repo@branch, run the verification gate, push fix_branch and open/update the PR."""
    tmp = tempfile.mkdtemp(prefix="bugfixer-run-")
    try:
        res = _run_remote(tmp, repo, branch, patch_diff, fix_branch, token, check_command, title, make_body,
                          run_id, error_text)
    except Exception as e:  # never leak a traceback with request data
        res = RemoteResult("failed", f"internal_error:{type(e).__name__}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    res.reason = redact(res.reason, token)
    res.test_result = redact(res.test_result, token)
    return res


def remote_head_sha(branch: str, env: dict, clone: str) -> str:
    """Current tip of branch on the remote ('' if it cannot be read). Used by the lease fence."""
    try:
        r = _git(["ls-remote", "origin", f"refs/heads/{branch}"], env, cwd=clone, timeout=60)
    except subprocess.TimeoutExpired:
        return ""
    parts = (r.stdout or "").split()
    return parts[0] if r.returncode == 0 and parts else ""


def _run_remote(tmp, repo, branch, patch_diff, fix_branch, token, check_command, title, make_body,
                run_id="remote", error_text="") -> RemoteResult:
    env = git_env(token, tmp)
    clone = os.path.join(tmp, "repo")
    ok, reason, detail = clone_repo(repo, branch, clone, env)
    if not ok:
        return RemoteResult("failed", reason, detail)

    gv = gated_verify_patch(
        clone, branch, patch_diff, fix_branch, check_command, before_check=install_hook(tmp),
        repo=repo, run_id=run_id, error_text=error_text,
        current_base_sha=lambda: remote_head_sha(branch, env, clone),
    )
    v = gv.verify
    if not v.ok:
        return RemoteResult("failed", v.reason, v.test_result)

    if not push_enabled():
        return RemoteResult("verified", "verified;pr_skipped:push_disabled", v.test_result, commit=v.commit)

    try:
        p = _git(["push", "--force", "origin", f"{v.commit}:refs/heads/{fix_branch}"], env, cwd=clone, timeout=PUSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return RemoteResult("failed", "push_failed:timeout", v.test_result, commit=v.commit)
    if p.returncode != 0:
        return RemoteResult("failed", classify_git_error("push", p.stderr),
                            v.test_result + "\n\npush output:\n" + _tail(p.stderr, 1500), commit=v.commit)

    pr = open_or_update_pr_api(repo, branch, fix_branch, token, title, make_body(v.test_result))
    if pr.status in ("created", "updated"):
        return RemoteResult("pr_ready", pr.reason, v.test_result, pr.pr_url, v.commit)
    return RemoteResult("failed", f"pushed:{fix_branch};{pr.reason}", v.test_result, pr.pr_url, v.commit)
