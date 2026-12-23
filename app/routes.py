"""
Core HTTP layer: JSON API + server-rendered dashboard (HTMX) + WebSocket.

Routes are thin — they validate input, call a domain/read function, and return
either JSON or an HTML fragment. No business logic lives here.
"""

from __future__ import annotations

import asyncio
import hmac
import math
from datetime import datetime, timezone
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import (
    capital,
    capital_scale,
    charts,
    circuit,
    costengine,
    costs,
    deposits,
    diagrams,
    equity_history,
    execution,
    hyperopt,
    market,
    ml,
    notify,
    notify_discord,
    orders,
    pnlcal,
    portfolio,
    price_watch,
    runtime,
    savings,
    scanner,
    scheduler,
    scoreboard,
    session_map,
    timefmt,
)
from app.clock import utcnow
from app.config import settings
from app.db import get_db
from app.kss import service as kss_service
from app.models import SESSION_ACTIVE, AgentVoteRecord, AuditLog, Candidate, KssSession, ScanRun
from app.orchestrator import service as opus_service
from app.security import require_api_key

_TEMPLATES_DIR = Path(__file__).parent / "templates"


class _Templates(Jinja2Templates):
    """starlette 1.x removed the legacy ``TemplateResponse(name, {"request": request, ...})`` call
    shape that every route here uses. Accept it by forwarding to the current
    ``(request, name, context)`` signature; calls already in the current shape pass straight
    through. Once the call sites are migrated this subclass can go."""

    def TemplateResponse(self, *args, **kwargs):  # noqa: N802 — starlette's method name
        if args and isinstance(args[0], str):  # legacy: (name, context, ...)
            name, rest = args[0], list(args[1:])
            context = rest.pop(0) if rest else kwargs.pop("context")
            return super().TemplateResponse(context["request"], name, context, *rest, **kwargs)
        return super().TemplateResponse(*args, **kwargs)


templates = _Templates(directory=str(_TEMPLATES_DIR))
# Display filters: money = ##,###.## (thousands + 2dp); qty keeps crypto precision.
templates.env.filters["money"] = lambda v: f"{float(v or 0):,.2f}"


def _money_kmb(v) -> str:
    """Abbreviated money: full below 1K, then K/M/B. For amounts, not prices."""
    n = float(v or 0)
    sign = "-" if n < 0 else ""
    a = abs(n)
    if a < 1e3:
        return f"{n:,.2f}"
    if a < 1e6:
        return f"{sign}{a / 1e3:.1f}K"
    if a < 1e9:
        return f"{sign}{a / 1e6:.2f}M"
    return f"{sign}{a / 1e9:.2f}B"


templates.env.filters["money_kmb"] = _money_kmb


def _price(v) -> str:
    """A coin PRICE: 2dp from 100 up, 4dp from 1, and 4 significant digits below 1 — `money`
    rendered PUMP at 0.00482 as "0.00" and BABY at 0.01407 as "0.01"."""
    n = float(v or 0)
    a = abs(n)
    if a == 0 or a >= 100:
        return f"{n:,.2f}"
    if a >= 1:
        return f"{n:,.4f}"
    return f"{n:.{3 - math.floor(math.log10(a))}f}"


templates.env.filters["price"] = _price
templates.env.filters["qty"] = lambda v: f"{float(v or 0):,.6f}"
templates.env.filters["ladder"] = charts.pyramid_ladder_svg  # session dict -> SVG
# Display timezone: stored UTC -> local (Vietnam GMT+7) HH:MM:SS / full datetime.
templates.env.filters["hms"] = timefmt.local_hms
templates.env.filters["localdt"] = timefmt.local_dt

api_router = APIRouter()
ui_router = APIRouter()


# --- request models -----------------------------------------------------


class ManualOrder(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=20)
    side: str = Field(..., pattern="^(BUY|SELL|buy|sell)$")
    quantity: float | None = Field(None, gt=0)
    pips: float | None = Field(None, gt=0)
    price: float = Field(0.0, ge=0)
    order_type: str = Field("LIMIT", max_length=12)


class RejectBody(BaseModel):
    reason: str = Field("", max_length=500)


# --- JSON API -----------------------------------------------------------


def _seconds_ago(iso_ts: str | None) -> float | None:
    """Seconds since *iso_ts* (an isoformat UTC timestamp), or None if absent/unparseable."""
    if not iso_ts:
        return None
    try:
        return (utcnow() - datetime.fromisoformat(iso_ts)).total_seconds()
    except (ValueError, TypeError):  # TypeError: an aware stamp vs naive utcnow() must not 500
        return None


def _valid_since(ts: str | None, since: str | None) -> str | None:
    """*ts* if it is at/after *since* (or *since* is absent) — else None, as if *ts* were never
    set. Used so a last_cycle_at/last_guard_at left over from a PREVIOUS scheduler run (stop()
    clears started_at but not these) is never mistaken for evidence THIS run ever completed a
    pass — see health()'s 2026-09-23 round-2 cross-check note."""
    if ts is None or since is None:
        return ts
    try:
        return ts if datetime.fromisoformat(ts) >= datetime.fromisoformat(since) else None
    except (ValueError, TypeError):  # TypeError: naive vs aware comparison
        return ts


# 2026-09-22 split-brain outage: recorded once, at module import (routes.py is imported once
# per process, at lifespan/app-creation time) — the reference point `/health` uses to tell
# "still booting" apart from "actually stalled". A process that answers HTTP with a scheduler
# that never started, or that started but has never completed a first cycle/guard pass, looked
# identical to a normal boot for `health_boot_grace_sec` seconds; past that it is a real stall.
_PROCESS_STARTED_AT = utcnow()


# `async def` ON PURPOSE (I1): a sync route runs on the shared anyio thread pool, together with
# ~100 other sync routes. A network blip leaves dashboard partials blocked in ccxt (20 s timeout
# each), the pool fills, and /health queued behind them - the external watchdog saw "unreachable"
# twice and killed an app that was still completing its cycles (7 restarts in 70 min on 16/10).
# The body below reads only in-memory scheduler/price-watch state, settings and credentials_ok():
# no DB, no network, no lock - so it is safe to run directly on the event loop. KEEP IT THAT WAY:
# anything blocking added here must go through anyio.to_thread with its own small limiter.
@api_router.get("/health")
async def health():
    """Liveness + truthfulness check. A bare {"status": "ok"} used to be returned even when a
    dead API key had silenced every signed call — the app looked alive while nothing traded and
    the owner was never told. Fields ADDED (existing "status"/"ok" kept for anything already
    depending on it): whether the scheduler loop is actually running, how long ago its last
    cycle completed (None if it has never run), and whether the last signed exchange call
    succeeded (credentials_ok — see app.execution.credentials_ok).

    2026-09-03 hang hardening: a wedged ccxt socket (no client-side timeout — since fixed, see
    config.exchange_timeout_sec) let the process run unresponsive for 72 minutes before Windows
    force-killed it — the scheduler thread was simply never coming back, but nothing here said
    so. `stalled` reports whether either background loop (the ~scan_interval_min cycle, or the
    90s exit guard) has gone conspicuously longer than its own interval without completing a
    pass, so an OUTSIDE watchdog (data/ensure_live.ps1) can restart a wedged-but-not-crashed
    process. Deliberately does NOT change the HTTP status code — an external monitor parses the
    body, and a 500 here would make the watchdog kill a possibly-fine app (e.g. mid-restart,
    before either loop has run its first pass — the boot case, never stalled).

    2026-09-22 split-brain outage: a process that lost the scheduler singleton lock race
    (app.scheduler._acquire_singleton_lock) bound :8001 anyway and served this endpoint for
    ~13.7h with the scheduler simply never started — the check above only ever looked at
    loops that HAD run at least once, so a loop that never started at all read as the same
    "boot case, never stalled". `stall_reason` closes that gap.

    2026-09-23 cross-check fixes: (1) EVERY stall reason is now gated on
    `app.scheduler.should_run()` — an operator who deliberately stopped the scheduler (or never
    turned it on) must never see stale cycle/guard timestamps reported as a fresh stall, and an
    external watchdog must never "fix" a state the operator chose on purpose. (2) the
    "never completed a first pass" grace (health_boot_grace_sec) is measured from the
    SCHEDULER's own start time (app.scheduler.status()['started_at']), not process start — a
    real boot has been measured spending well over half of a 180s process-start-measured grace
    just getting the scheduler started, and flipping full_auto on hours into an already-running
    process was judged against that same stale clock. The "never started AT ALL" case
    (scheduler_not_running) has no scheduler-start timestamp to measure from, so it keeps its
    own, larger, process-start-measured bound (scheduler_not_running_grace_sec).

    2026-09-23 round-2 cross-check: last_cycle_at/last_guard_at survive a stop() (only
    started_at is cleared), so a re-enable more than cycle_stall_after/guard_stall_after after
    the PREVIOUS run instantly read the leftover stamp as "went quiet", not "hasn't run yet" —
    see `_valid_since`, which discards a stamp older than the current started_at."""
    should_run = scheduler.should_run()
    st = scheduler.status()
    scheduler_started_at = st.get("started_at")
    # 2026-09-23 round-2 cross-check: scheduler.stop() clears started_at but leaves
    # last_cycle_at/last_guard_at exactly where the PREVIOUS run left them — so a re-enable
    # (Scheduler back on, full-auto back on) more than cycle_stall_after/guard_stall_after
    # after that previous run instantly read as "cycle_stalled"/"guard_stalled", and an
    # external watchdog could kill the app in the middle of its first cycle after a legitimate
    # restart. A stamp from before the CURRENT start() is not evidence this run ever completed
    # a pass — treat it as if it were absent (the never-ran path, gated by its own start-based
    # grace) rather than as a stale-but-real one.
    last_cycle_at = _valid_since(st["last_cycle_at"], scheduler_started_at)
    # .get(): an older/partial test double for scheduler.status() may not carry this key yet.
    last_guard_at = _valid_since(st.get("last_guard_at"), scheduler_started_at)
    # kss_reconcile_interval_sec split: the guard's reconcile pass now has its own cadence,
    # decoupled from the exit check itself — surfaced the same way as guard_seconds_ago so an
    # operator/watchdog can see reconcile is still happening, just less often.
    last_reconcile_at = st.get("last_reconcile_at")
    scheduler_running = bool(st["scheduler_running"])
    last_cycle_seconds_ago = _seconds_ago(last_cycle_at)
    guard_seconds_ago = _seconds_ago(last_guard_at)
    reconcile_seconds_ago = _seconds_ago(last_reconcile_at)
    cycle_stall_after = max(3 * settings.scan_interval_min * 60, 900)
    guard_stall_after = max(10 * settings.kss_exit_check_sec, 600)
    cycle_stalled = last_cycle_seconds_ago is not None and last_cycle_seconds_ago > cycle_stall_after
    guard_stalled = guard_seconds_ago is not None and guard_seconds_ago > guard_stall_after

    # 2026-09-22 split-brain outage / 2026-09-23 cross-check: past their respective graces, a
    # scheduler that SHOULD be running but isn't (measured from PROCESS start — there is no
    # scheduler-start timestamp when it never started) or whose loops have never completed a
    # first pass (measured from the SCHEDULER's own start) is reported as stalled. NONE of this
    # — including the older "ran once, then went quiet" checks below — applies when the
    # scheduler is not supposed to be running at all: stale timestamps from a deliberately
    # stopped scheduler are not a stall.
    process_boot_elapsed = (utcnow() - _PROCESS_STARTED_AT).total_seconds()
    past_not_running_grace = process_boot_elapsed > settings.scheduler_not_running_grace_sec
    scheduler_boot_elapsed = _seconds_ago(scheduler_started_at)
    past_never_ran_grace = (
        scheduler_boot_elapsed is not None and scheduler_boot_elapsed > settings.health_boot_grace_sec
    )
    stall_reason: str | None = None
    if should_run:
        if not scheduler_running:
            if past_not_running_grace:
                stall_reason = "scheduler_not_running"
        elif last_cycle_at is None:
            if past_never_ran_grace:
                stall_reason = "cycle_never_ran"
        elif scheduler.guard_should_run() and last_guard_at is None:
            if past_never_ran_grace:
                stall_reason = "guard_never_ran"
        if stall_reason is None:
            if cycle_stalled:
                stall_reason = "cycle_stalled"
            elif guard_stalled:
                stall_reason = "guard_stalled"

    feed = price_watch.snapshot()
    return {
        "status": "ok",
        "scheduler_running": scheduler_running,
        # Exposed so an external watchdog can tell "the operator stopped it on purpose" (should
        # run: false) apart from "it should be running and isn't" — see live_watchdog.py's
        # is_confirmed_started, which no longer waits out the full startup timeout for a
        # scheduler nobody wants running (2026-09-23 round-2 cross-check).
        "should_run": should_run,
        "last_cycle_at": last_cycle_at,
        "last_cycle_seconds_ago": last_cycle_seconds_ago,
        "guard_seconds_ago": guard_seconds_ago,
        "reconcile_seconds_ago": reconcile_seconds_ago,
        "stalled": stall_reason is not None,
        "stall_reason": stall_reason,
        "credentials_ok": execution.credentials_ok(),
        # Informational ONLY - must never feed `stalled`: the watchdog restarts the app on that,
        # and a restart cannot fix an exchange outage, only loop through it.
        "price_feed_ok": feed["price_feed_ok"],
        "unpriced_positions": feed["unpriced_positions"],
        "oldest_price_sec": feed["oldest_price_sec"],
    }


@api_router.get("/api/summary")
def get_summary(db: Session = Depends(get_db)):
    return portfolio.summary_view(db)


@api_router.get("/api/positions")
def get_positions(db: Session = Depends(get_db)):
    return portfolio.positions_view(db)


@api_router.get("/api/trades")
def get_trades(limit: int = 50, db: Session = Depends(get_db)):
    return portfolio.trades_view(db, limit=limit)


@api_router.get("/api/pending")
def get_pending(status: str | None = None, db: Session = Depends(get_db)):
    return [o.to_dict() for o in orders.list_pending(db, status=status)]


@api_router.post("/api/orders", dependencies=[Depends(require_api_key)])
def create_order(body: ManualOrder, db: Session = Depends(get_db)):
    try:
        order, risk_note = orders.queue_order(
            db,
            symbol=body.symbol,
            side=body.side,
            quantity=body.quantity,
            pips=body.pips,
            price=body.price,
            order_type=body.order_type,
            source="manual",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"order": order.to_dict(), "risk_note": risk_note}


@api_router.post("/api/pending/approve/{order_id}", dependencies=[Depends(require_api_key)])
def approve(order_id: int, db: Session = Depends(get_db)):
    try:
        fill = orders.approve_order(db, order_id, reviewer="dashboard")
    except orders.NotMarketable as exc:  # resting limit the market hasn't reached — not a fault
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"message": "approved", "fill": fill.to_dict()}


@api_router.post("/api/pending/reject/{order_id}", dependencies=[Depends(require_api_key)])
def reject(order_id: int, body: RejectBody, db: Session = Depends(get_db)):
    try:
        order = orders.reject_order(db, order_id, reason=body.reason, reviewer="dashboard")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"message": "rejected", "order": order.to_dict()}


@api_router.post("/api/pending/approve-all", dependencies=[Depends(require_api_key)])
def approve_all(db: Session = Depends(get_db)):
    return {"approved": orders.approve_all(db)}


@api_router.post("/api/pending/reject-all", dependencies=[Depends(require_api_key)])
def reject_all(body: RejectBody, db: Session = Depends(get_db)):
    return {"rejected": orders.reject_all(db, reason=body.reason)}


@api_router.post("/api/pending/auto", dependencies=[Depends(require_api_key)])
def auto_process(db: Session = Depends(get_db)):
    """Run the auto-approval rule now (no-op unless autoapprove_enabled)."""
    return {"auto_approved": orders.auto_approve_by_policy(db)}


def _autoapprove_state(db: Session) -> dict:
    return {
        "enabled": settings.autoapprove_enabled,
        # Display the EFFECT, not the setting: when capital_scale is on this is the resolved
        # ceiling actually enforced by orders.auto_approve_by_policy, not the raw knob.
        "max_notional": capital_scale.autoapprove_notional_cap_usd(db).value,
        "sources": settings.autoapprove_sources,
    }


@api_router.get("/api/autoapprove")
def autoapprove_state(db: Session = Depends(get_db)):
    return _autoapprove_state(db)


@api_router.post("/api/autoapprove", dependencies=[Depends(require_api_key)])
def set_autoapprove(body: AutoApproveBody, db: Session = Depends(get_db)):
    """Update the auto-approval rule. Persisted in runtime_config so it survives restarts."""
    runtime.set_autoapprove(db, enabled=body.enabled, max_notional=body.max_notional)
    return _autoapprove_state(db)


class AutoTradeBody(BaseModel):
    enabled: bool


class FullAutoBody(BaseModel):
    enabled: bool


class SchedulerBody(BaseModel):
    enabled: bool
    interval_min: int | None = Field(None, ge=1, le=1440)


class AutoApproveBody(BaseModel):
    enabled: bool
    max_notional: float | None = Field(None, gt=0)


def _latest_candidates(db: Session) -> list[dict]:
    scan = db.query(ScanRun).order_by(ScanRun.id.desc()).first()
    if not scan:
        return []
    rows = (
        db.query(Candidate)
        .filter(Candidate.scan_id == scan.id)
        .order_by(Candidate.consensus_pct.desc())
        .all()
    )
    return [c.to_dict() for c in rows]


@api_router.post("/api/scan", dependencies=[Depends(require_api_key)])
def run_scan(db: Session = Depends(get_db)):
    """Run one multi-agent scan; creates sessions per the current auto-trade mode."""
    try:
        return scanner.run_scan(db)
    except scanner.ScanInProgress as exc:
        raise HTTPException(status_code=409, detail="a scan is already in progress") from exc


@api_router.get("/api/candidates")
def get_candidates(db: Session = Depends(get_db)):
    return _latest_candidates(db)


@api_router.get("/api/agents/decisions")
def get_agent_decisions(limit: int = 100, db: Session = Depends(get_db)):
    rows = db.query(AgentVoteRecord).order_by(AgentVoteRecord.id.desc()).limit(limit).all()
    return [r.to_dict() for r in rows]


@api_router.get("/api/audit")
def get_audit(limit: int = 100, db: Session = Depends(get_db)):
    rows = db.query(AuditLog).order_by(AuditLog.id.desc()).limit(limit).all()
    return [r.to_dict() for r in rows]


@api_router.get("/api/performance")
def get_performance(db: Session = Depends(get_db)):
    return portfolio.performance_view(db)


@api_router.get("/api/scoreboard")
def get_scoreboard(db: Session = Depends(get_db)):
    """The current book against cash, BTC and its own coins (read-only; null = unknown)."""
    return scoreboard.build(db)


@api_router.get("/api/equity-history")
def get_equity_history(
    days: str = Query("30", pattern="^(7|30|all)$"), db: Session = Depends(get_db)
):
    """Hourly mark-to-market equity snapshots as chart series (read-only, display only)."""
    return equity_history.build_series(db, days)


@api_router.get("/api/equity-history/backfill")
def get_equity_backfill_status():
    """State of the equity-history backfill: idle | running | done | error, plus its counts."""
    return equity_history.backfill_status()


@api_router.post(
    "/api/equity-history/backfill", status_code=202, dependencies=[Depends(require_api_key)]
)
def post_equity_backfill(since: datetime | None = None):
    """Rebuild the missing hourly snapshots from fills + exchange candles on a background thread.
    202 + the running status when started; 409 + the current status when one is already
    running. Idempotent: existing rows (live ones included) are never overwritten."""
    if since is not None and since.tzinfo is not None:
        since = since.astimezone(timezone.utc).replace(tzinfo=None)
    try:
        return equity_history.start_backfill(since)
    except equity_history.BackfillBusy:
        return JSONResponse(
            status_code=409,
            content={"detail": "a backfill is already running",
                     "status": equity_history.backfill_status()},
        )


def _grok_scanner_active() -> bool:
    """Whether the Grok scanner gate would actually run: the knob AND an xAI key."""
    from app.orchestrator import grok  # lazy — avoid import-time coupling

    return grok.scanner_enabled()


def _automation_state(db: Session) -> dict:
    st = scheduler.status()
    active = db.query(KssSession).filter(KssSession.status == SESSION_ACTIVE).count()
    return {
        **st,
        "full_auto": settings.full_auto,
        "auto_trade": settings.auto_trade,
        "autoapprove": settings.autoapprove_enabled,
        "frozen": runtime.is_frozen(db),
        "open_sessions": active,
        "telegram": notify.is_running(),
        "discord": notify_discord.is_running() or notify_discord.webhook_enabled(),
        "hyperopt": settings.hyperopt_enabled,
        "ml": settings.ml_enabled,
        # The knob alone does not run anything: `grok.scanner_enabled()` is knob AND xai key, and
        # `scanner._scan_once` enters the Grok branch only on that. Reporting the raw knob told
        # every API reader the gate was live while it had never once been called (live 2026-09-06:
        # grok_scanner_enabled=1, no XAI key, 0 Grok audit rows ever). Report what RUNS, and keep
        # the knob beside it — the same enabled/active pair the KSS settings panel already renders.
        "grok_scanner": _grok_scanner_active(),
        "grok_scanner_enabled": settings.grok_scanner_enabled,
        "ta_lib": settings.ta_lib_enabled,
        "ta_external": settings.ta_external_enabled,
        "live_trading": settings.live_trading,
        "live_keys": execution.live_key_present(),
        **price_watch.snapshot(),
    }


@api_router.get("/api/automation")
def get_automation(db: Session = Depends(get_db)):
    return _automation_state(db)


@api_router.get("/api/autotrade")
def autotrade_state():
    return {
        "auto_trade": settings.auto_trade,
        "min_win_rate": settings.min_win_rate,
        "min_confidence": settings.min_confidence,
        "deadline_days": settings.deadline_days,
    }


@api_router.post("/api/autotrade", dependencies=[Depends(require_api_key)])
def set_autotrade(body: AutoTradeBody, db: Session = Depends(get_db)):
    """Toggle auto-trade, persisted via runtime.KEY_AUTO_TRADE so it survives a restart.

    Before this, the toggle was in-process only: any restart while full_auto was persisted
    ON silently re-armed auto-trade with no message (runtime.sync_from_db's cascade). An
    explicit False here now outranks that cascade — see the comment in sync_from_db.
    """
    runtime.set_autotrade(db, body.enabled)
    return autotrade_state()


@api_router.get("/api/full-auto")
def get_full_auto(db: Session = Depends(get_db)):
    """Current full-auto master-switch + scheduler state."""
    return {**runtime.state(db), "scheduler_running": scheduler.is_running()}


@api_router.post("/api/full-auto", dependencies=[Depends(require_api_key)])
async def set_full_auto(body: FullAutoBody, db: Session = Depends(get_db)):
    """Enable or disable the full-auto master switch (persisted across restarts)."""
    if body.enabled:
        runtime.full_auto_on(db)
        scheduler.start()
    else:
        runtime.full_auto_off(db)
        scheduler.stop()
    return {**runtime.state(db), "scheduler_running": scheduler.is_running()}


class LiveTradingBody(BaseModel):
    enabled: bool
    confirm: str | None = None


_LIVE_CONFIRM_PHRASE = "LIVE-TRADING"


@api_router.get("/api/live-trading")
def get_live_trading(db: Session = Depends(get_db)):
    """Current go-live state: master flag, whether exchange keys are present, breaker."""
    return {
        "live_trading": settings.live_trading,
        "live_use_testnet": settings.live_use_testnet,
        "live_keys": execution.live_key_present(),
        "exchange": settings.live_exchange,
        # Display-only field (never posted back) — show the EFFECT enforced by orders.py, not
        # the raw setting.
        "max_notional": capital_scale.live_order_notional_cap_usd(db).value,
        "frozen": runtime.is_frozen(db),
        "confirm_phrase": _LIVE_CONFIRM_PHRASE,
    }


@api_router.post("/api/live-trading", dependencies=[Depends(require_api_key)])
def set_live_trading(body: LiveTradingBody, db: Session = Depends(get_db)):
    """Flip the real-money master switch.

    Enabling requires auth enforcement (REQUIRE_AUTH=true) AND a typed confirmation phrase
    AND configured exchange keys AND an armed circuit breaker (a tripped breaker blocks going
    live). Disabling is always allowed and immediate.
    """
    if body.enabled:
        # With auth off `require_api_key` is a no-op, so anyone who can reach the dashboard
        # could arm real money. Checked first: no point revealing the other conditions.
        if not settings.require_auth:
            raise HTTPException(
                status_code=409,
                detail="Bật tiền thật đòi REQUIRE_AUTH=true và một API_KEY mạnh — "
                "bật auth trước, rồi mới bật live.",
            )
        if (body.confirm or "").strip() != _LIVE_CONFIRM_PHRASE:
            raise HTTPException(
                status_code=400,
                detail=f"Type '{_LIVE_CONFIRM_PHRASE}' to confirm real-money trading",
            )
        if not execution.live_key_present():
            raise HTTPException(
                status_code=400, detail="Exchange API key/secret not configured — cannot go live"
            )
        if runtime.is_frozen(db):
            raise HTTPException(
                status_code=409, detail="Circuit-breaker frozen — resolve it before going live"
            )
    runtime.set_live_trading(db, body.enabled)
    return get_live_trading(db)


class CloseBody(BaseModel):
    symbol: str


@api_router.post("/api/positions/close", dependencies=[Depends(require_api_key)])
def close_position(body: CloseBody, db: Session = Depends(get_db)):
    """User override: stop any active KSS session for the coin, then market-sell the whole
    held position (last-resort manual exit)."""
    from app.models import SESSION_ACTIVE, KssSession, Position

    for s in db.query(KssSession).filter(
        KssSession.symbol == body.symbol, KssSession.status == SESSION_ACTIVE
    ).all():
        try:
            kss_service.stop_session(db, s.id, reason="user close-all")
        except ValueError:
            pass
    p = db.query(Position).filter(Position.symbol == body.symbol).one_or_none()
    if p is None or p.quantity <= 0:
        return {"closed": False, "reason": "no position"}
    order, _ = orders.queue_order(db, symbol=body.symbol, side="SELL", quantity=p.quantity,
                                  price=0.0, order_type="MARKET", source="manual",
                                  source_ref="manual:close", note="user close-all")
    fill = orders.approve_order(db, order.id, reviewer="dashboard")
    return {"closed": True, "realized": fill.realized_pnl, "qty": fill.quantity}


class KssSettingsBody(BaseModel):
    scan_distance_pct: float | None = Field(None, gt=0, le=50)
    scan_tp_pct: float | None = Field(None, gt=0, le=100)
    scan_max_waves: int | None = Field(None, ge=1, le=50)
    scan_fund: float | None = Field(None, gt=0)
    sl_pct: float | None = Field(None, ge=0, le=100)
    trailing_pct: float | None = Field(None, ge=0, le=100)
    deadline_days: int | None = Field(None, ge=1, le=365)
    deadline_max_closes_per_day: int | None = Field(None, ge=0, le=500)
    stop_cooldown_min: float | None = Field(None, ge=0, le=43200)
    deadline_cooldown_min: float | None = Field(None, ge=0, le=43200)
    max_concurrent_sessions: int | None = Field(None, ge=1, le=500)  # raised for wide-scale paper tests (~universe size)
    session_cover_rungs: float | None = Field(None, ge=0, le=50)
    session_cover_measured: bool | None = None
    kss_ladder_reserve_slack_pct: float | None = Field(None, ge=0, le=10)
    kss_partial_last_rung_enabled: bool | None = None
    kss_partial_rung_min_pct: float | None = Field(None, ge=0, le=100)
    max_sessions_per_symbol: int | None = Field(None, ge=0, le=20)
    max_deployed_pct: float | None = Field(None, gt=0, le=100)
    equity_backup_pct: float | None = Field(None, ge=0, le=90)
    ladder_coverage_pct: float | None = Field(None, gt=0, le=100)  # % of each ladder pre-booked
    deep_ladder_lock_rungs: int | None = Field(None, ge=0)  # rungs that lock the whole reserve
    cash_floor_usd: float | None = Field(None, ge=0)  # hard cash floor (0 = never negative)
    loss_streak_block_k: int | None = Field(None, ge=1, le=20)
    loss_streak_window_days: int | None = Field(None, ge=1, le=365)
    loss_reentry_enabled: bool | None = None
    loss_reentry_weeks_1: int | None = Field(None, ge=1, le=520)
    loss_reentry_weeks_2: int | None = Field(None, ge=1, le=520)
    loss_reentry_blacklist_after: int | None = Field(None, ge=1, le=50)
    loss_reentry_pardon: str | None = None
    max_session_deploy_usd: float | None = Field(None, ge=0)
    min_expectancy_pct: float | None = Field(None, ge=-100, le=100)
    min_win_rate: float | None = Field(None, ge=0, le=100)
    min_confidence: float | None = Field(None, ge=0, le=100)  # S4: consensus threshold
    min_trials: int | None = Field(None, ge=1, le=200)  # thin-sample guard
    block_downtrend_adx: float | None = Field(None, ge=0, le=100)  # entry-timing veto (0=off)
    tp_fee_coverage: float | None = Field(None, ge=0, le=10)  # TP adds this × round-trip fee
    grok_scanner_fail_mode: str | None = Field(None, pattern=r"^(open|closed)$")  # S5
    grok_scanner_batch_max: int | None = Field(None, ge=1, le=300)  # Grok reviews up to N/scan
    grok_live_search: bool | None = None  # Grok scan gate uses xAI Live Search (web+X+news)
    grok_scanner_shadow: bool | None = None  # record Grok's verdict without acting on it
    grok_search_max_results: int | None = Field(None, ge=1, le=30)
    scan_max_symbols: int | None = Field(None, ge=1, le=500)
    max_new_sessions_per_scan: int | None = Field(None, ge=0, le=100)  # cap NEW opens/scan (0=off)
    min_quote_volume: float | None = Field(None, ge=0)
    intraday_max_bars: int | None = Field(None, ge=0, le=200_000)  # 0 = no cap (1.7)
    autotune_enabled: bool | None = None  # self-correct contradictory gates
    autotune_levels_enabled: bool | None = None  # stage 2: per-coin ATR levels
    autotune_learn_enabled: bool | None = None  # stage 3: learn from outcomes
    autotune_learn_interval_hours: float | None = Field(None, gt=0, le=168)
    autotune_tp_atr_mult: float | None = Field(None, gt=0, le=5)
    autotune_dca_atr_mult: float | None = Field(None, gt=0, le=5)
    kss_first_wave_usd: float | None = Field(None, ge=0)
    # Capital scaling (Phase 1, app/capital_scale.py) — resolve-at-read-time percentages.
    # Wired into the registry now; nothing calls the resolution helpers yet (Phase 2).
    capital_scale_enabled: bool | None = None
    capital_scale_deadband_pct: float | None = Field(None, ge=0, le=100)
    first_wave_pct: float | None = Field(None, ge=0)
    first_wave_max_usd: float | None = Field(None, ge=0)
    cash_floor_pct: float | None = Field(None, ge=0)
    max_session_deploy_pct: float | None = Field(None, ge=0)
    live_max_order_notional_pct: float | None = Field(None, ge=0)
    autoapprove_max_notional_pct: float | None = Field(None, ge=0)
    min_fundable_ladders: int | None = Field(None, ge=0)
    crash_alert_enabled: bool | None = None
    crash_alert_drop_pct: float | None = Field(None, ge=0, le=100)
    crash_alert_breadth_pct: float | None = Field(None, ge=0, le=100)
    crash_alert_min_symbols: int | None = Field(None, ge=1)
    crash_alert_cooldown_min: float | None = Field(None, ge=0)
    entry_momentum_gate: bool | None = None  # veto open when ST down & MACDh<0
    entry_rsi_max: float | None = Field(None, ge=0, le=100)  # skip open when daily RSI >= this (0=off)
    max_avg_mae_pct: float | None = Field(None, ge=0, le=100)  # absolute avg_mae drawdown gate (0=off)
    # Dynamic trailing TP/SL (docs/kss-dynamic-tp-plan.md)
    kss_dynamic_tp_enabled: bool | None = None
    kss_tp_step_per_rung_pct: float | None = Field(None, ge=0, le=10)
    kss_tp_gap_pct: float | None = Field(None, ge=0, le=100)
    kss_exit_fee_mult: float | None = Field(None, ge=1, le=20)
    kss_trail_atr_mult: float | None = Field(None, ge=0, le=10)
    kss_trail_min_pct: float | None = Field(None, ge=0, le=50)
    kss_trail_arm_pct: float | None = Field(None, ge=0, le=100)
    kss_trail_arm_tp_frac: float | None = Field(None, ge=0, le=1)
    kss_trail_lock_pct: float | None = Field(None, ge=0, le=100)
    kss_exit_check_sec: int | None = Field(None, ge=5, le=3600)
    kss_fast_exit_sec: float | None = Field(None, ge=0, le=3600)
    kss_reconcile_interval_sec: int | None = Field(None, ge=0, le=3600)
    kss_crash_drop_pct: float | None = Field(None, ge=0, le=100)
    kss_live_stop_orders: bool | None = None
    kss_stop_ratchet_step_pct: float | None = Field(None, ge=0.05, le=10)
    kss_stop_limit_slip_pct: float | None = Field(None, ge=0.0, le=5)
    kss_stop_max_replaces: int | None = Field(None, ge=0, le=500)
    kss_trail_after_tp_pct: float | None = Field(None, ge=0, le=20)
    # Entry-evaluation v2 (docs/regime-mae-plan.md)
    rel_strength_enabled: bool | None = None
    rel_strength_lookback_bars: int | None = Field(None, ge=1, le=90)
    rel_strength_margin_pct: float | None = Field(None, ge=0, le=50)
    regime_ramp_enabled: bool | None = None
    mae_quartile_gate_enabled: bool | None = None
    # Pyramid-UP regime router (docs/pyramid-up-plan.md)
    strategy_router_enabled: bool | None = None
    pyramid_up_min_rel_strength: float | None = Field(None, ge=-100, le=100)
    pyramid_up_min_adx: float | None = Field(None, ge=0, le=100)
    pyramid_up_step_pct: float | None = Field(None, gt=0, le=50)
    pyramid_up_size_ratio: float | None = Field(None, gt=0, lt=1)
    pyramid_up_max_adds: int | None = Field(None, ge=0, le=3)
    pyramid_up_lock_pct: float | None = Field(None, ge=0, le=100)
    # Live-readiness knobs (1.9) — LIVE only, inert on paper.
    maker_orders: bool | None = None
    paper_fill_touch_1m: bool | None = None
    paper_fill_needs_trade_through: bool | None = None
    paper_ws_prices: bool | None = None
    maker_fee_pct: float | None = Field(None, ge=0, le=1)
    order_fill_timeout_sec: int | None = Field(None, ge=0)
    live_use_testnet: bool | None = None
    # 2026-09-03 hang hardening: socket timeout (seconds) for every ccxt client.
    exchange_timeout_sec: float | None = Field(None, ge=1.0, le=120.0)
    simulated_fee_pct: float | None = Field(None, ge=0.0, le=1.0)
    fee_safety_margin_pct: float | None = Field(None, ge=0.0, le=1.0)
    # Phase 0 capital anchor (docs/capital-scaling-2026-08-23.md §2.1) — LIVE + opt-in only.
    use_exchange_balance: bool | None = None
    # OPUS god-mode scaffolding (docs/opus-godmode-plan.md §3) — wiring deferred to later phases.
    opus_copy_mode: bool | None = None
    opus_solo_open: bool | None = None
    opus_solo_min_consensus: float | None = Field(None, ge=0, le=100)
    opus_lessons_max: int | None = Field(None, ge=0, le=50)
    opus_history_n: int | None = Field(None, ge=0, le=200)
    # P4 hardening: outbound heartbeat (dead-man's switch), repeated-placement-failure alert,
    # and the min_net_edge micro-trade gate (now autotune-covered like min_expectancy_pct).
    heartbeat_url: str | None = None
    placement_alert_after: int | None = Field(None, ge=1)
    min_net_edge: float | None = Field(None, ge=0, le=10)
    # 2026-09-22 split-brain outage: scheduler singleton lock fail-fast + health truthfulness.
    scheduler_lock_fail_fast: bool | None = None
    health_boot_grace_sec: float | None = Field(None, ge=0, le=3600)
    scheduler_not_running_grace_sec: float | None = Field(None, ge=0, le=3600)
    outage_notice_min: float | None = Field(None, ge=0, le=1440)
    # Circuit-breaker: spare the ladder + the cash-starved-rung alert (app/orders.py).
    breaker_blocks_ladder_rungs: bool | None = None
    breaker_rearm_hysteresis_pct: float | None = Field(None, ge=0, le=50)
    max_drawdown_pct: float | None = Field(None, gt=0, le=100)
    daily_loss_hard_pct: float | None = Field(None, gt=0, le=100)
    max_consecutive_losses: int | None = Field(None, ge=1, le=50)
    breaker_cooldown_min: int | None = Field(None, ge=0, le=1440)
    rung_starved_alert_min: float | None = Field(None, ge=1)
    # Entry-only asset guard (app/data/asset_guard.py) — delisting/high-risk/non-crypto bases.
    asset_guard_enabled: bool | None = None
    asset_guard_block_monitoring: bool | None = None
    asset_guard_block_stock_tokens: bool | None = None
    asset_guard_block_commodities: bool | None = None
    asset_guard_block_wrapped: bool | None = None
    asset_guard_block_halted: bool | None = None
    asset_guard_denylist: str | None = None
    asset_guard_refresh_min: int | None = Field(None, ge=1, le=1440)
    asset_guard_max_stale_h: float | None = Field(None, ge=1, le=720)
    # Runner-shadow (app/kss/runner_shadow.py) — SHADOW, compute-only measurement only.
    runner_shadow_enabled: bool | None = None
    runner_shadow_slip_pct: float | None = Field(None, ge=0, le=5)


@api_router.get("/api/kss-settings")
def get_kss_settings(db: Session = Depends(get_db)):
    return runtime.kss_settings(db)


@api_router.post("/api/kss-settings", dependencies=[Depends(require_api_key)])
def set_kss_settings(body: KssSettingsBody, db: Session = Depends(get_db)):
    """Update the master KSS knobs (applied to NEW sessions). Persisted across restarts."""
    values = body.model_dump(exclude_none=True)
    # Field guard: a malformed/oversized asset_guard_denylist used to be silently dropped by
    # runtime.set_kss_settings (the same "reject silently" path as an invalid enum) — that left
    # the caller believing their edit took effect when it did not. Reject it loudly instead,
    # like every other rejected edit on this endpoint.
    if "asset_guard_denylist" in values:
        from app.data.asset_guard import is_valid_denylist

        if not is_valid_denylist(values["asset_guard_denylist"]):
            raise HTTPException(
                status_code=400,
                detail=(
                    "asset_guard_denylist không hợp lệ: mỗi mã cách nhau bằng dấu phẩy, khớp "
                    "^[A-Z0-9]{2,20}$ (không dấu, không ký tự đặc biệt), tối đa 200 mã."
                ),
            )
    # SSRF guard: the scheduler GETs heartbeat_url every cycle, and this endpoint is open when
    # auth is off (paper) — only a public https endpoint may be stored. Empty = off, always OK.
    if values.get("heartbeat_url"):
        from app.security import outbound_url_problem

        problem = outbound_url_problem(values["heartbeat_url"], resolve=False)
        if problem:
            raise HTTPException(
                status_code=400,
                detail=(f"heartbeat_url bị từ chối: {problem}. Chỉ nhận https:// tới máy chủ "
                        "công khai (không localhost, không IP nội bộ/LAN)."),
            )
    # Cross-field guard: the breaker re-arms only when drawdown <= max_drawdown_pct − margin AND
    # daily loss <= daily_loss_hard_pct − margin (circuit.evaluate). A margin >= either limit puts
    # that floor at or below 0 and a frozen breaker never re-arms by itself. Judged on the
    # EFFECTIVE triple, and only when the request touches it (like the expectancy guard below).
    _breaker_keys = ("breaker_rearm_hysteresis_pct", "max_drawdown_pct", "daily_loss_hard_pct")
    if any(k in values for k in _breaker_keys):
        h = values.get("breaker_rearm_hysteresis_pct", settings.breaker_rearm_hysteresis_pct)
        dd = values.get("max_drawdown_pct", settings.max_drawdown_pct)
        daily = values.get("daily_loss_hard_pct", settings.daily_loss_hard_pct)
        if h > 0 and h >= min(dd, daily):
            raise HTTPException(
                status_code=400,
                detail=(f"breaker_rearm_hysteresis_pct ({h:g}) phải nhỏ hơn cả max_drawdown_pct "
                        f"({dd:g}) và daily_loss_hard_pct ({daily:g}) — nếu không, cầu dao đã "
                        "đóng băng sẽ không bao giờ tự mở lại."),
            )
    # Cross-field guard: expectancy can never exceed tp − round-trip cost, so a gate above that
    # ceiling skips the whole universe forever with no error (the 2026-07-16 12h silent halt —
    # min_expectancy 3.0 vs a 2.70 ceiling after tp went 4.0→3.0). Check the EFFECTIVE pair, since
    # either knob can arrive alone and strand the other. Only requests that TOUCH the pair are
    # judged: an already-deadlocked config must not block edits to unrelated knobs (the scanner
    # alarm covers a deadlock that is already persisted).
    tp = values.get("scan_tp_pct", settings.scan_tp_pct)
    min_e = values.get("min_expectancy_pct", settings.min_expectancy_pct)
    touches_gate = "scan_tp_pct" in values or "min_expectancy_pct" in values
    if touches_gate and costengine.expectancy_gate_unsatisfiable(min_e, tp):
        raise HTTPException(
            status_code=400,
            detail=(f"Cấu hình tự mâu thuẫn: min_expectancy_pct {min_e:.2f}% vượt trần kỳ vọng "
                    f"{costengine.expectancy_ceiling_pct(tp):.2f}% (= scan_tp {tp:.2f}% − chi phí "
                    f"vòng {costengine.round_trip_cost_pct():.2f}%) → không coin nào qua được cửa, "
                    f"scanner sẽ skip 100% universe. Hạ min_expectancy_pct hoặc nâng scan_tp_pct."),
        )
    # Cross-field guard: if EVERY session filled its ladder, could the book pay for it?
    # This is a STATIC pre-flight, checked before a bad config is even saved — the runtime gate
    # (`scanner._can_open` + `_session_lock`, Fix A2 2026-09-21) only converges to the same
    # `max_concurrent_sessions × ladder × ladder_coverage_pct` ceiling gradually, as sessions
    # actually open and their coverage-pct pre-booking accumulates; it does not refuse a
    # doomed CONFIGURATION up front. Judge only requests that TOUCH the inputs — as with the
    # expectancy gate above, an already-bad config must not freeze every unrelated edit.
    #
    # Fix A3: the ladder must be priced at the wave a NEW session would ACTUALLY open with.
    # `ladder_cost_for`'s docstring calls this out explicitly — a settings endpoint judges the
    # size being ASKED for, so when the request touches capital-scale inputs
    # (`capital_scale_enabled` / `first_wave_pct` / `first_wave_max_usd`), the effective wave is
    # capital_scale's own pure `resolve()` applied to those EFFECTIVE (request-or-current)
    # values — never `capital_scale.first_wave_usd(db)` itself, which reads the LIVE settings
    # and would ignore the very edit being validated. `risk.account_equity` (not the anchored,
    # deadbanded equity) on purpose: this handler must stay side-effect-free on every POST, and
    # `anchored_equity` can write a new anchor to `runtime_config`.
    #
    # SETTINGS LOCKOUT (2026-09-21 follow-up). An already-over-budget book (any live config can
    # end up there — equity dropped, a knob was pushed too far before this guard existed) must
    # still be EDITABLE in the risk-reducing direction, or the operator is locked out of the one
    # panel that could fix it. So this only refuses an edit that makes the worst case WORSE: the
    # post-edit exposure must be both over budget AND strictly greater than the PRE-edit exposure
    # (today's live settings, run through the exact same math). An edit that keeps or lowers the
    # worst case always passes, even on a book that is already over budget.
    from app import audit, risk  # lazy: avoid import cycles at load
    _budget_fields = ("kss_first_wave_usd", "max_concurrent_sessions", "scan_distance_pct",
                      "scan_max_waves", "equity_backup_pct", "ladder_coverage_pct",
                      "capital_scale_enabled", "first_wave_pct", "first_wave_max_usd")
    if any(f in values for f in _budget_fields):
        eff = {f: values.get(f, getattr(settings, f)) for f in _budget_fields}
        pre = {f: getattr(settings, f) for f in _budget_fields}
        equity = risk.account_equity(db)

        def _worst_case(cfg: dict) -> tuple[float, float, bool, float, float]:
            """(first_wave, ladder_cost, over, worst_usd, budget_usd) for one config."""
            scaled = capital_scale.resolve(
                absolute=cfg["kss_first_wave_usd"], pct=cfg["first_wave_pct"],
                equity=equity, floor=settings.scan_min_notional,
                enabled=cfg["capital_scale_enabled"],
            )
            wave = scaled.value
            if scaled.enabled and cfg["first_wave_max_usd"] > 0:
                wave = min(wave, max(cfg["first_wave_max_usd"], settings.scan_min_notional))
            ladder = kss_service.ladder_cost_for(
                wave, cfg["scan_distance_pct"], cfg["scan_max_waves"])
            over, worst, budget = capital.ladder_budget_exceeded(
                max_concurrent=cfg["max_concurrent_sessions"], ladder_cost=ladder,
                equity=equity, backup_pct=cfg["equity_backup_pct"],
                coverage_pct=cfg["ladder_coverage_pct"])
            return wave, ladder, over, worst, budget

        _pre_wave, _pre_ladder, pre_over, pre_worst, _pre_budget = _worst_case(pre)
        first_wave, ladder, over, worst, budget = _worst_case(eff)
        audit.log(db, "capital", "budget_gate_checked", entity="kss_settings",
                  pre_worst=round(pre_worst, 2), post_worst=round(worst, 2),
                  pre_over=pre_over, post_over=over, budget=round(budget, 2))
        if over and worst > pre_worst + 1e-6:
            raise HTTPException(
                status_code=400,
                detail=(f"Vượt ngân sách nếu MỌI phiên lấp đầy thang, VÀ mức rủi ro TĂNG so với "
                        f"cấu hình hiện tại (đặt trước {eff['ladder_coverage_pct']:.0f}%/thang, "
                        f"first wave ${first_wave:,.2f}): "
                        f"{eff['max_concurrent_sessions']} suất × ${ladder:,.0f}/thang = "
                        f"${worst:,.0f} > ngân sách ${budget:,.0f} "
                        f"(equity × {100 - eff['equity_backup_pct']:.0f}%), tăng từ "
                        f"${pre_worst:,.0f} hiện tại. Một chỉnh sửa GIỮ hoặc GIẢM rủi ro luôn "
                        f"được chấp nhận, kể cả trên một cấu hình đã vượt ngân sách. Cổng runtime "
                        f"của scanner (_can_open/_session_lock) chỉ tiến dần tới số này khi các "
                        f"phiên thật sự mở, nên nó không tự chặn một cấu hình đã vượt ngân sách "
                        f"ngay từ đầu. Hạ kss_first_wave_usd/first_wave_pct hoặc "
                        f"max_concurrent_sessions, hoặc giảm equity_backup_pct."),
            )
    return runtime.set_kss_settings(db, values)


class ConsensusWeightsBody(BaseModel):
    """S4: runtime-editable consensus agent weights. backtest is always 0."""
    trend: float | None = Field(None, ge=0, le=1)
    dip: float | None = Field(None, ge=0, le=1)
    volatility: float | None = Field(None, ge=0, le=1)
    liquidity: float | None = Field(None, ge=0, le=1)
    ml: float | None = Field(None, ge=0, le=1)


@api_router.get("/api/consensus-weights")
def get_consensus_weights(db: Session = Depends(get_db)):
    """Return the active consensus agent weights (backtest always 0)."""
    return runtime.get_consensus_weights(db)


@api_router.post("/api/consensus-weights", dependencies=[Depends(require_api_key)])
def set_consensus_weights_route(body: ConsensusWeightsBody, db: Session = Depends(get_db)):
    """Update consensus agent weights. Persisted across restarts. backtest forced to 0."""
    return runtime.set_consensus_weights(db, body.model_dump(exclude_none=True))


class OpusBody(BaseModel):
    enabled: bool


@api_router.get("/api/opus")
def get_opus(db: Session = Depends(get_db)):
    """OPUS orchestrator mode state: switch, capital envelope, spend, KPI."""
    return opus_service.state(db)


@api_router.post("/api/opus", dependencies=[Depends(require_api_key)])
async def set_opus(body: OpusBody, db: Session = Depends(get_db)):
    """Enable/disable OPUS mode (persisted) and start/stop its independent decision loop.

    Must be async: the loop uses asyncio.create_task, which needs the running event loop.
    """
    from app.orchestrator import loop as opus_loop

    if body.enabled:
        runtime.opus_mode_on(db)
        opus_loop.start()
    else:
        runtime.opus_mode_off(db)
        opus_loop.stop()
    return {**opus_service.state(db), "loop_running": opus_loop.is_running()}


@api_router.post("/api/grok", dependencies=[Depends(require_api_key)])
def set_grok(body: OpusBody, db: Session = Depends(get_db)):
    """Toggle the Grok co-pilot (consensus with OPUS). Needs xai_api_key to be active."""
    runtime.grok_set(db, body.enabled)
    return opus_service.state(db)


@api_router.post("/api/grok-scanner", dependencies=[Depends(require_api_key)])
def set_grok_scanner(body: OpusBody, db: Session = Depends(get_db)):
    """Toggle the Grok scanner gate (endorse/veto over qualified candidates). Independent of
    OPUS mode; needs xai_api_key to actually run."""
    runtime.grok_scanner_set(db, body.enabled)
    return runtime.state(db)


class TaSourceBody(BaseModel):
    source: str  # "lib" (Tier 2 pandas-ta) | "external" (Tier 3 taapi.io)
    enabled: bool


@api_router.post("/api/ta-source", dependencies=[Depends(require_api_key)])
def set_ta_source(body: TaSourceBody, db: Session = Depends(get_db)):
    """Toggle an optional TA overlay that enriches the Grok gate. Tier 1 indicators are always
    on, so this only adds/removes the pandas-ta (lib) or external (taapi.io) overlay."""
    if body.source == "lib":
        runtime.ta_source_set(db, lib=body.enabled)
    elif body.source == "external":
        runtime.ta_source_set(db, external=body.enabled)
    return runtime.state(db)


@api_router.post("/api/opus/shadow", dependencies=[Depends(require_api_key)])
def set_opus_shadow(body: OpusBody, db: Session = Depends(get_db)):
    """Toggle OPUS shadow mode (True = log intents only; False = execute on paper)."""
    runtime.opus_shadow_set(db, body.enabled)
    return opus_service.state(db)


@api_router.get("/api/opus/metrics")
def opus_metrics(hours: int = 48, db: Session = Depends(get_db)):
    """Hourly OPUS net-profit series + the current KPI/cost state (drives the chart)."""
    from app.orchestrator import ledger as opus_ledger

    rows = opus_ledger.metrics_series(db, hours=hours)
    return {
        **opus_service.state(db),
        "target_per_hour": opus_ledger.target_per_hour(),
        "series": [
            {
                "hour": r.hour_ts.isoformat(),
                "net_pnl": r.net_pnl,
                "gross_pnl": r.gross_pnl,
                "opus_cost_billed": r.opus_cost_billed,
                "net_pct": r.net_pct,
                "trades": r.trades,
                "win_trades": r.win_trades,
            }
            for r in rows
        ],
    }


@api_router.get("/api/breaker")
def get_breaker(db: Session = Depends(get_db)):
    """Circuit-breaker status with live metrics and configured thresholds."""
    return {
        **runtime.state(db),
        **circuit.metrics(db),
        # Where a frozen breaker will let go (cooldown permitting): the freeze limit minus the
        # margin. Shown so "drawdown is under the limit but still frozen" has a visible reason.
        "breaker_rearm_hysteresis_pct": settings.breaker_rearm_hysteresis_pct,
        "rearm_floor_pct": settings.max_drawdown_pct - settings.breaker_rearm_hysteresis_pct,
        "thresholds": {
            "max_drawdown_pct": settings.max_drawdown_pct,
            "daily_loss_hard_pct": settings.daily_loss_hard_pct,
            "max_consecutive_losses": settings.max_consecutive_losses,
            "loss_cluster_sec": settings.breaker_loss_cluster_sec,
            # Which of the two reported counters actually decides. Both are always in the
            # payload above; naming the deciding one here is the difference between
            # reporting a SETTING and reporting its EFFECT.
            "streak_rule": "legacy" if settings.breaker_streak_shadow else "grouped",
        },
    }


@api_router.post("/api/breaker/reset", dependencies=[Depends(require_api_key)])
def reset_breaker(db: Session = Depends(get_db)):
    """Manually unfreeze the circuit-breaker (bypasses cooldown)."""
    return circuit.reset(db)


@api_router.get("/api/scheduler")
def scheduler_state():
    return {"enabled": scheduler.is_running(), "interval_min": settings.scan_interval_min}


@api_router.post("/api/scheduler", dependencies=[Depends(require_api_key)])
async def set_scheduler(body: SchedulerBody, db: Session = Depends(get_db)):
    """Start/stop the background scan+manage loop for this process (runs on the event loop).

    2026-09-23 cross-check: this is the ONE control that can stop the scheduler while leaving
    full_auto on (the dashboard's standalone Scheduler toggle, independent of Full-auto) — so an
    explicit stop here must persist the operator-stopped override (app.scheduler.should_run()),
    or /health keeps reporting "should be running" from full_auto alone and an external
    watchdog restarts the app, undoing this exact click. An explicit start clears it again.
    """
    if body.interval_min:
        settings.scan_interval_min = body.interval_min
    if body.enabled:
        runtime.set_scheduler_operator_stopped(db, False)
        scheduler.start()
    else:
        scheduler.stop()
        runtime.set_scheduler_operator_stopped(db, True)
    return scheduler_state()


# --- Telegram endpoints -------------------------------------------------


class TelegramBody(BaseModel):
    enabled: bool


def _telegram_state() -> dict:
    return {
        "enabled": settings.telegram_enabled,
        "running": notify.is_running(),
        "configured": notify.enabled(),
    }


@api_router.get("/api/telegram")
def get_telegram():
    return _telegram_state()


@api_router.post("/api/telegram", dependencies=[Depends(require_api_key)])
def set_telegram(body: TelegramBody):
    settings.telegram_enabled = body.enabled
    if body.enabled:
        notify.start()
    else:
        notify.stop()
    return _telegram_state()


@api_router.post("/api/telegram/test", dependencies=[Depends(require_api_key)])
def test_telegram():
    return {"sent": notify.send("FINDMY-FM test alert")}


class InternalCmdBody(BaseModel):
    text: str


@api_router.post("/internal/telegram/command")
def internal_telegram_command(body: InternalCmdBody, x_fm_internal: str = Header(default="")):
    """Run a Telegram command on behalf of a sibling instance (cross-instance routing).

    The app binds to 127.0.0.1, so this is localhost-only; on top of that the caller must
    present X-FM-Internal == sha256(bot token). Both instances share one bot token, so this
    proves the caller is a sibling. A blank token leaves the endpoint closed (signature == '').
    """
    expected = notify._internal_signature()
    if not expected or not hmac.compare_digest(x_fm_internal, expected):
        raise HTTPException(status_code=403, detail="forbidden")
    return {"reply": notify.handle_command(body.text)}


# --- Discord endpoints --------------------------------------------------


class DiscordBody(BaseModel):
    enabled: bool


def _discord_state() -> dict:
    return {
        "enabled": settings.discord_enabled,
        "running": notify_discord.is_running(),  # command gateway alive
        "webhook": notify_discord.webhook_enabled(),  # push configured
        "commands": notify_discord.command_enabled(),  # 2-way configured
    }


@api_router.get("/api/discord")
def get_discord():
    return _discord_state()


@api_router.post("/api/discord", dependencies=[Depends(require_api_key)])
def set_discord(body: DiscordBody):
    settings.discord_enabled = body.enabled
    if body.enabled:
        notify_discord.start()  # no-op unless a bot token + channel id are set
    else:
        notify_discord.stop()
    return _discord_state()


@api_router.post("/api/discord/test", dependencies=[Depends(require_api_key)])
def test_discord():
    return {"sent": notify_discord.send("FINDMY-FM test alert")}


# --- Cost endpoints (trade fee + withdrawal + VAT + AI) -----------------


class WithdrawalBody(BaseModel):
    amount: float = Field(..., gt=0, description="Withdrawn amount in USD.")
    note: str | None = Field(None, max_length=200)


@api_router.post("/api/withdrawals", dependencies=[Depends(require_api_key)])
def create_withdrawal(body: WithdrawalBody, db: Session = Depends(get_db)):
    try:
        w = costs.record_withdrawal(db, body.amount, note=body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"withdrawal": w.to_dict()}


@api_router.get("/api/withdrawals")
def list_withdrawals(limit: int = 50, db: Session = Depends(get_db)):
    return {"rows": [w.to_dict() for w in costs.list_withdrawals(db, limit=limit)]}


# --- Deposit endpoints (fresh capital top-ups; app/deposits.py) ---------


class DepositBody(BaseModel):
    amount: float = Field(..., gt=0, le=10_000_000, description="Deposited amount in USD.")
    note: str | None = Field(None, max_length=200)


@api_router.post("/api/deposits", dependencies=[Depends(require_api_key)])
def create_deposit(body: DepositBody, db: Session = Depends(get_db)):
    try:
        d = deposits.record_deposit(db, body.amount, note=body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"deposit": d.to_dict()}


@api_router.get("/api/deposits")
def list_deposits(limit: int = 50, db: Session = Depends(get_db)):
    return {"rows": [d.to_dict() for d in deposits.list_deposits(db, limit=limit)]}


@api_router.get("/api/costs")
def get_costs(period: str = "month", buckets: int = 12, db: Session = Depends(get_db)):
    return costs.cost_summary(db, period=period, buckets=buckets)


@ui_router.get("/partials/costs", response_class=HTMLResponse)
def partial_costs(request: Request, period: str = "month", db: Session = Depends(get_db)):
    buckets = {"week": 12, "month": 12, "year": 5}.get(period, 12)
    summary = costs.cost_summary(db, period=period, buckets=buckets)
    recent = [w.to_dict() for w in costs.list_withdrawals(db, limit=10)]
    return templates.TemplateResponse(
        "partials/costs.html",
        {
            "request": request,
            "s": summary,
            "period": period,
            "withdrawals": recent,
            "fee_pct": settings.withdrawal_fee_pct + settings.withdrawal_fee_tolerance_pct,
            "vat_pct": settings.vat_pct,
            "ai_claude_est": settings.ai_monthly_claude_usd,
            "ai_grok_est": settings.ai_monthly_grok_usd,
        },
    )


# --- Savings (KAI) holdings — protected, never auto-sold ----------------


class SavingsBody(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=20)
    quantity: float = Field(..., gt=0)
    avg_cost: float = Field(..., ge=0, description="USD price/unit of this buy.")
    note: str | None = Field(None, max_length=200)
    mode: str = Field("add", pattern="^(add|set)$", description="add = accumulate; set = overwrite.")


@api_router.post("/api/savings", dependencies=[Depends(require_api_key)])
def create_savings(body: SavingsBody, db: Session = Depends(get_db)):
    try:
        fn = savings.set_holding if body.mode == "set" else savings.add_holding
        h = fn(db, body.symbol, body.quantity, body.avg_cost, note=body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"holding": h.to_dict()}


@api_router.delete("/api/savings/{symbol}", dependencies=[Depends(require_api_key)])
def delete_savings(symbol: str, db: Session = Depends(get_db)):
    return {"removed": savings.remove_holding(db, symbol)}


@api_router.get("/api/savings")
def get_savings(db: Session = Depends(get_db)):
    return savings.summary(db)


@ui_router.get("/partials/savings", response_class=HTMLResponse)
def partial_savings(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        "partials/savings.html", {"request": request, "s": savings.summary(db)}
    )


# --- Phase C: hyperopt + ML endpoints -----------------------------------


class EnableBody(BaseModel):
    enabled: bool


@api_router.get("/api/params")
def get_params(db: Session = Depends(get_db)):
    from app.models import PairParams

    rows = db.query(PairParams).order_by(PairParams.score.desc()).all()
    return [r.to_dict() for r in rows]


@api_router.post("/api/hyperopt", dependencies=[Depends(require_api_key)])
def set_hyperopt(body: EnableBody):
    settings.hyperopt_enabled = body.enabled
    return {"enabled": settings.hyperopt_enabled}


@api_router.post("/api/hyperopt/run", dependencies=[Depends(require_api_key)])
def run_hyperopt(db: Session = Depends(get_db)):
    tuned = [hyperopt.run_for(db, s) for s in settings.watchlist]
    return {"tuned": [t.to_dict() for t in tuned if t is not None]}


@api_router.get("/api/ml")
def get_ml(db: Session = Depends(get_db)):
    m = ml.load_latest(db)
    return {"enabled": settings.ml_enabled, "model": m.to_dict() if m else None}


@api_router.post("/api/ml", dependencies=[Depends(require_api_key)])
def set_ml(body: EnableBody):
    settings.ml_enabled = body.enabled
    return {"enabled": settings.ml_enabled}


@api_router.post("/api/ml/retrain", dependencies=[Depends(require_api_key)])
def retrain_ml(db: Session = Depends(get_db)):
    m = ml.train(db)
    return {"trained": m.to_dict() if m else None}


def _asset_version() -> str:
    """Cache-busting stamp for the hand-written assets, from their own mtimes.

    `StaticFiles` answers with a strong ETag, and a browser that already holds the file will
    happily keep serving it from cache across a server restart — measured here: after editing
    `app/static/app.js` and restarting, the page was still running the OLD script, and even a
    reload did not pick the new one up. Shipping a JS change and having operators keep the
    previous behaviour is exactly the silent-stale class this project has been bitten by
    before, so the URL changes whenever the file does. Two stat calls per page load; the
    partials are unaffected because they carry no asset tags.
    """
    stamp = 0
    for name in ("app.js", "style.css"):
        try:
            stamp = max(stamp, int((_TEMPLATES_DIR.parent / "static" / name).stat().st_mtime))
        except OSError:
            pass
    return str(stamp)


# --- dashboard (HTMX) ---------------------------------------------------


@ui_router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    # Mode badge so the paper (:8000) and live (:8001) dashboards are never confused. ``env`` is
    # the machine-readable half: it drives the page <title> and a body class, so real money looks
    # different at a glance from play money (a testnet dashboard used to be indistinguishable).
    if not settings.live_trading:
        mode = {"label": "PAPER", "cls": "full-auto-off", "env": "paper"}
    elif settings.live_use_testnet:
        mode = {"label": "LIVE · TESTNET", "cls": "guardian-on", "env": "testnet"}
    else:
        mode = {"label": "LIVE · REAL", "cls": "breaker-frozen", "env": "real"}
    return templates.TemplateResponse(
        "dashboard.html",
        {"request": request, "mode": mode, "asset_v": _asset_version(), "diagrams": diagrams.DIAGRAMS},
    )


@ui_router.get("/partials/summary", response_class=HTMLResponse)
def partial_summary(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        "partials/summary.html", {"request": request, "s": portfolio.summary_view(db)}
    )


@ui_router.get("/partials/scoreboard", response_class=HTMLResponse)
def partial_scoreboard(request: Request, db: Session = Depends(get_db)):
    s = scoreboard.build(db)
    return templates.TemplateResponse(
        "partials/scoreboard.html",
        {"request": request, "s": s,
         "total_frozen": scoreboard.fmt_duration(s["breaker"]["total_frozen_days"])},
    )


@ui_router.get("/partials/freeze-banner", response_class=HTMLResponse)
def partial_freeze_banner(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        "partials/freeze_banner.html", {"request": request, "b": scoreboard.breaker_view(db)}
    )


@ui_router.get("/partials/capital", response_class=HTMLResponse)
def partial_capital(request: Request, db: Session = Depends(get_db)):
    """Capital-utilisation panel: the equity split (backup/free/resting/deployed) plus
    a trailing-window realized-yield-per-locked-dollar-day figure, and the deposit ledger
    (base vốn / tổng nạp / vốn neo hiện tại) that feeds risk.capital_anchor."""
    return templates.TemplateResponse(
        "partials/capital.html",
        {
            "request": request,
            "c": portfolio.capital_view(db),
            "y": portfolio.capital_yield_view(db),
            "deposits": [d.to_dict() for d in deposits.list_deposits(db, limit=10)],
        },
    )


@ui_router.get("/partials/positions", response_class=HTMLResponse)
def partial_positions(
    request: Request,
    page: int = 1,
    sort: str = "",
    dir: str = "asc",
    dust: int = 0,
    db: Session = Depends(get_db),
):
    # Trading tab: page size 20, up to 10 pages.
    page = max(1, min(page, 10))
    offset = (page - 1) * 20
    # Sanitise the click-to-sort inputs before they reach the view / template.
    sort = sort if sort in portfolio.POSITION_SORT_KEYS else ""
    direction = "desc" if dir == "desc" else "asc"
    every_row = portfolio.positions_view(db, sort=sort or None, direction=direction)
    dust_count = sum(1 for r in every_row if r["is_dust"])
    show_dust = bool(dust) and dust_count > 0
    all_rows = every_row if show_dust else [r for r in every_row if not r["is_dust"]]
    rows = all_rows[offset: offset + 20]
    return templates.TemplateResponse(
        "partials/positions.html",
        {
            "request": request,
            "rows": rows,
            "dust_count": dust_count,
            "show_dust": show_dust,
            "page": page,
            "has_prev": page > 1,
            "has_next": len(all_rows) > offset + 20,
            "sort": sort,
            "dir": direction,
        },
    )


@ui_router.get("/partials/trades", response_class=HTMLResponse)
def partial_trades(
    request: Request, page: int = 1, side: str = "ALL", db: Session = Depends(get_db)
):
    page = max(1, min(page, 10))
    offset = (page - 1) * 20
    side = side.upper() if side.upper() in ("BUY", "SELL") else "ALL"
    rows = portfolio.trades_view(
        db, limit=20, offset=offset, side=None if side == "ALL" else side
    )
    return templates.TemplateResponse(
        "partials/trades.html",
        {
            "request": request,
            "rows": rows,
            "page": page,
            "side": side,
            "has_prev": page > 1,
            "has_next": len(rows) == 20,
        },
    )


@ui_router.get("/partials/pending", response_class=HTMLResponse)
def partial_pending(request: Request, page: int = 1, db: Session = Depends(get_db)):
    page = max(1, min(page, 10))
    offset = (page - 1) * 20
    pend = orders.list_pending(db, limit=20, offset=offset)
    prices = portfolio.get_current_prices(list({o.symbol for o in pend})) if pend else {}
    # Resolved once per request, not once per row — the same effective ceiling
    # orders.auto_approve_by_policy would apply to every row below.
    autoapprove_cap = capital_scale.autoapprove_notional_cap_usd(db).value
    rows = []
    for o in pend:
        d = o.to_dict()
        ref = o.price if o.price > 0 else (prices.get(o.symbol) or 0.0)
        mkt = prices.get(o.symbol) or 0.0
        d["mkt"] = mkt  # current market price (for the "Giá hiện tại" column)
        d["notional"] = o.quantity * ref
        # eligible to auto-clear by size+source; "due" = its limit price is reached now.
        d["auto"] = (o.source in settings.autoapprove_sources
                     and ref > 0 and d["notional"] <= autoapprove_cap)
        d["due"] = (
            o.order_type == "MARKET"
            or (o.side == "BUY" and o.price > 0 and 0 < mkt <= o.price)
            or (o.side == "SELL" and o.price > 0 and mkt >= o.price)
        )
        rows.append(d)
    return templates.TemplateResponse(
        "partials/pending.html",
        {
            "request": request,
            "rows": rows,
            "aa_enabled": settings.autoapprove_enabled,
            # NOT wired to capital_scale: this pre-fills an EDITABLE input (app.js
            # setAutoApproveMax posts it straight back as the new absolute knob) — showing the
            # scaled effective number here would let an unrelated click on "Set" silently bake
            # a stale scaled reading in as the new absolute setting. The per-row `auto` eligibility
            # flag above already shows the true effect; this stays the raw editable value.
            "aa_max": settings.autoapprove_max_notional,
            "aa_sources": ",".join(settings.autoapprove_sources),
            "page": page,
            "has_prev": page > 1,
            "has_next": len(rows) == 20,
        },
    )


@ui_router.get("/partials/status", response_class=HTMLResponse)
def partial_status(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        "partials/status.html", {"request": request, "a": _automation_state(db)}
    )


@api_router.get("/api/losses")
def api_losses(db: Session = Depends(get_db)):
    """Loss analysis (every losing fill + breakdowns) as JSON."""
    return portfolio.loss_analysis(db)


@ui_router.get("/partials/losses", response_class=HTMLResponse)
def partial_losses(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        "partials/losses.html", {"request": request, "L": portfolio.loss_analysis(db)}
    )


@ui_router.get("/partials/runner-shadow", response_class=HTMLResponse)
def partial_runner_shadow(request: Request, db: Session = Depends(get_db)):
    """SHADOW, compute-only measurement table (app.kss.runner_shadow) — never places, cancels or
    modifies an order. See the module docstring."""
    from app.kss import runner_shadow

    return templates.TemplateResponse(
        "partials/runner_shadow.html", {"request": request, "S": runner_shadow.summary(db)}
    )


@ui_router.get("/partials/live-trading", response_class=HTMLResponse)
def partial_live_trading(request: Request, db: Session = Depends(get_db)):
    """Go-live control: current paper/live posture + the typed-confirm toggle."""
    return templates.TemplateResponse(
        "partials/live_trading.html", {"request": request, "lt": get_live_trading(db)}
    )


@ui_router.get("/partials/calendar", response_class=HTMLResponse)
def partial_calendar(
    request: Request,
    view: str = "month",
    year: int | None = None,
    month: int | None = None,
    db: Session = Depends(get_db),
):
    """PnL calendar partial — month grid (day/week subtotals) or year (per-month) view."""
    ctx = pnlcal.calendar_view(db, view=view, year=year, month=month)
    return templates.TemplateResponse(
        "partials/calendar.html", {"request": request, "ctx": ctx}
    )


@ui_router.get("/partials/calendar/day", response_class=HTMLResponse)
def partial_calendar_day(request: Request, d: str, db: Session = Depends(get_db)):
    """Drilldown: the closed-trade fills for one local calendar day (d=YYYY-MM-DD)."""
    from datetime import date

    try:
        day = date.fromisoformat(d)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid date") from exc
    rows = pnlcal.day_fills(db, day)
    total = round(sum(f.realized_pnl for f in rows), 2)
    return templates.TemplateResponse(
        "partials/calendar_day.html",
        {"request": request, "d": d, "rows": rows, "total": total},
    )


@ui_router.get("/partials/kss-settings", response_class=HTMLResponse)
def partial_kss_settings(request: Request, db: Session = Depends(get_db)):
    k = runtime.kss_settings(db)
    # Ladder depth at the last wave = how far below entry the deepest DCA buy sits.
    depth_pct = (1 - (1 - k["scan_distance_pct"] / 100) ** k["scan_max_waves"]) * 100
    from app.orchestrator import grok
    from app.ta import external as ta_external
    grok_scanner = {
        "enabled": settings.grok_scanner_enabled,
        "active": grok.scanner_enabled(),  # enabled AND xai key present
    }
    ta = {
        "lib": settings.ta_lib_enabled,
        "external": settings.ta_external_enabled,
        "external_active": ta_external.enabled(),  # enabled AND taapi key present
    }
    # The EFFECT of paper_ws_prices/kss_fast_exit_sec, not just the setting (RULE: a control
    # must report the effect — shipped wrong eight times on this project). registered = a feed
    # is wired at all (live, or paper with the knob on); fresh = it has produced a message
    # within ws_stale_sec, i.e. run_fast_exit would actually act right now.
    ws = {"registered": market._ws_feed is not None, "fresh": market.ws_feed_fresh()}
    cw = runtime.get_consensus_weights(db)
    # Every percentage-of-equity knob (app/capital_scale.py) is rendered next to the dollar
    # figure it resolves to TODAY, so an operator never has to mentally multiply a % by an
    # equity they cannot see (RULE: a control must report the EFFECT, not just the SETTING —
    # this project has shipped that bug seven times). The helpers are lazy-safe: with
    # capital_scale_enabled off (the default) none of them touch equity or write the anchor,
    # so rendering this tab stays free exactly like every other read here.
    scale = {
        "first_wave": capital_scale.first_wave_usd(db),
        "cash_floor": capital_scale.cash_floor_usd(db),
        "session_deploy": capital_scale.session_deploy_cap_usd(db),
        "live_notional": capital_scale.live_order_notional_cap_usd(db),
        "autoapprove": capital_scale.autoapprove_notional_cap_usd(db),
    }
    # anchored_equity() itself is NOT lazy-safe (it writes the anchor on its very first call,
    # regardless of the master switch) — only read it when scaling is actually on, so an
    # operator who never turned this on never gets a bookkeeping write from opening this tab.
    anchored_equity = capital_scale.anchored_equity(db) if settings.capital_scale_enabled else None
    from app import risk  # lazy: risk -> portfolio -> models; avoid an import cycle at load
    live_equity = risk.account_equity(db)
    affordable_waves = kss_service.affordable_max_waves(
        db, settings.scan_distance_pct, settings.scan_max_waves
    )
    from app.data import asset_guard

    return templates.TemplateResponse(
        "partials/kss_settings.html",
        {"request": request, "k": k, "depth_pct": depth_pct, "gs": grok_scanner, "ta": ta,
         "cw": cw, "blocked": scanner.loss_reentry_blocklist(db), "scale": scale,
         "anchored_equity": anchored_equity, "live_equity": live_equity,
         "affordable_waves": affordable_waves, "ws": ws,
         "asset_guard_blocked": asset_guard.blocked_symbols_by_reason(db),
         "asset_guard_snapshot_age_h": asset_guard.snapshot_age_hours(db)},
    )


@ui_router.get("/partials/session-map", response_class=HTMLResponse)
def partial_session_map(
    request: Request,
    sort: str = "",
    dir: str = "asc",
    keep: str = "",
    db: Session = Depends(get_db),
):
    """Overview: every ACTIVE KSS session on one page with a range bar on a common axis.
    `sort`/`dir` are whitelisted inside `session_map.normalize_sort`; `keep` (the ids on screen,
    sent by the timed poll only) freezes the row order — parsed defensively, never echoed
    (read-only, no orders)."""
    ctx = session_map.build_map(db, sort, dir, keep=session_map.parse_keep(keep))
    return templates.TemplateResponse(request, "partials/session_map.html", ctx)


@ui_router.get("/partials/timeline", response_class=HTMLResponse)
def partial_timeline(request: Request, db: Session = Depends(get_db)):
    """Overview: the hourly equity timeline panel (chart is drawn client-side from
    /api/equity-history). Without any snapshot it shows how to build the history instead."""
    return templates.TemplateResponse(
        "partials/timeline.html",
        {"request": request, "snapshots": equity_history.snapshot_count(db)},
    )


@ui_router.get("/partials/ladder", response_class=HTMLResponse)
def partial_ladder(
    request: Request,
    session: int | None = None,
    symbol: str | None = None,
    db: Session = Depends(get_db),
):
    """Big labelled price ladder for the click-to-view modal — by session id or by symbol
    (symbol resolves to that coin's active KSS session)."""
    sid = session
    if sid is None and symbol:
        active = kss_service.list_sessions(db, status=SESSION_ACTIVE, symbol=symbol)
        sid = active[0]["id"] if active else None
    if sid is None:
        return templates.TemplateResponse(
            "partials/ladder.html",
            {"request": request, "o": None,
             "msg": f"{symbol or ''} chưa có session KSS đang chạy."},
        )
    try:
        st = kss_service.ladder_status(db, sid)
    except ValueError:
        return templates.TemplateResponse(
            "partials/ladder.html", {"request": request, "o": None, "msg": "Session không tồn tại."}
        )
    from app.kss import chart_data

    return templates.TemplateResponse(
        "partials/ladder.html",
        {"request": request, "o": st,
         "rungs": chart_data.wave_rows(st["waves"], float(st["entry_price"] or 0.0))},
    )


@ui_router.get("/partials/opus", response_class=HTMLResponse)
def partial_opus(request: Request, db: Session = Depends(get_db)):
    from app.orchestrator import ledger as opus_ledger

    # Read-only: the OPUS loop tick owns rollup writes (avoids SQLite write contention
    # with the scheduler when this partial is polled).
    rows = opus_ledger.metrics_series(db, hours=48)
    labels = [r.hour_ts.isoformat() for r in rows]
    nets = [r.net_pnl for r in rows]
    return templates.TemplateResponse(
        "partials/opus.html",
        {
            "request": request,
            "o": opus_service.state(db),
            "pnl_svg": charts.opus_hourly_pnl_svg(labels, nets),
            "cum_svg": charts.opus_cumulative_vs_target_svg(nets, opus_ledger.target_per_hour()),
        },
    )


@ui_router.get("/partials/kss", response_class=HTMLResponse)
def partial_kss(request: Request, page: int = 1, db: Session = Depends(get_db)):
    page = max(1, min(page, 10))
    offset = (page - 1) * 20
    all_sessions = kss_service.list_sessions(db, limit=offset + 21)
    sessions = all_sessions[offset: offset + 20]
    return templates.TemplateResponse(
        "partials/kss.html",
        {
            "request": request,
            "sessions": sessions,
            "summary": kss_service.summary(db),
            "page": page,
            "has_prev": page > 1,
            "has_next": len(all_sessions) > offset + 20,
        },
    )


@ui_router.get("/partials/scanner", response_class=HTMLResponse)
def partial_scanner(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        "partials/scanner.html",
        {
            "request": request,
            "rows": _latest_candidates(db),
            "auto": settings.auto_trade,
            "sched": scheduler.is_running(),
            "interval": settings.scan_interval_min,
            "min_win_rate": settings.min_win_rate,
            "min_expectancy_pct": settings.min_expectancy_pct,
            "min_confidence": settings.min_confidence,
            "deadline_days": settings.deadline_days,
        },
    )


@ui_router.get("/partials/scanner-stats", response_class=HTMLResponse)
def partial_scanner_stats(request: Request, db: Session = Depends(get_db)):
    """S6: last scan timing + cache stats footer partial for the scanner panel."""
    import json as _json

    raw = runtime.get(db, "scanner_last_stats")
    stats: dict = {}
    if raw:
        try:
            stats = _json.loads(raw)
        except (ValueError, TypeError):
            pass
    return templates.TemplateResponse(
        "partials/scanner_stats.html",
        {"request": request, "stats": stats},
    )


@ui_router.get("/partials/performance", response_class=HTMLResponse)
def partial_performance(request: Request, period: str = "all", db: Session = Depends(get_db)):
    if period not in ("24h", "7d", "30d", "all"):
        period = "all"
    p = portfolio.performance_view(db, period=period)
    # Mark-to-market curve from the hourly snapshots when there are some; the fills-based curve
    # (essentially realized P&L) is the fallback.
    # A held coin without a price is valued at $0, so today's point is left out then.
    live = None if equity_history.unpriced_coins(portfolio.positions_view(db)) else p["total_equity"]
    mtm = equity_history.curve_for_period(db, period, live_equity=live)
    curve, times = mtm if mtm else (p["equity_curve"], p["equity_times"])
    return templates.TemplateResponse(
        "partials/performance.html",
        {
            "request": request,
            "p": p,
            "period": period,
            "mtm": mtm is not None,
            "max_dd": equity_history.period_max_drawdown(db, period, live_equity=live),
            "open_sessions": equity_history.active_session_count(db),
            "equity_svg": charts.equity_curve_svg(curve, times),
            "winloss_svg": charts.winloss_bars_svg(p["wins"], p["losses"]),
        },
    )


@ui_router.get("/partials/audit", response_class=HTMLResponse)
def partial_audit(request: Request, category: str = "important", page: int = 1,
                  db: Session = Depends(get_db)):
    """A page (20 rows, up to 10 pages) of activity-log events of the requested category
    (server-side filter, so a sparse category is never hidden behind a window of scan noise)."""
    from app import auditview

    if category not in auditview.CATEGORY_LABELS:
        category = "important"
    page = max(1, min(page, 10))
    offset = (page - 1) * 20
    rows, has_next = auditview.recent_by_category(db, category, limit=20, offset=offset)
    return templates.TemplateResponse(
        "partials/audit.html",
        {
            "request": request,
            "rows": rows,
            "category": category,
            "cat_label": auditview.CATEGORY_LABELS[category],
            "filters": list(auditview.CATEGORY_LABELS.items()),
            "page": page,
            "has_prev": page > 1,
            "has_next": has_next,
        },
    )


# --- WebSocket push -----------------------------------------------------


@ui_router.websocket("/ws")
async def ws(websocket: WebSocket):
    """Emit a periodic 'refresh' tick so the client re-fetches partials."""
    await websocket.accept()
    try:
        while True:
            await websocket.send_json({"event": "refresh"})
            await asyncio.sleep(10)
    except WebSocketDisconnect:
        return
