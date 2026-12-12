-- finalize_job.lua: fenced exit from the pipeline.
-- KEYS[1] = inflight zset     ({bf}:inflight)
-- KEYS[2] = retry zset        ({bf}:retry_zset)   score = due_ms
-- KEYS[3] = dead-letter list  ({bf}:dlq)
-- KEYS[4] = job hash          ({bf}:job:{job_id})
-- ARGV[1] = job_id
-- ARGV[2] = worker_id
-- ARGV[3] = epoch
-- ARGV[4] = outcome: 'SUCCESS' (VERIFYING -> VERIFIED) | 'RETRYABLE_FAIL' | 'FATAL_FAIL'
-- ARGV[5] = max_attempts
-- ARGV[6] = error_msg
-- ARGV[7] = audit_ttl_sec     (TTL on the VERIFIED job hash; 86400 = 24h)
-- ARGV[8] = retry_delay_ms    (backoff; due_ms = now + delay, computed with the server clock)
-- ARGV[9] = now_ms override ('' => Redis TIME)
--
-- SUCCESS needs a live lease (now <= lease_expires_ms). A failure report only needs
-- (worker_id, epoch): the caller is still the sole owner even if its lease just lapsed, and
-- reporting the failure is the safest thing to do with that ownership.
-- Every exit ZREMs inflight, clears worker_id and sets lease_expires_ms=0.
-- Returns 'VERIFIED' | 'RETRY_WAIT' | 'DEAD_LETTER' or an error reply.
local now_ms
if ARGV[9] ~= nil and ARGV[9] ~= '' then
  now_ms = tonumber(ARGV[9])               -- test/clock override (JobQueue(clock=...))
else
  local t = redis.call('TIME')                  -- production: Redis server time
  now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
-- ---- fencing guard: terminal -> (worker_id, epoch) -> lease ----
local f = redis.call('HMGET', KEYS[4], 'state', 'worker_id', 'epoch', 'lease_expires_ms', 'attempt')
local state = f[1]
if not state then return {err = 'ERR_MISSING'} end
if state == 'VERIFIED' or state == 'DEAD_LETTER' then return {err = 'ERR_TERMINAL'} end
if ARGV[2] == '' or f[2] ~= ARGV[2] or tonumber(f[3]) ~= tonumber(ARGV[3]) then
  return {err = 'ERR_FENCED'}
end
-- ---- end guard ----
if ARGV[4] == 'SUCCESS' then
  if now_ms > tonumber(f[4] or '0') then return {err = 'ERR_LEASE_EXPIRED'} end
  if state ~= 'VERIFYING' then return {err = 'ERR_ILLEGAL_EDGE'} end
  redis.call('ZREM', KEYS[1], ARGV[1])
  redis.call('HSET', KEYS[4], 'state', 'VERIFIED', 'worker_id', '', 'lease_expires_ms', '0',
             'last_error', '', 'updated_at', tostring(now_ms))
  redis.call('EXPIRE', KEYS[4], tonumber(ARGV[7]))
  return 'VERIFIED'
end
if ARGV[4] ~= 'RETRYABLE_FAIL' and ARGV[4] ~= 'FATAL_FAIL' then
  return {err = 'ERR_BAD_ARGS'}
end
local attempt = tonumber(f[5] or '1')
redis.call('ZREM', KEYS[1], ARGV[1])
if ARGV[4] == 'FATAL_FAIL' or attempt >= tonumber(ARGV[5]) then
  redis.call('HSET', KEYS[4], 'state', 'DEAD_LETTER', 'worker_id', '', 'lease_expires_ms', '0',
             'last_error', ARGV[6], 'updated_at', tostring(now_ms))
  redis.call('LPUSH', KEYS[3], ARGV[1])
  return 'DEAD_LETTER'
end
redis.call('HSET', KEYS[4], 'state', 'RETRY_WAIT', 'worker_id', '', 'lease_expires_ms', '0',
           'last_error', ARGV[6], 'updated_at', tostring(now_ms))
redis.call('ZADD', KEYS[2], now_ms + tonumber(ARGV[8]), ARGV[1])
return 'RETRY_WAIT'
