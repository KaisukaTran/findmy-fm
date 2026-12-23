"""An order is decided ONCE, whoever gets there first.

The automated passes load a batch of rows and then fetch prices over the network; the operator's
approve/reject arrives on another thread with its own DB session. `approve_order` used to act on
the session's cached copy of the row, so a click inside that window was invisible: an order the
operator had approved filled a second time, and one they had rejected filled anyway.
"""

from __future__ import annotations

import pytest

from app import execution, orders
from app.config import settings
from app.db import SessionLocal
from app.models import APPROVED, EXECUTED, PENDING, REJECTED, Fill, PendingOrder, Position


@pytest.fixture(autouse=True)
def _paper(monkeypatch):
    monkeypatch.setattr(execution, "live_enabled", lambda: False)
    monkeypatch.setattr(orders, "get_current_prices", lambda syms: dict.fromkeys(syms, 100.0))
    monkeypatch.setattr(settings, "paper_fill_touch_1m", False)
    monkeypatch.setattr(settings, "account_equity", 10_000.0)
    monkeypatch.setattr(settings, "cash_floor_usd", 0.0)


def _order(db, **kw) -> int:
    fields = {"symbol": "SOL", "side": "BUY", "order_type": "LIMIT", "quantity": 1.0,
              "price": 100.0, "source": "kss", "source_ref": "t:x", "status": PENDING, **kw}
    row = PendingOrder(**fields)
    db.add(row)
    db.commit()
    return row.id


def _operator(action: str, oid: int) -> None:
    other = SessionLocal()
    try:
        if action == "reject":
            orders.reject_order(other, oid, reason="no", reviewer="dashboard")
        else:
            orders.approve_order(other, oid, reviewer="dashboard")
    finally:
        other.close()


def _click_during_price_fetch(monkeypatch, action: str, oid: int) -> None:
    clicked = []

    def _prices(syms):
        if not clicked:
            clicked.append(True)
            _operator(action, oid)
        return dict.fromkeys(syms, 100.0)

    monkeypatch.setattr(orders, "get_current_prices", _prices)


@pytest.mark.parametrize("run", [orders.auto_fill_due_orders, orders.auto_approve_by_policy])
@pytest.mark.parametrize(("action", "fills", "status"),
                         [("approve", 1, EXECUTED), ("reject", 0, REJECTED)])
def test_a_click_during_the_price_fetch_wins(db, monkeypatch, run, action, fills, status):
    monkeypatch.setattr(settings, "autoapprove_enabled", True)
    monkeypatch.setattr(settings, "autoapprove_max_notional", 1_000.0)
    oid = _order(db)
    _click_during_price_fetch(monkeypatch, action, oid)

    assert run(db) == []

    db.expire_all()
    assert db.query(Fill).count() == fills
    assert sum(p.quantity for p in db.query(Position)) == fills
    assert db.get(PendingOrder, oid).status == status


@pytest.mark.parametrize(("action", "fills", "status"),
                         [("approve", 1, EXECUTED), ("reject", 0, REJECTED)])
def test_a_click_between_the_gates_and_the_claim_wins(db, monkeypatch, action, fills, status):
    """The gates inside approve_order may wait on the network too; the claim itself is atomic."""
    oid = _order(db)
    monkeypatch.setattr(orders, "_refuse_if_market_halted", lambda *a: None)

    def _gate(*_a):  # the other session decides (bypassing the in-process slot, like a crash-
        monkeypatch.setattr(orders, "_refuse_if_not_marketable", lambda *a: None)
        orders._executing.discard(oid)  # recovered or second process would)
        _operator(action, oid)

    monkeypatch.setattr(orders, "_refuse_if_not_marketable", _gate)

    with pytest.raises(ValueError, match="not actionable"):
        orders.approve_order(db, oid, reviewer="guard")

    db.expire_all()
    assert db.query(Fill).count() == fills
    assert db.get(PendingOrder, oid).status == status


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_an_order_being_executed_cannot_be_decided_again(db, monkeypatch, action):
    """A live execution commits part-way with the row APPROVED on disk; that is not an invitation."""
    oid = _order(db)
    seen = []
    real = orders._paper_execute

    def _execute(db_, order, *, fill_price=None):
        db_.commit()  # what _live_execute does when it links/books before placing
        with pytest.raises(ValueError, match="already being executed"):
            _operator(action, oid)
        seen.append(True)
        return real(db_, order, fill_price=fill_price)

    monkeypatch.setattr(orders, "_paper_execute", _execute)
    orders.approve_order(db, oid, reviewer="guard")

    db.expire_all()
    assert seen and db.query(Fill).count() == 1
    assert db.get(PendingOrder, oid).status == EXECUTED


def test_a_row_stranded_at_approved_is_still_approvable(db):
    oid = _order(db, status=APPROVED)
    orders.approve_order(db, oid, reviewer="dashboard")
    assert db.get(PendingOrder, oid).status == EXECUTED


def test_a_failed_execution_goes_back_to_the_queue(db, monkeypatch):
    oid = _order(db)
    monkeypatch.setattr(orders, "_paper_execute",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("venue down")))
    with pytest.raises(RuntimeError):
        orders.approve_order(db, oid, reviewer="guard")
    db.expire_all()
    row = db.get(PendingOrder, oid)
    assert (row.status, row.reviewer, row.decided_at) == (PENDING, None, None)
    assert oid not in orders._executing


def test_resting_placement_skips_a_row_rejected_since_the_batch_was_loaded(db, monkeypatch):
    oid = _order(db, price=90.0)
    row = db.get(PendingOrder, oid)
    assert row.status == PENDING  # loaded, as sync_resting_orders' batch query would
    _operator("reject", oid)
    placed = []
    monkeypatch.setattr(execution, "place_live_order", lambda *a, **k: placed.append(a))

    assert orders._place_resting(db, row) is False
    assert placed == []
