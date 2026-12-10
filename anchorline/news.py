"""News intake (brief section 5).

Sources, and why each is followed (also in the README):
- alpaca (Benzinga feed via Alpaca News API): free with the account, ticker-tagged, has URLs. Primary feed.
- sec_8k (SEC EDGAR current 8-K filings): the company's own legal disclosure. Used mainly to corroborate a
  press release; an 8-K alone rarely has enough detail to trade on.
- globenewswire / businesswire / prnewswire (RSS): companies publish results and deals here first.

Every item is stored once per source. `story_hash` (normalised headline) groups the same story across
sources: the story is classified once, and the number of independent sources carrying it is the corroboration.
"""
from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import feedparser
import httpx
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .db import news_items, now_utc

BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"

WIRES = {
    "globenewswire": "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies",
    "businesswire": "https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeGVtRWA==",
    "prnewswire": "https://www.prnewswire.com/rss/news-releases-list.rss",
}
US_EXCHANGES = r"(?:NYSE American|NYSE Arca|NYSE|Nasdaq|NASDAQ|AMEX|Cboe)"
TICKER_RE = re.compile(rf"\(\s*{US_EXCHANGES}\s*:\s*([A-Z]{{1,5}}(?:\.[A-Z])?)\s*\)")
TAG_RE = re.compile(rf"^{US_EXCHANGES}:([A-Z]{{1,5}}(?:\.[A-Z])?)$")
# 8-K items worth reading (results, material agreements, M&A, other events)
EDGAR_ITEMS = ("1.01", "2.01", "2.02", "7.01", "8.01")

def norm(headline: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", html.unescape(headline).lower()).strip()


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def item(source, url, headline, published_at, tickers, excerpt="", provider_id=None, kind="news"):
    headline = html.unescape(headline or "").strip()
    return dict(
        source=source, provider_id=provider_id, url=url, headline=headline, published_at=published_at,
        tickers=sorted({t.upper() for t in tickers}), excerpt=_text(excerpt)[:2000], kind=kind,
        story_hash=sha(norm(headline)), dedup_hash=sha(f"{source}|{norm(headline)}"),
    )


def _text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


# ---------- fetchers ----------

def fetch_alpaca(news_client, since: datetime, limit_pages: int = 10) -> list[dict]:
    from alpaca.data.requests import NewsRequest

    out, token = [], None
    for _ in range(limit_pages):
        resp = news_client.get_news(NewsRequest(start=since, limit=50, page_token=token, include_content=False))
        for n in resp.data.get("news", []):
            out.append(item(n.source or "alpaca", n.url, n.headline, n.created_at, n.symbols or [], n.summary or "",
                            provider_id=f"alpaca:{n.id}", kind="press_release" if _is_wire(n.source) else "news"))
        token = getattr(resp, "next_page_token", None)
        if not token:
            break
    return out


def _is_wire(src: str | None) -> bool:
    return bool(src) and any(w in src.lower() for w in ("newswire", "businesswire", "accesswire", "globe"))


def fetch_wires(since: datetime, http: httpx.Client) -> list[dict]:
    out = []
    for name, url in WIRES.items():
        try:
            f = feedparser.parse(http.get(url, headers={"User-Agent": BROWSER_UA}, timeout=20).content)
        except httpx.HTTPError:
            continue  # one dead feed never blocks the others
        for e in f.entries:
            pub = _rss_time(e)
            if not pub or pub < since:
                continue
            tickers = {m.group(1) for m in TICKER_RE.finditer(e.get("title", "") + " " + e.get("summary", ""))}
            tickers |= {m.group(1) for t in e.get("tags", []) if (m := TAG_RE.match(t.get("term") or ""))}
            out.append(item(name, e.link, e.title, pub, tickers, e.get("summary", ""), kind="press_release"))
    return out


def _rss_time(e) -> datetime | None:
    if e.get("published_parsed"):
        return datetime(*e.published_parsed[:6], tzinfo=timezone.utc)
    try:
        return parsedate_to_datetime(e.get("published", "")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


_CIK_MAP: dict[str, str] = {}


def cik_to_ticker(http: httpx.Client, ua: str) -> dict[str, str]:
    if not _CIK_MAP:
        r = http.get("https://www.sec.gov/files/company_tickers.json", headers={"User-Agent": ua}, timeout=30)
        r.raise_for_status()
        for v in r.json().values():
            _CIK_MAP.setdefault(str(v["cik_str"]).zfill(10), v["ticker"].upper())
    return _CIK_MAP


def fetch_edgar(since: datetime, http: httpx.Client, ua: str) -> list[dict]:
    """Latest 8-K filings. SEC asks for a descriptive User-Agent with a contact email and <=10 requests/s;
    one sweep makes at most 3 requests."""
    if not ua:
        return []
    ciks = cik_to_ticker(http, ua)
    r = http.get("https://www.sec.gov/cgi-bin/browse-edgar", headers={"User-Agent": ua}, timeout=30, params=dict(
        action="getcurrent", type="8-K", company="", dateb="", owner="include", start=0, count=100, output="atom"))
    r.raise_for_status()
    out = []
    for e in feedparser.parse(r.text).entries:
        m = re.search(r"\((\d{10})\)", e.title)
        pub = _rss_time({"published_parsed": e.get("updated_parsed")}) if e.get("updated_parsed") else None
        if not m or not pub or pub < since or m.group(1) not in ciks:
            continue
        summary = _text(e.get("summary", ""))
        items = re.findall(r"Item (\d\.\d\d)", summary)
        if not any(i in EDGAR_ITEMS for i in items):
            continue
        company = re.sub(r"^8-K(?:/A)? - ", "", e.title.split(" (")[0])
        out.append(item("sec_8k", e.link, f"{company} 8-K: Items {', '.join(items)}", pub, [ciks[m.group(1)]],
                        summary, kind="filing"))
    return out


# ---------- storage ----------

def store(eng, items: list[dict]) -> int:
    """Insert new items; returns how many were new. Same story from another source is kept (corroboration)."""
    if not items:
        return 0
    ins = pg_insert if eng.dialect.name == "postgresql" else sqlite_insert
    new = 0
    with eng.begin() as c:
        for it in items:
            res = c.execute(ins(news_items).values(**it, fetched_at=now_utc()).on_conflict_do_nothing(
                index_elements=["dedup_hash"]))
            new += res.rowcount or 0
    return new


def corroboration(conn, story_hash: str, ticker: str, published_at: datetime) -> list[str]:
    """Independent sources carrying this story: same headline anywhere, or a filing/press release on the
    same ticker within 24 hours."""
    lo, hi = published_at - timedelta(hours=24), published_at + timedelta(hours=24)
    rows = conn.execute(select(news_items.c.source, news_items.c.kind, news_items.c.tickers, news_items.c.story_hash)
                        .where(news_items.c.published_at.between(lo, hi))).all()
    srcs = {r.source for r in rows if r.story_hash == story_hash}
    srcs |= {r.source for r in rows if r.kind in ("filing", "press_release") and ticker in (r.tickers or [])}
    return sorted(srcs)


def corroboration_factor(sources: list[str]) -> float:
    """Single unverified source: small penalty. Each extra source: boost. A filing backing it: bigger boost."""
    n = len(set(sources))
    f = 0.9 if n <= 1 else min(1.0 + 0.05 * (n - 1), 1.15)
    if "sec_8k" in sources and n > 1:
        f = min(f + 0.05, 1.2)
    return round(f, 3)


# ---------- link check and archive ----------

def page_text(raw_html: str) -> str:
    raw_html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw_html)
    return _text(raw_html)


def check_link(http: httpx.Client, url: str) -> tuple[bool, str]:
    """Does the link open? Returns (ok, page_text). 401/403/429 mean the site blocks bots, not people,
    so they count as open; 404/410/5xx and network errors do not."""
    try:
        r = http.get(url, headers={"User-Agent": BROWSER_UA}, timeout=15, follow_redirects=True)
    except httpx.HTTPError:
        return False, ""
    if r.status_code < 400:
        return True, page_text(r.text)[:20000]
    return r.status_code in (401, 403, 429), ""


def check_links(eng, http: httpx.Client, ids: list[int]) -> dict[int, bool]:
    out = {}
    with eng.begin() as c:
        for nid in ids:
            row = c.execute(select(news_items.c.url, news_items.c.url_ok).where(news_items.c.id == nid)).first()
            if row is None:
                continue
            ok, text = check_link(http, row.url)
            vals = dict(url_ok=ok, url_checked_at=now_utc())
            if text:
                vals["snapshot"] = text
            c.execute(update(news_items).where(news_items.c.id == nid).values(**vals))
            out[nid] = ok
    return out


def archive(http: httpx.Client, url: str) -> str | None:
    """Ask archive.org to save the page. Never raises: a failed archive is retried later and never blocks a trade."""
    try:
        r = http.get(f"https://web.archive.org/save/{url}", timeout=45, follow_redirects=True,
                     headers={"User-Agent": BROWSER_UA})
        if r.status_code < 400 and "/web/" in str(r.url):
            return str(r.url)
        a = http.get("https://archive.org/wayback/available", params={"url": url}, timeout=15).json()
        snap = (a.get("archived_snapshots") or {}).get("closest") or {}
        return snap.get("url") if snap.get("available") else None
    except (httpx.HTTPError, ValueError):
        return None
