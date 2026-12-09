# Scale rare cases

Read the current stage and the growth plan in `.harness/profile.md`, then use the cases for the next stage. Each case names the stage move where it usually appears.

### Unbounded query (mvp to growth)
- Trigger: a list endpoint or job with no limit meets a table that has grown.
- Symptom: slow pages, memory spikes, timeouts that did not exist at launch.
- Reproduce: seed the table with the row count the next checkpoint names, then call the endpoint.
- Expected: every list is paginated with a maximum page size; jobs work in batches.

### N+1 queries (mvp to growth)
- Trigger: a loop that runs one query per item.
- Symptom: response time grows with the number of items; the database connection count climbs.
- Reproduce: seed 1,000 items and count queries per request with the ORM's query log.
- Expected: a fixed number of queries per request regardless of item count.

### Overlapping scheduled jobs (mvp to growth)
- Trigger: a scheduled job takes longer than its interval, or runs on two instances after scaling out.
- Symptom: the same email sent twice; double processing; lock contention.
- Reproduce: make the job sleep past its interval, or start two app instances with the scheduler on.
- Expected: one runner per job through a lock or a single scheduler; each item is processed idempotently.

### Third-party rate limits (mvp to growth)
- Trigger: traffic grows past a provider's rate limit.
- Symptom: HTTP 429 errors under load; features fail only at peak.
- Reproduce: stub the provider to return 429 after N calls per second, then replay peak traffic from the profile.
- Expected: client-side rate limiting, backoff that honours `Retry-After`, and a queue for work that can wait.

### Long migration lock (growth to scale)
- Trigger: a schema change on a large table takes a lock for minutes.
- Symptom: writes block during deploy; the site goes down for the length of the migration.
- Reproduce: run the migration against a copy with production-sized data and time it.
- Expected: expand-and-contract migrations, online schema change tools, or batched backfills.

### Cache stampede (growth to scale)
- Trigger: a hot cache key expires and many requests rebuild it at once.
- Symptom: a load spike on the database every time the key expires.
- Reproduce: expire a hot key while replaying peak traffic.
- Expected: one rebuild per key (a lock or request coalescing), early refresh, or jittered TTLs.

### Retry storm (growth to scale)
- Trigger: a dependency slows down and every client retries at once.
- Symptom: the dependency cannot recover because retries multiply its load.
- Reproduce: slow the dependency with netem or a fault proxy and watch the request rate to it.
- Expected: exponential backoff with jitter, retry budgets, and a circuit breaker.

### Hot partition (growth to scale)
- Trigger: one key, tenant or shard gets most of the traffic.
- Symptom: one node saturates while the rest are idle.
- Reproduce: replay traffic where one tenant sends most of the requests.
- Expected: keys spread load; the biggest tenants can be isolated.
