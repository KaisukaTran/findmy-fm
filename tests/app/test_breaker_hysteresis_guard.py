"""Saving settings refuses a rearm margin that is not below BOTH freeze limits.

circuit.evaluate re-arms only when drawdown <= max_drawdown_pct - margin AND daily loss <=
daily_loss_hard_pct - margin. With margin >= a limit that floor is <= 0 and a frozen breaker
can never re-arm by itself. The thresholds became editable on the Strategy tab (aa8b2e3), so the
pair must be checked on the EFFECTIVE values whichever knob arrives."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


def _post(c, body):
    return c.post("/api/kss-settings", json=body)


def test_margin_at_or_above_daily_limit_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "max_drawdown_pct", 15.0)
    monkeypatch.setattr(settings, "daily_loss_hard_pct", 5.0)
    monkeypatch.setattr(settings, "breaker_rearm_hysteresis_pct", 2.0)
    with TestClient(app) as c:
        r = _post(c, {"breaker_rearm_hysteresis_pct": 5.0})
        assert r.status_code == 400
        assert "breaker_rearm_hysteresis_pct" in r.json()["detail"]
    assert settings.breaker_rearm_hysteresis_pct == 2.0  # nothing was saved


def test_lowering_a_limit_below_the_margin_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "max_drawdown_pct", 15.0)
    monkeypatch.setattr(settings, "daily_loss_hard_pct", 5.0)
    monkeypatch.setattr(settings, "breaker_rearm_hysteresis_pct", 2.0)
    with TestClient(app) as c:
        assert _post(c, {"max_drawdown_pct": 2.0}).status_code == 400
        assert _post(c, {"daily_loss_hard_pct": 1.5}).status_code == 400
    assert settings.max_drawdown_pct == 15.0
    assert settings.daily_loss_hard_pct == 5.0


def test_valid_pairs_are_accepted(monkeypatch):
    monkeypatch.setattr(settings, "max_drawdown_pct", 15.0)
    monkeypatch.setattr(settings, "daily_loss_hard_pct", 5.0)
    monkeypatch.setattr(settings, "breaker_rearm_hysteresis_pct", 2.0)
    with TestClient(app) as c:
        assert _post(c, {"breaker_rearm_hysteresis_pct": 3.0}).status_code == 200
        assert _post(c, {"max_drawdown_pct": 20.0, "breaker_rearm_hysteresis_pct": 4.0}).status_code == 200
        assert _post(c, {"breaker_rearm_hysteresis_pct": 0.0}).status_code == 200  # 0 = old rule


def test_unrelated_edit_is_not_blocked_by_an_already_bad_pair(monkeypatch):
    # Only requests that TOUCH the triple are judged (same rule as the expectancy guard).
    monkeypatch.setattr(settings, "max_drawdown_pct", 15.0)
    monkeypatch.setattr(settings, "daily_loss_hard_pct", 5.0)
    monkeypatch.setattr(settings, "breaker_rearm_hysteresis_pct", 6.0)
    with TestClient(app) as c:
        assert _post(c, {"deadline_max_closes_per_day": 5}).status_code == 200
