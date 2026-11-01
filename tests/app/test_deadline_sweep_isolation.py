"""sweep_deadlines isolates each session: one overdue session that raises must not stop the other
closes, must not spend the daily close budget, and must not abort the scheduler cycle (which
also runs manage_open_sessions, sync_resting_tp and circuit.evaluate after it)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app import models, scanner, scheduler
from app.clock import utcnow
from app.config import settings
from app.data import candle_cache
from app.kss import service

_EX = {"minQty": 0.00001, "stepSize": 0.00001, "maxQty": 10000.0}


@pytest.fixture
def mock_market(monkeypatch):
    monkeypatch.setattr("app.kss.pyramid.get_exchange_info", lambda s: _EX)
    monkeypatch.setattr("app.kss.pyramid.get_current_prices", lambda syms: {"BTC": 49000.0})
    monkeypatch.setattr("app.orders.get_current_prices", lambda syms: {"BTC": 49000.0})


def _overdue(db, days_overdue: float) -> int:
    """An ACTIVE session holding inventory whose deadline passed `days_overdue` days ago."""
    row = service.create_session(
        db, symbol="BTC", entry_price=50000, distance_pct=2, max_waves=3,
        isolated_fund=100000, tp_pct=3, timeout_x_min=30, gap_y_min=5, deadline_days=30,
    )
    service.start_session(db, row.id)
    row = db.get(models.KssSession, row.id)
    row.total_filled_qty = 0.001
    row.deadline_at = utcnow() - timedelta(days=days_overdue)
    db.commit()
    return row.id


def _deadline_sells(db, sid: int) -> list[models.PendingOrder]:
    return (
        db.query(models.PendingOrder)
        .filter(models.PendingOrder.source_ref == f"pyramid:{sid}:deadline")
        .all()
    )


def _break_pyramid_for(monkeypatch, bad_id: int) -> None:
    """Make `_to_pyramid` raise for one session only (the sick row)."""
    real = service._to_pyramid

    def _maybe_boom(row):
        if row.id == bad_id:
            raise RuntimeError("corrupt session state")
        return real(row)

    monkeypatch.setattr(service, "_to_pyramid", _maybe_boom)


def test_one_failing_session_does_not_stop_the_others(db, mock_market, monkeypatch):
    first, middle, last = _overdue(db, 3), _overdue(db, 2), _overdue(db, 1)
    _break_pyramid_for(monkeypatch, middle)

    closed = service.sweep_deadlines(db)  # must not raise

    assert sorted(closed) == sorted([first, last])
    for sid in (first, last):
        assert db.get(models.KssSession, sid).status == models.SESSION_STOPPED
        assert len(_deadline_sells(db, sid)) == 1
    assert db.get(models.KssSession, middle).status == models.SESSION_ACTIVE
    assert _deadline_sells(db, middle) == []
    failed = db.query(models.AuditLog).filter(models.AuditLog.action == "session_eval_failed").all()
    assert len(failed) == 1 and failed[0].entity == f"kss:{middle}"
    assert json.loads(failed[0].detail)["where"] == "deadline"


def test_failed_session_does_not_consume_budget(db, mock_market, monkeypatch):
    monkeypatch.setattr(settings, "deadline_max_closes_per_day", 2)
    worst, a, b = _overdue(db, 5), _overdue(db, 3), _overdue(db, 1)  # worst is first in line
    _break_pyramid_for(monkeypatch, worst)

    closed = service.sweep_deadlines(db)

    assert closed == [a, b]  # the sick session spent none of today's two closes
    assert db.get(models.KssSession, worst).status == models.SESSION_ACTIVE


def test_earlier_close_survives_a_later_failure(db, mock_market, monkeypatch):
    ok, bad = _overdue(db, 3), _overdue(db, 1)  # ok is processed first, bad after it
    _break_pyramid_for(monkeypatch, bad)

    assert service.sweep_deadlines(db) == [ok]

    # The failure's rollback must not undo the earlier close (it is committed per session).
    db.expire_all()
    assert db.get(models.KssSession, ok).status == models.SESSION_STOPPED
    assert len(_deadline_sells(db, ok)) == 1


def test_run_cycle_continues_when_sweep_raises(db, mock_market, monkeypatch):
    def _boom(_db, *a, **kw):
        raise RuntimeError("sweep exploded")

    calls: list[str] = []
    real_manage = service.manage_open_sessions

    def _spy_manage(_db, *a, **kw):
        calls.append("manage")
        return real_manage(_db, *a, **kw)

    monkeypatch.setattr(service, "sweep_deadlines", _boom)
    monkeypatch.setattr(service, "manage_open_sessions", _spy_manage)
    monkeypatch.setattr(scanner, "run_scan", lambda _db, **kw: {"scan_id": None, "candidates": []})

    summary = scheduler.run_cycle(db)  # must not raise

    assert calls == ["manage"]
    assert summary["deadlines_closed"] == []


class _EmptyProvider:
    def get_ohlcv(self, symbol, timeframe="1d", limit=200):
        return []

    def top_symbols(self, n=10):
        return []

    def all_symbols(self, min_quote_volume=0.0):
        return []

    def get_prices(self, symbols):
        return {}

    def get_exchange_info(self, symbol):
        return _EX


def test_scanner_no_longer_sweeps_deadlines(db, mock_market, monkeypatch):
    fake = _EmptyProvider()
    monkeypatch.setattr(scanner, "data_provider", lambda: fake)
    monkeypatch.setattr(scanner, "_provider_factory", lambda _xid: fake)
    candle_cache.clear()
    monkeypatch.setattr(settings, "watchlist", [])
    monkeypatch.setattr(settings, "scan_top_n", 0)
    calls: list[int] = []
    monkeypatch.setattr(service, "sweep_deadlines", lambda *a, **kw: calls.append(1) or [])

    scanner.run_scan(db, mode="semi")

    assert calls == []  # the scheduler sweeps right before every scan; the scan does not
