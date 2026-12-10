# Anchorline pilot

News-driven paper-trading system (Mesa end-term build). Full README comes in Phase 11.

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in keys
.venv/bin/python -m pytest -q
.venv/bin/python -m anchorline check
```

## Decisions and assumptions (filled in as we go)

- **Hosting: Vercel (free Hobby plan) + Neon Postgres + cron-job.org (free).** Vercel's free plan only allows
  once-a-day scheduled jobs, so a free outside scheduler, cron-job.org, calls one secret-protected `tick` endpoint
  every 5 minutes. Each tick runs whatever is due (news sweeps, entries, the 3:45 pm ET exit job, inbox check),
  catches up on anything a missed tick skipped, works in chunks short enough for the scheduler's 30-second wait and
  Vercel's 5-minute function limit, and takes a database lock so no job runs twice. Orders are also protected by
  unique `client_order_id`s. A missed tick only delays work by 5 minutes, and the heartbeat alert emails the builder
  if any job misses its slot.
- **Database region:** US East, next to Alpaca and Vercel's `iad1` region, to keep order latency low.
