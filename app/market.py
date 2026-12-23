"""
Market data for FINDMY-FM (lean rebuild).

Thin TTL-caching layer over the pluggable ccxt provider (`app.data.providers`),
so prices and lot-size info come from the configured `live_exchange` — not a
hardcoded venue. No API key required (public data only). All network failures
degrade gracefully to cached/last-known or safe-default values.
"""

from __future__ import annotations

import logging
import time

from app.config import settings
from app.data.providers import live_provider

logger = logging.getLogger(__name__)

_DEFAULT_INFO = {
    "symbol": "",
    "minQty": 0.00001,
    "maxQty": 10000.0,
    "stepSize": 0.00001,
    "minNotional": 10.0,
}

_price_cache: dict[str, float] = {}
# When each symbol was last actually priced. Per symbol, not one global stamp: a fetch or WS tick
# for BTC says nothing about how old the cached SOL price is.
_price_ts: dict[str, float] = {}
_exchange_info_cache: dict[str, dict] = {}

# Live-instance-only WS price feed (app.data.ws_feed.BinancePriceFeed). None on paper — every
# branch below that checks it is dead code there, so paper behavior is byte-for-byte unchanged.
_ws_feed = None


def register_ws_feed(feed) -> None:
    """Register the live WS price feed (called once from ws_feed.start())."""
    global _ws_feed
    _ws_feed = feed


def unregister_ws_feed() -> None:
    """Clear the registered WS feed (called from ws_feed.stop())."""
    global _ws_feed
    _ws_feed = None


def note_ws_prices(prices: dict[str, float]) -> None:
    """Warm the existing TTL cache from a live WS ticker push (the WS feed's on_prices callback).

    Updates the same ``_price_cache``/``_price_ts`` that REST fetches use, so a
    force=False caller already benefits without any other code path changes."""
    if prices:
        _store_prices(prices)


def _store_prices(prices: dict[str, float]) -> None:
    """Cache ``prices`` and stamp exactly the symbols they cover."""
    _price_cache.update(prices)
    _price_ts.update(dict.fromkeys(prices, time.time()))


def price_age(symbol: str) -> float | None:
    """Seconds since ``symbol`` was last priced (WS or REST); None if it never was. Memory only."""
    ts = _price_ts.get(symbol)
    return None if ts is None else max(0.0, time.time() - ts)


def known_price_age(symbol: str) -> float | None:
    """Like ``price_age``, but also counts the provider's shared all-pairs ticker map, which most
    fetches fill for every coin at once. Memory only, no lock. Never raises."""
    ages = [price_age(symbol)]
    try:
        ages.append(live_provider().known_ticker_age(symbol))
    except Exception as exc:
        logger.debug("known ticker age unavailable: %s", exc)
    known = [a for a in ages if a is not None]
    return min(known) if known else None


def cached_prices(symbols: list[str]) -> dict[str, float]:
    """Return ONLY prices already warm in the TTL cache for ``symbols`` — NEVER touches the
    network, not even on a miss. A symbol with no cached price is simply absent from the
    result. For the fast exit loop (app.kss.service.run_fast_exit), which must be structurally
    incapable of making a REST call: reading `_price_cache` directly is the only way to
    guarantee that regardless of any future change to this module's fallback logic."""
    if not symbols:
        return {}
    return {s: _price_cache[s] for s in symbols if s in _price_cache}


def ws_feed_fresh() -> bool:
    """True when a WS price feed is registered (live, or paper with `paper_ws_prices`) AND has
    produced a message within `settings.ws_stale_sec`. False, never raises, when no feed is
    registered — the paper default with the knob off."""
    return _ws_feed is not None and _ws_feed.is_fresh(settings.ws_stale_sec)


def get_current_prices(symbols: list[str], force: bool = False) -> dict[str, float]:
    """Return {symbol: usd_price} for the given base symbols, using a TTL cache.

    ``force=True`` bypasses the TTL cache (forces a fresh fetch) — used by the fast position-guard so
    it never acts on a stale ticker when checking a trailing stop. While the WS feed is fresh a
    forced read is served from the cache too, but only for symbols whose OWN price is within the
    TTL: a live socket does not mean this coin has ticked."""
    if not symbols:
        return {}

    # A connected, fresh WS feed already keeps the cache warmer than any REST poll could, so a
    # forced read may use it. _ws_feed is always None on paper by default: there force = REST.
    use_cache = not force or ws_feed_fresh()
    now = time.time()
    cached = {
        s: _price_cache[s] for s in symbols
        if use_cache and s in _price_cache and now - _price_ts.get(s, 0.0) < settings.price_cache_ttl
    }
    missing = [s for s in symbols if s not in cached]
    if not missing:
        return cached

    try:
        # ``fresh=force``: a forced read the WS cache could not serve must reach the venue, not
        # the provider's 60s ticker cache (hard-SL pricing when the WS is down or silent).
        fetched = live_provider().get_prices(missing, fresh=force)
    except Exception as exc:  # whole exchange unavailable
        logger.warning("%s price fetch failed: %s", settings.live_exchange, exc)
        return cached

    if fetched:
        _store_prices(fetched)
    return {**cached, **fetched}


def non_trading_bases() -> set[str]:
    """Bases whose pair on the live exchange is not open for trading (Binance BREAK/HALT, see
    ``CcxtProvider.non_trading_bases``). Used by the entry guard (``asset_guard``) and the paper
    BUY fill guard (``orders``), never by an exit path. Never raises: any failure is an empty
    set (fail open), so a venue hiccup cannot block anything."""
    try:
        return set(live_provider().non_trading_bases())
    except Exception as exc:
        logger.warning("%s market status failed: %s", settings.live_exchange, exc)
        return set()


def known_non_trading_bases() -> set[str]:
    """``non_trading_bases`` without any network or lock, from what the last scan loaded (see
    ``CcxtProvider.known_non_trading_bases``). For display/alerts. Never raises."""
    try:
        return set(live_provider().known_non_trading_bases())
    except Exception as exc:
        logger.debug("known market status unavailable: %s", exc)
        return set()


def get_exchange_info(symbol: str) -> dict:
    """Return lot-size/precision info for a symbol; cached; safe defaults on failure."""
    if symbol in _exchange_info_cache:
        return _exchange_info_cache[symbol]
    try:
        info = live_provider().get_exchange_info(symbol)
    except Exception as exc:
        logger.warning("%s exchange info failed for %s: %s", settings.live_exchange, symbol, exc)
        return {**_DEFAULT_INFO, "symbol": symbol}
    _exchange_info_cache[symbol] = info
    return info


def get_unrealized_pnl(
    symbol: str, quantity: float, avg_price: float, current_price: float | None = None
) -> tuple[float, float]:
    """Return (unrealized_pnl, market_value) for a position."""
    if current_price is None:
        current_price = get_current_prices([symbol]).get(symbol)
        if not current_price:
            return 0.0, 0.0
    market_value = quantity * current_price
    return market_value - (quantity * avg_price), market_value


def clear_cache() -> None:
    """Clear all in-process caches (used in tests)."""
    _price_cache.clear()
    _price_ts.clear()
    _exchange_info_cache.clear()
