"""Tests for backend/bfqueue (Redis lease-fenced job state machine).

Default backend: fakeredis with Lua. Set BFQUEUE_TEST_REDIS_URL=redis://host:port/N to run the very
same tests against a real Redis server (the db is FLUSHED; use a scratch instance).
"""
import json
import os
import threading
import time

import pytest
import redis

fakeredis = pytest.importorskip("fakeredis")

from bfqueue import (BadTransition, EffectInProgress, FatalJobError, JobQueue, KeySpace, LeaseLost,
                     State, Worker, compute_backoff_ms)
from bfqueue import worker as worker_mod

LEASE = 30_000
T_VERIFY = 90_000
REAL_URL = os.environ.get("BFQUEUE_TEST_REDIS_URL")


class Clock:
    def __init__(self):
        self.t = 1_700_000_000_000

    def __call__(self):
        return self.t

    def advance(self, ms):
        self.t += ms


class MaxRng:                      # jitter factor always 1.0 -> deterministic backoff
    def uniform(self, a, b):
        return b


@pytest.fixture
def client():
    if REAL_URL:
        c = redis.Redis.from_url(REAL_URL, decode_responses=True)
        c.flushdb()
        yield c
        c.flushdb()
    else:
        yield fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture(params=["bf", "{bf}"])
def prefix(request):
    return request.param


@pytest.fixture
def q(client, clock, prefix):
    return JobQueue(client, prefix=prefix, clock=clock, rng=MaxRng())


def make(q, jid="j1", **kw):
    assert q.enqueue(jid, **kw).created
    return jid


def claim(q, worker="w1", ttl=LEASE, **kw):
    c = q.claim(worker, ttl, **kw)
    assert c is not None
    return c


def to_verifying(q, c):
    q.start_localize(c, LEASE)
    q.start_synthesize(c, LEASE)
    q.start_verify(c, T_VERIFY)


def snap(q, jid):
    return q.r.hgetall(q.keys.job(jid))


def run_to_state(q, clock, how):
    """Drive j1 into the given resting state; returns (claim, final_state)."""
    make(q)
    c = claim(q)
    if how == "verified":
        to_verifying(q, c)
        return c, q.commit(c)
    return c, q.fail(c, "poison", fatal=True)


# ---------------------------------------------------------------- enqueue / dedup / empty
def test_enqueue_creates_spec_record(q):
    r = q.enqueue("j1", idem_key="k1", payload='{"repo":"x"}')
    assert r.created and r.job_id == "j1"
    h = snap(q, "j1")
    assert h["state"] == "QUEUED" and h["epoch"] == "0" and h["attempt"] == "0"
    assert h["worker_id"] == "" and h["lease_expires_ms"] == "0" and h["idem_key"] == "k1"
    assert h["last_error"] == "" and h["payload"] == '{"repo":"x"}' and "updated_at" in h
    assert q.r.lrange(q.keys.queue(), 0, -1) == ["j1"]
    assert 0 < q.r.ttl(q.keys.dedup("k1")) <= 3600


def test_dedup_returns_existing_id_and_does_not_requeue(q):
    assert q.enqueue("j1", idem_key="k").created
    r = q.enqueue("j2", idem_key="k")
    assert (r.created, r.job_id) == (False, "j1")
    assert q.r.llen(q.keys.queue()) == 1 and not q.r.exists(q.keys.job("j2"))


def test_duplicate_job_id_never_overwrites_running_job(q):
    make(q)
    c = claim(q)
    r = q.enqueue("j1", idem_key="other")
    assert not r.created and r.job_id == "j1"
    assert snap(q, "j1")["state"] == "CLAIMED" and snap(q, "j1")["worker_id"] == "w1"
    assert not q.r.exists(q.keys.dedup("other"))      # no dangling lock for a refused enqueue
    assert c.epoch == 1


def test_claim_empty_queue_returns_none(q):
    assert q.claim("w1", LEASE) is None


def test_priority_queues_claim_order_and_return_path(q, clock):
    make(q, "low")
    make(q, "hi", priority="high")
    c = claim(q, queues=("high", "default"))
    assert c.job_id == "hi" and c.queue_key == q.keys.queue("high")
    # failure -> retry -> promoted back to ITS queue (high), not default
    q.fail(c, "e", retry_delay_ms=1000)
    clock.advance(1000)
    assert q.promote_due_retries() == 1
    assert q.r.lrange(q.keys.queue("high"), 0, -1) == ["hi"]
    # reaped stall also returns to the high queue
    c = claim(q, queues=("high",))
    clock.advance(LEASE + 1)
    assert [x.outcome for x in q.reap(5)] == ["QUEUED"]
    assert q.r.lrange(q.keys.queue("high"), 0, -1) == ["hi"]


# ---------------------------------------------------------------- happy path / TTL / key layout
def test_happy_path_and_verified_ttl(q, clock):
    make(q)
    c = claim(q)
    assert (c.job_id, c.epoch, c.attempt) == ("j1", 1, 1) and c.lease_expires_ms == clock.t + LEASE
    h = snap(q, "j1")
    assert h["state"] == "CLAIMED" and h["worker_id"] == "w1" and h["epoch"] == "1"
    assert q.r.zscore(q.keys.inflight, "j1") == clock.t + LEASE
    for fn, st, ttl in ((q.start_localize, "LOCALIZING", LEASE), (q.start_synthesize, "SYNTHESIZING", LEASE),
                        (q.start_verify, "VERIFYING", T_VERIFY)):
        clock.advance(1000)
        fn(c, ttl)
        assert snap(q, "j1")["state"] == st
        assert q.r.zscore(q.keys.inflight, "j1") == clock.t + ttl == int(snap(q, "j1")["lease_expires_ms"])
    assert q.commit(c) == "VERIFIED"
    h = snap(q, "j1")
    assert h["state"] == "VERIFIED" and h["worker_id"] == "" and h["lease_expires_ms"] == "0" and h["last_error"] == ""
    assert 0 < q.r.ttl(q.keys.job("j1")) <= 86400
    assert q.r.zscore(q.keys.inflight, "j1") is None


def test_all_keys_share_the_prefix_and_hash_tag(q, clock):
    make(q, idem_key="k")
    c = claim(q)
    to_verifying(q, c)
    q.run_idempotent_effect(c, "pr", lambda key, prev: {"n": 1})
    q.commit(c)
    make(q, "j2")
    c2 = claim(q)
    q.fail(c2, "x")
    keys = q.r.keys("*")
    assert keys and all(k.startswith(q.keys.prefix + ":") for k in keys)
    if q.keys.prefix == "{bf}":
        assert all(k.startswith("{bf}:") for k in keys)       # single Cluster slot
    assert KeySpace("{bf}").job("x") == "{bf}:job:x"


def test_state_machine_edge_table_is_enforced(q):
    make(q)
    c = claim(q)
    with pytest.raises(BadTransition) as e:
        q.start_verify(c, LEASE)                       # CLAIMED -> VERIFYING is not an edge
    assert e.value.code == "ERR_STATE_MISMATCH"
    with pytest.raises(BadTransition) as e:
        q.commit(c)                                    # CLAIMED -> VERIFIED
    assert e.value.code == "ERR_ILLEGAL_EDGE"
    with pytest.raises(redis.ResponseError, match="ERR_ILLEGAL_EDGE"):   # raw script, illegal edge
        q._sc["advance_stage"](keys=[q.keys.inflight, q.keys.job("j1")],
                               args=["j1", "w1", c.epoch, "CLAIMED", "VERIFYING", 1000, ""])
    assert snap(q, "j1")["state"] == "CLAIMED"


# ---------------------------------------------------------------- retry / backoff / DLQ
def test_backoff_function_bounds_and_cap():
    m = MaxRng()
    assert [compute_backoff_ms(a, 2000, 60000, m) for a in (1, 2, 3, 4, 5, 6, 7, 20)] == \
        [2000, 4000, 8000, 16000, 32000, 60000, 60000, 60000]
    for a in range(1, 10):
        exp = min(60000, 2000 * 2 ** (a - 1))
        for _ in range(50):
            assert exp // 2 <= compute_backoff_ms(a) <= exp


def test_transient_fail_backs_off_then_promotes(q, clock):
    make(q)
    c = claim(q)
    assert q.fail(c, "boom", max_attempts=3) == "RETRY_WAIT"
    h = snap(q, "j1")
    assert h["state"] == "RETRY_WAIT" and h["last_error"] == "boom" and h["worker_id"] == ""
    assert q.r.zscore(q.keys.retry_zset, "j1") == clock.t + 2000          # attempt 1 -> base 2000ms
    assert q.r.zscore(q.keys.inflight, "j1") is None and q.r.llen(q.keys.queue()) == 0
    clock.advance(1999)
    assert q.promote_due_retries() == 0 and q.claim("w9", LEASE) is None   # not due yet
    clock.advance(1)
    assert q.promote_due_retries() == 1
    assert snap(q, "j1")["state"] == "QUEUED" and q.r.zscore(q.keys.retry_zset, "j1") is None
    c2 = claim(q, "w2")
    assert (c2.epoch, c2.attempt) == (2, 2)
    assert q.fail(c2, "boom2", max_attempts=3) == "RETRY_WAIT"
    assert q.r.zscore(q.keys.retry_zset, "j1") == clock.t + 4000          # attempt 2 -> 4000ms


def test_dlq_after_max_attempts(q, clock):
    make(q)
    for n in (1, 2):
        c = claim(q)
        assert q.fail(c, f"e{n}", max_attempts=3) == "RETRY_WAIT"
        clock.advance(120_000)
        assert q.promote_due_retries() == 1
    c = claim(q)
    assert c.attempt == 3
    assert q.fail(c, "e3", max_attempts=3) == "DEAD_LETTER"
    h = snap(q, "j1")
    assert h["state"] == "DEAD_LETTER" and h["last_error"] == "e3" and h["worker_id"] == ""
    assert q.r.lrange(q.keys.dlq, 0, -1) == ["j1"] and q.r.zscore(q.keys.retry_zset, "j1") is None
    assert q.r.ttl(q.keys.job("j1")) == -1                                # DLQ record is kept


def test_fatal_fail_goes_straight_to_dlq(q):
    make(q)
    c = claim(q)
    assert q.fail(c, "poison", fatal=True, max_attempts=99) == "DEAD_LETTER"
    assert q.r.lrange(q.keys.dlq, 0, -1) == ["j1"] and q.r.zcard(q.keys.inflight) == 0


def test_promotion_skips_jobs_not_in_retry_wait(q, clock):
    make(q)
    c = claim(q)
    q.fail(c, "x", retry_delay_ms=0)
    q.r.hset(q.keys.job("j1"), "state", "DEAD_LETTER")      # job became terminal meanwhile
    assert q.promote_due_retries() == 0 and q.r.llen(q.keys.queue()) == 0
    assert q.r.zcard(q.keys.retry_zset) == 0


# ---------------------------------------------------------------- leases, heartbeat, expiry
def test_heartbeat_extends_lease_and_never_shortens(q, clock):
    make(q)
    c = claim(q)
    clock.advance(10_000)
    q.heartbeat(c, LEASE)
    assert q.r.zscore(q.keys.inflight, "j1") == clock.t + LEASE == int(snap(q, "j1")["lease_expires_ms"])
    old = clock.t + LEASE
    q.heartbeat(c, 5)                                        # would shorten -> ignored
    assert q.r.zscore(q.keys.inflight, "j1") == old
    assert snap(q, "j1")["state"] == "CLAIMED"


def test_expired_lease_is_rejected_for_writes_before_reaping(q, clock):
    make(q)
    c = claim(q)
    to_verifying(q, c)
    clock.advance(T_VERIFY + 1)
    for op in (lambda: q.heartbeat(c, LEASE), lambda: q.commit(c), lambda: q.start_localize(c, 1)):
        with pytest.raises((LeaseLost, BadTransition)) as e:
            op()
        assert getattr(e.value, "code") in ("ERR_LEASE_EXPIRED", "ERR_STATE_MISMATCH")
    with pytest.raises(LeaseLost) as e:
        q.heartbeat(c, LEASE)
    assert e.value.code == "ERR_LEASE_EXPIRED"
    assert snap(q, "j1")["state"] == "VERIFYING"
    assert q.fail(c, "late failure") == "RETRY_WAIT"         # sole owner may still report failure


# ---------------------------------------------------------------- reaper
def test_reaper_requeues_then_dlqs(q, clock):
    make(q)
    c = claim(q)
    q.start_localize(c, LEASE)
    clock.advance(LEASE)                                     # exactly at expiry: not yet reapable
    assert q.reap(3) == []
    clock.advance(1)
    res = q.reap(3)
    assert [(r.job_id, r.outcome) for r in res] == [("j1", "QUEUED")]
    h = snap(q, "j1")
    assert h["state"] == "QUEUED" and h["last_error"] == "LEASE_EXPIRED_STALL" and h["worker_id"] == ""
    assert h["epoch"] == "1" and h["attempt"] == "1"         # reaper never touches epoch/attempt
    assert q.r.lrange(q.keys.queue(), 0, -1) == ["j1"] and q.r.zcard(q.keys.inflight) == 0
    c2 = claim(q, "w2")
    assert (c2.epoch, c2.attempt) == (2, 2)
    clock.advance(LEASE + 1)
    assert [r.outcome for r in q.reap(2)] == ["DEAD_LETTER"]     # attempt 2 >= max 2
    h = snap(q, "j1")
    assert h["state"] == "DEAD_LETTER" and h["last_error"] == "MAX_ATTEMPTS_EXCEEDED_ON_STALL"
    assert q.r.lrange(q.keys.dlq, 0, -1) == ["j1"]


def test_reap_script_rechecks_lease_so_a_heartbeat_wins(q, clock):
    make(q)
    c = claim(q)
    clock.advance(LEASE + 1)
    expired = q.r.zrangebyscore(q.keys.inflight, "-inf", clock.t)        # reaper lists it...
    assert expired == ["j1"]
    q.r.hset(q.keys.job("j1"), "lease_expires_ms", clock.t + 5000)        # ...heartbeat lands first
    assert q.reap(3) == [] and snap(q, "j1")["state"] == "CLAIMED"


def test_reap_batch_limit_is_50(q, clock):
    for i in range(60):
        make(q, f"j{i}")
        claim(q, f"w{i}")
    clock.advance(LEASE + 1)
    assert len(q.reap(3)) == 50
    assert len(q.reap(3)) == 10


# ---------------------------------------------------------------- fencing / invariants
def fenced_ops(q, c):
    return {
        "advance": lambda: q.start_localize(c, LEASE),
        "heartbeat": lambda: q.heartbeat(c, LEASE),
        "commit": lambda: q.commit(c),
        "fail": lambda: q.fail(c, "stale"),
        "fatal": lambda: q.fail(c, "stale", fatal=True),
        "claim_effect": lambda: q.claim_effect(c, "pr"),
        "commit_effect": lambda: q.commit_effect(c, "pr", {"x": 1}),
    }


@pytest.mark.parametrize("same_worker_id", [False, True])
def test_stale_worker_is_fenced_and_does_not_touch_new_lease(q, clock, same_worker_id):
    make(q)
    c1 = claim(q, "w1")
    q.start_localize(c1, LEASE)
    clock.advance(LEASE + 1)
    assert [r.outcome for r in q.reap(5)] == ["QUEUED"]
    for name, op in fenced_ops(q, c1).items():                  # reaped, not yet re-claimed
        with pytest.raises(LeaseLost) as e:
            op()
        assert e.value.code == "ERR_FENCED", name
    assert snap(q, "j1")["state"] == "QUEUED" and q.r.llen(q.keys.queue()) == 1
    c2 = claim(q, "w1" if same_worker_id else "w2")
    assert c2.epoch == 2 and c1.epoch == 1
    q.start_localize(c2, LEASE)
    before, score = snap(q, "j1"), q.r.zscore(q.keys.inflight, "j1")
    for name, op in fenced_ops(q, c1).items():
        with pytest.raises(LeaseLost) as e:
            op()
        assert e.value.code == "ERR_FENCED", name
    assert snap(q, "j1") == before and q.r.zscore(q.keys.inflight, "j1") == score
    q.start_synthesize(c2, LEASE)                                # new owner proceeds normally


@pytest.mark.parametrize("how", ["verified", "dead_letter"])
def test_terminal_states_are_immutable(q, clock, how):
    c, final = run_to_state(q, clock, how)
    assert final == ("VERIFIED" if how == "verified" else "DEAD_LETTER")
    before = snap(q, "j1")
    inflight_before = q.r.zrange(q.keys.inflight, 0, -1, withscores=True)
    for name, op in fenced_ops(q, c).items():
        with pytest.raises(LeaseLost) as e:
            op()
        assert e.value.code == "ERR_TERMINAL", name
    clock.advance(10 * LEASE)
    q.r.zadd(q.keys.inflight, {"j1": 1})                         # orphan inflight entry
    q.r.zadd(q.keys.retry_zset, {"j1": 1})                       # orphan retry entry
    q.r.lpush(q.keys.queue(), "j1")                              # stale duplicate queue entry
    assert q.reap(5) == [] and q.promote_due_retries() == 0 and q.claim("w9", LEASE) is None
    assert snap(q, "j1") == before
    assert q.r.zrange(q.keys.inflight, 0, -1, withscores=True) == inflight_before   # orphan cleaned
    assert q.r.llen(q.keys.queue()) == 0 and q.r.llen(q.keys.dlq) == (1 if how == "dead_letter" else 0)


def test_single_active_lease(q):
    make(q)
    q.r.lpush(q.keys.queue(), "j1")                              # duplicate queue entry
    c1 = claim(q, "w1")
    assert q.claim("w2", LEASE) is None                          # second entry dropped, not double-leased
    assert q.r.zcard(q.keys.inflight) == 1 and snap(q, "j1")["worker_id"] == "w1"
    assert snap(q, "j1")["epoch"] == "1" and c1.epoch == 1 and q.r.llen(q.keys.queue()) == 0


@pytest.mark.parametrize("exit_kind", ["commit", "retry", "dlq", "fatal", "reap_requeue", "reap_dlq"])
def test_no_orphaned_inflight_on_any_exit(q, clock, exit_kind):
    make(q)
    c = claim(q)
    if exit_kind == "commit":
        to_verifying(q, c)
        q.commit(c)
    elif exit_kind == "retry":
        q.fail(c, "e")
    elif exit_kind == "dlq":
        q.fail(c, "e", max_attempts=1)
    elif exit_kind == "fatal":
        q.fail(c, "e", fatal=True)
    else:
        clock.advance(LEASE + 1)
        q.reap(3 if exit_kind == "reap_requeue" else 1)
    h = snap(q, "j1")
    assert q.r.zscore(q.keys.inflight, "j1") is None and q.r.zcard(q.keys.inflight) == 0
    assert h["worker_id"] == "" and h["lease_expires_ms"] == "0"


def test_epoch_compared_numerically_not_as_string(q):
    make(q)
    c = claim(q)
    q.r.hset(q.keys.job("j1"), "epoch", "01")                    # same number, different string
    q.start_localize(c, LEASE)
    assert snap(q, "j1")["state"] == "LOCALIZING"


# ---------------------------------------------------------------- side-effect ledger
def test_effect_receipt_reused_across_epochs(q, clock):
    make(q)
    calls = []
    def fn(key, prev):
        calls.append((key, prev))
        return {"pr": 42}
    c1 = claim(q, "w1")
    to_verifying(q, c1)
    assert q.run_idempotent_effect(c1, "open_pr", fn) == {"pr": 42}
    fx = q.get_effect("j1", "open_pr")
    assert fx["status"] == "COMMITTED" and json.loads(fx["receipt_json"]) == {"pr": 42}
    assert fx["epoch"] == "1" and 0 < q.r.ttl(q.keys.effect("j1", "open_pr")) <= 86400
    q.fail(c1, "later stage failed", retry_delay_ms=0)           # job retried in a new epoch
    assert q.promote_due_retries() == 1
    c2 = claim(q, "w2")
    assert c2.epoch == 2
    to_verifying(q, c2)
    assert q.run_idempotent_effect(c2, "open_pr", fn) == {"pr": 42}
    assert calls == [("j1:open_pr", "")]                         # fn ran once; key is epoch-free
    assert q.get_effect("j1", "open_pr")["epoch"] == "1"         # receipt not rewritten


def test_effect_in_progress_blocks_then_lapsed_claim_is_taken_over(q, clock):
    make(q)
    c = claim(q)
    assert q.claim_effect(c, "pr", lock_ms=1000) == ("CLAIMED", "")
    with pytest.raises(EffectInProgress):
        q.claim_effect(c, "pr", lock_ms=1000)
    clock.advance(1000)
    q.heartbeat(c, LEASE)
    assert q.claim_effect(c, "pr", lock_ms=1000) == ("CLAIMED", "1")    # takeover reports prev epoch


def test_stale_epoch_cannot_commit_effect(q, clock):
    make(q)
    c1 = claim(q, "w1")
    q.claim_effect(c1, "pr", lock_ms=1000)
    clock.advance(LEASE + 1)
    q.reap(5)
    c2 = claim(q, "w2")
    assert q.claim_effect(c2, "pr", lock_ms=1000) == ("CLAIMED", "1")   # took over lapsed claim
    with pytest.raises(LeaseLost) as e:
        q.commit_effect(c1, "pr", {"stale": True})                      # job fence rejects epoch 1
    assert e.value.code == "ERR_FENCED"
    assert q.get_effect("j1", "pr")["status"] == "IN_PROGRESS" and q.get_effect("j1", "pr")["epoch"] == "2"
    q.commit_effect(c2, "pr", {"ok": True})
    assert json.loads(q.get_effect("j1", "pr")["receipt_json"]) == {"ok": True}


def test_effect_commit_requires_owned_in_progress_entry(q):
    make(q)
    c = claim(q)
    with pytest.raises(LeaseLost) as e:                                  # never claimed
        q.commit_effect(c, "pr", {})
    assert e.value.code == "ERR_EFFECT_FENCED"
    q.claim_effect(c, "pr")
    q.r.hset(q.keys.effect("j1", "pr"), "epoch", "99")                   # effect owned by another epoch
    with pytest.raises(LeaseLost) as e:
        q.commit_effect(c, "pr", {})
    assert e.value.code == "ERR_EFFECT_FENCED"
    q.r.hset(q.keys.effect("j1", "pr"), mapping={"epoch": "1", "status": "COMMITTED", "receipt_json": '{"a":1}'})
    with pytest.raises(LeaseLost):                                       # committed receipts are final
        q.commit_effect(c, "pr", {"a": 2})
    assert q.get_effect("j1", "pr")["receipt_json"] == '{"a":1}'


def test_effect_fn_failure_leaves_claim_in_progress(q):
    make(q)
    c = claim(q)
    with pytest.raises(RuntimeError):
        q.run_idempotent_effect(c, "pr", lambda k, p: (_ for _ in ()).throw(RuntimeError("net")))
    assert q.get_effect("j1", "pr")["status"] == "IN_PROGRESS"


# ---------------------------------------------------------------- server TIME mode
def test_scripts_use_redis_time_when_no_clock(client, prefix):
    q = JobQueue(client, prefix=prefix)                          # no injected clock
    q.enqueue("j1")
    c = q.claim("w1", 60_000)
    now = int(time.time() * 1000)
    assert abs(c.lease_expires_ms - (now + 60_000)) < 5000
    q.start_localize(c, 60_000)
    q.heartbeat(c, 60_000)
    q.start_synthesize(c, 60_000)
    q.start_verify(c, 60_000)
    assert q.commit(c) == "VERIFIED"
    q.enqueue("j2")
    c2 = q.claim("w1", 1)
    time.sleep(0.05)
    assert [r.outcome for r in q.reap(3)] == ["QUEUED"]          # real lease expiry via TIME
    with pytest.raises(LeaseLost):
        q.heartbeat(c2, 1000)


# ---------------------------------------------------------------- worker
def stages(log=None, **over):
    log = log if log is not None else []
    def localize(ctx): log.append("localize"); return {"loc": 1}
    def synthesize(ctx, loc): log.append("synthesize"); return {"patch": 1}
    def verify(ctx, patch): log.append("verify"); return {"ok": True}
    d = dict(localize=localize, synthesize=synthesize, verify=verify)
    d.update(over)
    return d, log


def mkworker(q, wid="w1", **kw):
    st, log = stages(**kw.pop("stage_over", {}))
    kw.setdefault("heartbeat_interval_s", 3600)
    kw.setdefault("lease_ttl_ms", LEASE)
    kw.setdefault("t_verify_ms", T_VERIFY)
    return Worker(q, wid, **st, **kw), log


def test_worker_happy_path_and_idle(q):
    w, log = mkworker(q)
    assert w.run_once() is None
    make(q)
    r = w.run_once()
    assert (r.outcome, r.epoch) == ("VERIFIED", 1) and log == ["localize", "synthesize", "verify"]
    assert snap(q, "j1")["state"] == "VERIFIED"


def test_worker_exception_retries_with_backoff_then_dlq_and_truncates(q, clock):
    def bad(ctx, patch):
        raise RuntimeError("x" * 2000)
    w, _ = mkworker(q, max_attempts=2, stage_over={"verify": bad})
    make(q)
    r = w.run_once()
    assert r.outcome == "RETRY_WAIT" and len(r.error) <= 500 and r.error.startswith("RuntimeError: xxx")
    assert len(snap(q, "j1")["last_error"]) <= 500
    assert w.run_once() is None                                  # still backing off
    clock.advance(60_001)
    assert w.run_once().outcome == "DEAD_LETTER"                 # promoted, attempt 2 >= max 2


def test_worker_fatal_error_skips_retries(q):
    def poison(ctx, loc):
        raise FatalJobError("unfixable")
    w, _ = mkworker(q, stage_over={"synthesize": poison})
    make(q)
    assert w.run_once().outcome == "DEAD_LETTER"
    assert snap(q, "j1")["last_error"] == "FatalJobError: unfixable"


def test_worker_aborts_stale_attempt_without_side_effects(q, clock):
    seen = {"stale": 0}
    def localize(ctx):
        clock.advance(LEASE + 1)                                 # this worker stalls...
        q.reap(5)
        seen["c2"] = claim(q, "w2")                              # ...and another worker takes over
        return {}
    def synthesize(ctx, loc):
        raise AssertionError("stale attempt must not continue")
    w, _ = mkworker(q, stage_over={"localize": localize, "synthesize": synthesize},
                    on_stale=lambda ctx: seen.__setitem__("stale", seen["stale"] + 1))
    make(q)
    r = w.run_once()
    assert r.outcome == "LEASE_LOST" and seen["stale"] == 1
    c2 = seen["c2"]
    assert c2.epoch == 2
    h = snap(q, "j1")
    assert h["state"] == "CLAIMED" and h["worker_id"] == "w2" and h["epoch"] == "2"
    assert h["lease_expires_ms"] == str(c2.lease_expires_ms)
    q.start_localize(c2, LEASE)                                  # new owner is unaffected


def test_heartbeat_thread_extends_lease_during_long_stage(q, clock):
    box = {}
    def localize(ctx):
        clock.advance(LEASE - 1000)                              # nearly expired, heartbeat must renew
        deadline = time.time() + 5
        while time.time() < deadline:
            if q.get_job("j1")["lease_expires_ms"] == clock.t + LEASE:
                break
            time.sleep(0.02)
        box["lease"] = q.get_job("j1")["lease_expires_ms"]
        box["t"] = clock.t
        return {}
    w, _ = mkworker(q, heartbeat_interval_s=0.02, stage_over={"localize": localize})
    make(q)
    assert w.run_once().outcome == "VERIFIED"
    assert box["lease"] == box["t"] + LEASE


def test_heartbeat_fence_lost_cancels_stage_and_discards_output(q, clock):
    box = {"discarded": False}
    def localize(ctx):
        clock.advance(LEASE + 1)
        q.reap(5)
        box["c2"] = claim(q, "w2")
        box["fenced"] = ctx.fence_lost.wait(5)                   # heartbeat thread sets this
        return {"stale": "output"}
    def synthesize(ctx, loc):
        box["discarded"] = True                                  # must NOT run
    w, _ = mkworker(q, heartbeat_interval_s=0.02, stage_over={"localize": localize, "synthesize": synthesize})
    make(q)
    r = w.run_once()
    assert box["fenced"] and r.outcome == "LEASE_LOST" and not box["discarded"]
    assert snap(q, "j1")["worker_id"] == "w2" and snap(q, "j1")["state"] == "CLAIMED"


def test_worker_effect_helper_reuses_receipt_across_attempts(q, clock):
    calls = []
    def verify(ctx, patch):
        rc = ctx.run_effect("open_pr", lambda key, prev: calls.append(key) or {"pr": 7})
        assert rc == {"pr": 7}
        if ctx.attempt == 1:
            raise RuntimeError("flaky after PR")
    w, _ = mkworker(q, max_attempts=3, stage_over={"verify": verify})
    make(q)
    assert w.run_once().outcome == "RETRY_WAIT"
    clock.advance(120_000)
    assert w.run_once().outcome == "VERIFIED"
    assert calls == ["j1:open_pr"]


def test_worker_run_forever_graceful_shutdown(q):
    w, log = mkworker(q)
    make(q)
    t = threading.Thread(target=w.run_forever, kwargs={"idle_sleep_s": 0.01})
    t.start()
    deadline = time.time() + 5
    while time.time() < deadline and snap(q, "j1")["state"] != "VERIFIED":
        time.sleep(0.01)
    w.request_shutdown()
    t.join(5)
    assert not t.is_alive() and snap(q, "j1")["state"] == "VERIFIED"


def test_cli_entrypoint(client, monkeypatch, capsys):
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(SystemExit):
        worker_mod.main(["--demo", "--once"])                    # REDIS_URL required
    monkeypatch.setenv("REDIS_URL", "redis://unused")
    with pytest.raises(SystemExit):
        worker_mod.main(["--once"])                              # needs --stages or --demo
    qq = JobQueue(client)
    monkeypatch.setattr(JobQueue, "from_url", classmethod(lambda cls, url, **kw: JobQueue(client, **kw)))
    qq.enqueue("j1")
    assert worker_mod.main(["--demo", "--once"]) == 0
    assert "VERIFIED" in capsys.readouterr().out and qq.get_job("j1")["state"] == "VERIFIED"


def test_script_flush_is_transparently_reloaded(q, client):
    make(q)
    client.script_flush()                       # EVALSHA -> NOSCRIPT -> redis-py reloads and retries
    c = claim(q)
    client.script_flush()
    q.start_localize(c, LEASE)
    assert snap(q, "j1")["state"] == "LOCALIZING"

