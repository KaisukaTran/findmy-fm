"""extend_deadlines: lengthen the deadline of OPEN sessions in place, measured from each session's
start, never shortening. `deadline_at` is frozen when a session starts, so changing the
`deadline_days` knob alone never reaches sessions that are already open."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import models
from app.clock import utcnow
from app.config import settings
from app.kss import service
from app.main import app

_EX = {"minQty": 0.00001, "stepSize": 0.00001, "maxQty": 10000.0}


@pytest.fixture
def mock_market(monkeypatch):
    monkeypatch.setattr("app.kss.pyramid.get_exchange_info", lambda s: _EX)
    monkeypatch.setattr("app.kss.pyramid.get_current_prices", lambda syms: {"BTC": 49000.0})
    monkeypatch.setattr("app.orders.get_current_prices", lambda syms: {"BTC": 49000.0})


def _session(db, *, started_days_ago: float = 30, deadline_days: int = 60, start: bool = True) -> int:
    """A session started `started_days_ago` days ago with the usual deadline_days-day deadline."""
    row = service.create_session(
        db, symbol="BTC", entry_price=50000, distance_pct=2, max_waves=3,
        isolated_fund=100000, tp_pct=3, timeout_x_min=30, gap_y_min=5, deadline_days=deadline_days,
    )
    if start:
        service.start_session(db, row.id)
        row = db.get(models.KssSession, row.id)
        row.started_at = utcnow() - timedelta(days=started_days_ago)
        row.deadline_at = row.started_at + timedelta(days=deadline_days)
        db.commit()
    return row.id


def _audit(db) -> list[models.AuditLog]:
    return db.query(models.AuditLog).filter(models.AuditLog.action == "deadline_extended").all()


def test_extends_from_start_not_from_now(db, mock_market):
    sid = _session(db, started_days_ago=30, deadline_days=60)
    row = db.get(models.KssSession, sid)
    started = row.started_at

    out = service.extend_deadlines(db, 180)

    db.refresh(row)
    assert row.deadline_at == started + timedelta(days=180)
    assert row.deadline_days == 180
    assert out["days"] == 180 and out["dry_run"] is False and out["skipped"] == 0
    assert [e["id"] for e in out["extended"]] == [sid]
    assert out["extended"][0]["symbol"] == "BTC"


def test_dry_run_changes_nothing(db, mock_market):
    sid = _session(db)
    row = db.get(models.KssSession, sid)
    before = (row.deadline_at, row.deadline_days)

    out = service.extend_deadlines(db, 180, dry_run=True)

    assert out["dry_run"] is True
    assert [e["id"] for e in out["extended"]] == [sid]
    db.refresh(row)
    assert (row.deadline_at, row.deadline_days) == before
    assert _audit(db) == []


def test_never_shortens(db, mock_market):
    far = _session(db, started_days_ago=30, deadline_days=400)
    near = _session(db, started_days_ago=30, deadline_days=60)
    far_row, near_row = db.get(models.KssSession, far), db.get(models.KssSession, near)
    far_before = (far_row.deadline_at, far_row.deadline_days)
    near_before = (near_row.deadline_at, near_row.deadline_days)

    out = service.extend_deadlines(db, 180)

    assert [e["id"] for e in out["extended"]] == [near]
    assert out["skipped"] == 1
    db.refresh(far_row)
    assert (far_row.deadline_at, far_row.deadline_days) == far_before

    # A smaller `days` than the session already has changes nothing at all.
    db.refresh(near_row)
    out = service.extend_deadlines(db, 30)
    assert out["extended"] == [] and out["skipped"] == 2
    db.refresh(near_row)
    assert near_row.deadline_at == near_before[0] + timedelta(days=120)  # still the 180d deadline


def test_idempotent(db, mock_market):
    a, b = _session(db), _session(db)

    first = service.extend_deadlines(db, 180)
    second = service.extend_deadlines(db, 180)

    assert len(first["extended"]) == 2
    assert second["extended"] == [] and second["skipped"] == 2
    assert sorted(r.entity for r in _audit(db)) == sorted([f"kss:{a}", f"kss:{b}"])


def test_only_active_sessions(db, mock_market):
    completed, stopped = _session(db), _session(db)
    pending = _session(db, start=False)
    db.get(models.KssSession, completed).status = models.SESSION_COMPLETED
    db.get(models.KssSession, stopped).status = models.SESSION_STOPPED
    db.commit()
    before = {
        i: (r.status, r.deadline_at, r.deadline_days)
        for i in (completed, stopped, pending)
        for r in [db.get(models.KssSession, i)]
    }

    out = service.extend_deadlines(db, 180)

    assert out["extended"] == []
    for i, state in before.items():
        r = db.get(models.KssSession, i)
        db.refresh(r)
        assert (r.status, r.deadline_at, r.deadline_days) == state
    assert _audit(db) == []


def test_audit_row_per_session(db, mock_market):
    sid = _session(db, started_days_ago=30, deadline_days=60)
    row = db.get(models.KssSession, sid)
    old, started = row.deadline_at, row.started_at

    service.extend_deadlines(db, 180)

    rows = _audit(db)
    assert len(rows) == 1
    assert rows[0].entity == f"kss:{sid}"
    detail = json.loads(rows[0].detail)
    assert detail["symbol"] == "BTC" and detail["days"] == 180
    assert detail["old_deadline_at"] == str(old)
    assert detail["new_deadline_at"] == str(started + timedelta(days=180))


def test_extended_session_not_swept(db, mock_market):
    sid = _session(db, started_days_ago=61, deadline_days=60)
    row = db.get(models.KssSession, sid)
    row.total_filled_qty = 0.001
    db.commit()
    assert row.deadline_at < utcnow()  # overdue under the old 60-day deadline

    service.extend_deadlines(db, 180)

    assert service.sweep_deadlines(db) == []
    sells = (
        db.query(models.PendingOrder)
        .filter(models.PendingOrder.source_ref == f"pyramid:{sid}:deadline")
        .all()
    )
    assert sells == []
    db.refresh(row)
    assert row.status == models.SESSION_ACTIVE


def test_does_not_touch_orders(db, mock_market):
    _session(db)
    _session(db)

    def counts() -> tuple[int, int]:
        return db.query(models.PendingOrder).count(), db.query(models.KssWave).count()

    before = counts()
    service.extend_deadlines(db, 180)
    assert counts() == before


@pytest.mark.parametrize("days", [0, -5])
def test_invalid_days_raises(db, days):
    with pytest.raises(ValueError):
        service.extend_deadlines(db, days)


# --- endpoint -----------------------------------------------------------------


def test_endpoint_defaults_to_dry_run(db, mock_market):
    sid = _session(db)
    before = db.get(models.KssSession, sid).deadline_at

    with TestClient(app) as c:
        r = c.post("/api/kss/deadlines/extend", json={"days": 180})

    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True and [e["id"] for e in body["extended"]] == [sid]
    row = db.get(models.KssSession, sid)
    db.refresh(row)
    assert row.deadline_at == before and row.deadline_days == 60
    assert _audit(db) == []


def test_endpoint_real_run_extends(db, mock_market):
    sid = _session(db)

    with TestClient(app) as c:
        r = c.post("/api/kss/deadlines/extend", json={"days": 180, "dry_run": False})

    assert r.status_code == 200 and r.json()["dry_run"] is False
    row = db.get(models.KssSession, sid)
    db.refresh(row)
    assert row.deadline_days == 180
    assert row.deadline_at == row.started_at + timedelta(days=180)
    assert len(_audit(db)) == 1


@pytest.mark.parametrize("days", [0, 366])
def test_endpoint_rejects_out_of_range_days(days):
    with TestClient(app) as c:
        assert c.post("/api/kss/deadlines/extend", json={"days": days}).status_code == 422


def test_endpoint_requires_api_key_when_auth_on(monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "api_key", SecretStr("a-strong-unique-key"))

    with TestClient(app) as c:
        assert c.post("/api/kss/deadlines/extend", json={"days": 180}).status_code == 401
        ok = c.post(
            "/api/kss/deadlines/extend", json={"days": 180},
            headers={"X-API-Key": "a-strong-unique-key"},
        )
        assert ok.status_code == 200
