"""One test (at least) per hard rule in brief section 2."""
from datetime import date, datetime, timedelta

from anchorline.clock import Calendar
from anchorline.config import ET, Rules
from anchorline.risk import Book, Held, Proposal, check_entry, plan_exits, threshold_for_pace

R = Rules()
MON = datetime(2026, 12, 14, 9, 40, tzinfo=ET)
OPEN = datetime(2026, 12, 14, 9, 30, tzinfo=ET)
CAL = Calendar.weekdays(date(2026, 12, 1), date(2026, 12, 31))


def mkt(**kw):
    base = dict(price=50.0, prev_close=49.0, avg_volume=2_000_000, avg_dollar_volume=98_000_000, atr=1.25,
                atr_pct=0.025, premove_pct=0.02, premove_ref="previous close", bid=49.98, ask=50.02, spread_pct=0.0008)
    return {**base, **kw}


def prop(**kw):
    base = dict(ticker="ABC", event_type="earnings_beat", direction="long", materiality=4, confidence=0.7,
                final_score=0.45, threshold=0.30, trust=0.5, macro_factor=1.0, devil_verdict="proceed", link_ok=True,
                fresh=True, market=mkt(), sector="Technology")
    return Proposal(**{**base, **kw})


def book(**kw):
    base = dict(equity=100_000, cash=100_000, start_equity=100_000)
    return Book(**{**base, **kw})


def decide(p=None, b=None, rules=R, now=MON, has=False):
    return check_entry(p or prop(), b or book(), rules, now, True, OPEN, has)


def failed(d):
    return {c["rule"] for c in d.checklist if not c["ok"]}


def test_clean_trade_approved_and_sized_near_5pct():
    d = decide()
    assert d.approved, d.reason
    assert 4_900 <= d.size_usd <= 5_000  # 5% target, whole shares
    assert abs(d.qty * d.limit_price - d.size_usd) < 0.01
    assert d.limit_price == round(50.02 * 1.003, 2)
    assert d.stop_price < 50 < d.target_price


def test_rule1_no_news_link_no_trade():
    assert "News link opens" in failed(decide(prop(link_ok=False)))
    assert "News is fresh" in failed(decide(prop(fresh=False)))


def test_rule3_existing_position_cannot_be_pushed_past_entry_cap():
    # 7% already held: only ~1% of room left, below the minimum order
    d = decide(b=book(positions={"ABC": 7_000}, sectors={"ABC": "Technology"}), has=False)
    assert d.size_usd <= 1_000 + 1
    d2 = decide(b=book(positions={"ABC": 9_000}))
    assert not d2.approved


def test_rule3_new_entry_never_above_8pct_even_when_model_is_confident():
    d = decide(prop(trust=0.9, confidence=1.0, market=mkt(atr_pct=0.005)))  # every multiplier at its max
    assert d.size_usd <= 0.08 * 100_000


def test_rule3_pending_orders_count():
    d = decide(b=book(pending_buys={"ABC": 7_500}, sectors={"ABC": "Technology"}))
    assert not d.approved


def test_rule4_buying_power_but_no_cash_is_rejected():
    # margin account with $200k buying power but only $5k cash: we size off cash, keep 10% reserve
    d = decide(b=book(equity=100_000, cash=5_000, positions={"X": 95_000}))
    assert not d.approved and "Order size" in failed(d)  # $5k cash - $10k reserve = nothing to spend


def test_rule4_cash_reserve_kept():
    d = decide(b=book(cash=14_000, positions={"X": 86_000}))
    assert d.size_usd <= 4_000 + 1  # 14k cash - 10k reserve


def test_rule4_long_only():
    assert not decide(prop(direction="none")).approved
    assert not decide(prop(event_type="earnings_miss")).approved


def test_sector_cap_holds():
    b = book(positions={"A": 8_000, "B": 8_000, "C": 7_000}, sectors={"A": "Technology", "B": "Technology", "C": "Technology"})
    d = decide(b=b)
    assert d.approved and 1_000 <= d.size_usd <= 2_000  # 25% - 23% already in tech
    b2 = book(positions={"A": 8_000, "B": 8_000, "C": 8_500}, sectors={"A": "Technology", "B": "Technology", "C": "Technology"})
    assert not decide(b=b2).approved  # only $500 of room: below the minimum order


def test_one_position_per_ticker():
    assert "One position per ticker" in failed(decide(has=True))


def test_brakes_price_volume_premove_spread():
    assert "Price" in failed(decide(prop(market=mkt(price=4.5, ask=4.5, bid=4.49))))
    assert "Avg daily volume" in failed(decide(prop(market=mkt(avg_volume=100_000))))
    assert "Move already made" in failed(decide(prop(market=mkt(premove_pct=0.12))))
    assert "Bid/ask spread" in failed(decide(prop(market=mkt(spread_pct=0.03))))


def test_max_open_positions_and_daily_entries():
    many = {f"T{i}": 1_000 for i in range(12)}
    assert "Open positions" in failed(decide(b=book(positions=many)))
    assert "Entries today" in failed(decide(b=book(entries_today=7)))


def test_daily_loss_limit_stops_entries():
    assert "Daily loss" in failed(decide(b=book(equity=96_500, cash=96_500, start_equity=100_000)))


def test_friday_cutoff_and_exit_time():
    fri_late = datetime(2026, 12, 18, 11, 5, tzinfo=ET)
    d = check_entry(prop(), book(), R, fri_late, True, datetime(2026, 12, 18, 9, 30, tzinfo=ET), False)
    assert "Entry window" in failed(d)
    late = datetime(2026, 12, 14, 15, 50, tzinfo=ET)
    assert "Entry window" in failed(check_entry(prop(), book(), R, late, True, OPEN, False))
    assert "Entry window" in failed(check_entry(prop(), book(), R, MON, False, None, False))


def test_paused_and_excluded():
    assert not decide(rules=Rules(pause_trading=True)).approved
    assert not decide(rules=Rules(excluded_tickers=["abc"])).approved
    assert not decide(rules=Rules(excluded_sectors=["technology"])).approved


def test_devil_reject_and_reduce():
    assert not decide(prop(devil_verdict="reject")).approved
    full, half = decide(), decide(prop(devil_verdict="reduce"))
    assert half.approved and half.size_usd < full.size_usd * 0.6


def test_pace_lowers_threshold_but_never_below_floor():
    assert threshold_for_pace(R, 20, 3) == R.score_threshold
    t = threshold_for_pace(R, 0, 1)
    assert R.score_floor <= t < R.score_threshold


def held(t="ABC", qty=100, price=50.0, entry=date(2026, 12, 14), exit_=date(2026, 12, 16), sector="Technology"):
    return Held(t, qty, price, entry, exit_, sector)


def test_rule2_day3_forces_exit():
    assert plan_exits([held()], R, date(2026, 12, 15), 100_000, CAL.trading_days_between, False) == []
    out = plan_exits([held()], R, date(2026, 12, 16), 100_000, CAL.trading_days_between, False)
    assert out and out[0]["full"] and "time stop" in out[0]["reason"]
    assert CAL.nth_trading_day(date(2026, 12, 14), 3) == date(2026, 12, 16)  # Mon buy -> Wed exit


def test_rule2_counts_trading_days_over_weekend():
    cal = Calendar.weekdays(date(2026, 12, 1), date(2026, 12, 31))
    assert cal.nth_trading_day(date(2026, 12, 10), 3) == date(2026, 12, 14)  # Thu buy -> Mon exit


def test_rule5_friday_flatten():
    out = plan_exits([held(), held("XYZ", entry=date(2026, 12, 18), exit_=date(2026, 12, 22))], R,
                     date(2026, 12, 18), 100_000, CAL.trading_days_between, True)
    assert {o["ticker"] for o in out} == {"ABC", "XYZ"} and all(o["full"] for o in out)


def test_trim_above_9_5pct():
    out = plan_exits([held(qty=200, price=50.0)], R, date(2026, 12, 15), 100_000, CAL.trading_days_between, False)
    assert out and not out[0]["full"] and out[0]["qty"] >= 40  # 10% -> back to 8%


def test_rule_change_applies_to_open_positions():
    r = Rules(max_holding_days=1)
    assert plan_exits([held()], r, date(2026, 12, 14), 100_000, CAL.trading_days_between, False)[0]["full"]
    r2 = Rules(max_position_pct=0.05)
    out = plan_exits([held(qty=140)], r2, date(2026, 12, 15), 100_000, CAL.trading_days_between, False)
    assert out and out[0]["qty"] * 50 >= 7_000 - 4_750 - 50


def test_sector_drift_trimmed():
    hs = [held("A", 180, 50.0), held("B", 180, 50.0), held("C", 160, 50.0)]  # 9+9+8 = 26% tech
    out = plan_exits(hs, R, date(2026, 12, 15), 100_000, CAL.trading_days_between, False)
    assert any("sector cap" in o["reason"] for o in out)


def test_neutral_trust_does_not_halve_the_score():
    from anchorline.risk import score
    from anchorline.config import MATERIALITY_WEIGHT
    solid = score(0.7, MATERIALITY_WEIGHT[3], 0.9, 0.5, 1.0)  # materiality-3 story, one source, untested source
    assert solid == round(0.7 * 0.65 * 0.9, 4) and solid > R.score_threshold
    assert score(0.7, MATERIALITY_WEIGHT[3], 0.9, 0.2, 1.0) < R.score_floor  # a source that keeps being wrong drops out


def test_unreliable_free_feed_spread_passes_only_for_heavily_traded_stocks():
    liquid = mkt(bid=0.0, ask=0.0, spread_pct=None, avg_dollar_volume=98_000_000)  # snapshot dropped a fake IEX spread
    d = decide(prop(market=liquid))
    assert "Bid/ask spread" not in failed(d) and d.approved
    assert d.limit_price == round(50.0 * (1 + R.limit_buffer_pct), 2)  # priced off the last trade, not a bogus ask
    thin = mkt(bid=0.0, ask=0.0, spread_pct=None, avg_volume=600_000, avg_dollar_volume=20_000_000)
    assert "Bid/ask spread" in failed(decide(prop(market=thin)))


def test_temporary_pause_ends_after_its_date():
    paused_today = R.model_copy(update={"pause_trading": True, "pause_until": MON.date()})
    assert "Trading not paused" in failed(decide(rules=paused_today))
    tue = MON + timedelta(days=1)
    assert "Trading not paused" not in failed(decide(rules=paused_today, now=tue))
    assert "Trading not paused" in failed(decide(rules=R.model_copy(update={"pause_trading": True}), now=tue))


def test_devil_reject_halves_instead_of_blocking_when_veto_is_off():
    assert "Devil's advocate" in failed(decide(prop(devil_verdict="reject")))
    soft = R.model_copy(update={"devil_can_veto": False})
    d = decide(prop(devil_verdict="reject"), rules=soft)
    assert d.approved and d.sizing["devil_x"] == 0.5
