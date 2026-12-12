-- advance_stage.lua: fenced stage transition + lease reset to now + stage_ttl.
-- Allowed edges: CLAIMED:LOCALIZING, LOCALIZING:SYNTHESIZING, SYNTHESIZING:VERIFYING.
-- KEYS[1] = inflight zset     ({bf}:inflight)
-- KEYS[2] = job hash          ({bf}:job:{job_id})
-- ARGV[1] = job_id
-- ARGV[2] = worker_id
-- ARGV[3] = epoch             (fencing token from claim)
-- ARGV[4] = from_state
-- ARGV[5] = to_state
-- ARGV[6] = stage_ttl_ms
-- ARGV[7] = now_ms override ('' => Redis TIME)
--
-- Returns 'OK' or an error reply: ERR_ILLEGAL_EDGE | ERR_MISSING | ERR_TERMINAL | ERR_FENCED |
-- ERR_LEASE_EXPIRED | ERR_STATE_MISMATCH.
local allowed = {['CLAIMED:LOCALIZING'] = true, ['LOCALIZING:SYNTHESIZING'] = true,
                 ['SYNTHESIZING:VERIFYING'] = true}
if not allowed[ARGV[4] .. ':' .. ARGV[5]] then
  return {err = 'ERR_ILLEGAL_EDGE'}
end
local now_ms
if ARGV[7] ~= nil and ARGV[7] ~= '' then
  now_ms = tonumber(ARGV[7])               -- test/clock override (JobQueue(clock=...))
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
if state ~= ARGV[4] then
  return {err = 'ERR_STATE_MISMATCH'}
end
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  return {err = 'ERR_FENCED'}  -- lease holder without an inflight entry cannot happen; fail closed
end
local new_expires = now_ms + tonumber(ARGV[6])
redis.call('ZADD', KEYS[1], 'XX', new_expires, ARGV[1])
redis.call('HSET', KEYS[2], 'state', ARGV[5], 'lease_expires_ms', tostring(new_expires),
           'updated_at', tostring(now_ms))
return 'OK'
