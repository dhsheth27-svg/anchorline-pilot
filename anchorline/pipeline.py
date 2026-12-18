"""Decision pipeline (brief section 6): sweep -> classify -> score -> market checks -> devil's advocate -> risk -> order.

Every candidate is kept, with the stage where it stopped and why (feeds the funnel and the "rejected" table).
Candidate status: pending (classified) -> shortlisted (passed score, market, devil) -> traded / dry_run / rejected.
Market and risk checks are repeated with live prices at order time, so a 9:00 decision is re-checked at 9:35.
"""
from __future__ import annotations

import re
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timezone

import httpx
from sqlalchemy import func, insert, select, update

from . import news as N
from .classify import (CLASSIFY_SYSTEM, DEVIL_SYSTEM, ClassificationBatch, DevilsAdvocate, check_classification,
                       classify_prompt, devil_prompt)
from .clock import Calendar
from .config import BULLISH_EVENTS, ET, MATERIALITY_WEIGHT, Rules, Settings, macro_day_factor
from .db import candidates, config_versions, news_items, trades
from .llm import BudgetExceeded, Gemini, LLMError
from .market import sector_of, snapshot, tradable_symbols
from .risk import Proposal, check_entry, score, threshold_for_pace
from .trust import trust

NOISE = re.compile(r"(?i)\b(stocks? (to watch|moving|movers)|mid-?day|pre-?market movers|top \d+|options activity|"
                   r"unusual options|earnings preview|what to expect|week ahead|why is .* (trading|moving)|"
                   r"price target|shares are trading|52-week|analyst ratings?)\b")
MAX_TICKERS = 3  # items tagged with more tickers are roundups, not company events


@dataclass
class Ctx:
    s: Settings
    eng: object
    tc: object  # Alpaca trading client
    data: object  # Alpaca market data client
    newsc: object  # Alpaca news client
    http: httpx.Client
    llm: Gemini
    cal: Calendar
    now: datetime  # UTC
    as_of: datetime | None = None  # dry-run replay time

    @property
    def now_et(self) -> datetime:
        return self.now.astimezone(ET)

    @property
    def dry_run(self) -> bool:
        return self.s.dry_run or self.as_of is not None


def current_rules(eng, at: datetime | None = None) -> tuple[Rules, int]:
    at = at or datetime.now(timezone.utc)
    with eng.connect() as c:
        r = c.execute(select(config_versions).where(config_versions.c.effective_at <= at)
                      .order_by(config_versions.c.effective_at.desc(), config_versions.c.id.desc()).limit(1)).first()
    return Rules.model_validate(r.rules), r.id


# ---------- 1. sweep ----------

def sweep(ctx: Ctx, since: datetime) -> dict:
    counts = {}
    for name, fn in (("alpaca", lambda: N.fetch_alpaca(ctx.newsc, since)),
                     ("wires", lambda: N.fetch_wires(since, ctx.http)),
                     ("sec_8k", lambda: N.fetch_edgar(since, ctx.http, ctx.s.sec_user_agent))):
        try:
            items = fn()
            counts[name] = (len(items), N.store(ctx.eng, items))
        except Exception as e:  # one failing source never blocks the others
            counts[name] = f"error: {str(e)[:120]}"
    return counts


# ---------- 2. classify ----------

_TRADABLE: set[str] = set()


def classify_pending(ctx: Ctx, deadline: float, batch: int = 8) -> dict:
    """Classify fresh, unclassified stories (one per story across sources). Stops at the deadline or budget."""
    if not _TRADABLE:
        _TRADABLE.update(tradable_symbols(ctx.tc))
    fresh_since = ctx.cal.previous_close(ctx.now)
    done = skipped = 0
    seen_stories = set()
    with ctx.eng.connect() as c:
        rows = c.execute(select(news_items).where(news_items.c.classified.is_(False),
                                                  news_items.c.published_at > fresh_since,
                                                  news_items.c.published_at <= ctx.now)
                         .order_by(news_items.c.published_at.desc())).all()
        classified_stories = {r.story_hash for r in c.execute(
            select(news_items.c.story_hash).where(news_items.c.classified.is_(True),
                                                  news_items.c.published_at > fresh_since)).all()}
    todo, drop = [], []
    for r in rows:
        tickers = [t for t in (r.tickers or []) if t in _TRADABLE]
        if (not tickers or len(r.tickers or []) > MAX_TICKERS or NOISE.search(r.headline)
                or r.story_hash in classified_stories or r.story_hash in seen_stories or r.kind == "filing"):
            drop.append(r.id)  # filings and duplicates still count as corroboration
            continue
        seen_stories.add(r.story_hash)
        todo.append(dict(ref=r.id, id=r.id, tickers=tickers, source=r.source, published_at=r.published_at,
                         headline=r.headline, excerpt=r.excerpt))
    _mark(ctx.eng, drop)
    skipped = len(drop)
    for i in range(0, len(todo), batch):
        if _time.monotonic() > deadline or not ctx.llm.can_score():
            break
        chunk = todo[i:i + batch]
        try:
            out = ctx.llm.call("classify", CLASSIFY_SYSTEM, classify_prompt(chunk), ClassificationBatch)
        except (BudgetExceeded, LLMError):
            break
        by_ref = {it["ref"]: it for it in chunk}
        with ctx.eng.begin() as c:
            for cl in out.items:
                it = by_ref.get(cl.ref)
                if not it:
                    continue
                cl, problem = check_classification(cl, it)
                if cl is None:
                    continue
                c.execute(insert(candidates).values(
                    news_id=it["id"], ticker=cl.ticker, event_type=cl.event_type, direction=cl.direction,
                    materiality=cl.materiality, confidence=cl.confidence, expected_move_pct=cl.expected_move_pct,
                    horizon_days=cl.horizon_days, quoted_evidence=cl.quoted_evidence, reasoning=cl.reasoning,
                    risks=cl.risks, classifier=ctx.llm.model, source=it["source"], status="pending", stage="classify",
                    run_date=_trading_date(ctx).isoformat()))
        _mark(ctx.eng, list(by_ref))
        done += len(chunk)
    return dict(classified=done, skipped=skipped, left=max(0, len(todo) - done))


def _mark(eng, ids):
    if ids:
        with eng.begin() as c:
            c.execute(update(news_items).where(news_items.c.id.in_(ids)).values(classified=True))


def _trading_date(ctx: Ctx) -> date:
    """The session a decision belongs to: today if trading day and before the close, else the next session."""
    d = ctx.now_et.date()
    close = ctx.cal.close_of(d)
    if close and ctx.now_et < close:
        return d
    return next(x for x in ctx.cal.days if x > d)


# ---------- 3-6. score, market checks, devil's advocate ----------

def _reject(eng, cid, stage, why, **extra):
    with eng.begin() as c:
        c.execute(update(candidates).where(candidates.c.id == cid).values(status="rejected", stage=stage,
                                                                          reject_reason=why, **extra))


def entry_days_left(ctx: Ctx, rules: Rules) -> int:
    end = max(date.fromisoformat(d) for d in ctx.s.flatten_dates)
    return len([d for d in ctx.cal.days if ctx.now_et.date() <= d < end]) + 1


def completed_or_open(eng) -> int:
    with eng.connect() as c:
        return c.execute(select(func.count()).select_from(trades).where(trades.c.status.in_(("open", "closed", "exiting", "pending")))).scalar() or 0


def shortlist(ctx: Ctx, rules: Rules, deadline: float) -> dict:
    """Score every pending candidate; run market checks and the devil's advocate on those that clear the bar."""
    day = _trading_date(ctx)
    macro = macro_day_factor(day.isoformat())
    threshold = threshold_for_pace(rules, completed_or_open(ctx.eng), entry_days_left(ctx, rules))
    with ctx.eng.connect() as c:
        pend = c.execute(select(candidates, news_items.c.url, news_items.c.headline, news_items.c.excerpt,
                                news_items.c.published_at, news_items.c.story_hash, news_items.c.url_ok)
                         .join(news_items, news_items.c.id == candidates.c.news_id)
                         .where(candidates.c.status == "pending").order_by(candidates.c.confidence.desc())).all()
    out = dict(scored=0, shortlisted=0, rejected=0)
    for r in pend:
        if _time.monotonic() > deadline:
            break
        with ctx.eng.connect() as c:
            tr = trust(c, r.source, r.event_type, rules)
            corr = N.corroboration(c, r.story_hash, r.ticker, r.published_at)
        cf = N.corroboration_factor(corr)
        sc = score(r.confidence, MATERIALITY_WEIGHT[r.materiality], cf, tr, macro)
        vals = dict(source_trust=tr, final_score=sc, corroboration=corr)
        out["scored"] += 1
        if r.direction != "long" or r.event_type not in BULLISH_EVENTS:
            _reject(ctx.eng, r.id, "score", f"not a long-side event ({r.event_type}, {r.direction})", **vals)
            out["rejected"] += 1
            continue
        if r.materiality < rules.min_materiality or r.confidence < rules.min_confidence or sc < threshold:
            _reject(ctx.eng, r.id, "score", f"score {sc:.3f} vs bar {threshold:.3f} (materiality {r.materiality}, "
                    f"confidence {r.confidence:.2f})", **vals)
            out["rejected"] += 1
            continue
        if r.url_ok is None:
            N.check_links(ctx.eng, ctx.http, [r.news_id])
            with ctx.eng.connect() as c:
                url_ok = c.execute(select(news_items.c.url_ok).where(news_items.c.id == r.news_id)).scalar()
        else:
            url_ok = r.url_ok
        if not url_ok:
            _reject(ctx.eng, r.id, "market", "news link does not open", **vals)
            out["rejected"] += 1
            continue
        try:
            m = _market(ctx, r.ticker, r.published_at)
            sector = sector_of(ctx.eng, ctx.http, ctx.s.sec_user_agent, r.ticker, N.cik_to_ticker(ctx.http, ctx.s.sec_user_agent) if ctx.s.sec_user_agent else {})
        except Exception as e:
            _reject(ctx.eng, r.id, "market", f"no market data: {str(e)[:100]}", **vals)
            out["rejected"] += 1
            continue
        vals.update(market=m, sector=sector)
        bad = _market_filters(m, rules)
        if bad:
            _reject(ctx.eng, r.id, "market", bad, **vals)
            out["rejected"] += 1
            continue
        try:
            d = ctx.llm.call("devil", DEVIL_SYSTEM, devil_prompt(r._asdict(), dict(source=r.source, headline=r.headline,
                                                                                    excerpt=r.excerpt), m), DevilsAdvocate)
        except (BudgetExceeded, LLMError) as e:
            with ctx.eng.begin() as c:  # stays pending; retried on the next run
                c.execute(update(candidates).where(candidates.c.id == r.id).values(**vals))
            if isinstance(e, BudgetExceeded):
                break
            continue
        vals["devil"] = d.model_dump()
        if d.verdict == "reject" and rules.devil_can_veto:
            _reject(ctx.eng, r.id, "devil", f"devil's advocate: {d.key_risk}", **vals)
            out["rejected"] += 1
            continue
        with ctx.eng.begin() as c:
            c.execute(update(candidates).where(candidates.c.id == r.id).values(status="shortlisted", stage="devil", **vals))
        out["shortlisted"] += 1
    return out


def _market(ctx: Ctx, ticker: str, news_time: datetime) -> dict:
    at = ctx.as_of or ctx.now
    sess = ctx.cal.sessions.get(at.astimezone(ET).date())
    return snapshot(ctx.data, ticker, news_time, ctx.cal.previous_close(at), session_open=sess[0] if sess else None,
                    as_of=ctx.as_of)


def _market_filters(m: dict, rules: Rules) -> str:
    if m["price"] < rules.min_price:
        return f"price ${m['price']} under ${rules.min_price}"
    if m["avg_volume"] < rules.min_avg_volume or m["avg_dollar_volume"] < rules.min_avg_dollar_volume:
        return f"thin trading: {m['avg_volume']:,} shares / ${m['avg_dollar_volume']:,.0f} a day"
    if abs(m["premove_pct"]) > rules.max_premove_pct:
        return f"already moved {m['premove_pct']:+.1%} since {m['premove_ref']}: priced in"
    return ""


# ---------- 7-10. risk and orders ----------

def enter(ctx: Ctx, rules: Rules, book_fn, deadline: float) -> dict:
    """Re-check each shortlisted candidate with live prices, run the risk module, place orders (best score first)."""
    from .execution import submit_entry

    day = _trading_date(ctx)
    now_et = (ctx.as_of or ctx.now).astimezone(ET)
    sess = ctx.cal.sessions.get(now_et.date())
    threshold = threshold_for_pace(rules, completed_or_open(ctx.eng), entry_days_left(ctx, rules))
    with ctx.eng.connect() as c:
        short = c.execute(select(candidates, news_items.c.published_at, news_items.c.url_ok, news_items.c.url,
                                 news_items.c.headline)
                          .join(news_items, news_items.c.id == candidates.c.news_id)
                          .where(candidates.c.status == "shortlisted", candidates.c.run_date == day.isoformat())
                          .order_by(candidates.c.final_score.desc())).all()
        entries_today = c.execute(select(func.count()).select_from(candidates).where(
            candidates.c.run_date == day.isoformat(), candidates.c.status.in_(("traded", "dry_run")))).scalar() or 0
    out = dict(checked=0, traded=0, rejected=0)
    book = book_fn(entries_today)
    for r in short:
        if _time.monotonic() > deadline:
            break
        out["checked"] += 1
        try:
            m = _market(ctx, r.ticker, r.published_at)
        except Exception as e:
            _reject(ctx.eng, r.id, "risk", f"no live price at order time: {str(e)[:100]}")
            out["rejected"] += 1
            continue
        fresh = r.published_at > ctx.cal.previous_close(ctx.as_of or ctx.now)
        with ctx.eng.connect() as c:
            has = c.execute(select(trades.c.id).where(trades.c.ticker == r.ticker,
                                                      trades.c.status.in_(("pending", "open", "exiting")))).first() is not None
        p = Proposal(ticker=r.ticker, event_type=r.event_type, direction=r.direction, materiality=r.materiality,
                     confidence=r.confidence, final_score=r.final_score, threshold=threshold, trust=r.source_trust,
                     macro_factor=macro_day_factor(day.isoformat()), devil_verdict=r.devil["verdict"],
                     link_ok=bool(r.url_ok), fresh=fresh, market=m, sector=r.sector or "Unknown",
                     expected_move_pct=r.expected_move_pct)
        d = check_entry(p, book, rules, now_et, ctx.cal.is_trading_day(now_et.date()), sess[0] if sess else None,
                        has or r.ticker in book.positions or r.ticker in book.pending_buys)
        vals = dict(market=m, checklist=d.checklist, sizing=d.sizing, size_usd=d.size_usd)
        if not d.approved:
            _reject(ctx.eng, r.id, "risk", d.reason, **vals)
            out["rejected"] += 1
            continue
        if ctx.dry_run:
            with ctx.eng.begin() as c:
                c.execute(update(candidates).where(candidates.c.id == r.id).values(status="dry_run", stage="traded", **vals))
        else:
            trade_id = f"AL-{day:%y%m%d}-{r.ticker}"
            with ctx.eng.connect() as c:  # same ticker again the same day (after a stop-out) gets a suffix
                n = c.execute(select(func.count()).select_from(trades).where(trades.c.id.like(trade_id + "%"))).scalar()
            trade_id += f"-{n + 1}" if n else ""
            reason = dict(news_id=r.news_id, headline=r.headline, url=r.url, quote=r.quoted_evidence,
                          source=r.source, source_trust=r.source_trust, event_type=r.event_type,
                          why=r.reasoning, direction=r.direction, expected_move_pct=r.expected_move_pct,
                          planned_exit=f"{d.hold_days} trading day(s), stop {d.stop_price}, target {d.target_price}",
                          devil=r.devil, corroboration=r.corroboration, score=r.final_score, threshold=threshold)
            exit_day = ctx.cal.nth_trading_day(day, d.hold_days)
            with ctx.eng.begin() as c:
                c.execute(insert(trades).values(
                    id=trade_id, candidate_id=r.id, ticker=r.ticker, status="pending", qty=d.qty,
                    planned_exit_date=exit_day.isoformat(), stop_price=d.stop_price, target_price=d.target_price,
                    reason=reason, news_id=r.news_id, source=r.source, event_type=r.event_type, sector=r.sector))
                c.execute(update(candidates).where(candidates.c.id == r.id).values(
                    status="traded", stage="traded", trade_id=trade_id, **vals))
            submit_entry(ctx.tc, ctx.eng, trade_id, r.ticker, d.qty, d.limit_price)
        book.entries_today += 1
        book.pending_buys[r.ticker] = d.size_usd
        book.sectors[r.ticker] = r.sector or "Unknown"
        out["traded"] += 1
    return out
