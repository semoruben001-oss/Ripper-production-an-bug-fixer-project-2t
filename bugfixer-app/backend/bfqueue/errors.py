from __future__ import annotations

# Error codes returned by the Lua scripts (as error replies).
ERR_FENCED = "ERR_FENCED"                    # worker_id / epoch mismatch: someone else owns the job
ERR_LEASE_EXPIRED = "ERR_LEASE_EXPIRED"      # owner matches but now_ms > lease_expires_ms
ERR_TERMINAL = "ERR_TERMINAL"                # job already VERIFIED / DEAD_LETTER
ERR_MISSING = "ERR_MISSING"                  # no such job hash (e.g. VERIFIED record expired)
ERR_ILLEGAL_EDGE = "ERR_ILLEGAL_EDGE"        # from -> to not in the allowed-edge table
ERR_STATE_MISMATCH = "ERR_STATE_MISMATCH"    # legal edge, but job is not currently in from_state
ERR_BAD_ARGS = "ERR_BAD_ARGS"
ERR_EFFECT_IN_PROGRESS = "ERR_EFFECT_IN_PROGRESS"  # a live claim on this effect exists
ERR_EFFECT_FENCED = "ERR_EFFECT_FENCED"      # effect not IN_PROGRESS under this (worker, epoch)

LEASE_LOST_CODES = frozenset({ERR_FENCED, ERR_LEASE_EXPIRED, ERR_TERMINAL, ERR_MISSING, ERR_EFFECT_FENCED})
# Spec name ERR_BAD_TRANSITION covers both of these.
BAD_TRANSITION_CODES = frozenset({ERR_ILLEGAL_EDGE, ERR_STATE_MISMATCH, ERR_BAD_ARGS})


class BfQueueError(Exception):
    """Base class for bfqueue errors."""


class LeaseLost(BfQueueError):
    """The caller no longer holds the lease/effect (see LEASE_LOST_CODES for `code`).

    The worker must discard its output and abort side effects for that stale attempt.
    """

    def __init__(self, code: str, job_id: str, worker_id: str, epoch: int, op: str):
        self.code, self.job_id, self.worker_id, self.epoch, self.op = code, job_id, worker_id, epoch, op
        super().__init__(f"{code}: job={job_id} worker={worker_id} epoch={epoch} op={op}")

    def to_dict(self) -> dict:
        return {"error": self.code, "job_id": self.job_id, "worker_id": self.worker_id,
                "epoch": self.epoch, "op": self.op}


class BadTransition(BfQueueError):
    """Illegal edge / state mismatch / bad arguments (caller bug)."""

    def __init__(self, code: str, job_id: str, op: str):
        self.code, self.job_id, self.op = code, job_id, op
        super().__init__(f"{code}: job={job_id} op={op}")


class EffectInProgress(BfQueueError):
    """Another live holder is running this side effect (ERR_EFFECT_IN_PROGRESS). Retry later."""

    code = ERR_EFFECT_IN_PROGRESS

    def __init__(self, job_id: str, effect: str):
        self.job_id, self.effect = job_id, effect
        super().__init__(f"{ERR_EFFECT_IN_PROGRESS}: job={job_id} effect={effect}")


class FatalJobError(Exception):
    """Raise from a stage callable for a poison job: it goes straight to DEAD_LETTER (FATAL_FAIL)."""
