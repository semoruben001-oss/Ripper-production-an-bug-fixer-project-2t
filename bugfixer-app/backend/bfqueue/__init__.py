"""bfqueue: Redis-backed, lease-fenced job state machine for the Bug Fixer worker pipeline.

Self-contained; does not import any other Bug Fixer module. See README.md and STATE_MACHINE.md.
Worker names are imported lazily so `python -m bfqueue.worker` runs without a double import.
"""
from .errors import (BadTransition, BfQueueError, EffectInProgress, FatalJobError, LeaseLost)
from .keys import ACTIVE_STATES, LEASED_STATES, TERMINAL_STATES, KeySpace, State
from .queue import Claim, EnqueueResult, JobQueue, ReapResult, compute_backoff_ms

_LAZY = {"Worker", "JobContext", "RunResult", "LeaseHeartbeat"}


def __getattr__(name):
    if name in _LAZY:
        from . import worker
        return getattr(worker, name)
    raise AttributeError(name)


__all__ = [
    "ACTIVE_STATES", "LEASED_STATES", "TERMINAL_STATES", "BadTransition", "BfQueueError", "Claim",
    "EffectInProgress", "EnqueueResult", "FatalJobError", "JobContext", "JobQueue", "KeySpace",
    "LeaseHeartbeat", "LeaseLost", "ReapResult", "RunResult", "State", "Worker", "compute_backoff_ms",
]
