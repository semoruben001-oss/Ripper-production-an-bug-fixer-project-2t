from __future__ import annotations

import re
from dataclasses import dataclass


class State:
    QUEUED = "QUEUED"
    CLAIMED = "CLAIMED"
    LOCALIZING = "LOCALIZING"
    SYNTHESIZING = "SYNTHESIZING"
    VERIFYING = "VERIFYING"
    RETRY_WAIT = "RETRY_WAIT"      # transient failure, waiting in {bf}:retry_zset for its backoff
    VERIFIED = "VERIFIED"
    DEAD_LETTER = "DEAD_LETTER"


LEASED_STATES = frozenset({State.CLAIMED, State.LOCALIZING, State.SYNTHESIZING, State.VERIFYING})
ACTIVE_STATES = LEASED_STATES | {State.QUEUED, State.RETRY_WAIT}
TERMINAL_STATES = frozenset({State.VERIFIED, State.DEAD_LETTER})
# Allowed worker edges (mirrors the table in advance_stage.lua).
EDGES = {
    State.LOCALIZING: State.CLAIMED,
    State.SYNTHESIZING: State.LOCALIZING,
    State.VERIFYING: State.SYNTHESIZING,
}

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class KeySpace:
    """Builds Redis key names from a configurable prefix.

    prefix="bf"    -> bf:queue:default, bf:inflight, bf:retry_zset, bf:dlq, bf:job:{id},
                      bf:dedup:{k}, bf:fx:{id}:{effect}
    prefix="{bf}"  -> {bf}:queue:default, ... (Redis Cluster: braces form a hash tag, so every key
                      lands in one slot. REQUIRED on Cluster because several scripts derive the
                      job/queue key inside the script instead of receiving it in KEYS.)
    """

    prefix: str = "bf"

    @staticmethod
    def check_name(kind: str, name: str) -> str:
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ValueError(f"invalid {kind} {name!r}")
        return name

    def queue(self, priority: str = "default") -> str:
        return f"{self.prefix}:queue:{self.check_name('priority', priority)}"

    @property
    def queue_prefix(self) -> str:
        return f"{self.prefix}:queue:"

    @property
    def inflight(self) -> str:
        return f"{self.prefix}:inflight"

    @property
    def retry_zset(self) -> str:
        return f"{self.prefix}:retry_zset"

    @property
    def dlq(self) -> str:
        return f"{self.prefix}:dlq"

    @property
    def job_prefix(self) -> str:
        return f"{self.prefix}:job:"

    def job(self, job_id: str) -> str:
        return f"{self.job_prefix}{job_id}"

    def dedup(self, idem_key: str) -> str:
        return f"{self.prefix}:dedup:{idem_key}"

    def effect(self, job_id: str, effect_name: str) -> str:
        return f"{self.prefix}:fx:{job_id}:{self.check_name('effect', effect_name)}"
