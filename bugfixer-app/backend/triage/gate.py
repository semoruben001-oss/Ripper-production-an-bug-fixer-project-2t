"""Batch verification gate. A PR may only be opened when this returns PASS.

1. Fence: every item's lease is still active and its idempotency_key matches the current base_sha.
   Otherwise: clean NOOP (nothing touched, no attempt counted).
2. Prepare a clean, isolated worktree at base_sha (untracked artifacts cleared).
3. Apply the candidate diffs, run tier 1 scoped checks (lint, type-check, each item's target test).
   Output is stripped of ANSI/timestamp noise.
4. Confirm each pre-patch signature_hash no longer reproduces; run tier 2 (broader regression suite).
   Items that still emit their prior signature or fail are rolled back / quarantined and their
   attempt counter is incremented.
5. PASS only if zero items failed, the tree is clean and every exit code was 0. Otherwise
   QUARANTINED (any item quarantined) or RETRY_SCHEDULED. No PR on anything but PASS.
"""
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, List, Optional, Protocol, Sequence

from .extract import signature_of, triage_output
from .lease import LeaseStore
from .models import DiagnosticTriagePayload
from .signature import make_idempotency_key, strip_noise

CHECK_TIMEOUT = int(os.getenv("BUGFIXER_CHECK_TIMEOUT", "600"))
NODE_ID_RE = re.compile(r"^[A-Za-z0-9_./-]+\.py(?:::[A-Za-z0-9_\[\]./:-]+)?$")
# Tool caches that never count as "dirty tree".
IGNORABLE_UNTRACKED = re.compile(r"(?:^|/)(?:__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.tox|"
                                 r"\.coverage[^/]*|node_modules|\.cache)(?:/|$)|\.pyc$")


class GateState(str, Enum):
    PASS = "PASS"
    QUARANTINED = "QUARANTINED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    NOOP = "NOOP"


@dataclass
class CandidateFix:
    payload: DiagnosticTriagePayload
    diff: str


@dataclass
class ItemOutcome:
    run_id: str
    signature_hash: str
    status: str = "passed"  # passed | quarantined | retry
    reason: str = ""
    attempts: int = 0


@dataclass
class GateConfig:
    lint_cmd: str = ""
    typecheck_cmd: str = ""
    regression_cmd: str = ""
    run_target_tests: bool = True

    @classmethod
    def from_env(cls, regression_cmd: str = "") -> "GateConfig":
        return cls(
            lint_cmd=os.getenv("BUGFIXER_LINT_CMD", "").strip(),
            typecheck_cmd=os.getenv("BUGFIXER_TYPECHECK_CMD", "").strip(),
            regression_cmd=regression_cmd,
        )


@dataclass
class GateResult:
    state: GateState
    reason: str
    items: List[ItemOutcome] = field(default_factory=list)
    log: List[str] = field(default_factory=list)
    regression_output: str = ""
    regression_exit: Optional[int] = None
    tree_clean: bool = False

    @property
    def passed(self) -> bool:
        return self.state is GateState.PASS


class Workspace(Protocol):
    path: str

    def prepare(self, base_sha: str) -> None: ...
    def apply(self, diff: str) -> tuple[bool, str]: ...
    def revert(self, diff: str) -> None: ...
    def run(self, command: str) -> tuple[int, str]: ...
    def is_clean(self) -> bool: ...
    def cleanup(self) -> None: ...


class GateWorkspaceError(RuntimeError):
    pass


def _git(args: list[str], cwd: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)


class GitWorkspace:
    """Detached git worktree at base_sha inside a temp dir. Patch files live outside the tree."""

    def __init__(self, repo_path: str, before_run: Optional[Callable[[str], tuple[dict, str]]] = None,
                 timeout: int = CHECK_TIMEOUT):
        self.repo_path = repo_path
        self.before_run = before_run
        self.timeout = timeout
        self.tmp = ""
        self.path = ""
        self.env: Optional[dict] = None
        self.note = ""
        self.allowed: set[str] = set()
        self._n = 0

    def prepare(self, base_sha: str) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bugfixer-gate-")
        self.path = os.path.join(self.tmp, "wt")
        add = _git(["-C", self.repo_path, "worktree", "add", "--detach", "--force", self.path, base_sha], self.repo_path)
        if add.returncode != 0:
            raise GateWorkspaceError("worktree_add_failed: " + (add.stderr or "")[-500:])
        _git(["reset", "--hard", "-q", base_sha], self.path)
        _git(["clean", "-ffdxq"], self.path)
        if self.before_run is not None:
            self.env, self.note = self.before_run(self.path)

    def _status(self) -> list[tuple[str, str]]:
        st = _git(["status", "--porcelain", "--untracked-files=all"], self.path)
        return [(ln[:2], ln[3:]) for ln in st.stdout.splitlines() if ln.strip()]

    def _patch_file(self, diff: str) -> str:
        self._n += 1
        p = os.path.join(self.tmp, f"candidate-{self._n}.patch")
        Path(p).write_text(diff if diff.endswith("\n") else diff + "\n")
        return p

    def apply(self, diff: str) -> tuple[bool, str]:
        if not (diff or "").strip():
            return False, "empty_patch"
        pf = self._patch_file(diff)
        chk = _git(["apply", "--check", "--whitespace=nowarn", pf], self.path)
        if chk.returncode != 0:
            return False, "patch_does_not_apply: " + (chk.stderr or "")[-1000:]
        ap = _git(["apply", "--whitespace=nowarn", pf], self.path)
        if ap.returncode != 0:
            return False, "patch_apply_failed: " + (ap.stderr or "")[-1000:]
        self.allowed |= {p for _, p in self._status()}
        return True, "applied"

    def revert(self, diff: str) -> None:
        pf = self._patch_file(diff)
        _git(["apply", "-R", "--whitespace=nowarn", pf], self.path)

    def run(self, command: str) -> tuple[int, str]:
        try:
            r = subprocess.run(command, cwd=self.path, shell=True, capture_output=True, text=True,
                               timeout=self.timeout, env=self.env)
            return r.returncode, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired:
            return 124, f"check timed out after {self.timeout}s"

    def is_clean(self) -> bool:
        for code, p in self._status():
            if "U" in code or code in ("AA", "DD"):
                return False  # unresolved conflict
            if p.endswith((".rej", ".orig")):
                return False  # leftover patch rejects
            if code == "??" and p not in self.allowed and not IGNORABLE_UNTRACKED.search(p):
                return False  # artifact created by the checks
        return True

    def changed_files(self) -> list[str]:
        return [p for _, p in self._status() if not IGNORABLE_UNTRACKED.search(p)]

    def commit(self, message: str) -> str:
        for _, p in self._status():
            if not IGNORABLE_UNTRACKED.search(p):
                _git(["add", "-A", "--", p], self.path)
        c = _git(["-c", "user.name=Bug Fixer", "-c", "user.email=bugfixer@local", "commit", "-q", "-m", message],
                 self.path)
        if c.returncode != 0:
            raise GateWorkspaceError("commit_failed: " + (c.stderr or "")[-500:])
        return _git(["rev-parse", "HEAD"], self.path).stdout.strip()

    def cleanup(self) -> None:
        if self.path:
            _git(["-C", self.repo_path, "worktree", "remove", "--force", self.path], self.repo_path)
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)
        _git(["-C", self.repo_path, "worktree", "prune"], self.repo_path)


def target_command(target: str, workspace_path: str = "") -> str:
    """pytest command for a payload target node id. Never runs free-form text from a log."""
    t = (target or "").strip()
    if not t or not NODE_ID_RE.match(t) or ".." in t.split("::")[0]:
        return ""
    if workspace_path and not (Path(workspace_path) / t.split("::")[0]).is_file():
        return ""
    return f"{shlex.quote(sys.executable)} -m pytest -q " + shlex.quote(t)


def _sha_matches(a: str, b: str) -> bool:
    a, b = (a or "").lower(), (b or "").lower()
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def check_fence(item: DiagnosticTriagePayload, store: LeaseStore, current_base_sha: str) -> str:
    """'' when the lease/idempotency fence holds, else the no-op reason."""
    if not _sha_matches(item.base_sha, current_base_sha):
        return "stale_base_sha"
    if item.idempotency_key != make_idempotency_key(item.repo, item.base_sha, item.signature_hash):
        return "idempotency_key_mismatch"
    if not store.is_active(item.lease_id, item.idempotency_key):
        return "lease_expired"
    return ""


def _reproduces(output: str, item: DiagnosticTriagePayload, roots: Sequence[str]) -> bool:
    t = triage_output(output, roots=roots, failure_class=item.failure_class)
    return signature_of(t) == item.signature_hash


def run_gate(
    candidates: Sequence[CandidateFix],
    store: LeaseStore,
    workspace: Workspace,
    current_base_sha: str,
    config: GateConfig,
    refresh_base_sha: Optional[Callable[[], str]] = None,
) -> GateResult:
    """Run the 5-step gate. The caller owns workspace.cleanup() (it may commit on PASS first)."""
    if not candidates:
        return GateResult(GateState.NOOP, "no_candidates")

    # 1. lease + idempotency fence
    for c in candidates:
        why = check_fence(c.payload, store, current_base_sha)
        if why:
            return GateResult(GateState.NOOP, f"{why}:{c.payload.run_id}")

    res = GateResult(GateState.RETRY_SCHEDULED, "")
    outcomes = {id(c): ItemOutcome(c.payload.run_id, c.payload.signature_hash) for c in candidates}
    repeat: set[int] = set()
    exit_codes: list[int] = []

    def fail(c: CandidateFix, reason: str, is_repeat: bool = False) -> None:
        o = outcomes[id(c)]
        if o.status == "passed":
            o.status, o.reason = "retry", reason
        if is_repeat:
            repeat.add(id(c))
            o.reason = reason

    # 2. clean isolated worktree at base_sha
    try:
        workspace.prepare(current_base_sha)
    except GateWorkspaceError as e:
        res.reason = str(e).split(":")[0]
        res.log.append(str(e))
        return res
    roots = [workspace.path]

    # 3. apply diffs + tier 1
    applied = []
    for c in candidates:
        ok, msg = workspace.apply(c.diff)
        res.log.append(f"apply {c.payload.run_id}: {msg.splitlines()[0] if msg else ''}")
        if ok:
            applied.append(c)
        else:
            fail(c, msg.split(":")[0])
            exit_codes.append(1)

    for name, cmd in (("lint", config.lint_cmd), ("typecheck", config.typecheck_cmd)):
        if not cmd or not applied:
            res.log.append(f"tier1 {name}: skipped")
            continue
        code, out = workspace.run(cmd)
        exit_codes.append(code)
        res.log.append(f"tier1 {name}: exit {code}\n{strip_noise(out)[-2000:]}")
        if code != 0:
            for c in applied:
                fail(c, f"tier1_{name}_failed")

    if config.run_target_tests:
        for c in applied:
            cmd = target_command(c.payload.target, workspace.path)
            if not cmd:
                continue
            code, out = workspace.run(cmd)
            out = strip_noise(out)
            if code != 0 and ("No module named pytest" in out or code == 127):
                res.log.append(f"tier1 target {c.payload.target}: skipped (pytest not installed)")
                continue
            exit_codes.append(code)
            res.log.append(f"tier1 target {c.payload.target}: exit {code}")
            if code != 0:
                if _reproduces(out, c.payload, roots):
                    fail(c, "repeat_signature", is_repeat=True)
                else:
                    fail(c, "target_test_failed")

    # 4. prior signature must be gone + tier 2 regression suite
    still_ok = [c for c in applied if outcomes[id(c)].status == "passed"]
    if config.regression_cmd and applied:
        code, out = workspace.run(config.regression_cmd)
        out = strip_noise(out)
        exit_codes.append(code)
        res.regression_exit, res.regression_output = code, out
        res.log.append(f"tier2 regression: exit {code}")
        if code != 0:
            for c in applied:
                if _reproduces(out, c.payload, roots):
                    fail(c, "repeat_signature", is_repeat=True)
                elif any(c is s for s in still_ok):
                    fail(c, "check_failed")

    failed = [c for c in candidates if outcomes[id(c)].status != "passed"]
    for c in failed:
        o = outcomes[id(c)]
        if c in applied:
            workspace.revert(c.diff)  # roll back
        o.attempts = store.incr_attempts(c.payload.signature_hash)
        pol = c.payload.retry_policy
        if id(c) in repeat and pol.quarantine_on_repeat_sig:
            o.status = "quarantined"
        elif o.attempts >= pol.max_patch_attempts:
            o.status, o.reason = "quarantined", (o.reason + ";attempts_exhausted").lstrip(";")
        else:
            o.status = "retry"

    # 5. decision
    res.items = list(outcomes.values())
    res.tree_clean = workspace.is_clean() if not failed else False
    if any(o.status == "quarantined" for o in res.items):
        res.state = GateState.QUARANTINED
        res.reason = next(o.reason for o in res.items if o.status == "quarantined")
    elif failed:
        res.state, res.reason = GateState.RETRY_SCHEDULED, outcomes[id(failed[0])].reason
    elif not res.tree_clean:
        res.state, res.reason = GateState.RETRY_SCHEDULED, "worktree_not_clean"
    elif any(code != 0 for code in exit_codes):
        res.state, res.reason = GateState.RETRY_SCHEDULED, "nonzero_exit"
    else:
        # re-check the fence: the lease may have expired or the base moved while checks ran
        latest = refresh_base_sha() if refresh_base_sha else current_base_sha
        for c in candidates:
            why = check_fence(c.payload, store, latest or "")
            if why:
                return GateResult(GateState.NOOP, f"{why}:{c.payload.run_id}", res.items, res.log,
                                  res.regression_output, res.regression_exit, res.tree_clean)
        res.state, res.reason = GateState.PASS, "verified"
    return res
