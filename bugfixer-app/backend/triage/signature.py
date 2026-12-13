"""Signature normalization and hashing.

The same root cause must hash the same across runs: run/lease ids, timestamps, UUIDs, hex
tokens, temp paths and line numbers are replaced with fixed placeholders before hashing.
"""
import hashlib
import json
import re
from typing import Any, Mapping, Sequence

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
HEX_TOKEN_RE = re.compile(r"\b[0-9a-fA-F]{12,64}\b")
LINE_REF_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
WHITESPACE_RE = re.compile(r"\s+")

# run_/lease_/idem_ identifiers. They must contain a digit, so code names such as run_remote stay intact.
RUN_ID_RE = re.compile(r"\brun_(?=[A-Za-z0-9-]*\d)[A-Za-z0-9-]+\b")
LEASE_ID_RE = re.compile(r"\blease_(?=[A-Za-z0-9-]*\d)[A-Za-z0-9-]+\b")
IDEM_RE = re.compile(r"\bidem_(?=[A-Za-z0-9-]*\d)[A-Za-z0-9-]+\b")
TMP_PATH_RE = re.compile(r"(?:/private)?/var/folders/[^\s'\"():,]+|/tmp/[^\s'\"():,]+")


def normalize_text(text: str) -> str:
    """Strip ANSI and replace volatile tokens with placeholders, then collapse whitespace."""
    t = (text or "").replace("\r\n", "\n")
    t = ANSI_RE.sub("", t)
    t = ISO_TS_RE.sub("<TS>", t)
    t = UUID_RE.sub("<UUID>", t)
    t = RUN_ID_RE.sub("<RUN_ID>", t)
    t = LEASE_ID_RE.sub("<LEASE_ID>", t)
    t = IDEM_RE.sub("<IDEM_KEY>", t)
    t = TMP_PATH_RE.sub("<TMP_PATH>", t)
    t = HEX_TOKEN_RE.sub("<HEX>", t)
    t = LINE_REF_RE.sub("line <N>", t)
    t = WHITESPACE_RE.sub(" ", t)
    return t.strip()


def strip_noise(text: str) -> str:
    """Make command output readable/comparable: drop ANSI codes and timestamps, keep line structure."""
    t = (text or "").replace("\r\n", "\n")
    t = ANSI_RE.sub("", t)
    t = ISO_TS_RE.sub("", t)
    return "\n".join(line.rstrip() for line in t.split("\n")).strip("\n")


def canonical_file(path: str) -> str:
    """Repo-relative file path. Strips only literal "./" prefixes.

    The original design used path.lstrip("./"), which removes leading '.' and '/' characters one
    at a time and turns ".github/workflows/ci.yml" into "github/workflows/ci.yml".
    """
    p = (path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p.removeprefix("./")
    return p


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, "")
    return getattr(obj, name, "")


def _frame_core(frame: str) -> str:
    return frame.split(" in ", 1)[1] if " in " in frame else frame


def compute_signature_hash(
    failure_class: Any,
    location: Any,
    signal_summary: str,
    frames: Sequence[str],
    digest_len: int = 16,
) -> str:
    """sha256 over a canonical JSON basis. Line numbers are deliberately left out."""
    fc = getattr(failure_class, "value", failure_class)
    canonical_frames = [normalize_text(_frame_core(f)) for f in list(frames or [])[:5]]
    basis = {
        "failure_class": str(fc),
        "file": canonical_file(str(_field(location, "file") or "")),
        "symbol": normalize_text(str(_field(location, "symbol") or "")),
        "signal_summary": normalize_text(signal_summary or ""),
        "frames": canonical_frames,
    }
    raw = json.dumps(basis, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:digest_len]


def make_idempotency_key(repo: str, base_sha: str, signature_hash: str) -> str:
    """Binds a failure to the exact base commit: if the branch moves, the key no longer matches."""
    basis = f"{(repo or '').strip().lower()}|{(base_sha or '').strip().lower()}|{signature_hash}"
    return "idem_" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
