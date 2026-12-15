"""Shared read-side views: funnel, pilot data summary, daily report, end-of-pilot report.

Everything here reads stored data only, so emails, the dashboard and Karthik's answers all show the same numbers.
"""
from __future__ import annotations

import html as H
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select

from .config import ET, FAMILY_SHARES_PCT, MACRO_DAYS, Rules
from .db import (alerts, candidates, config_versions, emails_in, equity_daily, llm_calls, news_items, position_snapshots,
                 rule_changes, shadow_portfolio, sources, trades)

STAGES = ["classify", "score", "market", "devil", "risk", "traded"]
STAGE_LABEL = {"classify": "candidates", "score": "passed score", "market": "passed market checks",
               "devil": "passed devil's advocate", "risk": "passed risk", "traded": "traded"}


def funnel(conn, day: str) -> dict:
    """News items -> candidates -> each stage passed. A candidate rejected at stage S passed every stage before S."""
    d = date.fromisoformat(day)
    lo = datetime.combine(d - timedelta(days=1), datetime.min.time(), ET).replace(hour=16)
    hi = datetime.combine(d, datetime.min.time(), ET).replace(hour=16)
    n_news = conn.execute(select(func.count()).select_from(news_items).where(news_items.c.published_at.between(lo, hi))).scalar()
    rows = conn.execute(select(candidates.c.status, candidates.c.stage).where(candidates.c.run_date == day)).all()
    reached = {s: 0 for s in STAGES}
    for r in rows:
        if r.status in ("traded", "dry_run"):
            top = len(STAGES) - 1
        elif r.status == "shortlisted":
            top = STAGES.index("devil")
        elif r.status == "pending":
            top = 0
        else:  # rejected at r.stage: passed everything before it
            top = max(0, STAGES.index(r.stage) - 1) if r.stage in STAGES else 0
        for i in range(top + 1):
            reached[STAGES[i]] += 1
    reached["classify"] = len(rows)
    return {"news items": n_news, **{STAGE_LABEL[s]: reached[s] for s in STAGES}}


def funnel_line(f: dict) -> str:
    return " -> ".join(f"{v} {k}" for k, v in f.items())


def trade_rows(conn) -> list[dict]:
    out = []
    for t in conn.execute(select(trades).order_by(trades.c.created_at)).all():
        r = t.reason or {}
        out.append(dict(id=t.id, ticker=t.ticker, status=t.status, qty=t.qty, entry_price=t.entry_price,
                        entry_at=t.entry_at, exit_price=t.exit_price, exit_at=t.exit_at, exit_reason=t.exit_reason,
                        planned_exit=t.planned_exit_date, pnl_usd=t.pnl_usd, return_pct=t.return_pct,
                        spy_return_pct=t.spy_return_pct, win=t.win, event_type=t.event_type, source=t.source,
                        sector=t.sector, headline=r.get("headline"), url=r.get("url"), why=r.get("why"),
                        post_mortem=t.post_mortem))
    return out


def latest_snapshot(conn):
    return conn.execute(select(position_snapshots).order_by(position_snapshots.c.taken_at.desc()).limit(1)).first()


def data_context(conn, dashboard_url: str) -> dict:
    """Everything Karthik may ask about, as plain data. The model answers only from this."""
    snap = latest_snapshot(conn)
    equity = snap.equity if snap else 100_000.0
    rules = conn.execute(select(config_versions.c.rules).order_by(config_versions.c.id.desc()).limit(1)).scalar()
    closed = [t for t in trade_rows(conn) if t["status"] == "closed"]
    fams = {f"Family {k}": dict(share_pct=v, value_usd=round(equity * v / 100, 2),
                                pnl_usd=round((equity - 100_000) * v / 100, 2)) for k, v in FAMILY_SHARES_PCT.items()}
    return dict(
        as_of=datetime.now(timezone.utc).isoformat(), starting_capital=100_000, equity=equity,
        cash=snap.cash if snap else None, return_pct=round(equity / 100_000 - 1, 5),
        open_positions=snap.positions if snap else [], trades=[{**t, "page": f"{dashboard_url}/trade/{t['id']}"}
                                                               for t in trade_rows(conn)],
        completed_trades=len(closed), wins_vs_spy=sum(1 for t in closed if t["win"]), families=fams,
        rules_in_force=rules, macro_days=MACRO_DAYS,
        funnel_by_day={r.run_date: funnel(conn, r.run_date) for r in
                       conn.execute(select(candidates.c.run_date).distinct()).all() if r.run_date},
    )


def _money(x):
    return "—" if x is None else f"${x:,.2f}"


def _pct(x):
    return "—" if x is None else f"{x:+.2%}"


def daily_report(conn, day: str, dashboard_url: str, last_session: str | None) -> tuple[str, str, str]:
    """(subject, text, html) for the 8:30 am ET report. `day` is today's session; `last_session` the previous one."""
    rules = Rules.model_validate(conn.execute(select(config_versions.c.rules).order_by(config_versions.c.id.desc()).limit(1)).scalar())
    snap = latest_snapshot(conn)
    eq = snap.equity if snap else 100_000.0
    all_t = trade_rows(conn)
    bought = [t for t in all_t if t["entry_at"] and last_session and t["entry_at"].astimezone(ET).date().isoformat() == last_session]
    sold = [t for t in all_t if t["exit_at"] and last_session and t["exit_at"].astimezone(ET).date().isoformat() == last_session]
    open_t = [t for t in all_t if t["status"] in ("open", "exiting")]
    closed = [t for t in all_t if t["status"] == "closed"]
    spy = conn.execute(select(equity_daily).order_by(equity_daily.c.date)).all()
    spy_ret = (spy[-1].spy_close / spy[0].spy_close - 1) if len(spy) > 1 and spy[0].spy_close else None
    sh = conn.execute(select(shadow_portfolio).order_by(shadow_portfolio.c.date.desc()).limit(1)).first()
    shadow_eq = (sh.equity_end or sh.equity_start) if sh else 100_000.0
    f = funnel(conn, last_session) if last_session else {}
    top_rej = conn.execute(select(candidates).where(candidates.c.run_date == last_session, candidates.c.status == "rejected")
                           .order_by(candidates.c.final_score.desc().nulls_last()).limit(3)).all() if last_session else []
    since = datetime.now(timezone.utc) - timedelta(days=1)
    changes = conn.execute(select(rule_changes).where(rule_changes.c.created_at >= since)).all()
    mails = conn.execute(select(emails_in).where(emails_in.c.created_at >= since)).all()
    cost = conn.execute(select(func.count(), func.coalesce(func.sum(llm_calls.c.list_cost_usd), 0))
                        .where(llm_calls.c.created_at >= since)).first()
    link = lambda t: f"{dashboard_url}/trade/{t['id']}"  # noqa: E731

    T = [f"Anchorline pilot – daily report – {day}", f"Dashboard: {dashboard_url}", ""]
    T.append(f"1. Last session ({last_session or 'none yet'})")
    if not bought and not sold:
        T.append("   Nothing was bought or sold. " + ("Top rejected candidates:" if top_rej else "No candidates reached a decision."))
        for c in top_rej:
            T.append(f"   - {c.ticker} ({c.event_type}, score {c.final_score or 0:.2f}): stopped at {c.stage} – {c.reject_reason}")
    for t in bought:
        T.append(f"   BUY  {t['ticker']} {t['qty']:g} @ {_money(t['entry_price'])} – news: {t['headline']} ({link(t)})")
        if t["why"]:
            T.append(f"        Why: {t['why'][:260]}")
    for t in sold:
        T.append(f"   SELL {t['ticker']} @ {_money(t['exit_price'])} – {t['exit_reason']}, P&L {_money(t['pnl_usd'])} ({link(t)})")
    T.append("\n2. Open positions")
    live = {p["ticker"]: p for p in (snap.positions or [])} if snap else {}
    for t in open_t:
        p = live.get(t["ticker"], {})
        upl, val = p.get("unrealized_pl"), p.get("market_value")
        due = t["planned_exit"] or ""
        when = (f"overdue (planned {due}); selling today at 3:45 pm ET" if due and due < day
                else "selling today at 3:45 pm ET" if due == day else f"exit by {due}")
        T.append(f"   {t['ticker']}: {t['qty']:g} @ {_money(t['entry_price'])}, now {_money(val)}, "
                 f"unrealised {_money(upl)}; {when} ({link(t)})")
    if not open_t:
        T.append("   none")
    T.append("\n3. Closed trades and post-mortems")
    T += [f"   {t['ticker']}: {_pct(t['return_pct'])} vs SPY {_pct(t['spy_return_pct'])}, P&L {_money(t['pnl_usd'])}. "
          f"{t['post_mortem'] or ''}" for t in sold] or ["   none in the last session"]
    T.append(f"\n4. Portfolio {_money(eq)} ({_pct(eq / 100_000 - 1)}); SPY {_pct(spy_ret)}; "
             f"Mr Anand's simulated all-in portfolio {_money(shadow_eq)} ({_pct(shadow_eq / 100_000 - 1)})")
    T.append(f"5. Completed trades: {len(closed)} of {rules.trade_target} target")
    T.append(f"6. Funnel: {funnel_line(f) if f else 'n/a'}")
    T.append("7. Rule changes (last 24h): " + ("; ".join(f"{k}: {v[0]} -> {v[1]}" for rc in changes for k, v in rc.changes.items()) or "none")
             + f". In force: max position {rules.max_position_pct:.0%}, hold {rules.max_holding_days} days, "
             f"paused={rules.pause_trading}{f' until {rules.pause_until}' if rules.pause_trading and rules.pause_until else ''}, excluded sectors {rules.excluded_sectors or 'none'}")
    T.append("8. Emails received (last 24h): " + ("; ".join(f"{m.from_addr}: {m.verdict} ({m.why})" for m in mails) or "none"))
    macro = MACRO_DAYS.get(day)
    T.append(f"9. Today's plan: news sweep done 7:00 ET, decisions 9:00, entries from 9:35, exits 15:45 ET. "
             f"Macro: {macro[1] + f' (sizes x{macro[0]})' if macro else 'no major release'}.")
    T.append(f"10. Running cost (24h): {cost[0]} model calls on Gemini free tier = $0.00 "
             f"(would be ${cost[1]:.2f} on the paid tier); hosting on free plans = $0.00.")
    probs = conn.execute(select(alerts.c.text).where(alerts.c.created_at >= since).order_by(alerts.c.id)).all()
    T.append("11. System notes (last 24h): " + ("; ".join(p.text.split(";")[0][:140] for p in probs) or "no problems"))
    text = "\n".join(T)
    html = "<div style='font-family:-apple-system,Segoe UI,sans-serif;font-size:14px;line-height:1.5'>" + \
        "".join(f"<p style='margin:4px 0'>{_linkify(H.escape(line))}</p>" for line in T) + "</div>"
    return f"Anchorline pilot – daily report – {day}", text, html


def _linkify(s: str) -> str:
    import re
    return re.sub(r"(https?://[^\s)]+)", r"<a href='\1'>\1</a>", s)


def trust_table(conn) -> list[dict]:
    return [dict(name=r.name, alpha=r.alpha, beta=r.beta, trust=round(r.alpha / (r.alpha + r.beta), 3))
            for r in conn.execute(select(sources).order_by((sources.c.alpha / (sources.c.alpha + sources.c.beta)).desc())).all()]
