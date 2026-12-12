-- promote_due_retries.lua: move matured backoff jobs from the retry zset into their queue.
-- KEYS[1] = retry zset        ({bf}:retry_zset)
-- KEYS[2] = default queue     ({bf}:queue:default)  fallback if the job has no priority recorded
-- ARGV[1] = batch_size
-- ARGV[2] = job hash key prefix, e.g. "{bf}:job:"
-- ARGV[3] = queue key prefix,    e.g. "{bf}:queue:"   (queue = ARGV[3] .. priority)
-- ARGV[4] = now_ms override ('' => Redis TIME)
--
-- Returns the number promoted. Only jobs still in RETRY_WAIT are promoted (a retry entry for a
-- job in any other state is dropped), so promotion cannot resurrect a terminal job.
-- Like claim_job, the job/queue keys are derived inside the script: hash-tag them on Cluster.
local now_ms
if ARGV[4] ~= nil and ARGV[4] ~= '' then
  now_ms = tonumber(ARGV[4])               -- test/clock override (JobQueue(clock=...))
else
  local t = redis.call('TIME')                  -- production: Redis server time
  now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now_ms, 'LIMIT', 0, tonumber(ARGV[1]))
local promoted = 0
for _, job_id in ipairs(due) do
  if redis.call('ZREM', KEYS[1], job_id) == 1 then
    local job_key = ARGV[2] .. job_id
    local f = redis.call('HMGET', job_key, 'state', 'priority')
    if f[1] == 'RETRY_WAIT' then
      local queue = KEYS[2]
      if f[2] and f[2] ~= '' then queue = ARGV[3] .. f[2] end
      redis.call('HSET', job_key, 'state', 'QUEUED', 'worker_id', '', 'lease_expires_ms', '0',
                 'updated_at', tostring(now_ms))
      redis.call('LPUSH', queue, job_id)
      promoted = promoted + 1
    end
  end
end
return promoted
