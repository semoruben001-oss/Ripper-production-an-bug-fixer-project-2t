# bfqueue – Redis job state machine for the Bug Fixer worker pipeline

Self-contained package (imports nothing else from Bug Fixer). Not wired into `app.py` /
`grok_fixer.py` / `pr_runner.py` yet: stage functions are injected into `Worker`.

* State table, guards and invariants: [STATE_MACHINE.md](STATE_MACHINE.md)
* Lua scripts (atomic transitions): `scripts/*.lua`
* `queue.py` `JobQueue` (script wrappers, EVALSHA with NOSCRIPT reload via redis-py),
  `worker.py` `Worker` + `LeaseHeartbeat` + CLI, `keys.py`, `errors.py`

## Keys (prefix `bf` by default; configurable)

| Key | Type | Purpose |
|---|---|---|
| `bf:queue:default` / `bf:queue:{priority}` | list (LPUSH/RPOP) | pending job ids |
| `bf:inflight` | zset, score = lease expiry ms | leased jobs |
| `bf:job:{id}` | hash | state, worker_id, epoch, attempt, lease_expires_ms, updated_at, last_error, priority, idem_key, payload |
| `bf:dedup:{idem_key}` | string, SET NX EX | idempotent enqueue |
| `bf:retry_zset` | zset, score = due ms | transient failures waiting out their backoff |
| `bf:dlq` | list | dead letters |
| `bf:fx:{job_id}:{effect}` | hash, TTL 24h | at-most-once side-effect ledger |

## Usage

```python
from bfqueue import JobQueue, Worker
q = JobQueue.from_url(os.environ["REDIS_URL"])           # prefix="{bf}" on Redis Cluster
q.enqueue("job-123", idem_key="webhook-abc", payload=json.dumps({...}))
w = Worker(q, localize=..., synthesize=..., verify=..., lease_ttl_ms=30_000, t_verify_ms=90_000)
w.run_forever(install_signal_handlers=True)
```

Entrypoint: `REDIS_URL=redis://... python -m bfqueue.worker --stages pkg.mod:build_stages`
(`--demo` for no-op stages, `--once` to process one job; env `BFQUEUE_PREFIX`,
`BFQUEUE_QUEUES`, `BFQUEUE_LEASE_TTL_MS`, `BFQUEUE_VERIFY_TTL_MS`, `BFQUEUE_MAX_ATTEMPTS`).
SIGTERM/SIGINT finish the current job and exit. Run it from `bugfixer-app/backend`.
`build_stages()` returns `(localize(ctx), synthesize(ctx, loc), verify(ctx, patch))`. Stages should
poll `ctx.fence_lost` and wrap external actions in `ctx.run_effect(name, fn)`.

## Redis Cluster

Hash tags are **required**: use `prefix="{bf}"` (keys `{bf}:queue:default`, `{bf}:inflight`, ...).
`claim_job`, `promote_due_retries` and `reap_job` derive the job / queue keys inside the script
from a prefix argument (they cannot know them in advance), so they are not declared in KEYS; they
are only correct when all keys share one slot. On a single node either prefix works.

## Design notes / deviations from the original spec

* `CLAIMED` state, `epoch` fencing token, `lease_expires_ms`, heartbeat script, RETRY_WAIT +
  `retry_zset` backoff, effect ledger: per Ronin's follow-up specs.
* Time comes from Redis `TIME` inside the scripts (no client clock skew). `JobQueue(clock=...)`
  injects a fake clock for tests. Needs Redis >= 5.
* claim returns `(job_id, epoch, attempt, lease_expires_ms)`; reaping is one script per job
  (atomic, re-checks the lease) driven by `ZRANGEBYSCORE ... LIMIT 0 50`.
* A failure report is accepted from the sole owner even if its lease just lapsed; success needs a
  live lease.
* The original spec's `LEASE_LOST` is split into `ERR_FENCED` / `ERR_LEASE_EXPIRED` /
  `ERR_TERMINAL`; `ERR_BAD_TRANSITION` is `ERR_ILLEGAL_EDGE` / `ERR_STATE_MISMATCH`.
* Fixes relative to the reference code Ronin supplied: see the PR description.

## Production

Needs a Redis: on Render create a **Key Value** instance (same region as the web service), copy
its *Internal* URL into `REDIS_URL` on the web service and a worker service
(`cd backend && python -m bfqueue.worker --stages ...`). Nothing in this PR provisions Redis or
starts a worker; the app does not import the package yet.

## Tests

```
cd bugfixer-app && pip install -r requirements.txt
python -m pytest -q --import-mode=importlib tests backend/tests          # fakeredis (Lua)
BFQUEUE_TEST_REDIS_URL=redis://127.0.0.1:6379/15 python -m pytest -q --import-mode=importlib backend/tests/test_bfqueue.py   # real Redis (FLUSHES that db)
```
