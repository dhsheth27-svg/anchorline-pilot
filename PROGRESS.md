# Anchorline pilot: progress

Legend: ✅ done · ⏳ in progress · ❌ not started

## Setup
- ✅ Machine check (Python 3.12, git, GitHub login, Railway tool)
- ✅ Project folder linked to GitHub repo `anchorline-pilot` (private)
- ✅ 1. Alpaca paper keys: account PA3AP3XRE, $100,000 cash, flat, news feed works
- ✅ 2. Gemini API key works; model `gemini-3.5-flash-lite` available, JSON test call passed
- ⏳ 3. Gmail: your personal account + `+anchorline` alias, app password needed
- ❌ 4. Your alert email in `.env`
- ✅ 5a. Neon database `anchorline-pilot` (US East), 15 tables created
- ✅ 5b. Vercel project `anchorline-pilot` created
- ❌ 5c. cron-job.org free account to trigger the schedule (after first deploy, ~5 min)
- ❌ 7. Decisions: model, AI cap, family shares, macro dates
- ❌ 8. UptimeRobot (after deploy)

## Core build (10–11 Dec)
- ✅ Config, database, paper-only startup check (8 tests pass; live check passed: no shorting, margin 1×, options off)
- ❌ News intake and archive
- ❌ Classification and scoring
- ❌ Risk module with tests
- ❌ Execution and exits
- ❌ Learning loop
- ❌ Outgoing email
- ❌ Incoming email
- ❌ Basic dashboard
- ❌ Deploy, scheduler, heartbeat, reconciliation
- ❌ Dry run (7–10 Dec news)
- ❌ Live paper session (night of 11 Dec IST)

## Features (12 Dec, priority order)
- ❌ Trade pages · ❌ Devil's advocate · ❌ Shadow portfolio · ❌ Question replies · ❌ Funnel · ❌ Post-mortems · ❌ End-of-pilot report · ❌ Playbook + ATR sizing · ❌ Corroboration · ❌ Macro-day factor · ❌ Trust by (source, event) · ❌ Language toggle · ❌ Export

## Pre-launch (13 Dec)
- ❌ After pilot: revoke the Gmail app password
- ❌ Tests, link test, email tests · ❌ README · ❌ Account reset to $100k · ❌ Final checklist
