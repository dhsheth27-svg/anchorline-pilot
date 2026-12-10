"""Alpaca connection and the startup safety check (hard rules 4 and 7).

The system refuses to run unless:
- the trading endpoint is exactly the paper URL,
- the account number is a paper account (Alpaca paper accounts start with "PA"),
- the account is active and not blocked,
- shorting is disabled, the margin multiplier is 1 and options are off (set here if not, then re-read).
"""
from __future__ import annotations

from dataclasses import dataclass

from alpaca.trading.client import TradingClient
from alpaca.trading.models import AccountConfiguration

from .config import PAPER_BASE_URL, Settings


class NotPaperError(RuntimeError):
    pass


def trading_client(s: Settings) -> TradingClient:
    if not (s.alpaca_key and s.alpaca_secret):
        raise NotPaperError("ALPACA_API_KEY / ALPACA_SECRET_KEY are not set")
    c = TradingClient(s.alpaca_key, s.alpaca_secret, paper=True)
    assert_paper_endpoint(c)
    return c


def assert_paper_endpoint(c) -> None:
    raw = getattr(c, "_base_url", "")
    url = str(getattr(raw, "value", raw)).rstrip("/")  # alpaca-py stores a str Enum
    if url != PAPER_BASE_URL:
        raise NotPaperError(f"Trading endpoint is {url!r}, not the paper endpoint {PAPER_BASE_URL}")


SAFE_CONFIG = {"no_shorting": True, "max_margin_multiplier": "1", "max_options_trading_level": 0}


def _config_ok(cfg: AccountConfiguration) -> list[str]:
    bad = []
    if cfg.no_shorting is not True:
        bad.append(f"no_shorting={cfg.no_shorting}")
    if str(cfg.max_margin_multiplier) != "1":
        bad.append(f"max_margin_multiplier={cfg.max_margin_multiplier}")
    if cfg.max_options_trading_level not in (None, 0):
        bad.append(f"max_options_trading_level={cfg.max_options_trading_level}")
    return bad


@dataclass
class StartupReport:
    account_number: str
    equity: float
    cash: float
    buying_power: float
    multiplier: str
    config_changed: bool
    config: dict


def startup_check(c) -> StartupReport:
    """Raises NotPaperError if anything is unsafe. Fixes the account configuration if it can."""
    assert_paper_endpoint(c)
    acct = c.get_account()
    if not str(acct.account_number).startswith("PA"):
        raise NotPaperError(f"Account {acct.account_number} is not a paper account")
    if acct.trading_blocked or acct.account_blocked:
        raise NotPaperError("Account is blocked from trading")

    cfg = c.get_account_configurations()
    changed = False
    if _config_ok(cfg):
        cfg = cfg.model_copy(update=SAFE_CONFIG)
        c.set_account_configurations(cfg)
        changed = True
        cfg = c.get_account_configurations()
        if bad := _config_ok(cfg):
            raise NotPaperError("Account settings would not hold: " + ", ".join(bad))
        acct = c.get_account()  # re-read so the report shows the post-change multiplier and buying power

    return StartupReport(
        account_number=acct.account_number,
        equity=float(acct.equity),
        cash=float(acct.cash),
        buying_power=float(acct.buying_power),
        multiplier=str(acct.multiplier),
        config_changed=changed,
        config=cfg.model_dump(mode="json"),
    )
