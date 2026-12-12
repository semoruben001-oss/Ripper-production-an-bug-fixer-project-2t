-- claim_job.lua: QUEUED -> CLAIMED. Atomically pop one job and lease it to a worker.
-- KEYS[1] = queue list        ({bf}:queue:default | {bf}:queue:{priority})
-- KEYS[2] = inflight zset     ({bf}:inflight)
-- ARGV[1] = worker_id         (non-empty)
-- ARGV[2] = lease_ttl_ms
-- ARGV[3] = job hash key prefix, e.g. "{bf}:job:"   (job key = ARGV[3] .. job_id)
-- ARGV[4] = now_ms override ('' => Redis TIME)
--
-- Returns nil when nothing is claimable, else {job_id, epoch, attempt, lease_expires_ms}.
-- epoch is the fencing token: +1 on every lease grant. attempt is +1 too.
--
-- NOTE: the job hash key is derived inside the script, so it is NOT declared in KEYS. That is
-- only valid on a single node or on Redis Cluster when every key shares a hash tag ("{bf}").
if ARGV[1] == '' then
  return {err = 'ERR_BAD_ARGS'}
end
local now_ms
if ARGV[4] ~= nil and ARGV[4] ~= '' then
  now_ms = tonumber(ARGV[4])               -- test/clock override (JobQueue(clock=...))
else
  local t = redis.call('TIME')                  -- production: Redis server time
  now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
while true do
  local job_id = redis.call('RPOP', KEYS[1])
  if not job_id then
    return nil
  end
  local job_key = ARGV[3] .. job_id
  -- Single-active-lease guard: only a job that is really QUEUED and not already in-flight may be
  -- leased. A stale/duplicate queue entry is dropped, never double-leased.
  if redis.call('HGET', job_key, 'state') == 'QUEUED' and not redis.call('ZSCORE', KEYS[2], job_id) then
    local expires_ms = now_ms + tonumber(ARGV[2])
    redis.call('ZADD', KEYS[2], expires_ms, job_id)
    redis.call('HSET', job_key, 'state', 'CLAIMED', 'worker_id', ARGV[1],
               'lease_expires_ms', tostring(expires_ms), 'updated_at', tostring(now_ms))
    local epoch = redis.call('HINCRBY', job_key, 'epoch', 1)
    local attempt = redis.call('HINCRBY', job_key, 'attempt', 1)
    return {job_id, epoch, attempt, expires_ms}
  end
end
