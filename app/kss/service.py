"""
KSS session service — the single source of truth for pyramid session state.

Unlike the original (which kept a parallel in-memory manager dict alongside the
DB), this module rebuilds a `PyramidSession` from DB rows on each operation,
runs the pure strategy logic, then persists the result. The database is the only
state. Generated orders always go through the pending-order approval queue.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy.orm import Session

from app import audit, models, orders, price_watch
from app.clock import utcnow
from app.kss import dynamic_exit, pyramid_up
from app.kss.pyramid import PyramidSession, PyramidSessionStatus, WaveInfo
from app.models import (
    SESSION_ACTIVE,
    SESSION_COMPLETED,
    SESSION_PENDING,
    SESSION_STOPPED,
    SESSION_TP_TRIGGERED,
    WAVE_ARMED,
    WAVE_CANCELLED,
    WAVE_FILLED,
    WAVE_SENT,
    AuditLog,
    Fill,
    KssSession,
    KssWave,
    PendingOrder,
)

logger = logging.getLogger(__name__)


# --- mapping DB row <-> strategy object ---------------------------------


def _to_pyramid(row: KssSession) -> PyramidSession:
    """Rehydrate a PyramidSession (with its waves and running state) from a DB row."""
    py = PyramidSession(
        symbol=row.symbol,
        entry_price=row.entry_price,
        distance_pct=row.distance_pct,
        max_waves=row.max_waves,
        isolated_fund=row.isolated_fund,
        tp_pct=row.tp_pct,
        timeout_x_min=row.timeout_x_min,
        gap_y_min=row.gap_y_min,
    )
    from app.config import settings

    py.id = row.id
    py.first_wave_usd = row.first_wave_usd  # P1 Fix 2: frozen sizing, NULL = legacy fallback
    py.status = PyramidSessionStatus(row.status)
    py.current_wave = row.current_wave
    py.avg_price = row.avg_price
    py.total_filled_qty = row.total_filled_qty
    py.total_cost = row.total_cost
    py.start_time = row.started_at
    py.last_fill_time = row.last_fill_at
    py.created_at = row.created_at
    # Frozen at open (create_session): 0 = this session has NO stop-loss; the global never
    # re-prices an open session (K3).
    py.sl_pct = row.sl_pct or 0.0
    py.trailing_pct = row.trailing_pct if row.trailing_pct > 0 else settings.trailing_pct
    py.peak_price = row.peak_price
    py.waves = [
        WaveInfo(
            wave_num=w.wave_num,
            quantity=w.quantity,
            target_price=w.target_price,
            status=w.status,
            filled_qty=w.filled_qty or 0.0,
            filled_price=w.filled_price or 0.0,
            filled_time=w.filled_at,
            pending_order_id=w.pending_order_id,
        )
        for w in sorted(row.waves, key=lambda x: x.wave_num)
    ]
    # Take-profit climbs with the ladder: +step% per FILLED DCA rung beyond the entry wave
    # (base 5, step 0.5, rung 8 filled → 9% above the average). DERIVED here, on every load,
    # from the untouched `row.tp_pct` — a stored bump would be applied again on every replay
    # of the same fill, and `_save_state` deliberately never writes tp_pct back. Both exits
    # read it from `py.tp_pct`: the frozen `check_tp` (paper) and `sync_resting_tp`'s
    # `estimated_tp_price` (live), which re-places the resting order when it moves.
    # K7: a rung counts only when it filled at least `kss_partial_rung_min_pct` of its PLANNED
    # quantity (`w.quantity` is the plan; the frozen on_fill leaves it alone and records what
    # filled in `filled_qty`). A 27% slice used to count as a whole rung and push the TP out
    # without lowering the cost basis. 0 = every FILLED rung counts, as before.
    min_pct = settings.kss_partial_rung_min_pct
    rungs_filled = sum(
        1 for w in py.waves
        if w.wave_num >= 1 and w.status == WAVE_FILLED
        and (min_pct <= 0 or (w.filled_qty or 0.0) >= (w.quantity or 0.0) * min_pct / 100.0)
    )
    if rungs_filled and settings.kss_tp_step_per_rung_pct > 0:
        py.tp_pct = row.tp_pct + settings.kss_tp_step_per_rung_pct * rungs_filled
    return py


def _save_state(row: KssSession, py: PyramidSession) -> None:
    """Write the strategy's running state back onto the DB row (no commit)."""
    row.status = py.status.value
    row.current_wave = py.current_wave
    row.avg_price = py.avg_price
    row.total_filled_qty = py.total_filled_qty
    row.total_cost = py.total_cost
    row.started_at = py.start_time
    row.last_fill_at = py.last_fill_time
    row.peak_price = py.peak_price


def _get_row(db: Session, session_id: int) -> KssSession:
    row = db.get(KssSession, session_id)
    if row is None:
        raise ValueError(f"Session {session_id} not found")
    return row


def _wave_row(db: Session, session_id: int, wave_num: int) -> KssWave | None:
    # ``.first()`` (not ``.one_or_none()``): a legacy DB may hold duplicate (session_id, wave_num)
    # rows from the historical DCA+/auto-chain race; one_or_none() would raise MultipleResultsFound
    # and crash the fill hook. Return the earliest (canonical) row so bookkeeping stays deterministic.
    return (
        db.query(KssWave)
        .filter(KssWave.session_id == session_id, KssWave.wave_num == wave_num)
        .order_by(KssWave.id)
        .first()
    )


def _sl_floor_price(py: PyramidSession) -> float:
    """Hard stop-loss trigger price (avg-anchored) for an in-flight session, or 0.0 when SL is
    disabled. A DCA wave at/below this can never execute — the SL exits first — so queueing it
    would make the ladder and the SL mutually contradictory. Callers skip such dead rungs."""
    if py.sl_pct <= 0 or py.avg_price <= 0:
        return 0.0
    return py.avg_price * (1 - py.sl_pct / 100.0)


def _anchor_dca_price(
    db: Session, session_id: int, symbol: str, distance_pct: float,
    fallback_price: float, entry_price: float,
) -> float:
    """Re-anchor a DCA BUY rung to the LIVE market so it is NEVER queued above the current
    price. An entry-anchored geometric rung (``entry×(1−d)ⁿ``) drifts ABOVE the market after a
    fast drop; a BUY limit above market fills immediately at an OVERPAY instead of averaging
    down (seen live: STG wave 5 filled 0.2257 while the market was 0.2123). Returns
    ``min(current_market, previous_wave_price) × (1 − distance%)`` — the wave-step % below the
    lower of the current price and the previous wave (so it is below BOTH). When no live price
    is available (offline) ``min`` falls back to the previous wave → ``prev × (1−d)`` ≈ the
    geometric rung, preserving the legacy ladder. Shared by manual DCA+ and the auto-chain."""
    from app.market import get_current_prices

    mkt = get_current_prices([symbol]).get(symbol) or 0.0
    last = (
        db.query(KssWave)
        .filter(KssWave.session_id == session_id)
        .order_by(KssWave.wave_num.desc())
        .first()
    )
    prev = last.target_price if last is not None else entry_price
    anchors = [p for p in (mkt, prev) if p > 0]
    if not anchors:
        return fallback_price
    return round(min(anchors) * (1 - distance_pct / 100.0), 8)


def _pending_wave_notional(db: Session, session_id: int) -> float:
    """USD of this session's still-pending BUY waves (queued but not yet filled), so the deploy
    cap counts committed-but-unfilled rungs, not just filled cost.

    P1 Fix 1(b): counts only the UNBOOKED remainder of each pending/approved wave order, never
    its full original quantity. A PARTIALLY-filled order already has its booked slice inside
    ``total_cost`` (via ``handle_fill_event`` -> ``on_fill``); charging the full quantity here
    AGAIN double-counts that slice against the deploy cap and can starve the next wave of
    headroom that is actually free (see the WLD#13 audit trail). Iterates only this session's
    rows — cheap, a session has at most a handful of pending waves at once."""
    from app.models import APPROVED, PENDING, PendingOrder

    rows = (
        db.query(PendingOrder.id, PendingOrder.quantity, PendingOrder.price,
                 PendingOrder.exchange_order_id)
        .filter(
            PendingOrder.side == "BUY",
            PendingOrder.status.in_((PENDING, APPROVED)),
            PendingOrder.source_ref.like(f"pyramid:{session_id}:%"),
        )
        .all()
    )
    total = 0.0
    for order_id, qty, price, exch_id in rows:
        # Scope booked-qty to the row's CURRENT venue order: after a cancel-and-re-place the
        # row's ``quantity`` is already the unfilled remainder, so netting the OLD venue
        # order's fills against it would under-count the resting exposure and overstate
        # headroom — the one direction that breaches the deploy cap.
        #
        # Net past fills only when the row is LINKED (exch_id set). An UNLINKED row — e.g. one
        # a failed re-place left PENDING after ``_cancel_resting`` already reduced ``quantity``
        # to the unfilled remainder — has nothing further to net: ``quantity`` IS what will be
        # placed next, and whatever it already filled left with the OLD (now-dropped) exchange
        # link, already counted in ``total_cost``, not here. Passing ``exch_id=None`` into
        # ``_booked_qty_fee`` would instead sum EVERY fill this row ever had, lifetime, and net
        # that against the reduced remainder — under-counting the pending notional (the deploy-
        # cap-BREACH direction, not the safe one).
        booked_qty = orders._booked_qty_fee(db, order_id, exch_id)[0] if exch_id else 0.0
        remainder = max((qty or 0.0) - booked_qty, 0.0)
        total += remainder * (price or 0.0)
    return total


def _session_deploy_headroom(db: Session, session_id: int, deployed_cost: float) -> float:
    """USD still deployable on this session before hitting ``max_session_deploy_usd``
    (filled cost + pending waves). Returns +inf when the cap is off (0) — the wall for going
    live: a session can never deploy more than the cap no matter how many waves it queues.

    Unlike ``first_wave_usd``, this cap is NOT frozen on the session row — it is re-read live
    on every headroom check, the same as ``settings.max_session_deploy_usd`` always was, so
    resolving it through ``capital_scale`` here changes only WHAT number a live re-read sees,
    never whether an already-open session gets re-sized retroactively.
    """
    from app import capital_scale

    cap = capital_scale.session_deploy_cap_usd(db).value
    if cap <= 0:
        return float("inf")
    committed = (deployed_cost or 0.0) + _pending_wave_notional(db, session_id)
    return max(0.0, cap - committed)


def _queue_wave_if_above_sl(
    db: Session, py: PyramidSession, session_id: int, symbol: str, order_dict: dict
) -> bool:
    """Queue the next DCA wave (+ its KssWave row) and return True, or skip+audit and return
    False when the rung sits at/below the SL — a dead order the SL would pre-empt. Shared by the
    auto-chain (handle_fill_event) and the rescue adoption so both honour the SL floor.

    The rung is first re-anchored to the live market (``_anchor_dca_price``) so the auto-chain
    never queues a buy above the current price (which would fill at an overpay, not a dip)."""
    nwn = int(order_dict["source_ref"].split(":")[-1])
    # An ARMED session deliberately dropped its ladder when it committed to trailing up, so it
    # must not get one back here. `_cancel_pending_waves` only rejects the DB rows; the venue
    # cancel goes out on a later pass (~1.5s measured on INJ 2026-09-06, up to a 90s guard
    # interval if the cycle aborts, unbounded across a process death). A rung that fills inside
    # that window runs the auto-chain straight into this function, which would queue the NEXT
    # rung under a session the strategy has switched to riding — unplanned capital into a
    # position it chose not to average. `_rearm_dead_ladders` already refuses this for the same
    # reason (see its `if row.trail_active` guard); the fill path had no equivalent.
    _row = db.get(KssSession, session_id)
    if _row is not None and _row.trail_active:
        audit.log(db, "kss", "wave_after_arm", entity=f"kss:{session_id}", symbol=symbol,
                  wave=nwn, price=round(order_dict.get("price", 0.0), 8))
        return False
    # Idempotency guard against the duplicate-wave race: if this wave is already queued/recorded
    # (e.g. a manual DCA+ queued it while the auto-chain is firing), do not queue a second copy —
    # that historically double-bought a rung (session 42/C: wave 13 filled twice, ~$49.9k) and
    # stranded an orphan lot the session bookkeeping could not see.
    if _wave_row(db, session_id, nwn) is not None:
        audit.log(db, "kss", "wave_already_queued", entity=f"kss:{session_id}",
                  symbol=symbol, wave=nwn)
        return False
    order_dict["price"] = _anchor_dca_price(
        db, session_id, symbol, py.distance_pct, order_dict["price"], py.entry_price
    )
    floor = _sl_floor_price(py)
    if floor > 0 and order_dict["price"] <= floor:
        audit.log(db, "kss", "wave_below_sl", entity=f"kss:{session_id}", symbol=symbol,
                  wave=nwn, price=round(order_dict["price"], 8), sl_price=round(floor, 8))
        return False
    wave_cost = order_dict["quantity"] * order_dict["price"]
    if wave_cost > _session_deploy_headroom(db, session_id, py.total_cost):
        audit.log(db, "kss", "deploy_cap_hit", entity=f"kss:{session_id}", symbol=symbol,
                  wave=nwn, cost=round(wave_cost, 2))
        return False
    pending, _ = _queue(db, order_dict)
    db.add(
        KssWave(
            session_id=session_id, wave_num=nwn, quantity=order_dict["quantity"],
            target_price=order_dict["price"], status=WAVE_SENT, pending_order_id=pending.id,
        )
    )
    return True


def _rearm_dead_ladders(db: Session) -> None:
    """Watchdog: re-attempt a dead DCA-down ladder's next rung once per ``manage_open_sessions``
    pass, for every ACTIVE session with room left in ``max_waves`` and nothing already queued.

    A rung only ever gets queued from INSIDE ``handle_fill_event`` (the fill-driven auto-chain)
    or a manual ``queue_next_wave`` click — nothing else in the system ever asks a ladder to try
    again. So a session whose fill-time queue attempt was refused (insufficient fund at the
    time, a transient error) stays dead FOREVER, even after funds free up (verified live: after
    a fund-restoring migration, two full cycles ran with the ladder still dead — zero rungs
    queued).

    Re-attempts through the EXACT SAME guarded path a fill uses (``_queue_wave_if_above_sl`` —
    deploy-cap headroom + below-SL skip + its own audits), never inventing a new one — the next
    wave dict is built the same way ``handle_fill_event``'s "next_wave" action does
    (``py.generate_wave`` + ``py._wave_to_order``, mirroring ``queue_next_wave``). Mirrors
    ``on_fill``'s own (un-anchored) remaining-fund check FIRST, so a STILL-unaffordable rung
    never even reaches ``_queue_wave_if_above_sl`` (whose ``deploy_cap_hit`` audit is not
    deduped across passes) — the existing ``insufficient_fund`` audit dedupe (keyed per
    session+wave, ``_audit_insufficient_fund``) already covers visibility for that case, so
    re-checking it here never spams.

    Never touches a pyramid_up session (its ladder is armed add-on triggers, not this DCA-down
    chain) or a non-ACTIVE one. ``pyramid.py`` stays frozen — this only calls its existing
    ``generate_wave``/``_wave_to_order``, the same translation ``queue_next_wave`` already uses.
    """
    from app.models import APPROVED, PENDING

    for row in (
        db.query(KssSession)
        .filter(KssSession.status == SESSION_ACTIVE, KssSession.strategy_mode == "dca_down")
        .all()
    ):
        if row.trail_active:
            # An ARMED dynamic exit deliberately DROPPED its ladder ("committing to trail-up
            # -> drop the DCA ladder", _handle_dynamic/_evaluate arming path) — a rung-less
            # armed session is intentional strategy state, not a dead ladder. Re-queueing here
            # would average down into a position the strategy has switched to riding out.
            continue
        if row.current_wave + 1 >= row.max_waves:
            continue  # ladder already full — nothing left to re-arm
        pending_wave = (
            db.query(PendingOrder.id)
            .filter(
                PendingOrder.side == "BUY",
                PendingOrder.status.in_((PENDING, APPROVED)),
                PendingOrder.source_ref.like(f"pyramid:{row.id}:wave:%"),
            )
            .first()
        )
        if pending_wave is not None:
            continue  # a rung is already queued/resting — the chain is alive, not dead

        py = _to_pyramid(row)
        next_wave_num = py.current_wave + 1
        next_wave = py.generate_wave(next_wave_num)
        next_cost = next_wave.quantity * next_wave.target_price
        # Same float-dust tolerance as on_fill's own check (pyramid.py), computed the SAME
        # (un-anchored) way, so this reports the identical (session, wave) shortfall on_fill
        # would have — the dedupe below recognises it as the same one instead of a new alert.
        if next_cost > py.remaining_fund + 1e-9:
            if _try_partial_rung(db, py, row, next_wave):
                continue
            _audit_insufficient_fund(
                db, row,
                {"wave_num": next_wave_num, "need": next_cost, "remaining": py.remaining_fund},
            )
            continue

        py.current_wave = next_wave_num
        next_wave.status = "sent"
        py.waves.append(next_wave)
        if _queue_wave_if_above_sl(db, py, row.id, row.symbol, py._wave_to_order(next_wave)):
            _save_state(row, py)
            audit.log(db, "kss", "ladder_rearmed", entity=f"kss:{row.id}", symbol=row.symbol,
                      wave=next_wave_num, cost=round(next_cost, 2))
        # else: _queue_wave_if_above_sl already audited why (wave_already_queued / wave_below_sl
        # / deploy_cap_hit) — py/row's mutated current_wave is discarded unsaved here, mirroring
        # handle_fill_event's own revert of a speculative advance that was not actually queued.


def _reconcile_tp_triggered(db: Session) -> None:
    """Watchdog: a ``TP_TRIGGERED`` session is meant to be transient — ``_handle_tp_triggered``
    returns it to ACTIVE whenever K-2 defers the sell, and otherwise its resting/market exit is
    expected to complete it (``handle_fill_event``'s ``tp`` branch → SESSION_COMPLETED). If that
    exit is instead rejected or lost outside that flow, nothing else reconciles it: the guard,
    the deadline sweep and ``_rearm_dead_ladders`` above all filter on ``status ==
    SESSION_ACTIVE``, so a TP_TRIGGERED session can strand forever.

    Live evidence: EIGEN session 15 — its MARKET exit was killed by the resting-tp stale-row
    sweep, the orphan sweep swept the position 11 minutes later, and the session was still
    ``status='tp_triggered'`` two days on with ``positions.EIGEN.quantity == 0.0``.

    A PENDING ``pyramid:{id}:tp`` order (the resting LIMIT exit, or a MARKET dynamic-TP sell
    ``_queue_dynamic_exit`` just queued this very pass) has not resolved yet — that is the
    ordinary, still-open path to SESSION_COMPLETED, not a strand; left alone for a later pass.

    A FLAT session with NOTHING left pending (Position for the symbol missing or ``quantity <=
    0``) was closed by some OTHER path — finalise it to the same terminal status a normal TP
    completion uses (SESSION_COMPLETED; never invent a new one), with one audit row so the
    forensic trail records why. A session that still HOLDS inventory must NOT be touched here —
    silently completing it would abandon real coin the book still thinks it owns — it is
    audited once (deduped, mirroring ``_audit_insufficient_fund``) so a human notices instead.
    """
    from app.models import PENDING, Position

    for row in (
        db.query(KssSession).filter(KssSession.status == SESSION_TP_TRIGGERED).all()
    ):
        pending_tp = (
            db.query(PendingOrder.id)
            .filter(
                PendingOrder.status == PENDING,
                PendingOrder.side == "SELL",
                PendingOrder.source_ref == f"pyramid:{row.id}:tp",
            )
            .first()
        )
        if pending_tp is not None:
            continue  # still resolving — not a strand
        pos = db.query(Position).filter(Position.symbol == row.symbol).one_or_none()
        qty = pos.quantity if pos is not None else 0.0
        entity = f"kss:{row.id}"
        if qty <= 0:
            row.status = SESSION_COMPLETED
            audit.log(db, "kss", "tp_triggered_reconciled", entity=entity, symbol=row.symbol,
                      flat=True)
            continue
        existing = (
            db.query(AuditLog)
            .filter(AuditLog.action == "tp_triggered_stranded", AuditLog.entity == entity)
            .first()
        )
        if existing is None:
            audit.log(db, "kss", "tp_triggered_stranded", entity=entity, symbol=row.symbol,
                      quantity=round(qty, 8))


# --- lifecycle ----------------------------------------------------------


def ladder_cost_for(first_wave_usd: float, distance_pct: float, max_waves: int) -> float:
    """USD a FULL ladder costs at a HYPOTHETICAL first wave: ``fw · Σ (n+1)(1−d)ⁿ``.

    Same arithmetic as ``projected_ladder_cost``, which prices the ladder at the LIVE
    ``kss_first_wave_usd``. A settings endpoint has to judge the size being ASKED for, not the
    one already set, so it needs this form. Kept here, beside its sibling and inside the KSS
    layer, because it takes the strategy's SHAPE (spacing, wave count) — `app/capital.py` must
    never take a shape parameter, and `test_capital_scaling.py` enforces that on its public API.

    Mirrors the frozen pyramid math (quantity grows ``(n+1)×``, price decays ``(1−d)ⁿ``); a
    mirror can drift, so `tests/app/test_ladder_budget_invariant.py` pins it against
    ``projected_ladder_cost`` across the live parameter range. At the live shape (d=3.2%, 3
    waves) the multiple is ~5.6, matching the $221-$235 the book reserves per $40 wave.
    """
    return first_wave_usd * sum(
        (n + 1) * ((1 - distance_pct / 100.0) ** n) for n in range(max(0, max_waves))
    )


def affordable_max_waves(db: Session, distance_pct: float, configured: int) -> int:
    """Shorten the ladder to the longest one the account can actually FUND, never lengthen it.

    WHY THIS IS ALLOWED TO TOUCH SHAPE. ``docs/capital-scaling-policy.md`` §1 forbids deriving
    the strategy's shape from equity, because fitting shape to history is overfitting. §1.1
    (added 2026-09-21, approved by Kai) carves out this one exception, and it is deliberately
    narrow: an UPPER BOUND from arithmetic, never a backtest search for the "best" wave count.
    A 30-rung ladder at a $28 first wave costs $6,186; a $5,000 account simply cannot pay it,
    and that is a fact about the account, not a pattern found in prices.

    Measured (20 seeds, reserve gate, pessimistic bound, 427 liquid symbols, 2023-08..2026-07),
    at $5,000: 30 rungs ended below the starting capital on 15% of paths, worst path $4,590;
    10 rungs on 0% of paths, worst path $11,264, and a HIGHER median. At $200,000 the ranking
    inverts (30 rungs $396k vs 8 rungs $242k), which is why this only ever bites small accounts.

    ORDER MATTERS: the first wave is resolved FIRST, through ``capital_scale``, and this prices
    the ladder at that already-shrunken wave. Shrinking the wave is a pure SIZE change (always
    legal) and measured better than shortening — at $7,000, a $10 wave over 30 rungs beat a $28
    wave over 20 rungs on both median and ruin rate, because 47% of all profit historically came
    from rungs 13 and deeper and a smaller wave still reaches them. Only when the wave has
    already hit ``scan_min_notional`` and the ladder is STILL unaffordable does this shorten it.

    ``min_fundable_ladders = 0`` (the default) disables this entirely — today's behaviour.
    """
    from app.config import settings  # lazy, as everywhere else in this module

    n = settings.min_fundable_ladders
    if n <= 0 or configured <= 1:
        return configured
    from app import capital_scale  # lazy: capital_scale → risk → portfolio → models

    equity = capital_scale.anchored_equity(db)
    budget = equity * (100 - settings.equity_backup_pct) / 100.0
    per_ladder = budget / n
    if per_ladder <= 0:
        return configured
    first_wave = capital_scale.first_wave_usd(db).value
    for waves in range(configured, 0, -1):
        if ladder_cost_for(first_wave, distance_pct, waves) <= per_ladder:
            if waves < configured:
                audit.log(db, "capital_scale", "ladder_shortened", entity="scan_max_waves",
                          configured=configured, allowed=waves, equity=round(equity, 2),
                          per_ladder=round(per_ladder, 2), first_wave=round(first_wave, 4))
            return waves
    # Not even a single wave fits the per-ladder budget. Shortening further is meaningless, so
    # leave the configured shape alone and let the existing gates (`_can_open`, `_apply_cash_cap`)
    # refuse the open on their own terms rather than inventing a one-rung strategy here.
    audit.log(db, "capital_scale", "ladder_unaffordable", entity="scan_max_waves",
              configured=configured, equity=round(equity, 2), per_ladder=round(per_ladder, 2))
    return configured


def projected_ladder_cost(
    symbol: str,
    entry_price: float,
    distance_pct: float,
    max_waves: int,
    first_wave_usd: float | None = None,
) -> float:
    """USD a session's FULL DCA ladder would consume, from the frozen pyramid math:
    Σ over waves of (wave qty × wave price) via ``PyramidSession.estimate_total_cost``.

    This is the precise form of "first-wave size × số sóng × giá": it honours the
    geometric (n+1)× qty growth, the entry×(1−d)ⁿ price decay, and a wave-0 sizing. Used
    to (1) size a session's ``isolated_fund`` so the ladder never starves mid-way, and (2)
    budget the scanner open-gate against the real planned capital instead of a flat
    user-set ``scan_fund``.

    ``first_wave_usd`` (Fix A3, 2026-09-21): the wave the probed session will ACTUALLY be
    created with. Omitted (``None``) falls back to ``PyramidSession``'s own default — the
    LIVE ``settings.kss_first_wave_usd`` — which is only correct when capital scaling is
    off. A session opened with capital scaling on sizes its real rungs off
    ``capital_scale.first_wave_usd(db).value`` (`service.create_session` snapshots it onto
    the row), so a caller pricing the reservation MUST pass that same number here — every
    caller in `app/scanner.py` now does. Without it, a scaled wave of $30.80 or $40 prices
    a $28 ladder while the session it reserves for actually costs more, starving the last
    rungs the moment the two drift apart.
    """
    probe = PyramidSession(
        symbol=symbol,
        entry_price=entry_price,
        distance_pct=distance_pct,
        max_waves=max_waves,
        isolated_fund=1.0,  # dummy (>0 to pass validation); estimate_total_cost ignores it
        tp_pct=1.0,
        timeout_x_min=1.0,
        gap_y_min=0.0,
        first_wave_usd=first_wave_usd,
    )
    return probe.estimate_total_cost()


def projected_first_wave_cost(
    symbol: str,
    entry_price: float,
    distance_pct: float,
    max_waves: int,
    first_wave_usd: float | None = None,
) -> float:
    """USD wave 0 alone would consume — the FIRST order the venue will actually see.

    The exchange enforces minNotional per ORDER, not per ladder, and KSS splits the fund
    1:2:3:… so wave 0 is only about a tenth of a four-wave ladder. Sizing gates against the
    ladder therefore lets through sessions whose very first order the venue rejects (-1013),
    and such a session holds a concurrency slot forever without ever trading.

    ``first_wave_usd``: same Fix A3 override as ``projected_ladder_cost`` — pass the wave
    the session will actually open with (see that docstring).

    Same frozen probe as ``projected_ladder_cost`` so the two can never drift apart.
    """
    probe = PyramidSession(
        symbol=symbol,
        entry_price=entry_price,
        distance_pct=distance_pct,
        max_waves=max_waves,
        isolated_fund=1.0,  # dummy (>0 to pass validation); wave sizing ignores it
        tp_pct=1.0,
        timeout_x_min=1.0,
        gap_y_min=0.0,
        first_wave_usd=first_wave_usd,
    )
    wave0 = probe.generate_wave(0)
    return wave0.quantity * wave0.target_price


def create_session(db: Session, **params: Any) -> KssSession:
    """Validate params (via PyramidSession) and persist a PENDING session."""
    from app import capital_scale, costengine
    from app.config import settings

    note = params.pop("note", None)
    deadline_days = params.pop("deadline_days", settings.deadline_days)
    # Cost floor: never take profit on a gain that wouldn't clear 2x the highest
    # Binance fee. Raise tp_pct to the floor (the frozen TP math is left untouched).
    floor = costengine.min_profit_pct()
    if params.get("tp_pct", 0.0) < floor:
        logger.info(
            "tp_pct %.4f below profit floor %.4f%% — raising to floor",
            params.get("tp_pct"), floor,
        )
        params["tp_pct"] = floor
    # P1 Fix 2: snapshot the CURRENT global wave-0 sizing onto the session. isolated_fund is
    # reserved ONCE, against the pip_size in effect right now — a later edit to the global
    # must never re-price this session's remaining rungs (ETC#5). setdefault: a caller may
    # already have supplied one explicitly (none currently do, but this keeps the door open).
    # Capital scaling (Phase 2, app/capital_scale.py): resolved ONCE here too, at open, for the
    # same ETC#5 reason — a later equity move (or the anchor drifting) must never re-price a
    # session that already committed its ladder. Off (default) returns kss_first_wave_usd
    # unchanged.
    params.setdefault("first_wave_usd", capital_scale.first_wave_usd(db).value)
    # K3: the stop-loss is snapshotted at open for the same reason (ETC#5). The readers used to
    # fall back to the LIVE global when the column was 0, so every session (all stored 0)
    # followed the global retroactively - one lost runtime_config row and the 90s guard would
    # have market-sold every open session at -8%. 0 now means OFF for that session.
    params.setdefault("sl_pct", settings.sl_pct)
    PyramidSession(**params)  # raises ValueError on invalid params (strategy fields only)
    row = KssSession(status=SESSION_PENDING, note=note, deadline_days=deadline_days, **params)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def start_session(db: Session, session_id: int) -> dict:
    """Start a session: generate wave 0, queue it, persist ACTIVE state."""
    row = _get_row(db, session_id)
    if row.status != SESSION_PENDING:
        raise ValueError(f"Session {session_id} already started (status={row.status})")

    py = _to_pyramid(row)
    order_dict = py.start()
    if not order_dict:
        raise ValueError("Failed to start session (insufficient fund for wave 0?)")

    pending, risk_note = _queue(db, order_dict)
    _save_state(row, py)
    row.deadline_at = utcnow() + timedelta(days=row.deadline_days)
    db.add(
        KssWave(
            session_id=session_id,
            wave_num=0,
            quantity=order_dict["quantity"],
            target_price=order_dict["price"],
            status=WAVE_SENT,
            pending_order_id=pending.id,
        )
    )
    db.commit()
    return {
        "message": f"Session {session_id} started",
        "deadline_at": row.deadline_at.isoformat(),
        "pending_order_id": pending.id,
        "risk_note": risk_note,
        "order": {k: order_dict[k] for k in ("symbol", "side", "quantity", "price")},
    }


# --- Pyramid-UP lifecycle (docs/pyramid-up-plan.md) ----------------------
#
# Anti-martingale "scale into strength": the base wave (n=0, largest) fills at/near entry,
# add-ons (n>=1, strictly smaller) are ARMED conditional waves that only queue once the market
# clears their trigger price ABOVE entry. Parallel to the frozen DCA-down path above — never
# calls PyramidSession/on_fill (that builds a dip-buy ladder); pyramid.py is untouched.
#
# Defensive DCA + reversal-flip: every pyramid_up session ALSO gets ONE conditional wave BELOW
# entry (wave_num=DEFENSIVE_WAVE_NUM), at −kss_trail_arm_pct (symmetric with the +arm uptrend
# confirmation) and sized by settings.kss_first_wave_usd — no new config. If price rises, it
# never triggers (irrelevant while riding up). If price instead falls to it, it fills — averaging
# down once — and the session FLIPS to dca_down (reversal confirmed): the up-side pyramid is
# abandoned, the remaining up-adds are cancelled, and the session re-seeds a normal DCA-down
# ladder anchored at the new (post-fill) avg so it keeps averaging down from there.

DEFENSIVE_WAVE_NUM = -1


def _clamped_pyramid_up_knobs() -> dict:
    """Read the pyramid_up runtime knobs with the safety clamps the pure module trusts callers
    to apply: ``size_ratio`` in (0, 1) exclusive, ``max_adds`` in [0, pyramid_up.MAX_ADDS_CAP]."""
    from app.config import settings

    size_ratio = min(max(settings.pyramid_up_size_ratio, 1e-6), 1 - 1e-6)
    max_adds = max(0, min(settings.pyramid_up_max_adds, pyramid_up.MAX_ADDS_CAP))
    return {
        "step_pct": settings.pyramid_up_step_pct,
        "size_ratio": size_ratio,
        "max_adds": max_adds,
        "lock_pct": settings.pyramid_up_lock_pct,
    }


def create_pyramid_up_session(
    db: Session,
    *,
    symbol: str,
    entry_price: float,
    tp_pct: float,
    deadline_days: int,
    note: str | None = None,
) -> KssSession:
    """Validate + persist a PENDING Pyramid-UP session (sizes via ``pyramid_up.build_ladder``).

    Mirrors ``create_session``'s shape (PENDING row, started by ``start_pyramid_up_session``)
    but never touches ``PyramidSession`` — the ladder math is entirely ``pyramid_up.py``.
    ``isolated_fund`` = the projected full-pyramid cost (largest-first, so it never starves
    mid-way). The DCA-only columns (``distance_pct``/``max_waves``) are populated with the
    pyramid-up analogues (step_pct / total wave count) purely for display continuity — they are
    not read by any pyramid-up code path.
    """
    from app import capital_scale, costengine
    from app.config import settings
    from app.market import get_exchange_info

    knobs = _clamped_pyramid_up_knobs()
    floor = costengine.min_profit_pct()
    if tp_pct < floor:
        tp_pct = floor

    info = get_exchange_info(symbol)
    # Build the ladder once against the configured target fund (scan_fund — the same per-session
    # USD knob the DCA-down path reserves before computing its own real ladder cost) purely to
    # read off its actual (rounded) total cost for isolated_fund; start_pyramid_up_session rebuilds
    # the ladder fresh at start time against this isolated_fund.
    # max_session_deploy_usd must bound the ladder HERE: the base wave is a MARKET buy that never
    # passes _session_deploy_headroom (unlike every later rung), so an uncapped scan_fund deploys
    # in one shot (GIGGLE #11: $486 base on a $1k book). Resolved through capital_scale ONCE, at
    # open, for the same reason as isolated_fund itself — this bound is baked into the row below
    # and must never move under an already-open session.
    target_fund = settings.scan_fund
    deploy_cap = capital_scale.session_deploy_cap_usd(db).value
    if deploy_cap > 0:
        target_fund = min(target_fund, deploy_cap)
    ladder = pyramid_up.build_ladder(
        entry=entry_price, target_fund=target_fund, max_adds=knobs["max_adds"],
        step_pct=knobs["step_pct"], size_ratio=knobs["size_ratio"],
        step_size=info.get("stepSize", 0.00001), min_qty=info.get("minQty", 0.00001),
    )
    isolated_fund = sum(w.qty * w.trigger_price for w in ladder)
    if isolated_fund <= 0:
        raise ValueError(f"Invalid pyramid-up sizing for {symbol} (entry={entry_price})")

    row = KssSession(
        status=SESSION_PENDING,
        symbol=symbol,
        entry_price=entry_price,
        distance_pct=knobs["step_pct"],
        max_waves=knobs["max_adds"] + 1,
        isolated_fund=isolated_fund,
        tp_pct=tp_pct,
        timeout_x_min=float(deadline_days * 1440),
        gap_y_min=0.0,
        sl_pct=settings.sl_pct,  # disaster floor before the BE+ trail arms (no DCA-down to average)
        deadline_days=deadline_days,
        strategy_mode="pyramid_up",
        # P1 Fix 2: same snapshot as create_session, for consistency — pyramid_up's own ladder
        # math (pyramid_up.build_ladder above) never reads this column, but a session should
        # never carry a NULL "legacy" marker it wasn't actually legacy for. Capital scaling
        # (Phase 2): same resolve-once-at-open call as create_session.
        first_wave_usd=capital_scale.first_wave_usd(db).value,
        note=note,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def start_pyramid_up_session(db: Session, session_id: int) -> dict:
    """Start a Pyramid-UP session: queue the BASE wave (n=0) as a MARKETABLE BUY (fills now,
    like the manual take-profit/dynamic-exit MARKET orders), and persist every add-on (n>=1) as
    an ARMED ``KssWave`` row (``status=WAVE_ARMED``, ``target_price``=trigger) — NOT a standing
    buy-limit (a buy-limit above market would be immediately marketable and fill at once)."""
    from app.market import get_exchange_info

    row = _get_row(db, session_id)
    if row.status != SESSION_PENDING:
        raise ValueError(f"Session {session_id} already started (status={row.status})")
    if row.strategy_mode != "pyramid_up":
        raise ValueError(f"Session {session_id} is not a pyramid_up session")

    knobs = _clamped_pyramid_up_knobs()
    info = get_exchange_info(row.symbol)
    # build_ladder solves base_qty internally from target_fund=row.isolated_fund (the same
    # full-pyramid cost computed at create time), so the ladder approximates that reservation.
    ladder = pyramid_up.build_ladder(
        entry=row.entry_price, target_fund=row.isolated_fund, max_adds=knobs["max_adds"],
        step_pct=knobs["step_pct"], size_ratio=knobs["size_ratio"],
        step_size=info.get("stepSize", 0.00001), min_qty=info.get("minQty", 0.00001),
    )
    if not ladder:
        raise ValueError(f"Failed to build pyramid-up ladder for session {session_id}")

    base = ladder[0]
    pending, risk_note = _queue(db, {
        "symbol": row.symbol, "side": "BUY", "quantity": base.qty, "price": 0.0,
        "order_type": "MARKET", "source_ref": f"pyramid:{row.id}:wave:0",
        "strategy_name": f"PyramidUp_{row.symbol}",
        "note": "Pyramid-UP base wave (market)",
    })
    db.add(KssWave(
        session_id=session_id, wave_num=0, quantity=base.qty, target_price=row.entry_price,
        status=WAVE_SENT, pending_order_id=pending.id,
    ))
    for add in ladder[1:]:
        db.add(KssWave(
            session_id=session_id, wave_num=add.n, quantity=add.qty,
            target_price=add.trigger_price, status=WAVE_ARMED,
        ))

    # ONE defensive DCA rung BELOW entry (reversal-flip, docs §"defensive DCA"): placed at
    # −kss_trail_arm_pct, SYMMETRIC with the up-side arm (+kss_trail_arm_pct confirms the uptrend →
    # arm trailing; −kss_trail_arm_pct confirms a reversal → flip to dca_down). Reuses the existing
    # arm knob (no new config) AND avoids a hair-trigger: a 1.5% DCA-spacing rung would flip on
    # ordinary intraday noise, abandoning the momentum thesis on every minor dip. If the market
    # falls to it, _maybe_queue_pyramid_defensive fills it and the session flips to dca_down (see
    # _handle_pyramid_up_fill).
    #
    # Sizing (fixed post-ZBT #570): NOT a flat kss_first_wave_usd — that over-averages exactly when
    # the momentum thesis is failing (a shrunk base wave got a full-fat defensive, 3.2x its size).
    # Size by COST relative to the ACTUAL base wave, capped at the session's remaining
    # max_session_deploy_usd headroom, so a filled defensive can never blow past what the base
    # itself deployed nor the per-session deploy cap.
    from app.config import settings

    defensive_price = round(
        row.entry_price * (1 - settings.kss_trail_arm_pct / 100.0),
        pyramid_up.price_precision(row.entry_price),
    )
    step_size = info.get("stepSize", 0.00001)
    min_qty = info.get("minQty", 0.00001)
    base_wave_cost = base.qty * row.entry_price
    headroom = _session_deploy_headroom(db, session_id, 0.0)
    defensive_target_cost = min(base_wave_cost, headroom)
    defensive_qty = pyramid_up._round_qty(
        defensive_target_cost / defensive_price if defensive_price > 0 else 0.0,
        step_size, min_qty,
    )
    defensive_cost = defensive_qty * defensive_price
    # Tolerance = one stepSize rounding increment (the max _round_qty can overshoot the raw target
    # by) so an exact-fit rung isn't spuriously omitted by float/rounding noise at the boundary.
    tolerance = max(defensive_price * step_size, 1e-6)
    if defensive_price <= 0 or defensive_cost > headroom + tolerance:
        # Even a minQty-floored rung would breach the remaining deploy headroom — a session that
        # cannot fit even a minimal averaging buy should ride the hard SL, not over-deploy.
        audit.log(db, "kss", "pyramid_defensive_omitted_no_headroom", entity=f"kss:{row.id}",
                  symbol=row.symbol, base_wave_cost=round(base_wave_cost, 2),
                  headroom=round(headroom, 2) if headroom != float("inf") else headroom,
                  defensive_cost=round(defensive_cost, 2))
        defensive_qty = 0.0
    else:
        db.add(KssWave(
            session_id=session_id, wave_num=DEFENSIVE_WAVE_NUM, quantity=defensive_qty,
            target_price=defensive_price, status=WAVE_ARMED,
        ))
        # N2: reserve the defensive's cost in isolated_fund too — the up-ladder-only reservation
        # computed at create time (create_pyramid_up_session) never accounted for it, so a filled
        # defensive could silently push total_cost past the session's own reservation.
        row.isolated_fund += defensive_cost

    row.status = SESSION_ACTIVE
    row.started_at = utcnow()
    row.deadline_at = utcnow() + timedelta(days=row.deadline_days)
    db.commit()
    audit.log(db, "kss", "pyramid_up_started", entity=f"kss:{row.id}", symbol=row.symbol,
              base_qty=round(base.qty, 8), adds=len(ladder) - 1,
              defensive_price=defensive_price, defensive_qty=defensive_qty)
    return {
        "message": f"Session {session_id} started (pyramid_up)",
        "deadline_at": row.deadline_at.isoformat(),
        "pending_order_id": pending.id,
        "risk_note": risk_note,
        "order": {"symbol": row.symbol, "side": "BUY", "quantity": base.qty, "price": 0.0},
    }


def adopt_position_into_kss(
    db: Session,
    symbol: str,
    held_qty: float,
    avg_price: float,
    current_price: float,
    *,
    note: str = "opus-rescue",
) -> KssSession:
    """
    Wrap an ALREADY-HELD position into an ACTIVE KSS session (OPUS 3h rescue, docs §5).

    Reuses the frozen pyramid math: seed wave 0 as *filled* with the held qty/avg (no new
    buy), then let on_fill() queue the next DCA wave and persist state. From here the normal
    KSS rules (DCA ladder, SL/trailing, TP, deadline) govern the losing trade.

    K-1: at most one ACTIVE KSS session per symbol (one owner → session avg == the symbol
    Position avg → no 'take-profit that realizes a loss'). If this coin already has an owner,
    fold the rescued lot into it (`_merge_rescue`) instead of opening a parallel session.
    """
    from app.config import settings

    existing = (
        db.query(KssSession)
        .filter(KssSession.symbol == symbol, KssSession.status == SESSION_ACTIVE)
        .order_by(KssSession.created_at.asc())
        .first()
    )
    if existing is not None:
        return _merge_rescue(db, existing, held_qty, avg_price, current_price, note=note)

    # NOTE (2026-09-21 round-2): a rescue of an ALREADY-HELD position is PROTECTION (it attaches
    # SL/TP/deadline to capital already at risk), not a new entry — the asset guard must never
    # strand a losing position with no exit, so it does NOT apply here. The entry-only guard for
    # OPUS instead lives where NEW risk is actually created: the BUY intent in
    # app.orchestrator.policy (apply_intents / _open).
    held_notional = max(held_qty * avg_price, 0.0)
    row = create_session(
        db,
        symbol=symbol,
        entry_price=avg_price,
        distance_pct=settings.scan_distance_pct,
        max_waves=settings.scan_max_waves,
        # room for the held lot plus a bounded DCA-down budget
        isolated_fund=held_notional + settings.scan_fund,
        tp_pct=settings.scan_tp_pct,
        timeout_x_min=float(settings.deadline_days * 1440),
        gap_y_min=0.0,
        deadline_days=settings.deadline_days,
        note=note,
    )

    py = _to_pyramid(row)
    py.start()  # marks ACTIVE + appends wave 0 as "sent" (we do NOT queue this buy)
    result = py.on_fill(0, held_qty, avg_price, current_market_price=current_price)
    _save_state(row, py)
    row.deadline_at = utcnow() + timedelta(days=row.deadline_days)
    row.last_fill_at = utcnow()

    db.add(
        KssWave(
            session_id=row.id, wave_num=0, quantity=held_qty,
            target_price=avg_price, status=WAVE_FILLED,
            filled_qty=held_qty, filled_price=avg_price, filled_at=utcnow(),
        )
    )
    # If the strategy wants the next DCA wave, queue it like a normal fill would — unless the
    # rung is at/below the SL (dead: the SL would exit before it could fill).
    if result.get("action") == "next_wave":
        nwn = int(result["order"]["source_ref"].split(":")[-1])
        if not _queue_wave_if_above_sl(db, py, row.id, symbol, result["order"]):
            row.current_wave = nwn - 1  # frozen on_fill advanced it; nothing was queued
    elif result.get("action") == "tp_triggered":
        if _tp_clears_cost(db, row.symbol, current_price):
            _queue(db, result["order"])
        else:
            row.status = SESSION_ACTIVE  # K-2 defer on adoption

    db.commit()
    audit.log(db, "opus", "kss_rescue", entity=f"kss:{row.id}", symbol=symbol,
              held_qty=held_qty, avg=avg_price)
    return row


def _merge_rescue(
    db: Session, row: KssSession, held_qty: float, avg_price: float, current_price: float,
    *, note: str,
) -> KssSession:
    """
    Fold an OPUS-rescued lot into an EXISTING active session (K-1: one owner per coin).

    Appends the held lot as a final filled wave so the frozen `on_fill` recomputes the
    session avg/cost over the whole inventory. The ladder is capped at this wave so no new
    DCA buy is queued — from here the session's TP/SL/deadline manage the combined position.
    Avoids the parallel-session bug where two sessions split one symbol's Position (blended
    cost basis → a 'take-profit' that realises a loss).
    """
    py = _to_pyramid(row)
    wave_num = max((w.wave_num for w in py.waves), default=-1) + 1
    py.max_waves = wave_num + 1  # cap so on_fill records the fill but queues nothing further
    py.isolated_fund += max(held_qty * avg_price, 0.0)  # room for the merged notional
    py.waves.append(
        WaveInfo(wave_num=wave_num, quantity=held_qty, target_price=avg_price, status="sent")
    )
    py.on_fill(wave_num, held_qty, avg_price, current_market_price=current_price)
    if py.status == PyramidSessionStatus.TP_TRIGGERED:
        # A merge must never auto-sell; let the scheduler's K-2-guarded TP decide next tick.
        py.status = PyramidSessionStatus.ACTIVE
    _save_state(row, py)
    row.max_waves = py.max_waves
    row.isolated_fund = py.isolated_fund
    row.last_fill_at = utcnow()
    db.add(
        KssWave(
            session_id=row.id, wave_num=wave_num, quantity=held_qty,
            target_price=avg_price, status=WAVE_FILLED,
            filled_qty=held_qty, filled_price=avg_price, filled_at=utcnow(),
        )
    )
    db.commit()
    audit.log(db, "opus", "kss_rescue_merge", entity=f"kss:{row.id}", symbol=row.symbol,
              held_qty=held_qty, avg=avg_price, note=note)
    return row


def handle_fill_event(
    db: Session, source_ref: str, filled_qty: float, filled_price: float
) -> dict | None:
    """
    KSS hook invoked by orders.approve_order after a KSS-sourced order fills.

    source_ref formats:
      pyramid:{id}:wave:{n}  -> wave fill -> maybe queue next wave / trigger TP
      pyramid:{id}:tp        -> TP sell filled -> session COMPLETED
      pyramid:{id}:stop      -> live-native resting stop filled -> session COMPLETED (a v2
                                take-profit-then-trail stop can only fire at/above the TP
                                target, so this is a PROFITABLE exit — same branch as tp,
                                see app.kss.service._maintain_live_stop)
      pyramid:{id}:manual_tp -> the "chốt lời ngay" button's sell filled -> session COMPLETED
                                (same branch as tp: a voluntary exit, so no re-entry cooldown)
    """
    parts = source_ref.split(":")
    if len(parts) < 3 or parts[0] != "pyramid":
        return None
    session_id = int(parts[1])
    row = db.get(KssSession, session_id)
    if row is None:
        return None

    # TP sell, the live-native resting stop's fill (task 1.10), or the manual take-profit button's
    # sell — all end the session the SAME way (never a re-entry cooldown; that is only for a risk
    # or deadline exit below). `manual_tp` used to match nothing here and crash on parts[3].
    # Under the resting model an ACTIVE session has its exit AND its unfilled DCA rungs on the
    # book at once, so two things matter here that did not under the legacy model.
    if parts[2] in {"tp", "stop", "manual_tp"}:
        label = {"tp": "TP", "stop": "stop", "manual_tp": "manual TP"}[parts[2]]
        reason_kind = {"tp": "take-profit", "stop": "stop",
                       "manual_tp": "manual take-profit"}[parts[2]]
        # A PARTIAL fill does not end anything. A resting maker exit in a thin book fills in
        # pieces routinely, and completing on the first piece abandoned the rest of the
        # position with no managed exit at all.
        remaining = row.total_filled_qty - filled_qty
        if remaining > 1e-9 and not _remainder_is_unsellable(row, remaining, filled_price):
            row.total_filled_qty = remaining
            row.total_cost = max(row.total_cost - filled_qty * row.avg_price, 0.0)
            db.commit()
            return {"action": f"partial_{parts[2]}",
                    "message": f"Session {session_id}: {label} filled {filled_qty:g}, {remaining:g} still held"}
        if remaining > 1e-9:
            # A sliver the venue itself will not accept. It is written off here rather than
            # carried, because carrying it is what produced order 118 (FIL session 35, live):
            # the session stayed ACTIVE holding 0.0034 FIL ≈ $0.0027, the trailing channel duly
            # fired an exit on it, the exchange rejected the size, and the retry re-alerted on
            # every restart. See _remainder_is_unsellable for why this does not gate an exit.
            audit.log(db, "kss", "dust_writeoff", entity=f"session:{session_id}",
                      symbol=row.symbol, qty=remaining,
                      notional=round(remaining * (filled_price or row.avg_price or 0.0), 6))
        row.status = SESSION_COMPLETED
        # Take the rest of the ladder OFF the exchange, or a completed session leaves live BUY
        # rungs resting: they lock quote balance, and if the market later dips to one it buys
        # into a position with no session, no ladder and no take-profit — the orphan pattern
        # behind much of our realised loss. (The risk-exit branch below needs this too; an
        # earlier version of this comment claimed otherwise and was wrong.)
        _cancel_pending_waves(db, session_id, f"{reason_kind} filled (ladder cancelled)")
        db.commit()
        return {"action": "completed", "message": f"Session {session_id} completed ({label} filled)"}

    # Stop-loss / trailing-stop sells terminate the session as STOPPED. ("trail_sl" is the dynamic
    # trailing exit — previously missing here, so a dynamic trail set NO re-entry cooldown.)
    if parts[2] in {"sl", "trailing", "trail_sl", "deadline"}:
        row.status = SESSION_STOPPED
        # Take the ladder off the exchange, same as the TP branch above. This is the more
        # dangerous of the two: a stop fires in a FALLING market, so the resting BUY rungs
        # just below the price are the ones about to be hit — we would sell to cap the loss
        # and have the venue buy us straight back in, unmanaged, into the fall.
        _cancel_pending_waves(db, session_id, f"{parts[2]} exit filled (ladder cancelled)")
        # Record a re-entry cooldown so the scanner doesn't immediately re-open the symbol it
        # just sold. A risk exit (sl/trailing) stamps the short `stop_cooldown:` key. A deadline
        # close stamps its OWN key with its own, longer window (`deadline_cooldown_min`): it is a
        # calendar exit — the coin sat for the whole deadline without recovering — and sharing
        # the stop key would tie the two durations together and let the scanner buy it straight
        # back as soon as the stop window lapsed. tp/stop (profitable exits) set neither.
        if parts[2] in {"sl", "trailing", "trail_sl", "deadline"}:
            from app import runtime

            key = "deadline_cooldown" if parts[2] == "deadline" else "stop_cooldown"
            runtime.set(db, f"{key}:{row.symbol}", utcnow().isoformat())
        db.commit()
        return {"action": parts[2], "message": f"Session {session_id} stopped ({parts[2]})"}

    wave_num = int(parts[3])

    # Mark the filled wave row.
    wave_row = _wave_row(db, session_id, wave_num)
    if wave_row:
        # A venue order fills in pieces and each call brings only the new one, so the wave's figure
        # is the sum of its booked fills. Overwriting left the rung recorded at its LAST piece,
        # under `kss_partial_rung_min_pct`, and cost the session that rung's take-profit step.
        # Read from the Fill rows (committed before this hook) rather than added to the previous
        # value: calling this twice for one fill can then never inflate the rung.
        wave_qty, wave_price = filled_qty, filled_price
        pieces = db.query(Fill.quantity, Fill.price).filter(
            Fill.source_ref == source_ref, Fill.side == "BUY")
        if wave_row.pending_order_id is not None:
            pieces = pieces.filter(Fill.pending_order_id == wave_row.pending_order_id)
        booked = pieces.all()
        if len(booked) > 1:
            wave_qty = sum(q for q, _ in booked)
            wave_price = sum(q * p for q, p in booked) / wave_qty
            if (wave_row.status == WAVE_SENT and wave_row.pending_order_id is not None
                    and wave_qty - filled_qty > 1e-9):
                # Nothing of this rung ever reached the session, yet earlier pieces are booked:
                # their hook was lost. Marking the wave filled below would hide them for good.
                logger.error("%s: applying lost earlier pieces with this one (%s, not %s)",
                             source_ref, wave_qty, filled_qty)
                filled_qty, filled_price = wave_qty, wave_price
        wave_row.status = WAVE_FILLED
        wave_row.filled_qty = wave_qty
        wave_row.filled_price = wave_price
        wave_row.filled_at = utcnow()

    if row.strategy_mode == "pyramid_up":
        result = _handle_pyramid_up_fill(db, row, wave_num, filled_qty, filled_price)
        db.commit()
        return result

    py = _to_pyramid(row)
    result = py.on_fill(wave_num, filled_qty, filled_price)
    _save_state(row, py)

    if result.get("action") == "next_wave":
        if not _queue_wave_if_above_sl(db, py, session_id, row.symbol, result["order"]):
            row.current_wave = wave_num  # frozen on_fill advanced it; nothing was queued
    elif result.get("action") == "tp_triggered":
        _handle_tp_triggered(db, row, result)
    elif result.get("reason") == "insufficient_fund":
        # ATOM#16: on_fill declined to queue the full-size next wave (isolated_fund exhausted,
        # sometimes by pennies). Try a SHRUNK rung at the SAME price before giving up — the
        # owner's call is to spend what the ladder actually reserved, never top it up. Only
        # when that too is impossible (below minQty/minNotional, or refused by the SL/deploy-
        # cap walls) does this fall back to the original dead-ladder audit (P1 Fix 4).
        next_wave = py.generate_wave(result["wave_num"])
        if not _try_partial_rung(db, py, row, next_wave):
            _audit_insufficient_fund(db, row, result)

    db.commit()
    return result


def replay_lost_fill_hooks(db: Session) -> list[int]:
    """Give an ACTIVE session the wave fills its hook never received. Returns the order ids healed.

    A Fill is committed BEFORE `handle_fill_event` runs, so a hook that raised (or a process that
    died between the two) left the coins in the book and a session that still says it holds
    nothing: no take-profit, no stop, no deadline SELL (all of them skip quantity 0), and the
    orphan sweep refuses the whole symbol because it cannot subtract against such a session. Those
    coins were never sold.

    The pre-fill state is the idempotency key: the hook's first act is to mark the wave FILLED, in
    the same transaction as the session totals, so a wave still `sent` whose order has fills has
    had NONE of them applied, and one replayed here can never match again. The order's execution
    slot is held meanwhile, so a hook that is merely still running on another thread is left alone.

    Lost exit SELLs, and a later piece of a rung that is already FILLED, follow in
    `_replay_failed_hooks` and `_close_sessions_sold_flat`. All three act only on evidence a
    healthy book never has.
    """
    waves = (
        db.query(KssWave.id, KssWave.session_id, KssWave.wave_num, KssWave.pending_order_id)
        .join(KssSession, KssSession.id == KssWave.session_id)
        .filter(KssSession.status == SESSION_ACTIVE, KssWave.status == WAVE_SENT)
        .order_by(KssWave.session_id, KssWave.wave_num)
        .all()
    )
    healed: list[int] = []
    for wave_id, session_id, wave_num, order_id in waves:
        ref = f"pyramid:{session_id}:wave:{wave_num}"
        fills = db.query(Fill).filter(Fill.source_ref == ref, Fill.side == "BUY",
                                      Fill.pending_order_id.isnot(None))
        if order_id is None:  # a legacy wave row that never recorded its order
            last = fills.order_by(Fill.id.desc()).first()
            order_id = last.pending_order_id if last is not None else None
        fills = fills.filter(Fill.pending_order_id == order_id)
        if order_id is None or fills.first() is None:
            continue  # simply not filled yet — the ordinary case
        try:
            with orders._execution_slot(order_id):
                row, wave = db.get(KssSession, session_id), db.get(KssWave, wave_id)
                db.refresh(row)
                db.refresh(wave)
                if row.status != SESSION_ACTIVE or wave.status != WAVE_SENT:
                    continue  # the hook finished while we were looking
                booked = fills.all()
                qty = sum(f.quantity for f in booked)
                if qty <= 0:
                    continue
                price = sum(f.quantity * f.price for f in booked) / qty
                logger.error("replaying lost fill hook: %s, order %s, %s @ %s",
                             ref, order_id, qty, price)
                handle_fill_event(db, ref, qty, price)
                audit.log(db, "kss", "fill_hook_replayed", entity=f"kss:{session_id}",
                          symbol=row.symbol, wave=wave_num, order_id=order_id, qty=qty, price=price)
                db.commit()
                healed.append(order_id)
        except Exception:  # one sick session must not keep the others stranded
            db.rollback()
            logger.exception("fill-hook replay failed for %s (order %s)", ref, order_id)
    healed += _replay_failed_hooks(db)
    healed += _close_sessions_sold_flat(db)
    return healed


# How far back a `fill_hook_failed` row is looked for. Bounded so that the guard's query stays an
# index range on a large audit log; the replay runs every 90s, so a row this old is a sick one.
_HOOK_REPLAY_WINDOW = timedelta(days=3)
_PROFIT_EXITS = frozenset({"tp", "stop", "manual_tp"})
_RISK_EXITS = frozenset({"sl", "trailing", "trail_sl", "deadline"})


def _replay_failed_hooks(db: Session) -> list[int]:
    """Re-deliver what a ``fill_hook_failed`` row says was lost: an exit SELL, or a later piece of
    a rung whose first piece did arrive. No such row, nothing to do.

    A lost take-profit left the session ACTIVE on coins already sold: its rungs bought again on
    the way down and a second full-size SELL was booked against the smaller position.

    Applied at most once. A BUY compares the wave's figure with its booked fills (the hook writes
    both in one commit, so equal means it did arrive). A SELL has no such figure: its audit row
    naming the failure is flushed first and commits together with the session."""
    since = utcnow() - _HOOK_REPLAY_WINDOW
    failed = (db.query(AuditLog)
              .filter(AuditLog.created_at >= since, AuditLog.action == "fill_hook_failed")
              .order_by(AuditLog.id).all())
    if not failed:
        return []
    done = set()
    for (raw,) in db.query(AuditLog.detail).filter(AuditLog.created_at >= since,
                                                   AuditLog.action == "fill_hook_replayed"):
        done.add(json.loads(raw or "{}").get("failed_row"))

    healed: list[int] = []
    for failed_id, entity, raw in [(f.id, f.entity, f.detail) for f in failed]:
        if failed_id in done:
            continue
        try:
            d = json.loads(raw or "{}")
            ref, qty, price = str(d["source_ref"]), float(d["qty"]), float(d["price"])
            order_id, parts = int(str(entity).split(":")[1]), ref.split(":")
            with orders._execution_slot(order_id):
                row = db.get(KssSession, int(parts[1]))
                if row is None:
                    continue
                db.refresh(row)
                if parts[2] == "wave":
                    missing = _lost_later_piece(db, row, int(parts[3]), order_id)
                    if missing is None:
                        continue
                    qty, price = missing
                elif parts[2] in _PROFIT_EXITS:
                    if row.status not in (SESSION_ACTIVE, SESSION_TP_TRIGGERED):
                        continue  # ended some other way: history is not rewritten
                elif parts[2] in _RISK_EXITS:
                    # Usually STOPPED already (set when the exit was queued); what is missing then
                    # is the re-entry cooldown.
                    if row.status not in (SESSION_ACTIVE, SESSION_TP_TRIGGERED, SESSION_STOPPED):
                        continue
                else:
                    continue
                _redeliver(db, row, ref, order_id, qty, price, failed_row=failed_id)
                healed.append(order_id)
        except Exception:  # one sick row must not keep the others stranded
            db.rollback()
            logger.exception("fill-hook replay failed for audit row %s", failed_id)
    return healed


def _redeliver(db: Session, row: KssSession, ref: str, order_id: int | None, qty: float,
               price: float, **why: Any) -> None:
    """Call the hook again with its audit row in the SAME commit (`handle_fill_event`'s own)."""
    logger.error("replaying lost fill hook: %s, order %s, %s @ %s", ref, order_id, qty, price)
    audit.log(db, "kss", "fill_hook_replayed", entity=f"kss:{row.id}", symbol=row.symbol,
              source_ref=ref, order_id=order_id, qty=qty, price=price, **why)
    handle_fill_event(db, ref, qty, price)
    db.commit()


def _lost_later_piece(db: Session, row: KssSession, wave_num: int,
                      order_id: int) -> tuple[float, float] | None:
    """``(qty, price)`` booked for this rung's order but never applied to the session, or None.
    A wave still `sent` is `replay_lost_fill_hooks`' own case (it applies the whole rung)."""
    wave = _wave_row(db, row.id, wave_num)
    if (row.status != SESSION_ACTIVE or wave is None or wave.status != WAVE_FILLED
            or wave.pending_order_id != order_id):
        return None
    db.refresh(wave)
    booked = db.query(Fill.quantity, Fill.price).filter(
        Fill.pending_order_id == order_id, Fill.side == "BUY").all()
    applied = wave.filled_qty or 0.0
    qty = sum(q for q, _ in booked) - applied
    if qty <= 1e-9 * max(1.0, applied):
        return None
    return qty, (sum(q * p for q, p in booked) - applied * (wave.filled_price or 0.0)) / qty


def _close_sessions_sold_flat(db: Session) -> list[int]:
    """The same loss without an audit row: the process died between the SELL and its hook.

    Evidence: an ACTIVE session claims coins, its symbol's position is empty, and the last fill of
    that symbol is this session's own exit. Emptied any other way (a sale by hand, a write-off) it
    is not a lost hook and is left as it was."""
    from app.models import Position

    healed: list[int] = []
    rows = (
        db.query(KssSession.id, KssSession.symbol)
        .outerjoin(Position, Position.symbol == KssSession.symbol)
        .filter(KssSession.status == SESSION_ACTIVE, KssSession.total_filled_qty > 0,
                (Position.id.is_(None)) | (Position.quantity <= 0))
        .all()
    )
    for session_id, symbol in rows:
        last = db.query(Fill).filter(Fill.symbol == symbol).order_by(Fill.id.desc()).first()
        parts = str(last.source_ref or "").split(":") if last is not None else []
        if (last is None or last.side != "SELL" or last.pending_order_id is None
                or parts[:2] != ["pyramid", str(session_id)]
                or len(parts) != 3 or parts[2] not in _PROFIT_EXITS | _RISK_EXITS):
            continue
        order_id, ref, price = last.pending_order_id, last.source_ref, last.price
        try:
            with orders._execution_slot(order_id):
                row = db.get(KssSession, session_id)
                db.refresh(row)
                if row.status != SESSION_ACTIVE or row.total_filled_qty <= 0:
                    continue  # the hook finished while we were looking
                # Everything it claims is gone, whatever part of it this one fill was.
                _redeliver(db, row, ref, order_id, row.total_filled_qty, price, flat=True)
                healed.append(order_id)
        except Exception:
            db.rollback()
            logger.exception("could not close session %s (%s), sold flat", session_id, symbol)
    return healed


def _audit_insufficient_fund(db: Session, row: KssSession, result: dict) -> None:
    """Audit a dead ladder (on_fill couldn't afford the next wave) — at MOST ONCE per
    (session, wave). Without the dedupe, the same starved wave would re-audit every time the
    fill/manage path re-evaluates it (the frozen on_fill logs the SAME warning every cycle —
    see pyramid.py), flooding the trail with duplicates of one dead rung. A NEW wave number
    (once the ladder actually advances) always gets its own fresh audit."""
    wave_num = result.get("wave_num")
    if wave_num is None:
        return
    entity = f"kss:{row.id}"
    existing = (
        db.query(AuditLog)
        .filter(AuditLog.action == "insufficient_fund", AuditLog.entity == entity)
        .all()
    )
    for a in existing:
        try:
            detail = json.loads(a.detail or "{}")
        except (TypeError, ValueError):
            continue
        if detail.get("wave") == wave_num:
            return  # already audited this exact (session, wave) shortfall
    audit.log(db, "kss", "insufficient_fund", entity=entity, symbol=row.symbol,
              wave=wave_num, need=round(result.get("need", 0.0), 4),
              remaining=round(result.get("remaining", 0.0), 4))


def _floor_to_step(value: float, step: float) -> float:
    """Quantize *value* DOWN to a multiple of *step* (Decimal-based — no binary-float drift),
    tolerant of binary-float NOISE at the boundary (INJ session 18, live: a position holding
    ``8.06 + 16.13`` INJ is ``24.189999999999998`` in binary float, not the mathematically
    exact ``24.19`` — INJ's real stepSize IS ``0.01``, so ``24.19`` is perfectly step-legal and
    the venue had already accepted an order of exactly that size for this position. Strict
    flooring rounded that down a WHOLE step to ``24.18``, stranding the 0.01 residue below
    minNotional once the TP filled — the shape behind this book's orphan sweeps).

    A value within a RELATIVE epsilon (``1e-9 * max(1, |value|)`` — scaled to the value's own
    magnitude, not a fixed absolute one, so it catches noise at any size without ever mistaking
    a genuine shortfall for it) of the NEXT step boundary snaps UP to that boundary instead of
    flooring a whole step down. A value that is truly below the boundary by more than noise —
    including the ordinary case of "doesn't reach the next step at all" — still floors DOWN
    exactly as before; callers that rely on strict flooring (``_try_partial_rung``'s
    ``reserved_fund / price`` sizing, Fix 1) keep working because a real shortfall is never
    noise-scale. ``step<=0`` is treated as "no snapping" (value returned unchanged)."""
    if step <= 0 or value <= 0:
        return max(value, 0.0)
    step_d = Decimal(str(step))
    value_d = Decimal(str(value))
    floor_units = (value_d / step_d).to_integral_value(rounding=ROUND_DOWN)
    remainder = value_d - floor_units * step_d
    epsilon = Decimal(str(1e-9 * max(1.0, abs(value))))
    if step_d - remainder <= epsilon:
        floor_units += 1
    return float(floor_units * step_d)


def _remainder_is_unsellable(row: KssSession, remaining: float, price: float | None) -> bool:
    """True when the venue itself would refuse a SELL of *remaining* — the position is finished
    and what is left is arithmetic, not money.

    THIS DOES NOT GATE AN EXIT. Nothing sellable is abandoned: the test is precisely "no legal
    order of this size exists". Binance takes a spot BUY's commission out of the ASSET, so a
    filled position is almost never step-legal — 51.07 FIL requested arrives as 50.993395, the
    take-profit can only offer 50.99, and 0.003395 FIL (≈ $0.0027) is left behind FOREVER. Until
    this check existed the session stayed ACTIVE holding that sliver: the trailing channel fired
    an exit on it (live order 118), the venue rejected the size, and the retry re-alerted on
    every restart. The alternative to writing it off is not "sell it later" — it is an immortal
    session generating orders that can never be placed.

    Two independent walls, and BOTH must agree, so a failed exchange-info lookup can never write
    off real value:
      1. Size belt — the remainder must be under 1% of what the session actually filled. A true
         rounding sliver is orders of magnitude below that (FIL: 0.0067%), while a genuine
         partial fill of a resting maker exit is a real slice and must stay ACTIVE.
      2. Venue floors — below minQty, or below one stepSize (no legal quantity exists at all),
         or below minNotional.
    """
    if remaining <= 0:
        return True
    original = row.total_filled_qty or 0.0
    if original > 0 and remaining > 0.01 * original:
        return False                      # a real slice: this is a partial fill, not dust

    from app.market import get_exchange_info

    info = get_exchange_info(row.symbol) or {}
    min_qty = float(info.get("minQty") or 0.0)
    step = float(info.get("stepSize") or 0.0)
    min_notional = float(info.get("minNotional") or 0.0)
    px = price or row.avg_price or 0.0
    if min_qty and remaining < min_qty:
        return True
    if step and _floor_to_step(remaining, step) <= 0:
        return True
    return bool(min_notional and px > 0 and remaining * px < min_notional)


def _try_partial_rung(
    db: Session, py: PyramidSession, row: KssSession, next_wave: WaveInfo
) -> bool:
    """ATOM#16 / kss_partial_last_rung_enabled: when the full-size geometric rung
    ``next_wave`` does not fit the session's ``remaining_fund``, queue a rung at the SAME
    ``next_wave.target_price`` with a REDUCED quantity sized to spend exactly what remains,
    instead of leaving the ladder with no rung at all. Returns True iff a (partial) rung was
    queued; the caller falls back to the ordinary ``insufficient_fund`` audit on False.

    Quantity is the largest step-legal amount whose notional clears BOTH the symbol's minQty
    (reused from ``py`` — the SAME ``_min_qty``/``_step_size`` the session's own
    ``PyramidSession`` already loaded via ``get_exchange_info`` in ``__post_init__``, no extra
    exchange-info round trip) and ``settings.scan_min_notional`` — the project's own dust
    floor, which is what a shrunk BUY is actually checked against elsewhere in this codebase
    (``orders._apply_cash_cap``, the scanner's ``_first_wave_too_small``: "the venue would
    reject it"). The venue's raw NOTIONAL filter is enforced separately and unconditionally at
    live placement time (``execution.round_to_filters``), live-only — this is a pre-flight
    floor, not a bypass of it.

    Price is passed through UNCHANGED as the input to ``_queue_wave_if_above_sl`` — exactly
    like a full-size rung already does — so the existing SL-floor / deploy-cap / dedupe walls
    and the pre-existing anchor-to-market safety net (``_anchor_dca_price``, which only ever
    lowers a rung, never raises it above ``next_wave.target_price``) apply identically. If that
    path refuses the shrunk rung, nothing is queued and this returns False — no retry around it.

    Two gaps between "sized" and "actually paid" are closed here, not one. The ANCHORING half
    is closed by sizing against the anchored price below, not the raw geometric one (see the
    comment on ``price``). The TICK half — ``execution.round_to_filters`` quantises price
    ``ROUND_HALF_UP`` at live placement, so a BUY can rest up to a half tick ABOVE the price
    this function sized its quantity against (ATOM session 16, live: anchored 1.39055558,
    resting venue price 1.39100000, tick 0.001) — is closed by sizing the quantity against the
    remaining fund SHRUNK by ``kss_ladder_reserve_slack_pct`` (default 1%, dwarfing a
    half-tick on any sane symbol) instead of the raw remainder. The session's own exchange-info
    dict carries only stepSize/minQty (``providers.get_exchange_info`` never returns tickSize —
    a known gap), so the exact post-quantisation price can't be replicated here; the slack is a
    headroom reservation, not a tick simulation. A symbol whose tick is wide enough to eat more
    than the slack is still refused by the ``qty * price > remaining`` guard below rather than
    allowed to overshoot — that guard is the backstop for exactly that case.
    """
    from app.config import settings

    if not settings.kss_partial_last_rung_enabled:
        return False
    remaining = py.remaining_fund
    # Size against the price the order will ACTUALLY be queued at, not the raw geometric one:
    # `_queue_wave_if_above_sl` re-anchors every rung to the live market, and that anchored
    # price can sit a hair ABOVE the raw one (it rounds to 8dp off the previous wave's own
    # rounded price, while generate_wave rounds from entry to the symbol's precision). Sizing
    # on the raw price and paying the anchored one put the notional back OVER remaining_fund —
    # by ~$1e-5 here, but "a rung that costs a hair more than was reserved" is exactly the
    # one-cent class of bug that killed ONDO#14's ladder. Anchoring is idempotent for the same
    # inputs, so the value computed here is the value that path will compute again.
    price = _anchor_dca_price(
        db, row.id, row.symbol, py.distance_pct, next_wave.target_price, py.entry_price,
    )
    if remaining <= 0 or price <= 0:
        return False

    # The TICK half (see the docstring): reserve headroom against the venue's later price
    # ROUND_HALF_UP by sizing against a shrunk fraction of remaining_fund, not the whole of
    # it. slack_pct=0 reproduces the exact pre-reservation behaviour (remaining unchanged).
    reserved_fund = remaining * (1 - settings.kss_ladder_reserve_slack_pct / 100.0)

    step = py._step_size if py._step_size > 0 else 0.00001
    qty = _floor_to_step(reserved_fund / price, step)
    if qty < py._min_qty:
        return False
    partial_cost = qty * price
    if partial_cost < settings.scan_min_notional:
        return False

    if qty * price > remaining:  # belt: reservation + floor-to-step above must never let this through
        return False
    full_cost = next_wave.quantity * next_wave.target_price
    partial_wave = WaveInfo(
        wave_num=next_wave.wave_num, quantity=qty, target_price=price, status="sent",
    )
    py.current_wave = next_wave.wave_num
    py.waves.append(partial_wave)
    if not _queue_wave_if_above_sl(db, py, row.id, row.symbol, py._wave_to_order(partial_wave)):
        return False  # SL/deploy-cap/dedupe refused it — nothing queued, current_wave discarded

    _save_state(row, py)
    _audit_partial_rung(
        db, row, wave_num=next_wave.wave_num, full_qty=next_wave.quantity, partial_qty=qty,
        full_cost=full_cost, partial_cost=partial_cost, remaining_fund=remaining,
    )
    return True


def _audit_partial_rung(
    db: Session, row: KssSession, *, wave_num: int, full_qty: float, partial_qty: float,
    full_cost: float, partial_cost: float, remaining_fund: float,
) -> None:
    """Audit a shrunk (partial) rung — at MOST ONCE per (session, wave), mirroring
    ``_audit_insufficient_fund``'s dedupe so a repeated manage/fill pass over the same starved
    wave cannot spam the trail (once queued, the wave/pending-order row itself is also what
    stops both callers from re-attempting it — this dedupe is belt-and-suspenders)."""
    entity = f"kss:{row.id}"
    existing = (
        db.query(AuditLog)
        .filter(AuditLog.action == "partial_rung", AuditLog.entity == entity)
        .all()
    )
    for a in existing:
        try:
            detail = json.loads(a.detail or "{}")
        except (TypeError, ValueError):
            continue
        if detail.get("wave") == wave_num:
            return  # already audited this exact (session, wave) partial rung
    audit.log(db, "kss", "partial_rung", entity=entity, symbol=row.symbol, wave=wave_num,
              full_qty=round(full_qty, 8), partial_qty=round(partial_qty, 8),
              full_cost=round(full_cost, 4), partial_cost=round(partial_cost, 4),
              remaining_fund=round(remaining_fund, 4))


def _handle_pyramid_up_fill(
    db: Session, row: KssSession, wave_num: int, filled_qty: float, filled_price: float
) -> dict:
    """Pyramid-UP wave-fill path (parallel to the frozen ``PyramidSession.on_fill`` above, never
    calls it). Recomputes ``avg_price``/``total_filled_qty``/``total_cost`` from the session's
    FILLED waves (source of truth = the wave rows, not an incremental running total), then sets
    the protective stop to break-even-plus so every add is a free-roll: net risk on the position
    can never exceed the risk taken on the base wave. The existing ``_evaluate_dynamic_exit``
    'armed' branch then owns ratcheting the stop further and executing the eventual sell — no
    duplicate exit logic here."""
    db.flush()  # autoflush=False (db.py): push the just-marked-FILLED wave so the re-query below
    #             SEES it — otherwise total_qty/avg are computed missing the current fill (= 0 on the
    #             base wave → the position is invisible: no SL/TP/trailing ever runs).
    filled = (
        db.query(KssWave)
        .filter(KssWave.session_id == row.id, KssWave.status == WAVE_FILLED)
        .all()
    )
    total_qty = sum(w.filled_qty or 0.0 for w in filled)
    total_cost = sum((w.filled_qty or 0.0) * (w.filled_price or 0.0) for w in filled)
    row.total_filled_qty = total_qty
    row.total_cost = total_cost
    row.current_wave = wave_num
    avg = total_cost / total_qty if total_qty > 0 else 0.0
    row.avg_price = avg

    # Reversal-flip: the defensive rung filling means price fell BELOW entry — the up-side
    # pyramid thesis is invalidated. Flip to dca_down and re-seed a normal averaging-down ladder
    # from the new avg INSTEAD OF the BE+ arming below (that branch is for in-profit up-adds).
    if wave_num == DEFENSIVE_WAVE_NUM:
        return _flip_to_dca_down(db, row, avg, filled_price)

    # Arm the break-even-plus trailing stop ONLY after an ADD (wave ≥ 1) that is already in genuine
    # profit beyond the BE+ floor (filled_price > the stop). Arming on the BASE wave — which fills at
    # ≈avg — would place the stop ABOVE the just-filled price and sell at break-even on the very next
    # tick. Until an in-profit add arms it, the position rides protected by the hard SL (in
    # manage_open_sessions) plus the standard +arm_pct trail in _evaluate_dynamic_exit.
    if avg > 0 and wave_num >= 1:
        from app.config import settings

        fee_floor = dynamic_exit.fee_floor_price(avg)
        new_sl = pyramid_up.stop_after_add(avg, settings.pyramid_up_lock_pct, fee_floor)
        if filled_price > new_sl:
            row.trail_active = True
            row.peak_price = max(row.peak_price, filled_price, avg)
            row.trail_sl_price = max(new_sl, row.trail_sl_price or 0.0)
            row.trail_dist_pct = dynamic_exit.trail_distance_pct(_session_atr_pct(row.symbol))

    kind = "pyramid_base_filled" if wave_num == 0 else "pyramid_add"
    audit.log(db, "kss", kind, entity=f"kss:{row.id}", symbol=row.symbol, wave=wave_num,
              filled_qty=round(filled_qty, 8), filled_price=round(filled_price, 8),
              avg=round(avg, 8), sl=round(row.trail_sl_price, 8))
    return {"action": kind, "message": f"Session {row.id} {kind} (wave {wave_num})"}


def _flip_to_dca_down(db: Session, row: KssSession, avg: float, filled_price: float) -> dict:
    """Reversal-flip (defensive DCA confirmed a downturn): convert this pyramid_up session into a
    normal dca_down session, anchored at the CURRENT avg, and queue the next dip-buy rung.

    Mirrors the tail of ``adopt_position_into_kss`` (the established pattern for re-seeding a
    frozen ``PyramidSession`` ladder from an already-held position): build a ``PyramidSession`` via
    ``_to_pyramid`` with ``entry_price=avg``, seed the held qty as wave 0 ALREADY FILLED (no
    re-buy — the buying already happened across the base + defensive waves), call ``on_fill`` to
    get the next DCA wave, and queue it via ``_queue_wave_if_above_sl`` (skips a rung that would
    sit at/below the SL floor). Does not arm trailing here — the position is now in accumulate
    mode; ``_evaluate_dynamic_exit`` will arm it later if it recovers, same as any dca_down
    session."""
    from app.config import settings

    row.strategy_mode = "dca_down"
    row.distance_pct = settings.scan_distance_pct
    row.max_waves = settings.scan_max_waves
    if row.sl_pct <= 0:
        row.sl_pct = settings.sl_pct  # keep the hard SL floor (frozen on_fill reads it via _to_pyramid)

    # The up-side pyramid is abandoned — cancel any remaining ARMED up-adds (never the defensive
    # wave itself, which is the one that just filled and is already WAVE_FILLED).
    cancelled = (
        db.query(KssWave)
        .filter(KssWave.session_id == row.id, KssWave.status == WAVE_ARMED, KssWave.wave_num >= 1)
        .all()
    )
    for w in cancelled:
        w.status = WAVE_CANCELLED

    # Re-seed a fresh dca_down ladder anchored at the new avg (entry-anchored math, frozen
    # pyramid.py): seed the held qty as a "sent" wave 0 and let on_fill RECONSTRUCT the running
    # totals once, then compute the next DCA rung below the NEW avg (not a re-buy of the held qty).
    # CRITICAL: _to_pyramid copied the held totals onto py, so we zero them first — otherwise
    # on_fill's `total_filled_qty += filled_qty` would DOUBLE-count the position and oversell on the
    # next TP/SL. held_qty×avg == the real total_cost (avg = cost/qty), so the reconstruction exact.
    held_qty = row.total_filled_qty
    orig_entry = row.entry_price  # pre-flip pyramid_up entry, for lossautopsy attribution only
    row.entry_price = avg
    py = _to_pyramid(row)
    py.status = PyramidSessionStatus.ACTIVE
    py.total_filled_qty = 0.0
    py.total_cost = 0.0
    py.avg_price = 0.0
    py.current_wave = 0
    py.waves = [WaveInfo(wave_num=0, quantity=held_qty, target_price=avg, status="sent")]
    result = py.on_fill(0, held_qty, avg, current_market_price=filled_price)
    _save_state(row, py)
    row.last_fill_at = utcnow()

    if result.get("action") == "next_wave":
        nwn = int(result["order"]["source_ref"].split(":")[-1])
        if not _queue_wave_if_above_sl(db, py, row.id, row.symbol, result["order"]):
            row.current_wave = nwn - 1  # frozen on_fill advanced it; nothing was queued

    audit.log(db, "kss", "pyramid_up_flipped", entity=f"kss:{row.id}", symbol=row.symbol,
              reason="defensive_dca", avg=round(avg, 8), price=round(filled_price, 8),
              orig_entry=round(orig_entry, 8))
    return {"action": "pyramid_up_flipped",
            "message": f"Session {row.id} flipped to dca_down (defensive DCA filled @ {filled_price:g})"}


def _handle_tp_triggered(db: Session, row: KssSession, result: dict) -> None:
    """Queue the TP sell, or K-2 defer it (back to ACTIVE) when selling now would realize
    below the true cost basis + fees."""
    from app import execution
    from app.market import get_current_prices

    # 1.5 live maker: the exit rests on the exchange and follows avg (sync_resting_tp), so a
    # fill that trips the TP must NOT also queue a market sell. Keep the session ACTIVE — the
    # resting order completes it when the venue fills it.
    if orders.tp_rests():  # live resting model, or the paper touch model
        row.status = SESSION_ACTIVE
        audit.log(db, "kss", "tp_resting", entity=f"kss:{row.id}", symbol=row.symbol)
        return

    mkt = get_current_prices([row.symbol]).get(row.symbol) or 0.0
    # Live, no price: K-2 cannot be checked, and a live SELL no longer needs a price to go out
    # (orders._live_execute), so queuing would sell at an unknown price. Defer like a K-2 miss.
    unverifiable = not mkt and execution.live_enabled()
    if unverifiable or (mkt and not _tp_clears_cost(db, row.symbol, mkt)):
        row.status = SESSION_ACTIVE  # K-2 defer (on_fill had set TP_TRIGGERED)
        audit.log(db, "kss", "tp_deferred", entity=f"kss:{row.id}", symbol=row.symbol, price=mkt)
    else:
        _queue(db, result["order"])  # market SELL through the approval queue


def _idle_deployable(db: Session) -> float:
    """Free USDT cash available to deploy RIGHT NOW — used by a manual DCA+ to fund a wave
    beyond a session's ``isolated_fund`` reservation (the reservation is a planning cap, not
    real set-aside cash). This is exactly the ``cash`` the portfolio summary shows:
    ``capital_anchor − cost of open positions + realized PnL``.

    It is the REAL free balance, NOT reduced by the ``equity_backup_pct`` reserve: that reserve
    gates the AUTO scanner's new-session opens, whereas a manual DCA+ is the user deliberately
    choosing to deploy their idle cash now. (The old formula subtracted the full cost basis from
    a 75%-of-equity budget, which wrongly returned 0 whenever a lot was already deployed even
    with real cash sitting idle.)

    Uses ``risk.capital_anchor(db)``, not the bare ``settings.account_equity`` constant — a
    recorded deposit was otherwise unspendable here (H2, 2026-09-21 cross-check)."""
    from sqlalchemy import func

    from app import risk
    from app.models import Fill, Position

    invested = sum(p.total_cost for p in db.query(Position).all())
    realized = float(db.query(func.coalesce(func.sum(Fill.realized_pnl), 0.0)).scalar() or 0.0)
    return max(0.0, risk.capital_anchor(db) - invested + realized)


def preview_next_wave(db: Session, session_id: int) -> dict:
    """Read-only preview of the next DCA+ rung so the user can size a manual DCA+ deliberately.

    Mirrors ``queue_next_wave`` sizing — the geometric rung ``generate_wave(current_wave+1)``
    re-anchored to the live market (``_anchor_dca_price``) — WITHOUT touching state. Returns the
    next wave's qty/price/cost, the SL floor it must stay above, the idle cash available, and
    whether the ladder is already full (a plain DCA+ would be refused). The frontend surfaces
    ``cost`` as the suggested USD so a DCA+ matches the KSS ladder instead of a blind guess.
    """
    row = _get_row(db, session_id)
    py = _to_pyramid(row)
    next_wave_num = py.current_wave + 1
    wave = py.generate_wave(next_wave_num)
    price = _anchor_dca_price(
        db, session_id, row.symbol, py.distance_pct, wave.target_price, py.entry_price
    )
    cost = wave.quantity * price
    floor = _sl_floor_price(py)
    return {
        "session_id": session_id,
        "symbol": row.symbol,
        "wave_num": next_wave_num,
        "price": round(price, 8),
        "quantity": wave.quantity,
        "cost": round(cost, 2),
        "remaining_fund": round(py.remaining_fund, 2),
        "idle_deployable": round(_idle_deployable(db), 2),
        "sl_floor": round(floor, 8),
        "below_sl": floor > 0 and price <= floor,
        "ladder_full": next_wave_num >= py.max_waves,
        "max_waves": py.max_waves,
    }


def queue_next_wave(db: Session, session_id: int, amount_usd: float | None = None) -> dict:
    """
    Manually queue the next DCA wave for an ACTIVE session (the DCA+ button).

    Bootstraps DCA when the wave chain has gone dormant — e.g. after extending `max_waves`
    on a session whose ladder was already exhausted (all waves filled, nothing pending). The
    next wave is the standard geometric rung (`generate_wave(current_wave + 1)`); once it
    fills, the frozen `on_fill` auto-chains the rest. Goes through the approval queue.

    Manual override (user intent): the per-session ``isolated_fund`` reservation is a PLANNING
    cap, not real cash. When the next rung costs more than this session has left reserved, fund
    it from idle account cash (``_idle_deployable``) and grow ``isolated_fund`` to match — so a
    deliberate DCA+ click deploys free capital now instead of being blocked by the reservation.
    ``_idle_deployable`` is the REAL free balance and is NOT reduced by the ``equity_backup_pct``
    reserve: a manual DCA+ is the user deliberately choosing to spend remaining cash (incl. the
    auto-backup) — exactly the lever the backup exists for. The AUTO path (handle_fill_event /
    scanner) is untouched and still honours the backup + lend-idle budget.

    ``amount_usd`` (optional, manual lever): deploy a user-chosen USD slice this wave
    (qty = amount/anchored price) instead of the fixed geometric rung — so the user can put a
    meaningful amount of idle cash to work on demand. A custom-amount click also extends the
    ladder by one when it is full (a deliberate deploy must not be blocked by ``max_waves``).
    """
    row = _get_row(db, session_id)
    if row.status != SESSION_ACTIVE:
        raise ValueError(f"Session {session_id} not active (status={row.status})")
    if amount_usd is not None and amount_usd <= 0:
        raise ValueError("amount_usd phải > 0")
    py = _to_pyramid(row)
    next_wave_num = py.current_wave + 1
    if next_wave_num >= py.max_waves:
        # A plain DCA+ refuses on a full ladder (raise max_waves first); a deliberate custom-USD
        # deploy extends the ladder by one so the user is never blocked from putting cash to work.
        if amount_usd is None:
            raise ValueError(
                f"Ladder exhausted (current_wave={py.current_wave}, max_waves={py.max_waves}); "
                "raise max_waves first"
            )
        py.max_waves = next_wave_num + 1
        row.max_waves = py.max_waves
        audit.log(db, "kss", "dca_extend_ladder", entity=f"kss:{session_id}",
                  symbol=row.symbol, max_waves=py.max_waves)
    if _wave_row(db, session_id, next_wave_num) is not None:
        raise ValueError(f"Wave {next_wave_num} already queued")
    next_wave = py.generate_wave(next_wave_num)
    # User rule: a DCA+ rung must sit BELOW the live market by the step %, AND below the
    # previous wave — never above market (see _anchor_dca_price).
    next_wave.target_price = _anchor_dca_price(
        db, session_id, row.symbol, py.distance_pct, next_wave.target_price, py.entry_price
    )
    if amount_usd is not None and next_wave.target_price > 0:
        # Size the wave to deploy the chosen USD at the anchored price (manual override).
        next_wave.quantity = round(amount_usd / next_wave.target_price, 8)
    floor = _sl_floor_price(py)
    if floor > 0 and next_wave.target_price <= floor:
        raise ValueError(
            f"Sóng {next_wave_num} (giá {next_wave.target_price:.6f}) nằm dưới SL "
            f"({floor:.6f}) — SL sẽ kích hoạt trước nên lệnh DCA này vô dụng. "
            "Nới SL của session hoặc giảm max_waves trước."
        )
    cost = next_wave.quantity * next_wave.target_price
    headroom = _session_deploy_headroom(db, session_id, py.total_cost)
    if cost > headroom:
        from app import capital_scale

        # Quote the cap actually enforced above (capital_scale-resolved), not the raw setting —
        # a control that reports the SETTING instead of the EFFECT is the exact failure mode
        # this project has paid for before.
        cap = capital_scale.session_deploy_cap_usd(db).value
        raise ValueError(
            f"Sóng {next_wave_num} (${cost:,.0f}) vượt trần triển khai/session "
            f"(${cap:,.0f}; còn ${headroom:,.0f}). "
            "Tăng max_session_deploy_usd hoặc bỏ session này."
        )
    if cost > py.remaining_fund:
        # Reservation exhausted — fund this rung from idle account cash (manual override).
        idle = _idle_deployable(db)
        if cost > idle:
            raise ValueError(
                f"Không đủ tiền mặt cho sóng {next_wave_num}: cần {cost:.2f}, "
                f"tiền nhàn rỗi {idle:.2f}. Đóng/giảm bớt session khác để giải phóng vốn."
            )
        added = cost - py.remaining_fund
        row.isolated_fund = py.total_cost + cost  # grow the reservation to fund this wave now
        py.isolated_fund = row.isolated_fund
        audit.log(db, "kss", "dca_fund_topup", entity=f"kss:{session_id}", symbol=row.symbol,
                  wave=next_wave_num, added=round(added, 2),
                  new_isolated_fund=round(row.isolated_fund, 2))
    py.current_wave = next_wave_num
    next_wave.status = "sent"
    pending, risk_note = _queue(db, py._wave_to_order(next_wave))
    _save_state(row, py)
    db.add(
        KssWave(
            session_id=session_id, wave_num=next_wave_num, quantity=next_wave.quantity,
            target_price=next_wave.target_price, status=WAVE_SENT, pending_order_id=pending.id,
        )
    )
    audit.log(db, "kss", "dca_next", entity=f"kss:{session_id}", symbol=row.symbol,
              wave=next_wave_num, price=next_wave.target_price, qty=next_wave.quantity,
              amount_usd=round(amount_usd, 2) if amount_usd is not None else None)
    db.commit()
    return {
        "message": f"Queued wave {next_wave_num} @ {next_wave.target_price}",
        "wave_num": next_wave_num,
        "price": next_wave.target_price,
        "quantity": next_wave.quantity,
        "cost": round(next_wave.quantity * next_wave.target_price, 2),
        "pending_order_id": pending.id,
        "risk_note": risk_note,
    }


def queue_manual_extra_wave(db: Session, session_id: int) -> dict:
    """One-click 'add one more DCA wave at ladder size' — backs the Telegram max-DCA button.

    On a FULL ladder a plain ``queue_next_wave`` refuses ("raise max_waves first"), so we bump
    ``max_waves`` by one (in-memory) and queue the standard geometric rung. The bump is only
    committed if the rung actually queues — if it lands below the SL floor (or funding fails)
    ``queue_next_wave`` raises and we roll back so ``max_waves`` is left untouched. Adds
    ``symbol`` to the returned dict for a friendly reply. Deliberate user intent, so it funds
    from idle cash exactly like the manual DCA+ (never the auto path)."""
    row = _get_row(db, session_id)
    if row.status != SESSION_ACTIVE:
        raise ValueError(f"Session {session_id} không active (status={row.status}).")
    if row.current_wave + 1 >= row.max_waves:
        row.max_waves = row.current_wave + 2  # in-memory; queue_next_wave commits it on success
    try:
        result = queue_next_wave(db, session_id)
    except Exception:
        db.rollback()  # discard the uncommitted max_waves bump
        raise
    result["symbol"] = row.symbol
    return result


def dca_alert_snapshot(db: Session, session_id: int) -> dict:
    """Read-only snapshot for the max-DCA Telegram alert: the session's CURRENT state plus a
    preview of the exact rung the '+wave' button would add (price, qty, USD cost, below-SL).
    No DB writes — the max_waves bump needed to preview the next rung is done on a throwaway
    in-memory pyramid, never persisted."""
    from app.market import get_current_prices

    row = _get_row(db, session_id)
    py = _to_pyramid(row)
    mkt = get_current_prices([row.symbol]).get(row.symbol) or 0.0
    avg = row.avg_price or 0.0
    qty_held = row.total_filled_qty or 0.0
    floor = _sl_floor_price(py)

    next_num = py.current_wave + 1
    py.max_waves = max(py.max_waves, next_num + 1)  # in-memory only → lets us preview past a full ladder
    wave = py.generate_wave(next_num)
    add_price = _anchor_dca_price(
        db, session_id, row.symbol, py.distance_pct, wave.target_price, py.entry_price
    )
    add_qty = wave.quantity
    return {
        "symbol": row.symbol,
        "waves": f"{row.current_wave + 1}/{row.max_waves}",
        "avg": avg,
        "market": mkt,
        "upnl_pct": (mkt / avg - 1) * 100 if avg > 0 and mkt > 0 else 0.0,
        "upnl_usd": (mkt - avg) * qty_held,
        "deployed": row.total_cost or 0.0,
        "sl_floor": floor,
        "room_to_sl_pct": (mkt / floor - 1) * 100 if floor > 0 and mkt > 0 else 0.0,
        "next_wave": next_num,
        "add_price": add_price,
        "add_qty": add_qty,
        "add_cost": add_qty * add_price,
        "below_sl": floor > 0 and add_price <= floor,
    }


def consolidate_sessions(db: Session, keep_id: int, merge_id: int) -> dict:
    """
    Merge a duplicate session's inventory into another session for the SAME symbol (K-1
    cleanup). `keep_id` is set to own the whole symbol-level Position (one owner → session
    avg == Position avg → no blended cost basis); `merge_id` is deleted and any OPUS rescue
    link repointed. The exchange is untouched — both sessions' fills already live in the one
    Position; this only fixes the session bookkeeping.
    """
    from app.models import Position
    from app.orchestrator.models import OpusPosition

    keep = _get_row(db, keep_id)
    merge = _get_row(db, merge_id)
    if keep_id == merge_id:
        raise ValueError("keep and merge are the same session")
    if keep.symbol != merge.symbol:
        raise ValueError(f"symbol mismatch: {keep.symbol} != {merge.symbol}")
    pos = db.query(Position).filter(Position.symbol == keep.symbol).one_or_none()
    if pos is None or pos.quantity <= 0 or pos.avg_entry_price <= 0:
        raise ValueError(f"no live Position for {keep.symbol} to consolidate")

    keep.total_filled_qty = pos.quantity
    keep.total_cost = pos.total_cost
    keep.avg_price = pos.avg_entry_price
    keep.isolated_fund = keep.isolated_fund + merge.isolated_fund
    keep.last_fill_at = utcnow()
    db.query(OpusPosition).filter(OpusPosition.kss_session_id == merge_id).update(
        {"kss_session_id": keep_id}
    )
    audit.log(db, "kss", "consolidate", entity=f"kss:{keep_id}", symbol=keep.symbol,
              merged=merge_id, qty=round(pos.quantity, 6), avg=round(pos.avg_entry_price, 8))
    db.delete(merge)
    db.commit()
    return {
        "message": f"Session {merge_id} merged into {keep_id}",
        "symbol": keep.symbol,
        "total_filled_qty": keep.total_filled_qty,
        "avg_price": keep.avg_price,
        "total_cost": keep.total_cost,
        "isolated_fund": keep.isolated_fund,
    }


def stop_session(db: Session, session_id: int, reason: str = "manual") -> dict:
    row = _get_row(db, session_id)
    if row.status != SESSION_ACTIVE:
        raise ValueError(f"Session {session_id} not active (status={row.status})")
    py = _to_pyramid(row)
    py.stop(reason)
    _save_state(row, py)
    # Under the resting model those queued rungs are REAL orders sitting on the exchange, so a
    # stop that leaves them behind leaves live BUYs that can fill hours later into a position
    # no session manages. Rejecting them is what makes sync_resting_orders take them off the
    # book. (Harmless before 1.5, when a queued rung was only ever a row awaiting approval —
    # the first soak stopped four sessions and their wave-0 orders stayed open on testnet.)
    cancelled = _cancel_pending_waves(db, session_id, "session stopped (ladder cancelled)")
    db.commit()
    return {"message": f"Session {session_id} stopped", "reason": reason,
            "waves_cancelled": cancelled}


def manual_take_profit(db: Session, session_id: int) -> dict:
    """User-pressed "chốt lời ngay": MARKET-sell the FULL qty IMMEDIATELY. Allowed only while the
    session is in trailing mode (the UI enables the button only then). A deliberate override — it
    bypasses the K-2 defer and the fee floor (sells at whatever the market is, regardless of how
    much profit), and is filled at once rather than waiting for the next manage cycle."""
    row = _get_row(db, session_id)
    if not row.trail_active:
        raise ValueError("Chốt lời thủ công chỉ khả dụng khi phiên đã vào chế độ trailing.")
    if row.total_filled_qty <= 0:
        raise ValueError("Phiên chưa có khối lượng để bán.")
    qty = row.total_filled_qty
    pending, _ = _queue(db, {
        "symbol": row.symbol, "side": "SELL", "quantity": qty, "price": 0.0,
        "order_type": "MARKET", "source_ref": f"pyramid:{row.id}:manual_tp",
        "strategy_name": f"Pyramid_{row.symbol}", "note": "Manual take-profit (full qty)",
    })
    row.status = PyramidSessionStatus.TP_TRIGGERED.value
    audit.log(db, "kss", "manual_tp", entity=f"kss:{row.id}", symbol=row.symbol, qty=round(qty, 8))
    _cancel_pending_waves(db, row.id)  # closing → cancel any stale DCA orders (no late orphan fills)
    db.commit()
    fill = orders.approve_order(db, pending.id, reviewer="manual")  # fill now (exits never gated)
    return {"message": f"Đã chốt lời {row.symbol}", "quantity": qty,
            "price": round(getattr(fill, "price", 0.0) or 0.0, 8)}


def _tp_clears_cost(db: Session, symbol: str, price: float) -> bool:
    """
    K-2 safety net: a take-profit may execute ONLY if `price` clears the TRUE aggregate
    cost basis of the coin's Position plus 2x the highest fee (costengine.min_profit_pct).
    Guards against any residual blended basis (legacy multi-session coins, manual orders)
    realizing a 'profit' that is actually a loss on the real book.
    """
    from app import costengine
    from app.models import Position

    pos = db.query(Position).filter(Position.symbol == symbol).one_or_none()
    if pos is None or pos.quantity <= 0 or pos.avg_entry_price <= 0:
        return True  # no aggregate basis to compare against → don't block
    floor = costengine.min_profit_pct() / 100.0  # 2 x binance_max_fee_pct
    return price >= pos.avg_entry_price * (1 + floor)


def _cancel_pending_waves(
    db: Session, session_id: int, reason: str = "dynamic-tp activated (ladder cancelled)",
) -> int:
    """Cancel the session's still-pending DCA wave orders (+ their KssWave rows) when it flips to
    trailing mode — you cannot average down and trail up at once; rungs below the new SL are dead.
    Also cancels ARMED waves (pyramid_up's conditional up-adds + the defensive rung) — they are
    standing conditional triggers, not orders, but a session that arms trailing (commits to riding
    up) or closes must drop them too, or a stale defensive/add trigger could fire into a session
    that no longer wants it. dca_down sessions never have WAVE_ARMED rows, so this is a no-op for
    them. No commit (the caller commits).

    ``reason`` is written to each row's ``reject_reason`` — the operator's only record of why a
    rung died, so a caller that is not the dynamic-TP flip must say what it really was."""
    from app.models import PENDING, REJECTED, WAVE_PENDING, PendingOrder

    n = 0
    for o in (db.query(PendingOrder)
              .filter(PendingOrder.status == PENDING,
                      PendingOrder.source_ref.like(f"pyramid:{session_id}:wave:%"))
              .all()):
        o.status = REJECTED
        o.reject_reason = reason
        o.decided_at = utcnow()
        n += 1
    for w in (db.query(KssWave)
              .filter(KssWave.session_id == session_id,
                      KssWave.status.in_((WAVE_SENT, WAVE_PENDING, WAVE_ARMED)))
              .all()):
        w.status = WAVE_CANCELLED
    return n


def _session_atr_pct(symbol: str) -> float:
    """Daily ATR%% for a session's symbol from cached candles. Fallback 0.0 → the trailing distance
    falls back to ``kss_trail_min_pct``. Slow-path only (the fast guard reuses the cached value)."""
    from app.config import settings

    try:
        from app import scanner
        from app.ta import indicators

        cmap = scanner._prefetch_candles(
            settings.data_exchange, [symbol], settings.backtest_timeframe, 80)
        candles, _ = cmap.get(symbol, ([], False))
        if len(candles) < 20:
            return 0.0
        return float(indicators.atr_pct(candles))
    except Exception:  # never let a data hiccup break the manage loop
        return 0.0


def _queue_dynamic_exit(db: Session, row: KssSession, kind: str, price: float) -> None:
    """Queue a full-qty MARKET SELL for a dynamic channel exit and mark the session done so it is
    not re-evaluated/re-queued next tick. ``kind`` ∈ {"tp","trail_sl","sl"} ("sl" = the hard-SL
    fallback when a trailing stop is deferred below the blended cost but price has since reached the
    hard-SL floor — a genuine loser to cut)."""
    _kind_label = {"tp": "dynamic_tp", "trail_sl": "dynamic_trail", "sl": "dynamic_sl"}.get(kind, kind)
    _queue(db, {
        "symbol": row.symbol, "side": "SELL", "quantity": row.total_filled_qty,
        "price": 0.0, "order_type": "MARKET",
        "source_ref": f"pyramid:{row.id}:{kind}",
        "strategy_name": f"Pyramid_{row.symbol}",
        "note": f"Dynamic {kind} @ {price:g} (SL={row.trail_sl_price:g})",
    })
    row.status = (PyramidSessionStatus.TP_TRIGGERED.value if kind == "tp" else SESSION_STOPPED)
    audit.log(db, "scheduler", "tp_queued" if kind == "tp" else "stop_queued",
              entity=f"kss:{row.id}", symbol=row.symbol, price=round(price, 8), kind=_kind_label)
    _cancel_pending_waves(db, row.id)  # closing → cancel any stale DCA orders (no late orphan fills)


def _evaluate_dynamic_exit(db: Session, row: KssSession, price: float) -> bool:
    """Ride & Trail dynamic exit (docs/kss-dynamic-tp-plan.md). Returns True when it TOOK OVER this
    tick (so the caller skips the frozen TP/stop for this session), False to leave it on the frozen
    accumulate path.

    Three phases once enabled:
      - accumulate (price ≤ avg): frozen path (hard SL + DCA, no TP). Returns False.
      - RIDE (avg < price, peak < arm): suppress the fixed TP so a runner is not capped, ride
        protected ONLY by the hard SL (full room), and arm the trailing stop once peak ≥ arm.
      - armed (trail_active): trailing channel — exit at the ratcheted SL (locks ≥ kss_trail_lock_pct)
        or the spike-grab TP, ratcheting up with the peak."""
    from app.config import settings

    # Pyramid-UP already has a protective BE+ stop the moment its base wave fills (set by
    # _handle_pyramid_up_fill), independent of this dynamic-TP feature toggle — a pyramid_up
    # session must stay protected even when kss_dynamic_tp_enabled is globally OFF (paper has it
    # ON, but don't silently leave pyramid_up unprotected if an operator flips it off later).
    is_pyramid_up_armed = row.strategy_mode == "pyramid_up" and row.trail_active
    if not (settings.kss_dynamic_tp_enabled or is_pyramid_up_armed):
        return False
    if row.total_filled_qty <= 0 or row.avg_price <= 0:
        return False
    avg, d = row.avg_price, row.distance_pct

    if not row.trail_active:
        if price <= avg:
            return False  # not in profit → pure accumulate (frozen hard SL + DCA, no TP)
        # In profit, not yet armed → RIDE (suppress the fixed TP). ARM on the CURRENT price, NOT the
        # high-water peak: peak can be a stale pre-DCA high, and arming off it lets us arm into an
        # already-retraced position and exit BELOW the lock floor (seen live: STG armed off a +13.8%
        # stale peak while price was +0.4% → stopped at +0.23%).
        if dynamic_exit.should_arm(market=price, avg=avg, filled_qty=row.total_filled_qty,
                                   trail_active=False, tp_pct=row.tp_pct):
            # Price the stop BEFORE committing to anything. The threshold and the stop are two
            # different knobs read in two different modules, and a threshold under the lock floor
            # arms a session that is already stopped out (live 2026-09-06: SEI armed at +3.25%,
            # stopped at +2.0% thirteen minutes later, ladder gone). `arm_pct_for` now floors the
            # threshold, but this is the arithmetic itself: whatever the knobs say, a stop at or
            # above the arming price is not an exit plan, it is an immediate market sell. Decline
            # and keep RIDING — the ladder survives and the session arms later, higher up.
            td = dynamic_exit.trail_distance_pct(_session_atr_pct(row.symbol))
            sl = dynamic_exit.compute_sl(peak=price, avg=avg, distance_pct=d, trail_dist_pct=td,
                                         prev_sl=0.0)
            if sl >= price:
                audit.log(db, "scheduler", "dyn_tp_arm_declined", entity=f"kss:{row.id}",
                          symbol=row.symbol, price=round(price, 8), sl=round(sl, 8),
                          arm_pct=round(dynamic_exit.arm_pct_for(row.tp_pct), 3))
                return True  # still riding, ladder intact
            _cancel_pending_waves(db, row.id)  # committing to trail-up → drop the DCA ladder
            row.peak_price = price             # trail starts at the arm point (discard stale high-water)
            row.trail_active = True
            row.trail_dist_pct = td
            row.trail_sl_price = sl
            tp = dynamic_exit.compute_tp(sl=sl, avg=avg)
            audit.log(db, "scheduler", "dyn_tp_armed", entity=f"kss:{row.id}", symbol=row.symbol,
                      price=round(price, 8), sl=round(sl, 8), tp=round(tp, 8),
                      trail_dist=round(td, 3),
                      arm_pct=round(dynamic_exit.arm_pct_for(row.tp_pct), 3))
            from app import notify
            notify.event("trade", f"📈 {row.symbol} → trailing-TP "
                                  f"(armed +{dynamic_exit.arm_pct_for(row.tp_pct):g}%): "
                                  f"avg={avg:g} SL={sl:g} TP={tp:g}")
            return True  # armed; no exit on the arm tick
        # riding (in profit, < arm): suppress the fixed TP so a runner isn't capped, and keep riding.
        # If price falls back ≤ avg, next tick returns False → the frozen hard SL + DCA take over
        # (the hard SL sits below avg, so it can only fire on the frozen path, never while riding).
        return True

    # armed — check the channel on the CARRIED sl/tp first (ordering), then ratchet up.
    # K-trail/K-2 guard: an exit may only execute when it clears the TRUE blended Position cost
    # basis (+2x fee). A residual orphan / cross-session lot can inflate the wallet avg above this
    # session's trail floor, so selling at the trail would book a loss (see loss-cases: BIO). When
    # it would not clear cost, DEFER (hold) instead of locking a loss — but a genuinely deep loser
    # is still cut by the hard-SL floor so a deferred trail can't bleed to the deadline.
    carried_sl = row.trail_sl_price
    if carried_sl > 0:
        carried_tp = dynamic_exit.compute_tp(sl=carried_sl, avg=avg)
        if price >= carried_tp:
            if _tp_clears_cost(db, row.symbol, price):
                _queue_dynamic_exit(db, row, "tp", price)
                return True
            audit.log(db, "scheduler", "tp_deferred", entity=f"kss:{row.id}",
                      symbol=row.symbol, price=round(price, 8))
        elif price <= carried_sl:
            if _tp_clears_cost(db, row.symbol, price):
                _queue_dynamic_exit(db, row, "trail_sl", price)
                return True
            audit.log(db, "scheduler", "trailing_deferred", entity=f"kss:{row.id}",
                      symbol=row.symbol, price=round(price, 8))
            sl_pct = row.sl_pct or 0.0  # the session's own frozen SL; 0 = off (K3)
            if sl_pct > 0 and price <= avg * (1 - sl_pct / 100.0):
                _queue_dynamic_exit(db, row, "sl", price)  # hard SL still cuts the real loser
                return True
    peak = max(row.peak_price, price)
    td = dynamic_exit.trail_distance_pct(_session_atr_pct(row.symbol))
    sl = dynamic_exit.compute_sl(peak=peak, avg=avg, distance_pct=d, trail_dist_pct=td, prev_sl=carried_sl)
    row.peak_price = peak
    row.trail_dist_pct = td
    row.trail_sl_price = sl
    return True


def _coin_in_downtrend(symbol: str) -> bool:
    """True when the coin sits in a CONFIRMED downtrend (HTF+ST down + ADX — the scanner's entry
    veto). Gates the defensive-DCA flip: don't average down into a confirmed dump (the buy-the-dip
    thesis fails there — Martingale-into-weakness); let the hard SL cut it instead. A non-downtrend
    dip (a recoverable pullback) still flips + averages. Best-effort — a data hiccup returns False
    so a transient glitch never blocks the defensive."""
    from app.config import settings

    try:
        from app import scanner
        from app.ta import bundle as ta_bundle

        cmap = scanner._prefetch_candles(
            settings.data_exchange, [symbol], settings.backtest_timeframe, 80)
        candles, _ = cmap.get(symbol, ([], False))
        if len(candles) < 20:
            return False
        return scanner._downtrend_veto(ta_bundle._tier1(candles)) is not None
    except Exception:
        return False


def _maybe_queue_pyramid_defensive(db: Session, row: KssSession, market: float) -> None:
    """Defensive DCA trigger (reversal-flip): find the ARMED defensive wave
    (``wave_num == DEFENSIVE_WAVE_NUM``); if the market has fallen to/through its target price AND
    the per-symbol cap + capital budget allow it, queue a MARKET BUY for it (the SAME gates a
    brand-new open would face). The fill itself triggers the flip to dca_down in
    ``_handle_pyramid_up_fill``. No-op (silently) when not due or capital is capped this tick;
    retried next cycle."""
    defensive = (
        db.query(KssWave)
        .filter(KssWave.session_id == row.id, KssWave.status == WAVE_ARMED,
                KssWave.wave_num == DEFENSIVE_WAVE_NUM)
        .one_or_none()
    )
    if defensive is None or market > defensive.target_price:
        return

    # #2 — never average down into a CONFIRMED downtrend (Martingale-into-weakness): skip the
    # defensive flip and let the hard SL cut a genuine downtrend loser instead. A non-downtrend dip
    # (recoverable pullback) still flips + averages, which is where dca_down earns its keep.
    if _coin_in_downtrend(row.symbol):
        audit.log(db, "kss", "pyramid_defensive_skipped_downtrend", entity=f"kss:{row.id}",
                  symbol=row.symbol, trigger=round(defensive.target_price, 8))
        return

    from app import scanner  # lazy — scanner imports this module at load time

    # Do NOT re-assert _symbol_at_cap here: the defensive averages THIS session's OWN position (not
    # a new session), but the per-symbol cap (max_sessions_per_symbol=1) counts the session's own
    # active slot — so it would block the defensive on EVERY session. That bug left pyramid_up
    # unable to fire its defensive/adds at all (pyramid_add_queued / pyramid_defensive_queued were
    # always 0). The capital budget gate (_can_open) below still applies — new cash is still gated.
    need = defensive.quantity * defensive.target_price
    ok, why = scanner._can_open(db, need)
    if not ok:
        audit.log(db, "kss", "pyramid_defensive_capped", entity=f"kss:{row.id}",
                  symbol=row.symbol, reason=why)
        return

    pending, _ = _queue(db, {
        "symbol": row.symbol, "side": "BUY", "quantity": defensive.quantity, "price": 0.0,
        "order_type": "MARKET", "source_ref": f"pyramid:{row.id}:wave:{DEFENSIVE_WAVE_NUM}",
        "strategy_name": f"PyramidUp_{row.symbol}",
        "note": f"Pyramid-UP defensive DCA (market, trigger {defensive.target_price:g})",
    })
    defensive.status = WAVE_SENT
    defensive.pending_order_id = pending.id
    audit.log(db, "kss", "pyramid_defensive_queued", entity=f"kss:{row.id}", symbol=row.symbol,
              trigger=round(defensive.target_price, 8), market=round(market, 8))


def _maybe_queue_pyramid_add(db: Session, row: KssSession, market: float) -> None:
    """Pyramid-UP add-trigger (docs/pyramid-up-plan.md): find the lowest-n ARMED wave (n>=1 —
    the defensive rung at ``DEFENSIVE_WAVE_NUM`` is handled separately by
    ``_maybe_queue_pyramid_defensive`` and must never be mistaken for an up-add); if the market has
    reached its trigger AND the previous wave is filled AND the filled-add count is still below
    ``pyramid_up_max_adds`` AND the per-symbol cap + capital budget allow it, queue a MARKETABLE
    BUY for it (re-asserting the SAME gates a brand-new open would face — adding to an existing
    winner is still new capital at risk, never bypassed). No-op (silently) when nothing is due or
    capital is capped this tick; retried next cycle."""
    from app.config import settings

    armed = (
        db.query(KssWave)
        .filter(KssWave.session_id == row.id, KssWave.status == WAVE_ARMED,
                KssWave.wave_num >= 1)
        .order_by(KssWave.wave_num.asc())
        .first()
    )
    if armed is None or market < armed.target_price:
        return
    prev = _wave_row(db, row.id, armed.wave_num - 1)
    if prev is None or prev.status != WAVE_FILLED:
        return
    max_adds = max(0, min(settings.pyramid_up_max_adds, pyramid_up.MAX_ADDS_CAP))
    if armed.wave_num > max_adds:
        return

    from app import scanner  # lazy — scanner imports this module at load time

    # Do NOT re-assert _symbol_at_cap here (same bug as the defensive): an up-add scales THIS
    # session's own position, not a new session, but the per-symbol cap counts the session's own
    # active slot → it blocked every up-add (pyramid_add_queued was always 0). _can_open still gates.
    need = armed.quantity * armed.target_price
    ok, why = scanner._can_open(db, need)
    if not ok:
        audit.log(db, "kss", "pyramid_add_capped", entity=f"kss:{row.id}", symbol=row.symbol,
                  wave=armed.wave_num, reason=why)
        return

    pending, _ = _queue(db, {
        "symbol": row.symbol, "side": "BUY", "quantity": armed.quantity, "price": 0.0,
        "order_type": "MARKET", "source_ref": f"pyramid:{row.id}:wave:{armed.wave_num}",
        "strategy_name": f"PyramidUp_{row.symbol}",
        "note": f"Pyramid-UP add {armed.wave_num} (market, trigger {armed.target_price:g})",
    })
    armed.status = WAVE_SENT
    armed.pending_order_id = pending.id
    audit.log(db, "kss", "pyramid_add_queued", entity=f"kss:{row.id}", symbol=row.symbol,
              wave=armed.wave_num, trigger=round(armed.target_price, 8), market=round(market, 8))


def _guard_hard_sl(db: Session, row: KssSession, price: float) -> bool:
    """Fast avg-anchored hard-SL net for a NON-armed dca_down session, run by the 90s guard.

    The frozen hard SL was previously only sampled by the 30-min cycle, so a fast drop overshot
    the floor (NFP: -17.3% vs a -15% floor). This cuts a genuine deep loser (price ≤ avg×(1-sl%))
    at market between cycles. TP / trailing / DCA stay the 30-min cycle's job — this is purely the
    disaster floor, so it mirrors the hard-SL branch of manage_open_sessions (no K-trail defer: a
    hard SL is meant to realize the loss on a real loser). Returns True if it queued an exit."""
    sl_pct = row.sl_pct or 0.0  # the session's own frozen SL; 0 = off, never the global (K3)
    if sl_pct <= 0 or row.avg_price <= 0 or row.total_filled_qty <= 0:
        return False
    floor = row.avg_price * (1 - sl_pct / 100.0)
    if price > floor:
        return False
    # The 30-min cycle may already have queued this session's stop, and the guard runs every
    # 90s — without this it queues another full-size stop on every tick while the first waits.
    # Duplicates are clamped on quantity when they fill, but the FEE is charged on the
    # pre-clamp size, and a stale one approved later rewrites a finished session's status.
    if _exit_in_flight(db, row.id):
        return False
    _queue(db, {
        "symbol": row.symbol, "side": "SELL", "quantity": row.total_filled_qty,
        "price": 0.0, "order_type": "MARKET", "source_ref": f"pyramid:{row.id}:sl",
        "strategy_name": f"Pyramid_{row.symbol}",
        "note": f"Hard SL @ {price:g} (floor {floor:g}, avg {row.avg_price:g}) — 90s guard",
    })
    row.status = SESSION_STOPPED
    audit.log(db, "scheduler", "stop_queued", entity=f"kss:{row.id}", symbol=row.symbol,
              price=round(price, 8), kind="stop_loss", via="guard")
    _cancel_pending_waves(db, row.id)  # closing → kill stale DCA orders (else they orphan)
    return True


def _pyramid_up_hard_sl(db: Session, row: KssSession, price: float) -> bool:
    """Disaster floor for a not-yet-armed pyramid_up position: a momentum trade has NO DCA-down
    ladder to average a loser back, so a drop past the hard SL (``sl_pct`` below avg) is cut at
    market — the only loss-cutter before the BE+ trail arms. Returns True if it queued an exit.
    The hard SL is allowed to realize a loss (unlike K-2/K-trail, which only DEFER profit-taking
    below cost); cutting a real loser is its whole job."""
    sl_pct = row.sl_pct or 0.0  # the session's own frozen SL; 0 = off, never the global (K3)
    if sl_pct <= 0 or row.avg_price <= 0 or row.total_filled_qty <= 0:
        return False
    floor = row.avg_price * (1 - sl_pct / 100.0)
    if price > floor:
        return False
    # The 30-min cycle may already have queued this session's stop, and the guard runs every
    # 90s — without this it queues another full-size stop on every tick while the first waits.
    # Duplicates are clamped on quantity when they fill, but the FEE is charged on the
    # pre-clamp size, and a stale one approved later rewrites a finished session's status.
    if _exit_in_flight(db, row.id):
        return False
    _queue(db, {
        "symbol": row.symbol, "side": "SELL", "quantity": row.total_filled_qty,
        "price": 0.0, "order_type": "MARKET", "source_ref": f"pyramid:{row.id}:sl",
        "strategy_name": f"PyramidUp_{row.symbol}",
        "note": f"Pyramid-UP hard SL @ {price:g} (floor {floor:g}, avg {row.avg_price:g})",
    })
    row.status = SESSION_STOPPED
    audit.log(db, "scheduler", "stop_queued", entity=f"kss:{row.id}", symbol=row.symbol,
              price=round(price, 8), kind="stop_loss")
    _cancel_pending_waves(db, row.id)  # closing → kill stale armed/pending waves
    return True


def _exit_in_flight(db: Session, session_id: int) -> bool:
    """True when this session already has an exit SELL waiting in the queue.

    `check_stop` queues the sell but leaves the session ACTIVE — correctly, since it still
    holds the position until that sell fills. Without this check every following cycle
    re-evaluated the same still-ACTIVE, still-fully-filled session and queued ANOTHER
    full-size stop. Duplicates are clamped on quantity when they execute, but the fee is
    charged on the pre-clamp size, and a stale stop approved after a take-profit already
    finished the session rewrites its history from COMPLETED back to STOPPED.
    """
    from app.models import PENDING, PendingOrder

    rows = (
        db.query(PendingOrder.source_ref)
        .filter(
            PendingOrder.status == PENDING,
            PendingOrder.side == "SELL",
            PendingOrder.source_ref.like(f"pyramid:{session_id}:%"),
        )
        .all()
    )
    # The resting take-profit and the resting live stop (`_maintain_live_stop`) are maintained
    # continuously and are not "an exit in flight": counting the stop kept the deadline sweep and
    # the hard-SL net off every session that had one. Whatever exit those queue goes out as MARKET,
    # and `orders._retire_sibling_exits` takes both off the venue before it is sent.
    return any(str(r[0] or "").rsplit(":", 1)[-1] not in {"tp", "stop"} for r in rows)


def _session_eval_failed(db: Session, session_id: int, symbol: str, where: str,
                         exc: Exception) -> None:
    """Contain ONE session's failure inside an exit loop (O4): drop its uncommitted work, log
    it, and leave an audit row so the operator can see which row is sick. Must never raise -
    the next session (and, in the guard, the force-fill of queued exits) depends on it."""
    db.rollback()
    logger.exception("%s: session %s (%s) failed: %s", where, session_id, symbol, exc)
    try:
        audit.log(db, "kss", "session_eval_failed", entity=f"kss:{session_id}", symbol=symbol,
                  where=where, error=type(exc).__name__)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("could not record session_eval_failed for session %s", session_id)


def _manage_one_session(db: Session, row: KssSession, price: float) -> bool:
    """One ACTIVE session's turn in `manage_open_sessions`: queue its take-profit / stop when
    one is due. Returns True when it queued an exit (the caller lists the session as
    triggered). Its own unit of failure - the caller isolates it from the other sessions."""
    if _exit_in_flight(db, row.id):
        return False  # its stop/TP sell is already queued — re-queueing would duplicate it
    if row.strategy_mode == "pyramid_up":
        # Defensive-DCA trigger FIRST (reversal-flip): if price has fallen to the
        # defensive rung, fill it now — the session flips to dca_down in
        # _handle_pyramid_up_fill and the up-add loop below becomes moot (its ARMED
        # waves get cancelled on the flip).
        _maybe_queue_pyramid_defensive(db, row, price)
        # Add-trigger loop (docs/pyramid-up-plan.md): queue the next armed add-on once
        # price clears its trigger, the prior add is filled, and capital caps allow it.
        # Exit (TP/trail/SL) is the existing _evaluate_dynamic_exit below — pyramid_up
        # never queues a DCA-down wave, so it never falls through to py.check_tp.
        _maybe_queue_pyramid_add(db, row, price)
        if row.total_filled_qty > 0:
            if _evaluate_dynamic_exit(db, row, price):
                if row.status != SESSION_ACTIVE:
                    return True
            elif _pyramid_up_hard_sl(db, row, price):
                # not armed / still accumulating → the hard SL is the only floor (no
                # DCA-down).
                return True
        return False
    if row.total_filled_qty <= 0:
        return False
    if _evaluate_dynamic_exit(db, row, price):
        # the dynamic channel took over this session this tick — skip the frozen exits
        # + DCA.
        if row.status != SESSION_ACTIVE:
            return True
        return False
    if row.tp_trail_floor > 0:
        # An armed v2 take-profit-then-trail session belongs ENTIRELY to the 90s guard
        # (docs/tp-then-trail-2026-09-14.md): it ratchets the stop and sells at market
        # there. Suppressing only the TP branch here would leave `check_stop` below
        # running on the SAME `peak_price` v2 ratchets — so a legacy `trailing_pct` set
        # back above 0 would exit off v2's high-water mark, below v2's floor, on the
        # slow cycle. One owner per session.
        return False
    py = _to_pyramid(row)
    # 1.5 live maker: the exit already rests on the exchange (sync_resting_tp), so
    # triggering a market TP here would sell the same inventory twice.
    res = None if orders.tp_rests() else py.check_tp(price)
    if res and not _tp_clears_cost(db, row.symbol, price):
        # K-2 defer: market hit the session TP but it would realize below true cost+fees.
        py.status = PyramidSessionStatus.ACTIVE
        audit.log(db, "scheduler", "tp_deferred", entity=f"kss:{row.id}",
                  symbol=row.symbol, price=price)
        res = None  # fall through to the stop-loss check below
    if res:
        _queue(db, res["order"])
        _save_state(row, py)
        audit.log(db, "scheduler", "tp_queued", entity=f"kss:{row.id}",
                  symbol=row.symbol, price=price)
        _cancel_pending_waves(db, row.id)  # session closing → kill stale DCA orders
        return True                        # (else they fill later into a position no
                                           # session owns = orphan)
    else:
        # check_stop also updates peak_price; always save so the high-water
        # mark is persisted even when neither exit triggers.
        res = py.check_stop(price)
        if (res and res.get("action") == "trailing_stop"
                and not _tp_clears_cost(db, row.symbol, price)):
            # K-trail: a trailing stop must only LOCK PROFIT, never sell below the true
            # cost basis + fees. Defer — the hard stop-loss (sl_pct) still cuts genuine
            # losers; the position rides so DCA can pull avg down toward TP.
            audit.log(db, "scheduler", "trailing_deferred", entity=f"kss:{row.id}",
                      symbol=row.symbol, price=price)
            _save_state(row, py)  # persist the peak high-water mark
        elif res:
            _queue(db, res["order"])
            _save_state(row, py)
            audit.log(
                db, "scheduler", "stop_queued", entity=f"kss:{row.id}",
                symbol=row.symbol, price=price, kind=res["action"],
            )
            _cancel_pending_waves(db, row.id)  # session closing → kill stale DCA orders
            return True
        else:
            _save_state(row, py)
    return False


def manage_open_sessions(db: Session) -> list[int]:
    """
    Check every ACTIVE session against the live price and queue a TP sell when the
    take-profit threshold is reached. Used by the background scheduler. Returns the
    session ids that triggered TP. The TP sell still goes through the approval queue.

    K-2: a TP that would realize below the true aggregate cost basis (+2x fee) is DEFERRED
    (session stays ACTIVE) instead of selling at a loss.

    Dynamic trailing channel: when ``kss_dynamic_tp_enabled``, a session that has cleared
    ``avg×(1+distance%)`` is handled by ``_evaluate_dynamic_exit`` (it supersedes the frozen
    take-profit + trailing for that session); everything else uses the frozen exits unchanged.
    """
    from app.market import get_current_prices

    active = db.query(KssSession).filter(KssSession.status == SESSION_ACTIVE).all()
    triggered: list[int] = []
    # `if active:` rather than an early `return []`: the only session in the book can be a
    # stranded TP_TRIGGERED one (see _reconcile_tp_triggered below) with nothing ACTIVE at
    # all — an early return used to skip the watchdogs below it, forever, for exactly that case.
    if active:
        prices = get_current_prices(list({s.symbol for s in active}))
        for row in active:
            # One bad row used to abort this loop and leave every later session unevaluated for
            # the tick - its take-profit / stop never queued (O4). Each session is its own unit,
            # committed on its own so one rollback can't take a sibling's queued exit with it.
            sid, sym = row.id, row.symbol
            try:
                price = prices.get(sym)
                if not price:
                    continue
                queued = _manage_one_session(db, row, price)
                db.commit()
                if queued:
                    triggered.append(sid)
            except Exception as exc:
                _session_eval_failed(db, sid, sym, "manage", exc)
    # Watchdogs: re-attempt a dead ladder's next rung (_rearm_dead_ladders) and finalise/flag a
    # TP_TRIGGERED session its exit never actually closed (_reconcile_tp_triggered). Run
    # unconditionally (not nested under `if active:`) so a session that is itself the ONLY one
    # in the book and not ACTIVE — the stranded TP_TRIGGERED shape this exists to fix — still
    # gets reconciled. Runs AFTER the commit above so it sees a fresh, fully up to date view of
    # anything the loop just closed/queued this same pass.
    # Each watchdog is isolated from the other: one failing must not skip its sibling.
    for watchdog in (_rearm_dead_ladders, _reconcile_tp_triggered):
        try:
            watchdog(db)
        except Exception:
            db.rollback()
            logger.exception("%s failed", getattr(watchdog, "__name__", "watchdog"))
    db.commit()
    return triggered


# --- live resting take-profit (live-readiness 1.5) ----------------------

# Relative change worth a cancel + replace. avg only moves on a fill, so anything above
# float noise is a real move; the threshold only stops churn on an unchanged target.
_TP_DRIFT = 1e-6


def _drifted(current: float, desired: float) -> bool:
    return abs(current - desired) > max(abs(current), abs(desired), 1e-12) * _TP_DRIFT


def _k2_floor_price(db: Session, symbol: str) -> float:
    """Lowest price a resting TP may sit at without realizing below the TRUE aggregate cost
    basis + 2x fee — the K-2 invariant applied in advance instead of at trigger time. 0.0
    when there is no aggregate basis to clear."""
    from app import costengine
    from app.models import Position

    pos = db.query(Position).filter(Position.symbol == symbol).one_or_none()
    if pos is None or pos.quantity <= 0 or pos.avg_entry_price <= 0:
        return 0.0
    return pos.avg_entry_price * (1 + costengine.min_profit_pct() / 100.0)


def _trail_after_tp(db: Session, row: KssSession, price: float) -> bool:
    """Take-profit then trail v2 (docs/tp-then-trail-2026-09-14.md): once price reaches the
    session's take-profit target, do NOT sell — arm a trailing stop whose FLOOR is that target,
    ratchet the stop up behind the peak, and sell at market only when price falls back to the
    stop. The trade can therefore only end at the target or above.

    Deliberately separate from the v1 Ride & Trail dynamic channel (``trail_active`` /
    ``_evaluate_dynamic_exit``): this never sets ``trail_active``, so it can't wake v1's code
    paths (``_evaluate_dynamic_exit``, ``sync_resting_tp``'s target bump, the watchdog guards).
    Armed ⇔ ``row.tp_trail_floor > 0``. Reuses ``trail_sl_price``/``peak_price`` for its own
    ratchet once armed.

    Returns True when it OWNED this tick (armed / ratcheted / exited) — the caller must not run
    any other exit branch for this session this tick. False leaves the session exactly where it
    was (the knob is off, this is a pyramid_up session, nothing is filled, the session isn't
    ACTIVE, or price hasn't reached the target yet).

    Live note: under the resting model, arming retires the venue's resting LIMIT take-profit the
    same way ``sync_resting_tp``'s stale-row sweep does (REJECTED + reason, ``exchange_order_id``
    left in place so ``sync_resting_orders`` cancels it on the venue next pass — see
    ``orders._retire_sibling_exits`` for the sibling pattern). The eventual exit is still a MARKET
    sell queued by the guard loop like every other risk exit — that fallback is unchanged — but
    every ratchet also calls ``_maintain_live_stop`` (task 1.10) to keep a venue-side
    STOP_LOSS_LIMIT resting at the current stop, so the venue itself executes the breach in
    microseconds when the knob is on; a failed/off/paper stop just leaves the MARKET fallback
    as the only defence, exactly like today."""
    from app.config import settings

    pct = settings.kss_trail_after_tp_pct
    if pct <= 0 and row.tp_trail_floor > 0 and row.status == SESSION_ACTIVE:
        # The knob was switched off while this session was armed. Every other exit path skips an
        # armed session (this one owns it), so leaving the flag set would strand the position with
        # NO exit at all — the 2026-09-09 shape where a profit-taking preference silently disarmed
        # a floor. Disarm instead: the fixed take-profit is re-queued by `sync_resting_tp` and the
        # hard-SL net resumes on the very next tick.
        row.tp_trail_floor = 0.0
        row.trail_sl_price = 0.0
        audit.log(db, "scheduler", "tp_trail_disarmed", entity=f"kss:{row.id}", symbol=row.symbol,
                  price=round(price, 8), reason="knob off")
        return False
    if (pct <= 0 or row.strategy_mode == "pyramid_up"
            or row.total_filled_qty <= 0 or row.status != SESSION_ACTIVE):
        return False

    if row.tp_trail_floor <= 0:
        # Not armed yet: arm once price clears both the session's own TP target and the K-2
        # floor, and the arming price itself clears true cost (the same guard a triggered TP
        # or a resting exit gets — arming must not lock in a channel whose floor is a loss).
        target = max(_to_pyramid(row).estimated_tp_price, _k2_floor_price(db, row.symbol))
        if price < target or not _tp_clears_cost(db, row.symbol, price):
            return False
        row.tp_trail_floor = target
        row.trail_sl_price = target
        row.peak_price = price
        audit.log(db, "scheduler", "tp_trail_armed", entity=f"kss:{row.id}", symbol=row.symbol,
                  price=round(price, 8), floor=round(target, 8), trail_pct=pct)
        for tp in (
            db.query(PendingOrder)
            .filter(PendingOrder.source_ref == f"pyramid:{row.id}:tp",
                    PendingOrder.order_type == "LIMIT",
                    PendingOrder.status == models.PENDING)
            .all()
        ):
            tp.status = models.REJECTED
            tp.reviewer = "tp-trail"
            tp.reject_reason = "resting-tp: superseded by trail-after-tp"
            tp.decided_at = utcnow()
        return True

    # Armed: ratchet the stop up behind the peak, never down, never below the floor.
    peak = max(row.peak_price or 0.0, price)
    stop = max(row.tp_trail_floor, peak * (1 - pct / 100.0), row.trail_sl_price or 0.0)
    row.peak_price = peak
    row.trail_sl_price = stop
    if price <= stop:
        if not _tp_clears_cost(db, row.symbol, price):
            # K-2: price gapped (or the app was down) straight through the floor to below the true
            # cost + fees. This channel exists to LOCK a profit; there is none left to lock, so
            # defer like every other take-profit. Deferring by DISARMING, not by holding on: an
            # armed session is skipped by the hard-SL net and the slow cycle's exits alike, and a
            # deferred take-profit must never suppress a risk exit. The session is an ordinary one
            # again from this very tick, and arms anew if price makes it back to the target.
            return _disarm_trail_below_cost(db, row, price, stop)
        _queue_dynamic_exit(db, row, "tp", price)
        audit.log(db, "scheduler", "tp_trail_exit", entity=f"kss:{row.id}", symbol=row.symbol,
                  price=round(price, 8), stop=round(stop, 8),
                  floor=round(row.tp_trail_floor, 8), peak=round(peak, 8))
        return True
    # Not exiting this tick — only now is it worth keeping the venue-side stop in step with the
    # ratchet. Maintaining it BEFORE the exit check would place (or cancel-and-replace) a stop on
    # the very tick the market sell is queued, and `_retire_sibling_exits` would immediately cancel
    # it again: a cancel does NOT refund Binance's unfilled-order count, so that is pure budget
    # burned on an order that never had a chance to work.
    _maintain_live_stop(db, row, price)
    return True


def _disarm_trail_below_cost(db: Session, row: KssSession, price: float, stop: float) -> bool:
    """Drop an armed take-profit-then-trail whose exit would break K-2 (see ``_trail_after_tp``).
    Returns that function's answer: False, the caller's other exits (the hard SL first) own this
    tick — or True when taking the venue-side stop down revealed it had filled after all."""
    resting = _live_stop_row(db, row.id)  # live + knob only; its limit was gapped through
    if resting is not None and resting.exchange_order_id and orders._cancel_resting(db, resting):
        if resting.status == models.PENDING:
            resting.status = models.REJECTED
            resting.reviewer = "live-stop"
            resting.reject_reason = "resting-stop: trail disarmed below cost"
            resting.decided_at = utcnow()
        if row.status != SESSION_ACTIVE or row.total_filled_qty <= 0:
            return True
    audit.log(db, "scheduler", "tp_deferred", entity=f"kss:{row.id}", symbol=row.symbol,
              price=round(price, 8), stop=round(stop, 8), floor=round(row.tp_trail_floor, 8),
              via="tp_trail_disarmed")
    row.tp_trail_floor = 0.0
    row.trail_sl_price = 0.0
    return False


def _resting_tp_rows(db: Session) -> list[PendingOrder]:
    """Every queued RESTING (maker LIMIT) take-profit order (one per session at most).

    ``pyramid:{id}:tp`` is ambiguous: this is also the ``source_ref`` a MARKET dynamic-TP exit
    uses (``_queue_dynamic_exit``/``check_tp``). Filtering on ``order_type == "LIMIT"`` is what
    scopes this to the resting maker exit this module manages — without it, the stale-row sweep
    in ``sync_resting_tp`` would REJECT a MARKET tp exit the position-guard is trying to
    force-fill in the very same tick (its session is no longer ACTIVE by then), stranding the
    session TP_TRIGGERED with no exit anywhere.
    """
    return (
        db.query(PendingOrder)
        .filter(
            PendingOrder.status == models.PENDING,
            PendingOrder.source == "kss",
            PendingOrder.order_type == "LIMIT",
            PendingOrder.source_ref.like("pyramid:%:tp"),
        )
        .all()
    )


def sync_resting_tp(db: Session) -> dict:
    """Keep one resting take-profit SELL per ACTIVE session on the exchange (live maker only).

    The other half of the 1.5 model shift: rather than waiting for the market to reach the
    take-profit and then selling at market, the exit rests on the book from the moment a
    session holds inventory. Its target follows the session average — every wave fill lowers
    avg, so the order is cancelled and re-queued at the new price (the plan's "cancel+replace
    on avg change"). The price never sits below the K-2 floor, so an exit placed in advance
    can no more realize under the true cost basis than a triggered one could.

    This only maintains the *queue*: `orders.sync_resting_orders` does the placing, and a TP
    whose session is no longer ACTIVE is rejected here, which is what takes it off the book.
    No-op unless `orders.tp_rests()` — the live resting model, or the paper touch model
    (where the queued LIMIT row is filled by a 1-minute candle touch instead of the venue).
    Returns counts for the cycle summary.
    """
    out = {"queued": 0, "replaced": 0, "dropped": 0}
    if not orders.tp_rests():
        return out

    live_sessions: set[int] = set()
    for row in db.query(KssSession).filter(KssSession.status == SESSION_ACTIVE).all():
        if row.tp_trail_floor > 0:
            # v2 take-profit-then-trail is armed: its exit is the guard's market sell at the
            # ratcheted stop, never a re-queued resting LIMIT take-profit. Skip entirely (not
            # added to live_sessions either) so the stale-row sweep below sweeps any leftover
            # TP row for it.
            continue
        py = _to_pyramid(row)
        qty = py.total_filled_qty
        # Quantise DOWN to the venue's LOT_SIZE step before this quantity is ever written to
        # the DB, or book and venue can disagree (INJ session 18, live: the DB wrote
        # 24.189999999999998, Binance floored the SAME order to 24.18 — the 0.01 residue that
        # produced this book's orphan sweeps once the TP filled). Reuses the session's already
        # loaded step (no extra exchange-info round trip). Never rounds UP (_floor_to_step's
        # own invariant), and never lets flooring push the exit below minQty — an exit is
        # never gated/shrunk to nothing, so a qty that would floor under minQty is left exactly
        # as it was computed.
        floored_qty = _floor_to_step(qty, py._step_size)
        if floored_qty >= py._min_qty:
            qty = floored_qty
        # An ARMED session's exit belongs to the trailing channel, not to the fixed take-profit.
        # The guard's ride branch says it "suppresses the fixed TP" — but under the maker model
        # that TP is no longer in the guard, it is RESTING ON THE EXCHANGE, and it fills whatever
        # the guard believes. Measured on the live book 2026-09-06: 25 of 29 exits were the
        # resting TP and only 3 were trailing, because the resting order always got there first.
        # Once armed the target becomes the ratcheting spike-grab ceiling (SL x (1+gap)), which
        # rises with the peak, so `sync_resting_orders`' existing cancel+replace walks the exit UP
        # behind the runner instead of capping it.
        #
        # UP, never down. At the arm tick the ceiling is only `avg × lock × gap` = avg×1.071 at the
        # live settings, which is BELOW the fixed take-profit of every wide-TP coin in the book (ARB
        # 10.9, DASH 10.9, PROM/NFP/HFT 15.0). Replacing the fixed order with the ceiling there would
        # hand back 3-8 points of the exit the session already had resting. Take whichever is higher:
        # the trailing stop still protects the downside, so keeping the wider target costs nothing.
        target = py.estimated_tp_price
        if row.trail_active and row.trail_sl_price > 0:
            target = max(target, dynamic_exit.compute_tp(sl=row.trail_sl_price, avg=row.avg_price))
        price = max(target, _k2_floor_price(db, row.symbol))
        if qty <= 0 or price <= 0:
            continue
        live_sessions.add(row.id)
        existing = next(
            (o for o in _resting_tp_rows(db) if o.source_ref == f"pyramid:{row.id}:tp"), None
        )
        if existing is None:
            _queue(db, {
                "symbol": row.symbol, "side": "SELL", "quantity": qty, "price": price,
                "order_type": "LIMIT", "source_ref": f"pyramid:{row.id}:tp",
                "strategy_name": f"Pyramid_{row.symbol}",
                "note": f"resting TP {qty} @ {price:.6f} (avg={py.avg_price:.6f})",
            })
            out["queued"] += 1
        elif _drifted(existing.price, price) or _drifted(existing.quantity, qty):
            # A wave filled: avg (and the size to exit) moved, so the resting exit must move
            # with it. Cancel first — the venue refusing means we leave it and retry.
            # HONEST ABOUT THE WINDOW: this re-PRICES the row; `orders.sync_resting_orders` is what
            # PLACES it, on a later pass. Priced is not placed, so between the cancel here and that
            # pass the venue holds no exit for this position (the in-app 90s guard and the hard SL
            # still run — the risk is unattended fill-through, not an unprotected position). An
            # earlier comment here claimed the opposite; it was wrong. Closing the window means
            # placing the replacement inline, which is not this function's job today.
            if existing.exchange_order_id and not orders._cancel_resting(db, existing):
                continue
            # Taking it off the book may have booked a fill that beat the cancel, which marks
            # the row EXECUTED. Re-pricing an executed exit would resurrect a filled order —
            # leave it, and the next pass queues a fresh TP for whatever is still held.
            if existing.status != models.PENDING:
                continue
            orders.reprice_resting_order(existing, price=price, quantity=qty)
            audit.log(db, "kss", "tp_replaced", entity=f"kss:{row.id}", symbol=row.symbol,
                      price=round(price, 8), qty=round(qty, 8))
            out["replaced"] += 1

    # A session that stopped or completed must not keep an exit on the book.
    for order in _resting_tp_rows(db):
        try:
            session_id = int(str(order.source_ref).split(":")[1])
        except (IndexError, ValueError):
            continue
        if session_id not in live_sessions:
            order.status = models.REJECTED
            order.reviewer = "resting-tp"
            order.reject_reason = _resting_tp_drop_reason(db, session_id)
            order.decided_at = utcnow()
            out["dropped"] += 1

    db.commit()
    return out


def _resting_tp_drop_reason(db: Session, session_id: int) -> str:
    """Why ``sync_resting_tp``'s stale-row sweep dropped a resting TP row — the forensic trail
    should never again require inference (live evidence: EIGEN session 15, orders 39/43,
    ``reject_reason`` was NULL and the real cause had to be reconstructed from a sibling MARKET
    order's timestamp). Mirrors the wording style of ``_cancel_pending_waves``'s ``reason`` /
    ``_reap_orphan_rungs``'s ``"session ended (orphan rung swept)"``."""
    sess = db.get(KssSession, session_id)
    if sess is None:
        return "resting-tp: session no longer exists"
    if sess.status != SESSION_ACTIVE:
        return f"resting-tp: session no longer active ({sess.status})"
    return "resting-tp: session flat or unpriced"


# Last price the position-guard saw per session — for crash-detect (in-memory, best-effort; resets
# on restart). The guard loop is the only writer.
_guard_last_price: dict[int, float] = {}


def _crash_exit(db: Session, row: KssSession, price: float) -> bool:
    """Crash-detect (§10.3): a drop greater than ``kss_crash_drop_pct`` since the guard's last
    observation, with price at/below the SL, fires an IMMEDIATE market exit (caps further bleed on a
    gap). Returns True if it queued an exit. ``0`` disables it."""
    from app.config import settings

    pct = settings.kss_crash_drop_pct
    last = _guard_last_price.get(row.id)
    _guard_last_price[row.id] = price
    if pct <= 0 or not last or last <= 0:
        return False
    drop = (last - price) / last * 100.0
    if drop > pct and row.trail_sl_price > 0 and price <= row.trail_sl_price:
        _queue_dynamic_exit(db, row, "trail_sl", price)
        audit.log(db, "scheduler", "gap_exit", entity=f"kss:{row.id}", symbol=row.symbol,
                  price=round(price, 8), drop_pct=round(drop, 2))
        return True
    return False


def _live_stop_row(db: Session, session_id: int) -> PendingOrder | None:
    """The session's current resting live stop, if any (one row max — see ``_maintain_live_
    stop``). Ordered defensively: an unexpected duplicate PENDING row (there should never be
    one) resolves to the newest rather than raising."""
    return (
        db.query(PendingOrder)
        .filter(
            PendingOrder.source == "kss",
            PendingOrder.order_type == "STOP",
            PendingOrder.source_ref == f"pyramid:{session_id}:stop",
            PendingOrder.status == models.PENDING,
        )
        .order_by(PendingOrder.id.desc())
        .first()
    )


def _maintain_live_stop(db: Session, row: KssSession, price: float) -> None:
    """LIVE only (task 1.10 / §10.2): keep a STOP_LOSS_LIMIT SELL resting on the exchange at
    the session's current ``trail_sl_price``, so the venue executes the stop in microseconds
    instead of the ~90s guard detecting the breach after the fact and sending a MARKET sell
    (measured 2026-09-14: those filled 0.09-0.34% BELOW the intended stop).

    One row per armed session: ``source="kss"`` (``_book_delta`` only fires the KSS fill hook
    for that source), ``source_ref=f"pyramid:{row.id}:stop"``, ``order_type="STOP"`` — a value
    no other path matches, so it is naturally invisible to ``orders.sync_resting_orders``
    (both queries there key on ``order_type == "LIMIT"``) and is explicitly excluded from
    ``orders.auto_fill_due_orders`` (a stop's trigger price sits BELOW the market by
    construction, which would otherwise read as "due" on almost every tick). It IS reconciled
    by ``orders.reconcile_live_orders`` for free — that function only filters on
    ``exchange_order_id``/status — and its fill is routed to a PROFITABLE session completion by
    ``handle_fill_event``'s ``"stop"`` branch.

    Gate: OFF unless the knob, live trading, and live keys are all on, the session is ACTIVE,
    holds inventory, and has a positive stop. Paper and disabled-live short-circuit on the very
    first ``and`` term without ever importing/calling ``execution`` — zero venue calls.

    Never raises: any venue error (placement, cancel, or an unexpected bug in this function
    itself) is logged and audited as ``live_stop_failed``; the ~90s guard's own MARKET fallback
    is what actually protects the position when this optimisation fails.
    """
    from app import execution
    from app.config import settings

    if not (
        settings.kss_live_stop_orders
        and settings.live_trading
        and execution.live_enabled()
        and row.trail_sl_price > 0
        and row.total_filled_qty > 0
        and row.status == SESSION_ACTIVE
    ):
        return

    try:
        py = _to_pyramid(row)
        qty = _floor_to_step(row.total_filled_qty, py._step_size)
        if qty < py._min_qty:
            return  # nothing step-legal to protect — never gate/shrink an exit to fit

        existing = _live_stop_row(db, row.id)

        if existing is not None:
            threshold = existing.price * (1 + settings.kss_stop_ratchet_step_pct / 100.0)
            if row.trail_sl_price < threshold:
                return  # not enough of a move yet — leave the resting stop alone
            if row.stop_replaces >= settings.kss_stop_max_replaces:
                capped_before = (
                    db.query(AuditLog)
                    .filter(AuditLog.action == "live_stop_replace_capped",
                            AuditLog.entity == f"kss:{row.id}")
                    .first()
                )
                if capped_before is None:
                    audit.log(db, "scheduler", "live_stop_replace_capped",
                              entity=f"kss:{row.id}", symbol=row.symbol,
                              replaces=row.stop_replaces, cap=settings.kss_stop_max_replaces)
                return  # keep the resting stop — it still protects

        # A ratchet is an optimisation, NEVER an exit: it must yield to the same order-count/
        # rate budget a real BUY would, unlike the exit path this function is not on.
        if execution.rate_hold_active():
            audit.log(db, "scheduler", "live_stop_deferred", entity=f"kss:{row.id}",
                      symbol=row.symbol, reason="rate hold active")
            return
        try:
            execution.assert_order_budget_available()
        except Exception as exc:
            audit.log(db, "scheduler", "live_stop_deferred", entity=f"kss:{row.id}",
                      symbol=row.symbol, reason=str(exc))
            return

        old_price = existing.price if existing is not None else None
        if existing is not None:
            if not orders._cancel_resting(db, existing):
                return  # refused: the old stop still protects — never run two live stops
            if existing.status == models.PENDING:
                existing.status = models.REJECTED
                existing.reviewer = "live-stop"
                existing.reject_reason = "resting-stop: replaced (ratchet)"
                existing.decided_at = utcnow()
            db.flush()
            # The cancel raced the venue: a fill it booked along the way may have already
            # completed the session (handle_fill_event's "stop" branch) — placing a fresh stop
            # for a flat/ended session would orphan a live order nothing manages any more.
            if row.status != SESSION_ACTIVE or row.total_filled_qty <= 0:
                return

        from app.data.providers import live_provider
        from app.kss.precision import price_precision

        pair = live_provider().pair(row.symbol)
        stop_price = row.trail_sl_price
        limit_price = round(
            stop_price * (1 - settings.kss_stop_limit_slip_pct / 100.0),
            price_precision(stop_price),
        )
        res = execution.place_live_stop_order(pair, qty, stop_price, limit_price)
        if not res.get("raw_id"):
            raise RuntimeError(f"live stop placement rejected: {res.get('status')}")

        status = str(res.get("status") or "").lower()
        new_order = PendingOrder(
            symbol=row.symbol, side="SELL", order_type="STOP", quantity=qty,
            price=stop_price, source="kss", source_ref=f"pyramid:{row.id}:stop",
            status=models.PENDING, exchange_order_id=str(res["raw_id"]),
            exchange_status=(
                None if status in orders._TERMINAL_EXCHANGE_STATUS else (status or None)
            ),
        )
        db.add(new_order)
        db.flush()

        if old_price is not None:
            row.stop_replaces += 1
            audit.log(db, "scheduler", "live_stop_replaced", entity=f"kss:{row.id}",
                      symbol=row.symbol, old_stop=round(old_price, 8),
                      new_stop=round(stop_price, 8), replaces_so_far=row.stop_replaces)
        else:
            audit.log(db, "scheduler", "live_stop_placed", entity=f"kss:{row.id}",
                      symbol=row.symbol, stop=round(stop_price, 8),
                      limit=round(limit_price, 8), qty=round(qty, 8))
    except Exception:
        logger.exception("live stop maintenance failed for session %s (%s)", row.id, row.symbol)
        audit.log(db, "scheduler", "live_stop_failed", entity=f"kss:{row.id}", symbol=row.symbol)


def _force_fill_queued_exits(db: Session) -> None:
    """Fill EVERY queued KSS exit SELL NOW, freeze-immune. reviewer="guard" is a non-AUTO reviewer,
    so a circuit-breaker freeze never blocks a protective exit — this also rescues SL/deadline
    SELLs the 30-min cycle queued but could not fill for some other reason (e.g. still resting
    on the exchange, or the touch model hadn't seen a touch yet). `auto_fill_due_orders` no
    longer no-ops wholesale on a freeze (it filters BUYs per order via `orders.freeze_blocks`
    and never blocks a SELL on any path — see its docstring), but this stays the fast,
    freeze-immune backstop the 90s guard/fast loop rely on. Exits reduce risk and are never
    gated (the never-gate-exits rule).

    Shared by `run_position_guard` (the 90s guard) and `run_fast_exit` (the WS-fed fast loop) —
    identical force-fill behaviour either way, one place to keep it correct.

    A4: `orphan:%` (queued by manage_orphan_positions) is included too — those are MARKET
    sweeps of leftover position quantity, and without this rescue they sit PENDING forever
    while the breaker is frozen, exactly when a losing streak makes the exit most needed."""
    from sqlalchemy import or_

    from app.models import PENDING, PendingOrder

    resting = orders.tp_rests()  # a standing LIMIT take-profit (venue or paper touch model)
    for o in (db.query(PendingOrder)
              .filter(PendingOrder.status == PENDING, PendingOrder.side == "SELL",
                      or_(PendingOrder.source_ref.like("pyramid:%"),
                          PendingOrder.source_ref.like("orphan:%")))
              .all()):
        ref = str(o.source_ref or "")
        # 1.5: a pyramid take-profit is a STANDING limit exit sitting on the exchange, not a
        # protective one. Force-filling it here would pull it off the book and re-place it —
        # churn at best, an orphaned live order at worst — and it is not what this guard is for.
        # Risk exits (sl / trailing / deadline / crash) are MARKET and still fill immediately.
        # `orphan:tp` is a MARKET sweep with no resting leg — key the skip on the `pyramid:`
        # prefix, not the `:tp` suffix alone, or an orphan TP would be wrongly left to rot.
        # `pyramid:{id}:tp` is ALSO the ref a MARKET dynamic-TP exit uses (_queue_dynamic_exit /
        # check_tp) — the discriminator must be order_type, not the ref shape alone, or this
        # skip swallows that MARKET exit too (it never rests, so nothing else force-fills it —
        # a session ends TP_TRIGGERED holding inventory with no exit anywhere).
        # A STOP row is the venue-side protective stop (`_maintain_live_stop`), resting below the
        # market on purpose: approving it cancels it and re-sends it as a limit BELOW the market,
        # i.e. destroys the stop or sells the position in a healthy market. It is never "queued":
        # the session's MARKET exit is what cancels it when it is time to go.
        if o.order_type == "STOP":
            continue
        if resting and o.order_type == "LIMIT" and ref.startswith("pyramid:") and ref.endswith(":tp"):
            continue
        try:
            orders.approve_order(db, o.id, reviewer="guard")
        except Exception:  # a fill error must not kill the guard
            logger.exception("position-guard fill failed for order %s", o.id)

    # 1.5: a session this guard just closed can still have rungs or its take-profit resting on
    # the exchange. Take them off the book NOW — waiting for the 30-min cycle would leave live
    # orders behind a position that no longer exists.
    if resting:
        sync_resting_tp(db)
        orders.sync_resting_orders(db)


def _guard_one_session(db: Session, row: KssSession, price: float, dyn: bool) -> bool:
    """One ACTIVE, inventory-holding session's turn in `run_position_guard`: crash-detect /
    dynamic channel / v2 trail when armed, the hard-SL net otherwise. Returns True when the
    session left ACTIVE this tick. Its own unit of failure - the caller isolates it."""
    before = row.status
    # The armed channel may only OWN a session while it can actually act. A session that
    # armed while the feature was on, and is still open when it is switched off, matched
    # `trail_active` here, had `_evaluate_dynamic_exit` return immediately (it is gated on
    # the same toggle), and never reached the `elif` — so its hard stop silently fell from
    # this 90s guard to the 15-minute cycle. Seen live 2026-09-09 within minutes of
    # switching the feature off for an A/B: PUMP #47, armed, wave 2 of 3, unprotected.
    # `kss_dynamic_tp_enabled` is a profit-taking preference; the hard SL is the disaster
    # floor, and a preference must never be able to disarm the floor. pyramid_up arms at
    # BE+ independently of the toggle, so it keeps the channel either way.
    if _trail_after_tp(db, row, price):
        # v2 take-profit-then-trail owns this session this tick (armed / ratcheted /
        # exited) — it never sets trail_active, so it must be checked FIRST or an
        # armed-v2 session with total_filled_qty > 0 would otherwise fall to the
        # hard-SL branch below and get double-managed.
        pass
    elif row.trail_active and (dyn or row.strategy_mode == "pyramid_up"):
        # Armed: the dynamic Ride&Trail channel owns this session (crash-detect + trail/exit).
        if not _crash_exit(db, row, price):
            _evaluate_dynamic_exit(db, row, price)  # channel: exit or ratchet
        _maintain_live_stop(db, row, price)
    elif not (dyn and _crash_exit(db, row, price)):
        # Non-armed: fast avg-anchored hard-SL net between 30-min cycles (crash-detect first
        # when the dynamic feature is on). pyramid_up has no DCA-down floor of its own.
        if row.strategy_mode == "pyramid_up":
            _pyramid_up_hard_sl(db, row, price)
        else:
            _guard_hard_sl(db, row, price)
    return row.status != before and row.status != SESSION_ACTIVE


def _flush_waiting_live_exits(db: Session) -> None:
    """Send risk exits already in the queue before the guard asks for prices. A live MARKET SELL
    needs no price, but the fetch below can burn a timeout per symbol while the feed is down.

    Live only: a paper MARKET fill is booked AT the ticker, so filling it before the forced fetch
    would book an older cached price, and without a feed it cannot fill anyway. Never raises: the
    hard-SL pass and the flush at the end of the tick must still run."""
    from app import execution
    from app.models import PENDING, PendingOrder

    try:
        if not execution.live_enabled():
            return
        refs = (db.query(PendingOrder.source_ref)
                .filter(PendingOrder.status == PENDING, PendingOrder.side == "SELL",
                        PendingOrder.order_type == "MARKET").all())
        if any(orders._is_market_exit(ref) for (ref,) in refs):
            _force_fill_queued_exits(db)
    except Exception:
        logger.exception("position-guard early exit flush failed")
        db.rollback()


def run_position_guard(db: Session) -> dict:
    """Fast, lightweight exit guard (§10.1) — decoupled from the 30-min scan. With a FRESH ticker it
    (a) runs crash-detect + the dynamic channel on ARMED (trailing) sessions, (b) runs a fast
    avg-anchored hard-SL net on NON-armed filled sessions (so the frozen hard SL is checked every
    ~90s instead of only every 30 min — the fix for the NFP -17.3% overshoot), and (c) EXECUTES any
    queued KSS exit SELL immediately, freeze-immune. Cheap: tickers only, no universe/backtest/Grok."""
    from app.config import settings
    from app.market import get_current_prices

    _flush_waiting_live_exits(db)  # first: a queued exit must not wait behind the price fetch

    # Guard every ACTIVE session that holds inventory — armed ones need the dynamic channel, the
    # rest need the hard-SL net. (The hard SL is always-on safety, independent of the dynamic-TP
    # toggle.) Nothing filled → nothing to protect.
    active = (db.query(KssSession)
              .filter(KssSession.status == SESSION_ACTIVE,
                      KssSession.total_filled_qty > 0)
              .all())
    dyn = settings.kss_dynamic_tp_enabled
    exited: list[int] = []
    held = {s.symbol for s in active}
    prices: dict[str, float] = {}
    # try/finally: queued exit SELLs are force-filled even when something above raises - they
    # used to wait for the next tick (O4), and an exit is never to be slowed. A failure of the
    # price fetch still propagates, so the scheduler's last-guard stamp stays stale.
    try:
        if active:
            prices = get_current_prices(list(held), force=True)  # bypass TTL cache
            for row in active:
                # One bad row used to abort this loop: every later session's hard SL went
                # unchecked for the tick. Per-session unit, committed on its own (O4).
                sid, sym = row.id, row.symbol
                try:
                    price = prices.get(sym)
                    if not price:
                        continue
                    left = _guard_one_session(db, row, price, dyn)
                    db.commit()
                    if left:
                        exited.append(sid)
                except Exception as exc:
                    _session_eval_failed(db, sid, sym, "guard", exc)
    finally:
        _force_fill_queued_exits(db)
        price_watch.observe(held, prices)  # memory only; the alert goes out on its own loop
    return {"checked": len(active), "exited": exited}


def run_fast_exit(db: Session) -> dict:
    """Fast take-profit loop (docs/plan/live-readiness-plan.md task 1.11): while the WS price
    feed is registered and fresh, re-check every ACTIVE ``dca_down`` session that is ARMED
    (``tp_trail_floor > 0``) or already in profit (``price >= avg_price``) against the EXISTING
    ``_trail_after_tp`` — so a rising price arms/ratchets/exits without waiting for the 90s
    ``kss_exit_check_sec`` guard. Losing, unarmed sessions are left entirely to the 90s guard
    (their hard SL, crash-detect, and the v1 dynamic channel all stay there too) — this loop can
    only make an exit happen EARLIER, never later.

    Structurally incapable of a REST call: prices come only from ``market.cached_prices`` (reads
    the already-warm TTL cache, never touches the network), and the whole function is a no-op
    unless ``market.ws_feed_fresh()``. A down/stale WS feed just means this tick does nothing —
    the 90s guard still covers every session exactly as today, the never-gate-exits rule intact.

    Deliberately does NOT touch ``_guard_last_price`` (crash-detect's own last-seen-price map,
    written only by the 90s guard) — crash-detect itself never runs here, so there is nothing
    for this loop to feed it, and doing so would let a sub-second WS tick corrupt the 90s guard's
    drop-since-last-observation math with a much shorter window than it was built for.

    Returns ``{"evaluated", "armed", "exited", "skipped_reason"}``. ``skipped_reason`` is set
    (and every count left at 0) when the WHOLE tick is skipped (no WS feed / stale); ``None``
    when it actually ran."""
    from app.market import cached_prices, ws_feed_fresh

    out: dict[str, Any] = {"evaluated": 0, "armed": 0, "exited": 0, "skipped_reason": None}
    if not ws_feed_fresh():
        out["skipped_reason"] = "ws feed not registered or stale"
        return out

    candidates = (
        db.query(KssSession)
        .filter(KssSession.status == SESSION_ACTIVE,
                KssSession.total_filled_qty > 0,
                KssSession.strategy_mode == "dca_down")
        .all()
    )
    if not candidates:
        out["skipped_reason"] = "no candidate sessions"
        return out

    prices = cached_prices(list({s.symbol for s in candidates}))  # NEVER touches the network
    for row in candidates:
        price = prices.get(row.symbol)
        if not price:
            continue
        armed_before = row.tp_trail_floor > 0
        if not (armed_before or price >= row.avg_price):
            continue  # losing and unarmed — stays on the 90s guard, untouched
        out["evaluated"] += 1
        status_before = row.status
        if _trail_after_tp(db, row, price):
            if not armed_before and row.tp_trail_floor > 0:
                out["armed"] += 1
            if row.status != status_before and row.status != SESSION_ACTIVE:
                out["exited"] += 1
    db.commit()
    _force_fill_queued_exits(db)
    return out


def manage_orphan_positions(db: Session) -> list[str]:
    """
    TP/SL-manage HELD positions that no active KSS session or OPUS position covers — leftover
    quantity from sessions that already closed (the session sold its own qty but the
    symbol-level Position kept a remainder). Without this they ride forever with no exit
    (e.g. a coin sitting at +25% but never taking profit).

    Sells at market when unrealized ≥ scan_tp_pct (and clears cost+fee, K-2) or ≤ −sl_pct.
    """
    from app import costengine
    from app.config import settings
    from app.market import get_current_prices
    from app.models import APPROVED, PENDING, PendingOrder, Position
    from app.orchestrator.models import OPUS_RIDE, OPUS_WATCH, OpusPosition

    positions = db.query(Position).filter(Position.quantity > 0).all()
    if not positions:
        return []
    opus_syms = {p.symbol for p in db.query(OpusPosition).filter(
        OpusPosition.state.in_((OPUS_WATCH, OPUS_RIDE)))}
    # A session manages only the quantity IT filled, so "covered" is a QUANTITY question, not a
    # symbol one. Whatever a symbol holds ABOVE what its ACTIVE sessions account for has no
    # take-profit, no stop and no ladder — precisely what this function exists to catch. Live
    # case (2026-08-30): positions.ARB = 344 while the only ACTIVE ARB session held 172, because
    # a rung filled into a session that was already STOPPED. All 344 read as covered and the
    # extra 172 was managed by nothing at all.
    held: dict[str, float] = {}
    untrusted: set[str] = set()
    active_ids: set[int] = set()
    for s in db.query(KssSession).filter(KssSession.status == SESSION_ACTIVE).all():
        qty = s.total_filled_qty or 0.0
        active_ids.add(s.id)
        # An ACTIVE session reporting zero filled quantity is an accounting we cannot subtract
        # against — treat its whole symbol as managed, exactly as before. Selling a live
        # session's position because a counter had not caught up would be far worse than
        # leaving a remainder unmanaged for another cycle.
        if qty <= 0:
            untrusted.add(s.symbol)
        held[s.symbol] = held.get(s.symbol, 0.0) + qty

    # An in-flight SELL also covers quantity — but only the quantity NOBODY ELSE is counting.
    # An ACTIVE session's own resting take-profit sells the very units already counted in
    # `held`, so adding it would double-count them: under the 1.5 resting model every ACTIVE
    # session always has a TP on the book, which made a symbol-level defer here permanent and
    # this whole check a no-op. What DOES add coverage is a SELL no active session owns: the
    # classic KSS TP whose session went inactive in the same cycle (leftover qty would
    # otherwise be sold a SECOND time — phantom fill, double fee, double-realized P&L), and an
    # `orphan:` exit this function queued on an earlier cycle.
    for o in db.query(PendingOrder).filter(
            PendingOrder.status.in_((PENDING, APPROVED)), PendingOrder.side == "SELL").all():
        ref = str(o.source_ref or "")
        if ref.startswith("pyramid:"):
            try:
                if int(ref.split(":")[1]) in active_ids:
                    continue  # this exit belongs to a session already counted in `held`
            except (IndexError, ValueError):
                pass
        held[o.symbol] = held.get(o.symbol, 0.0) + (o.quantity or 0.0)
    # OPUS tracks its own quantity separately and a queued SELL is already taking the position
    # out; leave both entirely alone rather than guess at their share.
    deferred = opus_syms | untrusted

    orphans: list[tuple[Position, float]] = []
    for p in positions:
        if p.avg_entry_price <= 0 or p.symbol in deferred:
            continue
        excess = p.quantity - held.get(p.symbol, 0.0)
        # Fees and rounding leave slivers; chasing those churns fees for a quantity the venue
        # would refuse anyway.
        if excess > 0 and costengine.notional_ok(excess * p.avg_entry_price):
            orphans.append((p, excess))
    if not orphans:
        return []
    prices = get_current_prices([p.symbol for p, _ in orphans])
    swept: list[str] = []
    for p, excess in orphans:
        px = prices.get(p.symbol)
        if not px:
            continue
        upnl_pct = (px - p.avg_entry_price) / p.avg_entry_price * 100
        tag = None
        if upnl_pct >= settings.scan_tp_pct and _tp_clears_cost(db, p.symbol, px):
            tag = "tp"
        elif settings.sl_pct > 0 and upnl_pct <= -settings.sl_pct:
            tag = "sl"
        if not tag:
            continue
        orders.queue_order(db, symbol=p.symbol, side="SELL", quantity=excess, price=0.0,
                           order_type="MARKET", source="kss", source_ref=f"orphan:{tag}",
                           strategy_name="Orphan", note=f"orphan {tag} @ {upnl_pct:.1f}%")
        audit.log(db, "scheduler", f"orphan_{tag}", entity=p.symbol, symbol=p.symbol,
                  price=px, upnl_pct=round(upnl_pct, 2))
        swept.append(p.symbol)
    db.commit()
    return swept


def sweep_orphan_waves(db: Session) -> int:
    """Retire DCA rungs still pending for a session that has already ended. Returns the count.

    Fixing the terminal paths only stops NEW orphans; it cannot reach one that is already
    resting on the exchange. Two were found live on the 2026-08-30 soak — sessions 6 and 7 were
    COMPLETED while Binance still showed their rungs open, $59.63 of exposure that would have
    bought in with no session to manage it. This runs every cycle so the book heals itself
    instead of needing a human to notice.

    Only BUY wave rows are touched. A pending SELL is an exit still closing a position and an
    exit is never cancelled — every `…:wave:%` row happens to be a BUY today, so selecting on
    the side costs nothing and makes that structural rather than conventional.

    "Still going" is the positive test — ACTIVE, PENDING or TP_TRIGGERED — and everything else
    is an orphan, INCLUDING a session whose row no longer exists. `delete_session` hard-deletes
    any non-ACTIVE session and `KssWave` cascades, but a PendingOrder is joined only by the
    `source_ref` string and survives; an operator tidying stopped sessions in the UI is the most
    likely way an orphan is born. Testing for STOPPED/COMPLETED instead would miss exactly that.
    PENDING is a session whose wave 0 is still being queued, and TP_TRIGGERED is transient —
    ``_handle_tp_triggered`` returns the session to ACTIVE whenever K-2 defers the sell — so
    sweeping either would strip a living session of its ladder.

    Marking the row REJECTED retires it only because ``orders.sync_resting_orders`` then takes
    it off the venue, so we retire nothing that pass could not reach: not while the resting
    model is off (it returns immediately), and not a row already carrying a terminal exchange
    status, whose fill may be booked only by the dead-link reaper's PENDING-only loop.
    """
    from app.models import PENDING, REJECTED, PendingOrder

    going = {s.id for s in db.query(KssSession).filter(
        KssSession.status.in_((SESSION_ACTIVE, SESSION_PENDING, SESSION_TP_TRIGGERED))).all()}
    resting = orders.resting_model_active()
    n = 0
    for o in (db.query(PendingOrder)
              .filter(PendingOrder.status == PENDING,
                      PendingOrder.side == "BUY",
                      PendingOrder.source_ref.like("pyramid:%:wave:%"))
              .all()):
        try:
            session_id = int(str(o.source_ref).split(":")[1])
        except (IndexError, ValueError):
            continue
        if session_id in going:
            continue
        if o.exchange_order_id and (
                not resting or o.exchange_status in orders._TERMINAL_EXCHANGE_STATUS):
            continue  # nothing downstream would cancel or book it — keep our handle on it
        o.status = REJECTED
        o.reject_reason = "session ended (orphan rung swept)"
        o.decided_at = utcnow()
        n += 1
    if n:
        db.commit()
        logger.info("swept %d orphan DCA rung(s) left by ended sessions", n)
    return n


def sweep_deadlines(db: Session, now: datetime | None = None) -> list[int]:
    """
    Force-close ACTIVE sessions past their ≤30-day deadline without TP.

    If the session still holds inventory, a market SELL is queued through the
    normal approval flow (never bypassed). Every close is audit-logged.
    At most `settings.deadline_max_closes_per_day` sessions are closed per rolling 24 h, most
    overdue first (0 = no cap): sixty-day sessions opened in a burst all expire in a burst, and
    market-selling the whole cluster in one sweep realised a day's worth of losses at once.
    Returns the list of closed session ids.
    """
    from app.config import settings

    now = now or utcnow()
    overdue = (
        db.query(KssSession)
        .filter(
            KssSession.status == SESSION_ACTIVE,
            KssSession.deadline_at.isnot(None),
            KssSession.deadline_at < now,
        )
        .order_by(KssSession.deadline_at.asc())  # most overdue first — deterministic, price-blind
        .all()
    )
    # INVARIANT: this throttle only delays QUEUING a calendar close. It never cancels, delays or
    # touches any SELL already in the queue, and never affects the SL / trailing / TP paths — a
    # deferred session stays ACTIVE, so its resting TP keeps working until its turn comes.
    limit = settings.deadline_max_closes_per_day
    done_24h = 0
    budget = 0
    if limit > 0:
        # The audit row is the counter: it already exists, survives a restart, needs no new table.
        done_24h = (
            db.query(AuditLog)
            .filter(
                AuditLog.actor == "scheduler",
                AuditLog.action == "deadline_close",
                AuditLog.created_at >= now - timedelta(hours=24),
            )
            .count()
        )
        budget = max(0, limit - done_24h)
    closed: list[int] = []
    deferred = 0
    for row in overdue:
        sid, sym = row.id, row.symbol  # read before the try: a rollback expires `row`
        if _exit_in_flight(db, sid):
            continue  # its stop/trailing sell is already queued — a deadline sell would duplicate it
        if limit > 0 and budget <= 0:
            deferred += 1  # over today's budget — stays ACTIVE until a later sweep
            continue
        # One sick session must not abort the sweep (and with it the whole scheduler cycle, every
        # cycle). It spends no budget; the others still close. NOTE `queue_order` commits on its
        # own, so a failure after `_queue` leaves that SELL queued: the next sweep's
        # `_exit_in_flight` skips the session and the SELL's fill closes it via handle_fill_event.
        try:
            py = _to_pyramid(row)
            py.stop("deadline")
            _save_state(row, py)
            if row.total_filled_qty > 0:
                _queue(db, {
                    "symbol": row.symbol, "side": "SELL", "quantity": row.total_filled_qty,
                    "price": 0.0, "order_type": "MARKET",
                    "source_ref": f"pyramid:{row.id}:deadline",
                    "strategy_name": f"Pyramid_{row.symbol}",
                    "note": f"Deadline close after {row.deadline_days}d",
                })
            _cancel_pending_waves(db, row.id)  # closing → cancel any stale DCA orders (no late orphans)
            audit.log(db, "scheduler", "deadline_close", entity=f"kss:{row.id}",
                      symbol=row.symbol, deadline_days=row.deadline_days)
            db.commit()  # per session, so a later failure's rollback cannot undo this close
        except Exception as exc:
            _session_eval_failed(db, sid, sym, "deadline", exc)
            continue
        closed.append(sid)
        budget -= 1
    if deferred:
        # One row per sweep (not per session, not Telegram): visible on the Audit tab, no spam.
        audit.log(db, "scheduler", "deadline_deferred", entity="kss:deadline",
                  deferred=deferred, done_24h=done_24h, limit=limit)
    db.commit()
    return closed


def extend_deadlines(db: Session, days: int, *, dry_run: bool = False) -> dict:
    """
    Lengthen the deadline of every ACTIVE session to `started_at + days`, in place.

    `deadline_at` is frozen when a session starts, so changing the `deadline_days` knob only
    reaches NEW sessions; this is the audited way to move the sessions already open. It measures
    from each session's own start (not from today) and ONLY lengthens: a session whose deadline
    is already at or past the target is skipped, so a repeat call is a no-op and a typo can never
    pull a deadline closer (a shorter deadline is a forced market exit). Touches only the
    deadline columns — never orders, waves, the take-profit or the position. `dry_run` reports
    what would change and writes nothing.
    """
    if days < 1:
        raise ValueError("days must be >= 1")
    rows = (
        db.query(KssSession)
        .filter(KssSession.status == SESSION_ACTIVE, KssSession.started_at.isnot(None))
        .order_by(KssSession.id.asc())
        .all()
    )
    extended: list[dict] = []
    skipped = 0
    for row in rows:
        new_at = row.started_at + timedelta(days=days)
        if row.deadline_at is not None and row.deadline_at >= new_at:
            skipped += 1
            continue
        old_at = row.deadline_at
        extended.append({
            "id": row.id, "symbol": row.symbol,
            "old": old_at.isoformat() if old_at else None, "new": new_at.isoformat(),
        })
        if dry_run:
            continue
        row.deadline_at = new_at
        row.deadline_days = days
        audit.log(db, "kss", "deadline_extended", entity=f"kss:{row.id}", symbol=row.symbol,
                  old_deadline_at=old_at, new_deadline_at=new_at, days=days)
    if not dry_run:
        db.commit()
    return {"days": days, "dry_run": dry_run, "extended": extended, "skipped": skipped}


def adjust_session(db: Session, session_id: int, **changes: Any) -> dict:
    row = _get_row(db, session_id)
    # The geometric ladder is anchored to entry_price: price(n)=entry×(1-distance%)^n. Changing
    # distance_pct after waves have filled re-computes the NEXT rung at the new distance from
    # entry, so it jumps discontinuously away from the last fill (and can land below the SL).
    # Forbid the change once any wave is filled — start a fresh session for a different spacing.
    new_d = changes.get("distance_pct")
    if new_d is not None and abs(float(new_d) - row.distance_pct) > 1e-9:
        filled = (
            db.query(KssWave)
            .filter(KssWave.session_id == session_id, KssWave.status == WAVE_FILLED)
            .count()
        )
        if filled > 0:
            raise ValueError(
                "Không thể đổi distance_pct của session đã có sóng khớp — thang DCA neo theo "
                "entry sẽ bị đứt đoạn (sóng kế tiếp nhảy xa khỏi nấc vừa khớp). Dừng session và "
                "tạo session mới nếu cần khoảng cách khác."
            )
    py = _to_pyramid(row)
    applied = py.adjust_params(**{k: v for k, v in changes.items() if v is not None})
    if not applied:
        raise ValueError("No valid changes applied")
    # persist adjustable parameters
    for field, value in applied.items():
        setattr(row, field, value)
    db.commit()
    return {"message": f"Session {session_id} adjusted", "changes": applied}


def delete_session(db: Session, session_id: int) -> dict:
    row = _get_row(db, session_id)
    if row.status == SESSION_ACTIVE:
        raise ValueError("Cannot delete an active session; stop it first")
    db.delete(row)
    db.commit()
    return {"message": f"Session {session_id} deleted"}


def check_tp(db: Session, session_id: int, current_price: float | None = None) -> dict:
    """Manually evaluate the TP condition; queue the TP sell if triggered."""
    row = _get_row(db, session_id)
    py = _to_pyramid(row)
    if py.total_filled_qty <= 0:
        return {"tp_triggered": False, "message": "No filled quantity yet"}
    result = py.check_tp(current_price) if current_price is not None else None
    if current_price is None:
        from app.market import get_current_prices

        price = get_current_prices([row.symbol]).get(row.symbol, 0.0)
        result = py.check_tp(price)
        current_price = price
    payload = {
        "tp_triggered": bool(result),
        "current_price": current_price,
        "avg_price": py.avg_price,
        "tp_price": py.estimated_tp_price,
    }
    if result and not _tp_clears_cost(db, row.symbol, current_price):
        # K-2 defer: would realize below true cost basis + fees.
        py.status = PyramidSessionStatus.ACTIVE
        _save_state(row, py)
        db.commit()
        payload["tp_triggered"] = False
        payload["tp_deferred"] = True
    elif result:
        _queue(db, result["order"])
        _save_state(row, py)
        db.commit()
        payload["tp_order_queued"] = True
    return payload


# --- reads --------------------------------------------------------------


def get_status(db: Session, session_id: int) -> dict:
    return _to_pyramid(_get_row(db, session_id)).get_status()


def ladder_status(db: Session, session_id: int) -> dict:
    """get_status() enriched with the prices the ladder view shows: SL, trailing, next wave."""
    py = _to_pyramid(_get_row(db, session_id))
    st = py.get_status()
    avg = st["avg_price"] or st["entry_price"] or 0.0
    st["sl_pct_eff"] = py.sl_pct
    st["trailing_pct_eff"] = py.trailing_pct
    st["sl_price"] = avg * (1 - py.sl_pct / 100.0) if avg > 0 and py.sl_pct > 0 else 0.0
    st["trailing_price"] = (
        py.peak_price * (1 - py.trailing_pct / 100.0)
        if py.peak_price > 0 and py.trailing_pct > 0
        else 0.0
    )
    pend = sorted(
        (w for w in st["waves"] if w.get("status") in ("pending", "sent")),
        key=lambda w: w.get("wave_num", 0),
    )
    st["next_wave_price"] = pend[0]["target_price"] if pend else 0.0
    return st


def list_sessions(
    db: Session, status: str | None = None, symbol: str | None = None, limit: int = 100
) -> list[dict]:
    q = db.query(KssSession)
    if status:
        q = q.filter(KssSession.status == status)
    if symbol:
        q = q.filter(KssSession.symbol == symbol)
    from sqlalchemy import case, func, select
    # ACTIVE sessions first, then most-recent — so live sessions are always at the top.
    active_first = case((KssSession.status == SESSION_ACTIVE, 0), else_=1)
    # Within the active group, sessions whose ladder is FULL (every wave filled → no
    # auto-DCA rung left) bubble up so a manual DCA+ / max_waves bump is easy to spot.
    # The correlated filled-wave count is done in SQL (before .limit) so the ordering
    # stays correct across pagination.
    filled_count = (
        select(func.count(KssWave.id))
        .where(KssWave.session_id == KssSession.id, KssWave.status == WAVE_FILLED)
        .correlate(KssSession)
        .scalar_subquery()
    )
    full_first = case((filled_count >= KssSession.max_waves, 0), else_=1)
    rows = (
        q.order_by(active_first, full_first, KssSession.created_at.desc())
        .limit(limit)
        .all()
    )
    out = []
    for r in rows:
        d = _to_pyramid(r).get_status()
        # Dynamic trailing state lives on the row, not the (frozen) pyramid — surface it for the UI.
        d["trail_active"] = bool(r.trail_active)
        d["trail_sl_price"] = r.trail_sl_price
        d["trail_dist_pct"] = r.trail_dist_pct
        d["tp_trail_floor"] = r.tp_trail_floor
        out.append(d)
    return out


def summary(db: Session) -> dict:
    from app import risk  # lazy: risk -> portfolio -> models; avoid an import cycle at load

    rows = db.query(KssSession).all()
    active = [r for r in rows if r.status == SESSION_ACTIVE]
    # reserved = full projected DCA-ladder cost a session set aside (isolated_fund);
    # deployed = cash actually spent on filled waves (total_cost). The two diverge a lot
    # because a session reserves its whole ladder up-front but fills it wave by wave.
    reserved = sum(r.isolated_fund for r in active)
    deployed = sum(r.total_cost for r in active)
    equity = risk.account_equity(db)
    return {
        "total_sessions": len(rows),
        "active_sessions": len(active),
        "total_isolated_fund": reserved,        # reserved across active sessions (planned ceiling)
        "active_used_fund": deployed,           # real cash deployed in active sessions
        "total_used_fund": sum(r.total_cost for r in rows),
        "equity": equity,
        # real free USDT a manual DCA+ can deploy right now (incl. the auto-backup reserve).
        "free_cash": _idle_deployable(db),
        # reservation as a share of equity, and how far it exceeds equity (over-commit).
        "reserved_pct_of_equity": (reserved / equity * 100.0) if equity > 0 else 0.0,
        "over_equity_pct": (max(0.0, reserved - equity) / equity * 100.0) if equity > 0 else 0.0,
    }


def preview(
    symbol: str,
    entry_price: float,
    distance_pct: float,
    max_waves: int,
    isolated_fund: float,
    tp_pct: float,
) -> dict:
    """
    Equal-qty / linear-price projection used by the dashboard's "Preview Pyramid".

    NOTE: intentionally simpler than the live geometric waves (see kss-spec skill).
    """
    from app.config import settings

    qty_per_wave = isolated_fund / max_waves / entry_price
    waves = []
    cum_qty = 0.0
    cum_cost = 0.0
    for n in range(max_waves):
        target = entry_price * (1 - distance_pct / 100 * n)
        cum_qty += qty_per_wave
        cum_cost += qty_per_wave * target
        avg_after = cum_cost / cum_qty if cum_qty > 0 else 0.0
        waves.append(
            {
                "wave_num": n,
                "target_price": round(target, 8),
                "quantity": round(qty_per_wave, 8),
                "cumulative_qty": round(cum_qty, 8),
                "cumulative_cost": round(cum_cost, 4),
                "avg_price_after": round(avg_after, 8),
                # Same per-rung TP step `_to_pyramid` applies (wave n = n rungs beyond entry).
                "tp_price_after": round(
                    avg_after * (1 + (tp_pct + settings.kss_tp_step_per_rung_pct * n) / 100), 8
                ) if avg_after > 0 else 0.0,
            }
        )
    final_wave_price = entry_price * (1 - distance_pct / 100 * (max_waves - 1))
    return {
        "symbol": symbol,
        "entry_price": entry_price,
        "distance_pct": distance_pct,
        "max_waves": max_waves,
        "isolated_fund": isolated_fund,
        "tp_pct": tp_pct,
        "qty_per_wave": round(qty_per_wave, 8),
        "waves": waves,
        "total_qty": round(cum_qty, 8),
        "total_cost": round(cum_cost, 4),
        "final_avg_price": round(cum_cost / cum_qty, 8) if cum_qty > 0 else 0.0,
        "final_tp_price": waves[-1]["tp_price_after"] if waves else 0.0,
        "price_range_pct": round((entry_price - final_wave_price) / entry_price * 100, 2),
    }


# --- internal -----------------------------------------------------------


def _queue(db: Session, order_dict: dict):
    """Route a strategy-generated order through the pending-order approval queue."""
    return orders.queue_order(
        db,
        symbol=order_dict["symbol"],
        side=order_dict["side"],
        quantity=order_dict["quantity"],
        price=order_dict.get("price", 0.0),
        order_type=order_dict.get("order_type", "LIMIT"),
        source="kss",
        source_ref=order_dict["source_ref"],
        strategy_name=order_dict.get("strategy_name"),
        note=order_dict.get("note"),
    )
