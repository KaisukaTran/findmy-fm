"""One rung, several venue fills: the wave row must add them up.

`handle_fill_event` is called once per booked delta and used to OVERWRITE `filled_qty`, so a 2.0
rung that filled 1.4 + 0.6 was recorded as 0.6 — 30%, below `kss_partial_rung_min_pct` — and the
session lost that rung's take-profit step although it had bought all of it.
"""

from __future__ import annotations

import pytest

from app import execution, orders
from app.config import settings
from app.kss import service
from app.models import EXECUTED, PENDING, KssSession, KssWave, PendingOrder, Position

_INFO = {"minQty": 0.001, "stepSize": 0.001, "minNotional": 5.0, "maxQty": 1e9}


@pytest.fixture(autouse=True)
def _market(monkeypatch):
    monkeypatch.setattr(execution, "live_enabled", lambda: True)
    monkeypatch.setattr(settings, "maker_orders", True)
    for mod in ("app.market", "app.orders", "app.portfolio", "app.kss.pyramid"):
        monkeypatch.setattr(f"{mod}.get_current_prices",
                            lambda syms, **k: dict.fromkeys(syms, 98.0))
    monkeypatch.setattr("app.market.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr("app.kss.pyramid.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr(settings, "kss_tp_step_per_rung_pct", 1.0)
    monkeypatch.setattr(settings, "kss_partial_rung_min_pct", 50.0)


@pytest.fixture
def rung(db):
    """A session holding wave 0 (1 @ 100) with wave 1 (2 @ 98) resting on the venue."""
    row = KssSession(symbol="SOL", entry_price=100.0, distance_pct=2.0, max_waves=5,
                     isolated_fund=2000.0, tp_pct=5.0, timeout_x_min=60_000, gap_y_min=0,
                     status="active", current_wave=1, avg_price=100.0, total_filled_qty=1.0,
                     total_cost=100.0, first_wave_usd=100.0)
    db.add(row)
    db.add(Position(symbol="SOL", quantity=1.0, avg_entry_price=100.0, total_cost=100.0))
    db.flush()
    order = PendingOrder(symbol="SOL", side="BUY", order_type="LIMIT", quantity=2.0, price=98.0,
                         source="kss", source_ref=f"pyramid:{row.id}:wave:1", status=PENDING,
                         exchange_order_id="B1", exchange_status="open")
    db.add(order)
    db.flush()
    db.add_all([
        KssWave(session_id=row.id, wave_num=0, quantity=1.0, target_price=100.0, status="filled",
                filled_qty=1.0, filled_price=100.0),
        KssWave(session_id=row.id, wave_num=1, quantity=2.0, target_price=98.0, status="sent",
                pending_order_id=order.id),
    ])
    db.commit()
    return row, order


def _venue_says(db, order, filled: float, average: float, status: str = "open") -> None:
    orders._book_delta(db, order, {"status": status, "filled": filled, "average": average,
                                   "raw_id": "B1"})
    db.commit()
    db.expire_all()


def test_pieces_of_one_rung_add_up_and_a_replayed_status_does_not(db, rung):
    row, order = rung
    _venue_says(db, order, 1.4, 98.0)
    _venue_says(db, order, 1.4, 98.0)             # same cumulative figure again: nothing new
    _venue_says(db, order, 2.0, 97.0, "closed")   # the last 0.6
    _venue_says(db, order, 2.0, 97.0, "closed")

    wave = service._wave_row(db, row.id, 1)
    assert wave.filled_qty == pytest.approx(2.0)
    assert wave.filled_price == pytest.approx((1.4 * 98.0 + 0.6 * 97.0) / 2.0)
    assert row.total_filled_qty == pytest.approx(3.0)
    assert order.status == EXECUTED
    assert service._to_pyramid(row).tp_pct == 6.0  # base 5 + one step for the full rung
    assert service.replay_lost_fill_hooks(db) == []


def test_a_piece_whose_hook_failed_is_replayed_and_the_rest_adds_to_it(db, monkeypatch, rung):
    row, order = rung
    real = service.handle_fill_event
    monkeypatch.setattr(service, "handle_fill_event",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("database is locked")))
    _venue_says(db, order, 1.4, 98.0)
    monkeypatch.setattr(service, "handle_fill_event", real)

    assert service.replay_lost_fill_hooks(db) == [order.id]
    _venue_says(db, order, 2.0, 98.0, "closed")

    assert service._wave_row(db, row.id, 1).filled_qty == pytest.approx(2.0)
    assert row.total_filled_qty == pytest.approx(3.0)
