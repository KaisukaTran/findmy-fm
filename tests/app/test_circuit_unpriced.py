"""A missing price is not a drawdown.

An open position without a price is valued at $0, so one failed fetch on a flat $10k book holding
$6k of one coin read as "drawdown 60%" and froze the breaker, which then stayed frozen for the
whole cooldown after prices returned. `equity_history.write_live_snapshot` already refuses to
record such an equity; the breaker must not act on it either.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app import circuit, portfolio, runtime
from app.clock import utcnow
from app.config import settings
from app.models import AuditLog, EquitySnapshot, Fill, Position


@pytest.fixture
def px(db, monkeypatch) -> dict[str, float]:
    """A flat $10k book with $6k in SOL, and the mutable prices it is valued at."""
    monkeypatch.setattr(settings, "account_equity", 10_000.0)
    monkeypatch.setattr(settings, "max_drawdown_pct", 15.0)
    monkeypatch.setattr(settings, "daily_loss_hard_pct", 5.0)
    monkeypatch.setattr(settings, "breaker_cooldown_min", 60)
    db.add(Position(symbol="SOL", quantity=60.0, avg_entry_price=100.0, total_cost=6000.0))
    db.commit()
    table = {"SOL": 100.0}
    monkeypatch.setattr(portfolio, "get_current_prices",
                        lambda syms, force=False: {s: table[s] for s in syms if s in table})
    return table


def _lose(db, amount: float, n: int = 1) -> None:
    for i in range(n):
        db.add(Fill(symbol=f"L{i}", side="SELL", quantity=1.0, price=1.0, fee=0.0,
                    realized_pnl=-amount, executed_at=utcnow()))
    db.commit()


def _skips(db) -> list[AuditLog]:
    return db.query(AuditLog).filter_by(action="drawdown_check_skipped").all()


@pytest.mark.parametrize("snapshots", [False, True])
def test_a_missing_price_does_not_freeze(db, px, snapshots):
    if snapshots:  # the mark-to-market drawdown source, not the realized curve
        db.add(EquitySnapshot(ts=utcnow() - timedelta(hours=2), equity=10_000.0, cash=4000.0,
                              market_value=6000.0, cost_basis=6000.0, unrealized=0.0,
                              realized_cum=0.0, active_sessions=1, source="live"))
        db.commit()
    assert circuit.evaluate(db)["frozen"] is False
    px.clear()

    out = circuit.evaluate(db)

    assert out["frozen"] is False and out["reasons"] == [] and out["unpriced"] == ["SOL"]


def test_the_skip_is_audited_once_per_outage(db, px):
    for _ in range(2):
        px.clear()
        for _ in range(3):
            circuit.evaluate(db)
        px["SOL"] = 100.0
        circuit.evaluate(db)
    assert len(_skips(db)) == 2


def test_a_coin_unpriced_past_the_grace_window_counts_as_lost_again(db, px, monkeypatch):
    """A coin delisted for good must not switch the drawdown breaker off for ever."""
    px.clear()
    assert circuit.evaluate(db)["frozen"] is False  # inside the grace window: unknown, not 60%

    later = utcnow() + timedelta(minutes=circuit.UNPRICED_GRACE_MIN + 1)
    monkeypatch.setattr(circuit, "utcnow", lambda: later)
    out = circuit.evaluate(db)

    assert out["frozen"] is True and out["reason_codes"] == ["drawdown"]
    assert len(_skips(db)) == 1


def test_a_second_coin_losing_its_price_gets_its_own_grace(db, px, monkeypatch):
    db.add(Position(symbol="ADA", quantity=10.0, avg_entry_price=100.0, total_cost=1000.0))
    db.commit()
    px["ADA"] = 100.0
    del px["SOL"]
    circuit.evaluate(db)
    later = utcnow() + timedelta(minutes=circuit.UNPRICED_GRACE_MIN + 1)
    monkeypatch.setattr(circuit, "utcnow", lambda: later)
    del px["ADA"]  # SOL's grace is spent, ADA's has just begun: still unknown, not a trip

    out = circuit.evaluate(db)

    assert out["frozen"] is False and len(_skips(db)) == 2


def test_a_real_drawdown_still_freezes(db, px):
    px["SOL"] = 60.0
    out = circuit.evaluate(db)
    assert out["frozen"] is True and out["reason_codes"] == ["drawdown"] and out["unpriced"] == []
    assert _skips(db) == []


def test_realized_loss_still_freezes_during_an_outage(db, px):
    _lose(db, 600.0)
    px.clear()
    out = circuit.evaluate(db)
    assert out["frozen"] is True and out["reason_codes"] == ["daily_loss"]


def test_the_realized_loss_base_counts_an_unpriced_position_at_cost(db, px):
    """$300 on $9,700 is 3.1%. Against the $3,700 left when SOL is worth $0 it would be 8.1%."""
    _lose(db, 300.0)
    px.clear()
    out = circuit.evaluate(db)
    assert out["daily_loss_pct"] == pytest.approx(300 / 9700 * 100)
    assert out["frozen"] is False


def test_the_loss_streak_still_freezes_during_an_outage(db, px, monkeypatch):
    monkeypatch.setattr(settings, "breaker_streak_shadow", True)
    _lose(db, 1.0, n=settings.max_consecutive_losses)
    px.clear()
    assert circuit.evaluate(db)["reason_codes"] == ["loss_streak"]


def test_a_frozen_breaker_does_not_rearm_on_an_unknown_drawdown(db, px):
    runtime.freeze(db, "drawdown")
    runtime.set(db, runtime.KEY_FROZEN_AT, (utcnow() - timedelta(days=1)).isoformat())
    px.clear()
    out = circuit.evaluate(db)
    assert out["frozen"] is True and out["rearm_blocked_by"] == "unpriced"

    px["SOL"] = 100.0
    assert circuit.evaluate(db)["frozen"] is False


def test_summary_lists_unpriced_symbols_and_ignores_dust(db, px):
    db.add(Position(symbol="DUST", quantity=1.0, avg_entry_price=0.001, total_cost=0.001))
    db.commit()
    before = portfolio.summary_view(db)
    assert before["unpriced"] == []
    px.clear()
    after = portfolio.summary_view(db)
    assert after["unpriced"] == ["SOL"]
    assert after["total_equity"] == pytest.approx(before["total_equity"] - 6000.0)  # unchanged rule
