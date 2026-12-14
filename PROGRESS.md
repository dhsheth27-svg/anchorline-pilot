# Anchorline pilot: progress

Legend: ✅ done · ⏳ in progress · ❌ not started

## Setup
- ✅ Machine check (Python 3.12, git, GitHub login, Railway tool)
- ✅ Project folder linked to GitHub repo `anchorline-pilot` (private)
- ✅ 1. Alpaca paper keys: account PA3AP3XRE, $100,000 cash, flat, news feed works
- ✅ 2. Gemini API key works; model `gemini-3.5-flash-lite` available, JSON test call passed
- ✅ 3. Mailbox connected by Google sign-in (send + read only); bot address = `+anchorline` alias
- ❌ 3b. Re-do the Google sign-in on 13 Dec (testing-mode access lasts 7 days)
- ✅ 4. Alert email set (your plain Mesa address)
- ✅ 5a. Neon database `anchorline-pilot` (US East), 15 tables created
- ✅ 5b. Vercel project `anchorline-pilot` created
- ✅ 5c. cron-job.org triggers /api/tick every 5 min (since Mon 14 Dec 15:40 ET)
- ✅ 7. Decisions: family shares (Family 7 shown), macro-day sizing, EDGAR contact — in config, tested
- ❌ 8. UptimeRobot (after deploy)

## Core build (10–11 Dec)
- ✅ Config, database, paper-only startup check (8 tests pass; live check passed: no shorting, margin 1×, options off)
- ✅ News intake and archive
- ✅ Classification and scoring
- ✅ Risk module with tests
- ✅ Execution and exits
- ✅ Learning loop
- ✅ Outgoing email
- ✅ Incoming email
- ✅ Basic dashboard
- ✅ Deploy, scheduler, heartbeat, reconciliation
- ⏳ Dry run: live dry-run tick on 10 Dec worked end to end (news → Gemini → score); replay of 7–10 Dec next
- ❌ Live paper session (night of 11 Dec IST)

## Features (12 Dec, priority order)
- ✅ Trade pages · ✅ Devil's advocate · ✅ Shadow portfolio · ✅ Question replies · ✅ Funnel · ✅ Post-mortems · ✅ End-of-pilot report · ✅ Playbook + ATR sizing · ✅ Corroboration · ✅ Macro-day factor · ✅ Trust by (source, event) · ❌ Language toggle · ✅ Export

## Pre-launch (13 Dec)
- ❌ After pilot: remove the app at myaccount.google.com/permissions
- ⏳ Tests (54 passing), link test, email tests · ❌ README · ❌ Account reset to $100k · ❌ Final checklist


Live dashboard: https://anchorline-pilot-green.vercel.app — LIVE paper trading since Mon 14 Dec 15:45 ET; reports to squad_1@
- ❌ URGENT: Google sign-in (testing mode) expires ~17 Dec; redo it before then or reports and replies stop
