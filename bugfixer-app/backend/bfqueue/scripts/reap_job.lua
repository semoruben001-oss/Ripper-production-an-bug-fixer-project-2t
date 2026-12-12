-- reap_job.lua: atomically reclaim ONE job whose lease has expired.
-- A single script, so it cannot interleave with advance/heartbeat/finalize.
-- KEYS[1] = inflight zset     ({bf}:inflight)
-- KEYS[2] = default queue     ({bf}:queue:default), fallback if the job has no priority recorded
-- KEYS[3] = dead-letter list  ({bf}:dlq)
-- ARGV[1] = job_id
-- ARGV[2] = max_attempts
-- ARGV[3] = job hash key prefix, e.g. "{bf}:job:"
-- ARGV[4] = queue key prefix,    e.g. "{bf}:queue:"   (queue = ARGV[4] .. priority)
-- ARGV[5] = now_ms override ('' => Redis TIME)
--
-- Returns nil unless it reaped, else 'QUEUED' | 'DEAD_LETTER'. It reaps only if the member is
-- still in inflight, the job is in a leased state, and now_ms > lease_expires_ms (so a heartbeat
-- that landed after the caller listed it wins). It does not touch epoch or attempt: the next
-- claim bumps epoch, which fences the stalled worker. An inflight entry whose job is terminal,
-- QUEUED, RETRY_WAIT or missing is an orphan: it is dropped and the job is left untouched.
local now_ms
if ARGV[5] ~= nil and ARGV[5] ~= '' then
  now_ms = tonumber(ARGV[5])               -- test/clock override (JobQueue(clock=...))
else
  local t = redis.call('TIME')                  -- production: Redis server time
  now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  return nil
end
local job_key = ARGV[3] .. ARGV[1]
local f = redis.call('HMGET', job_key, 'state', 'lease_expires_ms', 'attempt', 'priority')
local state = f[1]
if state ~= 'CLAIMED' and state ~= 'LOCALIZING' and state ~= 'SYNTHESIZING' and state ~= 'VERIFYING' then
  redis.call('ZREM', KEYS[1], ARGV[1])
  return nil
end
if now_ms <= tonumber(f[2] or '0') then
  return nil
end
redis.call('ZREM', KEYS[1], ARGV[1])
local attempt = tonumber(f[3] or '1')
if attempt >= tonumber(ARGV[2]) then
  redis.call('HSET', job_key, 'state', 'DEAD_LETTER', 'worker_id', '', 'lease_expires_ms', '0',
             'last_error', 'MAX_ATTEMPTS_EXCEEDED_ON_STALL', 'updated_at', tostring(now_ms))
  redis.call('LPUSH', KEYS[3], ARGV[1])
  return 'DEAD_LETTER'
end
local queue = KEYS[2]
if f[4] and f[4] ~= '' then
  queue = ARGV[4] .. f[4]
end
redis.call('HSET', job_key, 'state', 'QUEUED', 'worker_id', '', 'lease_expires_ms', '0',
           'last_error', 'LEASE_EXPIRED_STALL', 'updated_at', tostring(now_ms))
redis.call('LPUSH', queue, ARGV[1])
return 'QUEUED'
