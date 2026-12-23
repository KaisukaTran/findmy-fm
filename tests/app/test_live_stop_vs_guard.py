"""A stop resting on the venue (`kss_live_stop_orders`) against everything else that touches exits.

Three ways it went wrong before anyone had switched it on: the 90s guard force-filled the resting
STOP row like a queued exit (cancelling it, or selling the position in a healthy market); after a
breach the MARKET `:tp` exit was refused -2010 for ever because the stop still locked the coins;
and the row counted as "an exit in flight", so the deadline sweep and the hard SL skipped the
session. The venue below locks coins behind a resting SELL the way Binance does.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app import execution, orders
from app.clock import utcnow
from app.config import settings
from app.kss import service
from app.models import EXECUTED, PENDING, REJECTED, KssSession, PendingOrder, Position

_INFO = {"minQty": 0.001, "stepSize": 0.001, "minNotional": 5.0, "maxQty": 1e9}


class _Venue:
    """3 SOL, locked while any resting SELL is on the book."""

    def __init__(self, price: float):
        self.price = price
        self.locks: dict[str, float] = {}
        self.sent: list[tuple] = []
        self.cancel_error: Exception | None = None

    def place(self, pair, side, qty, price, order_type, maker_orders=None, client_order_id=None):
        if side == "SELL" and self.locks:
            raise RuntimeError("-2010 insufficient balance")
        self.sent.append((side, order_type, qty))
        return {"raw_id": "M1", "status": "closed", "price": self.price, "quantity": qty, "fee": 0.0}

    def cancel(self, pair, order_id):
        if self.cancel_error:
            raise self.cancel_error
        self.locks.pop(order_id, None)

    def fetch(self, pair, order_id):
        return {"status": "open" if order_id in self.locks else "canceled",
                "filled": 0.0, "average": 0.0, "fee": 0.0, "raw_id": order_id}

    def balance(self, asset):
        return (0.0, 3.0) if self.locks else (3.0, 0.0)


@pytest.fixture(params=[True, False], ids=["maker", "taker"])
def venue(request, monkeypatch):
    v = _Venue(110.0)
    monkeypatch.setattr(execution, "live_enabled", lambda: True)
    monkeypatch.setattr(execution, "place_live_order", v.place)
    monkeypatch.setattr(execution, "cancel_live_order", v.cancel)
    monkeypatch.setattr(execution, "fetch_live_order", v.fetch)
    monkeypatch.setattr(execution, "fetch_asset_balance", v.balance)
    monkeypatch.setattr("app.data.providers.live_provider",
                        lambda: type("P", (), {"pair": staticmethod(lambda s: f"{s}/USDT")})())
    for mod in ("app.market", "app.orders", "app.portfolio", "app.kss.pyramid"):
        monkeypatch.setattr(f"{mod}.get_current_prices",
                            lambda syms, **k: dict.fromkeys(syms, v.price))
    monkeypatch.setattr("app.market.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr("app.kss.pyramid.get_exchange_info", lambda s: _INFO)
    monkeypatch.setattr(settings, "live_trading", True)
    monkeypatch.setattr(settings, "maker_orders", request.param)
    monkeypatch.setattr(settings, "auto_trade", True)
    monkeypatch.setattr(settings, "kss_live_stop_orders", True)
    monkeypatch.setattr(settings, "kss_trail_after_tp_pct", 2.0)
    return v


def _armed(db, venue, **kw) -> tuple[KssSession, PendingOrder]:
    """avg 100, take-profit floor 106, trailing stop 108 resting on the venue."""
    fields = {"symbol": "SOL", "entry_price": 100.0, "distance_pct": 2.0, "max_waves": 5,
              "isolated_fund": 2000.0, "tp_pct": 5.0, "timeout_x_min": 60_000, "gap_y_min": 0,
              "status": "active", "current_wave": 0, "avg_price": 100.0, "total_filled_qty": 3.0,
              "total_cost": 300.0, "sl_pct": 0.0, "first_wave_usd": 100.0,
              "tp_trail_floor": 106.0, "trail_sl_price": 108.0, "peak_price": 110.0, **kw}
    row = KssSession(**fields)
    db.add(row)
    db.add(Position(symbol="SOL", quantity=3.0, avg_entry_price=100.0, total_cost=300.0))
    db.flush()
    stop = _sell(db, row, "stop", order_type="STOP", price=108.0,
                 exchange_order_id="STOP1", exchange_status="open")
    venue.locks["STOP1"] = 3.0
    return row, stop


def _sell(db, row, kind, **kw) -> PendingOrder:
    fields = {"symbol": "SOL", "side": "SELL", "order_type": "MARKET", "quantity": 3.0,
              "price": 0.0, "source": "kss", "source_ref": f"pyramid:{row.id}:{kind}",
              "status": PENDING, **kw}
    order = PendingOrder(**fields)
    db.add(order)
    db.commit()
    return order


def test_a_healthy_stop_survives_the_guard(db, venue):
    row, stop = _armed(db, venue)
    for _ in range(3):
        service.run_position_guard(db)
    db.expire_all()
    assert venue.locks == {"STOP1": 3.0}
    assert venue.sent == []
    assert (row.status, stop.status, stop.exchange_order_id) == ("active", PENDING, "STOP1")


def test_the_bulk_approvals_leave_the_stop_alone(db, venue, monkeypatch):
    monkeypatch.setattr(settings, "autoapprove_enabled", True)
    monkeypatch.setattr(settings, "autoapprove_max_notional", 10_000.0)
    _armed(db, venue)
    assert orders.auto_approve_by_policy(db) == []
    assert orders.approve_all(db) == []
    assert venue.locks == {"STOP1": 3.0} and venue.sent == []


def test_a_breach_sells_at_market_on_the_same_tick(db, venue):
    """Price gapped through the stop-limit, which now rests unfilled above the market."""
    row, stop = _armed(db, venue)
    venue.price = 104.0
    service.run_position_guard(db)
    db.expire_all()
    assert venue.sent == [("SELL", "MARKET", 3.0)]
    assert venue.locks == {}
    assert (row.status, stop.status) == ("completed", REJECTED)


def test_a_refused_cancel_is_retried_until_the_exit_goes_out(db, venue):
    row, stop = _armed(db, venue)
    venue.price = 104.0
    venue.cancel_error = RuntimeError("venue timeout")
    service.run_position_guard(db)
    assert venue.sent == []

    venue.cancel_error = None
    service.run_position_guard(db)
    db.expire_all()
    assert venue.sent == [("SELL", "MARKET", 3.0)]
    assert row.status == "completed"


def test_the_market_exit_also_frees_a_take_profit_retired_but_still_linked(db, venue):
    """Arming trail-after-tp marks the resting take-profit REJECTED and leaves its venue cancel to
    a later pass; until that lands it locks the coins like any other."""
    row, _ = _armed(db, venue)
    tp = _sell(db, row, "tp", order_type="LIMIT", price=106.0, status=REJECTED,
               reject_reason="superseded", exchange_order_id="TP1", exchange_status="open")
    venue.locks["TP1"] = 3.0
    exit_order = _sell(db, row, "tp")
    orders.approve_order(db, exit_order.id, reviewer="guard")
    db.expire_all()
    assert exit_order.status == EXECUTED
    assert (tp.status, tp.reject_reason, tp.exchange_order_id) == (REJECTED, "superseded", None)


def test_the_deadline_still_closes_a_session_with_a_resting_stop(db, venue):
    row, stop = _armed(db, venue, deadline_at=utcnow() - timedelta(days=1))
    assert service.sweep_deadlines(db) == [row.id]
    service.run_position_guard(db)
    db.expire_all()
    assert venue.sent == [("SELL", "MARKET", 3.0)]
    assert (row.status, stop.status) == ("stopped", REJECTED)


def test_the_hard_stop_is_not_suppressed_by_a_resting_stop(db, venue):
    row, _ = _armed(db, venue, sl_pct=10.0, tp_trail_floor=0.0)
    venue.price = 85.0
    service.run_position_guard(db)
    db.expire_all()
    assert venue.sent == [("SELL", "MARKET", 3.0)]
    assert row.status == "stopped"


def test_a_trail_deferred_below_cost_takes_its_stop_down(db, venue):
    """K-2 disarms the trail; the stop it left on the venue would lock the coins the take-profit
    needs next."""
    row, stop = _armed(db, venue)
    venue.price = 95.0
    service.run_position_guard(db)
    db.expire_all()
    assert not any(s[1] == "MARKET" for s in venue.sent)
    assert "STOP1" not in venue.locks
    assert (row.status, row.tp_trail_floor, stop.status) == ("active", 0.0, REJECTED)
