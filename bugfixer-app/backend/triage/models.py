"""Diagnostic triage payload: the one deduplicated record per failure."""
import json
from enum import Enum
from pathlib import Path
from typing import List

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_PATH = Path(__file__).resolve().parent / "diagnostic_triage_payload.schema.json"


class FailureClass(str, Enum):
    LOGIC_DEFECT = "logic_defect"
    TEST_HARNESS_OR_FLAKY = "test_harness_or_flaky"
    ENV_OR_DEPENDENCY = "env_or_dependency"
    SPEC_OR_CONFIG_MISMATCH = "spec_or_config_mismatch"


class FailureLocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file: str = Field(min_length=1)
    line: int = Field(ge=1)
    symbol: str = Field(min_length=1)


class RetryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_patch_attempts: int = Field(default=2, ge=0, le=10)
    quarantine_on_repeat_sig: bool = True


class DiagnosticTriagePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    base_sha: str = Field(pattern=r"^[0-9a-f]{7,40}$")
    lease_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    signature_hash: str = Field(pattern=r"^[0-9a-f]{16,64}$")
    failure_class: FailureClass
    target: str
    exit_code: int
    location: FailureLocation
    signal_summary: str = Field(max_length=500)
    frames: List[str] = Field(default_factory=list, max_length=8)
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)

    @property
    def route(self) -> str:
        return route_for(self.failure_class)


# Which failure classes get a patch attempt; the rest go to retry (and quarantine on repeat).
PATCHABLE = frozenset({FailureClass.LOGIC_DEFECT, FailureClass.SPEC_OR_CONFIG_MISMATCH})


def should_attempt_patch(failure_class: FailureClass | str) -> bool:
    return FailureClass(failure_class) in PATCHABLE


def route_for(failure_class: FailureClass | str) -> str:
    """'patch' for code/config defects; 'retry' for flaky or environment failures.

    A retried failure that comes back with the same signature is quarantined by the gate/lease
    attempt counter rather than patched.
    """
    return "patch" if should_attempt_patch(failure_class) else "retry"


def load_json_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
