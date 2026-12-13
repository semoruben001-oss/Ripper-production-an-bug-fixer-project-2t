"""Diagnostic triage: one fingerprinted payload per failure + the pre-PR verification gate.

- models.py     DiagnosticTriagePayload / FailureLocation / RetryPolicy (pydantic) + routing by failure_class
- diagnostic_triage_payload.schema.json   the same contract as JSON Schema (draft 2020-12)
- signature.py  text normalization and the stable signature hash
- extract.py    builds a payload from pytest / traceback / CI output
- lease.py      lease + idempotency fence and attempt counters (memory / SQLite default, Redis only if REDIS_URL)
- gate.py       batch verification gate that must PASS before a PR is opened
"""
from .models import (
    DiagnosticTriagePayload,
    FailureClass,
    FailureLocation,
    RetryPolicy,
    route_for,
    should_attempt_patch,
)
from .signature import canonical_file, compute_signature_hash, normalize_text, strip_noise

__all__ = [
    "DiagnosticTriagePayload",
    "FailureClass",
    "FailureLocation",
    "RetryPolicy",
    "route_for",
    "should_attempt_patch",
    "canonical_file",
    "compute_signature_hash",
    "normalize_text",
    "strip_noise",
]
