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
- **AI model: Google Gemini, free tier** (chosen over Claude to keep running cost at $0). The brief suggested
  Claude; the owner chose the free option. Risk: the free tier limits requests per minute and per day. To stay
  well inside it, plain code drops irrelevant news before the AI sees it (no ticker, stale, duplicate, price
  or volume filters), several news items are classified in one request, and calls are spaced out. If the daily
  limit is still hit, the system behaves as the AI-spending cap requires: it keeps managing exits and sending
  emails but stops scoring new news, and the report says so.
  Google does not publish fixed free-tier numbers per model; they are shown per project on the AI Studio
  rate-limit page, and the daily quota resets at midnight Pacific (3:00 am ET), before the 7:00 am ET news sweep.
  The free tier lets Google use submitted content to improve its products. News is public, but Karthik's emails
  are also sent to the model for sorting, so no confidential client data should be emailed to the bot.
- **Email: the owner's Mesa Google mailbox (chosen 10 Dec) with a `+anchorline` alias, connected by Google sign-in (OAuth)**
  (chosen over a separate bot account and over an app password). It reuses the OAuth app from an earlier project,
  asking only for `gmail.send` and `gmail.readonly`. Graders and Karthik write to `<you>+anchorline@<domain>`,
  which is delivered to the same inbox. Privacy rules enforced in code:
  - The inbox check asks Gmail only for messages addressed to the alias. Other mail is never downloaded,
    stored, logged, shown on the dashboard or sent to the AI.
  - Of the alias mail, only mail from Karthik's address that passes SPF/DKIM is acted on. Everything else is
    logged as "received and ignored", never answered.
  - Karthik's address is on the same school domain. Failure alerts go to the owner's plain Mesa address
    (not the alias), so the bot never reads its own alerts.
  - The OAuth app is in Google's testing mode, so access expires 7 days after sign-in. It is renewed on 13 Dec
    (lasting through the pilot) and revoked at myaccount.google.com/permissions afterwards.
