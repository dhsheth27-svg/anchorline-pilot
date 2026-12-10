# Anchorline pilot

News-driven paper-trading system (Mesa end-term build). Full README comes in Phase 11.

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in keys
.venv/bin/python -m pytest -q
.venv/bin/python -m anchorline check
```

## Decisions and assumptions (filled in as we go)

- **Hosting: Vercel Pro + Neon Postgres (US East).** Vercel's free plan only allows once-a-day scheduled jobs,
  so Pro is required. Vercel calls its scheduled jobs "best effort" (no retries, a run can be missed or fire twice),
  so every 5 minutes one `tick` endpoint runs whatever is due, catches up on anything missed, and takes a database
  lock so no job runs twice. Orders are also protected by unique `client_order_id`s.
- **Database region:** US East, next to Alpaca and Vercel's `iad1` region, to keep order latency low.
