"""The price watch covers every held position, not only those of an ACTIVE KSS session, and an
alert that could not be delivered goes out on the next tick instead of an hour later."""

from __future__ import annotations

import time

import pytest
from test_price_feed_watch import _audits, _clean, _hold, _ticks, feed, sent  # noqa: F401

from app import market, notify, price_watch
from app.config import settings
from app.models import SESSION_STOPPED, KssSession, Position
from app.orchestrator.models import OPUS_RIDE, OpusPosition


def _orphan(db, symbol: str, qty: float = 5.0, cost: float = 500.0) -> None:
    db.add(Position(symbol=symbol, quantity=qty, avg_entry_price=cost / qty, total_cost=cost))
    db.commit()


@pytest.fixture
def ages(monkeypatch) -> dict[str, float]:
    """Age in seconds of the last known price; an absent symbol was never priced."""
    table: dict[str, float] = {}
    monkeypatch.setattr(market, "known_price_age", table.get)
    monkeypatch.setattr(settings, "scan_interval_min", 15)  # -> stale after 35 minutes
    return table


# --- coverage ------------------------------------------------------------------------------------


def test_positions_no_session_owns_are_watched_and_named_as_such(db, feed, sent, ages):  # noqa: F811
    _hold(db, "SOL", "ETH")
    _orphan(db, "XRP")
    _orphan(db, "ADA")
    db.add(OpusPosition(symbol="ADA", qty=5.0, avg_price=100.0, state=OPUS_RIDE))
    db.commit()
    feed["ETH"] = 100.0
    ages.update(XRP=2200.0, ADA=2200.0)

    _ticks(db, 3)

    assert "3/4 vị thế: ADA, SOL, XRP" in sent[-1]
    assert "Thuộc phiên KSS: SOL" in sent[-1]
    assert "Không thuộc phiên KSS nào (vị thế lẻ / OPUS): ADA, XRP" in sent[-1]
    assert _audits(db)[-1][1]["no_session"] == ["ADA", "XRP"]
    snap = price_watch.snapshot()
    assert snap["price_feed_ok"] is False and snap["unpriced_positions"] == 3
    assert snap["oldest_price_sec"] == 2200.0 and snap["price_feed_down"] is False

    n = len(sent)
    feed["SOL"] = 100.0
    ages.update(XRP=0.0, ADA=0.0)
    _ticks(db)
    assert len(sent) == n + 1 and "ADA, SOL, XRP" in sent[-1] and "trở lại" in sent[-1]


def test_a_price_from_the_last_cycles_is_healthy(db, feed, sent, ages):  # noqa: F811
    """Orphans are priced once per 15-minute cycle: an age of a cycle or two is normal."""
    _orphan(db, "XRP")
    for age in (0.0, 900.0, 2000.0):
        ages["XRP"] = age
        _ticks(db, 4)
    assert sent == [] and price_watch.snapshot()["price_feed_ok"] is True


def test_a_never_priced_position_gets_the_same_time_after_a_boot(db, feed, sent, ages):  # noqa: F811
    _orphan(db, "XRP")
    _ticks(db, 5)
    assert sent == []
    price_watch._watched_since["XRP"] -= 2200
    _ticks(db)
    assert len(sent) == 1 and "XRP" in sent[0] and "TOÀN BỘ" in sent[0]


def test_a_session_only_alert_reads_as_before(db, feed, sent, ages):  # noqa: F811
    _hold(db, "SOL")
    _ticks(db, 3)
    assert "Không thuộc phiên" not in sent[0] and "Thuộc phiên" not in sent[0]


def test_a_dead_feed_is_still_called_dead_while_an_orphan_lags(db, feed, sent, ages):  # noqa: F811
    _hold(db, "SOL")
    _orphan(db, "XRP")
    ages["XRP"] = 60.0
    _ticks(db, 3)
    assert price_watch.snapshot()["price_feed_down"] is True


def test_dust_is_not_an_outage(db, feed, sent, ages):  # noqa: F811
    _orphan(db, "XRP", qty=0.001, cost=0.009)
    ages["XRP"] = 1e6
    _ticks(db, 5)
    assert sent == [] and price_watch.snapshot()["price_feed_ok"] is True


def test_a_halted_orphan_is_reported(db, feed, sent, ages, monkeypatch):  # noqa: F811
    _orphan(db, "TON")
    ages["TON"] = 300.0
    monkeypatch.setattr(market, "known_non_trading_bases", lambda: {"TON"})
    _ticks(db, 3)
    assert price_watch.snapshot()["price_feed_ok"] is True  # halted, but it does have a price
    assert len(sent) == 1 and "NGỪNG" in sent[0] and "TON" in sent[0]


def test_a_coin_left_over_by_its_session_stays_the_same_outage(db, feed, sent, ages):  # noqa: F811
    _hold(db, "SOL")
    ages["SOL"] = 300.0
    _ticks(db, 3)
    db.query(KssSession).update({"status": SESSION_STOPPED})
    db.commit()
    _ticks(db, 3)
    assert len(sent) == 1 and price_watch.snapshot()["unpriced_positions"] == 1
    ages["SOL"] = 0.0
    price_watch._last_alert["SOL"] -= 1  # the alert was a second ago, the price is newer
    _ticks(db)
    assert len(sent) == 2 and "trở lại" in sent[1]


def test_the_watch_never_fetches_a_price(db, feed, ages, monkeypatch):  # noqa: F811
    """It shares the provider's lock with the guard: a fetch here could make an exit wait."""
    _hold(db, "SOL")
    _orphan(db, "XRP")
    asked: list[tuple] = []
    monkeypatch.setattr(market, "get_current_prices",
                        lambda syms, force=False: asked.append((sorted(syms), force)) or {})
    _ticks(db, 4)
    assert asked == [(["SOL"], True)] * 4  # the guard's own call, exactly as before


def test_the_known_age_reads_memory_without_the_lock(monkeypatch):
    from app.data.providers import CcxtProvider

    class Lock:
        def __enter__(self):
            raise AssertionError("an observer must not make a price fetch wait")

        def __exit__(self, *a):
            return False

    p = CcxtProvider("binance")
    p._lock = Lock()
    monkeypatch.setattr(market, "live_provider", lambda: p)
    assert market.known_price_age("SOL") is None
    p._tickers_cache = {p.pair("SOL"): {"last": 1.0}, p.pair("ETH"): {"last": None}}
    p._tickers_cache_ts = time.monotonic() - 50
    assert market.known_price_age("SOL") == pytest.approx(50, abs=1)
    assert market.known_price_age("ETH") is None
    market.note_ws_prices({"SOL": 2.0})
    assert market.known_price_age("SOL") < 1


# --- delivery ------------------------------------------------------------------------------------


@pytest.fixture
def line(monkeypatch):
    """A Telegram line that can be cut: ``how`` it fails, and what got through."""
    state = {"how": None, "got": []}

    def event(kind, text, **kw):
        if state["how"] == "raises":
            raise RuntimeError("telegram down")
        if state["how"] == "false":
            return False
        state["got"].append(text)
        return True

    monkeypatch.setattr(notify, "event", event)
    return state


@pytest.mark.parametrize("how", ["raises", "false"])
def test_an_undelivered_alert_is_retried_until_it_goes_out(db, feed, line, how):  # noqa: F811
    _hold(db, "SOL")
    line["how"] = how
    _ticks(db, 5)
    assert line["got"] == []
    line["how"] = None
    price_watch.tick(db)  # the very next tick, no new guard pass needed
    _ticks(db, 4)
    assert len(line["got"]) == 1 and "SOL" in line["got"][0]

    line["how"] = how
    feed["SOL"] = 100.0
    _ticks(db, 3)
    line["how"] = None
    _ticks(db, 3)
    assert len(line["got"]) == 2 and "trở lại" in line["got"][1]
    # one row per event, however many attempts it took
    assert [a for a, _ in _audits(db)] == ["price_feed_down", "price_feed_recovered"]


def test_an_alert_never_delivered_is_dropped_once_the_price_is_back(db, feed, line):  # noqa: F811
    _hold(db, "SOL")
    line["how"] = "false"
    _ticks(db, 4)
    feed["SOL"] = 100.0
    line["how"] = None
    _ticks(db, 3)
    assert len(line["got"]) == 1 and "trở lại" in line["got"][0]
