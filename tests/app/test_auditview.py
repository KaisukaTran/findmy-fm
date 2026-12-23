"""Audit feed renderer: raw events → categorised, human-readable rows."""

from __future__ import annotations

from app import audit, auditview


def _row(db, actor, action, entity=None, **detail):
    r = audit.log(db, actor, action, entity, **detail)
    db.commit()
    return r


def test_categories_and_severity(db):
    R = auditview.render
    assert R(_row(db, "scanner", "session_open", "kss:1", symbol="BTC", mode="auto"))["category"] == "trade"
    stop = R(_row(db, "scheduler", "stop_queued", "kss:2", symbol="ZEC", price=1.0, kind="stop_loss"))
    assert stop["category"] == "risk" and stop["severity"] == "danger" and "Cắt lỗ" in stop["message"]
    defer = R(_row(db, "kss", "tp_deferred", "kss:3", symbol="FET", price=1.0))
    assert defer["category"] == "risk" and defer["severity"] == "warn"
    close = R(_row(db, "opus", "close", "opos:1", symbol="NIGHT", realized=-8.5))
    assert close["category"] == "opus" and close["severity"] == "danger"
    assert R(_row(db, "scheduler", "cycle", candidates=50))["category"] == "system"


def test_grok_scanner_messages_are_explained(db):
    R = auditview.render
    veto = R(_row(db, "grok", "scanner_veto", "DOGE", reason="đà giảm mạnh"))
    assert veto["category"] == "risk" and "PHỦ QUYẾT" in veto["message"]
    assert veto["symbol"] == "DOGE" and "đà giảm mạnh" in veto["message"]
    rev = R(_row(db, "grok", "scanner_review", reviewed=8, vetoed=3))
    assert "soát 8" in rev["message"] and "phủ quyết 3" in rev["message"]
    err = R(_row(db, "grok", "scanner_error", error="Timeout"))
    assert err["severity"] == "warn" and "fail-open" in err["message"]
    # no more raw "grok · scanner_*" fallthrough
    assert "·" not in veto["message"]


def test_symbol_extraction(db):
    assert auditview.render(_row(db, "opus", "open", "opos:1", symbol="BTC", notional=100))["symbol"] == "BTC"
    # bare-symbol entity (scanner skips)
    assert auditview.render(_row(db, "scanner", "skipped_cooldown", "ETH"))["symbol"] == "ETH"


def test_audit_view_enriched(db):
    _row(db, "scanner", "session_open", "kss:1", symbol="BTC", mode="auto")
    rows = auditview.audit_view(db, limit=10)
    assert rows and {"message", "category", "severity", "icon", "symbol"} <= set(rows[0])


def test_a_breaker_freeze_shows_its_real_reason(db, monkeypatch):
    """Through circuit.evaluate itself: it nests the reasons one level down, under ``detail``."""
    from app import circuit, notify
    from app.models import AuditLog

    monkeypatch.setattr(circuit, "metrics", lambda db: {
        "drawdown_pct": 99.0, "daily_loss_pct": 0.0, "consecutive_losses": 0})
    monkeypatch.setattr(notify, "event", lambda *a, **k: True)
    circuit.evaluate(db)

    msg = auditview.render(db.query(AuditLog).filter_by(actor="circuit", action="freeze").one())["message"]
    assert "drawdown 99.0%" in msg and "ngưỡng rủi ro" not in msg
    # a row that holds nothing usable still renders
    assert "ngưỡng rủi ro" in auditview.render(_row(db, "circuit", "freeze"))["message"]
    assert "ngưỡng rủi ro" in auditview.render(_row(db, "circuit", "freeze", detail="x"))["message"]
