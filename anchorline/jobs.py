"""The scheduler (brief section 4), driven by one `tick()` called every 5 minutes by cron-job.org.

Each tick:
1. takes a database lock (so two ticks never overlap; works through Neon's connection pooler),
2. reconciles our trades with Alpaca and snapshots the book,
3. runs every job whose slot has come and that has not succeeded yet today (so a missed tick catches up),
4. stops starting new work after ~25 s, leaving the rest for the next tick,
5. emails the builder (never Karthik) if a job missed its slot or failed.
Every job run is logged to run_log.
"""
from __future__ import annotations

import time as _time
import traceback
import uuid
from datetime import date, datetime, time, timedelta, timezone

import httpx
from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from . import execution as X
from . import news as N
from .clock import both, load_calendar
from .config import ET, IST, Settings
from .db import (alerts, candidates, emails_out, equity_daily, init_db, locks, make_engine, news_items,
                 position_snapshots, run_log, shadow_portfolio, trades)
from .emailer import Gmail, send_logged
from .llm import BudgetExceeded, Gemini, LLMError
from .pipeline import Ctx, classify_pending, current_rules, enter, shortlist, sweep
from .reports import daily_report, data_context
from .risk import Held, plan_exits

BUDGET_S = 25.0  # cron-job.org waits 30 s for a reply
LOCK_TTL = timedelta(minutes=4)
FINAL_REPORT_AT = datetime(2026, 12, 19, 10, 0, tzinfo=IST)

# name: (kind, ET time or minutes, window end ET, trading days only)
SCHEDULE = {
    "news_sweep_1": ("at", time(7, 0), time(9, 30), True),
    "daily_report": ("at", time(8, 30), time(23, 59), True),
    "decide": ("at", time(9, 0), time(15, 0), True),
    "entries": ("at", time(9, 35), time(15, 0), True),
    **{f"intraday_{h}": ("at", time(h, 0), time(h, 50), True) for h in (10, 11, 12, 13, 14, 15)},
    "exits": ("at", time(15, 45), time(15, 59), True),
    "exits_retry": ("at", time(15, 52), time(15, 59), True),
    "end_of_day": ("at", time(16, 15), time(23, 59), True),
}
INBOX_EVERY = timedelta(minutes=15)
MISSED_GRACE = timedelta(minutes=20)


# ---------- context ----------

_ENG = None


def engine(s: Settings):
    global _ENG
    if _ENG is None:
        _ENG = make_engine(s.database_url)
        init_db(_ENG)
    return _ENG


def make_ctx(s: Settings | None = None, now: datetime | None = None, as_of: datetime | None = None) -> Ctx:
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.historical.news import NewsClient

    from .broker import trading_client

    s = s or Settings.from_env()
    eng = engine(s)
    tc = trading_client(s)
    http = httpx.Client(timeout=30)
    now = now or datetime.now(timezone.utc)
    return Ctx(s=s, eng=eng, tc=tc, data=StockHistoricalDataClient(s.alpaca_key, s.alpaca_secret),
               newsc=NewsClient(s.alpaca_key, s.alpaca_secret), http=http,
               llm=Gemini(s.gemini_key, s.gemini_model, eng, http=httpx.Client(timeout=60)),
               cal=load_calendar(tc, (as_of or now).astimezone(ET).date()), now=as_of or now, as_of=as_of)


# ---------- lock, logging, alerts ----------

def _lock(eng, holder: str) -> bool:
    now = datetime.now(timezone.utc)
    ins = pg_insert if eng.dialect.name == "postgresql" else sqlite_insert
    with eng.begin() as c:
        c.execute(ins(locks).values(name="tick", holder=None, expires_at=now - timedelta(seconds=1))
                  .on_conflict_do_nothing(index_elements=["name"]))
        got = c.execute(update(locks).where(locks.c.name == "tick", locks.c.expires_at < now)
                        .values(holder=holder, expires_at=now + LOCK_TTL)).rowcount
    return got == 1


def _unlock(eng, holder: str):
    with eng.begin() as c:
        c.execute(update(locks).where(locks.c.name == "tick", locks.c.holder == holder)
                  .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))


def _done_since(eng, job: str, since: datetime) -> bool:
    with eng.connect() as c:
        return c.execute(select(run_log.c.id).where(run_log.c.job == job, run_log.c.status == "ok",
                                                    run_log.c.started_at >= since).limit(1)).first() is not None


def _run(eng, job: str, fn) -> str:
    started = datetime.now(timezone.utc)
    with eng.begin() as c:
        rid = c.execute(insert(run_log).values(job=job, started_at=started, status="running")).inserted_primary_key[0]
    try:
        detail, status = str(fn())[:4000], "ok"
    except Exception:
        detail, status = traceback.format_exc()[-3000:], "error"
    with eng.begin() as c:
        c.execute(update(run_log).where(run_log.c.id == rid).values(ended_at=datetime.now(timezone.utc),
                                                                    status=status, detail=detail))
    return status


def alert(ctx: Ctx, key: str, text: str):
    """One email per problem per day, to the builder's own address (ALERT_EMAIL), never to Karthik."""
    k = f"{ctx.now_et.date()}:{key}"[:120]
    ins = pg_insert if ctx.eng.dialect.name == "postgresql" else sqlite_insert
    with ctx.eng.begin() as c:
        if not c.execute(ins(alerts).values(key=k, text=text).on_conflict_do_nothing(index_elements=["key"])).rowcount:
            return
    if ctx.s.alert_email:
        gm = Gmail(ctx.s, ctx.http)
        if gm.configured:
            send_logged(gm, ctx.eng, "alert", ctx.s.alert_email, f"[Anchorline ALERT] {key}", f"{text}\n\n{both(ctx.now)}")


# ---------- the tick ----------

def tick(now: datetime | None = None, budget_s: float = BUDGET_S) -> dict:
    t0 = _time.monotonic()
    deadline = t0 + budget_s
    s = Settings.from_env()
    eng = engine(s)
    holder = uuid.uuid4().hex
    if not _lock(eng, holder):
        return {"ok": True, "skipped": "another tick is running"}
    ran = {}
    try:
        ctx = make_ctx(s, now)
        rules, _ = current_rules(ctx.eng, ctx.now)
        today = ctx.now_et.date()
        trading = ctx.cal.is_trading_day(today)

        ran["reconcile"] = _run(eng, "reconcile", lambda: reconcile(ctx))
        last_inbox = datetime.now(timezone.utc) - INBOX_EVERY + timedelta(seconds=30)
        if not _done_since(eng, "inbox", last_inbox):
            ran["inbox"] = _run(eng, "inbox", lambda: job_inbox(ctx))

        for name, (_, at, until, trading_only) in SCHEDULE.items():
            if trading_only and not trading:
                continue
            slot = datetime.combine(today, at, ET)
            end = datetime.combine(today, until, ET)
            if ctx.now_et < slot or _done_since(eng, name, slot):
                continue
            if ctx.now_et > end:
                if ctx.now_et - slot > MISSED_GRACE:
                    alert(ctx, f"missed {name}", f"Job {name} (slot {at:%H:%M} ET) did not run before {until:%H:%M} ET.")
                continue
            if _time.monotonic() > deadline:
                break
            ran[name] = _run(eng, name, lambda n=name: JOBS[n.split("_")[0] if n.startswith("intraday") else n](ctx, rules, deadline))
            if ran[name] == "error":
                alert(ctx, f"{name} failed", f"Job {name} failed; see run_log on the dashboard.")

        # continuous work inside market hours: keep classifying/shortlisting/entering as news arrives
        if trading and time(7, 0) <= ctx.now_et.time() < time(15, 0) and _time.monotonic() < deadline:
            ran["work"] = _run(eng, "work", lambda: work(ctx, rules, deadline))
        if _time.monotonic() < deadline:
            ran["archive"] = _run(eng, "archive", lambda: archive_some(ctx, deadline))
        if ctx.now >= FINAL_REPORT_AT and not _done_since(eng, "final_report", FINAL_REPORT_AT - timedelta(days=1)):
            ran["final_report"] = _run(eng, "final_report", lambda: job_final_report(ctx, rules))
    finally:
        _unlock(eng, holder)
    return {"ok": True, "ran": ran, "seconds": round(_time.monotonic() - t0, 1)}


# ---------- jobs ----------

def spy_price_fn(ctx: Ctx):
    def f():
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockLatestTradeRequest
        try:
            return float(ctx.data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols="SPY", feed=DataFeed.IEX))["SPY"].price)
        except Exception:
            return None
    return f


def reconcile(ctx: Ctx) -> str:
    notes = X.sync(ctx.tc, ctx.eng, ctx.now, spy_price_fn(ctx))
    for n in notes:
        if n.startswith("ALERT"):
            alert(ctx, n[:80], n)
    a = ctx.tc.get_account()
    with ctx.eng.connect() as c:
        sectors = {r.ticker: r.sector for r in c.execute(select(trades.c.ticker, trades.c.sector)).all()}
    eq = float(a.equity)
    pos = [dict(ticker=p.symbol, qty=float(p.qty), market_value=float(p.market_value), pct=round(float(p.market_value) / eq, 4),
                sector=sectors.get(p.symbol, "Unknown"), unrealized_pl=float(p.unrealized_pl or 0))
           for p in ctx.tc.get_all_positions()]
    with ctx.eng.begin() as c:
        c.execute(insert(position_snapshots).values(positions=pos, equity=eq, cash=float(a.cash)))
    return "; ".join(notes) or f"in sync: {len(pos)} positions, equity {eq:,.2f}"


def job_news(ctx: Ctx, rules, deadline) -> str:
    since = ctx.cal.previous_close(ctx.now) - timedelta(hours=1)
    return f"sweep {sweep(ctx, since)}; classify {classify_pending(ctx, deadline)}"


def job_intraday(ctx: Ctx, rules, deadline) -> str:
    out = f"sweep {sweep(ctx, ctx.now - timedelta(hours=2))}"
    return out + "; " + work(ctx, rules, deadline)


def work(ctx: Ctx, rules, deadline) -> str:
    parts = [f"classify {classify_pending(ctx, deadline)}"]
    if ctx.now_et.time() >= time(9, 0):
        parts.append(f"shortlist {shortlist(ctx, rules, deadline)}")
    if ctx.now_et.time() >= time(9, 35):
        parts.append(f"enter {job_entries(ctx, rules, deadline)}")
    return "; ".join(parts)


def job_decide(ctx: Ctx, rules, deadline) -> str:
    return f"classify {classify_pending(ctx, deadline)}; shortlist {shortlist(ctx, rules, deadline)}"


def job_entries(ctx: Ctx, rules, deadline):
    start_eq = float(ctx.tc.get_account().last_equity)
    return enter(ctx, rules, lambda n: X.build_book(ctx.tc, ctx.eng, start_eq, n), deadline)


def job_exits(ctx: Ctx, rules, deadline) -> str:
    X.sync(ctx.tc, ctx.eng, ctx.now, spy_price_fn(ctx))
    today = ctx.now_et.date()
    eq = float(ctx.tc.get_account().equity)
    pos = {p.symbol: p for p in ctx.tc.get_all_positions()}
    with ctx.eng.connect() as c:
        live = c.execute(select(trades).where(trades.c.status.in_(("open", "exiting")))).all()
    held = [Held(t.ticker, float(pos[t.ticker].qty), float(pos[t.ticker].current_price),
                 t.entry_at.astimezone(ET).date(), date.fromisoformat(t.planned_exit_date), t.sector or "Unknown")
            for t in live if t.ticker in pos and t.entry_at]
    plan = plan_exits(held, rules, today, eq, ctx.cal.trading_days_between, today.isoformat() in ctx.s.flatten_dates)
    by_ticker = {t.ticker: t for t in live}
    notes = [f"{p['ticker']}: {p['reason']} -> {X.sell(ctx.tc, ctx.eng, by_ticker[p['ticker']], p['qty'], p['reason'])}"
             for p in plan]
    # also cancel any unfilled entry left on the last day
    if today.isoformat() in ctx.s.flatten_dates:
        with ctx.eng.connect() as c:
            for t in c.execute(select(trades).where(trades.c.status == "pending")).all():
                X.cancel_open_orders(ctx.tc, t.ticker)
                notes.append(f"{t.ticker}: unfilled entry cancelled for the flatten")
    return "; ".join(notes) or "no exits due"


def job_eod(ctx: Ctx, rules, deadline) -> str:
    from .classify import POSTMORTEM_SYSTEM, PostMortem
    from .llm import data_block
    from .trust import record_outcome

    today = ctx.now_et.date().isoformat()
    a = ctx.tc.get_account()
    spy = spy_price_fn(ctx)()
    ins = pg_insert if ctx.eng.dialect.name == "postgresql" else sqlite_insert
    with ctx.eng.begin() as c:
        c.execute(ins(equity_daily).values(date=today, equity=float(a.equity), cash=float(a.cash), spy_close=spy)
                  .on_conflict_do_nothing(index_elements=["date"]))
    notes = []
    with ctx.eng.connect() as c:
        done = c.execute(select(trades).where(trades.c.status == "closed", trades.c.post_mortem.is_(None))).all()
    for t in done:
        if t.win is not None:
            record_outcome(ctx.eng, t.source, t.event_type, t.id, bool(t.win), rules)
        try:
            pm = ctx.llm.call("postmortem", POSTMORTEM_SYSTEM, data_block("trade", (
                f"ticker {t.ticker}; event {t.event_type}; expected {t.reason.get('expected_move_pct')}% in "
                f"{t.reason.get('planned_exit')}; thesis: {t.reason.get('why')}; entry {t.entry_price} at {t.entry_at}; "
                f"exit {t.exit_price} at {t.exit_at} ({t.exit_reason}); return {t.return_pct}; SPY return {t.spy_return_pct}")),
                PostMortem, essential=True)
            text = f"{pm.text} [{pm.verdict.replace('_', ' ')}]"
        except (BudgetExceeded, LLMError):
            text = (f"Returned {t.return_pct or 0:+.2%} vs SPY {t.spy_return_pct or 0:+.2%} "
                    f"({'beat' if t.win else 'lagged'} the market); exit: {t.exit_reason}. (Automatic summary.)")
        with ctx.eng.begin() as c:
            c.execute(update(trades).where(trades.c.id == t.id).values(post_mortem=text))
        notes.append(f"post-mortem {t.id}")
    notes.append(shadow_update(ctx, today))
    return "; ".join(notes)


def shadow_update(ctx: Ctx, day: str) -> str:
    """Mr Anand's simulated portfolio: 100% of its equity into the day's top-ranked candidate (by final score,
    before any risk rule), bought at the open and sold at the close. No orders are placed."""
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    with ctx.eng.connect() as c:
        if c.execute(select(shadow_portfolio.c.id).where(shadow_portfolio.c.date == day, shadow_portfolio.c.equity_end.isnot(None))).first():
            return "shadow already done"
        top = c.execute(select(candidates).where(candidates.c.run_date == day, candidates.c.final_score.isnot(None),
                                                 candidates.c.direction == "long")
                        .order_by(candidates.c.final_score.desc()).limit(1)).first()
        prev = c.execute(select(shadow_portfolio).where(shadow_portfolio.c.date < day)
                         .order_by(shadow_portfolio.c.date.desc()).limit(1)).first()
    start = (prev.equity_end or prev.equity_start) if prev else 100_000.0
    row = dict(date=day, equity_start=start, equity_end=start)
    if top:
        d0 = datetime.combine(date.fromisoformat(day), time(0), ET)
        # shortcut: free plan blocks the consolidated feed for the last 15 min, so same-day open/close come from IEX
        bars = ctx.data.get_stock_bars(StockBarsRequest(symbol_or_symbols=top.ticker, timeframe=TimeFrame.Day,
                                                        start=d0, end=d0 + timedelta(days=1), feed=DataFeed.IEX)).data.get(top.ticker, [])
        if bars:
            b = bars[-1]
            row.update(ticker=top.ticker, candidate_id=top.id, open_price=b.open, close_price=b.close,
                       equity_end=round(start * b.close / b.open, 2))
    ins = pg_insert if ctx.eng.dialect.name == "postgresql" else sqlite_insert
    with ctx.eng.begin() as c:
        c.execute(ins(shadow_portfolio).values(**row).on_conflict_do_nothing(index_elements=["date"]))
    return f"shadow: {row.get('ticker', 'cash')} -> {row['equity_end']:,.2f}"


def job_report(ctx: Ctx, rules, deadline) -> str:
    today = ctx.now_et.date().isoformat()
    with ctx.eng.connect() as c:
        if c.execute(select(emails_out.c.id).where(emails_out.c.kind == "report", emails_out.c.report_date == today,
                                                   emails_out.c.sent.is_(True))).first():
            return "already sent"
        prev = [d for d in ctx.cal.days if d < ctx.now_et.date()]
        subject, text, html = daily_report(c, today, ctx.s.dashboard_url, prev[-1].isoformat() if prev else None)
    with ctx.eng.begin() as c:  # clear an earlier failed attempt (one report row per day)
        c.execute(delete(emails_out).where(emails_out.c.kind == "report", emails_out.c.report_date == today))
    gm = Gmail(ctx.s, ctx.http)
    ok = send_logged(gm, ctx.eng, "report", ctx.s.report_to, subject, text, html, report_date=today)
    if not ok:
        raise RuntimeError("daily report email failed to send")
    return f"sent to {ctx.s.report_to}"


def job_inbox(ctx: Ctx) -> str:
    from .inbox import process

    gm = Gmail(ctx.s, ctx.http)
    if not gm.configured:
        return "gmail not configured"

    def rules_fn():
        return current_rules(ctx.eng)

    def data_fn():
        with ctx.eng.connect() as c:
            return data_context(c, ctx.s.dashboard_url)
    return "; ".join(process(ctx.eng, gm, ctx.llm, ctx.s, rules_fn, data_fn, ctx.s.dashboard_url)) or "no new mail"


def archive_some(ctx: Ctx, deadline) -> str:
    """Archive.org copies for news behind trades. One per tick (archive.org is slow); never blocks a trade."""
    with ctx.eng.connect() as c:
        row = c.execute(select(news_items.c.id, news_items.c.url).join(trades, trades.c.news_id == news_items.c.id)
                        .where(news_items.c.archive_url.is_(None), news_items.c.archive_tries < 6).limit(1)).first()
    if not row or _time.monotonic() > deadline - 10:
        return "nothing to archive"
    with ctx.eng.connect() as c:
        snap = c.execute(select(news_items.c.snapshot).where(news_items.c.id == row.id)).scalar()
    if not snap:
        N.check_links(ctx.eng, ctx.http, [row.id])
    url = N.archive(ctx.http, row.url)
    with ctx.eng.begin() as c:
        c.execute(update(news_items).where(news_items.c.id == row.id).values(
            archive_url=url, archive_tries=news_items.c.archive_tries + 1))
    return f"archive {row.id}: {url or 'failed, will retry'}"


def job_final_report(ctx: Ctx, rules) -> str:
    from .final import final_report
    subject, text, html = final_report(ctx)
    gm = Gmail(ctx.s, ctx.http)
    with ctx.eng.begin() as c:
        c.execute(insert(emails_out).values(kind="final_report", to_addr=ctx.s.report_to, subject=subject, body=html,
                                            report_date="final", sent=None))
    ok = gm.configured and send_logged(gm, ctx.eng, "final_email", ctx.s.report_to, subject, text, html)
    return f"final report published; email {'sent' if ok else 'FAILED'}"


JOBS = {
    "news": job_news, "daily": job_report, "decide": job_decide, "entries": job_entries, "intraday": job_intraday,
    "exits": job_exits, "end": job_eod,
}
# map schedule names to job functions
JOBS.update({"news_sweep_1": job_news, "daily_report": job_report, "exits_retry": job_exits, "end_of_day": job_eod})
