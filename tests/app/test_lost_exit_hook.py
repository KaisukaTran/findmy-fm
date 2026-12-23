"""A take-profit SELL (or a later piece of a rung) whose KSS hook failed.

The coins are gone from the Position, but the session still says it holds them: it stays ACTIVE,
its rungs stay in the queue and buy on the way down, and a second take-profit is queued for coins
that were already sold.
"""

from __future__ import annotations

import pytest

from app import execution, orders, scheduler
from app.config import settings
from app.kss import service
from app.models import (
    EXECUTED,
    PENDING,
    REJECTED,
    AuditLog,
    Fill,
    KssSession,
    KssWave,
    PendingOrder,
    Position,
    RuntimeConfig,
)

_INFO = {"minQty": 0.001, "stepSize": 0.001, "minNotional": 5.0, "maxQty": 1e9}


@pytest.fixture
def price(monkeypatch):
    table = {"SOL": 100.0}
    for mod in ("app.market", "app.orders", "app.portfolio", "app.kss.pyramid"):
        monkeypatch.setattr(f"{mod}.get_current_prices",
                            lambda syms, **k: {s: table[s] for s in syms if s in table})
    return table


@pytest.fixture(autouse=True)
def _market(monkeypatch, price):
    monkeypatch.setattr(execution, "live_enabled", lambda: False)
    monkeypatch.setattr("app.market.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr("app.kss.pyramid.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr(settings, "account_equity", 10_000.0)
    monkeypatch.setattr(settings, "cash_floor_usd", 0.0)
    monkeypatch.setattr(settings, "auto_trade", True)
    monkeypatch.setattr(settings, "kss_dynamic_tp_enabled", False)
    monkeypatch.setattr(settings, "kss_trail_after_tp_pct", 0.0)
    monkeypatch.setattr(settings, "paper_fill_touch_1m", True)
    monkeypatch.setattr(orders, "_touch_candles", lambda pend: {})  # the sampled price decides


def _session(db) -> KssSession:
    """An ACTIVE session holding wave 0, with wave 1 and the take-profit resting."""
    row = KssSession(symbol="SOL", entry_price=100.0, distance_pct=2.0, max_waves=5,
                     isolated_fund=2000.0, tp_pct=5.0, timeout_x_min=60_000, gap_y_min=0,
                     status="pending", current_wave=0, avg_price=0.0, total_filled_qty=0.0,
                     total_cost=0.0, first_wave_usd=100.0, sl_pct=15.0)
    db.add(row)
    db.commit()
    orders.approve_order(db, service.start_session(db, row.id)["pending_order_id"])
    service.sync_resting_tp(db)
    assert _pending(db) == [("BUY", f"pyramid:{row.id}:wave:1"), ("SELL", f"pyramid:{row.id}:tp")]
    return row


def _pending(db):
    return sorted((o.side, o.source_ref) for o in db.query(PendingOrder).filter_by(status=PENDING))


def _break_the_hook(monkeypatch):
    real = service.handle_fill_event
    monkeypatch.setattr(service, "handle_fill_event",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("database is locked")))
    return lambda: monkeypatch.setattr(service, "handle_fill_event", real)


def _lose_the_tp_hook(db, monkeypatch, price) -> KssSession:
    row = _session(db)
    price["SOL"] = 110.0
    mend = _break_the_hook(monkeypatch)
    orders.auto_fill_due_orders(db)
    mend()
    db.expire_all()
    assert db.query(Position).one().quantity == 0.0
    assert row.status == "active" and row.total_filled_qty > 0  # the phantom
    return row


def test_a_lost_take_profit_hook_closes_the_session_on_the_next_guard_tick(db, monkeypatch, price):
    row = _lose_the_tp_hook(db, monkeypatch, price)

    scheduler._guard_once()
    price["SOL"] = 97.0  # wave 1's price
    scheduler._guard_once()
    price["SOL"] = 120.0  # above any take-profit
    scheduler._guard_once()

    db.expire_all()
    assert row.status == "completed"
    assert _pending(db) == []
    assert [f.side for f in db.query(Fill).order_by(Fill.id)] == ["BUY", "SELL"]  # nothing more traded


def test_a_falling_price_does_not_buy_into_a_finished_session(db, monkeypatch, price):
    """Before the replay: rung 1 filled here, and the session rode on with the wrong size."""
    row = _lose_the_tp_hook(db, monkeypatch, price)
    for px in (104.0, 97.0, 90.0):
        price["SOL"] = px
        scheduler._guard_once()
    db.expire_all()
    assert row.status == "completed" and db.query(Fill).count() == 2
    rung = db.query(PendingOrder).filter_by(source_ref=f"pyramid:{row.id}:wave:1").one()
    assert rung.status == REJECTED


def test_a_crash_between_the_sell_and_its_hook_heals_too(db, monkeypatch, price):
    """No ``fill_hook_failed`` row then: the empty position is the evidence."""
    row = _lose_the_tp_hook(db, monkeypatch, price)
    db.query(AuditLog).filter_by(action="fill_hook_failed").delete()
    db.commit()
    assert len(service.replay_lost_fill_hooks(db)) == 1
    db.expire_all()
    assert row.status == "completed" and _replays(db) == 1
    assert service.replay_lost_fill_hooks(db) == []


def test_a_session_emptied_by_a_hand_sale_is_left_alone(db, price):
    """Flat, but not through its own exit: that is the operator's doing, not a lost hook."""
    row = _session(db)
    order, _ = orders.queue_order(db, symbol="SOL", side="SELL", quantity=1.0, price=0.0,
                                  order_type="MARKET", source="manual")
    orders.approve_order(db, order.id, reviewer="dashboard")
    assert db.query(Position).one().quantity == 0.0
    assert service.replay_lost_fill_hooks(db) == []
    db.expire_all()
    assert row.status == "active"


def test_a_hook_still_running_elsewhere_is_left_alone(db, monkeypatch, price):
    row = _lose_the_tp_hook(db, monkeypatch, price)
    tp = db.query(PendingOrder).filter_by(source_ref=f"pyramid:{row.id}:tp").one()
    with orders._execution_slot(tp.id):
        assert service.replay_lost_fill_hooks(db) == []
    assert row.status == "active"
    assert service.replay_lost_fill_hooks(db) == [tp.id]


def test_a_failing_replay_is_retried_and_applied_once(db, monkeypatch, price):
    row = _lose_the_tp_hook(db, monkeypatch, price)
    mend = _break_the_hook(monkeypatch)
    assert service.replay_lost_fill_hooks(db) == []
    assert _replays(db) == 0
    mend()
    assert len(service.replay_lost_fill_hooks(db)) == 1
    assert service.replay_lost_fill_hooks(db) == [] and _replays(db) == 1
    assert row.status == "completed"


def test_a_lost_stop_loss_hook_still_sets_the_reentry_cooldown(db, monkeypatch, price):
    row = _session(db)
    price["SOL"] = 80.0  # under the 15% stop
    mend = _break_the_hook(monkeypatch)
    service.run_position_guard(db)
    mend()
    db.expire_all()
    assert row.status == "stopped" and db.query(Position).one().quantity == 0.0
    assert db.get(RuntimeConfig, "stop_cooldown:SOL") is None
    scheduler._guard_once()
    db.expire_all()
    assert db.get(RuntimeConfig, "stop_cooldown:SOL") is not None and row.status == "stopped"
    assert service.replay_lost_fill_hooks(db) == []


def test_a_healthy_round_trip_is_never_touched(db, price):
    row = _session(db)
    for px in (97.0, 101.0, 95.0, 130.0):
        price["SOL"] = px
        scheduler._guard_once()
    db.expire_all()
    assert row.status == "completed" and _replays(db) == 0


# --- fills in several pieces (live) --------------------------------------------------------------


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(execution, "live_enabled", lambda: True)
    monkeypatch.setattr(settings, "maker_orders", True)
    monkeypatch.setattr(settings, "paper_fill_touch_1m", False)


def _live_session(db, side: str) -> tuple[KssSession, PendingOrder]:
    """Holding wave 0 (2 @ 100) with one linked order: wave 1 (2 @ 98) or the take-profit."""
    row = KssSession(symbol="SOL", entry_price=100.0, distance_pct=2.0, max_waves=5,
                     isolated_fund=2000.0, tp_pct=5.0, timeout_x_min=60_000, gap_y_min=0,
                     status="active", current_wave=1, avg_price=100.0, total_filled_qty=2.0,
                     total_cost=200.0, first_wave_usd=200.0)
    db.add(row)
    db.add(Position(symbol="SOL", quantity=2.0, avg_entry_price=100.0, total_cost=200.0))
    db.flush()
    buy = side == "BUY"
    order = PendingOrder(symbol="SOL", side=side, order_type="LIMIT", quantity=2.0,
                         price=98.0 if buy else 105.0, source="kss", status=PENDING,
                         source_ref=f"pyramid:{row.id}:" + ("wave:1" if buy else "tp"),
                         exchange_order_id="B1", exchange_status="open")
    db.add(order)
    db.flush()
    db.add(KssWave(session_id=row.id, wave_num=0, quantity=2.0, target_price=100.0,
                   status="filled", filled_qty=2.0, filled_price=100.0))
    if buy:
        db.add(KssWave(session_id=row.id, wave_num=1, quantity=2.0, target_price=98.0,
                       status="sent", pending_order_id=order.id))
    db.commit()
    return row, order


def _venue(db, order, filled, average, status="open"):
    orders._book_delta(db, order, {"status": status, "filled": filled, "average": average,
                                   "raw_id": "B1"})
    db.commit()
    db.expire_all()


def _replays(db) -> int:
    return db.query(AuditLog).filter_by(action="fill_hook_replayed").count()


def test_a_lost_piece_of_a_take_profit_shrinks_the_session_once(db, monkeypatch, live):
    row, order = _live_session(db, "SELL")
    mend = _break_the_hook(monkeypatch)
    _venue(db, order, 0.5, 105.0)
    mend()
    assert row.total_filled_qty == 2.0 and db.query(Position).one().quantity == 1.5
    assert service.replay_lost_fill_hooks(db) == [order.id]
    assert service.replay_lost_fill_hooks(db) == []
    db.expire_all()
    assert row.status == "active" and row.total_filled_qty == pytest.approx(1.5)
    _venue(db, order, 2.0, 105.0, "closed")
    assert row.status == "completed" and order.status == EXECUTED


def test_a_later_piece_lost_after_the_wave_is_filled_reaches_the_session(db, monkeypatch, live):
    row, order = _live_session(db, "BUY")
    _venue(db, order, 1.4, 98.0)
    mend = _break_the_hook(monkeypatch)
    _venue(db, order, 2.0, 97.0, "closed")
    mend()
    assert row.total_filled_qty == pytest.approx(3.4)  # 0.6 held and owned by nobody
    assert service.replay_lost_fill_hooks(db) == [order.id]
    assert service.replay_lost_fill_hooks(db) == []
    db.expire_all()
    assert row.total_filled_qty == pytest.approx(db.query(Position).one().quantity) == 4.0
    assert row.total_cost == pytest.approx(200 + 1.4 * 98 + 0.6 * 97)
    assert service._wave_row(db, row.id, 1).filled_qty == pytest.approx(2.0)


def test_a_first_piece_lost_before_a_second_one_lands_is_not_forgotten(db, monkeypatch, live):
    """A cancel can book the next piece before any replay runs."""
    row, order = _live_session(db, "BUY")
    mend = _break_the_hook(monkeypatch)
    _venue(db, order, 1.4, 98.0)
    mend()
    _venue(db, order, 2.0, 97.0, "closed")
    assert row.total_filled_qty == pytest.approx(4.0)
    assert row.total_cost == pytest.approx(200 + 1.4 * 98 + 0.6 * 97)
    assert service.replay_lost_fill_hooks(db) == []


def test_a_hook_that_failed_after_saving_is_not_applied_twice(db, monkeypatch, live):
    """`queue_order` commits on its own, so a failure after it leaves the piece applied."""
    row, order = _live_session(db, "BUY")
    _venue(db, order, 1.4, 98.0)
    real = service._queue_wave_if_above_sl

    def _commit_then_die(db_, *a, **k):
        db_.commit()
        raise RuntimeError("late")

    monkeypatch.setattr(service, "_queue_wave_if_above_sl", _commit_then_die)
    _venue(db, order, 2.0, 97.0, "closed")
    monkeypatch.setattr(service, "_queue_wave_if_above_sl", real)
    assert db.query(AuditLog).filter_by(action="fill_hook_failed").count() == 1
    assert row.total_filled_qty == pytest.approx(4.0)
    assert service.replay_lost_fill_hooks(db) == []
    assert row.total_filled_qty == pytest.approx(4.0)


def test_a_legacy_wave_recorded_at_its_last_piece_is_left_alone(db, live):
    """Before the pieces were added up a wave kept only its last one while the session was right."""
    row, order = _live_session(db, "BUY")
    _venue(db, order, 1.4, 98.0)
    _venue(db, order, 2.0, 97.0, "closed")
    service._wave_row(db, row.id, 1).filled_qty = 0.6
    db.commit()
    assert service.replay_lost_fill_hooks(db) == []
    assert row.total_filled_qty == pytest.approx(4.0)
