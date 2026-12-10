"""Database tables (SQLAlchemy Core). Works on SQLite (default) and Postgres (DATABASE_URL).

All timestamps are stored in UTC.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Boolean, Column, DateTime, Float, ForeignKey, Integer, MetaData, String, Table, Text,
    UniqueConstraint, create_engine, event, insert, select,
)
from sqlalchemy.engine import Engine

md = MetaData()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _id():
    return Column("id", Integer, primary_key=True, autoincrement=True)


def _ts(name="created_at"):
    return Column(name, DateTime(timezone=True), default=now_utc, nullable=False)


sources = Table(
    "sources", md, _id(),
    Column("name", String(80), unique=True, nullable=False),
    Column("alpha", Float, nullable=False),
    Column("beta", Float, nullable=False),
    Column("why", Text),  # why this source is followed (README + dashboard)
)

news_items = Table(
    "news_items", md, _id(),
    Column("source", String(80), nullable=False),
    Column("provider_id", String(200)),
    Column("url", Text, nullable=False),
    Column("headline", Text, nullable=False),
    Column("published_at", DateTime(timezone=True), nullable=False),
    Column("tickers", JSON, nullable=False),
    Column("excerpt", Text),
    Column("dedup_hash", String(64), unique=True, nullable=False),
    Column("story_hash", String(64), index=True),  # same story across sources
    Column("url_ok", Boolean),  # None = not checked yet
    Column("url_checked_at", DateTime(timezone=True)),
    Column("classified", Boolean, default=False, nullable=False),
    Column("kind", String(16)),  # news / press_release / filing
    Column("snapshot", Text),  # private copy of the article text, audit only, never shown publicly
    Column("archive_url", Text),  # archive.org copy, requested once the item backs a trade
    Column("archive_tries", Integer, default=0, nullable=False),
    _ts("fetched_at"),
)

candidates = Table(
    "candidates", md, _id(),
    Column("news_id", ForeignKey("news_items.id"), nullable=False),
    Column("ticker", String(12), nullable=False),
    Column("event_type", String(40)),
    Column("direction", String(8)),
    Column("materiality", Integer),
    Column("confidence", Float),
    Column("expected_move_pct", Float),
    Column("horizon_days", Integer),
    Column("quoted_evidence", Text),
    Column("reasoning", Text),
    Column("risks", Text),
    Column("classifier", String(40)),  # gemini model id or "rules"
    Column("source_trust", Float),
    Column("final_score", Float),
    Column("market", JSON),  # price, avg volume, pre-move, spread at decision time
    Column("status", String(16), nullable=False),  # approved / rejected / dry_run
    Column("stage", String(24)),  # where it stopped: classify / score / market / devil / risk / traded
    Column("reject_reason", Text),
    Column("run_date", String(10)),  # ET trading date of the decision
    Column("source", String(80)),
    Column("corroboration", JSON),  # independent sources carrying the story
    Column("sector", String(40)),
    Column("devil", JSON),  # devil's-advocate output
    Column("checklist", JSON),  # every risk rule with its actual value
    Column("sizing", JSON),
    Column("size_usd", Float),
    Column("trade_id", String(40)),
    _ts(),
)

trades = Table(
    "trades", md,
    Column("id", String(40), primary_key=True),  # our trade ID, also the Alpaca client_order_id stem
    Column("candidate_id", ForeignKey("candidates.id")),
    Column("ticker", String(12), nullable=False),
    Column("status", String(16), nullable=False),  # pending / open / closed / cancelled
    Column("qty", Float),
    Column("entry_price", Float),
    Column("entry_at", DateTime(timezone=True)),
    Column("exit_price", Float),
    Column("exit_at", DateTime(timezone=True)),
    Column("exit_reason", String(40)),
    Column("planned_exit_date", String(10)),  # ET date, YYYY-MM-DD
    Column("stop_price", Float),
    Column("target_price", Float),
    Column("pnl_usd", Float),
    Column("return_pct", Float),
    Column("spy_return_pct", Float),
    Column("win", Boolean),
    Column("reason", JSON, nullable=False),  # the full written reason (hard rule 6)
    Column("news_id", Integer),
    Column("source", String(80)),
    Column("event_type", String(40)),
    Column("sector", String(40)),
    Column("spy_entry", Float),
    Column("spy_exit", Float),
    Column("post_mortem", Text),
    _ts(),
)

orders = Table(
    "orders", md, _id(),
    Column("trade_id", ForeignKey("trades.id"), nullable=False),
    Column("client_order_id", String(48), unique=True, nullable=False),
    Column("alpaca_id", String(64)),
    Column("side", String(4), nullable=False),
    Column("type", String(20)),
    Column("qty", Float),
    Column("limit_price", Float),
    Column("status", String(24)),
    Column("filled_qty", Float),
    Column("filled_avg_price", Float),
    Column("raw", JSON),
    _ts(),
    Column("updated_at", DateTime(timezone=True)),
)

fills = Table(
    "fills", md, _id(),
    Column("trade_id", ForeignKey("trades.id"), nullable=False),
    Column("alpaca_activity_id", String(80), unique=True),
    Column("side", String(4)),
    Column("qty", Float),
    Column("price", Float),
    Column("filled_at", DateTime(timezone=True)),
)

position_snapshots = Table(
    "position_snapshots", md, _id(),
    Column("taken_at", DateTime(timezone=True), default=now_utc, nullable=False),
    Column("positions", JSON, nullable=False),
    Column("equity", Float),
    Column("cash", Float),
)

equity_daily = Table(
    "equity_daily", md, _id(),
    Column("date", String(10), unique=True, nullable=False),  # ET date
    Column("equity", Float, nullable=False),
    Column("cash", Float),
    Column("spy_close", Float),
)

config_versions = Table(
    "config_versions", md, _id(),
    Column("rules", JSON, nullable=False),
    Column("effective_at", DateTime(timezone=True), nullable=False),
    Column("source", String(40), nullable=False),  # default / email / manual
    Column("email_id", Integer),
)

rule_changes = Table(
    "rule_changes", md, _id(),
    Column("config_version_id", ForeignKey("config_versions.id")),
    Column("email_id", Integer),
    Column("changes", JSON, nullable=False),  # {field: [old, new]}
    Column("interpretation", Text),
    Column("clarifying_question", Text),
    _ts(),
)

emails_in = Table(
    "emails_in", md, _id(),
    Column("message_id", String(300), unique=True, nullable=False),
    Column("from_addr", String(300)),
    Column("subject", Text),
    Column("received_at", DateTime(timezone=True)),
    Column("body", Text),
    Column("auth_results", Text),
    Column("verdict", String(24)),  # applied / ignored / no_change / refused / error
    Column("why", Text),
    _ts(),
)

emails_out = Table(
    "emails_out", md, _id(),
    Column("kind", String(24), nullable=False),  # report / reply / alert
    Column("to_addr", String(300), nullable=False),
    Column("subject", Text),
    Column("body", Text),
    Column("report_date", String(10)),
    Column("sent", Boolean),
    Column("error", Text),
    _ts(),
    UniqueConstraint("kind", "report_date", name="one_report_per_day"),
)

llm_calls = Table(
    "llm_calls", md, _id(),
    Column("purpose", String(40)),
    Column("model", String(60)),
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("cost_usd", Float),  # actual cost (free tier = 0)
    Column("list_cost_usd", Float),  # what the same tokens would cost at paid prices
    Column("ok", Boolean),
    Column("error", Text),
    _ts(),
)

run_log = Table(
    "run_log", md, _id(),
    Column("job", String(40), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("ended_at", DateTime(timezone=True)),
    Column("status", String(12)),  # running / ok / error / skipped
    Column("detail", Text),
)

shadow_portfolio = Table(
    "shadow_portfolio", md, _id(),
    Column("date", String(10), unique=True, nullable=False),  # ET date
    Column("ticker", String(12)),
    Column("candidate_id", Integer),
    Column("open_price", Float),
    Column("close_price", Float),
    Column("equity_start", Float, nullable=False),
    Column("equity_end", Float),
)

ticker_meta = Table(
    "ticker_meta", md,
    Column("ticker", String(12), primary_key=True),
    Column("cik", String(12)),
    Column("name", Text),
    Column("sic", String(8)),
    Column("sector", String(40)),
    Column("updated_at", DateTime(timezone=True), default=now_utc),
)

translations = Table(
    "translations", md, _id(),
    Column("key", String(64), nullable=False),  # hash of the English text
    Column("lang", String(8), nullable=False),
    Column("text", Text, nullable=False),
    UniqueConstraint("key", "lang", name="one_translation"),
)

locks = Table(
    "locks", md,
    Column("name", String(40), primary_key=True),
    Column("holder", String(64)),
    Column("expires_at", DateTime(timezone=True), nullable=False),
)

alerts = Table(
    "alerts", md, _id(),
    Column("key", String(120), unique=True, nullable=False),  # one alert per problem per day
    Column("text", Text),
    _ts(),
)

trust_history = Table(
    "trust_history", md, _id(),
    Column("source", String(80), nullable=False),
    Column("trade_id", String(40)),
    Column("alpha", Float),
    Column("beta", Float),
    Column("trust", Float),
    Column("win", Boolean),
    _ts(),
)


def make_engine(url: str) -> Engine:
    eng = create_engine(url, future=True, pool_pre_ping=True)
    if url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _pragma(conn, _):  # WAL lets the dashboard read while a job writes
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
    return eng


def init_db(eng: Engine) -> None:
    """Create missing tables and seed the default rule version. Safe to run on every start.

    shortcut: create_all only adds new tables, never alters columns; add numbered migrations if a column changes after go-live.
    """
    from .config import Rules

    md.create_all(eng)
    with eng.begin() as c:
        if c.execute(select(config_versions.c.id).limit(1)).first() is None:
            c.execute(insert(config_versions).values(
                rules=Rules().model_dump(mode="json"), effective_at=now_utc(), source="default"))
