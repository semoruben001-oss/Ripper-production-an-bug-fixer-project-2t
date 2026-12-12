# bfqueue state machine

Source of truth: the Lua scripts in `scripts/`. Each worker write is one atomic script.

## States

| State | Kind | Owner (`worker_id`) | In `inflight` | Where the id lives |
|---|---|---|---|---|
| QUEUED | waiting | none | no | `queue:{priority}` list |
| CLAIMED | leased | W | yes | – |
| LOCALIZING | leased | W | yes | – |
| SYNTHESIZING | leased | W | yes | – |
| VERIFYING | leased | W | yes | – |
| RETRY_WAIT | waiting (backoff) | none | no | `retry_zset` (score = due_ms) |
| VERIFIED | terminal (hash TTL 24h) | none | no | – |
| DEAD_LETTER | terminal | none | no | `dlq` list |

Job hash fields: `state, worker_id, epoch, attempt, lease_expires_ms, updated_at, last_error,
priority, idem_key` (+ optional `payload`). `epoch` is +1 on every lease grant (fencing token),
`attempt` is +1 on every lease grant too.

## Transitions

| Event | From -> To | Script | Guard (beyond the fence) | Side effects |
|---|---|---|---|---|
| ENQUEUE | (none) -> QUEUED | enqueue_job | job_id unused; `SET NX EX` dedup lock if idem_key | HSET epoch=0 attempt=0 worker_id='' ; LPUSH queue |
| CLAIM | QUEUED -> CLAIMED | claim_job | popped job is QUEUED and not in inflight (else entry dropped) | epoch+=1, attempt+=1, worker_id=W, lease=now+ttl, ZADD inflight |
| START_LOCALIZE | CLAIMED -> LOCALIZING | advance_stage | fence + live lease | lease=now+ttl, ZADD XX |
| START_SYNTHESIZE | LOCALIZING -> SYNTHESIZING | advance_stage | fence + live lease | lease=now+ttl |
| START_VERIFY | SYNTHESIZING -> VERIFYING | advance_stage | fence + live lease | lease=now+T_verify |
| HEARTBEAT | (state unchanged) | heartbeat | fence + live lease | lease=max(old, now+ttl), ZADD XX |
| COMMIT | VERIFYING -> VERIFIED | finalize_job SUCCESS | fence + live lease | ZREM inflight, worker_id='', lease=0, EXPIRE 86400 |
| TRANSIENT_FAIL | CLAIMED..VERIFYING -> RETRY_WAIT | finalize_job RETRYABLE_FAIL | fence (lease may have lapsed) and attempt < max | ZREM inflight, ZADD retry_zset now+backoff |
| TRANSIENT_FAIL | CLAIMED..VERIFYING -> DEAD_LETTER | finalize_job | fence and attempt >= max | ZREM inflight, LPUSH dlq |
| FATAL_FAIL | CLAIMED..VERIFYING -> DEAD_LETTER | finalize_job FATAL_FAIL | fence | ZREM inflight, LPUSH dlq |
| PROMOTE | RETRY_WAIT -> QUEUED | promote_due_retries | job is RETRY_WAIT and due <= now | ZREM retry_zset, LPUSH queue |
| REAP (stall) | CLAIMED..VERIFYING -> QUEUED | reap_job | in inflight, now > lease_expires_ms, attempt < max | last_error=LEASE_EXPIRED_STALL, ZREM inflight, LPUSH queue |
| REAP (stall) | CLAIMED..VERIFYING -> DEAD_LETTER | reap_job | same, attempt >= max | last_error=MAX_ATTEMPTS_EXCEEDED_ON_STALL, LPUSH dlq |

Every exit from a leased state ZREMs the inflight entry, sets `worker_id=''` and
`lease_expires_ms=0`. Any other from->to pair is rejected (`ERR_ILLEGAL_EDGE` /
`ERR_STATE_MISMATCH`).

## Fence guard (advance, heartbeat, commit, fail, effects)

Evaluated inside the script, in this order:

1. job hash missing -> `ERR_MISSING`
2. state VERIFIED / DEAD_LETTER -> `ERR_TERMINAL`
3. `worker_id != W` or `epoch != E` (compared as numbers) -> `ERR_FENCED`
4. `now_ms > lease_expires_ms` -> `ERR_LEASE_EXPIRED` (not checked for fail reports: a worker
   that is still the sole owner may report its failure after its lease lapsed)

`now_ms` is Redis `TIME` (a test clock can be injected). Python maps codes 1-4 (and
`ERR_EFFECT_FENCED`) to `LeaseLost`, illegal edges to `BadTransition`, and
`ERR_EFFECT_IN_PROGRESS` to `EffectInProgress`.

## Invariants (all covered in `tests/test_bfqueue.py`)

1. **Terminal immutability** – after VERIFIED/DEAD_LETTER no worker write, heartbeat, reap or
   promote changes state/epoch/attempt/fields; stray inflight / retry / queue entries for a
   terminal job are dropped without touching it.
2. **Single active lease** – at most one worker holds a job: claim only leases a QUEUED job that
   is not in inflight; duplicate queue entries are discarded.
3. **No orphaned inflight entry** – every exit (commit, retry, DLQ, fatal, reap requeue/DLQ)
   removes the job from inflight; reap also removes orphans.
4. **Fencing** – after W2 claims (epoch 2), W1 (epoch 1) is rejected on every write (`ERR_FENCED`)
   and W2's hash and lease score are left byte-for-byte unchanged. A reaped-but-not-reclaimed job
   also rejects W1 (no owner).
5. **Reaper cannot race** – reaping is one script per job that re-checks inflight membership,
   state and `now > lease_expires_ms`; a heartbeat that lands first wins.
6. **Effects at most once per job+name** – COMMITTED receipts are returned, never rewritten; only
   the (worker, epoch) holding the IN_PROGRESS entry can commit.

## Side-effect ledger (`{prefix}:fx:{job_id}:{effect}`, TTL 24h)

`claim_effect` (needs the job fence) -> `ALREADY_COMMITTED` + receipt, or `CLAIMED`, or
`ERR_EFFECT_IN_PROGRESS` while another claim's `lock_until_ms` is live. A lapsed IN_PROGRESS
claim can be taken over and the caller is told the previous epoch: that attempt may have done the
effect without recording a receipt, so reconcile via the idempotency key (`{job_id}:{effect}`,
deliberately epoch-free) instead of redoing blindly. `commit_effect` requires the job fence and
IN_PROGRESS under this exact (worker, epoch).
