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
- **Family ownership shares** (assumption, agreed 10 Dec): 14 families with unequal shares that sum to 100%:
  18, 14, 11, 9, 8, 7, 6, 5.5, 5, 4.5, 4, 3, 2.5, 2.5 (Families 1–14, no real names). The `/family` page shows
  Family 7 (6%), a mid-sized family. Values live in `FAMILY_SHARES_PCT` in `anchorline/config.py`.
- **Macro days** (official BLS, Census, BEA and Fed calendars, checked 10 Dec 2026). They only shrink position
  size, never trigger a trade: Tue 15 Dec PPI (85%), Wed 16 Dec retail sales (85%), Fri 18 Dec quadruple
  witching (90%). No CPI (released 10 Dec) and no FOMC meeting (8–9 Dec) fall in the test week.
- **SEC EDGAR contact:** EDGAR requires automated readers to name a contact email, so requests carry
  "Anchorline Pilot <bot address>" (agreed 10 Dec).

### Pilot start (assumption log)
- The scheduler was not connected until Mon 14 Dec 15:40 ET, after the entry window closed, so the system placed no
  trades on Monday. Live paper trading (orders on, reports to Karthik's address) began Mon 14 Dec 15:45 ET.
  Trading days for entries: 15, 16, 17 Dec and Fri 18 Dec before 11:00 ET. The pace rule lowers the score bar
  automatically when the trade count falls behind the 20-trade target.
- Score fix (15 Dec, before the first live session): source trust now enters the score relative to its neutral
  starting value (trust / 0.5), so a new source counts x1.0 instead of halving every idea. Before the fix, a
  materiality-3 story could never clear the bar. Trust still lowers the score for sources that keep being wrong
  (floor 0.2 -> x0.4) and raises it for reliable ones (ceiling 0.9 -> x1.8).
- Test data removed before the pilot: the 10 Dec dry-run candidates, pre-launch portfolio snapshots, and one
  test email (the builder's address temporarily allowed in place of Karthik's to test the email path).
- Day-1 fixes (Tue 15 Dec, after the close):
  - Alpaca reports order sides in capitals ("SELL"); a case-sensitive check made protected positions look
    unprotected, so reconcile kept retrying and crashed. Amrize (AMRZ) went unprotected and unrecorded until the
    fix; both positions got their stop/target after the close, before any further trading. Reconcile now handles
    each trade separately so one failure cannot block the rest.
  - The free data feed quotes IEX only, which showed fake 3-11% spreads on very liquid stocks (RTX, WM, TSLA) and
    caused about 11 wrong rejections. For stocks trading over $50M a day, an IEX spread above 1% is now treated as
    unreliable: it is hidden from the devil's advocate, the limit price uses the last trade, and the spread rule is
    met by liquidity. Less liquid stocks still must show a spread of 1% or less.
  - The end-of-day job read same-day prices from a feed the free plan delays 15 minutes; it now uses IEX.
  - Gemini's free tier returned "overloaded" on about 58% of calls; overloaded calls now fall back to
    gemini-3.1-flash-lite, then gemini-flash-lite-latest.
  - AMRZ's 1-day plan (analyst upgrade) meant selling on Tue; the exit job was down, so it is sold on Wed at
    15:45 ET (day 2, still inside the 3-day rule).
- Decision (Wed 16 Dec, after the close): filters kept strict. Review found the devil's advocate never returned
  "proceed" (29 reject, 14 reduce of 43), many ideas missed the score bar by about 0.01, and two losses cut fiscal.ai's
  trust from 0.50 to 0.33. A moderate loosening was offered (expected 12-16 completed trades instead of fewer);
  the owner chose to keep the rules as they are, putting trade quality ahead of the 20-trade target, in line with
  "a trade without a good reason is worse than no trade".
- Decision (Fri 18 Dec, 8:15 am ET): the owner changed course to prioritise the committee's 20-trade minimum on the
  last day. Rules version 2 loosened the quality filters only: score bar 0.30 -> 0.15 (floor 0.12), minimum
  confidence 0.55 -> 0.50, devil's advocate advisory (a "reject" halves the size instead of blocking), up to 20 entries
  and 25 open positions, Friday cutoff 11:00 -> 14:30 ET, minimum order $1,000 -> $500. Hard rules unchanged: one news
  event and a written reason per trade, 10% cap per stock, cash reserve, no margin or shorting, everything sold by
  3:45 pm ET. Result: 20 entries by noon ET (27 trades in the pilot), all protected, largest position 2.2%.
