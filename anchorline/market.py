"""Market data checks with Alpaca (free plan): price, average volume, move since the news, spread, ATR, sector.

Free-plan note: live quotes come from IEX only (a few % of US volume), so spreads are approximate; daily bars
use the full consolidated feed, delayed 15 minutes, which is fine for 20-day averages and ATR.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .config import LIQUID_USD
from .db import ticker_meta


def snapshot(data, ticker: str, news_time: datetime, prev_close_time: datetime,
             session_open: datetime | None = None, as_of: datetime | None = None) -> dict:
    """Everything the filters need, as plain numbers. Raises on missing data (caller rejects the candidate).
    as_of replays a past moment (dry run): prices are the first trade/quote at or after it, from history."""
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import (StockBarsRequest, StockLatestQuoteRequest, StockLatestTradeRequest,
                                      StockQuotesRequest)
    from alpaca.data.timeframe import TimeFrame

    now = as_of or datetime.now(timezone.utc)
    bars = data.get_stock_bars(StockBarsRequest(symbol_or_symbols=ticker, timeframe=TimeFrame.Day,
                                                start=now - timedelta(days=45), end=min(now, datetime.now(timezone.utc) - timedelta(minutes=16))))
    days = [b for b in bars.data.get(ticker, []) if b.timestamp < prev_close_time]  # completed sessions only
    if len(days) < 15:
        raise ValueError(f"only {len(days)} daily bars")
    days = days[-21:]
    prev_close = days[-1].close
    trs = [max(b.high - b.low, abs(b.high - p.close), abs(b.low - p.close)) for p, b in zip(days, days[1:])]
    atr = sum(trs[-14:]) / len(trs[-14:])
    avg_vol = sum(b.volume for b in days[-20:]) / len(days[-20:])

    if as_of:
        mins = data.get_stock_bars(StockBarsRequest(symbol_or_symbols=ticker, timeframe=TimeFrame.Minute, start=as_of,
                                                    end=as_of + timedelta(minutes=30), limit=1)).data.get(ticker, [])
        if not mins:
            raise ValueError("no trades at the replay time")
        price, price_time = float(mins[0].open), mins[0].timestamp
        qs = data.get_stock_quotes(StockQuotesRequest(symbol_or_symbols=ticker, start=mins[0].timestamp,
                                                      limit=1)).data.get(ticker, [])
        bid, ask = (float(qs[0].bid_price or 0), float(qs[0].ask_price or 0)) if qs else (0.0, 0.0)
    else:
        trade = data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=ticker, feed=DataFeed.IEX))[ticker]
        quote = data.get_stock_latest_quote(StockLatestQuoteRequest(symbol_or_symbols=ticker, feed=DataFeed.IEX))[ticker]
        price, price_time = float(trade.price), trade.timestamp
        bid, ask = float(quote.bid_price or 0), float(quote.ask_price or 0)
    spread = (ask - bid) / ((ask + bid) / 2) if bid > 0 and ask > 0 and ask >= bid else None
    quote_note = ""
    if spread is not None and spread > 0.01 and avg_vol * prev_close >= LIQUID_USD:
        # The free feed quotes IEX only; for heavily traded stocks a >1% IEX spread is not the real market.
        spread, bid, ask = None, 0.0, 0.0
        quote_note = "IEX-only quote too wide to be real for a stock this liquid; ignored"

    # Move already made: since the previous close for pre-market news, since the news for intraday news.
    ref, ref_label = prev_close, "previous close"
    if session_open and news_time >= session_open:
        m = data.get_stock_bars(StockBarsRequest(symbol_or_symbols=ticker, timeframe=TimeFrame.Minute, start=news_time,
                                                 end=news_time + timedelta(minutes=30), feed=DataFeed.IEX,
                                                 limit=1)).data.get(ticker, [])
        if m:
            ref, ref_label = float(m[0].open), "price at news time"
    return dict(price=round(price, 4), prev_close=round(prev_close, 4), avg_volume=round(avg_vol),
                avg_dollar_volume=round(avg_vol * prev_close), atr=round(atr, 4), atr_pct=round(atr / prev_close, 4),
                premove_pct=round(price / ref - 1, 4), premove_ref=ref_label, bid=bid, ask=ask,
                spread_pct=round(spread, 4) if spread is not None else None, quote_note=quote_note,
                price_time=price_time.isoformat())


def tradable_symbols(trading_client) -> set[str]:
    from alpaca.trading.enums import AssetClass, AssetStatus
    from alpaca.trading.requests import GetAssetsRequest

    assets = trading_client.get_all_assets(GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY))
    return {a.symbol for a in assets if a.tradable and str(getattr(a.exchange, "value", a.exchange)) in
            ("NYSE", "NASDAQ", "ARCA", "AMEX", "BATS")}


# ---------- sector, from the SEC SIC industry code ----------

def sic_sector(sic: str | None) -> str:
    if not sic or not sic.isdigit():
        return "Unknown"
    s, g = int(sic), int(sic[:2])
    if s in (2833, 2834, 2835, 2836) or 3840 <= s <= 3851 or g == 80 or s == 8731:
        return "Health Care"
    if 3570 <= s <= 3579 or 3660 <= s <= 3679 or 7370 <= s <= 7379 or g == 38:
        return "Technology"
    if g == 13 or g == 29:
        return "Energy"
    if g in (10, 12, 14, 26, 28, 30, 31, 32, 33, 34):
        return "Materials"
    if g == 48 or g in (78, 79):
        return "Communication Services"
    if g == 49:
        return "Utilities"
    if s == 6798 or g == 65:
        return "Real Estate"
    if 60 <= g <= 67:
        return "Financials"
    if g in (1, 2, 7, 8, 9, 20, 21, 54):
        return "Consumer Staples"
    if g in (22, 23, 25, 27, 39, 52, 53, 55, 56, 57, 58, 59, 70, 72) or 3710 <= s <= 3716:
        return "Consumer Discretionary"
    return "Industrials"


def sector_of(eng, http: httpx.Client, ua: str, ticker: str, cik_map: dict[str, str]) -> str:
    with eng.connect() as c:
        row = c.execute(select(ticker_meta.c.sector).where(ticker_meta.c.ticker == ticker)).first()
    if row and row.sector:
        return row.sector
    cik = next((k for k, v in cik_map.items() if v == ticker), None)
    sic, name = None, None
    if cik and ua:
        try:
            j = http.get(f"https://data.sec.gov/submissions/CIK{cik}.json", headers={"User-Agent": ua}, timeout=20).json()
            sic, name = j.get("sic"), j.get("name")
        except (httpx.HTTPError, ValueError):
            pass
    sector = sic_sector(sic)
    ins = pg_insert if eng.dialect.name == "postgresql" else sqlite_insert
    with eng.begin() as c:
        c.execute(ins(ticker_meta).values(ticker=ticker, cik=cik, name=name, sic=sic, sector=sector)
                  .on_conflict_do_nothing(index_elements=["ticker"]))
    return sector
