-- enqueue_job.lua: create the job record and queue it, with an optional idempotency lock.
-- KEYS[1] = queue list        ({bf}:queue:{priority})
-- KEYS[2] = job hash          ({bf}:job:{job_id})
-- KEYS[3] = dedup key         ({bf}:dedup:{idem_key})   -- optional; omit for no dedup
-- ARGV[1] = job_id
-- ARGV[2] = dedup ttl seconds (only used when KEYS[3] present)
-- ARGV[3] = priority name
-- ARGV[4] = payload ('' for none)
-- ARGV[5] = idem_key ('' for none)
-- ARGV[6] = now_ms override ('' => Redis TIME)
--
-- Returns {'ENQUEUED'|'DUPLICATE', job_id}. DUPLICATE carries the id of the job that already
-- represents this request (the dedup holder, or the existing job when job_id is already taken).
-- An existing job record is never overwritten.
local now_ms
if ARGV[6] ~= nil and ARGV[6] ~= '' then
  now_ms = tonumber(ARGV[6])               -- test/clock override (JobQueue(clock=...))
else
  local t = redis.call('TIME')                  -- production: Redis server time
  now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
if redis.call('EXISTS', KEYS[2]) == 1 then
  return {'DUPLICATE', ARGV[1]}
end
if KEYS[3] then
  if not redis.call('SET', KEYS[3], ARGV[1], 'NX', 'EX', tonumber(ARGV[2])) then
    return {'DUPLICATE', redis.call('GET', KEYS[3]) or ARGV[1]}
  end
end
redis.call('HSET', KEYS[2], 'state', 'QUEUED', 'worker_id', '', 'epoch', '0', 'attempt', '0',
           'lease_expires_ms', '0', 'updated_at', tostring(now_ms), 'last_error', '',
           'priority', ARGV[3], 'idem_key', ARGV[5])
if ARGV[4] ~= '' then
  redis.call('HSET', KEYS[2], 'payload', ARGV[4])
end
redis.call('LPUSH', KEYS[1], ARGV[1])
return {'ENQUEUED', ARGV[1]}
