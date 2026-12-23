"""Tests for app.data.ws_feed (pure parser) and its app.market integration.

No real network/websocket connection is opened — the pure parser and the market-side
cache/gating logic are exercised, and BinancePriceFeed.run() only against a fake socket.
"""

import asyncio
import time

import pytest

import app.market as market
from app.config import settings
from app.data import ws_feed
from app.data.ws_feed import parse_mini_ticker
from app.main import ws_feed_should_start


@pytest.fixture(autouse=True)
def _clear_market_state():
    market.clear_cache()
    market.unregister_ws_feed()
    yield
    market.clear_cache()
    market.unregister_ws_feed()


# ---------------------------------------------------------------------------
# parse_mini_ticker — pure
# ---------------------------------------------------------------------------


def test_parse_mini_ticker_array_mixed_quotes():
    payload = [
        {"s": "BTCUSDT", "c": "65000.5"},
        {"s": "ETHUSDT", "c": "3500.25"},
        {"s": "BTCEUR", "c": "60000.0"},  # different quote — ignored
        {"s": "SOLBUSD", "c": "150.0"},  # different quote — ignored
    ]
    out = parse_mini_ticker(payload, "USDT")
    assert out == {"BTC": 65000.5, "ETH": 3500.25}


def test_parse_mini_ticker_ignores_missing_or_zero_close():
    payload = [
        {"s": "BTCUSDT", "c": "0"},  # zero — ignored
        {"s": "ETHUSDT"},  # missing c — ignored
        {"s": "ADAUSDT", "c": "1.23"},
    ]
    out = parse_mini_ticker(payload, "USDT")
    assert out == {"ADA": 1.23}


def test_parse_mini_ticker_single_dict_payload():
    out = parse_mini_ticker({"s": "BTCUSDT", "c": "65000.0"}, "USDT")
    assert out == {"BTC": 65000.0}


def test_parse_mini_ticker_empty_base_ignored():
    # symbol exactly equal to the quote would yield an empty base — defensively dropped.
    out = parse_mini_ticker([{"s": "USDT", "c": "1.0"}], "USDT")
    assert out == {}


# ---------------------------------------------------------------------------
# market.py integration
# ---------------------------------------------------------------------------


class _FakeFeed:
    def __init__(self, fresh: bool):
        self._fresh = fresh

    def is_fresh(self, max_age: float) -> bool:
        return self._fresh


class _SpyProvider:
    def __init__(self):
        self.calls = 0

    def get_prices(self, symbols, fresh=False):  # fresh: protocol kwarg (P2 force pass-through)
        self.calls += 1
        return dict.fromkeys(symbols, 999.0)


def test_fresh_ws_feed_skips_rest_on_force(monkeypatch):
    market.note_ws_prices({"BTC": 65000.0})
    market.register_ws_feed(_FakeFeed(fresh=True))
    spy = _SpyProvider()
    monkeypatch.setattr(market, "live_provider", lambda: spy)

    prices = market.get_current_prices(["BTC"], force=True)

    assert prices["BTC"] == 65000.0
    assert spy.calls == 0


def test_stale_ws_feed_falls_back_to_rest_on_force(monkeypatch):
    market.note_ws_prices({"BTC": 65000.0})
    market.register_ws_feed(_FakeFeed(fresh=False))
    spy = _SpyProvider()
    monkeypatch.setattr(market, "live_provider", lambda: spy)

    prices = market.get_current_prices(["BTC"], force=True)

    assert prices["BTC"] == 999.0
    assert spy.calls == 1


def test_paper_regression_no_ws_feed_force_calls_rest(monkeypatch):
    """The key paper-unchanged guarantee: with no WS feed registered (_ws_feed is None,
    the paper default), force=True must call REST exactly as it always has."""
    assert market._ws_feed is None
    spy = _SpyProvider()
    monkeypatch.setattr(market, "live_provider", lambda: spy)

    prices = market.get_current_prices(["BTC"], force=True)

    assert prices["BTC"] == 999.0
    assert spy.calls == 1


def test_note_ws_prices_warms_cache_for_non_forced_reads(monkeypatch):
    spy = _SpyProvider()
    monkeypatch.setattr(market, "live_provider", lambda: spy)

    market.note_ws_prices({"BTC": 65000.0})
    prices = market.get_current_prices(["BTC"], force=False)

    assert prices["BTC"] == 65000.0
    assert spy.calls == 0


# ---------------------------------------------------------------------------
# app.main.ws_feed_should_start — the lifespan gate, paper_ws_prices (task 1.11)
# ---------------------------------------------------------------------------


def test_paper_default_does_not_start_the_feed(monkeypatch):
    """The key paper-unchanged guarantee for the lifespan gate itself: paper_ws_prices defaults
    to False, so a paper process never starts the WS feed — today's behaviour, byte-identical."""
    monkeypatch.setattr(settings, "live_trading", False)
    monkeypatch.setattr(settings, "paper_ws_prices", False)
    monkeypatch.setattr(settings, "live_ws_prices", True)
    monkeypatch.setattr(settings, "live_exchange", "binance")

    assert ws_feed_should_start() is False


def test_paper_ws_prices_true_starts_the_feed_on_paper(monkeypatch):
    """The other half of task 1.11: opting in on paper (still live_trading=False) must start
    the feed, so the fast-exit loop has a price source to read."""
    monkeypatch.setattr(settings, "live_trading", False)
    monkeypatch.setattr(settings, "paper_ws_prices", True)
    monkeypatch.setattr(settings, "live_ws_prices", True)
    monkeypatch.setattr(settings, "live_exchange", "binance")

    assert ws_feed_should_start() is True


def test_live_trading_still_starts_the_feed_regardless_of_paper_ws_prices(monkeypatch):
    monkeypatch.setattr(settings, "live_trading", True)
    monkeypatch.setattr(settings, "paper_ws_prices", False)
    monkeypatch.setattr(settings, "live_ws_prices", True)
    monkeypatch.setattr(settings, "live_exchange", "binance")

    assert ws_feed_should_start() is True


def test_live_ws_prices_off_wins_over_paper_ws_prices(monkeypatch):
    monkeypatch.setattr(settings, "live_trading", False)
    monkeypatch.setattr(settings, "paper_ws_prices", True)
    monkeypatch.setattr(settings, "live_ws_prices", False)
    monkeypatch.setattr(settings, "live_exchange", "binance")

    assert ws_feed_should_start() is False


def test_non_binance_exchange_never_starts_the_feed(monkeypatch):
    monkeypatch.setattr(settings, "live_trading", True)
    monkeypatch.setattr(settings, "paper_ws_prices", True)
    monkeypatch.setattr(settings, "live_ws_prices", True)
    monkeypatch.setattr(settings, "live_exchange", "kraken")

    assert ws_feed_should_start() is False


# ---------------------------------------------------------------------------
# Per-symbol freshness: one symbol's tick must not vouch for another's old price
# ---------------------------------------------------------------------------


def _age(symbol: str, seconds: float) -> None:
    market._price_ts[symbol] = time.time() - seconds


def test_forced_read_refetches_a_symbol_the_fresh_ws_feed_has_not_ticked(monkeypatch):
    market.note_ws_prices({"SOL": 100.0})
    _age("SOL", 86400)
    market.note_ws_prices({"BTC": 65000.0})  # the socket is alive, SOL is just silent
    market.register_ws_feed(_FakeFeed(fresh=True))
    asked = []

    class P:
        def get_prices(self, symbols, fresh=False):
            asked.append((sorted(symbols), fresh))
            return dict.fromkeys(symbols, 50.0)

    monkeypatch.setattr(market, "live_provider", lambda: P())

    assert market.get_current_prices(["BTC", "SOL"], force=True) == {"BTC": 65000.0, "SOL": 50.0}
    assert asked == [(["SOL"], True)]  # only the stale one, and past the provider's own cache


@pytest.mark.parametrize("force", [False, True])
def test_a_partial_fetch_does_not_refresh_the_symbol_it_missed(monkeypatch, force):
    market.note_ws_prices({"DEAD": 100.0})
    _age("DEAD", 86400)

    class P:
        def get_prices(self, symbols, fresh=False):
            return {s: 50.0 for s in symbols if s != "DEAD"}

    monkeypatch.setattr(market, "live_provider", lambda: P())

    assert market.get_current_prices(["SOL", "DEAD"], force=force) == {"SOL": 50.0}
    assert market.get_current_prices(["SOL", "DEAD"]) == {"SOL": 50.0}


def test_price_age_is_per_symbol_and_cleared_with_the_cache():
    market.note_ws_prices({"SOL": 100.0, "BTC": 1.0})
    _age("SOL", 300)
    assert market.price_age("SOL") == pytest.approx(300, abs=5)
    assert market.price_age("BTC") == pytest.approx(0, abs=5)
    assert market.price_age("NEVER") is None
    market.clear_cache()
    assert market.price_age("SOL") is None


@pytest.mark.parametrize("raw, fresh", [
    ("not json", False),
    ('{"error": {"code": 1}}', False),  # valid JSON, no price in it
    ('[{"s": "BTCUSDT", "c": "65000"}]', True),
])
def test_only_a_message_that_carries_prices_counts_as_fresh(monkeypatch, raw, fresh):
    feed = ws_feed.BinancePriceFeed()
    seen = []

    class _WS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def __aiter__(self):
            yield raw
            seen.append(feed.is_fresh(10))  # state right after the message was handled
            feed.stop()

    monkeypatch.setattr(ws_feed.websockets, "connect", lambda url: _WS())
    asyncio.run(feed.run())

    assert seen == [fresh]
