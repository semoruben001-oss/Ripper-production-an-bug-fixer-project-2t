import asyncio
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
import grok_fixer
import pr_runner
import store

FENCE = "`" * 3
GOOD_REPLY = (
    "FILE: calc.py\n"
    "ROOT_CAUSE: add() subtracts instead of adding.\n"
    "CONFIDENCE: high\n"
    "UNIFIED_DIFF:\n"
    f"{FENCE}diff\n"
    "--- a/calc.py\n"
    "+++ b/calc.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def add(a, b):\n"
    "-    return a - b\n"
    "+    return a + b\n"
    f"{FENCE}\n"
)


@pytest.fixture
def mock_grok(monkeypatch):
    capture = []
    real = httpx.AsyncClient

    def install(reply=GOOD_REPLY, status=200):
        def handler(request: httpx.Request):
            capture.append(str(request.url))
            return httpx.Response(status, json={"choices": [{"message": {"content": reply}}]})

        def factory(*a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real(*a, **kw)
        monkeypatch.setattr(grok_fixer.httpx, "AsyncClient", factory)
        return capture
    return install


@pytest.fixture
def client():
    return TestClient(app_module.app)


@pytest.fixture
def key():
    return store.mint_key("79")


def hdr(k):
    return {"X-Access-Key": k}


PAYLOAD = {"repo": "owner/repo", "branch": "main", "issue_title": "add broken",
           "error_log": "AssertionError: assert add(1, 2) == 3"}


def post(client, k, payload):
    r = client.post("/api/runs", json=payload, headers=hdr(k))
    assert r.status_code == 200, r.text
    # background task has finished by the time TestClient returns
    return client.get(f"/api/runs/{r.json()['run_id']}", headers=hdr(k)).json()


# ---------- parsing / gating ----------

def test_parse_reply_fields():
    p = grok_fixer.parse_grok_reply(GOOD_REPLY)
    assert p.actionable
    assert p.file_path == "calc.py"
    assert p.root_cause == "add() subtracts instead of adding."
    assert p.confidence == "high"
    assert p.patch_diff.startswith("--- a/calc.py")
    assert "+    return a + b" in p.patch_diff


def test_parse_reply_without_diff_skips():
    p = grok_fixer.parse_grok_reply("FILE: x.py\nROOT_CAUSE: unclear\nCONFIDENCE: low")
    assert not p.actionable
    assert p.reason == "no_valid_unified_diff"


def test_parse_reply_rejects_path_traversal():
    p = grok_fixer.parse_grok_reply(GOOD_REPLY.replace("b/calc.py", "b/../../etc/passwd"))
    assert not p.actionable and p.reason == "unsafe_diff_path"


@pytest.mark.parametrize("repo,branch,err,reason", [
    ("", "main", "boom", "missing_repo"),
    ("noslash", "main", "boom", "invalid_repo_expected_owner/name"),
    ("o/r", "", "boom", "missing_branch"),
    ("o/r", "main", "", "missing_error_log_or_stack"),
])
def test_preflight(repo, branch, err, reason):
    assert reason in grok_fixer.preflight_gate(repo, branch, err)


def test_preflight_ok_and_stack_only():
    assert grok_fixer.preflight_gate("o/r", "main", "", "Traceback...") == []


def test_xai_url_and_mock(monkeypatch, mock_grok):
    monkeypatch.setenv("XAI_API_KEY", "test-not-a-real-key")
    cap = mock_grok()
    p = asyncio.run(grok_fixer.generate_fix_with_grok("o/r", "t", "boom", "", "main"))
    assert cap == ["https://api.x.ai/v1/chat/completions"]
    assert p.actionable and p.file_path == "calc.py"


# ---------- API + access keys ----------

def test_healthz_open(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_ui_open(client):
    r = client.get("/")
    assert r.status_code == 200 and "Bug Fixer" in r.text


def test_api_requires_key(client):
    assert client.get("/api/runs").status_code == 401
    assert client.post("/api/runs", json=PAYLOAD).status_code == 401
    assert client.get("/api/runs", headers=hdr("bf_wrong")).status_code == 401
    assert client.get("/api/runs/abc", headers=hdr("bf_wrong")).status_code == 401


def test_keys_stored_hashed(key):
    with store._connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM access_keys")]
    assert len(rows) == 1
    assert rows[0]["key_hash"] == store.hash_key(key)
    assert key not in str(rows)
    assert rows[0]["tier"] == "79"
    assert rows[0]["monthly_limit"] == store.TIERS["79"]["monthly_limit"]


def test_tiers():
    assert set(store.TIERS) == {"79", "349", "899"}
    with pytest.raises(ValueError):
        store.mint_key("10")


def test_mint_cli():
    backend = Path(__file__).resolve().parent.parent
    out = subprocess.run([sys.executable, "mint_key.py", "--tier", "349"], cwd=backend,
                         capture_output=True, text=True, check=True).stdout.strip()
    k = store.lookup_key(out)
    assert k and k["tier"] == "349"


def test_monthly_limit(client):
    k = store.mint_key("79", monthly_limit=1)
    assert client.post("/api/runs", json=PAYLOAD, headers=hdr(k)).status_code == 200
    assert client.post("/api/runs", json=PAYLOAD, headers=hdr(k)).status_code == 429
    acct = client.get("/api/account", headers=hdr(k)).json()
    assert acct["used_this_month"] == 1 and acct["tier"] == "79"


def test_run_skipped_missing_branch(client, key):
    d = post(client, key, {**PAYLOAD, "branch": ""})
    assert d["status"] == "skipped" and "missing_branch" in d["reason"]
    runs = client.get("/api/runs", headers=hdr(key)).json()["runs"]
    assert [x["run_id"] for x in runs] == [d["run_id"]]


def test_run_skipped_without_xai_key(client, key):
    d = post(client, key, PAYLOAD)
    assert d["status"] == "skipped" and d["reason"] == "missing_xai_api_key"


def test_run_diagnosed_no_token_or_checkout(client, key, monkeypatch, mock_grok):
    monkeypatch.setenv("XAI_API_KEY", "test-not-a-real-key")
    mock_grok()
    d = post(client, key, PAYLOAD)
    assert d["status"] == "skipped"
    assert d["reason"] == "verification_skipped:missing_github_token"
    assert d["confidence"] == "high"
    assert d["file_path"] == "calc.py"
    assert "+    return a + b" in d["patch_diff"]


def test_run_reply_without_diff(client, key, monkeypatch, mock_grok):
    monkeypatch.setenv("XAI_API_KEY", "test-not-a-real-key")
    mock_grok(reply="I cannot tell.")
    d = post(client, key, PAYLOAD)
    assert d["status"] == "skipped" and d["reason"] == "no_valid_unified_diff"


# ---------- pr_runner ----------

def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


DIFF = grok_fixer.parse_grok_reply(GOOD_REPLY).patch_diff


def test_verify_patch_passes(repo):
    v = pr_runner.verify_patch(str(repo), "main", DIFF, "bugfixer/abc", "grep -q 'a + b' calc.py")
    assert v.ok and v.test_result.startswith("passed")
    assert "a - b" in (repo / "calc.py").read_text()  # original checkout untouched
    assert "bugfixer/abc" in git(repo, "branch", "--list", "bugfixer/*")
    assert len(git(repo, "worktree", "list").strip().splitlines()) == 1


def test_verify_patch_check_fails(repo):
    v = pr_runner.verify_patch(str(repo), "main", DIFF, "bugfixer/abc", "false")
    assert not v.ok and v.reason == "check_failed"


def test_verify_patch_bad_diff(repo):
    v = pr_runner.verify_patch(str(repo), "main", DIFF.replace("return a - b", "return a * b"), "bugfixer/abc", "true")
    assert not v.ok and v.reason == "patch_does_not_apply"


def test_signature_branch_stable():
    a = pr_runner.failure_signature('File "x.py", line 12\nValueError: bad', "")
    b = pr_runner.failure_signature('File "x.py", line 12\nValueError: bad', "")
    assert a == b
    br = pr_runner.fix_branch_name("Owner/Repo", a)
    assert br == pr_runner.fix_branch_name("owner/repo", b)
    assert br.startswith("bugfixer/")
    assert br != pr_runner.fix_branch_name("other/repo", a)


def test_pr_skips_when_gh_not_logged_in(repo, monkeypatch):
    monkeypatch.setattr(pr_runner, "gh_available", lambda: (False, "gh_not_logged_in"))
    pr = pr_runner.open_or_update_pr("o/r", "main", "bugfixer/abc123", str(repo), "t", "body")
    assert pr.status == "skipped" and pr.reason == "gh_not_logged_in"


def test_full_run_verified_pr_skipped(client, key, repo, monkeypatch, mock_grok):
    monkeypatch.setenv("XAI_API_KEY", "test-not-a-real-key")
    monkeypatch.setattr(pr_runner, "gh_available", lambda: (False, "gh_not_logged_in"))
    import app as a
    monkeypatch.setattr(a, "open_or_update_pr", pr_runner.open_or_update_pr)
    mock_grok()
    d = post(client, key, {**PAYLOAD, "local_path": str(repo), "check_command": "grep -q 'a + b' calc.py"})
    assert d["status"] == "verified", d
    assert d["test_result"].startswith("passed")
    assert "gh_not_logged_in" in d["reason"]
    assert d["fix_branch"].startswith("bugfixer/")


# ---------- admin key minting ----------

def test_admin_keys_disabled_without_token(client, monkeypatch):
    monkeypatch.delenv("BUGFIXER_ADMIN_TOKEN", raising=False)
    assert client.post("/api/admin/keys", json={"tier": "79"}).status_code == 404


def test_admin_keys_rejects_wrong_or_missing_token(client, monkeypatch):
    monkeypatch.setenv("BUGFIXER_ADMIN_TOKEN", "admin-test-token")
    assert client.post("/api/admin/keys", json={"tier": "79"}).status_code == 401
    r = client.post("/api/admin/keys", json={"tier": "79"}, headers={"X-Admin-Token": "nope"})
    assert r.status_code == 401


def test_admin_keys_mints_usable_key(client, monkeypatch):
    monkeypatch.setenv("BUGFIXER_ADMIN_TOKEN", "admin-test-token")
    r = client.post("/api/admin/keys", json={"tier": "$349", "label": "buyer"},
                    headers={"X-Admin-Token": "admin-test-token"})
    assert r.status_code == 200, r.text
    k = r.json()["access_key"]
    assert k.startswith("bf_") and r.json()["tier"] == "349"
    acct = client.get("/api/account", headers=hdr(k))
    assert acct.status_code == 200 and acct.json()["tier"] == "349"
    with store._connect() as c:
        rows = [dict(x) for x in c.execute("SELECT * FROM access_keys")]
    assert k not in str(rows) and rows[0]["label"] == "buyer"


def test_admin_keys_unknown_tier(client, monkeypatch):
    monkeypatch.setenv("BUGFIXER_ADMIN_TOKEN", "admin-test-token")
    r = client.post("/api/admin/keys", json={"tier": "10"}, headers={"X-Admin-Token": "admin-test-token"})
    assert r.status_code == 400


def test_landing_served(client):
    r = client.get("/landing")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "Bug Fixer" in r.text and "Ripper Tech oi" in r.text
    assert "mailto:semoruben001@gmail.com?subject=Bug%20Fixer%20early%20access" in r.text
    for price in ("$79", "$349", "$899"):
        assert price in r.text


def test_root_stays_control_panel(client):
    root = client.get("/")
    landing = client.get("/landing")
    assert root.status_code == 200
    assert root.text != landing.text


def test_runs_isolated_per_customer(client):
    a = store.mint_key("79")
    b = store.mint_key("349")
    ra = post(client, a, {**PAYLOAD, "branch": ""})
    rb = post(client, b, {**PAYLOAD, "branch": ""})
    ids_a = [x["run_id"] for x in client.get("/api/runs", headers=hdr(a)).json()["runs"]]
    ids_b = [x["run_id"] for x in client.get("/api/runs", headers=hdr(b)).json()["runs"]]
    assert ra["run_id"] in ids_a and rb["run_id"] not in ids_a
    assert rb["run_id"] in ids_b and ra["run_id"] not in ids_b
    assert client.get(f"/api/runs/{rb['run_id']}", headers=hdr(a)).status_code == 404
    assert client.get(f"/api/runs/{ra['run_id']}", headers=hdr(b)).status_code == 404


def test_known_pr_scoped_per_customer():
    store.create_run("iso1", "o/r", signature="sig", key_id="ka")
    store.update_run("iso1", pr_url="https://github.com/o/r/pull/1")
    assert store.find_pr_for_signature("o/r", "sig", key_id="ka") == "https://github.com/o/r/pull/1"
    assert store.find_pr_for_signature("o/r", "sig", key_id="kb") == ""
