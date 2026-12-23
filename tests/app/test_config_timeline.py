"""Every KSS setting change leaves one audit row, and the scoreboard shows those of this book.

Without them a measurement could not be split into periods: a setting changed mid-book looked as if
it had been in force from the start. Reporting only.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import auditview, autotune, book, notify, portfolio, runtime, scoreboard
from app.clock import utcnow
from app.config import settings
from app.main import app
from app.models import AuditLog, RuntimeConfig

SECRET_URL = "https://hc-ping.com/11111111-token-2222"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    """monkeypatch restores every knob these tests change through the real writers."""
    for key, value in {"deadline_days": 60, "scan_tp_pct": 3.0, "sl_pct": 15.0,
                       "heartbeat_url": "", "autotune_tp_atr_mult": 1.0}.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(portfolio, "get_current_prices", lambda syms, **kw: {})


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _changes(db) -> list[tuple[str, dict]]:
    return [(r.actor, json.loads(r.detail)) for r in
            db.query(AuditLog).filter(AuditLog.action == "setting_changed").order_by(AuditLog.id)]


def test_only_the_keys_that_really_changed_are_audited(db):
    runtime.set_kss_settings(db, {"deadline_days": 90, "scan_tp_pct": 3.0, "sl_pct": "15"})
    assert _changes(db) == [("dashboard", {"key": "deadline_days", "old": 60, "new": 90})]
    runtime.set_kss_settings(db, {"deadline_days": 90})
    assert len(_changes(db)) == 1


def test_the_api_goes_through_it(db, client):
    assert client.post("/api/kss-settings", json={"deadline_days": 90}).status_code == 200
    assert _changes(db) == [("dashboard", {"key": "deadline_days", "old": 60, "new": 90})]


def test_autotune_goes_through_it_and_still_persists(db):
    autotune._apply(db, "scan_tp_pct", 2.5, "test")
    assert _changes(db) == [("autotune", {"key": "scan_tp_pct", "old": 3.0, "new": 2.5})]
    assert settings.scan_tp_pct == 2.5 and runtime.get(db, "kss:scan_tp_pct") == "2.5"


def test_no_module_writes_a_kss_key_past_the_choke_point():
    from pathlib import Path

    writers = [p.name for p in Path(runtime.__file__).parent.rglob("*.py")
               if 'set(db, f"kss:' in p.read_text(encoding="utf-8")
               or 'set(db, "kss:' in p.read_text(encoding="utf-8")]
    assert writers == ["runtime.py"]


def test_a_secret_field_records_the_change_and_never_the_value(db, client):
    book.mark_book_start(db)
    runtime.set_kss_settings(db, {"heartbeat_url": SECRET_URL})
    assert _changes(db) == [("dashboard", {"key": "heartbeat_url", "redacted": True})]
    runtime.set_kss_settings(db, {"heartbeat_url": ""})
    assert len(_changes(db)) == 2

    # ...and a value that did get into a row by some other way is still not shown
    db.add(AuditLog(actor="x", action="setting_changed", entity="heartbeat_url",
                    detail=json.dumps({"key": "heartbeat_url", "old": "", "new": SECRET_URL})))
    db.commit()
    board = scoreboard.build(db)
    assert [c["key"] for c in board["book"]["config_timeline"]] == ["heartbeat_url"] * 3
    for text in (json.dumps(board), client.get("/partials/scoreboard").text,
                 client.get("/api/scoreboard").text, notify.handle_command("/score")):
        assert "hc-ping" not in text and "token-2222" not in text
    assert "heartbeat_url (giá trị ẩn)" in client.get("/partials/scoreboard").text


def test_every_free_text_setting_is_classified():
    """A new str knob must be put on one side: harmless text, or never written to the log."""
    harmless = {"loss_reentry_pardon", "grok_scanner_fail_mode", "asset_guard_denylist"}
    text_fields = {k for k, cast in runtime.KSS_SETTING_FIELDS.items() if cast is str}
    assert text_fields == harmless | runtime.KSS_SECRET_FIELDS


def test_the_timeline_holds_only_this_books_changes(db, client):
    runtime.set_kss_settings(db, {"scan_tp_pct": 4.0})
    db.query(AuditLog).update({"created_at": utcnow() - timedelta(days=2)})
    db.commit()
    book.mark_book_start(db, at=utcnow() - timedelta(days=1))
    b = scoreboard.build(db)["book"]
    assert b["config_timeline"] == [] and b["config_change_count"] == 0
    assert "đã đổi" not in client.get("/partials/scoreboard").text

    runtime.set_kss_settings(db, {"deadline_days": 90})
    runtime.set_kss_settings(db, {"deadline_days": 60})
    b = scoreboard.build(db)["book"]
    assert [(c["key"], c["from"], c["to"], c["by"]) for c in b["config_timeline"]] == [
        ("deadline_days", 60, 90, "dashboard"), ("deadline_days", 90, 60, "dashboard")]
    assert b["config_timeline"][0]["at"] and b["config_change_count"] == 2
    assert b["config_changes"] == []  # back where it started, yet two periods to tell apart

    html = client.get("/partials/scoreboard").text
    assert "đã đổi 2 lần từ đó" in html
    assert "deadline_days 60 → 90" in html and "deadline_days 90 → 60" in html
    assert "đã đổi 2 lần" in notify.handle_command("/score")


def test_a_change_without_a_row_is_still_listed(db, client, monkeypatch):
    """.env edited and restarted: nothing passed through the app, only the values differ."""
    book.mark_book_start(db)
    monkeypatch.setattr(settings, "sl_pct", 12.0)
    html = client.get("/partials/scoreboard").text
    assert "sl_pct 15.0 → 12.0" in html and "không rõ lúc" in html


def test_the_audit_tab_reads_well(db):
    runtime.set_kss_settings(db, {"deadline_days": 90, "heartbeat_url": SECRET_URL})
    msgs = [auditview.render(r)["message"] for r in
            db.query(AuditLog).filter(AuditLog.action == "setting_changed").order_by(AuditLog.id)]
    assert msgs == ["Đổi cài đặt deadline_days: 60 → 90 (dashboard)",
                    "Đổi cài đặt heartbeat_url (giá trị ẩn) (dashboard)"]
    assert db.get(RuntimeConfig, "kss:deadline_days").value == "90"
