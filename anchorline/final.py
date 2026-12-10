"""End-of-pilot report (published Sat 19 Dec 10:00 IST): emailed to REPORT_TO and shown at /report."""
from __future__ import annotations

import html as H

from sqlalchemy import select

from .config import FAMILY_SHARES_PCT, REPRESENTATIVE_FAMILY
from .db import equity_daily, rule_changes, shadow_portfolio
from .reports import _money, _pct, _linkify, trade_rows, trust_table


def final_report(ctx) -> tuple[str, str, str]:
    url = ctx.s.dashboard_url
    with ctx.eng.connect() as c:
        tr = trade_rows(c)
        eq = c.execute(select(equity_daily).order_by(equity_daily.c.date)).all()
        sh = c.execute(select(shadow_portfolio).order_by(shadow_portfolio.c.date)).all()
        changes = c.execute(select(rule_changes).order_by(rule_changes.c.created_at)).all()
        trust = trust_table(c)
    closed = [t for t in tr if t["status"] == "closed"]
    end_eq = eq[-1].equity if eq else 100_000.0
    spy = eq[-1].spy_close / eq[0].spy_close - 1 if len(eq) > 1 and eq[0].spy_close else None
    shadow_end = (sh[-1].equity_end or sh[-1].equity_start) if sh else 100_000.0
    wins = sum(1 for t in closed if t["win"])
    best = max(closed, key=lambda t: t["return_pct"] or 0, default=None)
    worst = min(closed, key=lambda t: t["return_pct"] or 0, default=None)
    fam = FAMILY_SHARES_PCT[REPRESENTATIVE_FAMILY]

    T = ["Anchorline pilot – end-of-pilot report (14–18 Dec 2026)", f"Dashboard: {url}", "",
         f"Result: {_money(end_eq)} from $100,000 ({_pct(end_eq / 100_000 - 1)}) vs SPY {_pct(spy)}.",
         f"Completed trades: {len(closed)} (target 20); beat SPY on {wins} ({wins / len(closed):.0%})." if closed
         else "Completed trades: 0.",
         f"Best: {best['ticker']} {_pct(best['return_pct'])}; worst: {worst['ticker']} {_pct(worst['return_pct'])}." if best else "",
         f"Mr Anand's simulated all-in portfolio: {_money(shadow_end)} ({_pct(shadow_end / 100_000 - 1)}) – no orders placed.",
         f"Family {REPRESENTATIVE_FAMILY} ({fam}% share): P&L {_money((end_eq - 100_000) * fam / 100)}.", "",
         "Every trade:"]
    T += [f"  {t['id']} {t['ticker']} {t['event_type']}: {_pct(t['return_pct'])} vs SPY {_pct(t['spy_return_pct'])}, "
          f"exit {t['exit_reason']}. {url}/trade/{t['id']}" for t in closed] or ["  none"]
    T += ["", "Source trust at the end:"] + ([f"  {s['name']}: {s['trust']:.2f}" for s in trust[:10]] or ["  no data"])
    T += ["", "Rule changes from Karthik:"] + ([f"  {r.created_at:%a %d %b %H:%M}: " +
                                               ", ".join(f"{k} {v[0]} -> {v[1]}" for k, v in r.changes.items())
                                               for r in changes] or ["  none"])
    T += ["", "What the system learned: trades are scored as wins only if they beat SPY over the same days; each "
          "source's trust moved with those results (above). Post-mortems are on each trade page."]
    text = "\n".join(T)
    html = "<div style='font-family:-apple-system,Segoe UI,sans-serif;font-size:14px;line-height:1.5'>" + \
        "".join(f"<p style='margin:4px 0'>{_linkify(H.escape(x))}</p>" for x in T) + "</div>"
    return "Anchorline pilot – end-of-pilot report", text, html
