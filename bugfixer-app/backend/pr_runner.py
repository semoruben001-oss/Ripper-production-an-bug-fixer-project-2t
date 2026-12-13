# backend/pr_runner.py
"""Verification & GitHub PR runner.

- Applies a unified diff in a temporary git worktree cut from the target branch.
- Runs a configurable check command inside that worktree.
- Reuses one branch / PR per failure signature (branch = bugfixer/<hash(repo + signature)>)
  instead of opening duplicates.
- Local/self-hosted path: PR calls go through the gh CLI and are skipped cleanly when gh is
  missing or not logged in. The hosted path (clone + token + REST API) lives in remote_runner.py.
"""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

DEFAULT_CHECK = "python -m pytest -q"
CHECK_TIMEOUT = int(os.getenv("BUGFIXER_CHECK_TIMEOUT", "600"))


@dataclass
class VerifyResult:
    ok: bool
    reason: str
    test_result: str = ""
    check_command: str = ""
    fix_branch: str = ""
    commit: str = ""
    changed_files: list[str] = field(default_factory=list)


@dataclass
class PRResult:
    status: str  # created | updated | skipped | failed
    reason: str
    pr_url: str = ""
    branch: str = ""


def _run(cmd: list[str], cwd: str | None = None, timeout: int = 120, env: dict | None = None):
    return subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env
    )


# ---------------------------------------------------------------- signature


def normalize_error(text: str) -> str:
    text = (text or "").replace("\r\n", "\n")
    text = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", text)
    text = re.sub(
        r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b",
        "<ts>",
        text,
    )
    text = re.sub(r"/tmp/[A-Za-z0-9_.-]+", "/tmp/<tmp>", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def failure_signature(error_log: str, stack: str = "") -> str:
    """Stable hash of the failure details (prefers the stack trace)."""
    basis = normalize_error(stack) or normalize_error(error_log)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def fix_branch_name(repo: str, signature: str) -> str:
    digest = hashlib.sha256(f"{repo.strip().lower()}|{signature}".encode("utf-8")).hexdigest()[:12]
    return f"bugfixer/{digest}"


# ---------------------------------------------------------------- verification


def is_git_repo(path: str) -> bool:
    if not path or not Path(path).is_dir():
        return False
    r = _run(["git", "-C", path, "rev-parse", "--git-dir"])
    return r.returncode == 0


def _tail(text: str, n: int = 4000) -> str:
    text = text or ""
    return text if len(text) <= n else "...\n" + text[-n:]


def verify_patch(
    local_path: str,
    base_branch: str,
    patch_diff: str,
    fix_branch: str,
    check_command: str = "",
    before_check: Callable[[str], tuple[dict, str]] | None = None,
) -> VerifyResult:
    """Apply patch_diff on top of base_branch in a temp worktree and run the check command.

    before_check(worktree) may prepare dependencies and returns (env for the check, note).
    On success the change is committed on fix_branch inside local_path (local only, no push).
    """
    check_command = (check_command or os.getenv("BUGFIXER_CHECK_COMMAND") or DEFAULT_CHECK).strip()
    if not is_git_repo(local_path):
        return VerifyResult(False, "local_checkout_not_a_git_repo", check_command=check_command, fix_branch=fix_branch)
    if not patch_diff.strip():
        return VerifyResult(False, "empty_patch", check_command=check_command, fix_branch=fix_branch)

    base_ref = base_branch.strip() or "HEAD"
    if _run(["git", "-C", local_path, "rev-parse", "--verify", "--quiet", base_ref + "^{commit}"]).returncode != 0:
        remote_ref = f"origin/{base_ref}"
        if _run(["git", "-C", local_path, "rev-parse", "--verify", "--quiet", remote_ref + "^{commit}"]).returncode == 0:
            base_ref = remote_ref
        else:
            return VerifyResult(False, f"base_branch_not_found:{base_branch}", check_command=check_command, fix_branch=fix_branch)

    tmp_root = tempfile.mkdtemp(prefix="bugfixer-wt-")
    wt = os.path.join(tmp_root, "wt")
    try:
        # If this signature's fix branch already exists locally, build on it but reset to base.
        add = _run(["git", "-C", local_path, "worktree", "add", "--detach", wt, base_ref])
        if add.returncode != 0:
            return VerifyResult(False, "worktree_add_failed", _tail(add.stderr), check_command, fix_branch)

        patch_file = os.path.join(tmp_root, "fix.patch")
        Path(patch_file).write_text(patch_diff if patch_diff.endswith("\n") else patch_diff + "\n")

        chk = _run(["git", "-C", wt, "apply", "--check", "--whitespace=nowarn", patch_file])
        if chk.returncode != 0:
            return VerifyResult(False, "patch_does_not_apply", _tail(chk.stderr), check_command, fix_branch)
        ap = _run(["git", "-C", wt, "apply", "--whitespace=nowarn", patch_file])
        if ap.returncode != 0:
            return VerifyResult(False, "patch_apply_failed", _tail(ap.stderr), check_command, fix_branch)

        status = _run(["git", "-C", wt, "status", "--porcelain"])
        changed = [ln[3:] for ln in status.stdout.splitlines() if ln.strip()]
        if not changed:
            return VerifyResult(False, "patch_made_no_changes", "", check_command, fix_branch)

        check_env, note = (None, "")
        if before_check is not None:
            check_env, note = before_check(wt)
        try:
            ck = subprocess.run(
                check_command, cwd=wt, shell=True, capture_output=True, text=True, timeout=CHECK_TIMEOUT,
                env=check_env,
            )
            output = _tail((ck.stdout or "") + (ck.stderr or ""))
            passed = ck.returncode == 0
        except subprocess.TimeoutExpired:
            output, passed = f"check timed out after {CHECK_TIMEOUT}s", False
        test_result = ("passed" if passed else "failed") + f" ({check_command})\n" + (note + "\n" if note else "") + output
        if not passed:
            return VerifyResult(False, "check_failed", test_result, check_command, fix_branch, changed_files=changed)

        _run(["git", "-C", wt, "add", "-A"])
        commit = _run([
            "git", "-C", wt,
            "-c", "user.name=Bug Fixer", "-c", "user.email=bugfixer@local",
            "commit", "-q", "-m", f"Bug Fixer: automated fix ({fix_branch})",
        ])
        if commit.returncode != 0:
            return VerifyResult(False, "commit_failed", _tail(commit.stderr), check_command, fix_branch)
        sha = _run(["git", "-C", wt, "rev-parse", "HEAD"]).stdout.strip()
        # Point the reusable fix branch at this verified commit (force: same signature re-run).
        upd = _run(["git", "-C", local_path, "update-ref", "refs/heads/" + fix_branch, sha])
        if upd.returncode != 0:
            return VerifyResult(False, "fix_branch_update_failed", _tail(upd.stderr), check_command, fix_branch)
        return VerifyResult(True, "verified", test_result, check_command, fix_branch, sha, changed)
    finally:
        _run(["git", "-C", local_path, "worktree", "remove", "--force", wt])
        shutil.rmtree(tmp_root, ignore_errors=True)
        _run(["git", "-C", local_path, "worktree", "prune"])


# ---------------------------------------------------------------- gated verification


@dataclass
class GatedVerify:
    verify: VerifyResult
    payload: object = None   # triage.DiagnosticTriagePayload | None
    gate: object = None      # triage.gate.GateResult | None


def _resolve_base(local_path: str, base_branch: str) -> tuple[str, str]:
    base_ref = base_branch.strip() or "HEAD"
    for ref in (base_ref, f"origin/{base_ref}"):
        r = _run(["git", "-C", local_path, "rev-parse", "--verify", "--quiet", ref + "^{commit}"])
        if r.returncode == 0:
            return ref, r.stdout.strip()
    return "", ""


def gated_verify_patch(
    local_path: str,
    base_branch: str,
    patch_diff: str,
    fix_branch: str,
    check_command: str = "",
    before_check: Callable[[str], tuple[dict, str]] | None = None,
    *,
    repo: str,
    run_id: str,
    error_text: str,
    lease_store=None,
    current_base_sha: Callable[[], str] | None = None,
) -> GatedVerify:
    """Triage payload + lease fence + batch verification gate, then commit on PASS only.

    Same contract as verify_patch (VerifyResult, fix branch updated locally on success), but the
    commit/PR step is fenced by triage.gate.run_gate.
    """
    from triage.extract import build_payload
    from triage.gate import CandidateFix, GateConfig, GateState, GateWorkspaceError, GitWorkspace, run_gate
    from triage.lease import DEFAULT_LEASE_TTL, get_lease_store

    check_command = (check_command or os.getenv("BUGFIXER_CHECK_COMMAND") or DEFAULT_CHECK).strip()
    if not is_git_repo(local_path):
        return GatedVerify(VerifyResult(False, "local_checkout_not_a_git_repo", check_command=check_command, fix_branch=fix_branch))
    if not patch_diff.strip():
        return GatedVerify(VerifyResult(False, "empty_patch", check_command=check_command, fix_branch=fix_branch))
    base_ref, base_sha = _resolve_base(local_path, base_branch)
    if not base_sha:
        return GatedVerify(VerifyResult(False, f"base_branch_not_found:{base_branch}", check_command=check_command, fix_branch=fix_branch))

    payload = build_payload(error_text, repo=repo, base_sha=base_sha, run_id=run_id)
    store = lease_store if lease_store is not None else get_lease_store()
    if not store.acquire(payload.lease_id, payload.idempotency_key, DEFAULT_LEASE_TTL):
        return GatedVerify(VerifyResult(False, "noop:duplicate_in_flight", check_command=check_command, fix_branch=fix_branch), payload)

    def refresh() -> str:
        if current_base_sha is not None:
            return current_base_sha()
        return _resolve_base(local_path, base_branch)[1]

    ws = GitWorkspace(local_path, before_run=before_check, timeout=CHECK_TIMEOUT)
    try:
        gate = run_gate([CandidateFix(payload, patch_diff)], store, ws, refresh() or base_sha,
                        GateConfig.from_env(regression_cmd=check_command), refresh_base_sha=refresh)
        passed = gate.passed
        tier2 = _tail(gate.regression_output) if gate.regression_output else ""
        item = gate.items[0] if gate.items else None
        gate_line = f"gate: {gate.state.value} ({gate.reason})"
        if item and item.status != "passed":
            gate_line += f" attempt {item.attempts}/{payload.retry_policy.max_patch_attempts}"
        test_result = (
            ("passed" if passed else "failed") + f" ({check_command})\n"
            + (ws.note + "\n" if ws.note else "")
            + gate_line + "\n"
            + f"triage: {payload.failure_class.value} sig={payload.signature_hash}\n"
            + tier2
        )
        if gate.state is GateState.NOOP:
            return GatedVerify(VerifyResult(False, f"noop:{gate.reason}", test_result, check_command, fix_branch), payload, gate)
        if not passed:
            item_reason = item.reason if item else gate.reason
            if item_reason.startswith(("patch_does_not_apply", "patch_apply_failed", "empty_patch")):
                reason = item_reason.split(";")[0]
            elif gate.state is GateState.QUARANTINED:
                reason = f"check_failed;quarantined:{item_reason}"
            else:
                reason = "check_failed"
            return GatedVerify(VerifyResult(False, reason, test_result, check_command, fix_branch,
                                            changed_files=[]), payload, gate)
        changed = ws.changed_files()
        try:
            sha = ws.commit(f"Bug Fixer: automated fix ({fix_branch})")
        except GateWorkspaceError as e:
            return GatedVerify(VerifyResult(False, "commit_failed", _tail(str(e)), check_command, fix_branch), payload, gate)
        upd = _run(["git", "-C", local_path, "update-ref", "refs/heads/" + fix_branch, sha])
        if upd.returncode != 0:
            return GatedVerify(VerifyResult(False, "fix_branch_update_failed", _tail(upd.stderr), check_command, fix_branch), payload, gate)
        return GatedVerify(VerifyResult(True, "verified", test_result, check_command, fix_branch, sha, changed), payload, gate)
    finally:
        ws.cleanup()
        store.release(payload.lease_id)


# ---------------------------------------------------------------- GitHub PR


def gh_available() -> tuple[bool, str]:
    if shutil.which("gh") is None:
        return False, "gh_not_installed"
    try:
        r = _run(["gh", "auth", "status"], timeout=20)
    except subprocess.TimeoutExpired:
        return False, "gh_auth_check_timeout"
    if r.returncode != 0:
        return False, "gh_not_logged_in"
    return True, "gh_logged_in"


def find_existing_pr(repo: str, fix_branch: str) -> tuple[str, str]:
    """Return (pr_url, state) for a PR whose head is fix_branch, preferring open PRs."""
    r = _run([
        "gh", "pr", "list", "--repo", repo, "--head", fix_branch,
        "--state", "all", "--json", "url,state,headRefName", "--limit", "20",
    ])
    if r.returncode != 0:
        return "", ""
    import json
    try:
        prs = json.loads(r.stdout or "[]")
    except ValueError:
        return "", ""
    prs = [p for p in prs if p.get("headRefName") == fix_branch]
    for p in prs:
        if p.get("state") == "OPEN":
            return p.get("url", ""), "OPEN"
    if prs:
        return prs[0].get("url", ""), prs[0].get("state", "")
    return "", ""


def pr_body(root_cause: str, file_path: str, confidence: str, test_result: str, signature: str,
            failure_class: str = "") -> str:
    return (
        "## Bug Fixer automated fix\n\n"
        f"**Failing file:** {file_path or 'n/a'}\n\n"
        + (f"**Failure class:** {failure_class}\n\n" if failure_class else "")
        + f"**Root cause:** {root_cause or 'n/a'}\n\n"
        f"**Confidence:** {confidence or 'n/a'}\n\n"
        f"**Failure signature:** `{signature}`\n\n"
        "**Verification:**\n```\n" + (test_result or "n/a")[:3000] + "\n```\n"
    )


def open_or_update_pr(
    repo: str,
    base_branch: str,
    fix_branch: str,
    local_path: str,
    title: str,
    body: str,
    known_pr_url: str = "",
) -> PRResult:
    """Push fix_branch and create a PR, or update the existing PR for this signature."""
    ok, why = gh_available()
    if not ok:
        return PRResult("skipped", why, known_pr_url, fix_branch)

    existing_url, state = find_existing_pr(repo, fix_branch)
    if not existing_url and known_pr_url:
        existing_url = known_pr_url

    # Pushing is opt-in: set BUGFIXER_ALLOW_PUSH=1 to let the runner push the fix branch.
    if os.getenv("BUGFIXER_ALLOW_PUSH", "") != "1":
        return PRResult("skipped", "push_disabled", existing_url, fix_branch)

    push = _run(["git", "-C", local_path, "push", "--force-with-lease", "origin", f"{fix_branch}:{fix_branch}"], timeout=120)
    if push.returncode != 0:
        return PRResult("failed", "push_failed", existing_url, fix_branch)

    if existing_url:
        edit = _run(["gh", "pr", "edit", existing_url, "--body", body])
        reason = "existing_pr_updated" if edit.returncode == 0 else "existing_pr_found_body_update_failed"
        if state and state != "OPEN":
            reason += f":{state.lower()}"
        return PRResult("updated", reason, existing_url, fix_branch)

    create = _run([
        "gh", "pr", "create", "--repo", repo, "--base", base_branch, "--head", fix_branch,
        "--title", title, "--body", body,
    ])
    if create.returncode != 0:
        return PRResult("failed", "pr_create_failed", "", fix_branch)
    url = ""
    for tok in (create.stdout or "").split():
        if tok.startswith("http"):
            url = tok
    return PRResult("created", "pr_created", url, fix_branch)
