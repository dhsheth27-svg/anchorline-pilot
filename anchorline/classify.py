"""Model prompts and output schemas: news classification, devil's advocate, post-mortem.

The model proposes; code decides. Every field is re-checked in code after the call (see `check_classification`).
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .config import EVENT_TYPES
from .llm import data_block
from .news import norm

EventType = Literal[tuple(EVENT_TYPES)]  # type: ignore[valid-type]


class Classification(BaseModel):
    ref: int = Field(description="the ref number of the news item")
    ticker: str
    event_type: EventType
    direction: Literal["long", "none"]
    materiality: int = Field(ge=1, le=5)
    confidence: float = Field(ge=0, le=1)
    expected_move_pct: float = Field(description="expected % move over the horizon, e.g. 4.0 for +4%")
    horizon_days: int = Field(ge=1, le=3)
    quoted_evidence: str = Field(description="a short exact quote from the item that shows the event")
    reasoning: str = Field(description="2-4 sentences: why this should move the stock")
    risks: str


class ClassificationBatch(BaseModel):
    items: list[Classification]


CLASSIFY_SYSTEM = f"""You are an equity event analyst at a cautious family office. For each news item, identify the single
company event that matters for a 1-3 day long-only trade in that company's US-listed stock.

Event types: {", ".join(EVENT_TYPES)}.
- direction "long" only if the event should push the stock UP over 1-3 days; otherwise "none".
- materiality 1-5: 1 = noise (minor PR, conference appearance), 3 = clearly price-relevant, 5 = transformative.
- confidence 0-1: how sure you are the stock rises over the horizon, given only this item. Be calibrated:
  most items deserve under 0.6. Roundups, previews, "stocks to watch", opinion and old news are "other", materiality 1.
- expected_move_pct: realistic % move for this company and event (not the best case).
- quoted_evidence: copy a short phrase EXACTLY from the item text.
- Use only the item. If the ticker in the item is not the company the event is about, use direction "none".
Return one entry per item, with the item's ref and one of its listed tickers."""


def classify_prompt(items: list[dict]) -> str:
    parts = []
    for it in items:
        parts.append(data_block(f"ref={it['ref']}", f"tickers: {', '.join(it['tickers'])}\nsource: {it['source']}\n"
                                f"published: {it['published_at']:%Y-%m-%d %H:%M} UTC\nheadline: {it['headline']}\n"
                                f"text: {it.get('excerpt') or ''}"))
    return "Classify these news items:\n\n" + "\n\n".join(parts)


def check_classification(c: Classification, item: dict) -> tuple[Classification | None, str]:
    """Code-side validation. Returns (classification, problem). A bad ticker drops the result; a quote that is
    not in the text is replaced by the headline, which is an exact quote by definition."""
    if c.ticker.upper() not in item["tickers"]:
        return None, f"model named {c.ticker}, not one of the item's tickers"
    c.ticker = c.ticker.upper()
    text = norm(item["headline"] + " " + (item.get("excerpt") or ""))
    if not c.quoted_evidence.strip() or norm(c.quoted_evidence) not in text:
        c.quoted_evidence = item["headline"]
    c.expected_move_pct = max(min(c.expected_move_pct, 30.0), -30.0)
    return c, ""


class DevilsAdvocate(BaseModel):
    strongest_case_against: str = Field(description="the strongest argument that this trade loses money")
    key_risk: str
    verdict: Literal["proceed", "reduce", "reject"]


DEVIL_SYSTEM = """You are the risk committee's devil's advocate. A colleague proposes a 1-3 day long trade on a news event.
Argue the strongest honest case AGAINST it: already priced in, weak or stale evidence, one-off item, sector or
market headwinds, deal/dilution risk, a source that may be wrong. Then give a verdict:
- "reject" if the case against is stronger than the case for,
- "reduce" if the trade is reasonable but the risks justify half size,
- "proceed" if the case for clearly wins.
"A trade without a good reason is worse than no trade." Do not invent facts beyond the data given."""


def devil_prompt(cand: dict, news: dict, market: dict) -> str:
    return "\n\n".join([
        data_block("news", f"source: {news['source']}\nheadline: {news['headline']}\ntext: {news.get('excerpt') or ''}"),
        data_block("proposal", f"ticker: {cand['ticker']}\nevent: {cand['event_type']}\nexpected move: "
                   f"{cand['expected_move_pct']}% over {cand['horizon_days']} day(s)\nreasoning: {cand['reasoning']}\n"
                   f"risks noted: {cand['risks']}"),
        data_block("market", "\n".join(f"{k}: {v}" for k, v in market.items())),
    ])


class PostMortem(BaseModel):
    text: str = Field(description="2-3 sentences: what we expected vs what happened")
    verdict: Literal["thesis_right", "thesis_wrong", "lucky", "unlucky"]


POSTMORTEM_SYSTEM = """You review a closed trade using only the stored data given. In 2-3 plain sentences say what the
system expected, what happened (stock vs SPY), and whether the thesis was right, wrong, or the result was lucky
(thesis wrong but made money) or unlucky (thesis sound but lost to market moves). Use only the numbers given."""
