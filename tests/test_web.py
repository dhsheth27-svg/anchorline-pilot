from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from anchorline import web
from anchorline.config import Rules
from anchorline.db import (candidates, config_versions, emails_in, emails_out, equity_daily, init_db, llm_calls, md,
                           news_items, orders, position_snapshots, rule_changes, run_log, shadow_portfolio, sources,
                           trades, trust_history)

FAKE_SECRET = "FAKE-ALPACA-SECRET-zz9"
SNAPSHOT = "PRIVATE ARTICLE SNAPSHOT TEXT 77"
PAGES = ["/", "/karthik", "/karthik?stage=risk", "/owner", "/family/7", "/family/7?lang=ta", "/rules", "/report",
         "/export/trades.csv", "/export/candidates.csv", "/export/emails.csv"]
NOW = datetime.now(timezone.utc)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/web.db")
    monkeypatch.setenv("ALPACA_SECRET_KEY", FAKE_SECRET)
    monkeypatch.setenv("TICK_SECRET", "tick-secret")
    monkeypatch.setattr(web, "_engine", None)

    def no_network(*a, **k):
        raise RuntimeError("no network in tests")
    monkeypatch.setattr(web, "price_bars", no_network)
    md.create_all(web.get_engine())  # tables only: the "empty database" case
    return TestClient(web.app)


def seed(eng):
    init_db(eng)
    t0 = NOW - timedelta(days=2)
    with eng.begin() as c:
        c.execute(insert(news_items).values(id=1, source="businesswire", url="https://example.com/a", headline="ABC wins big contract",
                                            published_at=t0 - timedelta(hours=2), tickers=["ABC"], dedup_hash="h1",
                                            snapshot=SNAPSHOT, archive_url="https://web.archive.org/x"))
        c.execute(insert(candidates).values(
            id=1, news_id=1, ticker="ABC", event_type="contract_win", direction="up", materiality=4, confidence=0.7,
            expected_move_pct=4.0, horizon_days=2, quoted_evidence="a $2bn contract", reasoning="Big for its size.",
            risks="Execution", source_trust=0.55, final_score=0.4, status="traded", stage="traded", run_date="2026-12-14",
            source="businesswire", sector="Industrials", devil=dict(strongest_case_against="Priced in", key_risk="Fade", verdict="proceed"),
            checklist=[dict(rule="max position", value=0.05, limit=0.10, ok=True)],
            sizing=dict(base=5000, trust_x=1.1, caps=dict(cash=9000), size=4800), market=dict(price=50.0, atr_pct=0.02),
            trade_id="AL-261214-ABC"))
        c.execute(insert(candidates).values(id=2, news_id=1, ticker="XYZ", status="rejected", stage="risk", run_date="2026-12-14",
                                            reject_reason="spread too wide", final_score=0.35))
        c.execute(insert(trades).values(
            id="AL-261214-ABC", candidate_id=1, ticker="ABC", status="closed", qty=96, entry_price=50.0, entry_at=t0,
            exit_price=52.0, exit_at=t0 + timedelta(days=1), exit_reason="target", pnl_usd=192.0, return_pct=0.04,
            spy_return_pct=0.01, win=True, news_id=1, source="businesswire", event_type="contract_win", sector="Industrials",
            reason=dict(headline="ABC wins big contract", url="https://example.com/a", quote="a $2bn contract",
                        source="businesswire", source_trust=0.55, why="Big for its size.", score=0.4, threshold=0.3),
            post_mortem="Worked as expected."))
        c.execute(insert(trades).values(id="AL-261215-DEF", ticker="DEF", status="open", qty=10, entry_price=20.0,
                                        entry_at=NOW - timedelta(days=1), reason={}))
        c.execute(insert(orders).values(trade_id="AL-261214-ABC", client_order_id="AL-261214-ABC-B", alpaca_id="alp-1",
                                        side="buy", type="limit", qty=96, limit_price=50.2, status="filled", filled_avg_price=50.0))
        c.execute(insert(emails_in).values(message_id="m1", from_addr="karthik@school.example", subject="Pause energy",
                                           received_at=NOW, body="SECRET EMAIL BODY", verdict="applied", why="clear request"))
        cv = c.execute(insert(config_versions).values(rules={**Rules().model_dump(mode="json"), "max_holding_days": 2},
                                                      effective_at=NOW, source="email", email_id=1)).inserted_primary_key[0]
        c.execute(insert(rule_changes).values(config_version_id=cv, email_id=1, changes={"max_holding_days": [3, 2]},
                                              interpretation="Hold at most 2 days"))
        c.execute(insert(sources).values(name="businesswire", alpha=3, beta=2))
        c.execute(insert(trust_history).values(source="businesswire", trade_id="AL-261214-ABC", alpha=3, beta=2, trust=0.6, win=True))
        c.execute(insert(llm_calls).values(purpose="classify", model="gemini", cost_usd=0, list_cost_usd=0.01, ok=True))
        for i, d in enumerate(["2026-12-14", "2026-12-15"]):
            c.execute(insert(equity_daily).values(date=d, equity=100_000 + 200 * i, cash=50_000, spy_close=600 + i))
            c.execute(insert(shadow_portfolio).values(date=d, ticker="ABC", open_price=50, close_price=49,
                                                      equity_start=100_000 - 2000 * i, equity_end=98_000 - 2000 * i))
        c.execute(insert(position_snapshots).values(equity=100_200, cash=60_000, positions=[
            dict(ticker="DEF", qty=10, market_value=200.0, pct=0.002, sector="Tech", unrealized_pl=5.0)]))
        c.execute(insert(run_log).values(job="tick", started_at=NOW - timedelta(minutes=3), ended_at=NOW - timedelta(minutes=2), status="ok"))
        c.execute(insert(emails_out).values(kind="final_report", to_addr="x@example.com", subject="Final report",
                                            body="The pilot is done.", report_date="2026-12-19"))


def check_pages(client):
    for p in PAGES:
        r = client.get(p)
        assert r.status_code == 200, p
        assert FAKE_SECRET not in r.text and SNAPSHOT not in r.text, p


def test_empty_database(client):
    check_pages(client)
    assert "No successful run" in client.get("/").text
    assert "published on Sat 19 Dec" in client.get("/report").text


def test_seeded_database(client):
    seed(web.get_engine())
    check_pages(client)
    r = client.get("/trade/AL-261214-ABC")
    assert r.status_code == 200 and "Chart unavailable" in r.text and "AL-261214-ABC-B" in r.text
    assert FAKE_SECRET not in r.text and SNAPSHOT not in r.text and "SECRET EMAIL BODY" not in client.get("/karthik").text
    assert "SECRET EMAIL BODY" not in client.get("/export/emails.csv").text
    k = client.get("/karthik").text
    assert "spread too wide" in k and "Hold at most 2 days" in k
    assert "spread too wide" not in client.get("/karthik?stage=devil").text
    assert "The pilot is done." in client.get("/report").text
    assert "Running normally" in client.get("/rules").text


def test_trade_chart_renders_with_bars(client, monkeypatch):
    seed(web.get_engine())
    t0 = NOW - timedelta(days=2)
    monkeypatch.setattr(web, "price_bars", lambda tk, s, e: [(t0 + timedelta(minutes=5 * i), 50 + i / 10) for i in range(300)])
    r = client.get("/trade/AL-261214-ABC")
    assert r.status_code == 200 and 'id="price"' in r.text


def test_unknown_trade_and_family_404(client):
    assert client.get("/trade/unknown").status_code == 404
    assert client.get("/family/99").status_code == 404


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["db"] == "ok" and r.json()["ok"] is False  # no runs yet
    seed(web.get_engine())
    j = client.get("/health").json()
    assert j["ok"] is True and j["last_job"] == "tick" and j["last_ok_run_minutes_ago"] <= 3


def test_health_503_when_db_down(client, monkeypatch):
    monkeypatch.setattr(web, "_engine", web.make_engine("sqlite:////nonexistent-dir/x.db"))
    assert client.get("/health").status_code == 503


def test_tick_requires_secret(client, monkeypatch):
    assert client.get("/api/tick").status_code == 401
    assert client.post("/api/tick?key=wrong").status_code == 401
    assert client.post("/api/tick", headers={"Authorization": "Bearer wrong"}).status_code == 401
    monkeypatch.setenv("TICK_SECRET", "")
    assert client.get("/api/tick?key=").status_code == 401


def test_tick_runs_with_secret(client, monkeypatch):
    import sys
    import types
    monkeypatch.setitem(sys.modules, "anchorline.jobs", types.SimpleNamespace(tick=lambda: {"ran": ["news"]}))
    assert client.post("/api/tick", headers={"Authorization": "Bearer tick-secret"}).json() == {"ran": ["news"]}
    assert client.get("/api/tick?key=tick-secret").status_code == 200
