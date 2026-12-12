"""Worker loop for the Bug Fixer pipeline (also the `python -m bfqueue.worker` entrypoint).

    REDIS_URL=redis://... python -m bfqueue.worker --stages mypkg.fixer:build_stages
    REDIS_URL=redis://... python -m bfqueue.worker --demo        # no-op stages, smoke test

SIGTERM / SIGINT stop gracefully: the job in progress is finished, no new job is claimed.
"""
from __future__ import annotations

import argparse
import importlib
import logging
import os
import signal
import sys
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

import redis

from .errors import FatalJobError, LeaseLost
from .queue import Claim, JobQueue

log = logging.getLogger("bfqueue")
ERROR_MAX_CHARS = 500
FenceLostError = LeaseLost      # name used by the reference implementation


@dataclass
class JobContext:
    """Passed to every stage callable.

    fence_lost is set by the heartbeat thread as soon as the lease is lost (fenced, expired or
    terminal). Long-running stages should poll it (or call raise_if_fenced()) and stop early; the
    worker discards the output of any stage that finished after the fence was lost.
    """

    job_id: str
    epoch: int
    attempt: int
    worker_id: str
    payload: Optional[str]
    fence_lost: threading.Event = field(default_factory=threading.Event)
    _queue: Optional[JobQueue] = field(default=None, repr=False)
    _claim: Optional[Claim] = field(default=None, repr=False)

    def raise_if_fenced(self) -> None:
        if self.fence_lost.is_set():
            raise LeaseLost("ERR_FENCED", self.job_id, self.worker_id, self.epoch, "stage")

    def idempotency_key(self, effect_name: str) -> str:
        """Epoch-independent key to hand the external system for this effect."""
        return f"{self.job_id}:{effect_name}"

    def run_effect(self, effect_name: str, fn: Callable[[str, str], dict], **kw: Any) -> dict:
        """At-most-once side effect via the ledger. fn(idempotency_key, prev_epoch) -> receipt dict.
        Returns the saved receipt without calling fn if an earlier epoch already committed it."""
        self.raise_if_fenced()
        return self._queue.run_idempotent_effect(self._claim, effect_name, fn,
                                                 fence_event=self.fence_lost, **kw)


@dataclass(frozen=True)
class RunResult:
    job_id: str
    outcome: str      # VERIFIED | RETRY_WAIT | DEAD_LETTER | LEASE_LOST (stale attempt, output discarded)
    epoch: int
    error: str = ""


def _truncate(msg: str, n: int = ERROR_MAX_CHARS) -> str:
    return msg if len(msg) <= n else msg[: n - 3] + "..."


class LeaseHeartbeat:
    """Background thread: heartbeat every interval; sets fence_lost if the lease is lost."""

    def __init__(self, queue: JobQueue, claim: Claim, ttl_ms: Callable[[], int], interval_s: float):
        self.q, self.claim, self.ttl_ms, self.interval_s = queue, claim, ttl_ms, interval_s
        self.fence_lost = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"bfqueue-hb-{claim.job_id}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                self.q.heartbeat(self.claim, self.ttl_ms())
            except LeaseLost as e:
                log.warning("lease lost: %s", e)
                self.fence_lost.set()
                return
            except redis.RedisError as e:      # transient Redis trouble: retry on the next tick
                log.warning("heartbeat error: %s", e)


class Worker:
    """Runs jobs CLAIMED -> LOCALIZING -> SYNTHESIZING -> VERIFYING -> VERIFIED.

    Injected stage callables (so it can later be wired to the real fixer):
      localize(ctx)                 -> localization
      synthesize(ctx, localization) -> patch
      verify(ctx, patch)            -> anything (raise to fail verification)
    Leases: lease_ttl_ms for CLAIMED/LOCALIZING/SYNTHESIZING, t_verify_ms for VERIFYING (default
    2x). Heartbeat every lease_ttl_ms/3 (override: heartbeat_interval_s). If a heartbeat or any
    transition is rejected the attempt is stale: fence_lost is set, outputs are discarded and no
    further writes happen. Exceptions -> RETRYABLE_FAIL (backoff, then DLQ after max_attempts);
    FatalJobError -> FATAL_FAIL (DLQ immediately).
    """

    def __init__(self, queue: JobQueue, worker_id: Optional[str] = None, *,
                 localize: Callable[[JobContext], Any],
                 synthesize: Callable[[JobContext, Any], Any],
                 verify: Callable[[JobContext, Any], Any],
                 lease_ttl_ms: int = 30_000, t_verify_ms: Optional[int] = None,
                 max_attempts: int = 3, queues: Iterable[str] = ("default",),
                 heartbeat_interval_s: Optional[float] = None,
                 on_stale: Optional[Callable[[JobContext], None]] = None):
        self.q = queue
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:10]}"
        self.localize, self.synthesize, self.verify = localize, synthesize, verify
        self.lease_ttl_ms = lease_ttl_ms
        self.t_verify_ms = t_verify_ms if t_verify_ms is not None else lease_ttl_ms * 2
        self.max_attempts = max_attempts
        self.queues = tuple(queues)
        self.hb_interval_s = heartbeat_interval_s if heartbeat_interval_s is not None else lease_ttl_ms / 3000.0
        self.on_stale = on_stale
        self._shutdown = threading.Event()

    def request_shutdown(self) -> None:
        self._shutdown.set()

    def run_once(self) -> Optional[RunResult]:
        """Promote due retries, reap expired leases, claim one job and run it. None if idle."""
        self.q.maintenance_tick(self.max_attempts)
        claim = self.q.claim(self.worker_id, self.lease_ttl_ms, self.queues)
        if claim is None:
            return None
        job = self.q.get_job(claim.job_id) or {}
        ttl = {"ms": self.lease_ttl_ms}
        hb = LeaseHeartbeat(self.q, claim, lambda: ttl["ms"], self.hb_interval_s)
        ctx = JobContext(claim.job_id, claim.epoch, claim.attempt, self.worker_id, job.get("payload"),
                         fence_lost=hb.fence_lost, _queue=self.q, _claim=claim)
        hb.start()
        try:
            return self._run(claim, ctx, ttl, hb)
        except LeaseLost:
            ctx.fence_lost.set()
            if self.on_stale:
                self.on_stale(ctx)
            return RunResult(claim.job_id, "LEASE_LOST", claim.epoch)
        finally:
            hb._stop.set()

    def _run(self, claim: Claim, ctx: JobContext, ttl: dict, hb: LeaseHeartbeat) -> RunResult:
        try:
            self.q.start_localize(claim, self.lease_ttl_ms)
            loc = self.localize(ctx)
            ctx.raise_if_fenced()                      # discard output if fenced meanwhile
            self.q.start_synthesize(claim, self.lease_ttl_ms)
            patch = self.synthesize(ctx, loc)
            ctx.raise_if_fenced()
            ttl["ms"] = self.t_verify_ms
            self.q.start_verify(claim, self.t_verify_ms)
            self.verify(ctx, patch)
            ctx.raise_if_fenced()
        except LeaseLost:
            raise
        except Exception as e:  # noqa: BLE001 - any stage failure is a job error
            if ctx.fence_lost.is_set():                # failure caused by/after losing the lease
                raise LeaseLost("ERR_FENCED", claim.job_id, claim.worker_id, claim.epoch, "stage") from None
            hb.stop()
            err = _truncate(f"{type(e).__name__}: {e}")
            outcome = self.q.fail(claim, err, fatal=isinstance(e, FatalJobError), max_attempts=self.max_attempts)
            return RunResult(claim.job_id, outcome, claim.epoch, err)
        hb.stop()
        ctx.raise_if_fenced()
        return RunResult(claim.job_id, self.q.commit(claim), claim.epoch)

    def run_forever(self, idle_sleep_s: float = 0.2, install_signal_handlers: bool = False) -> None:
        if install_signal_handlers:
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: self.request_shutdown())
        while not self._shutdown.is_set():
            try:
                idle = self.run_once() is None
            except redis.RedisError as e:
                log.error("redis error: %s", e)
                idle = True
            if idle:
                self._shutdown.wait(idle_sleep_s)
        log.info("worker %s stopped", self.worker_id)


# ---- entrypoint -----------------------------------------------------------------------
def _demo_stages():
    return (lambda ctx: {"job": ctx.job_id},
            lambda ctx, loc: {"patch": f"noop for {loc['job']}"},
            lambda ctx, patch: patch)


def _load_stages(spec: str):
    mod, _, fn = spec.partition(":")
    return getattr(importlib.import_module(mod), fn or "build_stages")()


def main(argv: Optional[list] = None) -> int:
    env = os.environ.get
    ap = argparse.ArgumentParser(prog="python -m bfqueue.worker", description=__doc__.split("\n")[0])
    ap.add_argument("--stages", default=env("BFQUEUE_STAGES"),
                    help="module:factory returning (localize, synthesize, verify) [env BFQUEUE_STAGES]")
    ap.add_argument("--demo", action="store_true", help="use no-op stages (smoke test)")
    ap.add_argument("--prefix", default=env("BFQUEUE_PREFIX", "bf"), help='key prefix; use "{bf}" on Redis Cluster')
    ap.add_argument("--queues", default=env("BFQUEUE_QUEUES", "default"), help="comma-separated, priority order")
    ap.add_argument("--lease-ttl-ms", type=int, default=int(env("BFQUEUE_LEASE_TTL_MS", "30000")))
    ap.add_argument("--verify-ttl-ms", type=int, default=int(env("BFQUEUE_VERIFY_TTL_MS", "90000")))
    ap.add_argument("--max-attempts", type=int, default=int(env("BFQUEUE_MAX_ATTEMPTS", "3")))
    ap.add_argument("--once", action="store_true", help="process at most one job then exit")
    a = ap.parse_args(argv)
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    url = env("REDIS_URL")
    if not url:
        ap.error("REDIS_URL is required")
    if not (a.demo or a.stages):
        ap.error("give --stages module:factory (or BFQUEUE_STAGES), or --demo")
    localize, synthesize, verify = _demo_stages() if a.demo else _load_stages(a.stages)
    w = Worker(JobQueue.from_url(url, prefix=a.prefix), localize=localize, synthesize=synthesize,
               verify=verify, lease_ttl_ms=a.lease_ttl_ms, t_verify_ms=a.verify_ttl_ms,
               max_attempts=a.max_attempts, queues=[q for q in a.queues.split(",") if q])
    log.info("worker %s up (prefix=%s queues=%s)", w.worker_id, a.prefix, a.queues)
    if a.once:
        print(w.run_once())
        return 0
    w.run_forever(install_signal_handlers=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
