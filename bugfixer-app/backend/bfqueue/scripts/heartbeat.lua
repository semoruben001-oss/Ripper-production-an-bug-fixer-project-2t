-- heartbeat.lua: extend the lease without changing state.
-- KEYS[1] = inflight zset     ({bf}:inflight)
-- KEYS[2] = job hash          ({bf}:job:{job_id})
-- ARGV[1] = job_id
-- ARGV[2] = worker_id
-- ARGV[3] = epoch
-- ARGV[4] = extend_ttl_ms     (new lease = now + ttl; a lease is never shortened)
-- ARGV[5] = now_ms override ('' => Redis TIME)
--
-- Works in CLAIMED/LOCALIZING/SYNTHESIZING/VERIFYING. QUEUED/RETRY_WAIT jobs have no owner, so
-- they fail the guard with ERR_FENCED. Returns 'OK' or ERR_MISSING | ERR_TERMINAL | ERR_FENCED |
-- ERR_LEASE_EXPIRED.
local now_ms
if ARGV[5] ~= nil and ARGV[5] ~= '' then
  now_ms = tonumber(ARGV[5])               -- test/clock override (JobQueue(clock=...))
else
  local t = redis.call('TIME')                  -- production: Redis server time
  now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
-- ---- fencing guard: terminal -> (worker_id, epoch) -> lease ----
local f = redis.call('HMGET', KEYS[2], 'state', 'worker_id', 'epoch', 'lease_expires_ms', 'attempt')
local state = f[1]
if not state then return {err = 'ERR_MISSING'} end
if state == 'VERIFIED' or state == 'DEAD_LETTER' then return {err = 'ERR_TERMINAL'} end
if ARGV[2] == '' or f[2] ~= ARGV[2] or tonumber(f[3]) ~= tonumber(ARGV[3]) then
  return {err = 'ERR_FENCED'}
end
if now_ms > tonumber(f[4] or '0') then return {err = 'ERR_LEASE_EXPIRED'} end
-- ---- end guard ----
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  return {err = 'ERR_FENCED'}
end
local new_expires = math.max(now_ms + tonumber(ARGV[4]), tonumber(f[4] or '0'))
redis.call('ZADD', KEYS[1], 'XX', new_expires, ARGV[1])
redis.call('HSET', KEYS[2], 'lease_expires_ms', tostring(new_expires), 'updated_at', tostring(now_ms))
return 'OK'
