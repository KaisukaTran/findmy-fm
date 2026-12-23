"""K-2 on the take-profit-then-trail exit (`kss_trail_after_tp_pct`, default 0 = off).

The channel's floor guarantees a profit only while price passes THROUGH it. After a gap, or the
app being down, the first price it sees can be below cost — and it queued a `:tp` there anyway,
the one take-profit that did not ask `_tp_clears_cost` first.
"""

from __future__ import annotations

import pytest

from app import execution
from app.config import settings
from app.kss import service
from app.models import AuditLog, Fill, KssSession, PendingOrder, Position

_INFO = {"minQty": 0.001, "stepSize": 0.001, "minNotional": 5.0, "maxQty": 1e9}


@pytest.fixture
def px(monkeypatch):
    price = {"SOL": 100.0}
    monkeypatch.setattr(execution, "live_enabled", lambda: False)
    for mod in ("app.market", "app.orders", "app.portfolio", "app.kss.pyramid"):
        monkeypatch.setattr(f"{mod}.get_current_prices",
                            lambda syms, **k: {s: price[s] for s in syms if s in price})
    monkeypatch.setattr("app.market.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr("app.kss.pyramid.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr(settings, "kss_trail_after_tp_pct", 2.0)
    monkeypatch.setattr(settings, "paper_fill_touch_1m", False)
    return price


def _armed(db, **kw) -> KssSession:
    """avg 100 (= the true cost), armed at 105, now trailing 108 behind a 110 peak."""
    fields = {"symbol": "SOL", "entry_price": 100.0, "distance_pct": 2.0, "max_waves": 5,
              "isolated_fund": 2000.0, "tp_pct": 5.0, "timeout_x_min": 60_000, "gap_y_min": 0,
              "status": "active", "current_wave": 0, "avg_price": 100.0, "total_filled_qty": 3.0,
              "total_cost": 300.0, "sl_pct": 0.0, "first_wave_usd": 100.0,
              "tp_trail_floor": 105.0, "trail_sl_price": 108.0, "peak_price": 110.0, **kw}
    row = KssSession(**fields)
    db.add(row)
    db.add(Position(symbol="SOL", quantity=3.0, avg_entry_price=100.0, total_cost=300.0))
    db.commit()
    return row


def _deferred(db) -> int:
    return db.query(AuditLog).filter(AuditLog.action == "tp_deferred").count()


@pytest.mark.parametrize("price", [95.0, 100.05])  # a loss; and above avg but not above the fees
def test_a_gap_below_cost_defers_instead_of_selling(db, px, price):
    row = _armed(db)
    px["SOL"] = price
    for _ in range(3):
        service.run_position_guard(db)
    db.refresh(row)
    assert db.query(Fill).count() == 0
    assert db.query(PendingOrder).filter(PendingOrder.side == "SELL").count() == 0
    assert (row.status, row.tp_trail_floor, row.trail_sl_price) == ("active", 0.0, 0.0)
    assert _deferred(db) == 1  # once, not once per tick


@pytest.mark.parametrize("run", [service.run_position_guard, service.manage_open_sessions])
def test_the_hard_stop_owns_the_exit_while_the_take_profit_is_deferred(db, px, run):
    row = _armed(db, sl_pct=10.0)
    px["SOL"] = 95.0
    service.run_position_guard(db)
    assert db.query(Fill).count() == 0

    px["SOL"] = 89.0
    run(db)
    db.refresh(row)
    exits = [o.source_ref for o in db.query(PendingOrder).filter(PendingOrder.side == "SELL")]
    assert exits == [f"pyramid:{row.id}:sl"]


def test_a_gap_straight_past_the_hard_stop_is_cut_on_the_same_tick(db, px):
    row = _armed(db, sl_pct=10.0)
    px["SOL"] = 85.0
    service.run_position_guard(db)
    db.refresh(row)
    assert row.status == "stopped"
    assert [f.source_ref for f in db.query(Fill)] == [f"pyramid:{row.id}:sl"]


def test_it_arms_again_when_price_makes_it_back(db, px):
    row = _armed(db)
    px["SOL"] = 95.0
    service.run_position_guard(db)
    px["SOL"] = 106.0
    service.run_position_guard(db)
    db.refresh(row)
    assert row.status == "active"
    assert 105.0 < row.tp_trail_floor <= 106.0  # the freshly computed target


def test_an_exit_that_clears_cost_is_untouched(db, px):
    row = _armed(db)
    px["SOL"] = 104.0  # below the floor, still a profit
    service.run_position_guard(db)
    db.refresh(row)
    assert row.status == "completed"
    assert db.query(Fill).one().realized_pnl > 0
