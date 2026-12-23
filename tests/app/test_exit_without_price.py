"""A dead price feed must never hold back a LIVE exit.

`_live_execute` looked a price up for every price-less order and raised "No price available"
when it got none. The price only feeds the BUY notional cap: a MARKET SELL is filled by the
venue at the venue's price. So a stop-loss that was already queued stayed queued for as long as
the feed was down, which is when it is needed most.

The one SELL that does need a price first is a take-profit: K-2 cannot be checked without one.
"""

from __future__ import annotations

import pytest

from app import execution, models, orders
from app.config import settings
from app.kss import service
from app.models import EXECUTED, PENDING, AuditLog, KssSession, PendingOrder, Position


@pytest.fixture
def venue(monkeypatch):
    """A live venue that fills market orders at 90 while our price feed answers nothing."""
    placed: list[dict] = []

    def _place(pair, side, quantity, price, order_type, maker_orders=None, client_order_id=None):
        placed.append({"side": side, "quantity": quantity, "order_type": order_type})
        return {"raw_id": "EX-1", "status": "closed", "price": 90.0,
                "quantity": quantity, "fee": 0.01, "fee_base": 0.0}

    monkeypatch.setattr(execution, "live_enabled", lambda: True)
    monkeypatch.setattr(execution, "place_live_order", _place)
    monkeypatch.setattr(execution, "fetch_asset_balance", lambda symbol: (5.0, 0.0))
    monkeypatch.setattr("app.data.providers.live_provider",
                        lambda: type("P", (), {"pair": staticmethod(lambda s: f"{s}/USDT")})())
    monkeypatch.setattr(settings, "maker_orders", False)
    monkeypatch.setattr(settings, "live_max_order_notional", 100_000.0)
    monkeypatch.setattr("app.market.get_current_prices", lambda syms, force=False: {})
    monkeypatch.setattr(orders, "get_current_prices", lambda syms, force=False: {})
    return placed


def _session(db, **kw) -> KssSession:
    row = KssSession(**{
        "symbol": "SOL", "entry_price": 100.0, "distance_pct": 2.0, "max_waves": 5,
        "isolated_fund": 500.0, "tp_pct": 3.0, "timeout_x_min": 60, "gap_y_min": 5,
        "status": models.SESSION_ACTIVE, "current_wave": 1, "avg_price": 100.0,
        "total_filled_qty": 5.0, "total_cost": 500.0, "sl_pct": 8.0, **kw})
    db.add(row)
    db.add(Position(symbol="SOL", quantity=5.0, avg_entry_price=100.0, total_cost=500.0))
    db.commit()
    db.refresh(row)
    return row


def _market(db, ref: str, side: str = "SELL") -> PendingOrder:
    o = PendingOrder(symbol="SOL", side=side, order_type="MARKET", quantity=5.0, price=0.0,
                     source="kss", source_ref=ref, status=PENDING)
    db.add(o)
    db.commit()
    db.refresh(o)
    return o


@pytest.mark.parametrize("maker", [False, True])
@pytest.mark.parametrize("kind", ["sl", "trail_sl", "deadline"])
def test_a_risk_exit_reaches_the_venue_without_a_price(db, venue, monkeypatch, kind, maker):
    monkeypatch.setattr(settings, "maker_orders", maker)
    order = _market(db, f"pyramid:{_session(db).id}:{kind}")

    fill = orders.approve_order(db, order.id, reviewer="guard")

    assert venue == [{"side": "SELL", "quantity": 5.0, "order_type": "MARKET"}]
    assert fill.price == 90.0, "booked at what the venue paid"
    assert order.status == EXECUTED


def test_a_live_sell_does_not_wait_on_a_price_lookup(db, venue, monkeypatch):
    """Not merely tolerated when empty: a slow or raising feed must not be asked at all."""
    def _boom(syms, force=False):
        raise AssertionError("an exit must not ask for a price")

    order = _market(db, f"pyramid:{_session(db).id}:sl")
    monkeypatch.setattr(orders, "get_current_prices", _boom)

    orders.approve_order(db, order.id, reviewer="guard")

    assert len(venue) == 1


def test_the_guard_flushes_a_queued_stop_while_the_feed_is_down(db, venue):
    order = _market(db, f"pyramid:{_session(db).id}:sl")

    service.run_position_guard(db)

    db.refresh(order)
    assert order.status == EXECUTED
    assert len(venue) == 1


def test_a_buy_without_a_price_is_still_refused(db, venue):
    """The notional cap cannot be checked without a price, and a BUY is new risk."""
    order = _market(db, f"pyramid:{_session(db).id}:wave:0", side="BUY")

    with pytest.raises(ValueError, match="No price available"):
        orders.approve_order(db, order.id, reviewer="dashboard")

    assert venue == []
    assert order.status == PENDING


def test_a_live_take_profit_waits_for_a_price_so_k2_can_be_checked(db, venue):
    row = _session(db, status=models.SESSION_TP_TRIGGERED)

    service._handle_tp_triggered(db, row, {"order": {
        "symbol": "SOL", "side": "SELL", "quantity": 5.0, "price": 0.0, "order_type": "MARKET",
        "source_ref": f"pyramid:{row.id}:tp"}})
    db.commit()

    assert db.query(PendingOrder).count() == 0, "nothing may be sold at an unknown price"
    assert row.status == models.SESSION_ACTIVE, "still managed: retried once a price is back"
    assert db.query(AuditLog).filter_by(action="tp_deferred").count() == 1


# --- the guard sends a waiting exit BEFORE it asks for prices -----------------------------------


@pytest.fixture
def order_log(monkeypatch, venue):
    """The sequence of price fetches and venue placements in one guard tick."""
    log: list[str] = []
    place = execution.place_live_order

    def _place(*a, **k):
        log.append("sell")
        return place(*a, **k)

    def _prices(syms, force=False):
        log.append("prices")
        return {}

    monkeypatch.setattr(execution, "place_live_order", _place)
    monkeypatch.setattr("app.market.get_current_prices", _prices)
    return log


def test_a_waiting_exit_goes_out_before_the_price_fetch(db, venue, order_log):
    """With the feed dead the fetch is up to 20 s of timeouts per symbol, under the work lock."""
    order = _market(db, f"pyramid:{_session(db).id}:sl")

    service.run_position_guard(db)

    db.refresh(order)
    assert order.status == EXECUTED
    assert order_log[0] == "sell"


def test_an_early_flush_that_raises_does_not_stop_the_guard(db, venue, monkeypatch):
    row = _session(db)
    _market(db, f"pyramid:{row.id}:sl")
    calls = []

    def _flaky(db_):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db is locked")

    monkeypatch.setattr(service, "_force_fill_queued_exits", _flaky)

    assert service.run_position_guard(db) == {"checked": 1, "exited": []}
    assert len(calls) == 2


@pytest.mark.parametrize("case", ["nothing waiting", "resting stop only", "paper"])
def test_the_early_flush_only_runs_for_a_waiting_live_exit(db, venue, monkeypatch, case):
    """Paper is excluded because its MARKET fill is BOOKED at the ticker: filled before the forced
    fetch it would take a price up to a cache-TTL old, and with no feed it cannot fill at all."""
    ref = f"pyramid:{_session(db).id}"
    if case == "resting stop only":
        _market(db, f"{ref}:stop").order_type = "STOP"
    elif case == "paper":
        _market(db, f"{ref}:sl")
        monkeypatch.setattr(execution, "live_enabled", lambda: False)
    db.commit()
    calls = []
    monkeypatch.setattr(service, "_force_fill_queued_exits", lambda db_: calls.append(1))

    service.run_position_guard(db)

    assert len(calls) == 1  # the one at the end, as always
