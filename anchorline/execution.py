"""Orders, protection, exits and reconciliation (brief sections 2 and 6.10).

Order life cycle of a trade:
1. entry: marketable day limit buy (ask + 0.3%), client_order_id "<trade id>-B".
2. once filled: a GTC OCO sell (take-profit limit + stop) at Alpaca, "<trade id>-P<n>", so the stop works even if
   our scheduler is late. Partial fills are protected for the filled quantity; the unfilled rest is cancelled.
3. exit: the exit job cancels the OCO first, then sells at market, "<trade id>-S<n>".
Idempotency: before any order, the client_order_id is looked up in our database AND at Alpaca; if either has it,
nothing is sent. A re-run job can never double-buy.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, select, update

from .db import now_utc, orders, ticker_meta, trades
from .risk import Book

ENTRY_FILL_WINDOW = timedelta(minutes=30)  # an entry still unfilled after this is cancelled


def _alpaca_order(client, coid: str):
    from alpaca.common.exceptions import APIError

    try:
        return client.get_order_by_client_id(coid)
    except APIError as e:
        if "404" in str(e) or "not found" in str(e).lower():
            return None
        raise


def order_exists(eng, client, coid: str) -> bool:
    with eng.connect() as c:
        if c.execute(select(orders.c.id).where(orders.c.client_order_id == coid)).first():
            return True
    return client is not None and _alpaca_order(client, coid) is not None


def _record(eng, trade_id, coid, o, side, typ, qty, limit=None):
    raw = o.model_dump(mode="json") if o is not None and hasattr(o, "model_dump") else None
    with eng.begin() as c:
        c.execute(insert(orders).values(
            trade_id=trade_id, client_order_id=coid, alpaca_id=str(o.id) if o is not None else None, side=side,
            type=typ, qty=qty, limit_price=limit, status=str(getattr(o, "status", "dry_run")).split(".")[-1].lower(),
            raw=raw, updated_at=now_utc()))


def submit_entry(client, eng, trade_id: str, ticker: str, qty: int, limit: float) -> str:
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import LimitOrderRequest

    coid = f"{trade_id}-B"
    if order_exists(eng, client, coid):
        return "duplicate: already placed"
    o = client.submit_order(LimitOrderRequest(symbol=ticker, qty=qty, side=OrderSide.BUY, time_in_force=TimeInForce.DAY,
                                              limit_price=limit, client_order_id=coid))
    _record(eng, trade_id, coid, o, "buy", "limit", qty, limit)
    return "placed"


def _next_coid(eng, trade_id: str, tag: str) -> str:
    with eng.connect() as c:
        n = len(c.execute(select(orders.c.id).where(orders.c.trade_id == trade_id,
                                                    orders.c.client_order_id.like(f"{trade_id}-{tag}%"))).all())
    return f"{trade_id}-{tag}{n + 1}"


def protect(client, eng, t, qty: float) -> None:
    """OCO take-profit + stop for the shares we hold. GTC so it survives overnight."""
    from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
    from alpaca.trading.requests import LimitOrderRequest, StopLossRequest, TakeProfitRequest

    coid = _next_coid(eng, t.id, "P")
    if order_exists(eng, client, coid):
        return
    o = client.submit_order(LimitOrderRequest(
        symbol=t.ticker, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC, order_class=OrderClass.OCO,
        limit_price=t.target_price, take_profit=TakeProfitRequest(limit_price=t.target_price),
        stop_loss=StopLossRequest(stop_price=t.stop_price), client_order_id=coid))
    _record(eng, t.id, coid, o, "sell", "oco", qty, t.target_price)


def cancel_open_orders(client, ticker: str) -> int:
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    n = 0
    for o in client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[ticker], nested=True)):
        client.cancel_order_by_id(o.id)
        n += 1
    return n


def sell(client, eng, t, qty: float, reason: str) -> str:
    """Cancel the protection, then sell at market. If the cancel has not settled yet, the broker rejects the
    sell for 'insufficient qty'; the 15:52 retry run picks it up."""
    from alpaca.common.exceptions import APIError
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import MarketOrderRequest

    cancel_open_orders(client, t.ticker)
    with eng.begin() as c:
        c.execute(update(trades).where(trades.c.id == t.id).values(status="exiting", exit_reason=reason))
    coid = _next_coid(eng, t.id, "S")
    try:
        o = client.submit_order(MarketOrderRequest(symbol=t.ticker, qty=qty, side=OrderSide.SELL,
                                                   time_in_force=TimeInForce.DAY, client_order_id=coid))
    except APIError as e:
        return f"sell not accepted yet ({str(e)[:120]}); will retry"
    _record(eng, t.id, coid, o, "sell", "market", qty)
    return "sell placed"


# ---------- reconciliation ----------

def _v(x) -> str:
    """Alpaca enums print as 'OrderSide.SELL'; compare on the plain lower-case value."""
    return str(getattr(x, "value", x)).split(".")[-1].lower()


def _status(o) -> str:
    return _v(o.status)


def sync(client, eng, now: datetime | None = None, spy_price=None) -> list[str]:
    """Bring our trades in line with Alpaca. Returns human-readable notes; anything that does not match is an alert."""
    now = now or datetime.now(timezone.utc)
    notes = []
    with eng.connect() as c:
        live = c.execute(select(trades).where(trades.c.status.in_(("pending", "open", "exiting")))).all()
    positions = {p.symbol: p for p in client.get_all_positions()}

    for t in live:
        try:
            notes += _sync_one(client, eng, t, positions, now, spy_price)
        except Exception as e:  # one bad trade must never block the others (or the exit job)
            notes.append(f"ALERT {t.ticker}: reconcile failed: {str(e)[:160]}")

    with eng.connect() as c:
        ours = {r.ticker for r in c.execute(select(trades.c.ticker).where(trades.c.status.in_(("open", "exiting", "pending")))).all()}
    for sym in positions:
        if sym not in ours:
            notes.append(f"ALERT {sym}: held at Alpaca but not in our records")
    return notes


def _sync_one(client, eng, t, positions, now, spy_price) -> list[str]:
    if t.status == "pending":
        o = _alpaca_order(client, f"{t.id}-B")
        if o is None:
            return []
        st, filled = _status(o), float(o.filled_qty or 0)
        _update_order(eng, f"{t.id}-B", o)
        if st == "filled" or (filled > 0 and st in ("canceled", "expired")):
            _open(eng, t, filled, float(o.filled_avg_price), o.filled_at or now, spy_price)
            return [f"{t.ticker}: bought {filled:g} @ {float(o.filled_avg_price):.2f}"]  # protected on the next pass
        if st in ("canceled", "expired", "rejected"):
            with eng.begin() as c:
                c.execute(update(trades).where(trades.c.id == t.id).values(status="cancelled", exit_reason=f"entry {st}"))
            return [f"{t.ticker}: entry {st}, no shares bought"]
        if now - o.submitted_at > ENTRY_FILL_WINDOW:
            client.cancel_order_by_id(o.id)  # leftover is resolved on the next sync
            return [f"{t.ticker}: entry unfilled after 30 min, cancelled the rest"]
        return []

    pos = positions.get(t.ticker)
    held = float(pos.qty) if pos else 0.0
    if held == 0:
        _close(client, eng, t, now, spy_price)
        return [f"{t.ticker}: position closed"]
    notes = []
    if abs(held - float(t.qty)) > 1e-6 and t.status == "open":
        with eng.begin() as c:  # a partial sell (trim) filled
            c.execute(update(trades).where(trades.c.id == t.id).values(qty=held))
    if t.status == "open" and not _has_open_sell(client, t.ticker):
        protect(client, eng, t, held)
        notes.append(f"{t.ticker}: stop {t.stop_price} / target {t.target_price} placed for {held:g} shares")
    if t.status == "exiting" and not _has_open_sell(client, t.ticker):
        notes.append(f"ALERT {t.ticker}: exit pending but no sell order working")
    return notes


def _has_open_sell(client, ticker: str) -> bool:
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    return any(_v(o.side) == "sell" for o in
               client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[ticker])))


def _update_order(eng, coid, o):
    with eng.begin() as c:
        c.execute(update(orders).where(orders.c.client_order_id == coid).values(
            status=_status(o), filled_qty=float(o.filled_qty or 0),
            filled_avg_price=float(o.filled_avg_price) if o.filled_avg_price else None, updated_at=now_utc()))


def _open(eng, t, qty, price, at, spy_price):
    with eng.begin() as c:
        c.execute(update(trades).where(trades.c.id == t.id).values(
            status="open", qty=qty, entry_price=price, entry_at=at, spy_entry=spy_price() if spy_price else None))


def _close(client, eng, t, now, spy_price):
    """Position gone: work out the exit from our sell orders (stop, target or market)."""
    with eng.connect() as c:
        sells = c.execute(select(orders).where(orders.c.trade_id == t.id, orders.c.side == "sell")).all()
    got_qty = got_val = 0.0
    reason = t.exit_reason
    for s in sells:
        o = _alpaca_order(client, s.client_order_id)
        if o is None:
            continue
        legs = [o] + list(o.legs or [])
        for leg in legs:
            q = float(leg.filled_qty or 0)
            if q and leg.filled_avg_price:
                got_qty += q
                got_val += q * float(leg.filled_avg_price)
                if s.type == "oco" and not reason:
                    reason = "stop loss" if _v(leg.type) == "stop" else "take profit"
        _update_order(eng, s.client_order_id, o)
    exit_price = got_val / got_qty if got_qty else None
    pnl = got_val - t.entry_price * got_qty if got_qty and t.entry_price else None  # all sells, trims included
    ret = exit_price / t.entry_price - 1 if exit_price and t.entry_price else None
    spy_exit = spy_price() if spy_price else None
    spy_ret = spy_exit / t.spy_entry - 1 if spy_exit and t.spy_entry else None
    with eng.begin() as c:
        c.execute(update(trades).where(trades.c.id == t.id).values(
            status="closed", exit_price=exit_price, exit_at=now, exit_reason=reason or "closed outside the system",
            pnl_usd=round(pnl, 2) if pnl is not None else None, return_pct=ret, spy_exit=spy_exit,
            spy_return_pct=spy_ret, win=(ret > spy_ret) if ret is not None and spy_ret is not None else None))


def build_book(client, eng, start_equity: float, entries_today: int) -> Book:
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    a = client.get_account()
    pos = {p.symbol: float(p.market_value) for p in client.get_all_positions()}
    pending = {}
    for o in client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN)):
        if _v(o.side) == "buy":
            left = float(o.qty) - float(o.filled_qty or 0)
            pending[o.symbol] = pending.get(o.symbol, 0) + left * float(o.limit_price or 0)
    with eng.connect() as c:
        sectors = {r.ticker: r.sector for r in c.execute(select(ticker_meta.c.ticker, ticker_meta.c.sector)).all()}
    return Book(equity=float(a.equity), cash=float(a.cash), start_equity=start_equity or float(a.last_equity),
                positions=pos, pending_buys=pending, sectors=sectors, entries_today=entries_today)
