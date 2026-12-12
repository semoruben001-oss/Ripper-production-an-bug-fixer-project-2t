import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
import grok_fixer
import remote_runner
import store

TOKEN = "github_pat_" + "T3stT0ken" * 4  # fake, format-valid
FENCE = "`" * 3
REPLY = (
    "FILE: calc.py\nROOT_CAUSE: add() subtracts instead of adding.\nCONFIDENCE: high\nUNIFIED_DIFF:\n"
    f"{FENCE}diff\n--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n{FENCE}\n"
)
PAYLOAD = {"repo": "https://github.com/acme/calc.git", "branch": "main", "issue_title": "add broken",
           "error_log": "AssertionError: assert add(1, 2) == 3", "github_token": TOKEN}


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """A bare 'GitHub' repo served over file:// so real git clone/push run without network."""
    base = tmp_path / "gh"
    bare = base / "acme" / "calc.git"
    bare.parent.mkdir(parents=True)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    work = tmp_path / "seed"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (work / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", str(bare), "main")
    monkeypatch.setenv("BUGFIXER_GIT_BASE", base.as_uri())
    return bare


@pytest.fixture
def github_api(monkeypatch):
    """Mock GitHub REST API (httpx MockTransport). Records every request."""
    state = {"calls": [], "prs": [], "fail": {}}
    real = httpx.Client

    def handler(req: httpx.Request):
        state["calls"].append((req.method, req.url.path, dict(req.url.params), req.headers.get("authorization")))
        key = (req.method, req.url.path)
        if key in state["fail"]:
            return httpx.Response(state["fail"][key], json={"message": "nope"})
        if req.method == "GET" and req.url.path == "/repos/acme/calc/pulls":
            head = req.url.params.get("head", "").split(":", 1)[-1]
            return httpx.Response(200, json=[p for p in state["prs"] if p["head"]["ref"] == head])
        if req.method == "POST" and req.url.path == "/repos/acme/calc/pulls":
            body = json.loads(req.content)
            pr = {"number": len(state["prs"]) + 1, "head": {"ref": body["head"]}, "base": body["base"],
                  "body": body["body"], "title": body["title"],
                  "html_url": f"https://github.com/acme/calc/pull/{len(state['prs']) + 1}"}
            state["prs"].append(pr)
            return httpx.Response(201, json=pr)
        if req.method == "PATCH" and req.url.path.startswith("/repos/acme/calc/pulls/"):
            n = int(req.url.path.rsplit("/", 1)[1])
            state["prs"][n - 1]["body"] = json.loads(req.content)["body"]
            return httpx.Response(200, json=state["prs"][n - 1])
        return httpx.Response(404, json={"message": "Not Found"})

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(remote_runner.httpx, "Client", factory)
    return state


@pytest.fixture
def grok(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "test-not-a-real-key")
    holder = {"reply": REPLY}

    async def fake(**kw):
        return grok_fixer.parse_grok_reply(holder["reply"])

    monkeypatch.setattr(app_module, "generate_fix_with_grok", fake)
    return holder


@pytest.fixture
def client():
    return TestClient(app_module.app)


@pytest.fixture
def hdr():
    return {"X-Access-Key": store.mint_key("79")}


def run(client, hdr, payload):
    r = client.post("/api/runs", json=payload, headers=hdr)
    assert r.status_code == 200, r.text
    assert TOKEN not in r.text
    return client.get(f"/api/runs/{r.json()['run_id']}", headers=hdr).json()


def db_dump() -> str:
    with store._connect() as c:
        return json.dumps([dict(r) for r in c.execute("SELECT * FROM runs")])


# ---------- helpers ----------

@pytest.mark.parametrize("raw,want", [
    ("acme/calc", "acme/calc"),
    ("https://github.com/acme/calc", "acme/calc"),
    ("https://github.com/acme/calc.git", "acme/calc"),
    ("https://www.github.com/acme/calc/tree/main/src", "acme/calc"),
    ("git@github.com:acme/calc.git", "acme/calc"),
    ("github.com/acme/calc", "acme/calc"),
    ("acme/calc.git", "acme/calc"),
    ("just-a-name", "just-a-name"),
])
def test_normalize_repo(raw, want):
    assert remote_runner.normalize_repo(raw) == want


def test_redact():
    out = remote_runner.redact(f"x {TOKEN} y ghp_{'a' * 36} https://user:pw@github.com/o/r", TOKEN)
    assert TOKEN not in out and "ghp_" not in out and "user:pw" not in out
    assert out.count("***") == 3


def test_token_format():
    assert remote_runner.valid_token(TOKEN)
    assert not remote_runner.valid_token("short")
    assert not remote_runner.valid_token("github_pat_abc def ghi jkl mno pqr")
    assert not remote_runner.valid_token("x" * 30 + "\nHost: evil")


@pytest.mark.parametrize("stage,stderr,want", [
    ("clone", "fatal: Remote branch nope not found in upstream origin", "clone_failed:branch_not_found"),
    ("clone", "remote: Repository not found.\nfatal: repository 'https://github.com/a/b.git/' not found", "clone_failed:repo_not_found_or_no_access"),
    ("clone", "fatal: Authentication failed for 'https://github.com/a/b.git/'", "clone_failed:auth"),
    ("push", "remote: Write access to repository not granted.\nfatal: unable to access: The requested URL returned error: 403", "push_failed:no_write_access"),
    ("push", "remote: Invalid username or token. Password authentication is not supported", "push_failed:auth"),
    ("push", "fatal: unable to access 'https://github.com/': Could not resolve host: github.com", "push_failed:network"),
])
def test_classify_git_error(stage, stderr, want):
    assert remote_runner.classify_git_error(stage, stderr) == want


def test_push_enabled_default_on(monkeypatch):
    monkeypatch.delenv("BUGFIXER_ALLOW_PUSH", raising=False)
    assert remote_runner.push_enabled()
    monkeypatch.setenv("BUGFIXER_ALLOW_PUSH", "0")
    assert not remote_runner.push_enabled()


def test_git_env_has_no_server_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "server-secret-1")
    monkeypatch.setenv("BUGFIXER_ADMIN_TOKEN", "server-secret-2")
    env = remote_runner.git_env(TOKEN, str(tmp_path))
    assert "XAI_API_KEY" not in env and "BUGFIXER_ADMIN_TOKEN" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    out = subprocess.run([env["GIT_ASKPASS"], "Password for 'https://x-access-token@github.com': "],
                         env=env, capture_output=True, text=True).stdout.strip()
    assert out == TOKEN
    user = subprocess.run([env["GIT_ASKPASS"], "Username for 'https://github.com': "],
                          env=env, capture_output=True, text=True).stdout.strip()
    assert user == "x-access-token"


def test_install_hook_without_requirements(tmp_path):
    env, note = remote_runner.install_hook(str(tmp_path))(str(tmp_path))
    assert note == "deps: no requirements.txt"
    assert env["PATH"].startswith(os.path.dirname(sys.executable))


def test_install_hook_timeout_is_best_effort(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("somepkg\n")
    real = subprocess.run

    def fake(cmd, *a, **kw):
        if isinstance(cmd, list) and "pip" in cmd:
            raise subprocess.TimeoutExpired(cmd, 1)
        return real(cmd, *a, **kw)

    monkeypatch.setattr(remote_runner.subprocess, "run", fake)
    env, note = remote_runner.install_hook(str(tmp_path))(str(tmp_path))
    assert "install_timeout" in note and "continuing" in note


# ---------- full hosted flow (real git over file://, mocked GitHub API) ----------

def test_hosted_run_creates_then_updates_one_pr(client, hdr, remote, github_api, grok, monkeypatch):
    argv = []
    real = subprocess.run

    def spy(cmd, *a, **kw):
        argv.append(cmd if isinstance(cmd, str) else " ".join(map(str, cmd)))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(remote_runner.subprocess, "run", spy)

    d = run(client, hdr, PAYLOAD)
    assert d["status"] == "pr_ready", d
    assert d["reason"] == "pr_created"
    assert d["repo"] == "acme/calc"
    assert d["pr_url"] == "https://github.com/acme/calc/pull/1"
    assert d["test_result"].startswith("passed (python -m pytest -q)")
    branch = d["fix_branch"]
    # the verified fix really landed on the fix branch of the remote
    assert "return a + b" in git(remote, "show", f"{branch}:calc.py")
    assert "return a - b" in git(remote, "show", "main:calc.py")
    pr = github_api["prs"][0]
    assert pr["head"]["ref"] == branch and pr["base"] == "main"
    assert all(c[3] == f"Bearer {TOKEN}" for c in github_api["calls"])

    d2 = run(client, hdr, PAYLOAD)
    assert d2["status"] == "pr_ready" and d2["reason"] == "existing_pr_updated"
    assert d2["fix_branch"] == branch and d2["pr_url"] == d["pr_url"]
    assert len(github_api["prs"]) == 1  # no duplicate PR

    # token never in argv, DB, or API output
    assert not any(TOKEN in a for a in argv)
    assert TOKEN not in db_dump()
    assert TOKEN not in json.dumps(client.get("/api/runs", headers=hdr).json())


def test_hosted_run_check_failure_does_not_push(client, hdr, remote, github_api, grok):
    grok["reply"] = REPLY.replace("+    return a + b", "+    return a * b")
    d = run(client, hdr, PAYLOAD)
    assert d["status"] == "failed" and d["reason"] == "check_failed"
    assert d["test_result"].startswith("failed")
    assert "bugfixer/" not in git(remote, "branch", "--list")
    assert github_api["calls"] == []


def test_check_command_gets_no_secrets_and_output_is_redacted(client, hdr, remote, github_api, grok, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "server-fallback-token-xyz-123456")
    monkeypatch.setenv("BUGFIXER_ADMIN_TOKEN", "admin")
    probe = ("python -c \"import os,sys; bad=[k for k in ('BUGFIXER_GIT_TOKEN','GITHUB_TOKEN','XAI_API_KEY',"
             "'BUGFIXER_ADMIN_TOKEN','GIT_ASKPASS') if k in os.environ]; print('leaked', bad); sys.exit(1 if bad else 0)\"")
    d = run(client, hdr, {**PAYLOAD, "check_command": probe})
    assert d["status"] == "pr_ready", d
    d = run(client, hdr, {**PAYLOAD, "check_command": f"echo {TOKEN}; exit 1"})
    assert d["status"] == "failed" and TOKEN not in d["test_result"] and "***" in d["test_result"]


def test_push_disabled_stops_at_verified(client, hdr, remote, github_api, grok, monkeypatch):
    monkeypatch.setenv("BUGFIXER_ALLOW_PUSH", "0")
    d = run(client, hdr, PAYLOAD)
    assert d["status"] == "verified" and d["reason"] == "verified;pr_skipped:push_disabled"
    assert github_api["calls"] == []
    assert "bugfixer/" not in git(remote, "branch", "--list")


def test_missing_token_is_honest_skip(client, hdr, grok):
    d = run(client, hdr, {**PAYLOAD, "github_token": ""})
    assert d["status"] == "skipped" and d["reason"] == "verification_skipped:missing_github_token"


def test_server_token_fallback(client, hdr, remote, github_api, grok, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    d = run(client, hdr, {**PAYLOAD, "github_token": ""})
    assert d["status"] == "pr_ready", d


def test_bad_token_format_is_skipped(client, hdr, grok):
    d = run(client, hdr, {**PAYLOAD, "github_token": "bad token"})
    assert d["status"] == "skipped" and d["reason"] == "verification_skipped:invalid_github_token_format"


def test_clone_failures(client, hdr, remote, github_api, grok):
    d = run(client, hdr, {**PAYLOAD, "branch": "nope"})
    assert d["status"] == "failed" and d["reason"] == "clone_failed:branch_not_found", d
    d = run(client, hdr, {**PAYLOAD, "repo": "acme/missing"})
    assert d["status"] == "failed" and d["reason"] == "clone_failed:repo_not_found_or_no_access", d


def test_pr_api_failure_reports_pushed_branch(client, hdr, remote, github_api, grok):
    github_api["fail"][("GET", "/repos/acme/calc/pulls")] = 401
    d = run(client, hdr, PAYLOAD)
    assert d["status"] == "failed"
    assert d["reason"] == f"pushed:{d['fix_branch']};pr_lookup_failed:http_401"


def test_temp_dirs_cleaned(client, hdr, remote, github_api, grok, tmp_path, monkeypatch):
    import tempfile
    t = tmp_path / "tmproot"
    t.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(t))
    run(client, hdr, PAYLOAD)
    assert list(t.iterdir()) == []


def test_healthz_reports_git(client):
    h = client.get("/healthz").json()
    assert h["status"] == "ok" and h["git"]
