"""
Multi-agent scanner — the decision layer that ties everything together.

For each symbol in the universe (watchlist ∪ top-N by volume):
  1. fetch real historical candles from the (no-key) data provider
  2. estimate the KSS win-rate via backtest
  3. collect votes from the quant agents (+ the backtest agent)
  4. aggregate into a consensus % and decide trade/skip against the thresholds
  5. persist ScanRun / AgentVoteRecord / Candidate + AuditLog (full audit trail)
  6. for a "trade" decision, open a KSS session:
       - semi-auto: wave 0 lands in the pending-approval queue (human approves)
       - full-auto (settings.auto_trade): wave 0 is auto-approved (still risk-checked)

Nothing bypasses the approval queue; full-auto just adds an audited auto-approval.
The ≥80% win-rate and ≤30-day deadline gates live in app.agents.aggregator.decide
and app.config.settings.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app import audit, costengine, execution, hyperopt, ml, orders, runtime
from app.agents import SIGNAL_AGENTS, BacktestAgent, aggregate, decide
from app.backtest import estimate_win_rate
from app.config import settings
from app.data import candle_cache
from app.data.providers import CcxtProvider, data_provider
from app.kss import service
from app.models import SESSION_ACTIVE, AgentVoteRecord, Candidate, KssSession, ScanRun
from app.ta import bundle as ta_bundle

logger = logging.getLogger(__name__)

_MIN_CANDLES = 30

# Parallel OHLCV fetch workers: runtime-configurable via settings.scan_fetch_workers. Each
# worker owns an independent ccxt client (its own rate limiter), so this directly scales the
# burst rate against the exchange's per-IP weight limit — keep it modest.

# Only one scan may run at a time. A full scan holds a long write transaction (hundreds of
# candidates + votes + audit rows); a second concurrent scan — e.g. a manual /api/scan landing
# during the scheduler's cycle — collided on the SQLite writer and raised "database is locked".
# A non-blocking mutex makes the second caller fail fast with ScanInProgress instead.
_scan_lock = threading.Lock()


class ScanInProgress(RuntimeError):
    """Raised by run_scan when another scan already holds the scan lock."""

# The Grok review batch size is the runtime setting ``grok_scanner_batch_max`` (default 60):
# candidates are sorted by ``_open_rank_key`` descending (consensus first, NOT expectancy — the
# backtest metrics saturate) and the top N enter the single LLM call. Set it
# high enough to cover every 'trade' candidate so none opens unreviewed. Under fail_mode="closed"
# any symbol beyond the cap has no explicit endorse verdict and does NOT open this scan (same as a
# Grok outage); under fail_mode="open" (default) it opens as before.


_thread_local_providers = threading.local()


def _provider_factory(exchange_id: str) -> CcxtProvider:
    """Return a CcxtProvider cached PER (exchange_id, calling thread).

    Called inside each ThreadPoolExecutor worker so every thread owns its own ccxt client —
    ccxt sync instances share HTTP session state and are NOT thread-safe across concurrent
    callers, so one-client-per-worker (rather than a single shared client) avoids locks and
    delivers true parallelism.

    Fix A (2026-09-01): this used to construct a *fresh* CcxtProvider on every call, but the
    caller (`_prefetch_candles`'s pool, via `candle_cache.get_candles`) invokes it once per
    SYMBOL, not once per worker thread's lifetime — a cold CcxtProvider re-downloads
    exchangeInfo on its first real call (~22 weight, ~17.5 MB), so a 100-symbol cold scan
    across 2 workers paid that cost up to 100 times (~2,200 weight) for clients that were then
    thrown away. `threading.local()` gives each worker ONE client per exchange that it reuses
    across every symbol a THREAD handles.

    Fix B (2026-09-01): Fix A's own docstring used to claim this reuse spans "every symbol it
    handles this scan (and the next)" — false. `_prefetch_candles` used to build a brand-new
    `ThreadPoolExecutor` on every call (`with ThreadPoolExecutor(...) as pool:`); leaving that
    `with` block joins and destroys the pool's worker threads, taking their `threading.local()`
    slots (and cached CcxtProvider clients) down with them. `_prefetch_candles` runs at least
    TWICE per scheduler cycle (`prefetch_universe_candles`'s off-lock warm-up, then
    `_run_scan_locked`'s own miss-fetch), so every cycle still cold-built up to
    `scan_fetch_workers` clients TWICE. The pool is now a lazily-created MODULE-LEVEL singleton
    (see `_fetch_pool` below) that outlives any single call, so a worker thread — and the
    provider cache this function stores on it — really does persist "this scan and the next".
    Races are still avoided because each thread only ever reads/writes its OWN
    `threading.local()` slot, never another thread's.
    """
    cache: dict[str, CcxtProvider] | None = getattr(_thread_local_providers, "cache", None)
    if cache is None:
        cache = {}
        _thread_local_providers.cache = cache
    provider = cache.get(exchange_id)
    if provider is None:
        provider = CcxtProvider(exchange_id)
        cache[exchange_id] = provider
    return provider


def reset_provider_factory_cache() -> None:
    """Drop the thread-local provider cache (tests only — the real cache is meant to
    outlive a scan; this exists so a test's monkeypatched CcxtProvider does not leak into
    a later test on the SAME thread)."""
    _thread_local_providers.cache = {}


# Fix B (2026-09-01): the OHLCV fetch pool, lazily built ONCE and reused by every
# `_prefetch_candles` call for the rest of the process's life. `_prefetch_candles` used to
# open a fresh `ThreadPoolExecutor` per call inside a `with` block, which joins and destroys
# the pool's worker threads (and their `threading.local()` provider caches) the moment that
# call returns — so the "each worker keeps its client across scans" story in
# `_provider_factory` was never actually true; every call cold-built its clients again.
#
# `scan_fetch_workers` is read only here, at construction — it is not runtime-tunable (no
# code path reloads it into a live pool), so there is deliberately no resize logic: once
# built, `_fetch_pool` keeps its worker count for the rest of the process.
#
# Never wrap this in a `with` block or call `.shutdown()` on it in production code —
# `concurrent.futures` registers its own `atexit` hook that joins every live executor before
# interpreter shutdown, so this needs no explicit teardown.
_fetch_pool: ThreadPoolExecutor | None = None
_fetch_pool_lock = threading.Lock()


def _get_fetch_pool() -> ThreadPoolExecutor:
    """Return the module-level OHLCV fetch pool, building it on first use."""
    global _fetch_pool
    if _fetch_pool is None:
        with _fetch_pool_lock:
            if _fetch_pool is None:
                _fetch_pool = ThreadPoolExecutor(max_workers=max(1, settings.scan_fetch_workers))
    return _fetch_pool


def reset_scan_fetch_pool() -> None:
    """Tests only: drop the module-level fetch pool so the next call rebuilds it (e.g. after
    monkeypatching `settings.scan_fetch_workers`, or to isolate a test from whatever pool an
    earlier test already warmed up). Shuts the old pool down without waiting — there should be
    no in-flight work between tests."""
    global _fetch_pool
    pool, _fetch_pool = _fetch_pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def _prefetch_candles(
    exchange_id: str,
    symbols: list[str],
    timeframe: str,
    limit: int,
) -> tuple[dict[str, tuple[list, bool]], bool]:
    """Warm the candle cache for *symbols* in parallel.

    Returns ``(results, aborted)``: *results* is a dict ``symbol -> (candles, was_hit)`` for
    every symbol in the input list. Cache-hit symbols are resolved immediately without
    spawning a thread; only cache-miss symbols are fetched in the shared fetch pool (up to
    ``settings.scan_fetch_workers`` concurrent threads — see ``_get_fetch_pool``). *aborted*
    is True iff a rate/weight hold started MID-SWEEP and cut the miss set short (item 5
    below) — false for every other outcome, including a hold that was already active before
    this call started (that case has its own explicit caller-side check/audit; see
    ``prefetch_universe_candles``).

    Any individual symbol failure returns ``([], False)`` — the caller treats
    that as thin data and audits via *skipped_thin_data* (unchanged behaviour).

    Fix B4 (scan-sweep rate circuit): a rate/weight hold means the exchange already told us
    to back off — spending this cycle's network budget on the miss set would just re-trip it
    (or pile more weight onto an active 418 ban). Cache hits above are served for free either
    way; only the NETWORK fetch for misses is skipped. This is "wherever the scan's candle
    sweep iterates symbols" — both `prefetch_universe_candles` (the off-lock warm-up) and
    `_run_scan_locked`'s own miss-fetch call this same function, so the check here covers
    both. This never touches `market.get_current_prices` (the exit-guard's SL price feed) —
    only this BULK scan fetch honors the hold.
    """
    results: dict[str, tuple[list, bool]] = {}
    misses: list[str] = []

    # First pass: collect hits without touching the network.
    for sym in symbols:
        key = (exchange_id, sym, timeframe)
        entry = candle_cache._cache.get(key)
        if entry is not None and entry.is_fresh(timeframe):
            results[sym] = (entry.candles, True)
        else:
            misses.append(sym)

    if not misses:
        return results, False

    if execution.rate_hold_active():
        return results, False

    # Second pass: fetch misses in parallel. `_rate_abort`: the first worker whose fetch comes
    # back empty while a rate hold is now active (set by `note_rate_error` somewhere on the
    # failed call — see providers.py/candle_cache.py) stops the REST of this cycle's misses
    # from being attempted, rather than every remaining symbol individually tripping the same
    # hold. get_candles's signature is unchanged — this reads the shared hold flag rather than
    # having the fetch report its own classification.
    _rate_abort = threading.Event()

    def _fetch(sym: str) -> tuple[str, list, bool]:
        if _rate_abort.is_set():
            return sym, [], False
        candles, hit = candle_cache.get_candles(
            exchange_id, sym, timeframe, limit, _provider_factory
        )
        if not candles and not hit and execution.rate_hold_active():
            _rate_abort.set()
        return sym, candles, hit

    pool = _get_fetch_pool()
    futures = {pool.submit(_fetch, sym): sym for sym in misses}
    for future in as_completed(futures):
        sym, candles, hit = future.result()
        results[sym] = (candles, hit)

    return results, _rate_abort.is_set()

# Bars per day for each supported timeframe — used to convert the lookback_days setting
# into the correct bar ``limit`` regardless of the active timeframe.
_BARS_PER_DAY: dict[str, float] = {
    "1m": 1440.0, "3m": 480.0, "5m": 288.0, "15m": 96.0, "30m": 48.0,
    "1h": 24.0, "2h": 12.0, "4h": 6.0, "6h": 4.0, "8h": 3.0, "12h": 2.0,
    "1d": 1.0, "3d": 1 / 3, "1w": 1 / 7,
}


def _tp_cannot_clear_gate(tp_pct: float) -> bool:
    """True when a symbol's OWN take-profit puts the expectancy gate out of reach forever.

    Expectancy tops out at ``tp − round_trip_cost``, so the ceiling is per-symbol once autotune
    gives each one its own take-profit. The scan-level alarm only compares the gate against the
    ceiling of the GLOBAL ``scan_tp_pct`` and is blind to this: on the live book (2026-08-30)
    TRX's autotuned tp of 1.24 gave it a ceiling of 0.94 against a 2.16 gate, so it was dropped
    from every scan forever while the global alarm stayed quiet, because the global ceiling
    (2.70) clears the gate comfortably. Same silent-100%-skip failure, one level down.

    0 = the operator removed the gate.
    """
    return (settings.min_expectancy_pct > 0
            and costengine.expectancy_ceiling_pct(tp_pct) < settings.min_expectancy_pct)


def _first_wave_too_small(first_wave_usd: float) -> bool:
    """True when WAVE 0 is worth less than the scanner's floor.

    Such a session can never place a valid order — wave 0 lands on the symbol's minimum
    quantity and the venue rejects it — but it still holds a concurrency slot, and once every
    slot is held the scanner stops scanning. 0 = the operator removed the floor.

    Measured against wave 0, NOT the whole ladder: minNotional is enforced per ORDER, and KSS
    splits the fund 1:2:3:… so wave 0 is only about a tenth of a four-wave ladder. Gating on
    the ladder total let through precisely the sessions the venue then refused — on the default
    `kss_first_wave_usd = 0`, BTC and BNB both clear a $10 ladder floor with a wave 0 under
    Binance's $5 minNotional.

    LIVE only: minNotional is the exchange's rule, and paper fills whatever it is given. On
    paper a tiny order is merely a tiny simulated trade, not a slot that can never fill.
    """
    from app import execution

    floor = settings.scan_min_notional
    return floor > 0 and first_wave_usd < floor and execution.live_enabled()


def _days_to_bars(days: int, timeframe: str) -> int:
    """Convert a lookback in calendar days to the nearest whole number of bars.

    Falls back to 1 bar/day for unknown timeframes, which is safe (returns *days*
    unchanged) and avoids silently under-fetching on new timeframe strings.

    On an INTRADAY timeframe the same calendar window explodes — 365 days is 365 daily bars
    but 105,120 five-minute ones — so ``settings.intraday_max_bars`` caps it (0 = no cap).
    The venue answers at most 1000 candles per request, so without the cap every symbol would
    page for minutes; before the paging existed it silently returned 3.5 days of data while
    every label still said a year.
    """
    bars_per_day = _BARS_PER_DAY.get(timeframe, 1.0)
    bars = max(_MIN_CANDLES, round(days * bars_per_day))
    cap = settings.intraday_max_bars
    if cap > 0 and bars_per_day > 1.0:  # intraday only — a daily window is already small
        bars = min(bars, cap)
    return bars


_UNIVERSE_TTL_HOURS = 24  # B7: how long the cached exchange symbol list stays fresh


def _universe(db: Session, provider) -> list[str]:
    """Watchlist first, then ALL pairs above the liquidity floor, capped for safety.

    The exchange symbol list is cached in runtime_config with a timestamp so a transient
    provider hiccup reuses the last *fresh* universe instead of silently collapsing the scan
    to the watchlist alone.  The cache is only written when the symbol list actually changes
    (avoids per-scan DB churn) and expires after ``_UNIVERSE_TTL_HOURS`` hours so it never
    drifts stale forever.  Degradation is audit-logged so it surfaces in the Nhật ký feed.
    """
    symbols = list(settings.watchlist)
    fetched: list[str] = []
    try:
        fetched = [s for s in provider.all_symbols(settings.min_quote_volume) if s not in symbols]
    except Exception as exc:  # provider hiccup shouldn't kill the scan
        logger.warning("all_symbols failed: %s", exc)

    if fetched:
        # Write only when the symbol list has changed — avoids per-scan DB churn (B7).
        cached_raw = runtime.get(db, "scanner_last_universe")
        existing: list[str] = []
        if cached_raw:
            try:
                payload = json.loads(cached_raw)
                existing = payload.get("symbols", []) if isinstance(payload, dict) else payload
            except (ValueError, TypeError):
                pass
        if existing != fetched:
            runtime.set(db, "scanner_last_universe",
                        json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "symbols": fetched}))
    else:
        # Provider returned nothing — try the cache but honour the TTL (B7).
        cached_raw = runtime.get(db, "scanner_last_universe")
        if cached_raw:
            try:
                payload = json.loads(cached_raw)
                if isinstance(payload, dict):
                    cached_syms = payload.get("symbols", [])
                    cached_ts_str = payload.get("ts")
                    if cached_ts_str:
                        cached_ts = datetime.fromisoformat(cached_ts_str)
                        # Make aware if stored without tzinfo (legacy rows).
                        if cached_ts.tzinfo is None:
                            cached_ts = cached_ts.replace(tzinfo=timezone.utc)
                        age_h = (datetime.now(timezone.utc) - cached_ts).total_seconds() / 3600
                        if age_h <= _UNIVERSE_TTL_HOURS:
                            fetched = [s for s in cached_syms if s not in symbols]
                        else:
                            logger.warning("universe cache expired (%.0fh old) — watchlist only", age_h)
                    else:
                        fetched = [s for s in cached_syms if s not in symbols]
                else:
                    # Legacy plain-list value — migrate transparently.
                    fetched = [s for s in payload if s not in symbols]
            except (ValueError, TypeError):
                fetched = []
        audit.log(db, "scanner", "universe_degraded", entity="scan",
                  reused=len(fetched), source="cache" if fetched else "watchlist_only")

    # Apply the asset guard BEFORE the scan_max_symbols cut, not after: filtering after the cut
    # would let a blocked coin (Monitoring/stock-token/etc.) occupy one of the N slots forever,
    # crowding out a healthy coin further down the volume ranking that could have used it.
    from app.data import asset_guard

    combined = symbols + fetched
    filtered = asset_guard.filter_blocked(db, combined)
    return filtered[: settings.scan_max_symbols]


def _thresholds() -> dict:
    return {
        "min_win_rate": settings.min_win_rate,
        "min_confidence": settings.min_confidence,
        "deadline_days": settings.deadline_days,
    }


# Every knob that shapes which coin is picked. `_thresholds()` cannot carry these — it is
# splatted into `decide()` — so the snapshot lives separately.
_SNAPSHOT_KNOBS = (
    "min_win_rate", "min_confidence", "deadline_days", "min_trials", "min_expectancy_pct",
    "min_net_edge", "max_loss_rate", "max_avg_mae_pct", "scan_distance_pct", "scan_tp_pct",
    "scan_max_waves", "scan_max_symbols", "min_quote_volume", "max_concurrent_sessions",
    "max_new_sessions_per_scan", "max_sessions_per_symbol", "max_session_deploy_usd",
    "kss_first_wave_usd", "block_downtrend_adx", "entry_momentum_gate", "entry_rsi_max", "rel_strength_enabled",
    "rel_strength_lookback_bars", "rel_strength_margin_pct", "mae_quartile_gate_enabled",
    "regime_ramp_enabled", "strategy_router_enabled", "autotune_levels_enabled",
    "autotune_tp_atr_mult", "autotune_dca_atr_mult", "grok_scanner_enabled", "ml_enabled",
)


def _scan_snapshot(btc_ret: float | None, breadth: float | None) -> dict:
    """The full active gate configuration plus the two market-level numbers, for ScanRun.params.

    Before this, `params` carried 3 of ~20 knobs, and `_btc_ret` / breadth were computed and
    thrown away (breadth only when the ramp was both enabled AND biting). Any retrospective
    study that assumed a constant knob set across a candidate history was therefore wrong —
    `min_expectancy_pct` alone moved to 2.16 mid-history. Snapshot, never read back by the
    scanner itself.
    """
    snap = {k: getattr(settings, k, None) for k in _SNAPSHOT_KNOBS}
    snap["consensus_weights"] = None            # filled by run_scan (needs the db session)
    snap["btc_ret"] = round(btc_ret, 6) if btc_ret is not None else None
    snap["breadth"] = round(breadth, 4) if breadth is not None else None
    # grok_scanner_enabled above is the raw knob; the gate that actually runs is
    # grok.scanner_enabled() (knob AND a non-empty xai_api_key). acaec7f fixed the same lie in
    # /api/automation — live has the knob on with no key, so every scan row was recording a gate
    # that never ran. Keep the raw knob (for "what was configured") and add the effective value
    # beside it (for "what happened"), mirroring routes._grok_scanner_active's enabled/active pair.
    from app.orchestrator import grok  # lazy — avoid import-time coupling

    snap["grok_scanner_active"] = grok.scanner_enabled()
    return snap


def _effective_params(db: Session, symbol: str) -> tuple[float, float, int]:
    """Return (distance_pct, tp_pct, max_waves) for a symbol.

    Uses hyperopt-tuned values when hyperopt_enabled and a row exists;
    falls back to global scan_* defaults in all other cases.

    Design: hyperopt tunes WATCHLIST symbols only; this function falls back to global
    scan_* params for non-watchlist (universe) symbols by design. This keeps tuning
    focused and allows the global defaults to govern exploration.
    """
    if settings.hyperopt_enabled:
        row = hyperopt.best_params(db, symbol)
        if row is not None:
            return row.distance_pct, row.tp_pct, _affordable(db, row.distance_pct, row.max_waves)
    # Autotune stage 2: levels derived from THIS symbol's realised volatility. Hyperopt tunes
    # a handful of watchlist symbols; this covers the rest, which is most of the universe.
    from app import autotune

    fitted = autotune.levels_for(db, symbol)
    if fitted is not None:
        return (fitted["distance_pct"], fitted["tp_pct"],
                _affordable(db, fitted["distance_pct"], settings.scan_max_waves))
    return (settings.scan_distance_pct, settings.scan_tp_pct,
            _affordable(db, settings.scan_distance_pct, settings.scan_max_waves))


def _affordable(db: Session, distance_pct: float, waves: int) -> int:
    """The ladder length the account can fund, capped at the configured one — see
    ``service.affordable_max_waves``. Applied HERE, in the one place a new session's shape is
    decided, so the win-rate evaluation downstream judges the ladder that will actually run
    rather than one the book could never pay for. ``min_fundable_ladders=0`` (default) is a
    straight pass-through."""
    return service.affordable_max_waves(db, distance_pct, waves)


def prefetch_universe_candles(db: Session) -> int:
    """Warm the OHLCV candle cache for the whole universe OUTSIDE the scheduler ``_work_lock``,
    so the slow cold-cache fetch no longer blocks the fast 90s position-guard (which needs the
    same lock). Read-only w.r.t. session/position/order rows — only the in-process candle cache
    is written, and that is independent of any DB row, so warming it off-lock is race-free.

    Uses the SAME ``exchange``/``timeframe``/``limit``/``_universe`` the locked ``run_scan`` uses,
    so the warmed entries match exactly what ``run_scan`` then requests (the universe is a superset
    of run_scan's ``to_fetch``). Best-effort: any failure just leaves ``run_scan`` to fetch under
    the lock exactly as before. Returns the number of symbols warmed.

    NOT read-only w.r.t. the DB: on top of the pre-existing hold-already-active audit row
    below, item 5 (2026-09-01) writes ONE ``scan_rate_hold``/``sweep_abort`` row when a
    rate/weight hold starts MID-sweep and cuts this call's own fetch short (see
    ``_prefetch_candles``'s *aborted* return value) — one row per cycle, deliberate; every
    other write in this function stays confined to the in-process candle cache.

    Fix B4 (scan-sweep rate circuit): if a rate/weight hold is already active when this
    starts, the WHOLE sweep — including ``_universe()``'s own network call — is skipped this
    cycle with one log line + one audit row (action ``scan_rate_hold``), instead of letting
    every universe symbol individually fail into the same hold. ``_prefetch_candles`` itself
    also honours the hold (so ``_run_scan_locked``'s own miss-fetch is covered too); the audit
    row here is specific to THIS entry point. Never touches ``market.get_current_prices`` (the
    90s position-guard's SL price feed) — exits keep their normal cache/WS/REST flow.
    """
    if execution.rate_hold_active():
        logger.warning(
            "prefetch_universe_candles: rate/weight hold active — skipping this cycle's "
            "candle sweep"
        )
        audit.log(db, "scanner", "scan_rate_hold", entity="prefetch",
                  reason="rate/weight hold active")
        db.commit()
        return 0
    provider = data_provider()
    universe = _universe(db, provider)
    limit = _days_to_bars(settings.backtest_lookback_days, settings.backtest_timeframe)
    warmed, aborted = _prefetch_candles(
        settings.data_exchange, universe, settings.backtest_timeframe, limit
    )
    if aborted:
        # Item 5: a mid-sweep rate hold cut this fetch short — without this row the remaining
        # symbols just look like ordinary thin-data skips downstream, which is a misleading
        # diagnosis (they were never actually fetched, not found empty).
        audit.log(db, "scanner", "scan_rate_hold", entity="sweep_abort",
                  reason="rate/weight hold started mid-sweep", where="prefetch_universe_candles")
        db.commit()
    # Autotune stage 2 lives here rather than inside the scan: when every session slot is full
    # the scan is skipped entirely (capital saturated), and the levels would then go stale for
    # exactly as long as the app is busiest. This runs on the candles just warmed, off-lock,
    # costing nothing extra.
    try:
        from app import autotune

        autotune.fit_levels(db, {s: c for s, (c, _hit) in (warmed or {}).items()})
    except Exception:  # never let tuning break the prefetch
        logger.exception("autotune: fitting levels from the prefetch failed")

    # Market-wide crash watch rides the same warmed candles for the same reason autotune does:
    # the data is already here, so it costs no extra exchange weight. Alert only — it never
    # touches an order (see app/crash_watch.py for the measurement that killed the halt half).
    try:
        from app import crash_watch

        crash_watch.evaluate(db, {s: c for s, (c, _hit) in (warmed or {}).items()})
    except Exception:  # a missed alert must never break the prefetch
        logger.exception("crash_watch: evaluating market-wide breadth failed")
    return len(universe)


def run_scan(db: Session, mode: str | None = None) -> dict:
    """Run one full scan; returns {scan_id, mode, candidates:[...]}.

    Serialised by `_scan_lock`: raises ScanInProgress if another scan is already running
    (prevents two scans colliding on the SQLite writer — 'database is locked')."""
    if not _scan_lock.acquire(blocking=False):
        raise ScanInProgress("a scan is already in progress")
    try:
        return _run_scan_locked(db, mode)
    finally:
        _scan_lock.release()


def _run_scan_locked(db: Session, mode: str | None = None) -> dict:
    _scan_start_mono = time.monotonic()  # S2: wall-clock for scan_duration_ms
    provider = data_provider()
    mode = mode or ("auto" if settings.auto_trade else "semi")

    # (No deadline sweep here: the scheduler sweeps right before every scan, and a manual /api/scan
    # need not close deadlines — a second, unguarded call could abort the scan.)

    # Pre-scan capacity gate (user req): if NO new session can open — the concurrency cap is hit
    # or the deployable budget / 25% backup reserve is exhausted — skip the WHOLE scan. Otherwise
    # we fetch+backtest ~300 coins only to record a wall of "Bỏ qua: vượt ngân sách" Candidate
    # rows + audit lines (junk data + log spam) when nothing can open anyway. TP/SL management
    # earlier in the cycle frees capital, so the next cycle re-checks. Fail-open on a probe error
    # so a transient glitch never silently halts scanning.
    try:
        can_open, why = _has_open_capacity(db)
    except Exception:  # never let the probe block a scan
        can_open, why = True, ""
    if not can_open:
        # Snapshot the configuration here too. On the live book 90 of 99 scans in a day end on
        # this branch (the 6-session cap is nearly always binding), so recording only three
        # knobs here would leave the configuration timeline blank for 90% of the history —
        # the exact gap that makes a retrospective study assume knobs it cannot verify.
        # btc_ret/breadth are None by construction: no candles are fetched on this path.
        scan = ScanRun(mode=mode, universe_size=0, params=json.dumps(
            _scan_snapshot(None, None)
            | {"consensus_weights": runtime.get_consensus_weights(db), "skipped": why}))
        db.add(scan)
        db.flush()
        audit.log(db, "scanner", "scan_skipped", entity=f"run:{scan.id}", reason=why)
        db.commit()
        return {"scan_id": scan.id, "mode": mode, "candidates": [], "skipped": why}

    # Load ML model once for the whole scan; None when ml disabled.
    ml_model = ml.load_latest(db) if settings.ml_enabled else None

    # S6: per-stage monotonic checkpoints — accumulated ms totals, cheap.
    _t0 = time.monotonic()
    universe = _universe(db, provider)
    t_universe_ms = int((time.monotonic() - _t0) * 1000)

    scan = ScanRun(mode=mode, universe_size=len(universe), params=json.dumps(_thresholds()))
    db.add(scan)
    db.flush()
    audit.log(db, "scanner", "scan_start", entity=f"run:{scan.id}", mode=mode,
              universe=len(universe))

    # Config-deadlock alarm: expectancy tops out at tp − round-trip cost, so a gate above that
    # ceiling skips the whole universe forever. The kss-settings endpoint now refuses such a pair,
    # but a value persisted before that guard (or an .env/default) still loads — so make the halt
    # loud instead of silent (2026-07-16: min_expectancy 3.0 vs a 2.70 ceiling ran 25 scans /
    # 12h with zero opens and no error anywhere).
    if costengine.expectancy_gate_unsatisfiable(settings.min_expectancy_pct, settings.scan_tp_pct):
        _ceiling = costengine.expectancy_ceiling_pct(settings.scan_tp_pct)
        logger.warning(
            "expectancy gate unsatisfiable: min_expectancy_pct=%.2f%% > ceiling %.2f%% "
            "(scan_tp %.2f%% − cost %.2f%%) — every candidate will skip; nothing can open",
            settings.min_expectancy_pct, _ceiling, settings.scan_tp_pct,
            costengine.round_trip_cost_pct(),
        )
        audit.log(db, "scanner", "gate_unsatisfiable", entity=f"run:{scan.id}",
                  min_expectancy_pct=settings.min_expectancy_pct,
                  expectancy_ceiling_pct=round(_ceiling, 2),
                  scan_tp_pct=settings.scan_tp_pct,
                  round_trip_cost_pct=round(costengine.round_trip_cost_pct(), 2))

    backtest_agent = BacktestAgent()
    candidates: list[Candidate] = []
    # Candidates that passed every deterministic gate; opened after the (optional)
    # batched Grok review so the LLM is a single call/scan, not one call/symbol.
    to_open: list[dict] = []
    _skipped_thin: list[str] = []  # B6: symbols skipped for insufficient candles

    # S3: cheap-gates-first — run the four deterministic block checks (cooldown /
    # loss-streak / per-symbol cap / OPUS-owned) for every universe symbol BEFORE
    # touching the candle cache.  Blocked symbols get a skip Candidate immediately
    # and are removed from the fetch set so they trigger ZERO OHLCV calls.
    _n_pre_blocked = 0
    to_fetch: list[str] = []
    for symbol in universe:
        block_reason = _trade_block_reason(db, symbol)
        if block_reason:
            _n_pre_blocked += 1
            cand = Candidate(
                scan_id=scan.id, symbol=symbol,
                consensus_pct=0.0, win_rate=0.0, win_rate_lb=0.0,
                expectancy=0.0, trials=0, est_days_to_tp=None,
                decision="skip",
                reason=f"pre-blocked: {block_reason}",
            )
            db.add(cand)
            db.flush()
            audit.log(db, "scanner", "candidate", entity=symbol, decision="skip",
                      consensus=0.0, win_rate=0.0, win_rate_lb=0.0,
                      expectancy=0.0, trials=0, loss_rate=0.0,
                      net_edge=0.0, days=None, pre_blocked=block_reason)
            candidates.append(cand)
        else:
            to_fetch.append(symbol)

    # S2: warm the candle cache for unblocked symbols only (blocked symbols have
    # already been recorded above and must not trigger any OHLCV network calls).
    limit = _days_to_bars(settings.backtest_lookback_days, settings.backtest_timeframe)
    exchange_id = settings.data_exchange
    _t_fetch = time.monotonic()
    # BTC is fetched as a REFERENCE even when it is not a candidate. `_btc_ref_return` reads
    # `candle_map["BTC"]`, and the map only holds symbols that survived `_trade_block_reason` —
    # so one open BTC session (with max_sessions_per_symbol=1), a BTC stop-cooldown or a
    # pending BTC sell removed the benchmark, `_btc_ret` became None, and BOTH the
    # relative-strength gate and the strategy router turned themselves off with no audit row
    # and no visible symptom. A benchmark must not be a function of whether we happen to hold it.
    # Fetched only when something actually reads the benchmark, so the S3 promise that a
    # pre-blocked symbol costs ZERO OHLCV calls still holds in the default configuration
    # (both consumers are off on live today) — one extra kline call, and only when it is used.
    _needs_btc_ref = settings.rel_strength_enabled or settings.strategy_router_enabled
    _ref_only = ["BTC"] if _needs_btc_ref and "BTC" not in to_fetch else []
    _candle_map, _fetch_aborted = _prefetch_candles(
        exchange_id, to_fetch + _ref_only, settings.backtest_timeframe, limit
    )
    if _fetch_aborted:
        # Item 5: without this row the symbols this abort cut short surface downstream as
        # ordinary `skipped_thin_data` — a misleading diagnosis (never fetched, not found
        # empty). One row per cycle at most, deliberate.
        audit.log(db, "scanner", "scan_rate_hold", entity="sweep_abort",
                  reason="rate/weight hold started mid-sweep", where=f"run:{scan.id}")
        db.commit()
    t_fetch_ms = int((time.monotonic() - _t_fetch) * 1000)
    # Count over the CANDIDATE set only: a reference-only BTC fetch is not a candidate and
    # must not shift the cache statistics that the scan-timing audit reports.
    _cache_hits = sum(1 for s in to_fetch if _candle_map.get(s, ([], False))[1])
    _cache_misses = len(to_fetch) - _cache_hits

    # S6: accumulate per-symbol backtest + votes time across the loop.
    t_backtest_ms = 0
    t_votes_ms = 0
    _n_skipped_thin = 0

    # Autotune stage 2: refit each symbol's levels from the candles this scan already fetched
    # (no extra requests), so _effective_params below opens sessions at volatility-appropriate
    # distances instead of one global number for BTC and a sub-cent coin alike.
    from app import autotune

    autotune.fit_levels(db, {s: c for s, (c, _hit) in _candle_map.items()})

    # BTC reference return for the relative-strength entry gate (computed once; None = gate off/no data)
    _btc_ret = _btc_ref_return(_candle_map, settings.rel_strength_lookback_bars)
    if _btc_ret is None and settings.rel_strength_enabled:
        # Say it out loud. A gate that switches itself off because a data fetch came back empty
        # must leave a trace, or the book records a scan that looks gated and was not.
        audit.log(db, "scanner", "btc_reference_missing", entity="BTC",
                  reason="no BTC candles: relative-strength gate and strategy router are inert")
    # P1 instrumentation: stamp the scan with the market state and the FULL knob set it ran
    # under. Breadth is computed unconditionally now — it used to exist only inside the
    # regime ramp, which is off, so no scan in the book records what the market was doing.
    scan.params = json.dumps(
        _scan_snapshot(_btc_ret, _market_breadth(_candle_map, to_fetch,
                                                 settings.rel_strength_lookback_bars))
        | {"consensus_weights": runtime.get_consensus_weights(db)}
    )
    for symbol in to_fetch:
        candles, _hit = _candle_map.get(symbol, ([], False))
        if len(candles) < _MIN_CANDLES:
            _skipped_thin.append(symbol)
            _n_skipped_thin += 1
            continue

        distance_pct, tp_pct, max_waves = _effective_params(db, symbol)

        # A take-profit whose ceiling sits under the gate can never pass, whatever the market
        # does — so backtesting it is wasted work, and letting it fall out unremarked is the
        # silent-skip failure the scan-level alarm exists to catch but cannot see per-symbol.
        if _tp_cannot_clear_gate(tp_pct):
            audit.log(db, "scanner", "tp_below_gate", entity=symbol, symbol=symbol,
                      tp_pct=round(tp_pct, 4),
                      ceiling_pct=round(costengine.expectancy_ceiling_pct(tp_pct), 4),
                      min_expectancy_pct=settings.min_expectancy_pct)
            logger.warning(
                "scan: %s can never pass — its tp %.2f%% caps expectancy at %.2f%%, under the "
                "%.2f%% gate", symbol, tp_pct,
                costengine.expectancy_ceiling_pct(tp_pct), settings.min_expectancy_pct)
            continue

        # Walk-forward: out-of-sample tail, with the live exits (stop-loss + fees) modelled
        # and overlapping entries decorrelated so the win-rate is realistic, not ~100%.
        _tb = time.monotonic()
        wr = estimate_win_rate(
            candles, distance_pct, max_waves,
            tp_pct, settings.deadline_days, split=settings.walk_forward_split,
            sl_pct=settings.sl_pct, cost_pct=costengine.round_trip_cost_pct(),
            spacing_days=settings.backtest_trial_spacing_days,
        )
        t_backtest_ms += int((time.monotonic() - _tb) * 1000)

        ctx = {
            "win_rate": wr["win_rate"], "win_rate_lb": wr["win_rate_lb"],
            "trials": wr["trials"],
            "avg_days_to_tp": wr["avg_days_to_tp"],
            "ml_model": ml_model,
        }

        _tv = time.monotonic()
        votes = [a.evaluate(symbol, candles, ctx) for a in SIGNAL_AGENTS]
        votes.append(backtest_agent.evaluate(symbol, candles, ctx))
        t_votes_ms += int((time.monotonic() - _tv) * 1000)

        for v in votes:
            db.add(AgentVoteRecord(scan_id=scan.id, symbol=symbol, agent_name=v.name,
                                   score=v.score, confidence=v.confidence, reason=v.reason))

        # S4: weights resolved at call time from runtime_config so dashboard edits
        # are picked up without a restart; backtest weight is 0 per S4 contract.
        consensus = aggregate(votes, weights=runtime.get_consensus_weights(db))
        net_edge = costengine.net_edge_pct(tp_pct)
        d = decide(
            consensus, wr["win_rate"], wr["avg_days_to_tp"],
            loss_rate=wr["loss_rate"], net_edge=net_edge,
            win_rate_lb=wr["win_rate_lb"], trials=wr["trials"], min_trials=settings.min_trials,
            expectancy=wr["expectancy"], min_expectancy=settings.min_expectancy_pct,
            max_loss_rate=settings.max_loss_rate, min_net_edge=settings.min_net_edge,
            **_thresholds(),
        )

        params_tag = f"d={distance_pct}/tp={tp_pct}/w={max_waves}"
        cand = Candidate(
            scan_id=scan.id, symbol=symbol, consensus_pct=consensus,
            win_rate=wr["win_rate"], win_rate_lb=wr["win_rate_lb"],
            expectancy=wr["expectancy"], trials=wr["trials"],
            # O-COPY/C1: persist the same drawdown evidence the gate trades on, so OPUS
            # can see it too. Pure persistence — does not feed back into any decision here.
            avg_mae=wr["avg_mae"], worst_mae=wr["worst_mae"],
            est_days_to_tp=wr["avg_days_to_tp"],
            decision=d["decision"],
            reason="; ".join(d["reasons"])
                   + f" | win_lb={wr['win_rate_lb']:.0f}% E={wr['expectancy']:+.2f}%"
                   + f" n={wr['trials']} win={wr['win_rate']:.0f}% loss={wr['loss_rate']:.0f}%"
                   + f" flat={wr['flat_rate']:.0f}% (stops={wr['stops']})"
                   + f" edge={net_edge:.2f}% | params {params_tag}",
        )
        # P1: the TA evidence is now built for EVERY candidate, not just the gate-bound ones,
        # and stored as JSON. A rejected coin used to leave nothing behind, so a study could
        # never ask "what did the scanner see when it said no?" — the one question that
        # decides whether a rejection was right. Costs one indicator pass per symbol on
        # candles already in memory; changes no decision.
        ta = ta_bundle.build(candles, db, symbol)
        cand.ta_json = json.dumps(ta)
        db.add(cand)
        db.flush()
        audit.log(db, "scanner", "candidate", entity=symbol, decision=d["decision"],
                  consensus=consensus, win_rate=wr["win_rate"], win_rate_lb=wr["win_rate_lb"],
                  expectancy=wr["expectancy"], trials=wr["trials"], loss_rate=wr["loss_rate"],
                  net_edge=net_edge, days=wr["avg_days_to_tp"])

        if d["decision"] == "trade":
            # `ta` is built above for every candidate now; gate-bound ones also carry the
            # compact human-readable tag on the reason, unchanged.
            cand.reason = (cand.reason or "") + f" | TA: {_ta_tag(ta)}"
            # Hard entry-timing gate: refuse a confirmed downtrend (HTF+ST both down, strong ADX)
            # — don't catch a falling knife. Deterministic mirror of Grok's commonest veto, so it
            # protects entries even when the Grok gate is off. The TA evidence now blocks the open
            # instead of only advising Grok.
            veto = _downtrend_veto(ta)
            knife = None if veto else _falling_knife_veto(ta)
            # Overheated-entry gate (off when entry_rsi_max=0): skip a coin whose daily RSI(14)
            # is already ≥ the limit — entries after a hot run earn less per $ of capital-day
            # (2.6y 1h study, docs/entry-pump-gate-2026-10-11/). Entry-only; exits never see it.
            rsi_block = None if (veto or knife) else _entry_rsi_veto(ta)
            # Drawdown gate (off when max_avg_mae_pct=0): reject coins whose backtested typical
            # deepest dip below avg is worse than the limit. avg_mae is ≤ 0, so "deeper" = more
            # negative than −max_avg_mae_pct.
            mae_block = None
            if not veto and not knife and not rsi_block and settings.max_avg_mae_pct > 0 \
                    and wr["avg_mae"] < -settings.max_avg_mae_pct:
                mae_block = (f"drawdown lịch sử TB {wr['avg_mae']:.1f}% "
                             f"sâu hơn -{settings.max_avg_mae_pct:.0f}%")
            # Relative-strength vs BTC: block coins materially weaker than BTC over the lookback.
            rs_block = None
            if not veto and not knife and not rsi_block and not mae_block:
                rs_block = _rel_strength_veto(candles, _btc_ret)
            if veto:
                cand.decision = d["decision"] = "skip"
                cand.reason = (cand.reason or "") + f" | chặn: {veto}"
                audit.log(db, "scanner", "skipped_downtrend", entity=symbol, reason=veto,
                          htf=ta.get("htf"), st=ta.get("st"), adx=ta.get("adx"))
            elif knife:
                cand.decision = d["decision"] = "skip"
                cand.reason = (cand.reason or "") + f" | chặn: {knife}"
                audit.log(db, "scanner", "skipped_entry_timing", entity=symbol, reason=knife,
                          st=ta.get("st"), macd_h=ta.get("macd_h"))
            elif rsi_block:
                cand.decision = d["decision"] = "skip"
                cand.reason = (cand.reason or "") + f" | chặn: {rsi_block}"
                audit.log(db, "scanner", "skipped_entry_rsi", entity=symbol, reason=rsi_block,
                          rsi=ta.get("rsi"))
            elif mae_block:
                cand.decision = d["decision"] = "skip"
                cand.reason = (cand.reason or "") + f" | chặn: {mae_block}"
                audit.log(db, "scanner", "skipped_entry_timing", entity=symbol, reason=mae_block,
                          avg_mae=wr["avg_mae"])
            elif rs_block:
                cand.decision = d["decision"] = "skip"
                cand.reason = (cand.reason or "") + f" | chặn: {rs_block}"
                audit.log(db, "scanner", "skipped_rel_strength", entity=symbol, reason=rs_block)
            else:
                # Regime router (docs/pyramid-up-plan.md): tag the candidate's strategy mode
                # from its TA before deferring the open. OFF by default (strategy_router_enabled
                # =False) → always 'dca_down', identical to pre-router behaviour.
                strategy_mode = _route_strategy_mode(ta, candles, _btc_ret)
                # Defer the actual open until after the batched Grok review.
                to_open.append({
                    "cand": cand, "symbol": symbol, "entry": candles[-1]["close"],
                    "distance_pct": distance_pct, "tp_pct": tp_pct, "max_waves": max_waves,
                    "consensus": consensus, "win_rate": wr["win_rate"],
                    "loss_rate": wr["loss_rate"], "net_edge": net_edge,
                    "expectancy": wr["expectancy"], "ta": ta,
                    "win_rate_lb": wr["win_rate_lb"], "trials": wr["trials"],
                    "avg_mae": wr["avg_mae"], "worst_mae": wr["worst_mae"],
                    "strategy_mode": strategy_mode,
                })
        candidates.append(cand)

    # B6: one compact audit entry per scan listing all thin/failed symbols together.
    if _skipped_thin:
        audit.log(db, "scanner", "skipped_thin_data", entity=f"run:{scan.id}",
                  count=len(_skipped_thin), symbols=",".join(_skipped_thin[:20]))

    _t_grok = time.monotonic()
    to_open = _drop_worst_mae_quartile(db, to_open)  # relative drawdown gate (Phase C2)
    _review_and_open(db, to_open, mode, per_scan_cap=_effective_open_cap(db, _candle_map, to_fetch))
    t_grok_open_ms = int((time.monotonic() - _t_grok) * 1000)
    # Split grok/open: grok is the dominant cost; open is fast DB work.
    # We cannot split them without modifying _review_and_open, so we report
    # the combined total as t_grok_ms and leave t_open_ms=0 (open is O(1) DB).
    t_grok_ms = t_grok_open_ms
    t_open_ms = 0  # open_session calls are embedded in _review_and_open

    # S2 + S6: emit scan timing + per-stage breakdown + cache stats into the cycle audit.
    scan_duration_ms = int((time.monotonic() - _scan_start_mono) * 1000)
    cache_total = _cache_hits + _cache_misses
    cache_hit_rate_pct = round(_cache_hits / cache_total * 100, 1) if cache_total else 0.0
    audit.log(db, "scanner", "scan_cycle", entity=f"run:{scan.id}",
              scan_duration_ms=scan_duration_ms,
              t_universe_ms=t_universe_ms,
              t_fetch_ms=t_fetch_ms,
              t_backtest_ms=t_backtest_ms,
              t_votes_ms=t_votes_ms,
              t_grok_ms=t_grok_ms,
              t_open_ms=t_open_ms,
              cache_hits=_cache_hits, cache_misses=_cache_misses,
              cache_hit_rate_pct=cache_hit_rate_pct,
              candidates=len(candidates),
              evaluated=len(to_fetch) - _n_skipped_thin,
              skipped_thin=_n_skipped_thin,
              pre_blocked=_n_pre_blocked)

    # S6: write a compact runtime snapshot so the scanner-stats partial can pull it
    # without a DB join on the audit log (simpler, cheaper).
    runtime.set(db, "scanner_last_stats", json.dumps({
        "scan_id": scan.id,
        "scan_duration_ms": scan_duration_ms,
        "t_universe_ms": t_universe_ms,
        "t_fetch_ms": t_fetch_ms,
        "t_backtest_ms": t_backtest_ms,
        "t_votes_ms": t_votes_ms,
        "t_grok_ms": t_grok_ms,
        "t_open_ms": t_open_ms,
        "cache_hits": _cache_hits,
        "cache_misses": _cache_misses,
        "cache_hit_rate_pct": cache_hit_rate_pct,
        "evaluated": len(to_fetch) - _n_skipped_thin,
        "skipped_thin": _n_skipped_thin,
        "pre_blocked": _n_pre_blocked,
        "universe": len(universe),
    }))

    db.commit()
    return {"scan_id": scan.id, "mode": mode, "candidates": [c.to_dict() for c in candidates]}


def _ta_tag(ta: dict) -> str:
    """One-line TA summary for the scanner panel / audit (compact, human-readable)."""
    return (f"RSI{ta['rsi']:.0f} ADX{ta['adx']:.0f}/{ta['di']} MACDh{ta['macd_h']:+.2f} "
            f"%B{ta['bb_pct']:.2f} ATR{ta['atr_pct']:.1f}% ST:{ta['st']} HTF:{ta['htf']} "
            f"sup-{ta['sr_sup']:.1f}%/res+{ta['sr_res']:.1f}%")


def _downtrend_veto(ta: dict) -> str | None:
    """Hard entry-timing gate. Returns a reason to SKIP a 'trade' candidate sitting in a
    confirmed downtrend — higher-timeframe trend AND Supertrend both ``down`` with ADX at/above
    ``block_downtrend_adx`` — else None. This is exactly the "htf+st both down strong adx" pattern
    the Grok gate vetoes most often; running it deterministically protects entry timing even when
    Grok is disabled. ``block_downtrend_adx = 0`` disables the gate (back to old behaviour)."""
    adx_min = settings.block_downtrend_adx
    if adx_min <= 0:
        return None
    if ta.get("htf") == "down" and ta.get("st") == "down" and ta.get("adx", 0.0) >= adx_min:
        return f"downtrend khung lớn (HTF+ST down, ADX {ta.get('adx', 0.0):.0f}≥{adx_min:.0f})"
    return None


def _falling_knife_veto(ta: dict) -> str | None:
    """Tighter entry-timing gate than ``_downtrend_veto``. Returns a reason to SKIP a 'trade'
    candidate whose SHORT-TERM momentum is falling — Supertrend ``down`` AND MACD histogram < 0 —
    i.e. don't open a DCA ladder into a coin actively dropping (it would just sit red until a
    bounce). This catches the mild/short-term drops the downtrend gate lets through (that one needs
    HTF+ST+ADX all confirming). Toggle with ``settings.entry_momentum_gate``."""
    if not settings.entry_momentum_gate:
        return None
    if ta.get("st") == "down" and ta.get("macd_h", 0.0) < 0:
        return f"momentum ngắn hạn xuống (ST down, MACDh {ta.get('macd_h', 0.0):+.2f})"
    return None


def _entry_rsi_veto(ta: dict) -> str | None:
    """Overheated-entry gate. Returns a reason to SKIP a 'trade' candidate whose daily RSI(14)
    (``ta["rsi"]``) is ≥ ``settings.entry_rsi_max`` — the coin just ran hot. ``entry_rsi_max = 0``
    disables it; a missing RSI never vetoes. Entry-only: it gates opening a NEW session and is
    never consulted by any exit path."""
    lim = settings.entry_rsi_max
    rsi = ta.get("rsi")
    if lim <= 0 or rsi is None:
        return None
    if rsi >= lim:
        return f"RSI ngày {rsi:.0f}≥{lim:.0f} (vừa tăng nóng)"
    return None


def _nbar_return(candles: list, n: int) -> float | None:
    """% return over the last ``n`` bars (close[-1] vs close[-1-n]); None if not enough data."""
    if not candles or n <= 0 or len(candles) <= n:
        return None
    prev = candles[-1 - n]["close"]
    return (candles[-1]["close"] / prev - 1) * 100.0 if prev else None


def _btc_ref_return(candle_map: dict, n: int) -> float | None:
    """BTC's ``n``-bar return from the prefetched candle map — the relative-strength benchmark."""
    btc, _ = candle_map.get("BTC", ([], False))
    return _nbar_return(btc, n)


def _rel_strength_veto(coin_candles: list, btc_ret: float | None) -> str | None:
    """Returns a reason to SKIP a coin materially weaker than BTC over the lookback (the 'alt bleeding
    vs BTC' pattern). None when the gate is off, BTC data is missing, or the coin keeps pace. A coin
    UP while BTC is DOWN passes (it outperforms) — so a BTC downtrend alone never blocks a strong alt."""
    if not settings.rel_strength_enabled or btc_ret is None:
        return None
    coin_ret = _nbar_return(coin_candles, settings.rel_strength_lookback_bars)
    if coin_ret is None:
        return None
    if coin_ret < btc_ret - settings.rel_strength_margin_pct:
        n = settings.rel_strength_lookback_bars
        return f"yếu hơn BTC {n}p ({coin_ret:+.1f}% vs BTC {btc_ret:+.1f}%)"
    return None


def _route_strategy_mode(ta: dict, coin_candles: list, btc_ret: float | None) -> str:
    """Regime router (docs/pyramid-up-plan.md): classify a gate-survivor as ``'pyramid_up'``
    (scale into strength) or ``'dca_down'`` (the existing buy-the-dip ladder, default/fallback).
    Behind ``settings.strategy_router_enabled`` (default False = always 'dca_down', zero
    behaviour change). ``rel_strength`` is the coin's N-bar return minus BTC's over the same
    lookback (None btc_ret/coin_ret → treated as 0, which classify_mode then gates on normally —
    a missing relative-strength signal safely falls back to 'dca_down' unless 0 already clears
    the configured threshold)."""
    from app.kss import regime

    coin_ret = _nbar_return(coin_candles, settings.rel_strength_lookback_bars)
    rel_strength = (coin_ret - btc_ret) if (coin_ret is not None and btc_ret is not None) else 0.0
    return regime.classify_mode(
        enabled=settings.strategy_router_enabled,
        htf_trend=ta.get("htf"), st_trend=ta.get("st"), adx=ta.get("adx", 0.0),
        rel_strength=rel_strength, macdh=ta.get("macd_h", 0.0),
        min_rel_strength=settings.pyramid_up_min_rel_strength,
        min_adx=settings.pyramid_up_min_adx,
    )


def _market_breadth(candle_map: dict, symbols: list, n: int) -> float:
    """Fraction (0..1) of the universe whose last-n-bar return is ≥ 0 (rising) — a cheap breadth
    proxy from the already-prefetched candles (no per-coin TA). 0.5 when nothing is measurable."""
    rets = [r for s in symbols if (r := _nbar_return(candle_map.get(s, ([], False))[0], n)) is not None]
    return (sum(1 for r in rets if r >= 0) / len(rets)) if rets else 0.5


def _ramp_factor(breadth: float) -> float:
    """Soft-throttle curve: 0.2 at breadth ≤30%, ramping linearly to 1.0 at breadth ≥60%. Never 0."""
    return 0.2 + 0.8 * max(0.0, min(1.0, (breadth - 0.30) / 0.30))


def _drop_worst_mae_quartile(db: Session, to_open: list[dict]) -> list[dict]:
    """RELATIVE drawdown gate: among the gate-survivors of this scan, drop the worst quartile by
    ``worst_mae`` (deepest single dip below avg). Per-scan/relative, so it never nukes the universe
    like an absolute cutoff (−15%% rejects ~81%%). No-op when off or with <4 candidates."""
    if not settings.mae_quartile_gate_enabled or len(to_open) < 4:
        return to_open
    thr = sorted(c.get("worst_mae", 0.0) for c in to_open)[len(to_open) // 4]  # 25th-pct boundary
    kept = []
    for c in to_open:
        if c.get("worst_mae", 0.0) < thr:  # in the most-negative quartile → drop
            c["cand"].decision = "skip"
            c["cand"].reason = (c["cand"].reason or "") + \
                f" | chặn: worst_mae {c.get('worst_mae', 0.0):.0f}% (quartile sâu nhất)"
            audit.log(db, "scanner", "skipped_mae_quartile", entity=c["symbol"],
                      worst_mae=round(c.get("worst_mae", 0.0), 1))
        else:
            kept.append(c)
    return kept


def _effective_open_cap(db: Session, candle_map: dict, symbols: list) -> int:
    """``max_new_sessions_per_scan`` scaled by market breadth when ``regime_ramp_enabled`` — fewer
    new opens in a broadly-weak market (never a hard stop; ≥1). 0 (unlimited) is left unchanged."""
    base = settings.max_new_sessions_per_scan
    if not settings.regime_ramp_enabled or base <= 0:
        return base
    breadth = _market_breadth(candle_map, symbols, settings.rel_strength_lookback_bars)
    eff = max(1, round(base * _ramp_factor(breadth)))
    if eff < base:
        audit.log(db, "scanner", "regime_ramp", breadth=round(breadth, 2), cap=eff, base=base)
    return eff


def _trade_block_reason(db: Session, symbol: str) -> str | None:
    """Deterministic skip gates for a 'trade' candidate. Returns a reason string to skip,
    or None to proceed. Audits each block."""
    from app.data import asset_guard

    guard_reason = asset_guard.blocked_reason(db, symbol)
    if guard_reason:
        audit.log(db, "scanner", "skipped_asset_guard", entity=symbol, reason=guard_reason)
        return f"chặn: {guard_reason}"
    if _in_stop_cooldown(db, symbol):
        audit.log(db, "scanner", "skipped_cooldown", entity=symbol)
        return "re-entry cooldown"
    if _has_pending_sell(db, symbol):
        audit.log(db, "scanner", "skipped_pending_sell", entity=symbol)
        return "exit (SELL) in flight"
    reentry_blocked, reentry_reason = _loss_reentry_block(db, symbol)
    if reentry_blocked:
        audit.log(db, "scanner", "skipped_loss_reentry", entity=symbol, reason=reentry_reason)
        return reentry_reason
    block, streak = _loss_streak_block(db, symbol)
    if block:
        audit.log(db, "scanner", "skipped_loss_streak", entity=symbol, streak=streak,
                  window_days=settings.loss_streak_window_days)
        return f"thua {streak} lần liên tiếp trong {settings.loss_streak_window_days}d"
    if _symbol_at_cap(db, symbol):
        audit.log(db, "scanner", "skipped_concentration", entity=symbol)
        return "per-symbol session cap"
    if _owned_by_opus(db, symbol):
        audit.log(db, "scanner", "skipped_opus_owned", entity=symbol)
        return "OPUS đang giữ coin này"
    return None


def _open_rank_key(c: dict) -> tuple:
    """Best-first ranking key for opens AND the Grok batch (kept identical so Grok reviews exactly
    the candidates that will open). Sorted descending.

    Leads with CONSENSUS — the market-context score {trend,dip,volatility,liquidity,ml} that
    actually varies across coins (≈46–80) — because the backtest metrics saturate: a 4%-TP DCA
    with a 30-day deadline "wins" ~100% of historical trials for nearly every liquid coin, so
    win_rate_lb≈93% and expectancy≈tp−cost are near-constant and cannot rank. ``worst_mae`` (the
    single worst adverse excursion across trials, signed ≤ 0) then breaks ties toward shallower-tail
    (safer) entries — it discriminates far better than ``avg_mae`` (which is compressed); win_rate_lb
    and expectancy are last-resort tiebreaks."""
    return (
        c.get("consensus", 0.0),
        c.get("worst_mae", 0.0),
        c.get("win_rate_lb", 0.0),
        c.get("expectancy", 0.0),
    )


def _review_and_open(
    db: Session, to_open: list[dict], mode: str, per_scan_cap: int | None = None
) -> None:
    """Optional batched Grok endorse/veto pass, then open a KSS session per surviving
    candidate (still subject to the cumulative capital caps via _can_open). Grok is
    FAIL-OPEN: a symbol absent from the verdict map is treated as endorsed.

    S3: when the circuit-breaker is FROZEN the scan still records candidates (audit
    trail intact) but opens NO sessions — not even semi.  Each suppressed open is
    audited as ``skipped_frozen`` so the UI/logs explain why nothing opened.
    """
    from app.orchestrator import grok  # lazy — avoid import-time coupling

    # S3: check frozen state once for the whole batch.
    breaker_frozen = runtime.is_frozen(db)
    if breaker_frozen and to_open:
        for c in to_open:
            c["cand"].reason = (c["cand"].reason or "") + " | skipped: breaker frozen"
            audit.log(db, "scanner", "skipped_frozen", entity=c["symbol"])
        return

    # Capital sizing (req a): each candidate's session reserves its full projected DCA-ladder
    # cost — computed once here and reused for the batch saturation pre-check, the per-candidate
    # open-gate, and the session's isolated_fund so the ladder never starves mid-way.
    #
    # Fix A3 (2026-09-21): resolve the wave-0 size ONCE per candidate, here, via the same
    # capital_scale path `create_session` will snapshot onto the row — never the
    # `projected_ladder_cost` default (the LIVE `kss_first_wave_usd`, only correct with
    # capital scaling off). Reused for every re-price below and passed into the session
    # itself, so a deadband anchor move between this call and session creation can never
    # desynchronise the reservation from the ladder it is meant to fund.
    from app import capital_scale  # lazy: capital_scale → risk → portfolio → models

    for c in to_open:
        c["first_wave_usd"] = capital_scale.first_wave_usd(db).value
        c["need"] = service.projected_ladder_cost(
            c["symbol"], c["entry"], c["distance_pct"], c["max_waves"],
            first_wave_usd=c["first_wave_usd"],
        )

    # S5: read the active fail mode (runtime-editable; default from settings).
    fail_mode: str = runtime.get(db, "kss:grok_scanner_fail_mode") or settings.grok_scanner_fail_mode

    reviews: dict[str, dict] = {}
    # grok_reviewed_symbols: the set that was actually sent to Grok this scan.
    # Symbols NOT in this set have no explicit verdict (batch-cap drop or Grok disabled).
    grok_reviewed_symbols: set[str] = set()

    if to_open and grok.scanner_enabled():
        # B8: skip the LLM call entirely when the concurrent/capital caps are already
        # saturated — if even the cheapest candidate can't open, nothing could even if Grok
        # endorsed everything.
        can, _why = _can_open(db, min(c["need"] for c in to_open))
        if not can:
            audit.log(db, "scanner", "skipped_capped_batch", entity="grok",
                      reason=_why, symbols=len(to_open))
        else:
            # Rank EXACTLY like the open loop (_open_rank_key: consensus → worst_mae →
            # win_rate_lb → expectancy) and cap at the runtime grok_scanner_batch_max, so Grok reviews the SAME
            # top candidates that will actually be opened. The backtest metrics saturate in a long
            # lookback (most pairs tie at ~100% win / tp−cost), so leading with consensus keeps the
            # batch order meaningful and aligned with what opens (under fail_mode="open" unreviewed
            # pairs still open).
            # SECURITY: items payload is numeric/enum-only — no free-text from market data.
            # Fields: symbol (our own key), consensus/win_rate/loss_rate/net_edge/price
            # (all floats from backtest), ta (numeric/enum indicator bundle from ta_bundle).
            batch_max = settings.grok_scanner_batch_max
            sorted_candidates = sorted(to_open, key=_open_rank_key, reverse=True)
            batch = sorted_candidates[:batch_max]
            dropped = sorted_candidates[batch_max:]
            if dropped:
                audit.log(db, "scanner", "grok_batch_truncated",
                          kept=len(batch), dropped=len(dropped),
                          dropped_symbols=",".join(c["symbol"] for c in dropped))
            grok_reviewed_symbols = {c["symbol"] for c in batch}
            # Symbol and price only. The prompt now asks for events a price series cannot
            # contain and forbids chart reasoning outright, so shipping the TA bundle would be
            # handing over the exact material we told it not to use — that is how 96.2% of the
            # old verdicts came back quoting our own indicators. It also cuts the payload from
            # ~13.8k characters to ~1k, roughly a sixth of the token cost per scan.
            items = [{"symbol": c["symbol"], "price": c["entry"]} for c in batch]
            reviews = grok.review_candidates(db, items)

    # Open best-first (_open_rank_key): within the concurrent/per-scan caps, prefer the highest
    # market-context consensus, then the shallowest backtest drawdown (avg_mae) — rather than the
    # saturated win_rate_lb/expectancy or universe (volume) order. When the gate floods with
    # look-alike candidates this is what actually decides which ones get capital.
    ranked = sorted(to_open, key=_open_rank_key, reverse=True)
    # Cap NEW opens per scan (0 = no limit) so exposure ramps gradually.
    if per_scan_cap is None:
        per_scan_cap = settings.max_new_sessions_per_scan
    opened = 0
    for c in ranked:
        cand, symbol = c["cand"], c["symbol"]
        verdict = reviews.get(symbol)
        # P1: record WHICH of the four states this was, as data. "No verdict" currently
        # behaves identically to "endorsed" under the default fail-open mode, and because
        # both looked the same in the book, nobody could tell a working gate from a broken
        # one — a call that timed out and a call that approved were indistinguishable.
        if verdict:
            # Three verdicts now: endorse / veto / abstain ("I know nothing about this asset
            # beyond the chart"). Abstain is recorded as itself — it is the measurement's whole
            # point — while behaving as endorse, since not knowing is not evidence against.
            cand.grok_verdict = verdict.get("verdict") or (
                "endorse" if verdict.get("endorse") else "veto")
        elif grok.scanner_enabled():
            cand.grok_verdict = "unavailable" if symbol in grok_reviewed_symbols else "absent"
        # SHADOW: ask, record, act on nothing. The scanner decides exactly as if Grok were off,
        # which leaves a control arm — without one there is no way to tell whether Grok's picks
        # beat the formula's, and an LLM cannot be back-tested into one (asked about a past date
        # it may already know how the trade ended). Scored by scripts/grok_shadow_eval.py.
        shadow = settings.grok_scanner_shadow
        if verdict and not verdict["endorse"]:
            cand.reason = (cand.reason or "") + (
                f" | Grok veto{' (shadow, not applied)' if shadow else ''}: {verdict['reason']}")
            audit.log(db, "grok", "scanner_veto_shadow" if shadow else "scanner_veto",
                      entity=symbol, reason=verdict["reason"])
            if not shadow:
                continue

        # S5 item 3 — fail_mode="closed": a symbol with no explicit endorse verdict
        # (parse failure, timeout, batch-cap drop, or Grok disabled) must NOT open.
        # Under fail_mode="open" (default) the absent-verdict path is treated as endorsed.
        # Interaction with batch-cap: symbols dropped beyond the top-8 have no verdict;
        # under "closed" they are blocked; under "open" they proceed as if endorsed.
        if fail_mode == "closed" and not shadow and not (verdict and verdict.get("endorse")):
            # Only apply the closed-mode block when the scanner gate is active; if Grok is
            # disabled entirely, fail_mode is irrelevant (no review was attempted).
            if grok.scanner_enabled():
                cand.reason = (cand.reason or "") + " | skipped: grok_unverified (closed mode)"
                audit.log(db, "scanner", "skipped_grok_unverified", entity=symbol,
                          fail_mode="closed",
                          in_batch=symbol in grok_reviewed_symbols)
                continue

        if verdict and verdict.get("reason"):
            cand.reason = (cand.reason or "") + f" | Grok: {verdict['reason']}"
        # Defense-in-depth: re-assert the per-symbol cap atomically against the CURRENT DB
        # state. The to_open pre-check ran earlier (before Grok review and other opens in this
        # same batch); a stale read there must never let a 2nd ladder open on a coin — two
        # sessions share one Position avg → 'take-profit that realizes a loss' / K-2 TP deadlock.
        if _symbol_at_cap(db, symbol):
            cand.reason = (cand.reason or "") + " | capped: per-symbol"
            audit.log(db, "scanner", "skipped_concentration", entity=symbol)
            continue
        # Defense-in-depth (same reasoning as the per-symbol re-check above): re-assert the
        # asset guard against the CURRENT snapshot right before opening, not just at the
        # earlier `_trade_block_reason` pre-check — a background refresh can flag a symbol
        # between those two points in a long-running scan.
        from app.data import asset_guard

        guard_reason = asset_guard.blocked_reason(db, symbol)
        if guard_reason:
            cand.reason = (cand.reason or "") + f" | chặn: {guard_reason}"
            audit.log(db, "scanner", "skipped_asset_guard", entity=symbol, reason=guard_reason)
            continue
        # Per-scan ramp cap: once this scan has opened its quota, defer the rest to the next
        # cycle (they remain ranked best-first, so the strongest open first).
        if per_scan_cap and opened >= per_scan_cap:
            cand.reason = (cand.reason or "") + f" | hoãn: đạt cap {per_scan_cap} phiên/scan"
            audit.log(db, "scanner", "skipped_per_scan_cap", entity=symbol, cap=per_scan_cap)
            continue
        # Anchor the ladder at the LIVE market, not the (possibly day-old) daily-candle close.
        # Using the stale candle close as ``entry`` while the guard reads the live ticker minted
        # phantom profit: on an intraday pump the candle close sits BELOW the live price, so wave 0
        # force-filled cheap and TP'd instantly at the higher live price — a fake +TP repeated
        # every scan (the MIRA instant-flip bug). Fall back to the candle close only when offline.
        # ``need`` (reservation + open-gate budget) must be recomputed from the SAME entry so the
        # isolated_fund matches the ladder the session will actually run.
        from app.market import get_current_prices  # lazy — avoid import cycle at module load

        live = get_current_prices([symbol]).get(symbol)
        entry = live if live and live > 0 else c["entry"]
        # Fix A3: re-price at the same resolved wave (c["first_wave_usd"]) — only the entry
        # moved, not the sizing — so this re-price and the original batch pricing can never
        # disagree about what the session's wave 0 actually costs.
        need = (
            c["need"] if entry == c["entry"]
            else service.projected_ladder_cost(
                symbol, entry, c["distance_pct"], c["max_waves"],
                first_wave_usd=c["first_wave_usd"],
            )
        )
        # P1: reserve a hair MORE than the exact projection. Step/tick filters can drift between
        # now and a later wave (exchange-info refresh, restart), and a re-quantized rung then
        # costs slightly more than the exact reserve — a one-cent shortfall kills the whole
        # ladder (ONDO#14 died over $0.0078). The budget gate below sees the same inflated
        # number, so the slack is funded, not borrowed.
        if settings.kss_ladder_reserve_slack_pct > 0:
            need *= 1.0 + settings.kss_ladder_reserve_slack_pct / 100.0
        # A first order the exchange will not accept can never trade: wave 0 comes out at the
        # symbol's minimum quantity, the venue rejects it (-1013) every cycle, and the session
        # sits ACTIVE holding nothing while occupying one of the concurrency slots. With every
        # slot taken the scanner stops scanning at all — 8.5 hours of the first soak went that
        # way behind a single $0.19 LTC session. Measured on WAVE 0, because that is what the
        # venue measures; the ladder can be ten times larger and still send a rejected order.
        wave0_cost = service.projected_first_wave_cost(
            symbol, entry, c["distance_pct"], c["max_waves"], first_wave_usd=c["first_wave_usd"])
        if _first_wave_too_small(wave0_cost):
            cand.reason = (cand.reason or "") + (
                f" | skipped: wave 0 is only ${wave0_cost:.2f} (ladder ${need:.2f}), under the "
                f"${settings.scan_min_notional:.2f} floor — the venue would reject it")
            audit.log(db, "scanner", "open_dust_ladder", entity=symbol,
                      symbol=symbol, first_wave_usd=round(wave0_cost, 4),
                      ladder_usd=round(need, 4), floor=settings.scan_min_notional)
            continue
        ok, why = _can_open(db, need)
        if ok:
            cand.session_id = _open_session(
                db, symbol, entry, mode,
                distance_pct=c["distance_pct"], tp_pct=c["tp_pct"], max_waves=c["max_waves"],
                isolated_fund=need, first_wave_usd=c["first_wave_usd"],
                strategy_mode=c.get("strategy_mode", "dca_down"),
            )
            opened += 1
        else:
            cand.reason = (cand.reason or "") + f" | capped: {why}"
            audit.log(db, "scanner", "skipped_cap", entity=symbol, reason=why)


def _session_lock(s: KssSession) -> float:
    """Capital an ACTIVE session holds against the deployable budget.

    RESERVE-GATE rule (Fix A2, 2026-09-21 — replaces the "lend the idle reservation until 50%
    filled" rule below). The Monte Carlo that justified ``ladder_coverage_pct``
    (``scripts/capital_portfolio_study.py``, ``gate="reserve"``) pre-books ``coverage_pct`` of a
    session's FULL ladder the instant it opens and keeps that exact amount booked for the whole
    life of the session — it is never reduced as rungs actually fill; only released, in full, on
    close (``ledger.reserved -= state.reserved_usd``). The old rule measured something the
    simulator never modelled (fill fraction lending back the idle reservation), so a config that
    looked safe against the simulator was not the one actually running: 25 shallow $28-wave
    sessions on paper's $7,000 book locked only $28 each under the old rule (spent-cash only,
    total $700) while the simulator that approved ``ladder_coverage_pct=30`` assumed each one
    locked ~$304 (30% of a ~$1,013 ladder) — a 10x understatement of the real commitment, and
    the reason ``max_concurrent_sessions`` alone (not the budget gate) was the binding cap.

    Formula: a shallow session locks ``min(isolated_fund, total_cost + ladder_coverage_pct% ×
    isolated_fund)`` — cash already spent PLUS the untouched coverage pre-booking, exactly the
    simulator's ledger (its spent cash has already left ``cash`` while ``reserved`` still holds the
    full pre-booking: ``cash − reserved ≥ need``). An earlier ``max(spent, coverage)`` form was
    measured looser: at $7,000 it admitted 17 sessions sitting at 3 fills where the simulator's
    own ledger admits 11 (cross-check 2026-09-21). Capped at the reservation, which the depth
    trigger below would lock in full anyway. ``ladder_coverage_pct`` is interpreted
    exactly as ``_can_open`` already interprets it for a NEW candidate: in (0, 100] scales the
    lock, anything else (0 or out of range) is treated as 100% — a coverage knob that can be
    silently zeroed to unlock every book is not a gate.

    DEPTH TRIGGER (``deep_ladder_lock_rungs``, Kai 2026-09-16) is UNCHANGED and takes priority:
    money spent is a poor proxy for depth on a long ladder (rung 13 of 30 is only ~30% of the
    reserve), so a session that has actually filled K rungs locks its WHOLE reservation
    regardless of the coverage fraction — new opens stop while the ladders already in trouble
    still have their remaining rungs funded. Never weaker than the coverage rule: either trigger
    can only lock MORE, never less.

    ``equity_backup_pct`` is intentionally NOT part of this formula (nor of the simulator's) —
    it is a separate, additional conservatism layered on top by ``_can_open``'s budget
    calculation, kept exactly as before."""
    reserved = s.isolated_fund or 0.0
    used = s.total_cost or 0.0
    if reserved <= 0:
        return used
    deep_k = settings.deep_ladder_lock_rungs
    if deep_k > 0 and (s.current_wave or 0) >= deep_k:
        return reserved
    cov = settings.ladder_coverage_pct
    frac = cov / 100.0 if 0.0 < cov <= 100.0 else 1.0
    return min(reserved, used + frac * reserved)


def effective_max_sessions(db: Session) -> tuple[int, str]:
    """The concurrent-session cap, derived from capital when ``session_cover_rungs`` > 0.

    Returns ``(cap, why)``; ``why`` is "" when the static ``max_concurrent_sessions`` applies.

    Rule (Kai 2026-10-04): every open session must be payable down to rung R AT ONCE — a broad,
    correlated dip asks every ladder for its next rung on the same day. So the cap is
    ``floor(budget / ladder_cost(wave, distance, R))`` with the same budget ``_can_open`` uses
    (``equity × (100 − equity_backup_pct)%``) and the wave a new session would open with.
    ``max_concurrent_sessions`` stays the hard ceiling.

    Why the ladder and not "sessions per $1k": the wave already scales with equity
    (``first_wave_pct``), so a count that also scaled would grow exposure with equity SQUARED.
    Priced off the ladder, the count stays flat while the wave scales and grows once
    ``first_wave_max_usd`` caps the wave — extra capital becomes extra sessions, not more risk
    per dollar. Equity is the deadbanded anchor (when capital scaling is on), so the cap does not
    jitter with every tick. A falling cap never closes a session; it only stops new opens.

    MEASURED MODE (``session_cover_measured``, Kai 2026-10-04): R is not fixed but read off the
    book at this moment — the mean filled depth of the sessions open right now (an unfilled
    session still needs rung 1's money, so it counts as 1), floored at ``session_cover_rungs``.
    The open book, not the median of past sessions: shallow sessions take profit and leave
    while deep ones linger, so past sessions' median depth (1 on paper) badly understates what
    the open book needs at once (1.79 at its worst, 2026-10-04). Fresh opens sit at rung 1 and
    dilute the mean, so in practice R rests on the floor and rises only when the book deepens."""
    ceiling = settings.max_concurrent_sessions
    rungs = settings.session_cover_rungs
    measured_from = 0
    if settings.session_cover_measured:
        depths = [max(s.current_wave or 0, 1) for s in
                  db.query(KssSession).filter(KssSession.status == SESSION_ACTIVE).all()]
        if depths:
            measured_from = len(depths)
            rungs = max(rungs, sum(depths) / len(depths))
    if rungs <= 0:
        return ceiling, ""
    from app import capital_scale, risk  # lazy: capital_scale → risk → portfolio → models

    rungs = min(max(rungs, 1.0), float(max(settings.scan_max_waves, 1)))
    equity = (capital_scale.anchored_equity(db) if settings.capital_scale_enabled
              else risk.account_equity(db))
    budget = max(equity, 0.0) * (100 - settings.equity_backup_pct) / 100
    wave = capital_scale.first_wave_usd(db).value
    lo = int(rungs)
    cost = service.ladder_cost_for(wave, settings.scan_distance_pct, lo)
    if rungs > lo:
        nxt = service.ladder_cost_for(wave, settings.scan_distance_pct, lo + 1)
        cost += (rungs - lo) * (nxt - cost)
    if cost <= 0:
        return ceiling, ""
    derived = max(0, int(budget / cost + 1e-9))
    why = f"theo vốn, phủ {rungs:.2f} rung"
    if measured_from:
        why += f" đo từ {measured_from} phiên"
    return min(ceiling, derived), why


def _can_open(db: Session, new_need: float) -> tuple[bool, str]:
    """Capital-preservation caps: concurrent sessions, deployable budget, min notional.

    Budget = LIVE mark-to-market equity × (100 − ``equity_backup_pct``)% (a backup reserve the
    bot never deploys). Existing sessions consume the budget via ``_session_lock`` — since Fix
    A2 (2026-09-21) the reserve-gate formula (cash already spent plus the untouched
    ``ladder_coverage_pct`` pre-booking, capped at the full reservation — see that function's
    docstring for the exact math and why), mirroring the Monte Carlo that justified the knob —
    and ``new_need`` is the candidate's projected full-ladder cost. This replaces the old check
    that summed flat ``scan_fund`` reservations against static ``account_equity`` — which
    falsely tripped the cap while real cash sat idle (see [[scanner-funding-knobs]])."""
    from app import risk  # lazy: risk → portfolio → models; avoid an import cycle at load

    active = db.query(KssSession).filter(KssSession.status == SESSION_ACTIVE).all()
    cap, cap_why = effective_max_sessions(db)
    if len(active) >= cap:
        return False, f"max concurrent {cap}" + (f" ({cap_why})" if cap_why else "")
    equity = risk.account_equity(db)
    budget = equity * (100 - settings.equity_backup_pct) / 100
    locked = sum(_session_lock(s) for s in active)
    # Pre-book only `ladder_coverage_pct` of the candidate's full ladder (100 = all of it, the
    # original rule). The uncovered tail is not a gift: `_session_lock`'s depth trigger takes the
    # budget back, in full, as soon as a ladder actually reaches `deep_ladder_lock_rungs`.
    cov = settings.ladder_coverage_pct
    new_need = new_need * (cov / 100.0 if 0.0 < cov <= 100.0 else 1.0)
    if locked + new_need > budget:
        return False, f"vượt ngân sách triển khai (giữ {settings.equity_backup_pct:.0f}% dự phòng)"
    # Min-notional guard is unchanged from the legacy gate: it asks whether the per-session fund
    # is tradeable at all (a coarse dust floor), independent of the new deployed-budget logic.
    if not costengine.notional_ok(settings.scan_fund):
        return False, "below min notional"
    return True, ""


def _has_open_capacity(db: Session) -> tuple[bool, str]:
    """True if at least one NEW KSS session could plausibly open right now — reuses ``_can_open``
    against a representative full-ladder cost (the same scan params every new session uses). Lets
    the scanner skip the WHOLE cycle when capital is saturated (concurrency cap hit OR the
    deployable budget / equity_backup_pct reserve is exhausted) instead of fetch+backtesting the
    whole universe only to record a wall of 'vượt ngân sách' skips.

    Fix A3: prices the probe at the same wave a real session would open with — the
    capital-scale-resolved one, not `projected_ladder_cost`'s live-global-knob default —
    so this pre-check cannot disagree with the per-candidate pricing further down."""
    from app import capital_scale  # lazy: capital_scale → risk → portfolio → models

    first_wave_usd = capital_scale.first_wave_usd(db).value
    probe = service.projected_ladder_cost(
        "PROBE", 1.0, settings.scan_distance_pct, settings.scan_max_waves,
        first_wave_usd=first_wave_usd,
    )
    return _can_open(db, probe)


def _in_stop_cooldown(db: Session, symbol: str) -> bool:
    """True if `symbol` is inside a re-entry cooldown: stopped-out within the last
    `stop_cooldown_min` minutes (sl/trailing), or deadline-closed within the last
    `deadline_cooldown_min` minutes. Each key keeps its own window."""
    return (
        _cooldown_active(db, f"stop_cooldown:{symbol}", settings.stop_cooldown_min)
        or _cooldown_active(db, f"deadline_cooldown:{symbol}", settings.deadline_cooldown_min)
    )


def _cooldown_active(db: Session, key: str, minutes: float) -> bool:
    """True if the ISO timestamp stored under runtime `key` is less than `minutes` old.
    `minutes <= 0` disables the cooldown; a missing or malformed stamp never blocks."""
    if minutes <= 0:
        return False
    ts = runtime.get(db, key)
    if not ts:
        return False
    try:
        stopped_at = datetime.fromisoformat(ts)
        # Normalise to aware UTC so the subtraction is safe regardless of whether
        # the stored string carries tzinfo (B11: migrate away from utcnow).
        if stopped_at.tzinfo is None:
            stopped_at = stopped_at.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    elapsed_min = (datetime.now(timezone.utc) - stopped_at).total_seconds() / 60.0
    return elapsed_min < minutes


def _has_pending_sell(db: Session, symbol: str) -> bool:
    """True if the symbol has a SELL order still in flight (queued but not yet filled). Opening a
    new session while an exit is mid-flight re-enters a coin that is being closed AND blends its
    Position avg before the SELL realizes — the BICO race: a re-open landed ~1s before the SL fill,
    so the fill-time stop_cooldown could not catch it. Block until the SELL settles."""
    from app.models import PENDING, PendingOrder

    return (
        db.query(PendingOrder.id)
        .filter(PendingOrder.symbol == symbol, PendingOrder.side == "SELL",
                PendingOrder.status == PENDING)
        .first()
        is not None
    )


def _loss_streak_block(db: Session, symbol: str) -> tuple[bool, int]:
    """Block a pair on a recent consecutive-loss streak.

    Counts the symbol's most-recent run of losing closes (SELL fills, realized_pnl < 0)
    within the last `loss_streak_window_days`; a winning close breaks the run. Returns
    (block, streak). The block auto-decays: as losses age out of the window or a win
    lands, the streak falls below K and trading resumes — no manual blocklist to clear.
    """
    if not settings.loss_block_enabled or settings.loss_streak_block_k <= 0:
        return False, 0
    from datetime import timedelta

    from app.models import Fill

    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.loss_streak_window_days)
    closes = (
        db.query(Fill)
        .filter(
            Fill.symbol == symbol,
            Fill.side == "SELL",
            Fill.realized_pnl != 0,
            Fill.executed_at >= cutoff,
        )
        .order_by(Fill.executed_at.desc())
        .all()
    )
    streak = 0
    for f in closes:
        if (f.realized_pnl or 0.0) < 0:
            streak += 1
        else:
            break  # a winning close breaks the most-recent streak
    return streak >= settings.loss_streak_block_k, streak


def _loss_reentry_pardon_set() -> set[str]:
    """Symbols the user has manually exempted from the loss re-entry block (case-insensitive)."""
    return {s.strip().upper() for s in (settings.loss_reentry_pardon or "").split(",") if s.strip()}


def _hard_sl_closes(db: Session, symbol: str) -> list:
    """The symbol's hard-SL stop-outs, most recent first. A 'hard-SL' is a close whose
    source_ref ends in ':sl' (e.g. 'pyramid:42:sl', 'orphan:sl'). Trailing exits
    ('…:trail_sl') are deliberately excluded — Kai's rule counts only true stop-outs."""
    from app.models import Fill

    return (
        db.query(Fill)
        .filter(Fill.symbol == symbol, Fill.side == "SELL", Fill.source_ref.like("%:sl"))
        .order_by(Fill.executed_at.desc())
        .all()
    )


def _loss_reentry_block(db: Session, symbol: str) -> tuple[bool, str | None]:
    """Escalating re-entry block after a coin is STOPPED OUT (hard-SL), Kai's rule:

    1st hard-SL → block `loss_reentry_weeks_1` weeks; 2nd → `loss_reentry_weeks_2` weeks
    (≈2 months); ≥`loss_reentry_blacklist_after` → blacklist (blocked indefinitely).

    Count-based (not a streak): a later winning close does NOT lift the block early — a coin
    that keeps getting stopped out earns a longer time-out. Tiers 1–2 auto-decay once the
    window passes since the LAST stop-out. Clear a blacklist via `loss_reentry_pardon`.
    Returns (blocked, reason) where reason is the VN skip message (None when not blocked).
    """
    from datetime import timedelta

    if not settings.loss_reentry_enabled:
        return False, None
    if symbol.upper() in _loss_reentry_pardon_set():
        return False, None

    closes = _hard_sl_closes(db, symbol)
    n = len(closes)
    if n == 0:
        return False, None
    if n >= settings.loss_reentry_blacklist_after:
        return True, f"blacklist: {n} lần chạm hard-SL"

    weeks = settings.loss_reentry_weeks_2 if n >= 2 else settings.loss_reentry_weeks_1
    last = closes[0].executed_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    unblock = last + timedelta(weeks=weeks)
    if datetime.now(timezone.utc) < unblock:
        return True, f"lỗ lớn {n} lần, chặn {weeks} tuần (mở lại {unblock:%Y-%m-%d})"
    return False, None


def loss_reentry_blocklist(db: Session) -> list[dict]:
    """Coins currently blocked by the loss re-entry gate, for the Strategy UI panel.
    Scans every symbol that has ever hit a hard-SL and keeps those still blocked."""
    from app.models import Fill

    syms = [
        s for (s,) in db.query(Fill.symbol)
        .filter(Fill.side == "SELL", Fill.source_ref.like("%:sl"))
        .distinct()
    ]
    out = []
    for sym in syms:
        blocked, reason = _loss_reentry_block(db, sym)
        if blocked:
            out.append({"symbol": sym, "reason": reason, "hard_sls": len(_hard_sl_closes(db, sym))})
    out.sort(key=lambda r: (-r["hard_sls"], r["symbol"]))
    return out


def _symbol_at_cap(db: Session, symbol: str) -> bool:
    """True if `symbol` already has the max concurrent ACTIVE sessions (concentration cap)."""
    if settings.max_sessions_per_symbol <= 0:
        return False
    n = (
        db.query(KssSession)
        .filter(KssSession.symbol == symbol, KssSession.status == SESSION_ACTIVE)
        .count()
    )
    return n >= settings.max_sessions_per_symbol


def _owned_by_opus(db: Session, symbol: str) -> bool:
    """True if OPUS currently manages `symbol` (watch/ride) — K-1 strategy exclusivity, so
    KSS and OPUS never blend cost bases on the same coin. (Rescue is a handoff, not ownership.)"""
    from app.orchestrator.models import OPUS_RIDE, OPUS_WATCH, OpusPosition

    return (
        db.query(OpusPosition)
        .filter(OpusPosition.symbol == symbol, OpusPosition.state.in_((OPUS_WATCH, OPUS_RIDE)))
        .count()
        > 0
    )


def _open_session(
    db: Session,
    symbol: str,
    entry: float,
    mode: str,
    *,
    distance_pct: float | None = None,
    tp_pct: float | None = None,
    max_waves: int | None = None,
    isolated_fund: float | None = None,
    first_wave_usd: float | None = None,
    strategy_mode: str = "dca_down",
) -> int:
    """Open a KSS session using effective (possibly hyperopt-tuned) params.

    ``isolated_fund`` defaults to the projected full-ladder cost (req a) so the reservation
    matches what the ladder will actually consume; callers may pass a precomputed value.

    ``first_wave_usd`` (Fix A3): the wave-0 size the reservation above was (or will be)
    priced at. When the caller already resolved it (``_review_and_open`` always does, via
    ``capital_scale.first_wave_usd``), pass the SAME number here so it is snapshotted onto
    the session unchanged — resolving it a second time, independently, risks the deadband
    anchor moving between the two calls and desynchronising ``isolated_fund`` from the
    session's real per-rung sizing. ``None`` (a caller that never resolved one, e.g. a bare
    manual open) resolves it here, once, from the live capital_scale reading.

    Defaults resolve from ``settings`` at call time (not at import/definition time)
    so runtime Strategy-tab edits to ``scan_distance_pct`` / ``scan_tp_pct`` /
    ``scan_max_waves`` are always picked up.

    ``strategy_mode`` (docs/pyramid-up-plan.md) is the regime-router tag — NOTE this is a
    SEPARATE axis from ``mode`` (auto/manual, the existing param): 'dca_down' (default, the
    existing frozen buy-the-dip ladder) or 'pyramid_up' (anti-martingale scale-into-strength,
    only ever produced by the router when ``settings.strategy_router_enabled``).
    """
    if distance_pct is None:
        distance_pct = settings.scan_distance_pct
    if tp_pct is None:
        tp_pct = settings.scan_tp_pct
    if max_waves is None:
        max_waves = settings.scan_max_waves
    if first_wave_usd is None:
        from app import capital_scale  # lazy: capital_scale → risk → portfolio → models

        first_wave_usd = capital_scale.first_wave_usd(db).value
    if isolated_fund is None:
        isolated_fund = service.projected_ladder_cost(
            symbol, entry, distance_pct, max_waves, first_wave_usd=first_wave_usd)
        # Same reserve slack as the scan path (see the note there) — only when WE derive the
        # fund; an explicitly-passed isolated_fund is the caller's number, untouched.
        if settings.kss_ladder_reserve_slack_pct > 0:
            isolated_fund *= 1.0 + settings.kss_ladder_reserve_slack_pct / 100.0

    if strategy_mode == "pyramid_up":
        row = service.create_pyramid_up_session(
            db, symbol=symbol, entry_price=entry, tp_pct=tp_pct,
            deadline_days=settings.deadline_days, note=f"auto-scanner ({mode})",
        )
        started = service.start_pyramid_up_session(db, row.id)
    else:
        row = service.create_session(
            db,
            symbol=symbol,
            entry_price=entry,
            distance_pct=distance_pct,
            max_waves=max_waves,
            isolated_fund=isolated_fund,
            first_wave_usd=first_wave_usd,
            tp_pct=tp_pct,
            # Deadline (not the intra-fill timeout) governs the hold; keep timeout long.
            timeout_x_min=float(settings.deadline_days * 1440),
            gap_y_min=0.0,
            deadline_days=settings.deadline_days,
            note=f"auto-scanner ({mode})",
        )
        started = service.start_session(db, row.id)
    audit.log(db, "scanner", "session_open", entity=f"kss:{row.id}", symbol=symbol, mode=mode,
              strategy_mode=strategy_mode)

    if mode == "auto":
        if not runtime.is_frozen(db):
            oid = started["pending_order_id"]
            # Belongs to the marketability gate below — not an orphan, do not delete.
            _vetoed = False
            # Defense-in-depth: only force-fill wave 0 when it is actually marketable — the live
            # market must not sit materially ABOVE the entry limit for a BUY. Force-approving a
            # below-market BUY limit fills it at the stale limit price and books an instant
            # phantom TP (the MIRA instant-flip bug). A not-yet-marketable wave 0 is left PENDING
            # for auto_fill_due_orders, which fills it once the market reaches the limit. A 0.1%
            # tolerance absorbs micro-ticks/rounding so normal at-market opens are unaffected.
            if not _vetoed:
                from app.market import get_current_prices  # lazy — avoid import cycle

                mkt = get_current_prices([symbol]).get(symbol) or 0.0
                marketable = entry <= 0 or mkt <= 0 or mkt <= entry * 1.001
                if not marketable:
                    audit.log(db, "scanner", "wave0_not_marketable", entity=f"order:{oid}",
                              symbol=symbol, session=row.id,
                              market=round(mkt, 8), entry=round(entry, 8))
                    _vetoed = True
            if not _vetoed:
                try:
                    orders.approve_order(db, oid, reviewer="auto-trader")
                    audit.log(db, "auto-trader", "auto_approve", entity=f"order:{oid}",
                              symbol=symbol, session=row.id)
                except orders.InsufficientCashError:
                    # No cash to fund even wave 0 — leave it pending; it fills when cash frees.
                    audit.log(db, "scanner", "open_underfunded", entity=f"order:{oid}",
                              symbol=symbol, session=row.id)
                except Exception as exc:
                    # One order that will not execute must not kill the cycle. It used to:
                    # a venue that returned no fill price raised through run_scan and the
                    # scheduler lost the whole pass — no scanning, no TP management, no
                    # reconcile — until the next tick. The rung stays queued (approve_order
                    # puts it back to PENDING) and the next cycle retries it.
                    logger.warning("open %s: wave 0 did not execute (%s: %s)",
                                   symbol, type(exc).__name__, exc)
                    audit.log(db, "scanner", "open_execute_failed", entity=f"order:{oid}",
                              symbol=symbol, session=row.id, error=str(exc)[:200])
        else:
            audit.log(db, "scanner", "auto_skip_frozen",
                      entity=f"order:{started['pending_order_id']}", symbol=symbol, session=row.id)
    return row.id
