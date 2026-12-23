"""A manual freeze leaves the same audit rows as the automatic one, so the scoreboard keeps the
frozen time after it is reset. Freezing and unfreezing themselves are unchanged."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import auditview, book, circuit, notify, runtime, scoreboard
from app.main import app
from app.models import AuditLog

D = timedelta(days=1)
T0 = datetime(2026, 9, 1)


@pytest.fixture
def at(monkeypatch):
    """Move the clock the rows and the runtime timestamp are written with."""
    def _set(db, when, act):
        last = db.query(AuditLog.id).order_by(AuditLog.id.desc()).limit(1).scalar() or 0
        monkeypatch.setattr(runtime, "utcnow", lambda: when)
        act()
        db.query(AuditLog).filter(AuditLog.id > last).update({"created_at": when})
        db.commit()
        db.expire_all()
    return _set


def _rows(db):
    return [(r.actor, r.action, json.loads(r.detail)) for r in
            db.query(AuditLog).filter(AuditLog.actor == "circuit").order_by(AuditLog.id)]


def test_a_manual_freeze_still_counts_after_the_reset(db, at):
    book.mark_book_start(db, at=T0)
    at(db, T0 + D, lambda: notify.handle_command("/freeze"))
    assert runtime.is_frozen(db) and runtime.get(db, runtime.KEY_FROZEN_REASON) == "telegram"
    at(db, T0 + 4 * D, lambda: notify.handle_command("/reset"))
    assert not runtime.is_frozen(db)

    b = scoreboard.breaker_view(db, now=T0 + 10 * D)
    assert b["total_frozen_days"] == pytest.approx(3.0) and b["unknown_freezes"] == 0
    assert _rows(db) == [
        ("circuit", "freeze", {"detail": {"reasons": ["telegram"], "by": "telegram"}}),
        ("circuit", "reset", {"by": "telegram"}),
    ]


def test_freezing_twice_is_one_interval(db, at):
    book.mark_book_start(db, at=T0)
    at(db, T0 + D, lambda: notify.handle_command("/freeze"))
    at(db, T0 + 2 * D, lambda: notify.handle_command("/freeze"))
    assert runtime.get(db, runtime.KEY_FROZEN_AT) == (T0 + 2 * D).isoformat()  # re-stamped, as before
    b = scoreboard.breaker_view(db, now=T0 + 3 * D)
    assert b["total_frozen_days"] == pytest.approx(2.0) and b["unknown_freezes"] == 0
    at(db, T0 + 4 * D, lambda: notify.handle_command("/reset"))
    b = scoreboard.breaker_view(db, now=T0 + 9 * D)
    assert b["total_frozen_days"] == pytest.approx(3.0) and b["unknown_freezes"] == 0


def test_the_dashboard_reset_names_its_actor(db):
    circuit.freeze(db, "telegram", by="telegram")
    with TestClient(app) as c:
        assert c.post("/api/breaker/reset").json()["frozen"] is False
    assert _rows(db)[-1] == ("circuit", "reset", {"by": "dashboard"})


def test_the_audit_tab_says_it_was_manual(db):
    notify.handle_command("/freeze")
    notify.handle_command("/reset")
    freeze, reset = (auditview.render(r)["message"] for r in
                     db.query(AuditLog).filter(AuditLog.actor == "circuit").order_by(AuditLog.id))
    assert freeze == "Circuit-breaker được ĐÓNG BĂNG thủ công (telegram)"
    assert reset == "Circuit-breaker được gỡ băng thủ công (telegram)"
