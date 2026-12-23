"""A fill whose KSS hook failed must not strand the coins.

The Fill commits before `handle_fill_event` runs. When the hook raised (or the process died in
between) the Position held the coins while the session said it held nothing — so the take-profit,
the stops, the guard and the deadline all skipped it, and the orphan sweep refused the symbol.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app import execution, orders, scheduler
from app.clock import utcnow
from app.config import settings
from app.kss import service
from app.models import (
    EXECUTED,
    PENDING,
    AuditLog,
    Fill,
    KssSession,
    KssWave,
    PendingOrder,
    Position,
)

_INFO = {"minQty": 0.001, "stepSize": 0.001, "minNotional": 5.0, "maxQty": 1e9}


@pytest.fixture(autouse=True)
def _market(monkeypatch):
    monkeypatch.setattr(execution, "live_enabled", lambda: False)
    for mod in ("app.market", "app.orders", "app.portfolio", "app.kss.pyramid"):
        monkeypatch.setattr(f"{mod}.get_current_prices",
                            lambda syms, **k: dict.fromkeys(syms, 100.0))
    monkeypatch.setattr("app.market.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr("app.kss.pyramid.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr(settings, "account_equity", 10_000.0)
    monkeypatch.setattr(settings, "cash_floor_usd", 0.0)
    monkeypatch.setattr(settings, "paper_fill_touch_1m", False)


def _session(db, **kw) -> KssSession:
    fields = {"symbol": "SOL", "entry_price": 100.0, "distance_pct": 2.0, "max_waves": 5,
              "isolated_fund": 2000.0, "tp_pct": 5.0, "timeout_x_min": 60_000, "gap_y_min": 0,
              "status": "pending", "current_wave": 0, "avg_price": 0.0, "total_filled_qty": 0.0,
              "total_cost": 0.0, "first_wave_usd": 100.0, **kw}
    row = KssSession(**fields)
    db.add(row)
    db.commit()
    return row


def _fill_wave_0_with_a_broken_hook(db, monkeypatch, *, late: bool = False) -> tuple[KssSession, int]:
    """`late`: the hook dies AFTER it has mutated the wave and the session."""
    row = _session(db)
    oid = service.start_session(db, row.id)["pending_order_id"]
    target = "_queue_wave_if_above_sl" if late else "handle_fill_event"
    real = getattr(service, target)
    monkeypatch.setattr(service, target,
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")))
    orders.approve_order(db, oid, reviewer="auto-trader")
    monkeypatch.setattr(service, target, real)
    return row, oid


def _audits(db, action):
    return db.query(AuditLog).filter(AuditLog.action == action).all()


@pytest.mark.parametrize("late", [False, True])
def test_a_failed_hook_leaves_the_fill_whole_and_the_wave_unfilled(db, monkeypatch, late):
    row, oid = _fill_wave_0_with_a_broken_hook(db, monkeypatch, late=late)
    db.commit()  # the caller's next commit must not persist half a hook
    db.expire_all()

    assert db.get(PendingOrder, oid).status == EXECUTED
    assert db.query(Fill).count() == 1
    assert row.total_filled_qty == 0.0
    assert row.waves[0].status == "sent"
    assert len(_audits(db, "fill_hook_failed")) == 1


@pytest.mark.parametrize("late", [False, True])
def test_the_next_guard_tick_heals_the_session(db, monkeypatch, late):
    row, oid = _fill_wave_0_with_a_broken_hook(db, monkeypatch, late=late)

    scheduler._guard_once()

    db.expire_all()
    held = db.query(Position).one().quantity
    assert row.total_filled_qty == pytest.approx(held)
    assert row.waves[0].status == "filled"
    assert row.waves[0].filled_qty == pytest.approx(held)
    assert row.avg_price == pytest.approx(db.query(Fill).one().price)
    # ...and the ladder moved on, exactly as the hook would have done
    assert [o.source_ref for o in db.query(PendingOrder).filter_by(status=PENDING, side="BUY")] == [
        f"pyramid:{row.id}:wave:1"]
    assert len(_audits(db, "fill_hook_replayed")) == 1


def test_replay_is_idempotent_and_ignores_a_healthy_session(db, monkeypatch):
    row, oid = _fill_wave_0_with_a_broken_hook(db, monkeypatch)
    assert service.replay_lost_fill_hooks(db) == [oid]
    qty = row.total_filled_qty
    assert service.replay_lost_fill_hooks(db) == []
    db.expire_all()
    assert row.total_filled_qty == qty

    healthy = _session(db, symbol="ETH")
    orders.approve_order(db, service.start_session(db, healthy.id)["pending_order_id"])
    assert service.replay_lost_fill_hooks(db) == []


def test_a_hook_still_running_elsewhere_is_left_alone(db, monkeypatch):
    row, oid = _fill_wave_0_with_a_broken_hook(db, monkeypatch)
    with orders._execution_slot(oid):
        assert service.replay_lost_fill_hooks(db) == []
    assert row.total_filled_qty == 0.0


def test_a_stranded_session_past_its_deadline_is_sold(db, monkeypatch):
    """The end the audit reached: the deadline closed the session and queued no SELL."""
    row, _ = _fill_wave_0_with_a_broken_hook(db, monkeypatch)
    row.deadline_at = utcnow() - timedelta(days=1)
    db.commit()

    scheduler._replay_lost_fill_hooks(db)
    service.sweep_deadlines(db)
    service.run_position_guard(db)

    db.expire_all()
    assert db.query(Position).one().quantity == 0.0


def test_the_cycle_replays_before_it_reconciles(db, monkeypatch):
    seen = []
    monkeypatch.setattr(service, "replay_lost_fill_hooks", lambda db: seen.append("replay"))

    class _StopHere(Exception):
        pass

    def _reconcile(_db):
        seen.append("reconcile")
        raise _StopHere

    monkeypatch.setattr(orders, "reconcile_live_orders", _reconcile)
    with pytest.raises(_StopHere):
        scheduler.run_cycle(db)
    assert seen == ["replay", "reconcile"]


def test_a_venue_fill_survives_a_failing_hook(db, monkeypatch):
    """Live: `_book_delta` books, then fires the same hook. Rolling the hook back must not take
    the fill — `_cancel_resting` drops the exchange link right afterwards."""
    row = _session(db, status="active", total_filled_qty=1.0, avg_price=100.0, total_cost=100.0)
    order = PendingOrder(symbol="SOL", side="BUY", order_type="LIMIT", quantity=2.0, price=98.0,
                         source="kss", source_ref=f"pyramid:{row.id}:wave:1", status=PENDING,
                         exchange_order_id="B1", exchange_status="open")
    db.add(order)
    db.flush()
    db.add(KssWave(session_id=row.id, wave_num=1, quantity=2.0, target_price=98.0, status="sent",
                   pending_order_id=order.id))
    db.commit()
    real = service.handle_fill_event
    monkeypatch.setattr(service, "handle_fill_event",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))

    assert orders._book_delta(db, order, {"status": "closed", "filled": 2.0, "average": 98.0,
                                          "raw_id": "B1"})
    db.commit()
    monkeypatch.setattr(service, "handle_fill_event", real)

    assert db.query(Fill).one().quantity == 2.0
    assert order.status == EXECUTED
    assert service.replay_lost_fill_hooks(db) == [order.id]
    db.expire_all()
    assert row.total_filled_qty == pytest.approx(3.0)
