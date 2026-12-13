"""Tests for diagnostic triage: schema, normalization, signature hash, extractor, lease store, gate."""
import json
import subprocess
import sys

import pytest
from pydantic import ValidationError

import pr_runner
from triage import (
    DiagnosticTriagePayload,
    FailureClass,
    FailureLocation,
    RetryPolicy,
    canonical_file,
    compute_signature_hash,
    normalize_text,
    route_for,
    should_attempt_patch,
)
from triage.extract import build_payload, classify, triage_output
from triage.gate import CandidateFix, GateConfig, GateState, run_gate, target_command
from triage.lease import MemoryLeaseStore, SQLiteLeaseStore, get_lease_store
from triage.models import load_json_schema
from triage.signature import make_idempotency_key, strip_noise

SHA = "a" * 40
PY = sys.executable


def valid(**over):
    d = {
        "run_id": "run_1", "repo": "acme/calc", "base_sha": "abc1234", "lease_id": "lease_1",
        "idempotency_key": "idem_x", "signature_hash": "0123456789abcdef",
        "failure_class": "logic_defect", "target": "tests/test_calc.py::test_add", "exit_code": 1,
        "location": {"file": "calc.py", "line": 2, "symbol": "add"},
        "signal_summary": "AssertionError: assert -1 == 3", "frames": ["calc.py:2 in add"],
    }
    d.update(over)
    return d


# ---------- schema ----------

def test_payload_valid_and_defaults():
    p = DiagnosticTriagePayload(**valid())
    assert p.retry_policy == RetryPolicy(max_patch_attempts=2, quarantine_on_repeat_sig=True)
    assert p.failure_class is FailureClass.LOGIC_DEFECT and p.route == "patch"


@pytest.mark.parametrize("over", [
    {"extra": 1},
    {"base_sha": "abc12"},                      # < 7
    {"base_sha": "z" * 7},                      # not hex
    {"base_sha": "a" * 41},
    {"signature_hash": "0123456789ABCDEF"},     # must be lowercase
    {"signature_hash": "0123456789abcde"},      # < 16
    {"failure_class": "cosmic_rays"},
    {"location": {"file": "x.py", "line": 0, "symbol": "f"}},
    {"location": {"file": "x.py", "line": 1, "symbol": "f", "col": 3}},
    {"signal_summary": "x" * 501},
    {"frames": ["f"] * 9},
    {"retry_policy": {"max_patch_attempts": 11}},
    {"retry_policy": {"max_patch_attempts": -1}},
    {"retry_policy": {"max_patch_attempts": 2, "extra": True}},
    {"exit_code": "boom"},
])
def test_payload_rejects(over):
    with pytest.raises(ValidationError):
        DiagnosticTriagePayload(**valid(**over))


def test_json_schema_matches_models():
    s = load_json_schema()
    assert s["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert s["additionalProperties"] is False
    assert set(s["required"]) == set(DiagnosticTriagePayload.model_fields)
    assert s["properties"]["failure_class"]["enum"] == [c.value for c in FailureClass]
    loc, pol = s["$defs"]["FailureLocation"], s["$defs"]["RetryPolicy"]
    assert loc["additionalProperties"] is False and set(loc["required"]) == set(FailureLocation.model_fields)
    assert pol["additionalProperties"] is False and set(pol["required"]) == set(RetryPolicy.model_fields)
    assert pol["properties"]["max_patch_attempts"] == {"type": "integer", "minimum": 0, "maximum": 10, "default": 2}
    assert s["properties"]["frames"]["maxItems"] == 8 and s["properties"]["signal_summary"]["maxLength"] == 500


def test_routing():
    assert should_attempt_patch("logic_defect") and should_attempt_patch("spec_or_config_mismatch")
    assert route_for(FailureClass.TEST_HARNESS_OR_FLAKY) == "retry"
    assert route_for(FailureClass.ENV_OR_DEPENDENCY) == "retry"


# ---------- normalization ----------

def test_normalize_ansi_ts_uuid_hex_lines():
    raw = ("\x1b[31mERROR\x1b[0m 2026-12-13T10:00:00.123Z job 123e4567-e89b-12d3-a456-426614174000\r\n"
           "  sha deadbeefcafe0123 at LINE 42   and line 7")
    assert normalize_text(raw) == "ERROR <TS> job <UUID> sha <HEX> at line <N> and line <N>"
    assert normalize_text("at 2026-12-13 10:00:00+05:30 done") == "at <TS> done"


def test_normalize_ids_and_temp_paths():
    t = normalize_text("run_8f3a2 lease_77ab idem_9c1d /tmp/pytest-of-x/p0/calc.py /private/var/folders/ab/T/x.py")
    assert t == "<RUN_ID> <LEASE_ID> <IDEM_KEY> <TMP_PATH> <TMP_PATH>"
    assert normalize_text("in run_remote") == "in run_remote"  # code names are not ids


def test_strip_noise_keeps_lines():
    assert strip_noise("\x1b[1m2026-12-13T10:00:00Z boom\x1b[0m\r\nnext  ") == " boom\nnext"


# ---------- signature hash ----------

LOC = FailureLocation(file="app/calc.py", line=10, symbol="add")


def test_hash_shape_and_digest_len():
    h = compute_signature_hash(FailureClass.LOGIC_DEFECT, LOC, "AssertionError", ["app/calc.py:10 in add"])
    assert len(h) == 16 and all(c in "0123456789abcdef" for c in h)
    assert len(compute_signature_hash("logic_defect", LOC, "x", [], digest_len=32)) == 32


def test_hash_stable_across_run_id_timestamp_and_line():
    a = compute_signature_hash(
        "logic_defect", FailureLocation(file="./app/calc.py", line=10, symbol="add"),
        "run_1a2b at 2026-12-13T10:00:00Z: KeyError 'x' at line 10",
        ['File "app/calc.py", line 10, in add', "tests/test_calc.py:5 in test_add"])
    b = compute_signature_hash(
        "logic_defect", {"file": "app/calc.py", "line": 99, "symbol": "add"},
        "run_9z8y at 2027-01-01T00:00:01Z: KeyError 'x' at line 99",
        ['File "app/calc.py", line 99, in add', "tests/test_calc.py:77 in test_add"])
    assert a == b
    assert a != compute_signature_hash("env_or_dependency", LOC, "run_1a2b: KeyError 'x' at line 10", [])
    assert a != compute_signature_hash("logic_defect", LOC, "KeyError 'y'", [])


def test_hash_uses_only_first_five_frames():
    base = [f"f.py:{i} in fn{i}" for i in range(5)]
    assert compute_signature_hash("logic_defect", LOC, "s", base + ["x in a"]) == \
        compute_signature_hash("logic_defect", LOC, "s", base + ["y in b"])


# ---------- lstrip("./") fix ----------

def test_canonical_file_keeps_dot_dirs():
    assert canonical_file(".github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert canonical_file("./app/x.py") == "app/x.py"
    assert canonical_file("././app/x.py") == "app/x.py"
    assert canonical_file(".env") == ".env"
    assert ".github/workflows/ci.yml".lstrip("./") == "github/workflows/ci.yml"  # the bug being fixed


def test_dot_dir_changes_hash_vs_mangled_path():
    gh = compute_signature_hash("spec_or_config_mismatch", {"file": ".github/workflows/ci.yml", "symbol": "job"}, "s", [])
    mangled = compute_signature_hash("spec_or_config_mismatch", {"file": "github/workflows/ci.yml", "symbol": "job"}, "s", [])
    dot = compute_signature_hash("spec_or_config_mismatch", {"file": "./.github/workflows/ci.yml", "symbol": "job"}, "s", [])
    assert gh != mangled and gh == dot


# ---------- extractor ----------

PYTEST_FAIL = """\x1b[1m============================= test session starts ==============================\x1b[0m
collected 1 item

tests/test_calc.py F                                                     [100%]

=================================== FAILURES ===================================
___________________________________ test_add ___________________________________

    def test_add():
>       assert add(1, 2) == 3

tests/test_calc.py:5:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

a = 1, b = 2

    def add(a, b):
>       raise ValueError("bad sum for run_4f2a1 at 2026-12-13T10:00:00Z")
E       ValueError: bad sum for run_4f2a1 at 2026-12-13T10:00:00Z

/home/runner/work/calc/calc/app/calc.py:2: ValueError
=========================== short test summary info ============================
FAILED tests/test_calc.py::test_add - ValueError: bad sum for run_4f2a1 at 2026-12-13T10:00:00Z
============================== 1 failed in 0.01s ===============================
"""

TRACEBACK = """Traceback (most recent call last):
  File "/home/runner/work/calc/calc/app/main.py", line 10, in <module>
    run()
  File "/home/runner/work/calc/calc/app/main.py", line 7, in run
    total = add(1, 2)
  File "/usr/lib/python3.11/site-packages/lib/x.py", line 3, in helper
  File "/home/runner/work/calc/calc/app/calc.py", line 2, in add
    raise ValueError("bad")
ValueError: bad
"""


def test_build_payload_from_pytest():
    p = build_payload(PYTEST_FAIL, repo="acme/calc", base_sha=SHA, run_id="run_1")
    assert p.failure_class is FailureClass.LOGIC_DEFECT
    assert p.target == "tests/test_calc.py::test_add"
    assert p.location.file == "tests/test_calc.py" and p.location.symbol == "test_add"
    assert p.signal_summary.startswith("ValueError: bad sum")
    assert p.idempotency_key == make_idempotency_key("acme/calc", SHA, p.signature_hash)
    assert p.lease_id == "lease_run_1"
    DiagnosticTriagePayload.model_validate(json.loads(p.model_dump_json()))  # round-trips
    again = build_payload(PYTEST_FAIL.replace("run_4f2a1", "run_77c0d").replace("10:00:00", "11:22:33"),
                          repo="acme/calc", base_sha=SHA, run_id="run_2")
    assert again.signature_hash == p.signature_hash


def test_build_payload_from_traceback_frames():
    t = triage_output(TRACEBACK)
    assert t.location.file == "app/calc.py" and t.location.line == 2 and t.location.symbol == "add"
    assert t.frames[0] == "app/calc.py:2 in add" and all("site-packages" not in f for f in t.frames)
    assert t.signal_summary == "ValueError: bad"


@pytest.mark.parametrize("text,want", [
    ("ModuleNotFoundError: No module named 'requests'", FailureClass.ENV_OR_DEPENDENCY),
    ("bash: ruff: command not found", FailureClass.ENV_OR_DEPENDENCY),
    ("TimeoutError: test exceeded 30s", FailureClass.TEST_HARNESS_OR_FLAKY),
    ("fixture 'db' not found", FailureClass.TEST_HARNESS_OR_FLAKY),
    ("KeyError: 'DATABASE_URL'", FailureClass.SPEC_OR_CONFIG_MISMATCH),
    ("pydantic_core._pydantic_core.ValidationError: 1 validation error", FailureClass.SPEC_OR_CONFIG_MISMATCH),
    ("AssertionError: assert add(1, 2) == 3", FailureClass.LOGIC_DEFECT),
])
def test_classify(text, want):
    assert classify(text) is want


def test_target_command_only_runs_node_ids(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("")
    assert target_command("tests/test_a.py::test_x", str(tmp_path)).endswith("-m pytest -q tests/test_a.py::test_x")
    assert target_command("tests/test_missing.py::t", str(tmp_path)) == ""
    assert target_command("rm -rf / ; echo", str(tmp_path)) == ""
    assert target_command("../x.py::t", str(tmp_path)) == ""


# ---------- lease store ----------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_lease_store(kind, tmp_path):
    clock = Clock()
    s = MemoryLeaseStore(clock) if kind == "memory" else SQLiteLeaseStore(str(tmp_path / "l.db"), clock)
    assert s.acquire("lease_a1", "idem_k1", ttl_s=60)
    assert not s.acquire("lease_b1", "idem_k1", ttl_s=60)  # same failure already in flight
    assert s.is_active("lease_a1", "idem_k1") and not s.is_active("lease_a1", "idem_other")
    clock.t += 61
    assert not s.is_active("lease_a1", "idem_k1")
    assert s.acquire("lease_b1", "idem_k1", ttl_s=60)  # expired lease no longer blocks
    s.release("lease_b1")
    assert not s.is_active("lease_b1", "idem_k1")
    assert s.incr_attempts("sig") == 1 and s.incr_attempts("sig") == 2 and s.get_attempts("sig") == 2


def test_redis_is_optional(monkeypatch, tmp_path):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")  # nothing listens there
    monkeypatch.setenv("BUGFIXER_LEASE_DB", str(tmp_path / "leases.db"))
    assert isinstance(get_lease_store(), SQLiteLeaseStore)
    monkeypatch.delenv("REDIS_URL")
    assert isinstance(get_lease_store(), SQLiteLeaseStore)


# ---------- gate ----------

class FakeWorkspace:
    def __init__(self, results=None, apply_ok=True, clean=True):
        self.path = "/nonexistent/fake-wt"
        self.results = results or {}
        self.apply_ok, self.clean = apply_ok, clean
        self.prepared, self.applied, self.reverted, self.commands = None, [], [], []

    def prepare(self, base_sha):
        self.prepared = base_sha

    def apply(self, diff):
        if not self.apply_ok:
            return False, "patch_does_not_apply: corrupt patch"
        self.applied.append(diff)
        return True, "applied"

    def revert(self, diff):
        self.reverted.append(diff)

    def run(self, command):
        self.commands.append(command)
        return self.results.get(command, (0, "ok"))

    def is_clean(self):
        return self.clean

    def cleanup(self):
        pass


@pytest.fixture
def leased():
    store = MemoryLeaseStore()
    p = build_payload(PYTEST_FAIL, repo="acme/calc", base_sha=SHA, run_id="run_1")
    assert store.acquire(p.lease_id, p.idempotency_key)
    return store, p


CFG = GateConfig(lint_cmd="lint", typecheck_cmd="types", regression_cmd="pytest -q")


def test_gate_pass(leased):
    store, p = leased
    ws = FakeWorkspace()
    r = run_gate([CandidateFix(p, "diff")], store, ws, SHA, CFG)
    assert r.state is GateState.PASS and r.passed and r.tree_clean
    assert ws.prepared == SHA and ws.commands == ["lint", "types", "pytest -q"]
    assert r.items[0].status == "passed" and store.get_attempts(p.signature_hash) == 0


def test_gate_quarantines_repeat_signature(leased):
    store, p = leased
    noisy = "\x1b[31m" + PYTEST_FAIL.replace("run_4f2a1", "run_0b9e8").replace("2026-12-13T10:00:00Z", "2026-12-14T08:01:02Z")
    ws = FakeWorkspace({"pytest -q": (1, noisy)})
    r = run_gate([CandidateFix(p, "diff")], store, ws, SHA, CFG)
    assert r.state is GateState.QUARANTINED and not r.passed
    assert r.items[0].status == "quarantined" and r.items[0].reason == "repeat_signature"
    assert r.items[0].attempts == 1 and ws.reverted == ["diff"]


def test_gate_retry_on_new_failure_then_quarantine_when_attempts_exhausted(leased):
    store, p = leased
    ws = FakeWorkspace({"pytest -q": (1, "FAILED tests/test_other.py::test_mul - assert 6 == 5")})
    r1 = run_gate([CandidateFix(p, "diff")], store, ws, SHA, CFG)
    assert r1.state is GateState.RETRY_SCHEDULED and r1.items[0].reason == "check_failed"
    r2 = run_gate([CandidateFix(p, "diff")], store, ws, SHA, CFG)
    assert r2.state is GateState.QUARANTINED and r2.items[0].attempts == 2
    assert "attempts_exhausted" in r2.items[0].reason


def test_gate_noop_on_expired_lease():
    clock = Clock()
    store = MemoryLeaseStore(clock)
    p = build_payload(PYTEST_FAIL, repo="acme/calc", base_sha=SHA, run_id="run_1")
    store.acquire(p.lease_id, p.idempotency_key, ttl_s=10)
    clock.t += 11
    ws = FakeWorkspace()
    r = run_gate([CandidateFix(p, "diff")], store, ws, SHA, CFG)
    assert r.state is GateState.NOOP and r.reason.startswith("lease_expired")
    assert ws.prepared is None and ws.commands == [] and store.get_attempts(p.signature_hash) == 0


def test_gate_noop_when_base_moved(leased):
    store, p = leased
    r = run_gate([CandidateFix(p, "diff")], store, FakeWorkspace(), "b" * 40, CFG)
    assert r.state is GateState.NOOP and r.reason.startswith("stale_base_sha")
    r = run_gate([CandidateFix(p, "diff")], store, FakeWorkspace(), SHA, CFG, refresh_base_sha=lambda: "c" * 40)
    assert r.state is GateState.NOOP  # moved while checks ran -> no PR


def test_gate_requires_clean_tree_and_zero_exits(leased):
    store, p = leased
    assert run_gate([CandidateFix(p, "d")], store, FakeWorkspace(clean=False), SHA, CFG).reason == "worktree_not_clean"
    r = run_gate([CandidateFix(p, "d")], store, FakeWorkspace({"lint": (1, "E501")}), SHA, CFG)
    assert r.state is not GateState.PASS and r.items[0].reason.startswith("tier1_lint_failed")
    r = run_gate([CandidateFix(p, "d")], store, FakeWorkspace(apply_ok=False), SHA, CFG)
    assert r.state is not GateState.PASS and r.items[0].reason.startswith("patch_does_not_apply")


# ---------- real git: gated_verify_patch ----------

def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def calc_repo(tmp_path):
    r = tmp_path / "calc"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


CHECK = f"{PY} -m pytest -q -p no:cacheprovider"
FIX = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
NOT_A_FIX = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,3 @@\n def add(a, b):\n+    # looked at it\n     return a - b\n"


def _pre_patch_output(repo):
    return subprocess.run(CHECK, shell=True, cwd=repo, capture_output=True, text=True).stdout


def test_gated_verify_pass_commits_fix_branch(calc_repo, tmp_path):
    store = SQLiteLeaseStore(str(tmp_path / "l.db"))
    g = pr_runner.gated_verify_patch(str(calc_repo), "main", FIX, "bugfixer/x", CHECK, repo="acme/calc",
                                     run_id="run_1", error_text=_pre_patch_output(calc_repo), lease_store=store)
    assert g.verify.ok and g.gate.state is GateState.PASS, g.verify.test_result
    assert g.verify.test_result.startswith("passed") and g.verify.changed_files == ["calc.py"]
    assert "return a + b" in git(calc_repo, "show", "bugfixer/x:calc.py")
    assert len(git(calc_repo, "worktree", "list").strip().splitlines()) == 1
    assert not store.is_active(g.payload.lease_id, g.payload.idempotency_key)  # lease released


def test_gated_verify_quarantines_patch_that_does_not_fix(calc_repo, tmp_path):
    store = SQLiteLeaseStore(str(tmp_path / "l.db"))
    g = pr_runner.gated_verify_patch(str(calc_repo), "main", NOT_A_FIX, "bugfixer/x", CHECK, repo="acme/calc",
                                     run_id="run_1", error_text=_pre_patch_output(calc_repo), lease_store=store)
    assert not g.verify.ok and g.gate.state is GateState.QUARANTINED
    assert g.verify.reason == "check_failed;quarantined:repeat_signature"
    assert "bugfixer/x" not in git(calc_repo, "branch", "--list")


def test_gated_verify_noop_when_duplicate_in_flight(calc_repo, tmp_path):
    store = SQLiteLeaseStore(str(tmp_path / "l.db"))
    err = _pre_patch_output(calc_repo)
    sha = git(calc_repo, "rev-parse", "HEAD").strip()
    p = build_payload(err, repo="acme/calc", base_sha=sha, run_id="run_other")
    assert store.acquire(p.lease_id, p.idempotency_key)
    g = pr_runner.gated_verify_patch(str(calc_repo), "main", FIX, "bugfixer/x", CHECK, repo="acme/calc",
                                     run_id="run_1", error_text=err, lease_store=store)
    assert not g.verify.ok and g.verify.reason == "noop:duplicate_in_flight"


# ---------- API routing ----------

def test_api_routes_env_failures_away_from_patching(monkeypatch):
    from fastapi.testclient import TestClient

    import app as app_module
    import store as st

    monkeypatch.setenv("XAI_API_KEY", "test-not-a-real-key")
    called = []

    async def fake(**kw):
        called.append(kw)
        raise AssertionError("model must not be called for env failures")

    monkeypatch.setattr(app_module, "generate_fix_with_grok", fake)
    c = TestClient(app_module.app)
    h = {"X-Access-Key": st.mint_key("79")}
    r = c.post("/api/runs", headers=h, json={"repo": "o/r", "branch": "main",
                                             "error_log": "ModuleNotFoundError: No module named 'requests'"})
    d = c.get(f"/api/runs/{r.json()['run_id']}", headers=h).json()
    assert d["status"] == "skipped" and d["reason"] == "triage_routed:retry:env_or_dependency"
    assert called == []
