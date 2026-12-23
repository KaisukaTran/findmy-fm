"""
Background scheduler — drives autonomous operation.

Each cycle: close overdue sessions → check TP on open sessions → scan the
universe (auto-opens sessions in full-auto) → auto-fill KSS orders whose limit
the market reached (full-auto only). Off by default; toggled via settings /
the /api/scheduler endpoint. Everything it does is audit-logged downstream.

`run_cycle(db)` is the synchronous unit of work (unit-testable); the async loop
just calls it on an interval.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
import urllib.request

from sqlalchemy.orm import Session

from app import audit, orders, scanner, security
from app.clock import utcnow
from app.config import settings
from app.db import SessionLocal
from app.kss import service

logger = logging.getLogger(__name__)

_task: asyncio.Task | None = None
_guard_task: asyncio.Task | None = None
# The fast take-profit loop (task 1.11, kss_fast_exit_sec) — off by default (see
# scheduler.fast_exit_should_run). Same lifecycle as _guard_task: always spun up by start(), a
# no-op each tick unless the knob and the WS feed both say go.
_fast_exit_task: asyncio.Task | None = None
# The hourly equity-snapshot writer (app.equity_history) — display-only history for the Overview
# timeline. Same lifecycle as the other loops; never takes _work_lock, never touches an order.
_equity_task: asyncio.Task | None = None
# The dead price-feed alerter (app.price_watch). Same lifecycle; own session, never takes
# _work_lock, so its blocking notify call cannot delay the guard that feeds it.
_price_watch_task: asyncio.Task | None = None
# Serialize the 30-min cycle and the fast position-guard so only one DB writer runs at a time
# (prevents a guard exit racing manage_open_sessions on the same session → no double-sell).
_work_lock = threading.Lock()
_last_cycle_at: str | None = None
_last_summary: dict = {}
# 2026-09-03 hang hardening: the 90s guard's last COMPLETED pass — set at the end of
# `_guard_once`, mirroring `_last_cycle_at`'s "only on success" semantics (an exception
# anywhere above skips the stamp, same as run_cycle). `/health` uses this + `_last_cycle_at` to
# report `stalled`, so an OUTSIDE watchdog (data/ensure_live.ps1) can detect a wedged process
# (e.g. a hung ccxt socket call) and restart it even though the app itself never crashed.
_last_guard_at: str | None = None
# The guard's reconcile pass now runs on its OWN cadence (`kss_reconcile_interval_sec`),
# decoupled from `kss_exit_check_sec` (the guard tick itself): the exit check is free (prices
# come from the live WS feed cache) but reconcile costs exchange weight, so it is throttled
# independently — see `_reconcile_due` / `_guard_once` below. Same "stamp on completed attempt"
# style as `_last_guard_at`; `/health` reports it as `reconcile_seconds_ago`.
_last_reconcile_at: str | None = None
# 2026-09-23 cross-check: /health used to measure the "never completed a first pass" grace from
# PROCESS start (app.routes._PROCESS_STARTED_AT) — a real boot spent ~135s of a 180s grace just
# getting the scheduler started, and flipping full_auto on hours into an already-running process
# was judged against that same stale process-uptime clock, so it could report
# cycle_never_ran/guard_never_ran the instant it was turned on. This is the scheduler's OWN start
# timestamp — set the moment start() actually creates the loop task, cleared on stop() — so that
# grace measures from when the scheduler itself began, not from whenever the process happened to
# boot. `/health` still needs a process-start-based bound too, for the case where the scheduler
# never starts at all (see app.config.Settings.scheduler_not_running_grace_sec).
_started_at: str | None = None

# The 90s guard's own reconcile pass fetches every tracked order SERIALLY (one weight-4 call
# each) ahead of the hard-SL check, under `_work_lock` — so a large tracked-order count adds
# tens of seconds of latency in front of the exit check the guard exists to run fast. Above
# this count, `_guard_once` skips its own reconcile for that tick (`run_cycle`'s own reconcile,
# every scan_interval_min, still covers everything) rather than block the guard.
GUARD_RECONCILE_MAX_ORDERS = 30

# Cross-process singleton lock. Two app processes each running this scan loop race
# scanner._can_open (separate DB transactions) and blow past max_concurrent_sessions
# (observed 8–9 active vs a cap of 5). A localhost-only socket is a process-wide mutex:
# only ONE process can bind it, and the OS frees it automatically on exit (no stale lock
# files). 8801 = 8000 (app) + a fixed offset reserved for this lock.
_SINGLETON_PORT = 8801
_lock_sock: socket.socket | None = None


def _acquire_singleton_lock(port: int = _SINGLETON_PORT) -> bool:
    """True if this process is the scheduler singleton; False if another already holds it.
    Idempotent: a process that already holds the lock returns True. (`port` is overridable
    for tests.)"""
    global _lock_sock
    if _lock_sock is not None:
        return True
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))  # no SO_REUSEADDR — a 2nd bind MUST fail
        s.listen(1)
    except OSError:
        s.close()
        return False
    _lock_sock = s
    return True


def _release_singleton_lock() -> None:
    global _lock_sock
    if _lock_sock is not None:
        _lock_sock.close()
        _lock_sock = None


def should_run() -> bool:
    """Whether THIS process is supposed to be running the scheduler right now, honouring the
    operator's own stop/start intent — not just the automation flags.

    2026-09-23 cross-check: `settings.scheduler_enabled or settings.full_auto` alone used to be
    read as "the operator wants this running" (by both app.main's lifespan and /health), but the
    dashboard's standalone Scheduler toggle only ever calls stop()/start() (which flip
    scheduler_enabled in-memory) and never touches full_auto — so with full_auto persisted on, a
    session where the operator explicitly clicked "Scheduler off" still looked like "should be
    running" here, and an external watchdog restarted the app a cycle later, silently undoing
    the operator's own stop. `settings.scheduler_operator_stopped` (persisted — see
    app.runtime.set_scheduler_operator_stopped) is the explicit override: once set, this is
    False regardless of scheduler_enabled/full_auto, until an equally explicit start (the
    Scheduler toggle back on, full-auto back on, or /resume) clears it.
    """
    if settings.scheduler_operator_stopped:
        return False
    return bool(settings.scheduler_enabled or settings.full_auto)


def status() -> dict:
    """Lightweight scheduler status for the header badge / /api/automation."""
    return {
        "scheduler_running": is_running(),
        "started_at": _started_at,
        "interval_min": settings.scan_interval_min,
        "last_cycle_at": _last_cycle_at,
        "last_guard_at": _last_guard_at,
        "last_reconcile_at": _last_reconcile_at,
        "last_summary": _last_summary,
    }


# --- public-IP change detection (live-readiness gap-closer) ---------------------------------
#
# Binance can restrict an API key to a whitelisted IP; once a whitelist is set, the key stops
# working the instant this machine's public IP changes (e.g. a dynamic ISP lease renewing) —
# exactly the same total-silence failure mode as a dead key (see app.execution's credential
# alerting), just triggered by the network instead of the exchange. This is a CHEAP periodic
# check, not a live-only exchange call: it never touches ccxt/the exchange at all.

RUNTIME_KEY_LAST_PUBLIC_IP = "last_public_ip"
_IP_LOOKUP_URL = "https://api.ipify.org"
_IP_CHECK_INTERVAL_SEC = 300.0  # a few minutes; cheap, but must not run every cycle
# None = never checked. Not 0.0: time.monotonic() counts from BOOT, so on a freshly started
# machine 0.0 reads as "checked just now" and suppresses the first check (see notify._throttle_ok).
_last_ip_check_at: float | None = None


def reset_ip_check_throttle() -> None:
    """Clear the internal IP-check throttle (tests, and a credentials change)."""
    global _last_ip_check_at
    _last_ip_check_at = None


def fetch_public_ip(timeout: float = 5.0) -> str | None:
    """This machine's current public IP, or None on ANY failure — never raises. A failed lookup
    must never be misread as "the IP changed"; the caller treats None as skip-not-alert."""
    try:
        import requests

        resp = requests.get(_IP_LOOKUP_URL, timeout=timeout)
        resp.raise_for_status()
        ip = resp.text.strip()
        return ip or None
    except Exception:
        return None


def check_ip_change(db: Session, *, lookup=None) -> str | None:
    """Detect a change in the machine's public IP since the last check; alert once when it does.

    Live-only (paper must stay inert — a paper instance has no real key to lose): a no-op when
    `settings.live_trading` is off. Internally throttled to at most once per
    `_IP_CHECK_INTERVAL_SEC` regardless of how often the caller invokes this — the scheduler
    cycle is already minutes apart, but this is a defensive floor in case that ever changes, or
    this is ever called from somewhere more frequent (e.g. the fast position guard). The last
    seen value is persisted via `app.runtime` (survives a restart, so a restart never re-alerts
    on an IP that changed while the process was down but hasn't changed again since).

    NEVER raises: a lookup failure (no network) just skips — it is explicitly NOT read as a
    change, and no alert fires. The first observation (nothing stored yet) only establishes the
    baseline; it is not itself a "change". Returns the new IP when a change was detected and
    alerted, else None.
    """
    global _last_ip_check_at
    if not settings.live_trading:
        return None
    now = time.monotonic()
    if _last_ip_check_at is not None and now - _last_ip_check_at < _IP_CHECK_INTERVAL_SEC:
        return None
    _last_ip_check_at = now
    try:
        from app import runtime

        ip = (lookup or fetch_public_ip)()
        if not ip:
            return None  # lookup failed — skip, never alert on that
        last = runtime.get(db, RUNTIME_KEY_LAST_PUBLIC_IP)
        runtime.set(db, RUNTIME_KEY_LAST_PUBLIC_IP, ip)
        if last and last != ip:
            from app import notify

            notify.event(
                "risk",
                f"🌐 Public IP changed: {last} → {ip}. If the LIVE exchange API key has an IP "
                "whitelist, every signed call will now fail until it's updated (placements, "
                "cancels, and the reconciliation that books fills all go silent).",
            )
            return ip
        return None
    except Exception:  # a diagnostic check must never break the cycle
        logger.debug("check_ip_change failed", exc_info=True)
        return None


def _run_periodic(db: Session) -> tuple[int, bool]:
    """Phase C: time-gated per-pair hyperopt + ML retrain. Never raises."""
    from datetime import datetime

    hyperopt_runs = 0
    ml_trained = False
    try:
        from app import hyperopt, ml, runtime
        now = utcnow()

        def _due(key: str, hours: float) -> bool:
            last = runtime.get(db, key)
            if not last:
                return True
            try:
                return (now - datetime.fromisoformat(last)).total_seconds() >= hours * 3600
            except ValueError:
                return True

        if settings.hyperopt_enabled and _due("hyperopt_last_at", settings.hyperopt_interval_hours):
            for sym in settings.watchlist:
                if hyperopt.run_for(db, sym) is not None:
                    hyperopt_runs += 1
            runtime.set(db, "hyperopt_last_at", now.isoformat())
        if settings.ml_enabled and _due("ml_last_at", settings.ml_retrain_hours):
            ml_trained = ml.train(db) is not None
            runtime.set(db, "ml_last_at", now.isoformat())
        # Stage 3: check the volatility-derived target against what closed sessions actually
        # did. Time-gated like the rest — learning on every cycle would chase noise.
        if _due("autotune_learn_last_at", settings.autotune_learn_interval_hours):
            from app import autotune

            autotune.learn_from_outcomes(db)
            runtime.set(db, "autotune_learn_last_at", now.isoformat())
    except Exception:  # periodic tuning must never kill the cycle
        logger.exception("phase-c periodic tasks failed")
    return hyperopt_runs, ml_trained


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib raises HTTPError(3xx) instead of following it. A monitor
    that answers 302 → http://127.0.0.1/... would otherwise walk straight past the URL guard."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_HEARTBEAT_OPENER = urllib.request.build_opener(_NoRedirect)
_heartbeat_refused_warned: set[str] = set()


def _open_heartbeat(url: str, timeout: float = 5):
    """GET *url* without following redirects (a seam the tests replace)."""
    return _HEARTBEAT_OPENER.open(url, timeout=timeout)


def _fire_heartbeat_ping(url: str) -> None:
    """Best-effort GET to *url* (a healthchecks.io-style dead-man's switch). Runs on the
    calling thread — `_ping_heartbeat` is what offloads this to a daemon thread. NEVER
    raises: a monitor that is slow, unreachable, or returns an error must not surface here,
    only be noted at debug level.

    SSRF guard: `settings.heartbeat_url` is editable at runtime (POST /api/kss-settings, auth
    off on paper), so it is checked again HERE, with DNS — `security.outbound_url_problem`
    admits only https to public addresses — and the request never follows a redirect. A
    refused URL is logged once at WARNING (the external monitor going silent is the alert).
    The response is read+closed via a context manager rather than left to the garbage
    collector (the opener's return value is a connection that stays open until closed).
    """
    problem = security.outbound_url_problem(url, resolve=True)
    if problem is not None:
        if url not in _heartbeat_refused_warned:
            _heartbeat_refused_warned.add(url)
            logger.warning("heartbeat ping refused — %s", problem)
        return
    try:
        with _open_heartbeat(url, timeout=5) as resp:
            resp.read(1)
    except Exception:
        logger.debug("heartbeat ping to %s failed", url, exc_info=True)


def _spawn_daemon(target, args: tuple = ()) -> None:
    """Run *target* on a new daemon thread. A thin, overridable seam so a test can make the
    call synchronous without touching the global `threading.Thread` (which every other
    thread pool in the process — e.g. the scanner's OHLCV fetch pool — also constructs from)."""
    threading.Thread(target=target, args=args, daemon=True).start()


def _ping_heartbeat() -> None:
    """Fire the configured heartbeat URL (settings.heartbeat_url) in a daemon thread so a
    slow or dead monitor can never block the scheduler loop. No-op when unconfigured."""
    url = settings.heartbeat_url
    if not url:
        return
    _spawn_daemon(_fire_heartbeat_ping, (url,))


def run_cycle(db: Session) -> dict:
    """One scheduler cycle. Returns a small summary (counts), not data dumps."""
    global _last_cycle_at, _last_summary
    from app import autotune, circuit, notify
    # Before anything reads the gates: a configuration that contradicts itself trades NOTHING
    # and says nothing about it, so put it back into a range that can actually open a session.
    tuned = autotune.enforce_consistency(db)
    # Cheap, live-only, self-throttled diagnostic: alert on a public-IP change (the likely
    # cause once a whitelist is set), BEFORE anything below touches the exchange this cycle.
    # Never raises (see check_ip_change); inert on paper.
    check_ip_change(db)
    # Entry-only asset guard (app/data/asset_guard.py): a DB-only check (no network) that
    # notes — once per symbol+reason — when an ACTIVE session's coin just became flagged
    # (Monitoring/delisting/etc). Never touches the session itself.
    try:
        from app.data import asset_guard

        asset_guard.audit_held_symbols(db)
    except Exception:  # a diagnostic check must never break the cycle
        logger.debug("asset_guard.audit_held_symbols failed", exc_info=True)
    # A fill whose KSS hook failed leaves a session blind to coins it holds; heal it before
    # anything below judges that session. BEFORE reconcile, so a further partial fill cannot mark
    # the wave filled on its own quantity alone and hide the lost one.
    _replay_lost_fill_hooks(db)
    # Live-only: book fills of resting maker orders the exchange filled since last cycle,
    # BEFORE TP/scan run so sessions/positions reflect reality. No-op on paper.
    reconciled = orders.reconcile_live_orders(db)
    # Straight after reconciliation, while session statuses are fresh: retire rungs still
    # pending for a session that has ended, so the venue never holds an unmanaged BUY.
    service.sweep_orphan_waves(db)
    # Per-session failures are contained inside the sweep; this guard covers the query itself so
    # TP management, the resting-TP sync and the circuit breaker below always run.
    try:
        closed = service.sweep_deadlines(db)
    except Exception:
        db.rollback()
        logger.exception("run_cycle: sweep_deadlines failed; continuing the cycle")
        closed = []
    tp = service.manage_open_sessions(db)
    service.manage_orphan_positions(db)  # TP/SL leftover positions no session/OPUS covers
    # Max-DCA is PULL-only now (folded into /summary + a 'Liệt kê' button) — no proactive push.
    scan: dict
    try:
        scan = scanner.run_scan(db)
    except scanner.ScanInProgress:
        # A manual /api/scan is mid-flight; skip this cycle's scan rather than collide on the
        # SQLite writer. The rest of the cycle (TP, breaker, auto-fill) still runs.
        logger.info("run_cycle: scan already in progress, skipping scan this cycle")
        scan = {"scan_id": None, "candidates": []}
    breaker = circuit.evaluate(db)
    frozen = breaker["frozen"]

    # Phase C: periodic per-pair hyperopt + ML retrain (time-gated, never blocks).
    hyperopt_runs, ml_trained = _run_periodic(db)

    # Both of these now self-gate PER ORDER on the freeze (`orders.freeze_blocks`), not as a
    # whole-function short-circuit here: a freeze must never stop a SELL (exits are never
    # gated, on any path — this early `not frozen` used to also skip a paper resting TP LIMIT
    # fill, which was the bug), and with `breaker_blocks_ladder_rungs` off a DCA-ladder rung of
    # a still-active session passes straight through too (measured — see `freeze_blocks`).
    # Live maker model (1.5): rungs queued above rest on the exchange NOW instead of waiting
    # for the market to reach them. Self-guards (no-op on paper / maker off), so it runs
    # unconditionally — cancels must drain even while frozen; placement re-gates per order.
    resting_tp = service.sync_resting_tp(db)
    resting = orders.sync_resting_orders(db)
    filled = orders.auto_fill_due_orders(db) if settings.auto_trade else []
    auto_approved = orders.auto_approve_by_policy(db)  # self-guards on autoapprove_enabled
    audit.log(db, "scheduler", "cycle", deadlines_closed=len(closed), tp_queued=len(tp),
              candidates=len(scan["candidates"]), auto_filled=len(filled),
              auto_approved=len(auto_approved), reconciled=len(reconciled),
              resting_placed=resting["placed"], resting_cancelled=resting["cancelled"],
              resting_tp=resting_tp["queued"] + resting_tp["replaced"], frozen=frozen,
              autotuned=len(tuned),
              hyperopt_runs=hyperopt_runs, ml_trained=ml_trained)
    db.commit()
    # Periodic Telegram digest (no-op unless telegram_digest_hours>0 and the interval elapsed).
    try:
        notify.maybe_send_digest(db)
    except Exception:
        logger.debug("maybe_send_digest failed")
    summary = {
        "deadlines_closed": closed,
        "tp_queued": tp,
        "scan_id": scan["scan_id"],
        "auto_filled": filled,
        "auto_approved": auto_approved,
        "reconciled": reconciled,
        "resting": resting,
        "resting_tp": resting_tp,
        "frozen": frozen,
        "hyperopt_runs": hyperopt_runs,
        "ml_trained": ml_trained,
    }
    _last_cycle_at = utcnow().isoformat()
    _last_summary = {k: (len(v) if isinstance(v, list) else v) for k, v in summary.items()}
    # Outbound dead-man's switch (C4): ping an external monitor now that the cycle reached
    # here WITHOUT raising. Placed after every other bookkeeping line in the function so an
    # exception anywhere above (scan, TP, ...) skips the ping — a failed cycle must
    # stay silent, that silence IS the alert on the monitor's side. Fire-and-forget in a
    # daemon thread: a slow/dead monitor must never hold up the next cycle.
    _ping_heartbeat()
    return summary


def _cycle_once() -> None:
    db = SessionLocal()
    try:
        # Warm the OHLCV candle cache OUTSIDE _work_lock first: the fetch is network-heavy
        # (~minutes on a cold cache after a restart) but read-only w.r.t. session rows, so
        # doing it off-lock keeps the 90s position-guard responsive. run_cycle's own
        # _prefetch_candles then hits the warm cache, so the lock is held only for the fast
        # write phase. Best-effort — on failure run_cycle fetches under the lock as before.
        try:
            scanner.prefetch_universe_candles(db)
        except Exception:
            logger.exception("candle prefetch failed (non-fatal; scan will fetch under lock)")
        # Asset-guard snapshot refresh (product list + delisting articles): network-heavy
        # (up to a ~10s timeout) but read-only w.r.t. session rows, so — like the candle
        # prefetch above — it runs OFF _work_lock and self-throttles on asset_guard_refresh_min,
        # so most cycles no-op here. Never raises (refresh_if_due is self-contained).
        try:
            from app.data import asset_guard

            asset_guard.refresh_if_due(db)
        except Exception:
            logger.exception("asset_guard refresh failed (non-fatal; last-good snapshot kept)")
        with _work_lock:  # never run concurrently with the fast guard
            run_cycle(db)
    finally:
        db.close()


def _guard_reconcile_backlog(db: Session) -> int:
    """Count of tracked (linked, non-terminal) orders reconcile would fetch this pass — the
    same filter ``orders.reconcile_live_orders`` queries. Cheap: one COUNT, no per-order fetch."""
    from app.models import PendingOrder

    return (
        db.query(PendingOrder)
        .filter(
            PendingOrder.exchange_order_id.isnot(None),
            (PendingOrder.exchange_status.is_(None))
            | (PendingOrder.exchange_status.notin_(orders._TERMINAL_EXCHANGE_STATUS)),
        )
        .count()
    )


def _replay_lost_fill_hooks(db: Session) -> None:
    """`service.replay_lost_fill_hooks`, contained: the pass it precedes must always run."""
    try:
        service.replay_lost_fill_hooks(db)
    except Exception:
        db.rollback()
        logger.exception("fill-hook replay pass failed; continuing")


def _reconcile_due() -> bool:
    """Whether the guard's reconcile pass should run on THIS tick, per
    `settings.kss_reconcile_interval_sec` — separate from `kss_exit_check_sec`, which only
    gates how often `_guard_once` itself is called. The exit check is free (prices come from
    the live WS feed cache); reconcile costs exchange weight, so it gets its own, coarser
    cadence within the same guard tick. 0 = every tick (the pre-split behaviour: reconcile and
    the exit check always shared one cadence). Never having reconciled yet (`_last_reconcile_at
    is None`) always counts as due, so a fresh process's first tick reconciles immediately."""
    interval = settings.kss_reconcile_interval_sec
    if interval <= 0 or _last_reconcile_at is None:
        return True
    from datetime import datetime

    try:
        elapsed = (utcnow() - datetime.fromisoformat(_last_reconcile_at)).total_seconds()
    except ValueError:
        return True  # a corrupt stamp must not wedge reconcile off forever
    return elapsed >= interval


def _guard_once() -> None:
    global _last_guard_at, _last_reconcile_at
    db = SessionLocal()
    try:
        with _work_lock:  # serialize with the 30-min cycle
            _replay_lost_fill_hooks(db)
            # C2: reconcile BEFORE the guard's exit checks — without this, `run_position_guard`
            # sizes hard-SL decisions off `total_filled_qty` that can be a full scan_interval_min
            # stale while rungs fill on the venue between run_cycle's own reconcile calls.
            # Self-gates on live_enabled() (paper no-ops) and is idempotent, so calling it here
            # on top of run_cycle's call is safe. At ~9 tracked orders this is ~36 weight per
            # reconcile pass (fetch_order is weight 4) — bounded below by
            # GUARD_RECONCILE_MAX_ORDERS so a larger backlog cannot add tens of seconds of
            # SERIAL fetch_order latency ahead of the hard-SL check this guard exists to run
            # fast, AND throttled by `_reconcile_due()`/`kss_reconcile_interval_sec` so a short
            # `kss_exit_check_sec` does not multiply exchange weight — run_cycle's own reconcile
            # (every scan_interval_min) still covers everything regardless of either skip. Any
            # exception is swallowed AND rolled back: a flush/commit-level failure (e.g.
            # "database is locked") leaves the session needing a rollback, and without one
            # `run_position_guard`'s first query would raise PendingRollbackError and kill the
            # entire exit tick — repeatedly.
            if _reconcile_due():
                try:
                    backlog = _guard_reconcile_backlog(db)
                    if backlog > GUARD_RECONCILE_MAX_ORDERS:
                        logger.warning(
                            "position-guard reconcile skipped this tick — %d tracked orders "
                            "exceeds GUARD_RECONCILE_MAX_ORDERS (%d); run_cycle's reconcile "
                            "still covers everything", backlog, GUARD_RECONCILE_MAX_ORDERS,
                        )
                    else:
                        orders.reconcile_live_orders(db)
                    _last_reconcile_at = utcnow().isoformat()
                except Exception:
                    logger.exception("position-guard reconcile failed")
                    try:
                        db.rollback()
                    except Exception:
                        logger.exception("position-guard reconcile rollback also failed")
            service.run_position_guard(db)
            # Paper touch model: the 1-minute candles that fill a resting rung or take-profit
            # arrive between 15-minute cycles, so the fill check runs on the guard's cadence
            # too — otherwise a touch is booked up to 15 minutes late, at the wrong avg for
            # the next rung's target. Paper-only (touch_model_active). No `is_frozen` gate here
            # any more — `auto_fill_due_orders` self-gates per order via `orders.freeze_blocks`,
            # so a frozen breaker never stops a SELL (a paper resting TP fill) and, with
            # `breaker_blocks_ladder_rungs` off, lets a DCA-ladder rung of an active session
            # through too.
            if orders.touch_model_active() and settings.auto_trade:
                try:
                    orders.auto_fill_due_orders(db)
                    db.commit()
                except Exception:
                    logger.exception("position-guard paper touch-fill failed")
                    try:
                        db.rollback()
                    except Exception:
                        logger.exception("position-guard touch-fill rollback also failed")
            _last_guard_at = utcnow().isoformat()
    finally:
        db.close()


async def _loop() -> None:
    logger.info("scheduler started (every %s min)", settings.scan_interval_min)
    while True:
        try:
            # Offload the blocking, network-heavy cycle to a thread so the event
            # loop (and the API) stays responsive.
            await asyncio.to_thread(_cycle_once)
        except Exception:  # a bad cycle must not kill the loop
            logger.exception("scheduler cycle failed")
        await asyncio.sleep(max(settings.scan_interval_min, 1) * 60)


def guard_should_run() -> bool:
    """Whether the fast exit guard runs at all.

    It used to be gated on ``kss_dynamic_tp_enabled``, which defaults to False — so on a
    default install the hard stop-loss, the crash-detect and the freeze-immune exit filler
    never ran, and the only exit check was the 30-minute cycle. That sampling gap is what once
    turned a -15% floor into a -17.3% realised loss, and `run_position_guard`'s own docstring
    calls the hard SL "always-on safety, independent of the dynamic-TP toggle". The dynamic-TP
    parts inside the guard still self-gate on their own flag; the protection does not.

    ``kss_exit_check_sec = 0`` is the deliberate off switch.
    """
    return settings.kss_exit_check_sec > 0


async def _guard_loop() -> None:
    """Fast, lightweight exit guard — decoupled from the 30-min cycle so the hard stop-loss and
    a trailing stop are checked every ``kss_exit_check_sec`` rather than every 30 minutes."""
    logger.info("position-guard started (every %ss)", settings.kss_exit_check_sec)
    while True:
        try:
            if guard_should_run():
                await asyncio.to_thread(_guard_once)
        except Exception:  # a bad guard tick must not kill the loop
            logger.exception("position-guard tick failed")
        await asyncio.sleep(max(settings.kss_exit_check_sec, 5))


def fast_exit_should_run() -> bool:
    """Whether the fast take-profit loop (task 1.11) runs at all. ``kss_fast_exit_sec <= 0`` is
    the deliberate off switch — today's behaviour, only the 90s guard and the 30-min cycle check
    exits. `service.run_fast_exit` has its own, independent gate (a fresh WS feed) — this only
    controls whether the loop bothers to call it."""
    return settings.kss_fast_exit_sec > 0


def _runner_shadow_once(db: Session) -> None:
    """SHADOW, compute-only measurement pass (app.kss.runner_shadow) — logs what two alternative
    exits WOULD have earned against every real KSS take-profit fill; never places, cancels or
    modifies an order. Gated on ``runner_shadow_enabled``; while OFF it drops the watermark so
    re-enabling re-seeds it to "now" (a TP that filled while the shadow was off was never
    observed live and must not be back-filled). Run via ``_runner_shadow_tick`` — its OWN
    session, never under ``_work_lock``."""
    from app.kss import runner_shadow

    if not settings.runner_shadow_enabled:
        runner_shadow.forget_watermark(db)
        return

    runner_shadow.sync_new_tp_fills(db)
    symbols = runner_shadow.open_symbols(db)
    if not symbols:
        return
    from app.market import cached_prices

    runner_shadow.tick(db, cached_prices(symbols), utcnow())


def _fast_exit_once() -> None:
    """One fast-exit tick. Skips — no DB session opened, no writes — when ``_work_lock`` is
    already held by the 30-min cycle or the 90s guard: a second concurrent writer on the same
    session is the documented double-sell hazard ``_work_lock`` exists to prevent. The next
    tick, at most ``kss_fast_exit_sec`` later, retries; the 90s guard covers every session
    regardless of whether this tick ran."""
    if not _work_lock.acquire(blocking=False):
        return
    try:
        db = SessionLocal()
        try:
            service.run_fast_exit(db)
        finally:
            db.close()
    finally:
        _work_lock.release()


def _runner_shadow_tick() -> None:
    """One runner-shadow pass on its OWN session, AFTER ``_work_lock`` is released. Both are
    deliberate: the 90s guard and the 30-min cycle acquire ``_work_lock`` BLOCKING, so any shadow
    time under it would delay them directly; and sharing the exit's session would let a shadow
    ``commit()`` persist exit-path work that was left uncommitted (e.g. an ``approve_order`` that
    raised mid-way) — work ``db.close()`` would otherwise have discarded. Never raises."""
    db = SessionLocal()
    try:
        _runner_shadow_once(db)
    except Exception:  # SHADOW only — must never reach the loop, let alone an exit
        logger.exception("runner-shadow tick failed")  # close() below rolls back
    finally:
        db.close()


def _fast_exit_pass() -> None:
    """The fast loop's unit of work: the real exit tick (under ``_work_lock``), THEN the
    measurement-only shadow (outside it, own session)."""
    _fast_exit_once()
    _runner_shadow_tick()


async def _fast_exit_loop() -> None:
    """Fast take-profit loop (task 1.11): while the WS price feed is fresh, re-checks
    profitable/armed sessions every ``kss_fast_exit_sec`` instead of waiting for the 90s guard.
    Floored at 1s regardless of the knob's configured value."""
    logger.info("fast-exit loop started (every %ss)", settings.kss_fast_exit_sec)
    while True:
        try:
            if fast_exit_should_run():
                await asyncio.to_thread(_fast_exit_pass)
        except Exception:  # a bad tick must not kill the loop
            logger.exception("fast-exit tick failed")
        await asyncio.sleep(max(settings.kss_fast_exit_sec, 1.0))


def _equity_snapshot_tick() -> None:
    """One equity-history tick on its OWN session, outside ``_work_lock``: stamps the hour that
    just finished (once; a repeat is a no-op). Display-only — never raises, never delays an exit."""
    from app import equity_history

    db = SessionLocal()
    try:
        equity_history.write_live_snapshot(db)
    except Exception:  # must never reach the loop, let alone trading
        logger.exception("equity snapshot tick failed")
    finally:
        db.close()


async def _equity_loop() -> None:
    """Every ~2 minutes check whether the last finished hour has its equity snapshot yet."""
    logger.info("equity-snapshot loop started (hourly rows)")
    while True:
        try:
            await asyncio.to_thread(_equity_snapshot_tick)
        except Exception:  # a bad tick must not kill the loop
            logger.exception("equity snapshot loop tick failed")
        await asyncio.sleep(120)


def _price_watch_tick() -> None:
    """One dead-feed check on what the guard last saw, on its OWN session. Never raises."""
    from app import price_watch

    db = SessionLocal()
    try:
        price_watch.tick(db)
    except Exception:  # observability only
        logger.exception("price watch tick failed")
    finally:
        db.close()


async def _price_watch_loop() -> None:
    """Every 30s: alert if open positions have gone unpriced (see app.price_watch)."""
    while True:
        try:
            await asyncio.to_thread(_price_watch_tick)
        except Exception:  # a bad tick must not kill the loop
            logger.exception("price watch loop tick failed")
        await asyncio.sleep(30)


def start() -> bool:
    """Start the background loop if not already running. Returns True if started.

    Refuses to start (returns False) when another app process already holds the
    singleton lock — only one process may run the scan loop, or the two race
    scanner._can_open and overshoot max_concurrent_sessions."""
    global _task
    if _task and not _task.done():
        return False
    if not _acquire_singleton_lock(settings.scheduler_lock_port):
        logger.warning(
            "scheduler NOT started — another app instance already holds the singleton lock "
            "(127.0.0.1:%d). Run a single process per lock port, or give a parallel instance a "
            "distinct scheduler_lock_port.", settings.scheduler_lock_port,
        )
        return False
    settings.scheduler_enabled = True
    _task = asyncio.create_task(_loop())
    global _guard_task
    if not (_guard_task and not _guard_task.done()):
        _guard_task = asyncio.create_task(_guard_loop())
    global _fast_exit_task
    if not (_fast_exit_task and not _fast_exit_task.done()):
        _fast_exit_task = asyncio.create_task(_fast_exit_loop())
    global _equity_task
    if not (_equity_task and not _equity_task.done()):
        _equity_task = asyncio.create_task(_equity_loop())
    global _price_watch_task
    if not (_price_watch_task and not _price_watch_task.done()):
        _price_watch_task = asyncio.create_task(_price_watch_loop())
    global _started_at
    # Stamped HERE, not at process/module import: this is what lets /health measure the
    # "never completed a first pass" grace from when the scheduler itself began, so turning
    # full_auto on hours into an already-running process gets a fresh grace window instead of
    # being judged against however long the process had already been up (2026-09-23 cross-check).
    _started_at = utcnow().isoformat()
    return True


def stop() -> bool:
    """Stop the background loop. Returns True if a running task was cancelled."""
    global _task, _guard_task, _fast_exit_task, _equity_task, _price_watch_task, _started_at
    settings.scheduler_enabled = False
    cancelled = False
    if _task and not _task.done():
        _task.cancel()
        cancelled = True
    _task = None
    if _guard_task and not _guard_task.done():
        _guard_task.cancel()
    _guard_task = None
    if _fast_exit_task and not _fast_exit_task.done():
        _fast_exit_task.cancel()
    _fast_exit_task = None
    if _equity_task and not _equity_task.done():
        _equity_task.cancel()
    _equity_task = None
    if _price_watch_task and not _price_watch_task.done():
        _price_watch_task.cancel()
    _price_watch_task = None
    _started_at = None
    _release_singleton_lock()  # free the lock so the same process can restart cleanly
    return cancelled


def is_running() -> bool:
    return bool(_task and not _task.done())
