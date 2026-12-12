import asyncio
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

import store  # noqa: E402
from grok_fixer import generate_fix_with_grok, parse_grok_reply, preflight_gate  # noqa: E402
from pr_runner import failure_signature, fix_branch_name, verify_patch  # noqa: E402

GOOD_REPLY = """Here is the fix.

FILE: calc.py
ROOT_CAUSE: add() returns x + 1 instead of x + y because y is ignored.
CONFIDENCE: high
UNIFIED_DIFF:
```diff
--- a/calc.py
+++ b/calc.py
@@ -1,2 +1,2 @@
 def add(x, y):
-    return x + 1
+    return x + y
```
"""

NO_DIFF_REPLY = """FILE: calc.py
ROOT_CAUSE: Something is wrong.
CONFIDENCE: low
I could not produce a patch.
"""


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("BUGFIXER_DB", str(tmp_path / "runs.db"))
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    store.init_db()


# ---------------------------------------------------------------- Phase 1 gating


def test_gate_ok():
    assert preflight_gate("owner/repo", "main", "Traceback ...") == []
    assert preflight_gate("owner/repo", "main", "", "stack only") == []


def test_gate_reports_each_missing_piece():
    assert preflight_gate("", "", "", "") == ["missing_repo", "missing_branch", "missing_error_log_or_stack"]
    assert preflight_gate("owner/repo", "", "boom") == ["missing_branch"]
    assert preflight_gate("", "main", "boom") == ["missing_repo"]
    assert preflight_gate("owner/repo", "main", "  ", "") == ["missing_error_log_or_stack"]


def test_gate_rejects_bad_repo_format():
    assert "invalid_repo_expected_owner/name" in preflight_gate("just-a-name", "main", "boom")


def test_generate_skips_before_calling_grok(monkeypatch):
    called = {"n": 0}

    async def boom(*a, **k):
        called["n"] += 1
        raise AssertionError("Grok should not be called for gated payloads")

    monkeypatch.setattr(httpx.AsyncClient, "post", boom)
    p = asyncio.run(generate_fix_with_grok("owner/repo", "t", "boom", "", branch=""))
    assert p.actionable is False
    assert p.reason == "missing_branch"
    assert called["n"] == 0


def test_generate_skips_without_api_key():
    p = asyncio.run(generate_fix_with_grok("owner/repo", "t", "boom", "", branch="main"))
    assert p.actionable is False
    assert p.reason == "missing_xai_api_key"


# ---------------------------------------------------------------- diff parsing


def test_parse_labeled_reply():
    p = parse_grok_reply(GOOD_REPLY)
    assert p.actionable is True
    assert p.file_path == "calc.py"
    assert p.root_cause.startswith("add() returns x + 1")
    assert p.confidence == "high"
    assert p.patch_diff.startswith("--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@")
    assert "+    return x + y" in p.patch_diff


def test_parse_bare_diff_without_labels_infers_file():
    reply = "Try this:\n\n--- a/src/app.py\n+++ b/src/app.py\n@@ -3,1 +3,1 @@\n-x = 1\n+x = 2\n"
    p = parse_grok_reply(reply)
    assert p.actionable is True
    assert p.file_path == "src/app.py"
    assert p.confidence == "low"


def test_parse_reply_without_valid_diff_is_skipped():
    p = parse_grok_reply(NO_DIFF_REPLY)
    assert p.actionable is False
    assert p.reason == "no_valid_unified_diff"
    assert p.root_cause == "Something is wrong."
    assert p.patch_diff == ""


def test_parse_rejects_path_traversal():
    reply = "--- a/../../etc/passwd\n+++ b/../../etc/passwd\n@@ -1 +1 @@\n-a\n+b\n"
    p = parse_grok_reply(reply)
    assert p.actionable is False
    assert p.reason == "unsafe_diff_path"


def test_generate_with_mocked_grok(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "test-placeholder")
    seen = {}

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": GOOD_REPLY}}]}

    async def fake_post(self, url, **kwargs):
        seen["url"] = url
        seen["auth"] = kwargs["headers"]["Authorization"].startswith("Bearer ")
        return FakeResp()

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    p = asyncio.run(generate_fix_with_grok("owner/repo", "add bug", "AssertionError", "", branch="main"))
    assert seen["url"] == "https://api.x.ai/v1/chat/completions"
    assert seen["auth"] is True
    assert p.actionable is True
    assert p.file_path == "calc.py"
    assert p.confidence == "high"


# ---------------------------------------------------------------- signature dedupe


def test_signature_stable_across_noise():
    a = "Traceback (most recent call last):\n  File \"calc.py\", line 2, in add\nTypeError: bad operand at 0x7f00aa"
    b = "Traceback (most recent call last):\n  File \"calc.py\", line 2, in add\nTypeError: bad operand at 0x55bbcc"
    assert failure_signature(a) == failure_signature(b)
    assert failure_signature(a) != failure_signature("KeyError: 'x'")


def test_branch_name_derived_from_repo_and_signature():
    sig = failure_signature("TypeError: boom")
    b1 = fix_branch_name("Owner/Repo", sig)
    b2 = fix_branch_name("owner/repo", sig)
    b3 = fix_branch_name("owner/other", sig)
    assert b1 == b2
    assert b1 != b3
    assert b1.startswith("bugfixer/")
    assert len(b1.split("/")[1]) == 12


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def sample_repo(tmp_path):
    repo = tmp_path / "sample"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "calc.py").write_text("def add(x, y):\n    return x + 1\n")
    (repo / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return repo


def test_verify_patch_in_worktree_and_reuse_branch(sample_repo):
    diff = parse_grok_reply(GOOD_REPLY).patch_diff
    sig = failure_signature("assert add(2, 3) == 5")
    branch = fix_branch_name("owner/sample", sig)

    r1 = verify_patch(str(sample_repo), "main", diff, branch, f"{sys.executable} -m pytest -q")
    assert r1.ok, r1.test_result
    assert r1.reason == "verified"
    assert r1.test_result.startswith("passed")
    # base checkout untouched
    assert "return x + 1" in (sample_repo / "calc.py").read_text()

    # re-run for the same signature -> same branch is reused, no second branch
    r2 = verify_patch(str(sample_repo), "main", diff, branch, f"{sys.executable} -m pytest -q")
    assert r2.ok, r2.test_result
    branches = [b.strip("* ").strip() for b in _git(sample_repo, "branch", "--list", "bugfixer/*").splitlines()]
    assert branches == [branch]
    fixed = _git(sample_repo, "show", f"{branch}:calc.py")
    assert "return x + y" in fixed
    # no leftover worktrees
    assert _git(sample_repo, "worktree", "list").count("\n") == 1


def test_verify_fails_when_check_fails(sample_repo):
    diff = parse_grok_reply(GOOD_REPLY).patch_diff
    r = verify_patch(str(sample_repo), "main", diff, "bugfixer/zzz", "exit 1")
    assert r.ok is False
    assert r.reason == "check_failed"
    assert _git(sample_repo, "branch", "--list", "bugfixer/*").strip() == ""


def test_store_records_pr_per_signature():
    sig = failure_signature("boom")
    store.create_run("r1", "owner/repo", "main", "t", signature=sig)
    assert store.find_pr_for_signature("owner/repo", sig) == ""
    store.update_run("r1", pr_url="https://github.com/owner/repo/pull/7", status="pr_ready")
    store.create_run("r2", "owner/repo", "main", "t", signature=sig)
    assert store.find_pr_for_signature("owner/repo", sig) == "https://github.com/owner/repo/pull/7"


# ---------------------------------------------------------------- API


def test_api_gated_run_is_stored_as_skipped():
    from fastapi.testclient import TestClient
    from app import app

    c = TestClient(app)
    h = c.get("/healthz").json()
    assert h["status"] == "ok" and h["has_xai_key"] is False
    hdr = {"X-Access-Key": store.mint_key("79")}
    r = c.post("/api/runs", json={"repo": "owner/repo", "issue_title": "x"}, headers=hdr).json()
    assert r["status"] == "skipped"
    assert "missing_branch" in r["reason"] and "missing_error_log_or_stack" in r["reason"]
    runs = c.get("/api/runs", headers=hdr).json()["runs"]
    assert any(x["run_id"] == r["run_id"] for x in runs)


def test_api_full_loop_mocked_grok_no_gh(monkeypatch, sample_repo):
    from fastapi.testclient import TestClient
    import app as appmod
    from pr_runner import PRResult

    monkeypatch.setenv("XAI_API_KEY", "test-placeholder")

    async def fake_grok(**kwargs):
        return parse_grok_reply(GOOD_REPLY)

    monkeypatch.setattr(appmod, "generate_fix_with_grok", fake_grok)
    # gh is not logged in on this box; make the skip explicit regardless of environment.
    monkeypatch.setattr(appmod, "open_or_update_pr", lambda **k: PRResult("skipped", "gh_not_logged_in", "", k["fix_branch"]))

    c = TestClient(appmod.app)
    hdr = {"X-Access-Key": store.mint_key("79")}
    body = {
        "repo": "owner/sample", "branch": "main", "issue_title": "add bug",
        "error_log": "assert add(2, 3) == 5", "local_path": str(sample_repo),
        "check_command": f"{sys.executable} -m pytest -q",
    }
    r1 = c.post("/api/runs", json=body, headers=hdr).json()
    r1 = c.get(f"/api/runs/{r1['run_id']}", headers=hdr).json()
    assert r1["status"] == "verified", r1
    assert r1["reason"] == "verified;pr_skipped:gh_not_logged_in"
    assert r1["file_path"] == "calc.py"
    assert r1["confidence"] == "high"

    r2 = c.post("/api/runs", json=body, headers=hdr).json()
    assert r2["fix_branch"] == r1["fix_branch"]
    assert r2["signature"] == r1["signature"]
