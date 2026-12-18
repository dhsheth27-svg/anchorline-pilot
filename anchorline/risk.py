"""Deterministic risk module (brief section 2). The model proposes; this code decides.

`check_entry` returns a checklist: every rule with its actual value, its limit and pass/fail. A trade happens
only if every line passes. The same checklist is shown on the trade page.
`plan_exits` decides every sell: time-stops, the Friday flatten, trims, sector-cap and rule-change fixes.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime

from .config import (
    LIQUID_USD, ATR_SIZE_RANGE, BULLISH_EVENTS, MAX_TARGET_PCT, MIN_ORDER_USD, MIN_STOP_PCT, PLAYBOOK, TYPICAL_ATR_PCT, Rules,
)


@dataclass
class Book:
    """The account as the risk module sees it. All money in USD; positions and pending buys at market value."""
    equity: float
    cash: float
    start_equity: float  # equity at the previous close (for the daily loss limit)
    positions: dict[str, float] = field(default_factory=dict)  # ticker -> market value
    pending_buys: dict[str, float] = field(default_factory=dict)  # ticker -> notional of open buy orders
    sectors: dict[str, str] = field(default_factory=dict)  # ticker -> sector
    entries_today: int = 0

    def exposure(self, ticker: str) -> float:
        return self.positions.get(ticker, 0.0) + self.pending_buys.get(ticker, 0.0)

    def sector_exposure(self, sector: str) -> float:
        tickers = set(self.positions) | set(self.pending_buys)
        return sum(self.exposure(t) for t in tickers if self.sectors.get(t, "Unknown") == sector)

    def cash_available(self, rules: Rules) -> float:
        """Spendable cash: actual cash (never buying power), minus open buy orders, minus the 10% reserve."""
        return self.cash - sum(self.pending_buys.values()) - rules.min_cash_pct * self.equity


@dataclass
class Proposal:
    ticker: str
    event_type: str
    direction: str
    materiality: int
    confidence: float
    final_score: float
    threshold: float
    trust: float
    macro_factor: float
    devil_verdict: str  # proceed / reduce / reject
    link_ok: bool
    fresh: bool
    market: dict  # from market.snapshot
    sector: str
    expected_move_pct: float = 0.0


@dataclass
class Decision:
    approved: bool
    checklist: list[dict]
    size_usd: float = 0.0
    qty: int = 0
    limit_price: float = 0.0
    stop_price: float = 0.0
    target_price: float = 0.0
    hold_days: int = 0
    sizing: dict = field(default_factory=dict)

    @property
    def reason(self) -> str:
        failed = [c for c in self.checklist if not c["ok"]]
        return "; ".join(f"{c['rule']}: {c['value']} vs {c['limit']}" for c in failed) or "all rules passed"


def _line(rule, value, limit, ok):
    return dict(rule=rule, value=value, limit=limit, ok=bool(ok))


def entry_window_ok(now_et: datetime, is_trading_day: bool, session_open: datetime | None, rules: Rules) -> tuple[bool, str]:
    t = now_et.time()
    if not is_trading_day:
        return False, "market closed today"
    if session_open and now_et < session_open:
        return False, "before the open"
    if t >= rules.exit_time:
        return False, f"after {rules.exit_time:%H:%M} ET exit time"
    if now_et.weekday() == 4 and t >= rules.friday_entry_cutoff:
        return False, f"Friday after {rules.friday_entry_cutoff:%H:%M} ET"
    return True, "inside the entry window"


def size_position(p: Proposal, book: Book, rules: Rules) -> tuple[float, dict]:
    """Target size, scaled by trust, macro day, volatility and the devil's verdict, then every cap."""
    m = p.market
    base = rules.target_position_pct * book.equity
    trust_x = min(max(p.trust / 0.5, 0.5), 1.2)
    atr_x = min(max(TYPICAL_ATR_PCT / max(m["atr_pct"], 1e-4), ATR_SIZE_RANGE[0]), ATR_SIZE_RANGE[1])
    devil_x = 0.5 if p.devil_verdict in ("reduce", "reject") else 1.0  # 'reject' only gets here when it cannot veto
    want = base * trust_x * atr_x * p.macro_factor * devil_x
    caps = {
        "entry_cap": rules.entry_cap_pct * book.equity - book.exposure(p.ticker),
        "max_position": rules.max_position_pct * book.equity - book.exposure(p.ticker),
        "cash": book.cash_available(rules),
        "sector": rules.max_sector_pct * book.equity - book.sector_exposure(p.sector),
    }
    size = max(0.0, min(want, *caps.values()))
    return size, dict(base=round(base), trust_x=round(trust_x, 3), atr_x=round(atr_x, 3), macro_x=p.macro_factor,
                      devil_x=devil_x, wanted=round(want), caps={k: round(v) for k, v in caps.items()},
                      size=round(size))


def exits_for(p: Proposal, entry_ref: float) -> tuple[float, float, int]:
    pb = PLAYBOOK.get(p.event_type, dict(hold=1, stop_atr=1.5, target_atr=2.0))
    atr_pct = p.market["atr_pct"]
    stop_pct = max(MIN_STOP_PCT, pb["stop_atr"] * atr_pct)
    target_pct = min(MAX_TARGET_PCT, max(0.01, pb["target_atr"] * atr_pct))
    return stop_pct, target_pct, pb["hold"]


def check_entry(p: Proposal, book: Book, rules: Rules, now_et: datetime, is_trading_day: bool,
                session_open: datetime | None, has_position_or_order: bool) -> Decision:
    m = p.market
    window_ok, window_why = entry_window_ok(now_et, is_trading_day, session_open, rules)
    loss = 1 - book.equity / book.start_equity if book.start_equity else 0.0
    open_count = len(set(book.positions) | set(book.pending_buys))
    spread = m.get("spread_pct")
    liquid = (m.get("avg_dollar_volume") or 0) >= LIQUID_USD
    paused = rules.pause_trading and (rules.pause_until is None or now_et.date() <= rules.pause_until)
    ck = [
        _line("Trading not paused", f"paused{f' until {rules.pause_until}' if rules.pause_until else ''}" if paused else "active",
              "active", not paused),
        _line("Entry window", window_why, "trading day, before exit time, Friday before cutoff", window_ok),
        _line("Ticker allowed", p.ticker, f"not in {rules.excluded_tickers or 'none'}", p.ticker not in rules.excluded_tickers),
        _line("Sector allowed", p.sector, f"not in {rules.excluded_sectors or 'none'}",
              p.sector.lower() not in [s.lower() for s in rules.excluded_sectors]),
        _line("Event type allowed", p.event_type, rules.allowed_event_types or "any bullish type",
              not rules.allowed_event_types or p.event_type in rules.allowed_event_types),
        _line("Long-only bullish event", f"{p.direction} / {p.event_type}", "long on a bullish event",
              p.direction == "long" and p.event_type in BULLISH_EVENTS),
        _line("News link opens", "yes" if p.link_ok else "no", "yes", p.link_ok),
        _line("News is fresh", "yes" if p.fresh else "no", "published after the previous close", p.fresh),
        _line("Materiality", p.materiality, f">= {rules.min_materiality}", p.materiality >= rules.min_materiality),
        _line("Confidence", round(p.confidence, 3), f">= {rules.min_confidence}", p.confidence >= rules.min_confidence),
        _line("Score", round(p.final_score, 3), f">= {p.threshold:.3f}", p.final_score >= p.threshold),
        _line("Devil's advocate", p.devil_verdict, "not reject" if rules.devil_can_veto else "advisory (half size if reject)",
              p.devil_verdict in ("proceed", "reduce") or not rules.devil_can_veto),
        _line("Price", m["price"], f">= ${rules.min_price}", m["price"] >= rules.min_price),
        _line("Avg daily volume", m["avg_volume"], f">= {rules.min_avg_volume:,}", m["avg_volume"] >= rules.min_avg_volume),
        _line("Avg daily $ volume", m["avg_dollar_volume"], f">= ${rules.min_avg_dollar_volume:,.0f}",
              m["avg_dollar_volume"] >= rules.min_avg_dollar_volume),
        _line("Move already made", f"{m['premove_pct']:+.1%} since {m['premove_ref']}", f"within ±{rules.max_premove_pct:.0%}",
              abs(m["premove_pct"]) <= rules.max_premove_pct),
        _line("Bid/ask spread", (f"{spread:.2%}" if spread is not None else
                                 f"free-feed quote unreliable; ${m.get('avg_dollar_volume', 0) / 1e6:,.0f}M traded a day"
                                 if liquid else "no quote"),
              f"<= {rules.max_spread_pct:.0%}, or over ${LIQUID_USD / 1e6:.0f}M traded a day",
              (spread is not None and spread <= rules.max_spread_pct) or (spread is None and liquid)),
        _line("One position per ticker", "already held or ordered" if has_position_or_order else "none", "none",
              not has_position_or_order),
        _line("Open positions", open_count, f"< {rules.max_open_positions}", open_count < rules.max_open_positions),
        _line("Entries today", book.entries_today, f"< {rules.max_entries_per_day}", book.entries_today < rules.max_entries_per_day),
        _line("Daily loss", f"{loss:.2%}", f"< {rules.daily_loss_limit_pct:.0%}", loss < rules.daily_loss_limit_pct),
    ]
    size, sizing = size_position(p, book, rules)
    limit = round((m["ask"] if m.get("ask") else m["price"]) * (1 + rules.limit_buffer_pct), 2)
    qty = math.floor(size / limit) if limit > 0 else 0  # whole shares only
    notional = qty * limit
    post_cash = book.cash - sum(book.pending_buys.values()) - notional
    post_pos = book.exposure(p.ticker) + notional
    post_sector = book.sector_exposure(p.sector) + notional
    ck += [
        _line("Cash after trade (no margin)", f"${post_cash:,.0f}", f">= ${rules.min_cash_pct * book.equity:,.0f} (10% reserve)",
              post_cash >= rules.min_cash_pct * book.equity - 0.01),
        _line("Position size", f"{post_pos / book.equity:.2%}", f"<= {rules.entry_cap_pct:.0%} entry cap",
              post_pos <= rules.entry_cap_pct * book.equity + 0.01),
        _line("Sector exposure", f"{post_sector / book.equity:.2%} {p.sector}", f"<= {rules.max_sector_pct:.0%}",
              post_sector <= rules.max_sector_pct * book.equity + 0.01),
        _line("Order size", f"${notional:,.0f}", f">= ${MIN_ORDER_USD:,}", notional >= MIN_ORDER_USD),
    ]
    stop_pct, target_pct, hold = exits_for(p, limit)
    ref = m["price"]
    hold = min(hold, rules.max_holding_days)
    return Decision(
        approved=all(c["ok"] for c in ck), checklist=ck, size_usd=round(notional, 2), qty=qty, limit_price=limit,
        stop_price=round(ref * (1 - min(stop_pct, rules.max_stop_pct)), 2), target_price=round(ref * (1 + target_pct), 2),
        hold_days=hold, sizing={**sizing, "stop_pct": round(min(stop_pct, rules.max_stop_pct), 4),
                                "target_pct": round(target_pct, 4)})


NEUTRAL_TRUST = 0.5  # Beta(2,2) prior: an untested source neither helps nor hurts


def score(confidence: float, materiality_weight: float, corroboration: float, trust: float, macro: float) -> float:
    """Trust enters relative to neutral (0.5 -> x1.0, floor 0.2 -> x0.4, ceiling 0.9 -> x1.8), so new sources
    are not halved before they have any record."""
    return round(confidence * materiality_weight * corroboration * (trust / NEUTRAL_TRUST) * macro, 4)


def threshold_for_pace(rules: Rules, completed_or_open: int, entry_days_left: int) -> float:
    """Behind pace on the 20-trade target -> lower the bar a little, never below the hard floor."""
    if entry_days_left <= 0:
        return rules.score_threshold
    needed_per_day = (rules.trade_target - completed_or_open) / entry_days_left
    comfortable = rules.max_entries_per_day * 0.6
    if needed_per_day <= comfortable:
        return rules.score_threshold
    drop = min(0.06, 0.02 * (needed_per_day - comfortable))
    return round(max(rules.score_floor, rules.score_threshold - drop), 4)


# ---------- exits ----------

@dataclass
class Held:
    ticker: str
    qty: float
    price: float
    entry_date: date
    planned_exit: date
    sector: str = "Unknown"

    @property
    def value(self) -> float:
        return self.qty * self.price


def plan_exits(held: list[Held], rules: Rules, today: date, equity: float, holding_days, flatten_today: bool) -> list[dict]:
    """Sells due today. holding_days(entry_date, today) counts trading days with the entry day as day 1."""
    out: dict[str, dict] = {}

    def sell(h: Held, qty: float, why: str):
        qty = min(h.qty, math.ceil(qty))
        if qty > 0 and (h.ticker not in out or out[h.ticker]["qty"] < qty):
            out[h.ticker] = dict(ticker=h.ticker, qty=qty, reason=why, full=qty >= h.qty)

    for h in held:
        days = holding_days(h.entry_date, today)
        if flatten_today:
            sell(h, h.qty, "pilot flatten")
        elif today >= h.planned_exit or days >= rules.max_holding_days:
            sell(h, h.qty, f"time stop (day {days} of {rules.max_holding_days})")
        elif h.ticker in rules.excluded_tickers:
            sell(h, h.qty, "ticker excluded by rule change")
        elif h.sector.lower() in [s.lower() for s in rules.excluded_sectors]:
            sell(h, h.qty, "sector excluded by rule change")
        elif h.value > min(rules.trim_above_pct, rules.max_position_pct) * equity:
            target = min(rules.entry_cap_pct, rules.max_position_pct * 0.95) * equity
            sell(h, (h.value - target) / h.price, f"trim: {h.value / equity:.1%} of equity")
    # sector cap drift: trim the largest holding in an over-cap sector by the excess
    by_sector: dict[str, list[Held]] = {}
    for h in held:
        if h.ticker not in out or not out[h.ticker]["full"]:
            by_sector.setdefault(h.sector, []).append(h)
    for sector, hs in by_sector.items():
        total = sum(h.value for h in hs) - sum(out[h.ticker]["qty"] * h.price for h in hs if h.ticker in out)
        excess = total - rules.max_sector_pct * equity
        if excess > 0:
            big = max(hs, key=lambda h: h.value)
            already = out.get(big.ticker, {}).get("qty", 0)
            sell(big, already + excess / big.price, f"sector cap: {sector} at {total / equity:.1%}")
    return list(out.values())
