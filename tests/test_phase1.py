from types import SimpleNamespace

import pytest
from alpaca.trading.client import TradingClient
from alpaca.trading.models import AccountConfiguration
from pydantic import ValidationError
from sqlalchemy import func, select

from anchorline.broker import NotPaperError, assert_paper_endpoint, startup_check
from anchorline.config import Rules
from anchorline.db import config_versions, init_db, make_engine


def cfg(**kw):
    base = dict(dtbp_check="entry", fractional_trading=True, max_margin_multiplier="4", no_shorting=False,
                pdt_check="entry", suspend_trade=False, trade_confirm_email="all", ptp_no_exception_entry=False)
    return AccountConfiguration(**{**base, **kw})


class FakeClient:
    _base_url = "https://paper-api.alpaca.markets"

    def __init__(self, account_number="PA123", config=None, sticky=False):
        self.acct = SimpleNamespace(account_number=account_number, trading_blocked=False, account_blocked=False,
                                    equity="100000", cash="100000", buying_power="400000", multiplier="4")
        self.config = config or cfg()
        self.sticky = sticky  # True = the broker ignores our settings change
        self.set_calls = 0

    def get_account(self):
        return self.acct

    def get_account_configurations(self):
        return self.config

    def set_account_configurations(self, c):
        self.set_calls += 1
        if not self.sticky:
            self.config = c


def test_live_endpoint_refused():
    with pytest.raises(NotPaperError):
        assert_paper_endpoint(TradingClient("k", "s", paper=False))
    assert_paper_endpoint(TradingClient("k", "s", paper=True))


def test_non_paper_account_refused():
    with pytest.raises(NotPaperError, match="not a paper account"):
        startup_check(FakeClient(account_number="123456"))


def test_fake_live_url_refused():
    c = FakeClient()
    c._base_url = "https://api.alpaca.markets"
    with pytest.raises(NotPaperError):
        startup_check(c)


def test_unsafe_config_is_fixed_and_verified():
    c = FakeClient()
    rep = startup_check(c)
    assert rep.config_changed and c.set_calls == 1
    assert c.config.no_shorting is True and c.config.max_margin_multiplier == "1"


def test_safe_config_left_alone():
    c = FakeClient(config=cfg(no_shorting=True, max_margin_multiplier="1"))
    assert startup_check(c).config_changed is False and c.set_calls == 0


def test_config_that_will_not_hold_refuses_to_run():
    with pytest.raises(NotPaperError, match="would not hold"):
        startup_check(FakeClient(sticky=True))


def test_rules_bounds():
    assert Rules().max_position_pct == 0.10
    with pytest.raises(ValidationError):
        Rules(max_position_pct=0.5)
    with pytest.raises(ValidationError):
        Rules(max_holding_days=0)
    assert Rules(excluded_tickers=[" aapl "]).excluded_tickers == ["AAPL"]


def test_init_db_idempotent(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(eng)
    init_db(eng)
    with eng.connect() as c:
        assert c.execute(select(func.count()).select_from(config_versions)).scalar() == 1


def test_bot_alias():
    from anchorline.config import bot_alias
    assert bot_alias("me@gmail.com") == "me+anchorline@gmail.com"
    assert bot_alias("me+old@gmail.com") == "me+anchorline@gmail.com"
    assert bot_alias("") == ""


def test_family_shares_sum_to_100():
    from anchorline.config import FAMILY_SHARES_PCT, REPRESENTATIVE_FAMILY
    assert len(FAMILY_SHARES_PCT) == 14
    assert abs(sum(FAMILY_SHARES_PCT.values()) - 100) < 1e-9
    assert len(set(FAMILY_SHARES_PCT.values())) > 1  # unequal
    assert REPRESENTATIVE_FAMILY in FAMILY_SHARES_PCT


def test_macro_day_factor_only_shrinks():
    from anchorline.config import MACRO_DAYS, macro_day_factor
    assert macro_day_factor("2026-12-14") == 1.0
    assert macro_day_factor("2026-12-16") == 0.85
    assert all(0 < f <= 1 for f, _ in MACRO_DAYS.values())
