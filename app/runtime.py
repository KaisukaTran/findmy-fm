"""
Persistence layer for runtime automation state (FINDMY-FM lean rebuild).

Solves the lost-on-restart problem: the in-memory `settings` singleton resets to
its defaults every process start. This module mirrors the full-auto master switch
and circuit-breaker freeze state into the `runtime_config` SQLite table so that
`sync_from_db()` can restore them on startup.

Rule: all core functions accept an explicit `db: Session` so they are testable
without side-effects on the global session.
"""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy.orm import Session

from app.agents.aggregator import DEFAULT_WEIGHTS
from app.clock import utcnow
from app.config import settings
from app.models import RuntimeConfig

# ---------------------------------------------------------------------------
# Key constants
# ---------------------------------------------------------------------------

KEY_FULL_AUTO = "full_auto"
KEY_FROZEN = "breaker_frozen"
KEY_FROZEN_REASON = "breaker_frozen_reason"
KEY_FROZEN_AT = "breaker_frozen_at"  # ISO timestamp string
KEY_OPUS_MODE = "opus_mode"
KEY_OPUS_SHADOW = "opus_shadow"
KEY_GROK_ENABLED = "grok_enabled"
KEY_GROK_SCANNER = "grok_scanner_enabled"
KEY_TA_LIB = "ta_lib_enabled"
KEY_TA_EXTERNAL = "ta_external_enabled"
KEY_AUTOAPPROVE_ENABLED = "autoapprove_enabled"
KEY_AUTOAPPROVE_MAX = "autoapprove_max_notional"
KEY_CONSENSUS_WEIGHTS = "consensus_weights"  # S4: JSON dict of agent weights
KEY_GROK_FAIL_MODE = "grok_scanner_fail_mode"  # S5: "open" | "closed"
KEY_LIVE_TRADING = "live_trading"  # Phase 6: real-money master switch (default off)
KEY_AUTO_TRADE = "auto_trade"  # explicit operator override; wins over full_auto's cascade (see sync_from_db)
# 2026-09-23 cross-check: the operator's own "Scheduler off" override — see
# app.scheduler.should_run() for why this exists separately from full_auto/scheduler_enabled.
KEY_SCHEDULER_STOPPED = "scheduler_operator_stopped"
# Capital-scale anchor (app/capital_scale.py) — bookkeeping, NOT a settings field, and
# deliberately NOT a "kss:"-prefixed key: it is written by anchored_equity() itself (the one
# write that module is allowed to make), never by a dashboard edit, so it does not belong in
# KSS_SETTING_FIELDS / sync_from_db's settings-restore loop.
KEY_CAPITAL_SCALE_ANCHOR = "capital_scale_anchor"

def _to_bool(v: object) -> bool:
    """Bool-aware cast for the string-valued KV store. ``bool('0')`` is True (non-empty
    string), so a plain ``bool`` cast would corrupt a restored False — use this instead."""
    return str(v).strip().lower() in {"1", "true", "yes", "on"}


# Master KSS strategy knobs the dashboard edits (persisted as kss:<field>). Each maps to a
# settings field; the cast keeps them typed when restored from the string-valued KV store.
KSS_SETTING_FIELDS: dict[str, Callable[..., object]] = {
    "scan_distance_pct": float,
    "scan_tp_pct": float,
    "scan_max_waves": int,
    "scan_fund": float,
    "sl_pct": float,
    "trailing_pct": float,
    "deadline_days": int,
    "deadline_max_closes_per_day": int,
    "stop_cooldown_min": float,  # was .env-only; a safety knob must be editable on the UI
    "deadline_cooldown_min": float,
    "max_concurrent_sessions": int,
    "session_cover_rungs": float,  # derive the session cap from capital: all sessions payable to rung R (0=off)
    "session_cover_measured": _to_bool,  # R = mean depth of the open book, floored at session_cover_rungs
    "max_new_sessions_per_scan": int,  # cap NEW opens per scan (0=off); ramp gradually, best-first
    "max_sessions_per_symbol": int,  # K-1: 1 = one ladder per coin (no blended cost basis)
    "max_deployed_pct": float,
    "equity_backup_pct": float,
    "ladder_coverage_pct": float,  # % of each full ladder the budget pre-books (100 = all of it)
    "deep_ladder_lock_rungs": int,  # a ladder this deep locks its whole reserve (0 = off)
    "cash_floor_usd": float,  # hard floor: account cash may never drop below this (0 = never <0)
    "loss_streak_block_k": int,
    "loss_streak_window_days": int,
    # Loss re-entry escalation (weeks-based): block re-opening a stopped-out coin, escalating.
    "loss_reentry_enabled": _to_bool,
    "loss_reentry_weeks_1": int,
    "loss_reentry_weeks_2": int,
    "loss_reentry_blacklist_after": int,
    "loss_reentry_pardon": str,  # comma-separated manual pardon list
    "max_session_deploy_usd": float,  # hard ceiling on total USD deployed per session (0=off)
    "kss_ladder_reserve_slack_pct": float,  # extra % on the ladder reserve at open (step-drift buffer)
    "kss_partial_last_rung_enabled": _to_bool,  # shrink a starved rung to fit remaining_fund instead of skipping it
    "kss_partial_rung_min_pct": float,  # a cash-trimmed DCA rung below this % of its plan is refused, and does not count as a rung
    "min_expectancy_pct": float,
    "max_avg_mae_pct": float,  # drawdown gate (0=off) + ranking: shallower backtest dip = better
    "min_win_rate": float,
    "min_confidence": float,  # S4: consensus threshold, now decoupled from backtest
    "min_trials": int,  # min backtest trials for a trustworthy edge (cut thin-sample noise)
    "block_downtrend_adx": float,  # hard veto: HTF+ST down & ADX≥this (0=off) — entry timing
    "entry_momentum_gate": _to_bool,  # veto open when ST down & MACDh<0 (don't buy a falling knife)
    "entry_rsi_max": float,  # skip open when daily RSI(14) >= this (0=off) — entry-only, never exits
    "rel_strength_enabled": _to_bool,  # skip coins materially weaker than BTC over the lookback
    "rel_strength_lookback_bars": int,
    "rel_strength_margin_pct": float,
    "regime_ramp_enabled": _to_bool,  # breadth-aware soft throttle of new opens/scan (never a stop)
    "mae_quartile_gate_enabled": _to_bool,  # drop worst-quartile worst_mae candidates per scan
    # Pyramid-UP regime router (docs/pyramid-up-plan.md) — OFF by default, zero behavior change
    "strategy_router_enabled": _to_bool,
    "pyramid_up_min_rel_strength": float,
    "pyramid_up_min_adx": float,
    "pyramid_up_step_pct": float,
    "pyramid_up_size_ratio": float,
    "pyramid_up_max_adds": int,
    "pyramid_up_lock_pct": float,
    # Dynamic trailing TP/SL (docs/kss-dynamic-tp-plan.md) — all runtime-tunable, OFF by default
    "kss_dynamic_tp_enabled": _to_bool,
    "kss_tp_step_per_rung_pct": float,  # TP climbs per filled DCA rung (derived, row untouched)
    "kss_tp_gap_pct": float,
    "kss_exit_fee_mult": float,
    "kss_trail_atr_mult": float,
    "kss_trail_min_pct": float,
    "kss_trail_arm_pct": float,
    "kss_trail_arm_tp_frac": float,
    "kss_trail_lock_pct": float,
    "kss_exit_check_sec": int,
    "kss_fast_exit_sec": float,  # 0 = off; the fast take-profit loop (WS-fed, never REST)
    "kss_reconcile_interval_sec": int,
    "kss_crash_drop_pct": float,
    "kss_live_stop_orders": _to_bool,
    "kss_stop_ratchet_step_pct": float,  # min % improvement in trail_sl_price before cancel+replace
    "kss_stop_limit_slip_pct": float,    # STOP_LOSS_LIMIT: limit sits this % below the stop trigger
    "kss_stop_max_replaces": int,        # cap on cancel+replace cycles per session (keeps old stop after)
    # Take-profit then trail v2 (docs/tp-then-trail-2026-09-14.md) — OFF by default
    "kss_trail_after_tp_pct": float,
    "tp_fee_coverage": float,  # TP adds this × round-trip fee (1.2 = +120% of fees)
    "grok_scanner_fail_mode": str,  # S5: "open" | "closed"
    "grok_scanner_batch_max": int,  # how many candidates Grok reviews per scan (cover them all)
    "grok_live_search": _to_bool,  # let Grok use xAI Live Search (web+X+news) in the scan gate
    "grok_scanner_shadow": _to_bool,  # record Grok's verdict, act on none of it (measurement mode)
    "grok_search_max_results": int,  # cap Live Search results per scan call
    "scan_max_symbols": int,
    "min_quote_volume": float,
    "intraday_max_bars": int,  # 1.7: candle cap when backtest_timeframe is intraday
    "autotune_enabled": _to_bool,  # self-correct contradictory entry/exit gates
    "autotune_levels_enabled": _to_bool,  # stage 2: per-coin levels from ATR
    "autotune_learn_enabled": _to_bool,  # stage 3: learn the TP multiple from outcomes
    "autotune_learn_interval_hours": float,
    "autotune_tp_atr_mult": float,   # stage 2: TP as a multiple of daily ATR%
    "autotune_dca_atr_mult": float,  # stage 2: DCA step as a multiple of daily ATR%
    "kss_first_wave_usd": float,
    # Capital scaling (Phase 1, app/capital_scale.py) — resolve-at-read-time percentages.
    # Nothing calls the resolution helpers yet; these knobs are wired but inert.
    "capital_scale_enabled": _to_bool,
    "capital_scale_deadband_pct": float,
    "first_wave_pct": float,
    "first_wave_max_usd": float,
    "cash_floor_pct": float,
    "max_session_deploy_pct": float,
    "live_max_order_notional_pct": float,
    "autoapprove_max_notional_pct": float,
    "min_fundable_ladders": int,
    "crash_alert_enabled": _to_bool,  # bool() would restore a persisted "False" string as True
    "crash_alert_drop_pct": float,
    "crash_alert_breadth_pct": float,
    "crash_alert_min_symbols": int,
    "crash_alert_cooldown_min": float,
    # Live-readiness knobs (1.9) — LIVE only, inert on paper. maker/testnet are bool (use
    # _to_bool, not bool, so a restored "0" stays False); timeout is seconds (0 = wait forever).
    "maker_orders": _to_bool,
    "paper_fill_touch_1m": _to_bool,  # paper: LIMITs fill on 1m candle touches (venue-like)
    "paper_fill_needs_trade_through": _to_bool,
    # paper: start the public Binance WS feed too (see kss_fast_exit_sec) — bool cast, not
    # `bool`, or a restored "False" string would come back True (shipped and caught 2026-09-21).
    # Read once at process start (app.main lifespan); toggling it needs a restart.
    "paper_ws_prices": _to_bool,
    "maker_fee_pct": float,
    "order_fill_timeout_sec": int,
    "live_use_testnet": _to_bool,
    # 2026-09-03 hang hardening: socket timeout applied to every ccxt client (execution._client
    # AND every data provider) — see config.py's exchange_timeout_sec docstring.
    "exchange_timeout_sec": float,
    # Fee realism on the live path — see config.py for why testnet's zero commission is a
    # hazard rather than a convenience.
    "simulated_fee_pct": float,
    "fee_safety_margin_pct": float,
    # Phase 0 capital anchor (docs/capital-scaling-2026-08-23.md §2.1) — LIVE + opt-in only;
    # off (default) or paper always uses settings.account_equity unchanged.
    "use_exchange_balance": _to_bool,
    # OPUS god-mode scaffolding (docs/opus-godmode-plan.md §3) — wiring deferred, knobs persist now.
    "opus_copy_mode": _to_bool,
    "opus_solo_open": _to_bool,
    "opus_solo_min_consensus": float,
    "opus_lessons_max": int,
    "opus_history_n": int,
    # P4 hardening: outbound heartbeat + repeated-placement-failure alert + the min_net_edge
    # gate (an unsatisfiable pair with scan_tp_pct is the same silent-skip failure mode
    # min_expectancy_pct had — autotune.enforce_consistency now covers it too).
    "heartbeat_url": str,
    "placement_alert_after": int,
    "min_net_edge": float,
    # 2026-09-22 split-brain outage: scheduler singleton lock fail-fast + health truthfulness.
    "scheduler_lock_fail_fast": _to_bool,
    "health_boot_grace_sec": float,
    "scheduler_not_running_grace_sec": float,
    "outage_notice_min": float,
    # Circuit-breaker: spare the ladder (measured 2026-09-21 — blocking rungs during a crash
    # makes drawdown worse) + the cash-starved-rung alert (app/orders.py: freeze_blocks,
    # _note_rung_starved).
    "breaker_blocks_ladder_rungs": _to_bool,
    "breaker_rearm_hysteresis_pct": float,  # rearm margin below the freeze limits (0 = old behaviour)
    # The freeze thresholds themselves (circuit.evaluate reads settings live) - safety knobs must
    # be visible and editable at runtime, not .env-only.
    "max_drawdown_pct": float,
    "daily_loss_hard_pct": float,
    "max_consecutive_losses": int,
    "breaker_cooldown_min": int,
    "rung_starved_alert_min": float,
    # Entry-only asset guard (app/data/asset_guard.py) — delisting/high-risk/non-crypto bases.
    "asset_guard_enabled": _to_bool,
    "asset_guard_block_monitoring": _to_bool,
    "asset_guard_block_stock_tokens": _to_bool,
    "asset_guard_block_commodities": _to_bool,
    "asset_guard_block_wrapped": _to_bool,
    "asset_guard_block_halted": _to_bool,
    "asset_guard_denylist": str,
    "asset_guard_refresh_min": int,
    "asset_guard_max_stale_h": float,
    # Runner-shadow (app/kss/runner_shadow.py) — SHADOW, compute-only measurement only.
    "runner_shadow_enabled": _to_bool,
    "runner_shadow_slip_pct": float,
}

# Knobs whose VALUE may carry a credential (a heartbeat URL usually embeds a private token). A
# change is recorded, the value never is. Every str knob is classified by a test.
KSS_SECRET_FIELDS: frozenset[str] = frozenset({"heartbeat_url"})

# ---------------------------------------------------------------------------
# Generic KV helpers
# ---------------------------------------------------------------------------


def get(db: Session, key: str, default: str | None = None) -> str | None:
    """Read a RuntimeConfig value by key, or return *default* if absent."""
    row: RuntimeConfig | None = db.get(RuntimeConfig, key)
    return row.value if row is not None else default


def set(db: Session, key: str, value: object) -> None:  # noqa: A001
    """Upsert a RuntimeConfig row, storing *value* as a string, then commit."""
    row: RuntimeConfig | None = db.get(RuntimeConfig, key)
    if row is None:
        row = RuntimeConfig(key=key, value=str(value), updated_at=utcnow())
        db.add(row)
    else:
        row.value = str(value)
        row.updated_at = utcnow()
    db.commit()


def get_bool(db: Session, key: str, default: bool = False) -> bool:
    """Return True when the stored value is '1', 'true', or 'yes' (case-insensitive)."""
    raw = get(db, key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes"}


def set_bool(db: Session, key: str, value: bool) -> None:
    """Persist a boolean as '1' (True) or '0' (False)."""
    set(db, key, "1" if value else "0")


# ---------------------------------------------------------------------------
# Master switch — mutates in-memory settings AND persists
# ---------------------------------------------------------------------------


def _xai_key_present() -> bool:
    """True when an xAI key is configured (so the Grok gates can actually run)."""
    key = settings.xai_api_key
    val = key.get_secret_value() if hasattr(key, "get_secret_value") else str(key or "")
    return bool(val and val.strip())


def full_auto_on(db: Session) -> dict:
    """Enable full-auto: scheduler + auto-trade + auto-approve as one, plus the Grok
    co-pilot + scanner gate when an xAI key is configured. Persists every flag so the
    whole stack survives a restart (the scheduler is auto-started by main.lifespan when
    KEY_FULL_AUTO is set). The scheduler loop itself is started by the caller/route."""
    settings.full_auto = True
    settings.auto_trade = True
    settings.autoapprove_enabled = True
    set_bool(db, KEY_FULL_AUTO, True)
    # Persist auto-trade too, not just the cascade. KEY_AUTO_TRADE outranks that cascade in
    # `sync_from_db`, so an operator who had switched auto-trade OFF and then switched full-auto
    # ON would otherwise boot into full-auto with auto-trade silently disarmed — the same defect
    # this key was added to fix, running backwards. The store must hold the LAST action taken.
    set_bool(db, KEY_AUTO_TRADE, True)
    # Turning full-auto ON is an explicit, more authoritative start command — it must clear a
    # standalone "Scheduler off" the operator clicked earlier, or should_run() would stay False
    # (per that override) even though the operator just asked, in the loudest available way, for
    # everything including the scheduler to run.
    set_scheduler_operator_stopped(db, False)
    if _xai_key_present():
        grok_set(db, True)
        grok_scanner_set(db, True)
    return state(db)


def full_auto_off(db: Session) -> dict:
    """Disable full-auto: clears auto-trade/auto-approve and the Grok gates, and persists
    every flag so nothing silently re-enables on the next restart."""
    settings.full_auto = False
    settings.auto_trade = False
    settings.autoapprove_enabled = False
    set_bool(db, KEY_FULL_AUTO, False)
    set_bool(db, KEY_AUTO_TRADE, False)  # the disarm must survive the restart, same as the arm
    grok_set(db, False)
    grok_scanner_set(db, False)
    return state(db)


def opus_mode_on(db: Session) -> dict:
    """Enable OPUS orchestrator mode (independent of full_auto). Persisted."""
    settings.opus_mode = True
    set_bool(db, KEY_OPUS_MODE, True)
    return state(db)


def opus_mode_off(db: Session) -> dict:
    """Disable OPUS orchestrator mode. Persisted."""
    settings.opus_mode = False
    set_bool(db, KEY_OPUS_MODE, False)
    return state(db)


def set_live_trading(db: Session, enabled: bool) -> dict:
    """Persist the go-live master switch. Real placement still needs exchange keys; this
    only flips intent. The caller (route) is responsible for the typed-confirm gate."""
    settings.live_trading = enabled
    set_bool(db, KEY_LIVE_TRADING, enabled)
    return state(db)


def set_autotrade(db: Session, enabled: bool) -> dict:
    """Persist the auto-trade toggle (KEY_AUTO_TRADE) so a dashboard change survives a restart.

    Before this, ``/api/autotrade`` wrote only ``settings.auto_trade`` in-process, so a restart
    while ``full_auto`` was persisted ON silently re-armed auto-trade with no message — an
    operator clicking "Tắt auto-trade" got it back on the next boot. Turning auto-trade OFF
    reduces risk, so an explicit False here must outrank full_auto's cascade in ``sync_from_db``.
    """
    settings.auto_trade = enabled
    set_bool(db, KEY_AUTO_TRADE, enabled)
    return state(db)


def set_scheduler_operator_stopped(db: Session, stopped: bool) -> None:
    """Persist the operator's own scheduler stop/start intent — the override bit
    `app.scheduler.should_run()` checks. Set True by an explicit "Scheduler off" (POST
    /api/scheduler {enabled:false}); cleared by an explicit start (Scheduler back on,
    full-auto on, or /resume) — see full_auto_on, which also clears it. Never set/cleared by
    scheduler.stop()/start() themselves, which run on process shutdown too and must not be
    mistaken for an operator decision."""
    settings.scheduler_operator_stopped = stopped
    set_bool(db, KEY_SCHEDULER_STOPPED, stopped)


def set_autoapprove(db: Session, *, enabled: bool, max_notional: float | None) -> None:
    """Persist the auto-approval rule (enabled + max notional) so it survives restarts.

    If max_notional is None, preserve the currently persisted value.
    """
    settings.autoapprove_enabled = enabled
    set_bool(db, KEY_AUTOAPPROVE_ENABLED, enabled)
    if max_notional is not None:
        settings.autoapprove_max_notional = max_notional
        set(db, KEY_AUTOAPPROVE_MAX, max_notional)
    else:
        # Preserve the existing persisted max_notional; don't let it revert to default.
        persisted = get(db, KEY_AUTOAPPROVE_MAX)
        if persisted is not None:
            try:
                settings.autoapprove_max_notional = float(persisted)
            except ValueError:
                pass  # Ignore corrupt values; keep the in-memory default


def kss_settings(db: Session) -> dict:  # noqa: ARG001 (db kept for a uniform signature)
    """Current master KSS knobs from the live settings singleton."""
    return {k: getattr(settings, k) for k in KSS_SETTING_FIELDS}


_KSS_ENUM_VALIDATORS: dict[str, set[str]] = {
    "grok_scanner_fail_mode": {"open", "closed"},
}


def apply_kss_setting(db: Session, key: str, value: object, actor: str) -> None:
    """Put one KSS knob in force and persist it. The ONLY writer of ``kss:<field>`` keys, so every
    change leaves one audit row (action ``setting_changed``: key, old, new) that the scoreboard
    turns into a timeline. An unchanged value leaves none."""
    from app import audit

    old = getattr(settings, key)
    setattr(settings, key, value)
    if old != value:
        detail = {"redacted": True} if key in KSS_SECRET_FIELDS else {"old": old, "new": value}
        audit.log(db, actor, "setting_changed", entity=key, key=key, **detail)
    set(db, f"kss:{key}", value)  # commits the audit row with it


def set_kss_settings(db: Session, values: dict, actor: str = "dashboard") -> dict:
    """Update + persist the master KSS knobs (applied to NEW sessions). Returns the new set."""
    for key, cast in KSS_SETTING_FIELDS.items():
        if values.get(key) is None:
            continue
        try:
            val = cast(values[key])
        except (TypeError, ValueError):
            continue
        # Validate enum-typed fields (e.g. grok_scanner_fail_mode: open|closed).
        allowed = _KSS_ENUM_VALIDATORS.get(key)
        if allowed is not None and val not in allowed:
            continue  # reject invalid enum values silently (bad input, not an error)
        if key == "asset_guard_denylist":
            from app.data.asset_guard import is_valid_denylist

            if not is_valid_denylist(val):
                continue  # malformed/oversized denylist — reject silently, same as an enum
        if key == "heartbeat_url" and val:
            from app.security import outbound_url_problem

            if outbound_url_problem(val, resolve=False):
                continue  # SSRF guard: non-https / local / private target — never stored
        apply_kss_setting(db, key, val, actor)
    return kss_settings(db)


def get_consensus_weights(db: Session) -> dict[str, float]:
    """Return the active consensus agent weights.

    Reads from runtime_config (KEY_CONSENSUS_WEIGHTS) so dashboard edits survive
    restarts.  Falls back to DEFAULT_WEIGHTS when no override is stored, keeping
    the backtest weight at 0 per the S4 contract.
    """
    import json as _json

    raw = get(db, KEY_CONSENSUS_WEIGHTS)
    if raw:
        try:
            stored = _json.loads(raw)
            # Merge: stored overrides defaults so new agents added later get a 0 weight
            # rather than being silently absent.
            merged = dict(DEFAULT_WEIGHTS)
            merged.update({k: float(v) for k, v in stored.items()})
            return merged
        except (ValueError, TypeError):
            pass
    return dict(DEFAULT_WEIGHTS)


def set_consensus_weights(db: Session, weights: dict[str, float]) -> dict[str, float]:
    """Persist agent consensus weights.  Returns the saved weights dict.

    Only the five signal-agent keys are accepted; the backtest key is always
    forced to 0 regardless of what is submitted (gates own the backtest evidence).
    """
    import json as _json

    allowed = {"trend", "dip", "volatility", "liquidity", "ml"}
    cleaned: dict[str, float] = dict(DEFAULT_WEIGHTS)  # start from defaults (backtest=0)
    for k, v in weights.items():
        if k in allowed:
            try:
                cleaned[k] = float(v)
            except (TypeError, ValueError):
                pass
    cleaned["backtest"] = 0.0  # invariant: backtest never scores in consensus
    set(db, KEY_CONSENSUS_WEIGHTS, _json.dumps(cleaned))
    return cleaned


def grok_set(db: Session, enabled: bool) -> dict:
    """Enable/disable the Grok co-pilot. Persisted."""
    settings.grok_enabled = enabled
    set_bool(db, KEY_GROK_ENABLED, enabled)
    return state(db)


def grok_scanner_set(db: Session, enabled: bool) -> dict:
    """Enable/disable the Grok scanner gate (independent of OPUS mode). Persisted."""
    settings.grok_scanner_enabled = enabled
    set_bool(db, KEY_GROK_SCANNER, enabled)
    return state(db)


def ta_source_set(db: Session, *, lib: bool | None = None, external: bool | None = None) -> dict:
    """Toggle the optional TA overlays feeding the Grok gate (Tier 2 lib / Tier 3 external).
    Tier 1 pure-Python indicators are always on, so these only add/remove overlays. Persisted."""
    if lib is not None:
        settings.ta_lib_enabled = lib
        set_bool(db, KEY_TA_LIB, lib)
    if external is not None:
        settings.ta_external_enabled = external
        set_bool(db, KEY_TA_EXTERNAL, external)
    return state(db)


def opus_shadow_set(db: Session, shadow: bool) -> dict:
    """Set OPUS shadow mode (True = log intents but don't execute). Persisted."""
    settings.opus_shadow = shadow
    set_bool(db, KEY_OPUS_SHADOW, shadow)
    return state(db)


def state(db: Session) -> dict:
    """Return a snapshot of the current automation and breaker state."""
    return {
        "full_auto": settings.full_auto,
        "auto_trade": settings.auto_trade,
        "autoapprove": settings.autoapprove_enabled,
        "opus_mode": settings.opus_mode,
        "grok_scanner": settings.grok_scanner_enabled,
        "ta_lib": settings.ta_lib_enabled,
        "ta_external": settings.ta_external_enabled,
        "frozen": is_frozen(db),
        "frozen_reason": get(db, KEY_FROZEN_REASON),
        "frozen_at": get(db, KEY_FROZEN_AT),
    }


# ---------------------------------------------------------------------------
# Circuit-breaker freeze state
# ---------------------------------------------------------------------------


def is_frozen(db: Session) -> bool:
    """Return True when the circuit-breaker is currently frozen."""
    return get_bool(db, KEY_FROZEN)


def freeze(db: Session, reason: str) -> None:
    """Activate the circuit-breaker freeze with a human-readable *reason*."""
    set_bool(db, KEY_FROZEN, True)
    set(db, KEY_FROZEN_REASON, reason)
    set(db, KEY_FROZEN_AT, utcnow().isoformat())


def unfreeze(db: Session) -> None:
    """Clear the circuit-breaker freeze, resetting reason and timestamp."""
    set_bool(db, KEY_FROZEN, False)
    set(db, KEY_FROZEN_REASON, "")
    set(db, KEY_FROZEN_AT, "")


# ---------------------------------------------------------------------------
# Startup restore
# ---------------------------------------------------------------------------


def sync_from_db(db: Session) -> None:
    """Restore in-memory settings from persisted state (call once on startup).

    Reads KEY_FULL_AUTO; if True, activates full_auto/auto_trade/autoapprove_enabled
    on the settings singleton. Safe when the key is absent (defaults to no-op).
    Does not touch the scheduler — the caller manages the async loop.
    """
    # The operator's own "Scheduler off" override (app.scheduler.should_run()) — restored FIRST
    # and independent of the full_auto cascade below, so a restart also respects the operator's
    # last word rather than silently re-arming the scheduler because full_auto is still on.
    settings.scheduler_operator_stopped = get_bool(
        db, KEY_SCHEDULER_STOPPED, default=settings.scheduler_operator_stopped
    )
    # Full-auto: a PERSISTED value (the dashboard switch, on OR off) is the operator's last word
    # and wins; with no key the environment (FULL_AUTO=true in .env) decides, as it always did.
    # It used to be `settings.full_auto or persisted`, so a dashboard OFF was silently undone by
    # the next restart whenever .env said true — same trap as auto_trade below. Cascade the same
    # flags full_auto_on() sets so a fresh boot behaves exactly like a clicked one.
    full_auto = get_bool(db, KEY_FULL_AUTO, default=settings.full_auto)
    settings.full_auto = full_auto
    if full_auto:
        settings.auto_trade = True
        settings.autoapprove_enabled = True
    # An explicitly persisted auto_trade always wins over the full-auto cascade above. Turning
    # auto-trade OFF reduces risk, so that direction must survive a restart even when full_auto
    # is on — before this, /api/autotrade only wrote settings.auto_trade in-process, so a boot
    # while full_auto was persisted ON silently re-armed a manually-disabled auto-trade (this
    # happened twice on live 2026-09-06). Absent key = no explicit override = cascade stands.
    if get(db, KEY_AUTO_TRADE) is not None:
        settings.auto_trade = get_bool(db, KEY_AUTO_TRADE)
    settings.opus_mode = get_bool(db, KEY_OPUS_MODE, default=settings.opus_mode)
    settings.opus_shadow = get_bool(db, KEY_OPUS_SHADOW, default=settings.opus_shadow)
    settings.grok_enabled = get_bool(db, KEY_GROK_ENABLED, default=settings.grok_enabled)
    settings.grok_scanner_enabled = get_bool(db, KEY_GROK_SCANNER, default=settings.grok_scanner_enabled)
    # Under full-auto the Grok gates are part of the bundle when an xAI key is configured.
    if full_auto and _xai_key_present():
        settings.grok_enabled = True
        settings.grok_scanner_enabled = True
    settings.ta_lib_enabled = get_bool(db, KEY_TA_LIB, default=settings.ta_lib_enabled)
    settings.ta_external_enabled = get_bool(db, KEY_TA_EXTERNAL, default=settings.ta_external_enabled)
    # Go-live master switch — persisted operator choice; .env default is OFF. Even when
    # restored True, real placement is inert unless exchange keys are configured.
    settings.live_trading = get_bool(db, KEY_LIVE_TRADING, default=settings.live_trading)
    # Auto-approval rule (persisted so a dashboard change survives a restart).
    if get(db, KEY_AUTOAPPROVE_ENABLED) is not None:
        settings.autoapprove_enabled = get_bool(db, KEY_AUTOAPPROVE_ENABLED)
    aa_max = get(db, KEY_AUTOAPPROVE_MAX)
    if aa_max is not None:
        try:
            settings.autoapprove_max_notional = float(aa_max)
        except ValueError:
            pass
    # Master KSS knobs (persisted dashboard edits).
    for key, cast in KSS_SETTING_FIELDS.items():
        raw = get(db, f"kss:{key}")
        if raw is not None:
            try:
                val = cast(raw)
            except (TypeError, ValueError):
                continue
            allowed = _KSS_ENUM_VALIDATORS.get(key)
            if allowed is not None and val not in allowed:
                continue  # ignore corrupt/invalid stored enum values
            setattr(settings, key, val)
