from types import SimpleNamespace

from alpaca.common.exceptions import APIError
from sqlalchemy import func, insert, select

from anchorline.db import init_db, make_engine, orders, trades
from anchorline.execution import submit_entry


class Fake:
    def __init__(self, known=()):
        self.known, self.submitted = set(known), []

    def get_order_by_client_id(self, coid):
        if coid in self.known:
            return SimpleNamespace(id="x", status="new")
        raise APIError('{"code": 40410000, "message": "order not found"}')

    def submit_order(self, req):
        self.submitted.append(req.client_order_id)
        self.known.add(req.client_order_id)
        return SimpleNamespace(id=f"id-{req.client_order_id}", status="new", model_dump=lambda mode=None: {})


def eng(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(e)
    with e.begin() as c:
        c.execute(insert(trades).values(id="AL-261214-ABC", ticker="ABC", status="pending", reason={}))
    return e


def test_duplicate_client_order_id_blocked_by_our_database(tmp_path):
    e, f = eng(tmp_path), Fake()
    assert submit_entry(f, e, "AL-261214-ABC", "ABC", 10, 50.0) == "placed"
    assert submit_entry(f, e, "AL-261214-ABC", "ABC", 10, 50.0).startswith("duplicate")  # re-run job
    assert f.submitted == ["AL-261214-ABC-B"]
    with e.connect() as c:
        assert c.execute(select(func.count()).select_from(orders)).scalar() == 1


def test_duplicate_client_order_id_blocked_by_broker(tmp_path):
    # our database lost the row (e.g. a crash after sending), but Alpaca has the order
    f = Fake(known={"AL-261214-ABC-B"})
    assert submit_entry(f, eng(tmp_path), "AL-261214-ABC", "ABC", 10, 50.0).startswith("duplicate")
    assert f.submitted == []


def test_alpaca_enum_sides_are_recognised():
    # Alpaca enums print as 'OrderSide.SELL'; a case-sensitive check once made every protected position look bare
    from alpaca.trading.enums import OrderSide, OrderType
    from anchorline.execution import _has_open_sell, _v
    assert _v(OrderSide.SELL) == "sell" and _v(OrderType.STOP) == "stop" and _v("filled") == "filled"

    class C:
        def get_orders(self, req):
            return [SimpleNamespace(side=OrderSide.SELL)]
    assert _has_open_sell(C(), "NET")


def test_one_failing_trade_does_not_block_reconcile_of_others(tmp_path):
    from anchorline.execution import sync
    e = eng(tmp_path)  # holds pending trade AL-261214-ABC
    with e.begin() as c:
        c.execute(insert(trades).values(id="AL-261214-BAD", ticker="BAD", status="pending", reason={}))

    class C:
        def get_all_positions(self):
            return []

        def get_order_by_client_id(self, coid):
            if coid.startswith("AL-261214-BAD"):
                raise RuntimeError("broker hiccup")
            raise APIError('{"message": "order not found"}')
    notes = sync(C(), e)
    assert any("BAD: reconcile failed" in n for n in notes)  # reported, and ABC was still processed without error
