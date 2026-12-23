"""The cycle that queues an exit also fills it.

`auto_fill_due_orders` dropped every order of an ended session. That filter exists to stop a freed
rung being BOUGHT into a dead session, but a deadline (or stop) close marks the session STOPPED as
it queues the SELL — so the exit was dropped too, and waited for the 90s guard to rescue it, or
for ever with the guard off (`kss_exit_check_sec=0`).
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app import execution, orders
from app.clock import utcnow
from app.config import settings
from app.kss import service
from app.models import EXECUTED, PENDING, Fill, KssSession, PendingOrder, Position

_INFO = {"minQty": 0.001, "stepSize": 0.001, "minNotional": 5.0, "maxQty": 1e9}


@pytest.fixture(autouse=True)
def _market(monkeypatch):
    monkeypatch.setattr(execution, "live_enabled", lambda: False)
    for mod in ("app.market", "app.orders", "app.portfolio", "app.kss.pyramid"):
        monkeypatch.setattr(f"{mod}.get_current_prices",
                            lambda syms, **k: dict.fromkeys(syms, 100.0))
    monkeypatch.setattr("app.market.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr("app.kss.pyramid.get_exchange_info", lambda s: _INFO)


def _held_session(db, **kw) -> KssSession:
    fields = {"symbol": "SOL", "entry_price": 100.0, "distance_pct": 2.0, "max_waves": 5,
              "isolated_fund": 2000.0, "tp_pct": 5.0, "timeout_x_min": 60_000, "gap_y_min": 0,
              "status": "active", "current_wave": 0, "avg_price": 100.0, "total_filled_qty": 3.0,
              "total_cost": 300.0, "first_wave_usd": 100.0, **kw}
    row = KssSession(**fields)
    db.add(row)
    db.add(Position(symbol="SOL", quantity=3.0, avg_entry_price=100.0, total_cost=300.0))
    db.commit()
    return row


@pytest.mark.parametrize("touch", [True, False])
def test_a_deadline_exit_fills_in_the_cycle_that_queued_it(db, monkeypatch, touch):
    monkeypatch.setattr(settings, "paper_fill_touch_1m", touch)
    row = _held_session(db, deadline_at=utcnow() - timedelta(days=1))
    assert service.sweep_deadlines(db) == [row.id]
    order = db.query(PendingOrder).one()
    assert (row.status, order.source_ref) == ("stopped", f"pyramid:{row.id}:deadline")

    assert orders.auto_fill_due_orders(db) == [order.id]

    db.expire_all()
    assert order.status == EXECUTED
    assert db.query(Position).one().quantity == 0.0


def test_a_rung_of_an_ended_session_is_still_never_bought(db, monkeypatch):
    monkeypatch.setattr(settings, "paper_fill_touch_1m", False)
    row = _held_session(db, status="stopped")
    db.add(PendingOrder(symbol="SOL", side="BUY", order_type="LIMIT", quantity=1.0, price=101.0,
                        source="kss", source_ref=f"pyramid:{row.id}:wave:1", status=PENDING))
    db.commit()
    assert orders.auto_fill_due_orders(db) == []
    assert db.query(Fill).count() == 0
