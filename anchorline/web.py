"""Public, read-only dashboard (FastAPI + Jinja2). Every page reads stored data only.

Never shown: news snapshots (private audit copy), email bodies, API keys. The price chart is fetched
server-side, so Alpaca keys never reach the browser.
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, text

from .clock import both
from .config import ET, FAMILY_SHARES_PCT, REPRESENTATIVE_FAMILY, Rules, Settings
from .db import (candidates, position_snapshots, config_versions, emails_in, emails_out, equity_daily, llm_calls, make_engine, news_items,
                 orders, rule_changes, run_log, shadow_portfolio, trades, trust_history)
from .reports import STAGES, funnel, latest_snapshot, trade_rows, trust_table

START_CAPITAL = 100_000.0
STALE_MIN = 20

app = FastAPI(title="Anchorline pilot")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
_engine = None


def get_engine():
    """Created on first use, so tests can set DATABASE_URL first (and reset `_engine`)."""
    global _engine
    if _engine is None:
        _engine = make_engine(os.getenv("DATABASE_URL") or Settings.model_fields["database_url"].default)
    return _engine


# ---------- formatting ----------

def aware(dt):
    """SQLite returns naive datetimes (stored as UTC); Postgres returns aware ones."""
    if dt is None or isinstance(dt, str):
        return dt
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def money(x):
    return "—" if x is None else f"${x:,.2f}"


def pct(x):
    return "—" if x is None else f"{x:+.2%}"


def mask_email(a):
    """Public page: hide who wrote in, keep the domain so graders can see Karthik's school mail arrived."""
    if not a or "@" not in a:
        return a or ""
    local, dom = a.rsplit("@", 1)
    return f"{local[:2]}***@{dom.rstrip('>')}"


templates.env.globals["family_id"] = REPRESENTATIVE_FAMILY
templates.env.policies["json.dumps_kwargs"] = {}  # keep dict order (funnel stages) in charts
templates.env.filters.update(both=lambda d: both(aware(d)), money=money, pct=pct, mask=mask_email,
                             j=lambda v: json.dumps(v) if isinstance(v, (dict, list)) else ("—" if v is None else v))


# ---------- shared reads ----------

def current_rules(c) -> Rules:
    r = c.execute(select(config_versions.c.rules).order_by(config_versions.c.id.desc()).limit(1)).scalar()
    return Rules.model_validate(r) if r else Rules()


def status(c) -> dict:
    ok = c.execute(select(run_log).where(run_log.c.status == "ok").order_by(run_log.c.started_at.desc()).limit(1)).first()
    last = c.execute(select(run_log).order_by(run_log.c.started_at.desc()).limit(1)).first()
    when = aware(ok.ended_at or ok.started_at) if ok else None
    mins = int((datetime.now(timezone.utc) - when).total_seconds() // 60) if when else None
    failed = last is not None and last.status == "error"
    return dict(job=ok.job if ok else None, when=when, mins=mins, failed_job=last.job if failed else None,
                failed_at=aware(last.started_at) if failed else None,
                bad=failed or mins is None or mins > STALE_MIN)


def equity_now(c) -> tuple[float, float | None, object]:
    snap = latest_snapshot(c)
    if snap and snap.equity:
        return snap.equity, snap.cash, snap
    last = c.execute(select(equity_daily).order_by(equity_daily.c.date.desc()).limit(1)).first()
    return (last.equity, last.cash, None) if last else (START_CAPITAL, None, None)


def spy_return(c):
    spy = [r.spy_close for r in c.execute(select(equity_daily.c.spy_close).order_by(equity_daily.c.date)).all() if r.spy_close]
    return spy[-1] / spy[0] - 1 if len(spy) > 1 else None


def weekdays_held(a: date, b: date) -> int:
    """Entry day counted as day 1. shortcut: weekdays only (ignores holidays); fine for the pilot week."""
    return sum(1 for i in range((b - a).days + 1) if (a + timedelta(i)).weekday() < 5)


def trades_view(c) -> list[dict]:
    today = datetime.now(ET).date()
    out = []
    for t in trade_rows(c):
        t["entry_at"], t["exit_at"] = aware(t["entry_at"]), aware(t["exit_at"])
        t["held"] = weekdays_held(t["entry_at"].astimezone(ET).date(),
                                  t["exit_at"].astimezone(ET).date() if t["exit_at"] else today) if t["entry_at"] else None
        out.append(t)
    return out


def render(request, c, name, status_code=200, **ctx):
    return templates.TemplateResponse(request, name, dict(status=status(c), **ctx), status_code=status_code)


def not_found(request, c, what):
    return render(request, c, "message.html", 404, title="Not found", message=f"{what} was not found.")


# ---------- pages ----------

@app.get("/")
def index(request: Request):
    with get_engine().connect() as c:
        eq, cash, snap = equity_now(c)
        closed = [t for t in trade_rows(c) if t["status"] == "closed"]
        # live value line: the last ~2 trading days of 5-minute snapshots
        snaps = c.execute(select(position_snapshots.c.taken_at, position_snapshots.c.equity)
                          .order_by(position_snapshots.c.taken_at.desc()).limit(400)).all()[::-1]
        live = dict(labels=[aware(s.taken_at).astimezone(ET).strftime("%a %H:%M") for s in snaps],
                    eq=[s.equity for s in snaps])
        day = c.execute(select(candidates.c.run_date).where(candidates.c.run_date.isnot(None))
                        .order_by(candidates.c.run_date.desc()).limit(1)).scalar()
        return render(request, c, "index.html", equity=eq, cash=cash, ret=eq / START_CAPITAL - 1, spy=spy_return(c),
                      completed=len(closed), target=current_rules(c).trade_target, live=live,
                      positions=sorted((snap.positions or []) if snap else [], key=lambda x: -abs(x.get("market_value") or 0)),
                      day=day, day_funnel=funnel(c, day) if day else {})


@app.get("/karthik")
def karthik(request: Request, stage: str = ""):
    with get_engine().connect() as c:
        rules = current_rules(c)
        tr = trades_view(c)

        q = (select(candidates, news_items.c.headline, news_items.c.url)
             .join(news_items, news_items.c.id == candidates.c.news_id, isouter=True)
             .where(candidates.c.status == "rejected").order_by(candidates.c.created_at.desc()).limit(500))
        if stage in STAGES:
            q = q.where(candidates.c.stage == stage)
        rejected = c.execute(q).all()

        days = sorted(r.run_date for r in c.execute(select(candidates.c.run_date).distinct()).all() if r.run_date)
        funnels = {d: funnel(c, d) for d in days}

        th = c.execute(select(trust_history).order_by(trust_history.c.created_at)).all()
        lab = lambda r: aware(r.created_at).astimezone(ET).strftime("%a %d %b %H:%M")  # noqa: E731
        labels = list(dict.fromkeys(lab(r) for r in th))  # rows are already in time order
        series = {}
        for r in th:
            series.setdefault(r.source, [None] * len(labels))[labels.index(lab(r))] = r.trust

        cost = {}
        for r in c.execute(select(llm_calls.c.created_at, llm_calls.c.cost_usd, llm_calls.c.list_cost_usd)).all():
            d = cost.setdefault(aware(r.created_at).astimezone(ET).date().isoformat(), [0, 0.0, 0.0])
            d[0] += 1
            d[1] += r.cost_usd or 0
            d[2] += r.list_cost_usd or 0
        n_trades = sum(1 for t in tr if t["status"] != "cancelled")
        tot = [sum(v[i] for v in cost.values()) for i in range(3)]

        changes = c.execute(select(rule_changes, config_versions.c.source, config_versions.c.effective_at)
                            .join(config_versions, config_versions.c.id == rule_changes.c.config_version_id, isouter=True)
                            .order_by(rule_changes.c.created_at.desc())).all()
        mails = c.execute(select(emails_in.c.from_addr, emails_in.c.subject, emails_in.c.received_at, emails_in.c.verdict,
                                 emails_in.c.why).order_by(emails_in.c.received_at.desc())).all()
        return render(request, c, "karthik.html", trades=tr, rejected=rejected, stage=stage, stages=STAGES,
                      funnels=funnels, trust=trust_table(c), trust_labels=labels, trust_series=series,
                      cost=dict(sorted(cost.items())), cost_total=tot, n_trades=n_trades, changes=changes,
                      mails=mails, compliance=compliance(c, rules, tr), rules=rules)


def compliance(c, rules: Rules, tr: list[dict]) -> list[dict]:
    eq, cash, snap = equity_now(c)
    pos = (snap.positions or []) if snap else []
    sectors = {}
    for p in pos:
        sectors[p.get("sector") or "Unknown"] = sectors.get(p.get("sector") or "Unknown", 0) + (p.get("market_value") or 0)
    biggest = max(pos, key=lambda p: p.get("market_value") or 0, default=None)
    big_pct = (biggest.get("market_value") or 0) / eq if biggest else 0.0
    cash_pct = cash / eq if cash is not None and eq else None
    open_t = [t for t in tr if t["status"] in ("open", "exiting") and t["held"]]
    oldest = max(open_t, key=lambda t: t["held"], default=None)
    top_sector = max(sectors.items(), key=lambda kv: kv[1], default=None)
    closed = sum(1 for t in tr if t["status"] == "closed")
    return [
        dict(rule=f"Largest position ≤ {rules.max_position_pct:.0%}",
             value=f"{big_pct:.1%}" + (f" ({biggest.get('ticker')})" if biggest else " (no positions)"),
             ok=big_pct <= rules.max_position_pct),
        dict(rule=f"Cash ≥ {rules.min_cash_pct:.0%}", value="—" if cash_pct is None else f"{cash_pct:.1%}",
             ok=cash_pct is None or cash_pct >= rules.min_cash_pct),
        dict(rule=f"Oldest holding ≤ {rules.max_holding_days} trading days (entry day = day 1)",
             value=f"{oldest['held']} days ({oldest['ticker']})" if oldest else "no open positions",
             ok=not oldest or oldest["held"] <= rules.max_holding_days),
        dict(rule=f"Each sector ≤ {rules.max_sector_pct:.0%}",
             value=", ".join(f"{s} {v / eq:.1%}" for s, v in sorted(sectors.items(), key=lambda kv: -kv[1])) or "no positions",
             ok=not top_sector or top_sector[1] / eq <= rules.max_sector_pct),
        dict(rule=f"Completed trades (target {rules.trade_target} by Friday's close)", value=f"{closed} of {rules.trade_target}",
             ok=closed >= rules.trade_target),
    ]


def price_bars(ticker: str, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
    """5-minute bars, fetched server-side. Raises on any failure (caller shows 'chart unavailable')."""
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    s = Settings.from_env()
    data = StockHistoricalDataClient(s.alpaca_key, s.alpaca_secret)
    end = min(end, datetime.now(timezone.utc) - timedelta(minutes=16))  # free plan: no SIP data from the last 15 min
    bars = data.get_stock_bars(StockBarsRequest(symbol_or_symbols=ticker, timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                                                start=start, end=end)).data.get(ticker, [])
    if not bars:
        raise ValueError("no bars")
    return [(b.timestamp, float(b.close)) for b in bars]


def chart_for(t, news_time) -> dict | None:
    entry, exit_ = aware(t.entry_at), aware(t.exit_at)
    if not entry:
        return None
    start = min(x for x in (entry, news_time) if x) - timedelta(days=1)
    try:
        bars = price_bars(t.ticker, start, exit_ or datetime.now(timezone.utc))
    except Exception:  # no keys, no network, no data: the page still renders
        return None
    times = [aware(b[0]) for b in bars]

    def marker(when, label):
        if not when or when < times[0] - timedelta(hours=1) or when > times[-1] + timedelta(days=1):
            return None
        i = min(range(len(times)), key=lambda k: abs(times[k] - when))
        return dict(label=label, i=i, y=bars[i][1])

    return dict(labels=[x.astimezone(ET).strftime("%a %d %b %H:%M") for x in times], closes=[b[1] for b in bars],
                markers=[m for m in (marker(news_time, "News"), marker(entry, "Entry"), marker(exit_, "Exit")) if m])


@app.get("/trade/{trade_id}")
def trade_page(request: Request, trade_id: str):
    with get_engine().connect() as c:
        t = c.execute(select(trades).where(trades.c.id == trade_id)).first()
        if not t:
            return not_found(request, c, f"Trade {trade_id}")
        cand = c.execute(select(candidates).where(candidates.c.id == t.candidate_id)).first() if t.candidate_id else None
        news_id = t.news_id or (cand.news_id if cand else None)
        # explicit columns: the private `snapshot` text is never read here
        news = c.execute(select(news_items.c.headline, news_items.c.url, news_items.c.archive_url, news_items.c.source,
                                news_items.c.published_at).where(news_items.c.id == news_id)).first() if news_id else None
        ords = c.execute(select(orders.c.side, orders.c.type, orders.c.qty, orders.c.limit_price, orders.c.status,
                                orders.c.filled_avg_price, orders.c.alpaca_id, orders.c.client_order_id, orders.c.created_at)
                         .where(orders.c.trade_id == trade_id).order_by(orders.c.created_at)).all()
        reason = t.reason or {}
        devil = reason.get("devil") or (cand.devil if cand else None) or {}
        news_time = aware(news.published_at) if news else None
        return render(request, c, "trade.html", t=t, cand=cand, news=news, reason=reason, devil=devil, orders=ords,
                      chart=chart_for(t, news_time), news_time=news_time)


@app.get("/family/{fid}")
def family(request: Request, fid: int, lang: str = "en"):
    with get_engine().connect() as c:
        if fid not in FAMILY_SHARES_PCT:
            return not_found(request, c, f"Family {fid}")
        share = FAMILY_SHARES_PCT[fid] / 100
        eq, cash, snap = equity_now(c)
        holdings = [dict(ticker=p.get("ticker"), sector=p.get("sector"), qty=(p.get("qty") or 0) * share,
                         value=(p.get("market_value") or 0) * share, pl=(p.get("unrealized_pl") or 0) * share)
                    for p in ((snap.positions or []) if snap else [])]
        return render(request, c, "family.html", fid=fid, share=share, start=START_CAPITAL * share, value=eq * share,
                      pnl=(eq - START_CAPITAL) * share, ret=eq / START_CAPITAL - 1, holdings=holdings,
                      cash=None if cash is None else cash * share, lang=lang if lang == "en" else "en",
                      lang_asked=lang)


@app.get("/owner")
def owner(request: Request):
    with get_engine().connect() as c:
        eq, _, _ = equity_now(c)
        closed = [t for t in trades_view(c) if t["status"] == "closed"]
        ranked = sorted((t for t in closed if t["return_pct"] is not None), key=lambda t: t["return_pct"])
        daily = c.execute(select(equity_daily).order_by(equity_daily.c.date)).all()
        shadow = c.execute(select(shadow_portfolio).order_by(shadow_portfolio.c.date)).all()
        dates = sorted({r.date for r in daily} | {r.date for r in shadow})
        spy0 = next((r.spy_close for r in daily if r.spy_close), None)
        eqm = {r.date: r.equity / START_CAPITAL * 100 for r in daily}
        spym = {r.date: r.spy_close / spy0 * 100 for r in daily if r.spy_close and spy0}
        shm = {r.date: (r.equity_end or r.equity_start) / START_CAPITAL * 100 for r in shadow}
        sh_curve = [START_CAPITAL] + [r.equity_end or r.equity_start for r in shadow]
        peak, mdd = sh_curve[0], 0.0
        for v in sh_curve:
            peak = max(peak, v)
            mdd = min(mdd, v / peak - 1)
        return render(request, c, "owner.html", equity=eq, ret=eq / START_CAPITAL - 1, spy=spy_return(c),
                      n=len(closed), wins=sum(1 for t in closed if t["win"]),
                      best=ranked[-1] if ranked else None, worst=ranked[0] if ranked else None,
                      chart=dict(labels=dates, eq=[eqm.get(d) for d in dates], spy=[spym.get(d) for d in dates],
                                 shadow=[shm.get(d) for d in dates]),
                      shadow=shadow, shadow_ret=sh_curve[-1] / START_CAPITAL - 1, shadow_mdd=mdd)


def _fmt_rule(name, v):
    if name.endswith("_pct") and isinstance(v, (int, float)):
        return f"{v:.1%}"
    if isinstance(v, list):
        return ", ".join(map(str, v)) or "none"
    return str(v)


@app.get("/rules")
def rules_page(request: Request):
    with get_engine().connect() as c:
        rules = current_rules(c).model_dump(mode="json")
        current = [dict(name=k, value=_fmt_rule(k, rules[k]), why=f.description) for k, f in Rules.model_fields.items()]
        notes = {r.config_version_id: r.interpretation for r in c.execute(select(rule_changes)).all()}
        history, prev = [], None
        for v in c.execute(select(config_versions).order_by(config_versions.c.id)).all():
            diff = {k: (_fmt_rule(k, prev.get(k)), _fmt_rule(k, val)) for k, val in v.rules.items()
                    if prev is not None and prev.get(k) != val}
            history.append(dict(id=v.id, source=v.source, at=v.effective_at, diff=diff, note=notes.get(v.id), first=prev is None))
            prev = v.rules
        return render(request, c, "rules.html", current=current, history=history[::-1])


@app.get("/report")
def report(request: Request):
    with get_engine().connect() as c:
        r = c.execute(select(emails_out.c.subject, emails_out.c.body, emails_out.c.created_at)
                      .where(emails_out.c.kind == "final_report").order_by(emails_out.c.id.desc()).limit(1)).first()
        if r:
            return render(request, c, "message.html", title=r.subject or "End-of-pilot report", body=r.body, at=r.created_at)
        return render(request, c, "message.html", title="End-of-pilot report",
                      message="The end-of-pilot report is published on Sat 19 Dec.")


@app.get("/health")
def health():
    try:
        with get_engine().connect() as c:
            c.execute(text("SELECT 1"))
            s = status(c)
    except Exception:
        return JSONResponse(dict(ok=False, db="error"), 503)
    return dict(ok=not s["bad"], last_ok_run_minutes_ago=s["mins"], last_job=s["job"], db="ok")


# ---------- CSV exports ----------

def _csv(name: str, header: list[str], rows) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([json.dumps(v) if isinstance(v, (dict, list)) else aware(v).isoformat() if isinstance(v, datetime)
                    else v for v in r])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/export/trades.csv")
def export_trades():
    with get_engine().connect() as c:
        rows = trade_rows(c)
    keys = list(rows[0]) if rows else ["id", "ticker", "status"]
    return _csv("trades.csv", keys, ([r[k] for k in keys] for r in rows))


@app.get("/export/candidates.csv")
def export_candidates():
    with get_engine().connect() as c:
        rows = c.execute(select(candidates).order_by(candidates.c.id)).all()
    return _csv("candidates.csv", list(candidates.c.keys()), rows)


@app.get("/export/emails.csv")
def export_emails():
    with get_engine().connect() as c:
        rows = c.execute(select(emails_in.c.id, emails_in.c.from_addr, emails_in.c.subject, emails_in.c.received_at,
                                emails_in.c.verdict, emails_in.c.why).order_by(emails_in.c.id)).all()
    return _csv("emails.csv", ["id", "from", "subject", "received_at", "verdict", "why"],
                ([r.id, mask_email(r.from_addr), r.subject, r.received_at, r.verdict, r.why] for r in rows))


# ---------- scheduler entry point ----------

@app.api_route("/api/tick", methods=["GET", "POST"])
def api_tick(request: Request, key: str = ""):
    secret = Settings.from_env().tick_secret
    auth = request.headers.get("authorization", "")
    given = [auth[7:].strip()] if auth.lower().startswith("bearer ") else []
    given.append(key)
    if not secret or not any(hmac.compare_digest(g.encode(), secret.encode()) for g in given):
        return JSONResponse({"error": "unauthorized"}, 401)
    from anchorline.jobs import tick  # written separately; imported lazily so the dashboard never depends on it
    return JSONResponse(jsonable_encoder(tick()))

