"""A dead price feed must be visible to the operator, and must never cost an exit or a restart.

Before: with the feed fully down the 90s guard skipped every session, stamped itself healthy and
sent nothing. `app.price_watch` records what each guard tick could not price, and a separate
scheduler loop turns that into one alert, one recovery message, a badge and /health fields.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import market, models, notify, orders, price_watch, scheduler
from app.clock import utcnow
from app.config import settings
from app.kss import service
from app.main import app
from app.models import AuditLog, KssSession, PendingOrder, Position

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import live_watchdog as watchdog  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    market.clear_cache()
    price_watch.reset()
    monkeypatch.setattr(settings, "kss_dynamic_tp_enabled", False)
    monkeypatch.setattr(settings, "kss_trail_after_tp_pct", 0.0)
    monkeypatch.setattr(settings, "paper_fill_touch_1m", False)
    monkeypatch.setattr(market, "known_non_trading_bases", lambda: set())
    yield
    market.clear_cache()
    price_watch.reset()


@pytest.fixture
def feed(monkeypatch) -> dict[str, float]:
    """The mutable price table every caller sees; an absent symbol has no price."""
    table: dict[str, float] = {}

    def prices(syms, force=False):
        return {s: table[s] for s in syms if s in table}

    monkeypatch.setattr(market, "get_current_prices", prices)
    monkeypatch.setattr(orders, "get_current_prices", prices)
    return table


@pytest.fixture
def sent(monkeypatch) -> list[str]:
    out: list[str] = []
    monkeypatch.setattr(notify, "event", lambda kind, text, **kw: out.append(f"{kind}|{text}"))
    return out


def _hold(db, *symbols: str) -> None:
    for sym in symbols:
        db.add(KssSession(symbol=sym, entry_price=100.0, distance_pct=2.0, max_waves=5,
                          isolated_fund=500.0, tp_pct=50.0, timeout_x_min=60, gap_y_min=5,
                          status=models.SESSION_ACTIVE, current_wave=1, avg_price=100.0,
                          total_filled_qty=5.0, total_cost=500.0, sl_pct=8.0))
        db.add(Position(symbol=sym, quantity=5.0, avg_entry_price=100.0, total_cost=500.0))
    db.commit()


def _ticks(db, n: int = 1) -> None:
    for _ in range(n):
        service.run_position_guard(db)
        price_watch.tick(db)


def _audits(db) -> list[tuple[str, dict]]:
    return [(a.action, json.loads(a.detail)) for a in
            db.query(AuditLog).filter(AuditLog.actor == "price-watch").order_by(AuditLog.id)]


def test_a_total_outage_alerts_once_after_three_ticks_then_recovers_once(db, feed, sent):
    _hold(db, "SOL", "ETH")
    _ticks(db, 2)
    assert sent == []  # a failed poll or two is noise

    _ticks(db, 10)
    assert len(sent) == 1
    assert sent[0].startswith("risk|") and "TOÀN BỘ" in sent[0]
    assert "ETH" in sent[0] and "SOL" in sent[0]

    feed["SOL"] = 100.0
    _ticks(db)
    assert len(sent) == 1  # half back is not back

    feed["ETH"] = 100.0
    _ticks(db, 5)
    assert len(sent) == 2 and "ETH, SOL" in sent[1] and "trở lại" in sent[1]
    assert _audits(db) == [
        ("price_feed_down", {"unpriced": ["ETH", "SOL"], "halted": [], "held": 2}),
        ("price_feed_recovered", {"symbols": ["ETH", "SOL"]}),
    ]


def test_a_single_symbol_outage_names_only_that_symbol(db, feed, sent):
    _hold(db, "SOL", "ETH")
    feed["ETH"] = 100.0

    _ticks(db, 4)

    assert len(sent) == 1
    assert "SOL" in sent[0] and "ETH" not in sent[0] and "1/2" in sent[0]


def test_misses_must_be_consecutive(db, feed, sent):
    _hold(db, "SOL")
    for _ in range(4):
        feed.clear()
        _ticks(db, 2)
        feed["SOL"] = 100.0
        _ticks(db)
    assert sent == []


def test_a_long_outage_repeats_only_after_the_cooldown(db, feed, sent, monkeypatch):
    _hold(db, "SOL")
    _ticks(db, 5)
    monkeypatch.setattr(price_watch, "ALERT_COOLDOWN_SEC", 0.0)
    _ticks(db)
    assert len(sent) == 2


def test_a_flapping_symbol_is_not_re_alerted_within_the_cooldown(db, feed, sent):
    _hold(db, "SOL")
    _ticks(db, 3)
    feed["SOL"] = 100.0
    _ticks(db)
    assert len(sent) == 2
    feed.clear()
    _ticks(db, 5)
    feed["SOL"] = 100.0
    _ticks(db)
    assert len(sent) == 2


def test_no_open_positions_is_silent(db, feed, sent):
    _ticks(db, 5)
    assert sent == [] and _audits(db) == []
    assert price_watch.snapshot() == {"price_feed_ok": True, "unpriced_positions": 0,
                                      "oldest_price_sec": None, "price_feed_down": False}


def test_a_position_closed_during_the_outage_gets_no_recovery_message(db, feed, sent):
    _hold(db, "SOL")
    _ticks(db, 3)
    db.query(KssSession).update({"status": models.SESSION_STOPPED})
    db.commit()
    _ticks(db, 3)
    assert len(sent) == 1


def test_a_halted_pair_is_reported_although_its_ticker_still_answers(db, feed, sent, monkeypatch):
    _hold(db, "SOL")
    feed["SOL"] = 100.0
    monkeypatch.setattr(market, "known_non_trading_bases", lambda: {"SOL", "NOTHELD"})

    _ticks(db, 3)

    assert len(sent) == 1
    assert "NGỪNG" in sent[0] and "SOL" in sent[0] and "NOTHELD" not in sent[0]


def test_the_halted_lookup_never_loads_markets_nor_waits_for_the_provider_lock():
    from app.data.providers import CcxtProvider

    class Ex:
        markets = None

        def load_markets(self, reload=False):
            raise AssertionError("an observer must not touch the network")

    class Lock:
        def __enter__(self):
            raise AssertionError("an observer must not make a price fetch wait")

        def __exit__(self, *a):
            return False

    p = CcxtProvider("binance")
    p._ex, p._lock = Ex(), Lock()
    assert p.known_non_trading_bases() == set()
    p._ex.markets = {f"SOL/{p.quote}": {"active": False}, f"ETH/{p.quote}": {"active": True}}
    assert p.known_non_trading_bases() == {"SOL"}


def test_a_raising_notifier_stops_neither_the_watch_nor_the_guard(db, feed, monkeypatch):
    _hold(db, "SOL", "ETH")
    feed["ETH"] = 100.0

    def _boom(*a, **k):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(notify, "event", _boom)
    monkeypatch.setattr(notify, "fill_alert", lambda fill: True)
    _ticks(db, 4)
    assert [a for a, _ in _audits(db)] == ["price_feed_down"]

    feed["ETH"] = 80.0  # under the 8% stop
    _ticks(db)
    sell = db.query(PendingOrder).filter_by(symbol="ETH", side="SELL").one()
    assert sell.status == models.EXECUTED


def test_the_guard_itself_never_notifies(db, feed, sent):
    """notify is a blocking HTTP POST: it belongs to the watch loop, not to the exit path."""
    _hold(db, "SOL")
    for _ in range(5):
        scheduler._guard_once()
    assert sent == []
    scheduler._price_watch_tick()
    assert len(sent) == 1


def test_a_price_fetch_that_raises_counts_as_unpriced(db, feed, sent, monkeypatch):
    _hold(db, "SOL")

    def _boom(syms, force=False):
        raise RuntimeError("feed")

    monkeypatch.setattr(market, "get_current_prices", _boom)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            service.run_position_guard(db)
    price_watch.tick(db)
    assert len(sent) == 1


# --- /health and the badge ---------------------------------------------------------------------


def test_health_reports_the_outage_but_is_never_stalled_by_it(db, feed, monkeypatch):
    """`stalled` makes the outside watchdog restart the app; a restart cannot fix an exchange
    outage, so feeding it from the price feed would restart-loop for as long as it lasts."""
    _hold(db, "SOL", "ETH")
    market.note_ws_prices({"SOL": 100.0})
    market._price_ts["SOL"] = time.time() - 7200
    monkeypatch.setattr(scheduler, "is_running", lambda: True)
    monkeypatch.setattr(settings, "full_auto", True)
    monkeypatch.setattr(scheduler, "_started_at", utcnow().isoformat())
    monkeypatch.setattr(scheduler, "_last_guard_at", None)
    for _ in range(5):
        scheduler._guard_once()
    monkeypatch.setattr(scheduler, "_last_cycle_at", utcnow().isoformat())

    body = TestClient(app).get("/health").json()

    assert body["should_run"] is True and body["scheduler_running"] is True
    assert body["price_feed_ok"] is False
    assert body["unpriced_positions"] == 2
    assert body["oldest_price_sec"] == pytest.approx(7200, abs=60)
    assert body["stalled"] is False and body["stall_reason"] is None
    assert watchdog.classify(body)[0] is True


def test_the_feed_state_is_unknown_when_the_guard_has_not_run_recently(db, feed):
    assert price_watch.snapshot()["price_feed_ok"] is None
    _hold(db, "SOL")
    service.run_position_guard(db)
    assert price_watch.snapshot()["price_feed_ok"] is False
    price_watch._last = price_watch._Observation(
        at=time.monotonic() - 86400, held=frozenset({"SOL"}), misses={"SOL": 9})
    assert price_watch.snapshot()["price_feed_ok"] is None


def test_the_badge_shows_in_both_layouts_only_during_an_outage(db, feed):
    client = TestClient(app)
    _hold(db, "SOL", "ETH")
    feed.update(SOL=100.0, ETH=100.0)
    service.run_position_guard(db)
    html = client.get("/partials/status").text
    assert "không có giá" not in html and "MẤT GIÁ" not in html

    del feed["SOL"]
    service.run_position_guard(db)
    assert client.get("/partials/status").text.count("1 vị thế không có giá") == 2

    feed.clear()
    service.run_position_guard(db)
    assert client.get("/partials/status").text.count("MẤT GIÁ TOÀN BỘ") == 2
