-- claim_effect.lua: fenced at-most-once side-effect claim (ledger entry).
-- KEYS[1] = job hash          ({bf}:job:{job_id})
-- KEYS[2] = effect hash       ({bf}:fx:{job_id}:{effect_name})
--           fields: status IN_PROGRESS|COMMITTED, worker_id, epoch, lock_until_ms, receipt_json
-- ARGV[1] = worker_id
-- ARGV[2] = epoch
-- ARGV[3] = effect_ttl_sec    (86400)
-- ARGV[4] = effect_lock_ms    (how long an IN_PROGRESS claim blocks other claimers)
-- ARGV[5] = now_ms override ('' => Redis TIME)
--
-- Requires the job's full fence (not terminal, worker_id, epoch, live lease).
-- Returns {'ALREADY_COMMITTED', receipt_json}  -> reuse the receipt, do NOT run the effect
--      or {'CLAIMED', lock_until_ms, prev_epoch} -> caller runs the effect, then commit_effect.
--         prev_epoch is non-empty when a lapsed IN_PROGRESS claim of an earlier epoch was taken
--         over: that attempt may have performed the effect without recording a receipt, so the
--         effect function must reconcile (look up by its idempotency key) rather than blindly redo.
-- Errors: ERR_EFFECT_IN_PROGRESS (a live claim exists) | job fence errors.
local now_ms
if ARGV[5] ~= nil and ARGV[5] ~= '' then
  now_ms = tonumber(ARGV[5])               -- test/clock override (JobQueue(clock=...))
else
  local t = redis.call('TIME')                  -- production: Redis server time
  now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
-- ---- fencing guard: terminal -> (worker_id, epoch) -> lease ----
local f = redis.call('HMGET', KEYS[1], 'state', 'worker_id', 'epoch', 'lease_expires_ms', 'attempt')
local state = f[1]
if not state then return {err = 'ERR_MISSING'} end
if state == 'VERIFIED' or state == 'DEAD_LETTER' then return {err = 'ERR_TERMINAL'} end
if ARGV[1] == '' or f[2] ~= ARGV[1] or tonumber(f[3]) ~= tonumber(ARGV[2]) then
  return {err = 'ERR_FENCED'}
end
if now_ms > tonumber(f[4] or '0') then return {err = 'ERR_LEASE_EXPIRED'} end
-- ---- end guard ----
local status = redis.call('HGET', KEYS[2], 'status')
if status == 'COMMITTED' then
  return {'ALREADY_COMMITTED', redis.call('HGET', KEYS[2], 'receipt_json') or ''}
end
local prev_epoch = ''
if status == 'IN_PROGRESS' then
  if now_ms < tonumber(redis.call('HGET', KEYS[2], 'lock_until_ms') or '0') then
    return {err = 'ERR_EFFECT_IN_PROGRESS'}
  end
  prev_epoch = redis.call('HGET', KEYS[2], 'epoch') or ''
end
local lock_until = now_ms + tonumber(ARGV[4])
redis.call('HSET', KEYS[2], 'status', 'IN_PROGRESS', 'worker_id', ARGV[1], 'epoch', ARGV[2],
           'lock_until_ms', tostring(lock_until), 'updated_at', tostring(now_ms))
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[3]))
return {'CLAIMED', tostring(lock_until), prev_epoch}
