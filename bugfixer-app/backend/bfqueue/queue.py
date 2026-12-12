from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import redis

from .errors import (BAD_TRANSITION_CODES, ERR_BAD_ARGS, ERR_EFFECT_IN_PROGRESS, LEASE_LOST_CODES,
                     BadTransition, EffectInProgress, LeaseLost)
from .keys import EDGES, KeySpace, State

_SCRIPT_DIR = Path(__file__).parent / "scripts"
_SCRIPT_NAMES = ("enqueue_job", "claim_job", "advance_stage", "heartbeat", "finalize_job",
                 "reap_job", "promote_due_retries", "claim_effect", "commit_effect")
_CODE_RE = re.compile(r"ERR_[A-Z_]+")
DEFAULT_REAP_LIMIT = 50
AUDIT_TTL_SEC = 86_400
EFFECT_TTL_SEC = 86_400


def _s(v: Any) -> Any:
    return v.decode() if isinstance(v, (bytes, bytearray)) else v


def _check_id(name: str, value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string without surrounding whitespace")
    return value


def compute_backoff_ms(attempt: int, base_ms: int = 2_000, cap_ms: int = 60_000,
                       rng: Optional[random.Random] = None) -> int:
    """Exponential backoff with jitter: min(cap, base * 2^(attempt-1)) scaled by U(0.5, 1.0)."""
    exp = min(cap_ms, base_ms * (2 ** max(0, attempt - 1)))
    return int(exp * (rng or random).uniform(0.5, 1.0))


@dataclass(frozen=True)
class Claim:
    """A leased job. The fencing tuple (worker_id, epoch) accompanies every later write."""

    job_id: str
    worker_id: str
    epoch: int
    attempt: int
    queue_key: str
    lease_expires_ms: int


@dataclass(frozen=True)
class EnqueueResult:
    job_id: str          # the job that represents this request (the existing one if deduplicated)
    created: bool        # False if deduplicated or the job_id already existed


@dataclass(frozen=True)
class ReapResult:
    job_id: str
    outcome: str         # State.QUEUED or State.DEAD_LETTER


class JobQueue:
    """Atomic, fenced Redis state transitions for the Bug Fixer job pipeline.

    Every worker write (advance / heartbeat / commit / fail / effect) is a Lua script that checks
    hash.worker_id == W AND hash.epoch == E (numerically) and the lease, atomically. Time comes
    from Redis TIME inside the scripts; pass clock=<callable returning epoch ms> only in tests.
    Requires Redis >= 5 (scripts call TIME then write; effects replication).
    """

    def __init__(self, client: "redis.Redis", *, prefix: str = "bf",
                 clock: Optional[Callable[[], int]] = None,
                 backoff_base_ms: int = 2_000, backoff_cap_ms: int = 60_000,
                 rng: Optional[random.Random] = None):
        self.r = client
        self.keys = KeySpace(prefix)
        self._clock = clock
        self.backoff_base_ms, self.backoff_cap_ms, self.rng = backoff_base_ms, backoff_cap_ms, rng
        # register_script => EVALSHA, transparently re-loading on NOSCRIPT (script flush/failover)
        self._sc = {n: client.register_script((_SCRIPT_DIR / f"{n}.lua").read_text()) for n in _SCRIPT_NAMES}

    @classmethod
    def from_url(cls, url: str, **kw: Any) -> "JobQueue":
        return cls(redis.Redis.from_url(url, decode_responses=True), **kw)

    # ---- time -------------------------------------------------------------------------
    def _now(self) -> Any:
        """Value for the scripts' now_ms override argument: '' means 'use Redis TIME'."""
        return self._clock() if self._clock else ""

    def now_ms(self) -> int:
        if self._clock:
            return int(self._clock())
        sec, usec = self.r.time()
        return int(sec) * 1000 + int(usec) // 1000

    # ---- error mapping ----------------------------------------------------------------
    @staticmethod
    def _code(e: redis.ResponseError) -> Optional[str]:
        m = _CODE_RE.search(str(e))
        return m.group(0) if m else None

    def _raise(self, e: redis.ResponseError, claim: Claim, op: str):
        code = self._code(e)
        if code in LEASE_LOST_CODES:
            raise LeaseLost(code, claim.job_id, claim.worker_id, claim.epoch, op) from None
        if code in BAD_TRANSITION_CODES:
            raise BadTransition(code, claim.job_id, op) from None
        raise e

    # ---- producer ---------------------------------------------------------------------
    def enqueue(self, job_id: str, *, priority: str = "default", idem_key: Optional[str] = None,
                dedup_ttl_s: int = 3600, payload: Optional[str] = None) -> EnqueueResult:
        """Create the job hash (QUEUED, epoch=0, attempt=0) and LPUSH it. With idem_key, a repeat
        within dedup_ttl_s (SET NX EX) is a no-op returning the first request's job_id. An existing
        job_id is never overwritten."""
        _check_id("job_id", job_id)
        keys = [self.keys.queue(priority), self.keys.job(job_id)]
        if idem_key is not None:
            _check_id("idem_key", idem_key)
            if dedup_ttl_s < 1:
                raise ValueError("dedup_ttl_s must be >= 1")
            keys.append(self.keys.dedup(idem_key))
        status, jid = self._sc["enqueue_job"](
            keys=keys, args=[job_id, int(dedup_ttl_s), priority, payload or "", idem_key or "", self._now()])
        return EnqueueResult(job_id=_s(jid), created=_s(status) == "ENQUEUED")

    # ---- maintenance ------------------------------------------------------------------
    def promote_due_retries(self, batch_size: int = DEFAULT_REAP_LIMIT) -> int:
        """Move jobs whose backoff has elapsed from retry_zset to their queue (RETRY_WAIT -> QUEUED)."""
        return int(self._sc["promote_due_retries"](
            keys=[self.keys.retry_zset, self.keys.queue("default")],
            args=[batch_size, self.keys.job_prefix, self.keys.queue_prefix, self._now()]))

    def reap(self, max_attempts: int, *, limit: int = DEFAULT_REAP_LIMIT) -> list[ReapResult]:
        """ZRANGEBYSCORE inflight -inf now LIMIT 0 limit, then one atomic reap script per job."""
        now = self.now_ms()
        expired = self.r.zrangebyscore(self.keys.inflight, "-inf", now, start=0, num=limit)
        out: list[ReapResult] = []
        for jid in expired:
            jid = _s(jid)
            res = self._sc["reap_job"](
                keys=[self.keys.inflight, self.keys.queue("default"), self.keys.dlq],
                args=[jid, int(max_attempts), self.keys.job_prefix, self.keys.queue_prefix,
                      self._now() if self._clock else now])
            if res is not None:
                out.append(ReapResult(jid, _s(res)))
        return out

    def maintenance_tick(self, max_attempts: int, batch_size: int = DEFAULT_REAP_LIMIT):
        """Promote matured retries, then reap expired leases (run before every claim)."""
        return self.promote_due_retries(batch_size), self.reap(max_attempts, limit=batch_size)

    # ---- worker -----------------------------------------------------------------------
    def claim(self, worker_id: str, lease_ttl_ms: int,
              queues: Iterable[str] = ("default",)) -> Optional[Claim]:
        """QUEUED -> CLAIMED from the first non-empty queue (in the given priority order)."""
        _check_id("worker_id", worker_id)
        if lease_ttl_ms < 1:
            raise ValueError("lease_ttl_ms must be >= 1")
        for pr in queues:
            qk = self.keys.queue(pr)
            res = self._sc["claim_job"](keys=[qk, self.keys.inflight],
                                        args=[worker_id, int(lease_ttl_ms), self.keys.job_prefix, self._now()])
            if res is not None:
                return Claim(_s(res[0]), worker_id, int(res[1]), int(res[2]), qk, int(res[3]))
        return None

    def advance(self, claim: Claim, to_state: str, stage_ttl_ms: int) -> None:
        """Fenced CLAIMED->LOCALIZING->SYNTHESIZING->VERIFYING; lease becomes now + stage_ttl_ms."""
        if to_state not in EDGES:
            raise ValueError(f"cannot advance to {to_state!r}")
        try:
            self._sc["advance_stage"](
                keys=[self.keys.inflight, self.keys.job(claim.job_id)],
                args=[claim.job_id, claim.worker_id, claim.epoch, EDGES[to_state], to_state,
                      int(stage_ttl_ms), self._now()])
        except redis.ResponseError as e:
            self._raise(e, claim, f"advance:{to_state}")

    def start_localize(self, claim: Claim, ttl_ms: int) -> None:
        self.advance(claim, State.LOCALIZING, ttl_ms)

    def start_synthesize(self, claim: Claim, ttl_ms: int) -> None:
        self.advance(claim, State.SYNTHESIZING, ttl_ms)

    def start_verify(self, claim: Claim, t_verify_ms: int) -> None:
        self.advance(claim, State.VERIFYING, t_verify_ms)

    def heartbeat(self, claim: Claim, extend_ttl_ms: int) -> None:
        """Extend the lease to now + extend_ttl_ms (never shortens). Raises LeaseLost if fenced."""
        try:
            self._sc["heartbeat"](keys=[self.keys.inflight, self.keys.job(claim.job_id)],
                                  args=[claim.job_id, claim.worker_id, claim.epoch,
                                        int(extend_ttl_ms), self._now()])
        except redis.ResponseError as e:
            self._raise(e, claim, "heartbeat")

    def _finalize(self, claim: Claim, outcome: str, max_attempts: int, error: str, delay_ms: int, op: str) -> str:
        try:
            res = self._sc["finalize_job"](
                keys=[self.keys.inflight, self.keys.retry_zset, self.keys.dlq, self.keys.job(claim.job_id)],
                args=[claim.job_id, claim.worker_id, claim.epoch, outcome, int(max_attempts),
                      error or "", AUDIT_TTL_SEC, int(delay_ms), self._now()])
        except redis.ResponseError as e:
            self._raise(e, claim, op)
        return _s(res)

    def commit(self, claim: Claim) -> str:
        """SUCCESS: VERIFYING -> VERIFIED (job hash gets a 24h TTL). Returns 'VERIFIED'."""
        return self._finalize(claim, "SUCCESS", 1, "", 0, "commit")

    def fail(self, claim: Claim, error: str, *, fatal: bool = False, max_attempts: int = 3,
             retry_delay_ms: Optional[int] = None) -> str:
        """RETRYABLE_FAIL: -> RETRY_WAIT (due = redis now + jittered exponential backoff) while
        attempt < max_attempts, else DEAD_LETTER. FATAL_FAIL (fatal=True): DEAD_LETTER immediately."""
        delay = retry_delay_ms if retry_delay_ms is not None else compute_backoff_ms(
            claim.attempt, self.backoff_base_ms, self.backoff_cap_ms, self.rng)
        return self._finalize(claim, "FATAL_FAIL" if fatal else "RETRYABLE_FAIL", max_attempts, error,
                              delay, "fatal_fail" if fatal else "retryable_fail")

    # ---- at-most-once side-effect ledger ------------------------------------------------
    def claim_effect(self, claim: Claim, effect_name: str, *, lock_ms: int = 60_000,
                     ttl_s: int = EFFECT_TTL_SEC) -> tuple[str, Any]:
        """Returns ('ALREADY_COMMITTED', receipt_json) or ('CLAIMED', prev_epoch_or_''). Raises
        EffectInProgress / LeaseLost."""
        try:
            res = self._sc["claim_effect"](
                keys=[self.keys.job(claim.job_id), self.keys.effect(claim.job_id, effect_name)],
                args=[claim.worker_id, claim.epoch, int(ttl_s), int(lock_ms), self._now()])
        except redis.ResponseError as e:
            if self._code(e) == ERR_EFFECT_IN_PROGRESS:
                raise EffectInProgress(claim.job_id, effect_name) from None
            self._raise(e, claim, f"claim_effect:{effect_name}")
        kind = _s(res[0])
        return (kind, _s(res[1])) if kind == "ALREADY_COMMITTED" else (kind, _s(res[2]))

    def commit_effect(self, claim: Claim, effect_name: str, receipt: dict, *,
                      ttl_s: int = EFFECT_TTL_SEC) -> None:
        try:
            self._sc["commit_effect"](
                keys=[self.keys.job(claim.job_id), self.keys.effect(claim.job_id, effect_name)],
                args=[claim.worker_id, claim.epoch, json.dumps(receipt, separators=(",", ":"), sort_keys=True),
                      int(ttl_s), self._now()])
        except redis.ResponseError as e:
            self._raise(e, claim, f"commit_effect:{effect_name}")

    def run_idempotent_effect(self, claim: Claim, effect_name: str, fn: Callable[..., dict], *,
                              fence_event: Any = None, lock_ms: int = 60_000,
                              ttl_s: int = EFFECT_TTL_SEC) -> dict:
        """Run `fn` at most once per (job_id, effect_name) across retries and epochs.

        COMMITTED -> returns the saved receipt without calling fn. Otherwise claims, calls
        fn(idempotency_key, prev_epoch) -> receipt dict, then commits it under the same fence. The
        idempotency key is the epoch-independent `{job_id}:{effect_name}` so that two epochs hand
        the external system the SAME key (an epoch-scoped key would let each epoch emit once).
        prev_epoch is non-empty after a takeover of a lapsed claim: reconcile before redoing.
        """
        kind, extra = self.claim_effect(claim, effect_name, lock_ms=lock_ms, ttl_s=ttl_s)
        if kind == "ALREADY_COMMITTED":
            return json.loads(extra) if extra else {}
        if fence_event is not None and fence_event.is_set():
            raise LeaseLost("ERR_FENCED", claim.job_id, claim.worker_id, claim.epoch, f"effect:{effect_name}")
        receipt = fn(f"{claim.job_id}:{effect_name}", extra)
        self.commit_effect(claim, effect_name, receipt, ttl_s=ttl_s)
        return receipt

    # ---- inspection -------------------------------------------------------------------
    def get_job(self, job_id: str) -> Optional[dict]:
        h = {_s(k): _s(v) for k, v in self.r.hgetall(self.keys.job(job_id)).items()}
        if not h:
            return None
        for k in ("attempt", "epoch", "lease_expires_ms"):
            h[k] = int(h.get(k) or 0)
        return h

    def get_effect(self, job_id: str, effect_name: str) -> dict:
        return {_s(k): _s(v) for k, v in self.r.hgetall(self.keys.effect(job_id, effect_name)).items()}

    def stats(self, queues: Iterable[str] = ("default",)) -> dict:
        return {
            "queued": {q: self.r.llen(self.keys.queue(q)) for q in queues},
            "inflight": self.r.zcard(self.keys.inflight),
            "retry_wait": self.r.zcard(self.keys.retry_zset),
            "dlq": self.r.llen(self.keys.dlq),
        }
