"""A cash trim belongs to one placement attempt; it must not outlive one that failed.

`_apply_cash_cap` shrinks the row itself, and a post-only reject or a venue error used to leave it
shrunk and queued. The next attempt then measured both its trim and the 50% partial-rung floor
against the shrunken size, so a rung could be bought at a sliver of its plan in floor-sized steps.
"""

from __future__ import annotations

import pytest

from app import execution, orders
from app.config import settings
from app.models import PENDING, AuditLog, KssSession, PendingOrder

_Q = 10.0
_P = 90.0


@pytest.fixture
def venue(monkeypatch):
    """Live-maker venue replaying `answer` (a result dict, or an exception to raise)."""
    state = {"answer": {"raw_id": None, "status": "rejected"}, "sizes": []}

    def _place(pair, side, qty, price, order_type, maker_orders=None, client_order_id=None):
        state["sizes"].append(round(qty, 3))
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    orders.reset_rung_starved_alert_state()
    monkeypatch.setattr(execution, "live_enabled", lambda: True)
    monkeypatch.setattr(execution, "place_live_order", _place)
    monkeypatch.setattr("app.data.providers.live_provider",
                        lambda: type("P", (), {"pair": staticmethod(lambda s: f"{s}/USDT")})())
    monkeypatch.setattr(orders, "get_current_prices", lambda syms: dict.fromkeys(syms, 100.0))
    monkeypatch.setattr(settings, "maker_orders", True)
    monkeypatch.setattr(settings, "auto_trade", True)
    monkeypatch.setattr(settings, "live_max_order_notional", 1e6)
    monkeypatch.setattr(settings, "cash_floor_usd", 0.0)
    monkeypatch.setattr(settings, "kss_partial_rung_min_pct", 50.0)
    yield state
    orders.reset_rung_starved_alert_state()


def _rung(db) -> PendingOrder:
    row = KssSession(symbol="SOL", entry_price=100.0, distance_pct=2.0, max_waves=5,
                     isolated_fund=2000.0, tp_pct=5.0, timeout_x_min=60_000, gap_y_min=0,
                     status="active", current_wave=0, avg_price=100.0, total_filled_qty=1.0,
                     total_cost=100.0)
    db.add(row)
    db.flush()
    order = PendingOrder(symbol="SOL", side="BUY", order_type="LIMIT", quantity=_Q, price=_P,
                         source="kss", source_ref=f"pyramid:{row.id}:wave:1", status=PENDING)
    db.add(order)
    db.commit()
    return order


def _trims(db) -> int:
    return db.query(AuditLog).filter(AuditLog.action == "partial_fill_cash").count()


@pytest.mark.parametrize("answer", [{"raw_id": None, "status": "rejected"}, RuntimeError("-1013")])
def test_a_failed_resting_placement_restores_the_plan(db, monkeypatch, venue, answer):
    order = _rung(db)
    venue["answer"] = answer
    monkeypatch.setattr(settings, "account_equity", 550.0)   # funds ~61%
    orders.sync_resting_orders(db)
    monkeypatch.setattr(settings, "account_equity", 350.0)   # ~39% of the PLAN: below the floor
    orders.sync_resting_orders(db)

    db.expire_all()
    assert order.quantity == _Q
    assert len(venue["sizes"]) == 1       # the second slice was refused, not measured against 61%
    assert _trims(db) == 0                # nothing was bought, so nothing says so

    monkeypatch.setattr(settings, "account_equity", 10_000.0)
    orders.sync_resting_orders(db)
    assert venue["sizes"][-1] == _Q       # cash came back: the full rung goes out


def test_a_placed_slice_keeps_its_trimmed_size(db, monkeypatch, venue):
    order = _rung(db)
    venue["answer"] = {"raw_id": "R1", "status": "open"}
    monkeypatch.setattr(settings, "account_equity", 550.0)
    orders.sync_resting_orders(db)
    db.expire_all()
    assert order.exchange_order_id == "R1"
    assert round(order.quantity, 3) == venue["sizes"][0] < _Q
    assert _trims(db) == 1


def test_a_failed_synchronous_execution_restores_the_plan(db, monkeypatch, venue):
    """Same leak on the approve path (live with the maker model off)."""
    order = _rung(db)
    venue["answer"] = RuntimeError("-1013")
    monkeypatch.setattr(settings, "maker_orders", False)
    monkeypatch.setattr(settings, "account_equity", 550.0)
    with pytest.raises(RuntimeError):
        orders.approve_order(db, order.id, reviewer="auto-trader")
    db.expire_all()
    assert venue["sizes"][0] < _Q
    assert (order.quantity, order.status) == (_Q, PENDING)
    assert _trims(db) == 0
