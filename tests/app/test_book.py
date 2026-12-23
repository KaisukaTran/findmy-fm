"""app.book: where the current measurement run begins, and the explicit ``book/start`` marker."""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import book, runtime
from app.models import AuditLog, EquitySnapshot, Fill, RuntimeConfig

T0 = datetime(2026, 9, 1, 0, 0)
H = timedelta(hours=1)


def _snap(db, ts, *, cost=0.0, realized=0.0):
    db.add(EquitySnapshot(ts=ts, equity=7000.0, cash=7000.0 - cost, market_value=cost,
                          cost_basis=cost, unrealized=0.0, realized_cum=realized,
                          active_sessions=0, btc_price=100.0, source="live"))
    db.commit()


def _fill(db, at):
    db.add(Fill(symbol="AAA", side="BUY", quantity=1, price=10.0, executed_at=at))
    db.commit()


def _rows(db):
    return db.query(AuditLog).filter(AuditLog.actor == "book", AuditLog.action == "start").all()


def test_no_marker_no_fill_means_unknown_start(db):
    assert book.current_book(db) == {"start": None, "source": None, "marker": None}
    assert book.snapshot_floor(db) is None


def test_first_fill_is_the_fallback(db):
    _fill(db, T0 + timedelta(minutes=20))
    b = book.current_book(db)
    assert b["source"] == "first_fill" and b["start"] == T0 + timedelta(minutes=20)
    assert book.snapshot_floor(db) == T0


def test_marker_wins_and_keeps_the_flat_hours_before_the_first_fill(db):
    book.mark_book_start(db, at=T0)
    _snap(db, T0)
    _fill(db, T0 + 5 * H)
    b = book.current_book(db)
    assert b["source"] == "marker" and b["start"] == T0


def test_payload_has_start_capital_config_and_sha_but_no_heartbeat_url(db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "heartbeat_url", "https://hc.example/secret-token")
    p = book.mark_book_start(db, at=T0)
    stored = json.loads(_rows(db)[0].detail)
    assert stored["start_at"] == T0.isoformat() and stored["account_equity"] == settings.account_equity
    assert stored["config"]["scan_tp_pct"] == settings.scan_tp_pct
    assert "heartbeat_url" not in stored["config"] and "secret-token" not in _rows(db)[0].detail
    assert "git_sha" in stored and stored["git_sha"] == p["git_sha"]


def test_second_row_for_the_same_book_needs_force(db):
    book.mark_book_start(db, at=T0)
    with pytest.raises(book.BookAlreadyMarked):
        book.mark_book_start(db)
    assert len(_rows(db)) == 1
    book.mark_book_start(db, at=T0 + H, force=True)
    assert len(_rows(db)) == 2 and book.current_book(db)["start"] == T0 + H


def test_start_after_the_first_fill_or_in_the_future_is_refused(db):
    _fill(db, T0)
    with pytest.raises(ValueError):
        book.mark_book_start(db, at=T0 + H)
    with pytest.raises(ValueError):
        book.mark_book_start(db, at=datetime(2999, 1, 1), force=True)
    assert _rows(db) == []


def test_aware_time_is_stored_as_utc(db):
    p = book.mark_book_start(db, at=datetime(2026, 9, 1, 7, 0, tzinfo=timezone(timedelta(hours=7))))
    assert p["start_at"] == T0.isoformat()


def test_marker_of_a_deleted_book_is_not_reused(db):
    """Reset keeps the audit log + snapshots: the old marker must not date the new book."""
    book.mark_book_start(db, at=T0)
    _snap(db, T0 + 2 * H, cost=500.0)            # the old book traded; its fills are gone
    assert book.current_book(db)["start"] is None
    _fill(db, T0 + 100 * H)                       # the new book's first fill
    b = book.current_book(db)
    assert b["source"] == "first_fill" and b["start"] == T0 + 100 * H
    book.mark_book_start(db, at=T0 + 99 * H)      # and marking the new book needs no --force
    assert book.current_book(db)["start"] == T0 + 99 * H


def test_snapshot_written_late_with_the_first_fill_in_it_keeps_the_marker(db):
    """Row of hour 00 is written at 01:0x; a first fill at 01:02 is already in it."""
    book.mark_book_start(db, at=T0)
    _snap(db, T0, cost=70.0)
    _fill(db, T0 + H + timedelta(minutes=2))
    assert book.current_book(db)["source"] == "marker"


def test_start_inside_an_earlier_book_is_refused(db):
    _snap(db, T0 + 2 * H, cost=500.0)
    with pytest.raises(ValueError, match="earlier book"):
        book.mark_book_start(db, at=T0)
    assert _rows(db) == []
    book.mark_book_start(db, at=T0 + 3 * H)


def test_unreadable_marker_is_ignored(db):
    db.add(AuditLog(actor="book", action="start", detail="{not json"))
    db.add(AuditLog(actor="book", action="start", detail='{"start_at": 5}'))
    db.commit()
    assert book.current_book(db)["source"] is None


def test_script_writes_once_and_changes_no_runtime_row(db, capsys):
    path = Path(__file__).resolve().parents[2] / "scripts" / "mark_book_start.py"
    spec = importlib.util.spec_from_file_location("mark_book_start", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    runtime.set(db, "kss:scan_tp_pct", runtime.kss_settings(db)["scan_tp_pct"])
    before = [(r.key, r.value, r.updated_at) for r in db.query(RuntimeConfig).all()]
    assert mod.main(["--at", "2026-09-01T07:00:00+07:00"]) == 0
    assert "2026-09-01T00:00:00 UTC" in capsys.readouterr().out
    assert mod.main([]) == 1 and "already marked" in capsys.readouterr().err
    assert mod.main(["--force"]) == 0
    db.expire_all()
    assert len(_rows(db)) == 2
    assert [(r.key, r.value, r.updated_at) for r in db.query(RuntimeConfig).all()] == before
