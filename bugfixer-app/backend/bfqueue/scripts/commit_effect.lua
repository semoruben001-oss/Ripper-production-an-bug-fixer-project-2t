-- commit_effect.lua: record the receipt for a claimed effect (fenced).
-- KEYS[1] = job hash          ({bf}:job:{job_id})
-- KEYS[2] = effect hash       ({bf}:fx:{job_id}:{effect_name})
-- ARGV[1] = worker_id
-- ARGV[2] = epoch
-- ARGV[3] = receipt_json
-- ARGV[4] = effect_ttl_sec
-- ARGV[5] = now_ms override ('' => Redis TIME)
--
-- The job fence must hold AND the effect must still be IN_PROGRESS under this exact
-- (worker_id, epoch); a stale epoch or an already COMMITTED effect is ERR_EFFECT_FENCED, so a
-- committed receipt is never overwritten. Returns 'COMMITTED'.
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
local fx = redis.call('HMGET', KEYS[2], 'status', 'worker_id', 'epoch')
if fx[1] ~= 'IN_PROGRESS' or fx[2] ~= ARGV[1] or tonumber(fx[3]) ~= tonumber(ARGV[2]) then
  return {err = 'ERR_EFFECT_FENCED'}
end
redis.call('HSET', KEYS[2], 'status', 'COMMITTED', 'receipt_json', ARGV[3], 'lock_until_ms', '0',
           'updated_at', tostring(now_ms))
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[4]))
return 'COMMITTED'
