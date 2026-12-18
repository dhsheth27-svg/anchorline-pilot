"""Every number the system uses lives here, each with the reason it was chosen.

`Settings` comes from environment variables (secrets, switches).
`Rules` is the trading policy: it is versioned in the database, shown on the dashboard
("Rules in use"), and is the schema Karthik's rule-change emails are validated against.
"""
from __future__ import annotations

import os
from datetime import date, time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

load_dotenv()

ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")

# Hard-coded on purpose: there is no setting that can point this system at a live account.
PAPER_BASE_URL = "https://paper-api.alpaca.markets"


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None or v == "" else v.strip().lower() in ("1", "true", "yes", "on")


def bot_alias(address: str, tag: str = "anchorline") -> str:
    """you@gmail.com -> you+anchorline@gmail.com (Gmail delivers +tag mail to the same inbox)."""
    if "@" not in address:
        return ""
    local, domain = address.split("@", 1)
    return f"{local.split('+')[0]}+{tag}@{domain}"


class Settings(BaseModel):
    alpaca_key: str = ""
    alpaca_secret: str = ""
    gemini_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    database_url: str = "sqlite:///anchorline.db"
    dry_run: bool = True  # safe default: nothing is ordered unless DRY_RUN=false is set explicitly
    gmail_address: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    # The only address the bot answers to: a "+anchorline" alias of the Gmail login. Mail to any other
    # address in that inbox is personal and is never read, stored or sent to the AI.
    bot_email: str = ""
    karthik_email: str = "squad_1@pg27.mesaschool.co"
    report_to: str = "squad_1@pg27.mesaschool.co"
    alert_email: str = ""
    # Extra senders trusted like Karthik, for pre-pilot testing only. Must be empty during the pilot.
    test_allowlist: list[str] = []
    dashboard_url: str = "http://localhost:8000"
    sec_user_agent: str = ""
    tick_secret: str = ""  # the scheduler must send this; without it /api/tick does nothing
    # ET dates on which every position is closed by the exit job (pilot end; plus the 11 Dec test session)
    flatten_dates: list[str] = ["2026-12-18"]

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.getenv
        return cls(
            alpaca_key=e("ALPACA_API_KEY", ""),
            alpaca_secret=e("ALPACA_SECRET_KEY", ""),
            gemini_key=e("GEMINI_API_KEY", ""),
            gemini_model=e("GEMINI_MODEL") or cls.model_fields["gemini_model"].default,
            database_url=e("DATABASE_URL") or cls.model_fields["database_url"].default,
            dry_run=_bool("DRY_RUN", True),
            gmail_address=e("GMAIL_ADDRESS", ""),
            google_client_id=e("GOOGLE_CLIENT_ID", ""),
            google_client_secret=e("GOOGLE_CLIENT_SECRET", ""),
            google_refresh_token=e("GOOGLE_REFRESH_TOKEN", ""),
            bot_email=(e("BOT_EMAIL") or bot_alias(e("GMAIL_ADDRESS", ""))).lower(),
            karthik_email=(e("KARTHIK_EMAIL") or "squad_1@pg27.mesaschool.co").lower(),
            report_to=e("REPORT_TO") or "squad_1@pg27.mesaschool.co",
            alert_email=e("ALERT_EMAIL", ""),
            test_allowlist=[a.strip().lower() for a in e("TEST_ALLOWLIST", "").split(",") if a.strip()],
            dashboard_url=e("DASHBOARD_URL") or "http://localhost:8000",
            sec_user_agent=e("SEC_USER_AGENT", ""),
            tick_secret=e("TICK_SECRET", ""),
            flatten_dates=[d.strip() for d in (e("FLATTEN_DATES") or "2026-12-18").split(",") if d.strip()],
        )


def F(default, why: str, **kw):
    """A rule field whose description is its rationale (shown on the dashboard)."""
    return Field(default, description=why, **kw)


class Rules(BaseModel):
    # --- Position sizing (hard rule 3) ---
    max_position_pct: float = F(0.10, "Pilot rule: no single stock above 10% of the portfolio.", gt=0, le=0.25)
    entry_cap_pct: float = F(0.08, "New entries are capped at 8% of equity (pending orders included) so a price rise cannot push a fresh position past 10%.", gt=0, le=0.25)
    target_position_pct: float = F(0.05, "Normal entry size before trust scaling: 4-6% keeps any one mistake small.", gt=0, le=0.25)
    trim_above_pct: float = F(0.095, "A position that drifts above 9.5% is trimmed back so it never reaches 10%.", gt=0, le=0.25)

    # --- Cash (hard rule 4) ---
    min_cash_pct: float = F(0.10, "At least 10% of equity stays in cash, so the account can never run dry.", ge=0, le=0.9)

    # --- Holding period (hard rule 2) ---
    max_holding_days: int = F(3, "Pilot rule: sold within 3 trading days, entry day counted as day 1.", ge=1, le=10)

    # --- Brakes ---
    max_sector_pct: float = F(0.25, "No more than 25% of equity in one sector, so one industry shock cannot sink the book.", gt=0, le=1)
    max_open_positions: int = F(12, "At ~5% each, 12 positions uses at most ~60% of equity and keeps the book reviewable.", ge=0, le=30)
    daily_loss_limit_pct: float = F(0.03, "If equity falls 3% in a day, no new entries for the rest of that day.", gt=0, le=0.5)
    min_price: float = F(5.0, "Stocks under $5 have wide spreads and erratic moves.", ge=0)
    min_avg_volume: int = F(500_000, "Average daily shares traded; thin stocks are hard to exit cleanly.", ge=0)
    min_avg_dollar_volume: float = F(10_000_000, "Average daily dollar volume; our order must be a tiny fraction of the day's trading.", ge=0)
    max_premove_pct: float = F(0.08, "If the stock already moved more than 8% since the news, the move is priced in.", gt=0, le=1)
    max_spread_pct: float = F(0.01, "Skip if bid/ask spread is above 1% of price (free IEX quotes, so this is loose on purpose).", gt=0, le=0.2)
    max_stop_pct: float = F(0.08, "Stops sit at a multiple of the stock's ATR (playbook), never wider than 8%: at a 5% position that caps the loss at ~0.4% of the portfolio.", gt=0, le=0.5)
    take_profit_min_pct: float = F(0.03, "Take-profit sits at the expected move, but never closer than 3%.", gt=0, le=1)
    limit_buffer_pct: float = F(0.003, "Buy limit = ask + 0.3%: marketable, but never a blind market order at the open.", ge=0, le=0.05)

    # --- Decision thresholds ---
    score_threshold: float = F(0.30, "final_score = confidence x materiality weight x corroboration x (source trust / 0.5) x macro-day factor must clear this.", ge=0, le=1)
    score_floor: float = F(0.24, "If behind pace on trade count the threshold may drop, but never below this floor.", ge=0, le=1)
    min_materiality: int = F(3, "Materiality 1-2 events (minor PR, routine filings) never trigger a trade.", ge=1, le=5)
    min_confidence: float = F(0.55, "The classifier must be more sure than a coin flip, with margin.", ge=0, le=1)
    trade_target: int = F(20, "Pilot needs at least 20 completed trades by Friday's close.", ge=0)
    max_entries_per_day: int = F(7, "About 5-7 quality entries a day Monday to Wednesday reaches 20+ without forcing trades.", ge=0, le=30)

    # --- Calendar (ET) ---
    friday_entry_cutoff: time = F(time(11, 0), "Friday entries only before 11:00 ET: they still get some time to work before the flatten.")
    exit_time: time = F(time(15, 45), "Time-stops, trims and the Friday flatten run at 15:45 ET, 15 minutes before the close.")

    # --- Karthik-controllable filters ---
    devil_can_veto: bool = F(True, "If false, a devil's-advocate 'reject' no longer blocks a trade; it halves the size instead.")
    pause_trading: bool = F(False, "Karthik can pause all new entries; exits still run.")
    pause_until: date | None = F(None, "Last day (ET, YYYY-MM-DD) of a temporary pause, e.g. today for 'pause for today'; "
                                       "empty means the pause lasts until Karthik lifts it.")
    excluded_sectors: list[str] = F([], "Sectors Karthik has ruled out (matched on SEC industry codes).")
    excluded_tickers: list[str] = F([], "Tickers Karthik has ruled out.")
    allowed_event_types: list[str] = F([], "If set, only these event types may trigger a trade.")

    # --- Source trust learning ---
    trust_floor: float = F(0.20, "A source is never trusted less than 0.2 (it simply stops clearing the threshold).", ge=0, le=1)
    trust_ceiling: float = F(0.90, "No source is ever fully trusted.", ge=0, le=1)
    trust_prior_alpha: float = F(2.0, "Beta(2,2) prior: every source starts at 0.5 and needs evidence to move.", gt=0)
    trust_prior_beta: float = F(2.0, "Beta(2,2) prior: every source starts at 0.5 and needs evidence to move.", gt=0)

    @field_validator("excluded_tickers")
    @classmethod
    def _upper(cls, v: list[str]) -> list[str]:
        return [t.strip().upper() for t in v if t.strip()]


# Materiality 1-5 -> weight in the score. 3 is the minimum that can trade.
MATERIALITY_WEIGHT = {1: 0.2, 2: 0.4, 3: 0.65, 4: 0.85, 5: 1.0}

EVENT_TYPES = [
    "earnings_beat", "earnings_miss", "guidance_raise", "guidance_cut", "fda_approval", "fda_rejection",
    "m_and_a_target", "m_and_a_acquirer", "contract_win", "buyback", "analyst_upgrade", "analyst_downgrade",
    "executive_change", "legal_regulatory", "offering_dilution", "other",
]

# Long-only: only these events can ever produce a buy. The rest are logged and skipped.
BULLISH_EVENTS = {
    "earnings_beat", "guidance_raise", "fda_approval", "m_and_a_target", "contract_win", "buyback", "analyst_upgrade",
}

# Daily schedule, ET. Shown on the dashboard in ET and IST.
SCHEDULE_ET = {
    "news_sweep_1": time(7, 0),
    "daily_report": time(8, 30),
    "decide": time(9, 0),
    "entries": time(9, 35),
    "exits": time(15, 45),
    "exits_retry": time(15, 52),
    "end_of_day": time(16, 15),
}
INBOX_EVERY_MIN = 15
INTRADAY_HOURS_ET = [10, 11, 12, 13, 14, 15]

# Family ownership shares (assumption agreed 10 Dec): unequal, a few anchor families and a long tail.
# Percent of the pilot portfolio; must sum to 100. Family 7 is the one shown on the /family page.
FAMILY_SHARES_PCT = {
    1: 18.0, 2: 14.0, 3: 11.0, 4: 9.0, 5: 8.0, 6: 7.0, 7: 6.0,
    8: 5.5, 9: 5.0, 10: 4.5, 11: 4.0, 12: 3.0, 13: 2.5, 14: 2.5,
}
REPRESENTATIVE_FAMILY = 7

# Macro calendar for the test week (official BLS / Census / BEA / Fed calendars, checked 10 Dec 2026).
# Only ever shrinks position size on these days; never a trade trigger. No CPI or FOMC falls in the window.
MACRO_DAYS = {
    "2026-12-15": (0.85, "BLS Producer Price Index (Nov), 8:30 am ET"),
    "2026-12-16": (0.85, "Census advance retail sales (Nov), 8:30 am ET"),
    "2026-12-18": (0.90, "Quadruple witching (options and futures expiry); minor BLS/BEA releases"),
}


def macro_day_factor(day_iso: str) -> float:
    return MACRO_DAYS.get(day_iso, (1.0, ""))[0]

# Event playbook: each bullish event type's holding period and exits, sized off ATR (average true range,
# the stock's typical daily move). Stop = stop_atr x ATR, target = target_atr x ATR (each clamped below).
PLAYBOOK = {
    "earnings_beat": dict(hold=3, stop_atr=2.0, target_atr=3.0,
                          why="Post-earnings drift: prices keep moving toward a surprise for days, so hold the full 3 days."),
    "guidance_raise": dict(hold=3, stop_atr=2.0, target_atr=3.0,
                           why="A raised outlook gets re-priced gradually as analysts update models; hold 3 days."),
    "fda_approval": dict(hold=1, stop_atr=1.5, target_atr=2.5,
                         why="Binary news, priced almost fully on day 1; take it and get out the same day."),
    "m_and_a_target": dict(hold=2, stop_atr=1.0, target_atr=1.0,
                           why="Upside is capped at the deal price, so the target is tight and the stop tighter."),
    "contract_win": dict(hold=2, stop_atr=1.5, target_atr=2.5,
                         why="Material contracts re-rate quickly but fade once the headline is old; 2 days."),
    "buyback": dict(hold=3, stop_atr=2.0, target_atr=2.5,
                    why="Buybacks support the price slowly as the company buys; give it the full window."),
    "analyst_upgrade": dict(hold=1, stop_atr=1.5, target_atr=2.0,
                            why="Upgrade effects are mostly same-day and fade within a day or two; 1 day."),
}
MIN_STOP_PCT = 0.02  # a stop tighter than 2% gets hit by ordinary noise
MAX_TARGET_PCT = 0.15
TYPICAL_ATR_PCT = 0.025  # a "normal" stock moves ~2.5% a day; sizing scales inversely to ATR around this
ATR_SIZE_RANGE = (0.6, 1.3)
MIN_ORDER_USD = 500  # below this a trade is not worth its spread
LIQUID_USD = 50_000_000  # $/day traded: above this, real spreads are pennies, so a wide free-feed (IEX-only) quote is noise
