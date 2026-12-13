"""Build a DiagnosticTriagePayload from pytest / Python traceback / CI log output."""
import re
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence

from .models import DiagnosticTriagePayload, FailureClass, FailureLocation, RetryPolicy
from .signature import (
    ANSI_RE,
    canonical_file,
    compute_signature_hash,
    make_idempotency_key,
    strip_noise,
)

PY_FRAME_RE = re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d+), in (?P<func>[^\s]+)')
PYTEST_FRAME_RE = re.compile(r"^(?P<file>[^\s:]+\.py):(?P<line>\d+): in (?P<func>[^\s]+)", re.M)
PYTEST_LOC_RE = re.compile(r"^(?P<file>[^\s:]+\.py):(?P<line>\d+): (?P<exc>[A-Za-z_][\w.]*)\s*$", re.M)
FAILED_RE = re.compile(r"^(?:FAILED|ERROR)\s+(?P<node>[^\s]+?\.py(?:::[^\s]+)?)(?:\s+-\s+(?P<msg>.*))?$", re.M)
EXC_RE = re.compile(
    r"^(?:E\s+)?(?P<exc>(?:[A-Za-z_][\w]*\.)*[A-Za-z_]\w*(?:Error|Exception|Exit|Interrupt|Failure|Failed|Warning))"
    r"(?::\s*(?P<msg>.*))?$",
    re.M,
)
E_LINE_RE = re.compile(r"^E\s+(?P<msg>.+)$", re.M)

# Absolute prefixes of common CI checkouts, stripped so paths compare across machines.
CI_ROOT_RES = [
    re.compile(r"^/home/runner/work/[^/]+/[^/]+/"),
    re.compile(r"^/github/workspace/"),
    re.compile(r"^/builds/[^/]+/[^/]+/"),
    re.compile(r"^(?:/private)?/(?:tmp|var/folders)/.*?/(?:repo|wt)/"),
]
NON_APP_FRAME = ("site-packages/", "dist-packages/", "/lib/python", "<frozen", "_pytest/", "pluggy/", "<string>")

ENV_PATTERNS = [
    r"\bModuleNotFoundError\b", r"\bImportError\b", r"No module named", r"command not found",
    r"\bConnectionRefusedError\b", r"Could not resolve host", r"Name or service not known",
    r"\bPermissionError\b", r"No space left on device", r"Could not find a version that satisfies",
    r"\bOSError: \[Errno", r"\bFileNotFoundError: \[Errno 2\] No such file or directory: '[^']*(?:bin|lib)/",
    r"ERESOLVE|ENOENT|EACCES",
]
FLAKY_PATTERNS = [
    r"\bTimeoutError\b", r"\btimed out\b", r"\bTimeout\b", r"fixture '[^']+' not found", r"INTERNALERROR",
    r"\bflaky\b", r"worker '?gw\d+'? crashed", r"\bConnectionResetError\b", r"\bBrokenPipeError\b",
    r"Event loop is closed",
]
CONFIG_PATTERNS = [
    r"\bValidationError\b", r"environment variable", r"\bis not set\b", r"KeyError: '[A-Z][A-Z0-9_]+'",
    r"\bImproperlyConfigured\b", r"\bconfig(?:uration)? (?:error|invalid|missing)", r"\byaml\.\w*Error\b",
    r"\bTOMLDecodeError\b", r"\bJSONDecodeError\b.*\b(?:config|settings)\b", r"missing required (?:setting|option|key)",
]
CONFIG_FILE_RE = re.compile(r"\.(?:ya?ml|toml|ini|cfg|env|json)$")


@dataclass
class Triage:
    failure_class: FailureClass
    location: FailureLocation
    signal_summary: str
    frames: List[str] = field(default_factory=list)
    target: str = ""


def relativize(path: str, roots: Sequence[str] = ()) -> str:
    p = (path or "").strip().replace("\\", "/")
    for root in roots:
        r = (root or "").replace("\\", "/").rstrip("/")
        if r and p.startswith(r + "/"):
            p = p[len(r) + 1:]
            break
    else:
        for rx in CI_ROOT_RES:
            p2 = rx.sub("", p, count=1)
            if p2 != p:
                p = p2
                break
    return canonical_file(p)


def _frames(text: str, roots: Sequence[str]) -> list[tuple[str, int, str]]:
    found: list[tuple[int, str, int, str]] = []
    for m in PY_FRAME_RE.finditer(text):
        found.append((m.start(), m.group("file"), int(m.group("line")), m.group("func")))
    for m in PYTEST_FRAME_RE.finditer(text):
        found.append((m.start(), m.group("file"), int(m.group("line")), m.group("func")))
    found.sort()
    out = []
    for _, f, line, func in found:
        if any(x in f for x in NON_APP_FRAME):
            continue
        out.append((relativize(f, roots), line, func))
    out.reverse()  # innermost (most relevant) first
    dedup, seen = [], set()
    for fr in out:
        if fr not in seen:
            seen.add(fr)
            dedup.append(fr)
    return dedup


def classify(text: str, location_file: str = "") -> FailureClass:
    for rx in ENV_PATTERNS:
        if re.search(rx, text):
            return FailureClass.ENV_OR_DEPENDENCY
    for rx in FLAKY_PATTERNS:
        if re.search(rx, text, re.I):
            return FailureClass.TEST_HARNESS_OR_FLAKY
    for rx in CONFIG_PATTERNS:
        if re.search(rx, text, re.I):
            return FailureClass.SPEC_OR_CONFIG_MISMATCH
    if CONFIG_FILE_RE.search(location_file or ""):
        return FailureClass.SPEC_OR_CONFIG_MISMATCH
    return FailureClass.LOGIC_DEFECT


def _signal(text: str) -> str:
    excs = list(EXC_RE.finditer(text))
    if excs:
        m = excs[-1]
        msg = (m.group("msg") or "").strip()
        if not msg:
            # pytest prints "E   assert 2 == 3" above the bare exception name
            elines = [e.group("msg").strip() for e in E_LINE_RE.finditer(text[: m.start()])]
            elines = [e for e in elines if not EXC_RE.match(e)]
            msg = elines[-1] if elines else ""
        s = f"{m.group('exc')}: {msg}" if msg else m.group("exc")
    else:
        fm = [m for m in FAILED_RE.finditer(text) if m.group("msg")]
        if fm:
            s = fm[-1].group("msg").strip()
        else:
            elines = [e.group("msg").strip() for e in E_LINE_RE.finditer(text)]
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            s = elines[-1] if elines else (lines[-1] if lines else "unknown failure")
    return s[:500]


def triage_output(output: str, roots: Sequence[str] = (), target: str = "",
                  failure_class: Optional[FailureClass] = None) -> Triage:
    text = strip_noise(ANSI_RE.sub("", output or ""))
    frames = _frames(text, roots)
    failed = list(FAILED_RE.finditer(text))
    node = failed[0].group("node") if failed else ""
    if frames:
        f, line, func = frames[0]
        location = FailureLocation(file=f or "<unknown>", line=max(1, line), symbol=func or "<module>")
    elif node:
        f, _, sym = node.partition("::")
        location = FailureLocation(file=relativize(f, roots) or "<unknown>", line=1, symbol=sym.split("::")[-1] or "<module>")
    else:
        lm = PYTEST_LOC_RE.search(text)
        if lm:
            location = FailureLocation(file=relativize(lm.group("file"), roots), line=max(1, int(lm.group("line"))), symbol="<module>")
        else:
            location = FailureLocation(file="<unknown>", line=1, symbol="<module>")
    fc = FailureClass(failure_class) if failure_class else classify(text, location.file)
    frame_strs = [f"{f}:{line} in {func}" for f, line, func in frames[:8]]
    return Triage(fc, location, _signal(text), frame_strs, target or (relativize(node, roots) if node else ""))


def signature_of(t: Triage) -> str:
    return compute_signature_hash(t.failure_class, t.location, t.signal_summary, t.frames)


def build_payload(
    output: str,
    *,
    repo: str,
    base_sha: str,
    run_id: str,
    lease_id: str = "",
    target: str = "",
    exit_code: int = 1,
    retry_policy: Optional[RetryPolicy] = None,
    roots: Sequence[str] = (),
    failure_class: Optional[FailureClass] = None,
) -> DiagnosticTriagePayload:
    t = triage_output(output, roots=roots, target=target, failure_class=failure_class)
    sig = signature_of(t)
    return DiagnosticTriagePayload(
        run_id=run_id,
        repo=repo,
        base_sha=base_sha.lower(),
        lease_id=lease_id or f"lease_{run_id}",
        idempotency_key=make_idempotency_key(repo, base_sha, sig),
        signature_hash=sig,
        failure_class=t.failure_class,
        target=t.target,
        exit_code=exit_code,
        location=t.location,
        signal_summary=t.signal_summary,
        frames=t.frames,
        retry_policy=retry_policy or RetryPolicy(),
    )
