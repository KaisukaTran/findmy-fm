"""
Order lifecycle for FINDMY-FM (lean rebuild).

Every order flows through manual approval — nothing executes directly:

    queue_order()  -> pending_orders (status=pending, risk note attached)
    approve_order() -> paper-execute -> Fill + Position update -> status=executed
    reject_order()  -> status=rejected

Paper execution simulates slippage and taker fees. Fills are append-only facts;
Position is the derived running state per symbol.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from app import audit, capital_scale, runtime
from app.clock import utcnow
from app.config import settings
from app.market import get_current_prices
from app.models import (
    APPROVED,
    EXECUTED,
    PENDING,
    REJECTED,
    AuditLog,
    Fill,
    PendingOrder,
    Position,
)
from app.risk import calculate_order_qty, capital_anchor, check_all_risks

logger = logging.getLogger(__name__)


class InsufficientCashError(ValueError):
    """A BUY can't be funded without driving account cash below the floor. Subclasses
    ValueError so existing callers that skip on ValueError (approve_all, the manual-approve
    route → HTTP 400) keep working unchanged."""


# --- placement failure-streak tracker (D2-gap) ----------------------------
#
# `_place_resting` and the live placement call in `_execute` used to swallow every
# placement exception with `logger.exception(...); return False` — a PERSISTENT non-auth
# failure (a filter error, -1013, insufficient balance) produced total silence, because only
# `execution.note_credential_error` alerted, and only for credential errors. This mirrors
# that same alert-cooldown shape (module-level state, one alert per streak, a later success
# clears it) but keyed per PENDING ORDER ID and driven by a failure COUNT rather than a wall
# clock, since "the Nth consecutive failure of the same order" is the signal that matters,
# not "N minutes since the last alert".

_placement_fail_streak: dict[int, int] = {}
_placement_alerted: set[int] = set()

# Only a SUCCESS clears a tracked order id (`_note_placement_success`) — an id that simply
# stops being retried (approved, rejected, its session closed, ...) never leaves the dict on
# its own, so a long-running instance would grow it forever. Cap it.
_PLACEMENT_STREAK_MAX = 500


def _evict_placement_streak_overflow() -> None:
    """Past ``_PLACEMENT_STREAK_MAX`` tracked ids, drop the OLDEST half (insertion order, which
    Python dicts preserve). Cheap and approximate on purpose: a still-failing order id gets a
    fresh entry on its very next attempt regardless, so this can only ever delay a re-alert by
    one failure, never suppress a genuinely stuck one."""
    if len(_placement_fail_streak) <= _PLACEMENT_STREAK_MAX:
        return
    oldest = list(_placement_fail_streak)[: len(_placement_fail_streak) // 2]
    for oid in oldest:
        _placement_fail_streak.pop(oid, None)
        _placement_alerted.discard(oid)


def reset_placement_alert_state() -> None:
    """Clear every tracked placement-failure streak/alert flag (tests; a fresh boot)."""
    _placement_fail_streak.clear()
    _placement_alerted.clear()


def _note_placement_success(order_id: int) -> None:
    """A placement attempt for *order_id* just succeeded — clear its streak so a future run
    of failures starts counting from zero (and can alert again)."""
    _placement_fail_streak.pop(order_id, None)
    _placement_alerted.discard(order_id)


def _note_placement_failure(order: PendingOrder, reason: str) -> None:
    """Record one more CONSECUTIVE placement failure for *order*. Fires exactly one
    ``notify.event('risk', ...)`` on the ``settings.placement_alert_after``-th consecutive
    failure, then stays quiet — the 'alerted' flag (not a timer) is the throttle — until a
    later ``_note_placement_success`` for the same order id clears it, at which point the
    next failing streak can alert again. Alert-only: never raises, never gates anything (same
    contract as ``execution.note_credential_error``).
    """
    try:
        oid = order.id
        streak = _placement_fail_streak.get(oid, 0) + 1
        _placement_fail_streak[oid] = streak
        _evict_placement_streak_overflow()
        threshold = max(settings.placement_alert_after, 1)
        if streak >= threshold and oid not in _placement_alerted:
            _placement_alerted.add(oid)
            from app import notify

            notify.event(
                "risk",
                f"⚠️ Order {oid} ({order.symbol} {order.side}) failed to place {streak} "
                f"times in a row: {reason}. It stays queued and keeps retrying — check for a "
                "persistent problem (filter error, insufficient balance, a bad price/qty, ...).",
            )
    except Exception:  # an alert must never break placement
        logger.debug(
            "_note_placement_failure: alert failed for order %s", getattr(order, "id", "?"),
            exc_info=True,
        )


# --- cash floor (hard guard: account cash may never go negative) ---------


def _free_cash(db: Session) -> float:
    """Real free USDT = capital anchor + realized PnL − cost of open positions. This is
    exactly the 'Cash' the portfolio summary shows (portfolio.summary_view).

    Uses ``risk.capital_anchor(db)``, not the bare ``settings.account_equity`` constant —
    the constant never accounts for a recorded deposit (or, on live without
    ``use_exchange_balance``, a withdrawal), so a deposit's cash was unspendable here until
    this fix (H2, 2026-09-21 cross-check)."""
    invested = float(db.query(func.coalesce(func.sum(Position.total_cost), 0.0)).scalar() or 0.0)
    realized = float(db.query(func.coalesce(func.sum(Fill.realized_pnl), 0.0)).scalar() or 0.0)
    return capital_anchor(db) + realized - invested


def _is_ladder_rung(order: PendingOrder) -> bool:
    """A DCA ladder rung: ``pyramid:{session_id}:wave:{k}`` with k >= 1 (wave 0 is the opening
    buy, anything else is not a rung)."""
    parts = str(order.source_ref or "").split(":")
    return (len(parts) == 4 and parts[0] == "pyramid" and parts[2] == "wave"
            and parts[3].isdigit() and int(parts[3]) >= 1)


def _apply_cash_cap(db: Session, order: PendingOrder) -> AuditLog | None:
    """HARD floor for BUYs: shrink ``order.quantity`` to the qty the available cash can fund
    (partial fill), so a fill can never push cash below ``cash_floor_usd``. Raise
    InsufficientCashError when not even a min-notional slice fits. No-op for SELL (exits are
    never gated) and when no reference price is available (downstream raises 'no price').

    Sizing uses the SAME cost model as the paper fill — ref×(1+slippage)×(1+taker_fee) per unit —
    so the resulting cash is ≥ floor exactly (a tiny epsilon guards float rounding). For live the
    real fill differs slightly, but the exchange independently rejects an over-balance order.

    A trim of a wave >= 1 dca_down rung also fires the same ``rung_starved`` alert as an
    outright refusal (reason="trimmed") — the dropped remainder never gets bought either,
    silently, unless something says so. See ``_note_rung_starved``.

    K7: a DCA rung whose affordable slice is below ``kss_partial_rung_min_pct`` of its quantity
    is REFUSED (InsufficientCashError, the order untouched and PENDING) instead of trimmed — a
    27% slice barely moves the average yet used to count as a whole rung for the take-profit
    step. It waits in the queue until cash funds a real slice. Other BUYs keep the plain trim.

    Returns the ``partial_fill_cash`` audit row of a trim (None = untouched). A caller whose order
    then does not go out must hand it to `_undo_cash_trim`: the trim belongs to one attempt."""
    if order.side != "BUY":
        return None
    cash_floor = capital_scale.cash_floor_usd(db).value
    free = _free_cash(db) - cash_floor
    ref = order.price if order.price > 0 else (get_current_prices([order.symbol]).get(order.symbol) or 0.0)
    if ref <= 0:
        return None  # let _execute raise the explicit "no price" error
    unit_cost = ref * (1 + settings.slippage_pct / 100.0) * (1 + settings.taker_fee_pct / 100.0)
    if unit_cost <= 0:
        return None
    affordable = (free / unit_cost) * (1 - 1e-9)  # epsilon: never round up over the floor
    if affordable >= order.quantity:
        return None  # full order fits within cash
    if affordable <= 0 or affordable * ref < settings.scan_min_notional:
        raise InsufficientCashError(
            f"thiếu tiền mặt: còn ${free:.2f} (giữ Cash ≥ ${cash_floor:.0f}) — "
            f"không đủ mua {order.symbol}; lệnh bị giữ lại."
        )
    min_pct = settings.kss_partial_rung_min_pct
    if min_pct > 0 and _is_ladder_rung(order) and affordable < order.quantity * min_pct / 100.0:
        raise InsufficientCashError(
            f"thiếu tiền mặt: chỉ đủ mua {affordable / order.quantity:.0%} rung {order.symbol}, "
            f"dưới ngưỡng {min_pct:g}% — rung chờ trong hàng đợi tới khi đủ tiền."
        )
    requested = order.quantity
    order.quantity = affordable
    record = audit.log(db, "orders", "partial_fill_cash", entity=order.symbol,
                       requested=round(requested, 8), filled=round(affordable, 8),
                       free_cash=round(free, 2), source_ref=order.source_ref)
    # A trim is the same cash-starvation signal as an outright refusal, just partial — the
    # dropped remainder (requested − affordable) never gets bought, silently, every time this
    # rung is touched again. Same alert, same per-order throttle, distinguished by reason.
    dropped_usd = (requested - affordable) * ref
    info = _note_rung_starved(db, order, reason="trimmed", needed_usd=dropped_usd)
    if info is not None:
        _notify_rung_starved([info])
    return record


def _undo_cash_trim(db: Session, order: PendingOrder, planned: float, trimmed: float,
                    record: AuditLog | None) -> None:
    """Give *order* back the quantity `_apply_cash_cap` took, when it did not go out after all.

    A kept trim became the rung's new plan, and the next attempt measured its own trim — and the
    ``kss_partial_rung_min_pct`` floor — against that: 100% → 55% → 30% of the real rung, each
    step passing a 50% floor. The audit row goes too; it says a slice was bought. Nothing is
    undone once the row is linked to an exchange order, which rests at the trimmed size."""
    if trimmed >= planned or order.exchange_order_id is not None:
        return
    # A live retry may have shrunk it further by what the venue had already filled: keep that part.
    order.quantity = planned if order.quantity == trimmed else order.quantity + planned - trimmed
    if record is not None:
        db.delete(record)


# --- cash-starved rung alert (a rung refused for cash was total silence before this) -----
#
# `_apply_cash_cap` raises `InsufficientCashError` for a rung `auto_fill_due_orders` cannot
# fund at all; before this, that only produced a `logger.warning` and the same rung retried
# (and failed) every tick with no audit row and no notification — a session could sit starved
# for hours with nothing but a log line no one was watching. Keyed per PENDING ORDER ID and
# throttled by a wall clock (`settings.rung_starved_alert_min`), mirroring the placement-
# failure tracker above: an in-memory dict is enough (process-lifetime; a restart clears it
# and the very next refusal re-alerts, which is the safe direction to fail in).
_rung_starved_last_alert: dict[int, datetime] = {}


def reset_rung_starved_alert_state() -> None:
    """Clear every tracked rung-starved alert timestamp (tests; a fresh boot)."""
    _rung_starved_last_alert.clear()


def _prune_stale_rung_starved_alerts(db: Session) -> None:
    """Drop tracked order ids that are no longer PENDING (filled, rejected, cancelled, ...
    since their last refusal/trim) — without this the tracker only ever grows for the lifetime
    of the process, one entry per rung that was ever starved even briefly. Cheap: one query
    bounded by the (small) tracked-id set, never a scan of every pending order."""
    if not _rung_starved_last_alert:
        return
    tracked_ids = list(_rung_starved_last_alert.keys())
    still_pending = {
        oid for (oid,) in db.query(PendingOrder.id)
        .filter(PendingOrder.id.in_(tracked_ids), PendingOrder.status == PENDING)
        .all()
    }
    for oid in tracked_ids:
        if oid not in still_pending:
            _rung_starved_last_alert.pop(oid, None)


def _note_rung_starved(
    db: Session, order: PendingOrder, *, reason: str = "refused",
    needed_usd: float | None = None, market_price: float | None = None,
) -> dict | None:
    """Audit ``rung_starved`` for *order* — a wave >= 1 DCA rung of an active dca_down session
    that just could not be (fully) funded by the cash floor — the FIRST time it happens, and
    again at most every ``rung_starved_alert_min`` minutes while it stays refused/trimmed
    (``auto_fill_due_orders``/``_apply_cash_cap`` would otherwise retry every tick and write
    another audit row + fire another Telegram message on every single one). Returns the detail
    dict when it logged a NEW audit row (the caller aggregates these into one notify), or None
    when this call was deduped or does not apply.

    ``reason``: ``"refused"`` (``InsufficientCashError`` — nothing at all was funded) or
    ``"trimmed"`` (``_apply_cash_cap`` funded a PARTIAL quantity and dropped the remainder).
    ``needed_usd``: the $ short, when the caller already knows it (a "trimmed" call passes the
    dropped remainder's notional); otherwise computed from the order's own qty×price, falling
    back to *market_price* for a MARKET order (whose own ``price`` is 0, so qty×price alone
    would silently report $0 needed).

    Excluded: wave 0 (already audited by ``scanner.open_underfunded``), anything that is not a
    ``pyramid:{id}:wave:{k}`` rung (a manual order, a dynamic exit, ...), and a Pyramid-UP
    add/defensive rung — same source_ref SHAPE as a dca_down rung, but the opposite risk shape
    (new capital into a winner, not the ladder this alert exists to surface), told apart via
    the session's own ``strategy_mode``. Never raises: an alert must never break the
    fill/approval flow it is reporting on.
    """
    try:
        ref = str(order.source_ref or "")
        parts = ref.split(":")
        if len(parts) != 4 or parts[0] != "pyramid" or parts[2] != "wave":
            return None
        try:
            session_id = int(parts[1])
            wave_num = int(parts[3])
        except ValueError:
            return None
        if wave_num < 1:
            return None  # wave 0: already audited by scanner.open_underfunded
        from app.kss.service import KssSession

        session_row = db.get(KssSession, session_id)
        if session_row is not None and session_row.strategy_mode != "dca_down":
            return None  # a Pyramid-UP add/defensive rung is new risk, not this alert's ladder
        now = utcnow()
        last = _rung_starved_last_alert.get(order.id)
        window_sec = max(settings.rung_starved_alert_min, 1.0) * 60.0
        if last is not None and (now - last).total_seconds() < window_sec:
            return None
        _rung_starved_last_alert[order.id] = now
        if needed_usd is None:
            ref_price = order.price if order.price > 0 else (market_price or 0.0)
            needed_usd = order.quantity * ref_price
        free = _free_cash(db)
        cash_floor = capital_scale.cash_floor_usd(db).value
        audit.log(db, "orders", "rung_starved", entity=f"kss:{session_id}", symbol=order.symbol,
                  wave=wave_num, reason=reason, needed_usd=round(needed_usd, 2),
                  free_cash=round(free, 2), cash_floor_usd=round(cash_floor, 2))
        return {"session_id": session_id, "symbol": order.symbol, "wave": wave_num,
                "needed": needed_usd, "reason": reason}
    except Exception:  # an alert must never break placement/fill flow
        logger.debug("_note_rung_starved failed for order %s", getattr(order, "id", "?"),
                     exc_info=True)
        return None


def _notify_rung_starved(details: list[dict]) -> None:
    """One Telegram risk alert summarising every rung `_note_rung_starved` just newly logged
    in this pass — never one message per rung (a starved wave-3+2+7 ladder must not flood the
    chat)."""
    if not details:
        return
    try:
        from app import notify

        total_needed = sum(d["needed"] for d in details)
        symbols = ", ".join(sorted({d["symbol"] for d in details}))
        notify.event(
            "risk",
            f"💸 {len(details)} rung DCA đang thiếu tiền mặt (tổng cần ~${total_needed:,.2f}): "
            f"{symbols}. Lệnh vẫn giữ trong hàng đợi — tự khớp khi tiền mặt rảnh.",
        )
    except Exception:  # a notify failure must never break the fill loop
        logger.debug("rung-starved notify failed", exc_info=True)


# --- queue --------------------------------------------------------------


def queue_order(
    db: Session,
    *,
    symbol: str,
    side: str,
    quantity: float | None = None,
    price: float = 0.0,
    pips: float | None = None,
    order_type: str = "LIMIT",
    source: str = "manual",
    source_ref: str | None = None,
    strategy_name: str | None = None,
    note: str | None = None,
) -> tuple[PendingOrder, str | None]:
    """Create a pending order. Returns (order, risk_note). Risk never blocks queuing."""
    side = side.upper()
    if side not in ("BUY", "SELL"):
        raise ValueError(f"Invalid side: {side}")
    if quantity is None:
        if pips is None:
            raise ValueError("Provide either quantity or pips")
        quantity = calculate_order_qty(symbol, pips)
    if quantity <= 0:
        raise ValueError("Quantity must be positive")

    ref_price = price if price > 0 else (get_current_prices([symbol]).get(symbol) or 0.0)
    _, violations = check_all_risks(symbol, quantity, ref_price, db, side=side)
    risk_note = "; ".join(violations) if violations else None

    order = PendingOrder(
        symbol=symbol,
        side=side,
        order_type=order_type,
        quantity=quantity,
        price=price,
        source=source,
        source_ref=source_ref,
        strategy_name=strategy_name,
        note=note,
        risk_note=risk_note,
        status=PENDING,
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    logger.info("Queued order %s: %s %s %s @ %s", order.id, side, quantity, symbol, price)
    return order, risk_note


def list_pending(db: Session, status: str | None = None, limit: int = 100, offset: int = 0) -> list[PendingOrder]:
    """List orders, optionally filtered by status (defaults to pending)."""
    q = db.query(PendingOrder)
    q = q.filter(PendingOrder.status == (status or PENDING))
    return q.order_by(PendingOrder.created_at.desc()).offset(offset).limit(limit).all()


# --- decisions ----------------------------------------------------------
#
# One order is decided ONCE. The scheduler thread and the API's worker threads each hold their
# own DB session, and the automated passes read a batch of rows and then spend seconds on the
# network fetching prices/candles: a decision taken in that window used to be invisible to them
# (the row was served from the session's identity map), so an order the operator had just
# approved filled twice and one they had just rejected filled anyway. Two layers close it:
#   * `_claim` — a conditional UPDATE, so the DATABASE says whether the row is still decidable;
#   * `_execution_slot` — covers the stretches where a live execution commits mid-way (an
#     exchange link, a fill booked by a cancel) and the row is legitimately APPROVED on disk
#     while its order is still going out, plus the fill hook after the fill's own commit.

_ACTIONABLE = (PENDING, APPROVED)
_executing: set[int] = set()
_executing_guard = threading.Lock()


@contextmanager
def _execution_slot(order_id: int) -> Iterator[None]:
    """Hold *order_id* for this thread; ValueError when another one is already deciding it."""
    with _executing_guard:
        if order_id in _executing:
            raise ValueError(f"Order {order_id} is already being executed")
        _executing.add(order_id)
    try:
        yield
    finally:
        with _executing_guard:
            _executing.discard(order_id)


def _claim(db: Session, order: PendingOrder, **values) -> None:
    """Atomically move *order* out of an actionable state, or raise ValueError (writing nothing)
    when someone else decided it first. No commit: a crash before the caller's own commit rolls
    the row back to where it was, so a claim can never strand an order. APPROVED stays claimable
    — a row left there by an older crash must remain approvable by hand."""
    won = db.execute(
        update(PendingOrder)
        .where(PendingOrder.id == order.id, PendingOrder.status.in_(_ACTIONABLE))
        .values(decided_at=utcnow(), **values)
        .execution_options(synchronize_session=False)
    ).rowcount
    db.refresh(order)
    if not won:
        raise ValueError(f"Order {order.id} is not actionable (status={order.status})")


def reject_order(
    db: Session, order_id: int, reason: str = "", reviewer: str | None = None
) -> PendingOrder:
    with _execution_slot(order_id):
        order = _get_pending(db, order_id)
        _claim(db, order, status=REJECTED, reject_reason=reason, reviewer=reviewer)
        db.commit()
    db.refresh(order)
    return order


def approve_all(db: Session, reviewer: str | None = "dashboard") -> list[int]:
    """Approve (paper-execute) every currently pending order. Returns approved ids. A STOP row is
    a protective stop already resting on the venue, not a decision waiting for anyone."""
    ids = [o.id for o in db.query(PendingOrder).filter(
        PendingOrder.status == PENDING, PendingOrder.order_type != "STOP").all()]
    done = []
    for oid in ids:
        try:
            approve_order(db, oid, reviewer=reviewer)
            done.append(oid)
        except ValueError:  # e.g. no price available — skip, keep going
            continue
    return done


def reject_all(db: Session, reason: str = "", reviewer: str | None = "dashboard") -> list[int]:
    """Reject every currently pending order. Returns rejected ids."""
    ids = [o.id for o in db.query(PendingOrder).filter(PendingOrder.status == PENDING).all()]
    done = []
    for oid in ids:
        try:
            reject_order(db, oid, reason=reason, reviewer=reviewer)
            done.append(oid)
        except ValueError:  # decided by someone else since the query — keep going
            continue
    return done


def auto_approve_by_policy(db: Session) -> list[int]:
    """
    AI auto-approval: approve pending orders matching the configured rule —
    source in `autoapprove_sources` AND notional ≤ `autoapprove_max_notional`
    (notional = qty × price, using live price for market orders). Optionally skip
    orders carrying a risk note. Disabled unless `autoapprove_enabled`.

    Does NOT itself no-op on a circuit-breaker freeze (removed the early return this used to
    have) — `approve_order` below is the chokepoint that applies `freeze_blocks` per order, so
    a SELL (never gated) and a DCA-ladder rung exempted by `freeze_blocks` both still go
    through here while frozen; every other automated BUY still raises there and is skipped by
    the existing `except ValueError`.

    Paper touch model: a KSS LIMIT is filled by the candle that traded through it, never by this
    pass's price sample. With `auto_trade` on, `auto_fill_due_orders` has just made that decision
    for every one of them, so this pass leaves them alone — it used to run straight after a
    refusal and fill the very same order at market. With `auto_trade` off nothing else would ever
    fill them, so the same candles are asked here.
    """
    if not settings.autoapprove_enabled:
        return []
    pend = (
        db.query(PendingOrder)
        .filter(
            PendingOrder.status == PENDING,
            # Same two exclusions as `auto_fill_due_orders`: an order resting on the venue is the
            # venue's to fill, and a stop's trigger sits below the market, so `due` below would
            # read it as a sell to make right now.
            PendingOrder.exchange_order_id.is_(None),
            PendingOrder.order_type != "STOP",
        )
        .all()
    )
    if not pend:
        return []
    market = get_current_prices(list({o.symbol for o in pend}))
    # Resolved once per policy pass (not once per order) — same reasoning as batching the price
    # fetch above: every order in this pass is judged against the SAME ceiling.
    notional_cap = capital_scale.autoapprove_notional_cap_usd(db).value
    touch_ids: set[int] = set()
    touches: dict[str, list] = {}
    if touch_model_active():
        limits = [o for o in pend if o.source == "kss" and o.order_type == "LIMIT" and o.price > 0]
        touch_ids = {o.id for o in limits}
        if not settings.auto_trade:
            touches = _touch_candles(limits)
    held: list[PendingOrder] = []  # touch-model BUYs a gate stopped: they need a FRESH touch
    approved: list[int] = []
    for o in pend:
        if o.id in touch_ids and settings.auto_trade:
            continue
        # Exit SELLs reduce risk — never let a (possibly stale) veto trap them; only a
        # vetoed BUY (new risk) is held back.
        if o.auto_veto and o.side == "BUY":
            if o.id in touch_ids:
                held.append(o)
            continue
        if o.source not in settings.autoapprove_sources:
            continue
        if settings.autoapprove_require_no_risk and o.risk_note:
            continue
        ref_price = o.price if o.price > 0 else (market.get(o.symbol) or 0.0)
        notional = o.quantity * ref_price
        if ref_price <= 0 or notional > notional_cap:
            continue
        # Respect the LIMIT price — never auto-approve a wave whose target isn't reached.
        # (A KSS dip-buy must wait for the actual dip; approving it early defeats the DCA
        #  ladder and overpays. MARKET orders — TP/stop exits — are always due.)
        mkt = market.get(o.symbol) or 0.0
        fill_price: float | None = None
        if o.id in touch_ids and o.symbol in touches:
            fill_price = _touch_fill_price(o, touches[o.symbol])
            due = fill_price is not None
        elif o.order_type == "MARKET":
            due = True
        elif o.side == "BUY":
            due = o.price > 0 and 0 < mkt <= o.price
        else:  # SELL
            due = o.price > 0 and mkt >= o.price
        if not due:
            continue
        try:
            approve_order(db, o.id, reviewer="auto-approver", fill_price=fill_price)
        except ValueError:  # insufficient cash / no price — skip, retry next tick
            if fill_price is not None and o.side == "BUY":
                held.append(o)
            continue
        approved.append(o.id)
    if held:
        reset_pending_buy_touch_windows(db, held)
    return approved


def touch_model_active() -> bool:
    """Paper AND ``paper_fill_touch_1m``: resting LIMITs are filled by 1-minute candle touches
    (see ``auto_fill_due_orders``). Never on live — the venue fills there."""
    from app import execution

    return bool(settings.paper_fill_touch_1m) and not execution.live_enabled()


def tp_rests() -> bool:
    """The session take-profit is a standing LIMIT row maintained by ``sync_resting_tp`` —
    on the venue (live resting model) or in the paper book (touch model) — so the 15-minute
    check must NOT also sell it at market."""
    return resting_model_active() or touch_model_active()


def reprice_resting_order(order: PendingOrder, *, price: float, quantity: float) -> None:
    """Re-price/re-size a resting LIMIT row IN PLACE — the one sanctioned way to mutate a
    PENDING order's ``price``/``quantity`` while it stays queued (``sync_resting_tp``'s
    cancel+replace-in-place when a wave fill moves the session average).

    Under the paper touch model this must behave exactly like a fresh venue placement: the
    order's touch window restarts here (``created_at = utcnow()``), so ``_touch_fill_price``'s
    1-minute-candle scan can never reach back to a touch that happened BEFORE the re-price.
    Without this, a TP re-priced down after a rung fill "filled" at a high the market had left
    minutes earlier (HEI session 300, 2026-09-21: a TP re-priced to 0.152928's session average
    booked a SELL at 0.17058 — +11.5% — against a market sitting at ~0.153). No-op on
    ``created_at`` under the live resting model: there a re-price is a real cancel+replace
    against the exchange, and ``created_at`` there also drives the resting-timeout check
    (``sync_resting_orders``), which must not be disturbed by this helper.
    """
    order.price = price
    order.quantity = quantity
    if touch_model_active():
        order.created_at = utcnow()


def _touch_candles(limit_orders: list[PendingOrder]) -> dict[str, list]:
    """1-minute candles per symbol, reaching back to the OLDEST queued limit (capped)."""
    if not limit_orders:
        return {}
    from app import scanner

    now_ms = int(utcnow().replace(tzinfo=timezone.utc).timestamp() * 1000)
    oldest = min(_created_ms(o) for o in limit_orders)
    need = int((now_ms - oldest) / 60_000) + 2
    limit = max(5, min(240, need))
    try:
        results, _ = scanner._prefetch_candles(
            settings.data_exchange, sorted({o.symbol for o in limit_orders}), "1m", limit)
    except Exception:
        logger.warning("touch model: 1m candle fetch failed — falling back to the price sample",
                       exc_info=True)
        return {}
    return {sym: candles for sym, (candles, _hit) in results.items() if candles}


def _created_ms(order: PendingOrder) -> int:
    ts = order.created_at or utcnow()
    return int(ts.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _touch_fill_price(order: PendingOrder, candles: list) -> float | None:
    """The price a resting LIMIT would have filled at, from the 1-minute candles since it was
    queued — or None if no candle reached it.

    Mirrors the venue: the order is only ON the book once a candle opens on the passive side
    of the limit (a post-only BUY below the market is rejected and re-placed later — so a rung
    queued while the market already sits under it waits for the market to come back above and
    dip again). Once resting, the first candle that trades through the limit fills it: at the
    limit, or at the candle's open when the bar gapped past it (the venue's price improvement,
    same rule as the backtest's B4). Strict "through" vs exact touch is the
    ``paper_fill_needs_trade_through`` knob — an exact touch on the venue often leaves you in
    the queue behind size that got there first.

    The scan starts at the NEXT full minute after ``created_at``, never the candle the order was
    placed/re-priced INSIDE: that candle's high/low can reflect trading that happened before the
    order ever existed at this price (a re-price restarts ``created_at`` — see
    ``reprice_resting_order`` — but a stale in-progress candle would still straddle the moment of
    the re-price). Conservative: a genuine touch in the remainder of the placement's own minute
    (< 60s) can be missed, but nothing from before the order existed at this price is ever booked.
    """
    created_ms = _created_ms(order)
    since = created_ms - (created_ms % 60_000) + 60_000
    limit = order.price
    strict = bool(settings.paper_fill_needs_trade_through)
    placed = False
    for c in candles:
        if c["ts"] < since:
            continue
        if order.side == "BUY":
            if not placed:
                placed = c["open"] > limit
            if placed and (c["low"] < limit if strict else c["low"] <= limit):
                return min(limit, c["open"])
        else:
            if not placed:
                placed = c["open"] < limit
            if placed and (c["high"] > limit if strict else c["high"] >= limit):
                return max(limit, c["open"])
    return None


def reset_pending_buy_touch_windows(db: Session, orders_: list[PendingOrder] | None = None) -> int:
    """Restart the touch window of touch-model PENDING LIMIT BUYs that could not execute for a
    reason that has nothing to do with whether the market touched them (today: held back by
    the breaker freeze). Any touch already on record for one of these rows happened while it
    could not act, so a later retry must need a FRESH touch, not that one. Never touches a
    SELL — exits are never gated by the freeze at all. No-op (returns 0) unless
    ``touch_model_active()``. Commits once.

    ``orders_``: the specific rows to reset (filtered down to PENDING/kss/BUY/LIMIT/priced/
    unlinked, same shape as the base query below) — today, whichever BUYs
    ``auto_fill_due_orders`` actually held back this pass under ``freeze_blocks`` (a ladder rung
    of an active dca_down session now passes THROUGH a freeze instead of being reset). ``None``
    (the default) resets every candidate row matching the base filter, which is what a caller
    with no per-row list wants (e.g. ``breaker_blocks_ladder_rungs=True``, where every automated
    BUY is held back and there is nothing narrower to pass in).
    """
    if not touch_model_active():
        return 0
    if orders_ is None:
        rows = (
            db.query(PendingOrder)
            .filter(
                PendingOrder.status == PENDING,
                PendingOrder.source == "kss",
                PendingOrder.side == "BUY",
                PendingOrder.order_type == "LIMIT",
                PendingOrder.price > 0,
                PendingOrder.exchange_order_id.is_(None),
            )
            .all()
        )
    else:
        rows = [
            o for o in orders_
            if o.status == PENDING and o.source == "kss" and o.side == "BUY"
            and o.order_type == "LIMIT" and o.price > 0 and o.exchange_order_id is None
        ]
    if not rows:
        return 0
    now = utcnow()
    for o in rows:
        o.created_at = now
    db.commit()
    return len(rows)


def session_still_going(db: Session, source_ref: str | None) -> bool:
    """False when a `pyramid:N:*` row belongs to a KSS session that has ended (or vanished).

    The last line of defence against buying into a dead session. `sweep_orphan_waves` retires
    such rungs, but it deliberately skips rows carrying a terminal `exchange_status` to avoid
    stranding a fill only the dead-link reaper can book — and that is EXACTLY the set the
    reaper then releases, later in the same cycle. Once the link is NULL the row is an ordinary
    queued rung again and nothing re-checked whose session it was.

    It happened live: `resting_link_released` on order 4 (ARB) at 06:16:20, then 172 ARB booked
    to `pyramid:4:wave:0` at 06:16:23 — into a session STOPPED for 17 hours. The new
    `EXPIRE_MAKER` self-trade mode feeds it: a stop sweeping our own rung EXPIRES the rung,
    which is a terminal status, so the app could buy back into the fall it just sold to escape.

    Non-pyramid rows always pass, and so does a row whose session cannot be found: a MISSING
    session is `sweep_orphan_waves`'s job (it retires those), and refusing here on a row the
    caller never had a session for would block ordinary flows. What this exists to stop is the
    narrower, observed case — a session that EXISTS and has ENDED.
    """
    ref = str(source_ref or "")
    if not ref.startswith("pyramid:"):
        return True
    try:
        session_id = int(ref.split(":")[1])
    except (IndexError, ValueError):
        return True
    from app.kss.service import (
        SESSION_ACTIVE,
        SESSION_PENDING,
        SESSION_TP_TRIGGERED,
        KssSession,
    )

    row = db.get(KssSession, session_id)
    if row is None:
        return True
    return row.status in (SESSION_ACTIVE, SESSION_PENDING, SESSION_TP_TRIGGERED)


def _active_dca_ladder_session(db: Session, order: PendingOrder):
    """The KSS session *order* is a DCA-ladder rung (wave >= 1) of, or ``None`` when it is not
    — the ONE shape ``freeze_blocks`` exempts from the circuit-breaker freeze.

    Measured (2026-09-21, owner-approved): blocking DCA rung buys during a crash makes
    drawdown WORSE at every capital level the ladder is the recovery mechanism, not new risk,
    so a freeze whose job is to stop new risk must not hold rungs of a session already
    committed back. ``None`` for everything else this is NOT allowed to exempt:

      * wave 0 (the entry — new capital into a symbol with no position yet);
      * a Pyramid-UP add/defensive rung — anti-martingale (buying MORE of a winner), the
        opposite risk shape a crash brake exists to hold back, and it reuses the EXACT SAME
        ``pyramid:{id}:wave:{k}`` source_ref shape as a dca_down rung, so the only reliable
        tell is the session's own ``strategy_mode``;
      * a manual/non-kss order;
      * a session that is not ``SESSION_ACTIVE`` right now — deliberately stricter than
        ``session_still_going`` (which also passes PENDING and TP_TRIGGERED): a PENDING
        session has not even placed wave 0 yet (nothing to "recover"), and a TP_TRIGGERED
        session is already on its way out — neither is the running ladder this exemption
        exists for, and letting either one through as a BUY would be new risk, not the
        ladder's recovery mechanism.
    """
    if order.source != "kss":
        return None
    ref = str(order.source_ref or "")
    parts = ref.split(":")
    if len(parts) != 4 or parts[0] != "pyramid" or parts[2] != "wave":
        return None
    try:
        session_id = int(parts[1])
        wave_num = int(parts[3])
    except ValueError:
        return None
    if wave_num < 1:
        return None
    from app.kss.service import SESSION_ACTIVE, KssSession

    row = db.get(KssSession, session_id)
    if row is None or row.status != SESSION_ACTIVE or row.strategy_mode != "dca_down":
        return None
    return row


def freeze_blocks(db: Session, order: PendingOrder) -> bool:
    """Whether the circuit-breaker freeze should hold *order* back RIGHT NOW — the single
    place this rule lives; every automated placement/approval/resting site calls this instead
    of ``runtime.is_frozen`` directly, so the exemption cannot drift out of sync between them.

    Always False (never blocked) when:
      * *order* is a SELL — exits are never gated by the freeze, on any path;
      * the breaker is not frozen at all.

    Otherwise True (blocked) UNLESS ``breaker_blocks_ladder_rungs`` is off AND *order* is a
    DCA-ladder rung (wave >= 1) of a still-active ``dca_down`` session
    (``_active_dca_ladder_session``) — the one case measured to make a freeze's drawdown
    WORSE instead of better. ``breaker_blocks_ladder_rungs=True`` restores the exact old
    behaviour: a freeze blocks every automated BUY, rung or not.
    """
    if order.side != "BUY":
        return False
    if not runtime.is_frozen(db):
        return False
    if settings.breaker_blocks_ladder_rungs:
        return True
    return _active_dca_ladder_session(db, order) is None


def auto_fill_due_orders(db: Session) -> list[int]:
    """
    Full-auto: auto-approve pending KSS-sourced orders whose limit the market has
    reached (BUY: price ≤ target, SELL: price ≥ target, MARKET: always due). Only
    touches `source="kss"` orders — manual orders always require human approval.
    Returns the approved order ids.

    A frozen circuit breaker never stops a SELL here — exits are never gated, on any path,
    including a paper resting take-profit LIMIT (this function used to return `[]` outright
    while frozen, which blocked that fill too; the per-order `freeze_blocks` check below
    replaces that early return). A BUY is filtered per order: with `breaker_blocks_ladder_rungs`
    off (the default), a DCA-ladder rung (wave >= 1) of a still-active dca_down session passes
    straight through a freeze (measured: blocking it makes drawdown worse); every other
    automated BUY (wave 0, a new session, a Pyramid-UP add, ...) stays held back exactly as
    before. See `freeze_blocks`.
    """
    _prune_stale_rung_starved_alerts(db)
    pend = (
        db.query(PendingOrder)
        .filter(
            PendingOrder.status == PENDING,
            PendingOrder.source == "kss",
            # An order already resting on the exchange (1.5) is the venue's to fill —
            # approving it here would place a SECOND order for the same rung.
            PendingOrder.exchange_order_id.is_(None),
            # A resting STOP_LOSS_LIMIT (task 1.10, app.kss.service._maintain_live_stop) sits
            # BELOW the market by construction — this query's own SELL-due rule (`mkt >=
            # o.price`) is therefore true on almost every tick, which would auto-approve it as
            # a MARKET sell of the whole position the instant it ever lost its exchange link
            # (a cancel mid-replace, a bug). Never let this path touch one.
            PendingOrder.order_type != "STOP",
        )
        .all()
    )
    # Never act on a rung whose session has ended, however it came to be queued again. BUYs only:
    # a deadline / stop close marks its session STOPPED in the same breath as it queues the exit,
    # so filtering SELLs too held back exactly the orders that take the position out.
    pend = [o for o in pend if o.side == "SELL" or session_still_going(db, o.source_ref)]
    if not pend:
        return []
    prices = get_current_prices(list({o.symbol for o in pend}))
    # Paper touch model: a LIMIT is filled by the 1-minute candle that touched it, not by the
    # price sample this cycle happens to take. Without this, paper missed every touch that
    # bounced back inside the 15-minute cycle — the ladder under-filled and fast take-profits
    # were lost, on exactly the mechanism the deep-ladder experiment measures.
    touches: dict[str, list] = {}
    if touch_model_active():
        touches = _touch_candles([o for o in pend if o.order_type == "LIMIT" and o.price > 0])
    approved: list[int] = []
    veto_touch_reset = False
    frozen_blocked: list[PendingOrder] = []
    starved: list[dict] = []
    for o in pend:
        # Exit SELLs reduce risk — never let a (possibly stale) veto trap them; only a
        # vetoed BUY (new risk) is held back.
        if o.auto_veto and o.side == "BUY":
            if touch_model_active() and o.status == PENDING:
                # It could not execute this cycle because it is vetoed, not because the market
                # never touched it — any touch already on record for it happened while it could
                # not act. Restart the touch window (batched: one commit after the loop, not
                # per row) so it needs a FRESH touch once the veto lifts.
                o.created_at = utcnow()
                veto_touch_reset = True
            continue
        if o.side == "BUY" and freeze_blocks(db, o):
            # Held back by the circuit-breaker freeze (see `freeze_blocks`) — not because the
            # market never touched it. Same reasoning as the veto branch above: batch these for
            # a fresh touch window once the freeze lifts (or the knob changes), so a touch
            # recorded while it could not act can never later back-fill it.
            frozen_blocked.append(o)
            continue
        price = prices.get(o.symbol)
        if price is None:
            continue
        fill_price: float | None = None
        if o.order_type == "LIMIT" and o.price > 0 and o.symbol in touches:
            # The candles decide, and ONLY the candles: a limit the market is already past
            # is NOT a fill — on the venue that post-only order is rejected and re-queued,
            # and it fills only after the market comes back to the passive side and touches
            # it again. The old sampled-price rule booked exactly that as a marketable fill
            # (paper PEPE, 2026-09-13: a take-profit queued 10% under the market "filled" at
            # the market for a +$10 that no venue would have paid). The sampled price is only
            # consulted when there are no candles at all (the `else` branch).
            fill_price = _touch_fill_price(o, touches[o.symbol])
            due = fill_price is not None
        else:
            due = (
                o.order_type == "MARKET"
                or (o.side == "BUY" and o.price > 0 and price <= o.price)
                or (o.side == "SELL" and o.price > 0 and price >= o.price)
            )
        if due:
            try:
                if fill_price is None:
                    approve_order(db, o.id, reviewer="auto-trader")
                else:
                    approve_order(db, o.id, reviewer="auto-trader", fill_price=fill_price)
                    audit.log(db, "orders", "paper_touch_fill", entity=f"order:{o.id}",
                              symbol=o.symbol, side=o.side, limit=o.price,
                              fill=round(fill_price, 10))
            except InsufficientCashError:
                # A wave>=1 rung the account cannot fund at all right now (wave 0's own cash
                # refusal is audited separately by scanner.open_underfunded). This used to be
                # total silence — a `logger.warning` and a retry every tick forever — see
                # `_note_rung_starved`.
                logger.warning("auto-fill %s order %s skipped (cash-starved)", o.symbol, o.id)
                info = _note_rung_starved(db, o, market_price=price)
                if info is not None:
                    starved.append(info)
                if fill_price is not None and o.side == "BUY" and o.status == PENDING:
                    o.created_at = utcnow()
                    db.commit()
                continue
            except Exception as exc:
                # No price, or a venue rejection (ccxt raises InvalidOrder, NOT ValueError —
                # that gap let one -1013 order kill the whole scheduler cycle). Skip this one,
                # keep filling the others, retry next tick.
                logger.warning("auto-fill %s order %s skipped (%s: %s)",
                               o.symbol, o.id, type(exc).__name__, exc)
                if fill_price is not None and o.side == "BUY" and o.status == PENDING:
                    # This BUY was found due by a candle touch (the market reached it in the
                    # past), but could not execute (venue reject, ...). `approve_order` already
                    # put it back to PENDING with its OLD `created_at`, so leaving it as-is
                    # would let a later retry fill at that same stale touch — a market the
                    # account could not have bought at when it happened. Restart the touch
                    # window: only a NEW touch, after this moment, may fill it from here on.
                    # Exits are never made harder to fill, so this only ever applies to a BUY.
                    # The `status == PENDING` guard excludes a row some earlier iteration of
                    # this same loop already moved off PENDING (e.g. a sibling cancelled by
                    # another order's fill) — that row must not be resurrected with a fresh
                    # timestamp.
                    o.created_at = utcnow()
                    db.commit()
                continue
            approved.append(o.id)
    if veto_touch_reset:
        db.commit()
    if frozen_blocked:
        reset_pending_buy_touch_windows(db, frozen_blocked)
    if starved:
        _notify_rung_starved(starved)
    return approved


MANUAL_REVIEWER = "dashboard"


class NotMarketable(ValueError):
    """Paper: a LIMIT approved by hand while the market has not reached it. A subclass of
    ValueError so `approve_all` keeps skipping it; the order stays PENDING and rests."""


class MarketNotTrading(ValueError):
    """Paper: a BUY on a pair the venue is not trading (Binance BREAK/HALT). A ValueError so
    `approve_all` keeps skipping it; the order stays PENDING, exactly as queued."""


def _refuse_if_market_halted(db: Session, order: PendingOrder) -> None:
    """Paper only, BUY only: refuse to fill a BUY on a pair the venue has stopped trading.

    A halted pair keeps a FROZEN ticker (TON/USDT: last 1.6 for months after its last trade), so
    every price-based rule (the touch model aside: a halted pair prints no candles) sees a live
    market and fills it; live would be rejected by the venue. Session 10 (TON, 2026-09-21) was
    such a phantom fill. Never applied to a SELL: exits are never gated, and selling a frozen
    position is the operator's call. Live is skipped (the venue decides). The status read
    (`market.non_trading_bases`) fails open. Audited once per order, then raises
    `MarketNotTrading`."""
    from app import execution, market

    if order.side != "BUY" or execution.live_enabled():
        return
    if (order.symbol or "").upper() not in {b.upper() for b in market.non_trading_bases()}:
        return
    entity = f"order:{order.id}"
    seen = (db.query(AuditLog.id)
            .filter(AuditLog.action == "paper_buy_market_halted",
                    AuditLog.entity == entity)
            .first())
    if seen is None:
        audit.log(db, "orders", "paper_buy_market_halted", entity=entity,
                  symbol=order.symbol, limit=order.price, qty=order.quantity,
                  source_ref=order.source_ref)
        db.commit()  # audit.log only flushes; the caller is about to raise
    raise MarketNotTrading(
        f"{order.symbol}: sàn đang NGỪNG giao dịch cặp này — không khớp BUY trên giá đông cứng"
    )


def _refuse_if_not_marketable(
    db: Session, order: PendingOrder, reviewer: str | None, fill_price: float | None
) -> None:
    """Paper only, operator approvals only (reviewer == "dashboard"): refuse to fill a LIMIT the
    ticker has not reached (SELL: market < limit, BUY: market > limit) — a venue would leave it
    resting. Automated reviewers are deliberately NOT gated here: each owns its marketability
    rule (touch model / the auto-approver's `due` check / the scanner's wave-0 tolerance) and the
    90s guard's force-fill is an exit backstop that must never be slowed. Also skipped for the
    touch model (``fill_price`` given), MARKET orders and live (the venue decides). With no
    market price at all (mkt == 0) the legacy offline fallback stands: the order fills at its
    limit. Writes an audit row, then raises `NotMarketable`."""
    from app import execution

    if (reviewer != MANUAL_REVIEWER or fill_price is not None or order.price <= 0
            or execution.live_enabled()):
        return
    mkt = get_current_prices([order.symbol]).get(order.symbol) or 0.0
    if mkt <= 0:
        return
    if (order.side == "SELL" and mkt >= order.price) or (order.side == "BUY" and mkt <= order.price):
        return
    audit.log(db, "orders", "approve_not_marketable", entity=f"order:{order.id}",
              symbol=order.symbol, side=order.side, limit=order.price, market=mkt,
              reviewer=reviewer)
    db.commit()  # audit.log only flushes; the caller is about to raise
    raise NotMarketable(
        f"Lệnh {order.side} {order.symbol} @ {order.price:g} chưa chạm giá "
        f"(thị trường {mkt:g}) — để nằm chờ, sẽ khớp khi giá chạm"
    )


def approve_order(
    db: Session, order_id: int, reviewer: str | None = None, *, fill_price: float | None = None,
) -> Fill:
    """Approve and paper-execute a pending order; fire KSS fill hook if applicable.

    Auto reviewers are blocked when the circuit-breaker freeze applies to this order (see
    `freeze_blocks` — a DCA-ladder rung of a still-active session is exempt by default).
    Human reviewer 'dashboard' is never blocked, whatever `freeze_blocks` would say.
    ``fill_price`` (paper touch model only): the price a 1-minute candle handed this LIMIT —
    the simulated fill takes it as-is (maker fee, no slippage). Ignored on the live path.

    Raises ValueError when the order was decided elsewhere (see `_claim`) — it never fills twice
    and a rejected order never fills.
    """
    with _execution_slot(order_id):
        return _approve_in_slot(db, order_id, reviewer, fill_price)


def _approve_in_slot(
    db: Session, order_id: int, reviewer: str | None, fill_price: float | None,
) -> Fill:
    """`approve_order`'s body; the caller holds the order's execution slot."""
    from app.circuit import AUTO_REVIEWERS  # lazy — circuit imports portfolio which is fine
    order = _get_pending(db, order_id)
    # The freeze stops NEW RISK, never an exit. This check had no side condition, so a frozen
    # breaker blocked automated take-profits, stop-losses and trailing exits too — turning the
    # control that is supposed to protect capital into one that holds a losing position open.
    # Every other gate in this file is already side-aware; this is the chokepoint they all
    # pass through, so it has to be as well. `freeze_blocks` narrows this further: a DCA-ladder
    # rung of an active session is exempt from the freeze (measured — see its docstring).
    if reviewer in AUTO_REVIEWERS and freeze_blocks(db, order):
        raise ValueError(f"automation frozen — {reviewer} blocked")
    # Paper: no BUY on a pair the venue is not trading (frozen ticker), and marketability —
    # both BEFORE any state change (cash cap, status) so a refusal leaves the order as queued.
    _refuse_if_market_halted(db, order)
    _refuse_if_not_marketable(db, order, reviewer, fill_price)
    # Everything above may have waited on the network: only the database can say whether the row
    # is still ours to execute.
    _claim(db, order, status=APPROVED, reviewer=reviewer)

    planned = trimmed = order.quantity
    trim_record: AuditLog | None = None
    try:
        # HARD cash floor: partial-fill a BUY down to available cash (or refuse) BEFORE anything
        # is sent, so cash can never go negative; a refusal puts the order back as it was.
        trim_record = _apply_cash_cap(db, order)
        trimmed = order.quantity
        fill = _execute(db, order, fill_price=fill_price)
    except ExitUnsellable:
        # Nothing on the venue to sell, ever — re-queuing would only re-run the same refusal
        # every guard tick. The book was reconciled inside _size_exit_to_venue; the row keeps
        # its reject_reason from there.
        order.status = REJECTED
        order.reviewer = reviewer
        db.commit()
        raise
    except Exception:
        # An order that could not execute must go back to the QUEUE, not sit at APPROVED:
        # sync_resting_orders only ever places PENDING rows, so a rung stranded at APPROVED
        # would never reach the exchange and its session would wait forever. Any exchange
        # link _live_execute already stamped is kept — it is how a placed-but-unfilled order
        # stays tracked.
        _undo_cash_trim(db, order, planned, trimmed, trim_record)
        order.status = PENDING
        order.reviewer = None
        order.decided_at = None
        db.commit()
        raise
    order.status = EXECUTED
    if reviewer == MANUAL_REVIEWER:  # no other record of a human approval exists
        mkt = get_current_prices([order.symbol]).get(order.symbol) or 0.0
        audit.log(db, "orders", "manual_approve", entity=f"order:{order.id}",
                  symbol=order.symbol, side=order.side, limit=order.price, market=mkt,
                  fill_price=fill.price)
    db.commit()
    db.refresh(fill)

    _fire_fill_hook(db, order, fill.quantity, fill.price)

    # Best-effort Telegram trade/risk alert — must never break or delay the fill.
    try:
        from app import notify

        notify.fill_alert(fill)
    except Exception:  # network/notify error is non-fatal
        logger.debug("fill_alert failed for fill %s", fill.id)

    return fill


def _fire_fill_hook(db: Session, order: PendingOrder, qty: float, price: float) -> None:
    """Tell the KSS strategy about a fill that is ALREADY COMMITTED. Never raises: a strategy
    hook must never corrupt the fill.

    A failure is rolled back first — the hook mutates the wave and the session before its own
    commit, and the caller's next commit used to persist whichever half of that had been done.
    Discarded whole, the wave stays `sent`, which is exactly what `service.replay_lost_fill_hooks`
    looks for on the next guard tick / cycle.
    """
    if order.source != "kss" or not order.source_ref:
        return
    order_id, symbol, ref = order.id, order.symbol, order.source_ref
    try:
        from app.kss.service import handle_fill_event

        handle_fill_event(db, ref, qty, price)
    except Exception as exc:
        db.rollback()
        logger.exception(
            "KSS FILL HOOK FAILED for order %s (%s): the fill of %s @ %s is booked but its session "
            "does not know about it yet", order_id, ref, qty, price)
        try:
            audit.log(db, "orders", "fill_hook_failed", entity=f"order:{order_id}", symbol=symbol,
                      source_ref=ref, qty=qty, price=price, error=type(exc).__name__)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("could not record fill_hook_failed for order %s", order_id)


# --- execution dispatch (paper by default; live only when explicitly on) ---


def _execute(db: Session, order: PendingOrder, *, fill_price: float | None = None) -> Fill:
    """Route an approved order to live placement when go-live is active, else paper.

    Paper is the default everywhere — live runs ONLY when `execution.live_enabled()`
    (master flag + API keys). See app/execution.py.
    """
    from app import execution

    if execution.live_enabled():
        return _live_execute(db, order)
    return _paper_execute(db, order, fill_price=fill_price)


def _live_execute(db: Session, order: PendingOrder) -> Fill:
    """Place a REAL order, re-gating new-exposure BUYs (breaker + notional cap). SELL
    exits are never gated. Raises (never silently papers) if a guard or the exchange fails."""
    from app import execution
    from app.data.providers import live_provider

    # 1.5: under the resting model an ENTRY rung is placed by sync_resting_orders and left on
    # the book, so the synchronous path must not touch it. Sending it here places a post-only
    # order that cannot fill on placement, which then fails the "no fill price" check below —
    # and the venue is left holding an order this row has not been linked to yet. Refuse
    # BEFORE contacting the exchange; the rung stays PENDING and rests on the next cycle.
    # Exits are never refused: a SELL that reduces risk must always be allowed through.
    # Wave 0 is exempt: it is the entry, and it takes (see is_entry_wave).
    if (
        resting_model_active()
        and order.side == "BUY"
        and order.source == "kss"
        and order.order_type == "LIMIT"
        and not order.exchange_order_id
        and not is_entry_wave(order)
    ):
        raise ValueError(
            f"order {order.id} belongs to the resting model — it must rest on the exchange "
            "via sync_resting_orders, not execute synchronously"
        )

    # A7 fix: whether the cancel-resting branch below ran for this call. That branch, by
    # construction, already asked the venue for this order's final state (via _cancel_resting
    # -> _book_delta) — so the probe further down must never re-ask about the SAME
    # clientOrderId afterward: `order.exchange_order_id` is cleared to None on a successful
    # cancel, which would otherwise make the probe's "nothing linked yet" condition always
    # true right after a cancel and hand it back the order JUST cancelled (a zero-fill cancel
    # would then be adopted as a fresh fill; a partial-fill cancel would have its cumulative
    # fill booked a SECOND time on top of what _cancel_resting already booked).
    was_resting = False

    # 1.5: this row already rests on the exchange. Reaching here means someone wants it
    # filled NOW (an operator approval, or the position-guard forcing a crash exit), so take
    # the resting order off the book first — a row must never have two live orders. A cancel
    # that fails aborts the placement: placing anyway would double the exposure.
    if order.exchange_order_id:
        was_resting = True
        # Book whatever it filled BEFORE unlinking. A cancel races the venue, and
        # reconcile_live_orders only looks at linked rows — dropping the link first loses that
        # fill for good. _cancel_resting already does exactly this, so reuse it; a refusal
        # aborts, because placing anyway would double the exposure.
        booked_before, _ = _booked_qty_fee(db, order.id)
        if not _cancel_resting(db, order):
            raise ValueError(
                f"order {order.id}: could not take the resting order off the book — "
                "refusing to place a second one"
            )
        # ...and True does NOT mean "nothing was taken off the book". The venue answering
        # -2011 IS the fill case: _cancel_resting books it and returns True. Placing the full
        # size after that buys the rung twice. Only the part the venue did not fill may go out.
        booked_after, _ = _booked_qty_fee(db, order.id)
        just_filled = booked_after - booked_before
        if just_filled > 1e-9:
            remaining = order.quantity - just_filled
            fill = (
                db.query(Fill)
                .filter(Fill.pending_order_id == order.id)
                .order_by(Fill.id.desc())
                .first()
            )
            if remaining <= 1e-9 or (order.price > 0 and remaining * order.price
                                     < settings.scan_min_notional):
                logger.info(
                    "order %s: the venue had already filled %s of %s — placing nothing more",
                    order.id, just_filled, order.quantity,
                )
                db.commit()
                return fill
            logger.info("order %s: venue filled %s of %s during the cancel — placing the "
                        "remaining %s", order.id, just_filled, order.quantity, remaining)
            order.quantity = remaining

    # New exposure (BUY) is gated; exits (SELL) are never blocked. The reference price exists only
    # for the notional cap, so it is looked up for a BUY alone: a SELL that waited on it was held
    # back whenever the price feed was down, while the venue prices a MARKET order itself.
    # `freeze_blocks` exempts a DCA-ladder rung of a still-active dca_down session from the freeze
    # by default — see its docstring for the measured reasoning.
    if order.side == "BUY":
        ref_price = order.price if order.price > 0 else (
            get_current_prices([order.symbol]).get(order.symbol) or 0.0
        )
        if ref_price <= 0:
            raise ValueError(f"No price available to execute {order.symbol}")
        if freeze_blocks(db, order):
            raise ValueError("circuit-breaker frozen — live BUY blocked")
        notional = ref_price * order.quantity
        notional_cap = capital_scale.live_order_notional_cap_usd(db).value
        if notional > notional_cap:
            raise ValueError(
                f"live BUY notional {notional:.2f} exceeds cap "
                f"{notional_cap:.2f}"
            )

    # A market exit (sl / trailing / trail_sl / deadline / tp) is a MARKET SELL for the whole position
    # — and under the resting model the SAME position is already promised to the session's
    # resting take-profit, which LOCKS the coins on the venue. Sent as-is the exit is refused
    # with -2010 insufficient balance, the guard retries it every 90 s, and the session stays
    # ACTIVE (so `sync_resting_tp` never retires the TP that is in the way): a deadlock. Live,
    # 2026-09-12: orders 197 / 264 / 311 refused 1,874 / 636 / 165 times over three days while
    # PUMP drifted from −1.8% to −18%. The take-profit comes off the book FIRST, then the exit
    # is sized to what the venue actually holds (a testnet reset had left the wallet short of
    # the booked quantity, which is the other way the same order is refused forever).
    # Retiring is keyed on what actually rests, not on the maker switch: `_maintain_live_stop`
    # puts a stop on the venue with MAKER_ORDERS off as well, and it locks the coins just the same.
    if (
        order.side == "SELL"
        and order.order_type == "MARKET"
        and _is_market_exit(order.source_ref)
    ):
        retired = (_retire_sibling_exits(db, order)
                   if str(order.source_ref).startswith("pyramid:") else 0)
        if retired or resting_model_active():
            _size_exit_to_venue(db, order)

    pair = live_provider().pair(order.symbol)
    # An entry must actually fill. A post-only BUY at the market is rejected outright (-2010),
    # and even a plain LIMIT only rests when the market ticks up between the scan and the
    # placement — both leave the session ACTIVE holding nothing, which is what the first soak
    # produced. So wave 0 goes out as MARKET: the spread is the price of being in the trade.
    # Every DCA rung below it still rests and still earns the maker side.
    entry = is_entry_wave(order)
    cid = execution.client_order_id(order.id)  # idempotent placement (1.10)

    # A7: probe the venue for this clientOrderId BEFORE placing, catching a lost response after
    # Binance already accepted a PRIOR attempt — see execution.fetch_order_by_client_id for why
    # the reactive duplicate-clientOrderId recovery inside place_live_order cannot catch this for
    # a MARKET order. Skipped entirely when this call just cancelled a resting order above
    # (`was_resting`): that path already asked the venue for this exact order's final state
    # (_cancel_resting -> _book_delta), so re-probing the SAME clientOrderId would hand back the
    # order just cancelled/booked instead of anything new. Also skipped while a rate/order-budget
    # hold is active: a SIGNED probe call during a 418 amplifies an IP ban, and skipping it never
    # gates anything — the fall-through is placement, whose own rate gates are urgent-exempt for
    # a SELL.
    result: dict | None = None
    if (
        execution.live_enabled()
        and not was_resting
        and order.exchange_order_id is None
        and not execution.rate_hold_active()
    ):
        try:
            probed = execution.fetch_order_by_client_id(pair, cid)
        except Exception:
            probed = None
            logger.warning(
                "order %s: idempotency probe failed for clientOrderId %s — placing normally",
                order.id, cid, exc_info=True,
            )
        else:
            if probed is not None:
                probed_status = str(probed.get("status") or "").lower()
                probed_qty = float(probed.get("quantity") or 0.0)
                booked_already, _ = _booked_qty_fee(db, order.id)
                if probed_qty > 1e-12 and booked_already <= 1e-9:
                    # The clean lost-response case: Binance accepted a prior attempt whose
                    # response never reached us, this row has never booked anything against it,
                    # and the venue now reports a real fill quantity — adopt it instead of a
                    # second placement. Credit the ORDERS budget the lost attempt never got to
                    # record (no placement, no fill, ever went through our own tracker for it).
                    result = probed
                    execution.record_order_placed()
                    execution.record_order_filled()
                    logger.info(
                        "order %s: recovered an existing venue order for clientOrderId %s — "
                        "not placing a second one", order.id, cid,
                    )
                elif probed_status in _TERMINAL_EXCHANGE_STATUS and probed_qty <= 1e-12:
                    # Terminal (cancelled/expired/rejected) with nothing filled — nothing to
                    # adopt here; place normally.
                    result = None
                elif probed_status and probed_status not in _TERMINAL_EXCHANGE_STATUS:
                    # Still resting on the venue (open/new) with no clean fill to adopt (either
                    # nothing filled yet, or this row already booked fills against a prior
                    # order). Link this row to it and hand off to reconcile_live_orders rather
                    # than invent a fill price here — mirrors the normal placement link below:
                    # stamped + committed BEFORE raising, so a rollback can never erase a link
                    # to an order that is really out there.
                    if probed.get("raw_id") is not None:
                        order.exchange_order_id = str(probed.get("raw_id"))
                    order.exchange_status = probed_status or None
                    db.commit()
                    raise ValueError(
                        f"order {order.id}: recovered a resting live order; awaiting reconcile"
                    )
                else:
                    # Ambiguous — placing is always recoverable via the venue's own
                    # duplicate-clientOrderId rejection; adopting wrongly is not.
                    result = None
    if result is None:
        # D2-gap: this is the actual venue placement call (as opposed to the gate checks
        # above/below, which are refusals this row will legitimately retry, not exchange
        # failures) — track it the same way `_place_resting` tracks its own placement call,
        # so a PERSISTENT non-auth failure here (filter error, -1013, insufficient balance)
        # is no longer totally silent.
        try:
            result = execution.place_live_order(
                pair, order.side, order.quantity, order.price,
                "MARKET" if entry else order.order_type,
                maker_orders=False if entry else None,
                client_order_id=cid,
            )
        except Exception as exc:
            _note_placement_failure(order, f"{type(exc).__name__}: {exc}")
            raise
    _note_placement_success(order.id)
    # Link the order to its exchange id + last-seen status FIRST, so reconcile_live_orders()
    # (1.4) can pick up any further fills (e.g. a partial that completes later) — and, above
    # all, so an order that reached the venue is never left untracked. This used to happen
    # after the "no fill price" check below, which meant a maker order that rested instead of
    # filling was abandoned on the exchange: nothing to reconcile it, nothing to cancel it.
    # Committed before raising for the same reason — a rollback would erase the link to an
    # order that is really out there.
    if result.get("raw_id") is not None:
        order.exchange_order_id = str(result.get("raw_id"))
    order.exchange_status = str(result.get("status") or "") or None

    eff = float(result.get("price") or 0.0)
    if eff <= 0:
        db.commit()
        raise ValueError("live order returned no fill price")
    qty = float(result.get("quantity") or order.quantity)
    fee = float(result.get("fee") or 0.0)
    # Book what the wallet RECEIVED. On a spot BUY Binance's commission comes out of the coin,
    # so the venue's `filled` overstates our holding by ~0.1% — and the exit that later asks
    # for the booked quantity is rejected -2010, killing the take-profit and the stop-loss in
    # silence. A SELL's commission comes out of the proceeds instead, so its quantity stands.
    if order.side == "BUY":
        qty = max(0.0, qty - float(result.get("fee_base") or 0.0))

    realized = _update_position(db, order.symbol, order.side, qty, eff, fee)
    fill = Fill(
        pending_order_id=order.id,
        # Tag it, or this path keeps minting NULL-keyed fills and a row that reaches a THIRD
        # exchange order re-acquires the netting bug the tagging exists to prevent.
        exchange_order_id=order.exchange_order_id,
        symbol=order.symbol,
        side=order.side,
        quantity=qty,
        price=eff,
        fee=fee,
        slippage=0.0,
        realized_pnl=realized,
        source_ref=order.source_ref,
        strategy_name=order.strategy_name,
    )
    db.add(fill)
    db.flush()
    logger.info(
        "LIVE fill order %s: %s %s %s @ %s", order.id, order.side, qty, order.symbol, eff
    )
    return fill


# --- async live reconciliation (live-readiness 1.4) ---------------------

# ccxt-normalised statuses after which an order will see no further fills.
_TERMINAL_EXCHANGE_STATUS = {"closed", "filled", "canceled", "cancelled", "expired", "rejected"}


def _booked_qty_fee(db: Session, pending_order_id: int,
                    exchange_order_id: str | None = None) -> tuple[float, float]:
    """Sum (quantity, fee) of Fills already recorded — the idempotency key for live
    reconciliation, so a fill already booked is never double-counted however often
    reconcile runs.

    Scoped to ONE exchange order when given. The venue reports a cumulative `filled` per
    order, so comparing it against every fill the pending_order ever had is only equivalent
    while the row has had a single exchange order. After a cancel-and-re-place the old
    order's fills would be netted off the new one's total and real fills silently skipped.
    Rows booked before this column existed have it NULL and are counted for every order,
    which preserves the old behaviour for that history instead of double-booking it."""
    q = db.query(Fill.quantity, Fill.fee).filter(Fill.pending_order_id == pending_order_id)
    if exchange_order_id is not None:
        q = q.filter(
            (Fill.exchange_order_id == str(exchange_order_id)) | (Fill.exchange_order_id.is_(None))
        )
    rows = q.all()
    return (sum(r[0] for r in rows), sum(r[1] for r in rows))


def reconcile_live_orders(db: Session) -> list[int]:
    """Poll resting live orders and book any newly-reported fills (live mode only).

    The async counterpart to synchronous paper execution: a live maker order rests on
    the exchange (status NEW/open) and fills later. Each pass fetches every tracked
    order's status and books the *delta* between the venue's cumulative ``filled`` and
    the quantity we have already recorded as Fills — so a NEW→FILLED transition creates
    exactly one Fill + Position update, and re-running is idempotent (delta 0 → no-op).
    Partial fills accumulate across passes. Paper mode no-ops (``live_enabled()`` False).

    Booking reflects what the exchange already did, so it is NOT gated by the circuit
    breaker (the breaker blocks *new* placement, never the recording of a real fill —
    same invariant as never gating a SELL exit). Returns the ids that booked a fill.
    """
    from app import execution
    from app.data.providers import live_provider

    if not execution.live_enabled():
        return []

    tracked = (
        db.query(PendingOrder)
        .filter(
            PendingOrder.exchange_order_id.isnot(None),
            (PendingOrder.exchange_status.is_(None))
            | (PendingOrder.exchange_status.notin_(_TERMINAL_EXCHANGE_STATUS)),
        )
        .all()
    )
    booked: list[int] = []
    for order in tracked:
        order_id = order.exchange_order_id
        if not order_id:  # guarded by the query filter, but keep the type checker honest
            continue
        try:
            pair = live_provider().pair(order.symbol)
            res = execution.fetch_live_order(pair, order_id)
        except Exception:  # a transient fetch error must not break the cycle — retry next pass
            logger.exception("reconcile: fetch_order failed for %s (order %s)", order.symbol, order.id)
            continue

        if _book_delta(db, order, res):
            booked.append(order.id)
    db.commit()
    return booked


def _venue_fill_time(res: dict) -> datetime:
    """The venue's own fill time from ``res["filled_at_ms"]`` (see ``execution._venue_fill_ms``),
    converted to this codebase's naive-UTC convention (``app.clock.utcnow``). Falls back to
    "now" when the venue reported nothing usable — absent, zero/negative, or more than 24h in
    the FUTURE (clock skew must never write a future fill; a reconcile pass should record "when
    we found out" rather than a lie). Fixes fills being mis-dated by hours to a day after any
    outage or delayed reconcile pass (live evidence: four DCA rungs filled during a 30h outage
    all carried the reconcile pass's own time instead of the venue's 2026-09-02 fill times)."""
    now = utcnow()
    ms = res.get("filled_at_ms")
    if not ms or ms <= 0:
        return now
    try:
        dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return now
    if dt > now + timedelta(hours=24):
        return now
    return dt


def _book_delta(db: Session, order: PendingOrder, res: dict) -> bool:
    """Book the *delta* between the venue's cumulative fill and what we already recorded.

    The idempotent core of reconciliation: a NEW→FILLED transition creates exactly one Fill +
    Position update, re-running is a no-op (delta 0), and partial fills accumulate across
    calls. Also stamps the row's exchange status, and marks it EXECUTED once the venue is
    terminal with something filled. Returns True when a Fill was created.

    Shared with ``_cancel_resting``: a cancel has to book what the venue already filled
    BEFORE the exchange link is dropped, because reconcile never looks at an unlinked row.
    """
    from app import execution

    status = str(res.get("status") or "").lower()
    cum_filled = float(res.get("filled") or 0.0)
    # Net of the base-asset commission on a BUY, for the same reason as the synchronous path:
    # the venue's cumulative `filled` is gross, the wallet received less, and an exit sized on
    # the gross figure is rejected -2010. Under the resting model this is where MOST fills are
    # booked, so getting it wrong here is the common case, not the edge one.
    if order.side == "BUY":
        cum_filled = max(0.0, cum_filled - float(res.get("fee_base") or 0.0))
    avg = float(res.get("average") or 0.0)
    cum_fee = float(res.get("fee") or 0.0)

    def _stamp_exchange_state() -> None:
        # Record the venue status — and EXECUTED once terminal with something filled. Runs
        # BEFORE the KSS fill hook (not after, as this originally did): the hook's deploy-
        # headroom check (_pending_wave_notional) queries rows still PENDING/APPROVED to size
        # the next rung's reservation, and this order must drop OUT of that count the instant
        # its money is booked into total_cost, or it is charged twice — once as total_cost,
        # once as still-pending notional (WLD#13, audit row 1532: headroom computed 48.21
        # instead of the real 124.11). Mirrors approve_order's ordering — the synchronous path
        # never had this bug. The stamp runs immediately before the Fill's own `db.flush()`
        # (same call site, right below) — the two are the SAME unit of work: if booking throws
        # before that flush, neither the stamp nor the Fill were ever sent to the database, and
        # nothing here needs a rollback of its own. Once the flush succeeds, the stamp IS
        # visible to any query on this connection (including the KSS hook's) before the
        # eventual commit — that visibility, not avoidance, is the whole point of the ordering.
        order.exchange_status = status or order.exchange_status
        if status in _TERMINAL_EXCHANGE_STATUS and cum_filled > 0:
            order.status = EXECUTED
            order.decided_at = order.decided_at or utcnow()

    booked = False
    venue_order_id = str(res.get("raw_id") or order.exchange_order_id or "") or None
    booked_qty, booked_fee = _booked_qty_fee(db, order.id, venue_order_id)
    delta = cum_filled - booked_qty
    if delta > 1e-9 and avg > 0:
        delta_fee = max(cum_fee - booked_fee, 0.0)
        realized = _update_position(db, order.symbol, order.side, delta, avg, delta_fee)
        fill = Fill(
            pending_order_id=order.id,
            symbol=order.symbol,
            side=order.side,
            quantity=delta,
            price=avg,
            fee=delta_fee,
            slippage=0.0,
            realized_pnl=realized,
            source_ref=order.source_ref,
            strategy_name=order.strategy_name,
            exchange_order_id=venue_order_id,
            executed_at=_venue_fill_time(res),
        )
        db.add(fill)
        _stamp_exchange_state()  # before the flush + KSS hook — see the note above
        db.flush()
        booked = True
        # A resting maker order was still OUTSTANDING against the ORDERS budget (a cancel never
        # credits it, only a fill does — see the note in app/execution.py). This is where the
        # async fill this module discovers is first known, so it is where the credit belongs —
        # but ONE placement may only ever return ONE unit. A maker order in a thin book fills in
        # several deltas, and crediting each of them would make the tracker believe we have more
        # budget than we do, which is the one direction that ends in a -1015.
        if booked_qty <= 1e-9:
            execution.record_order_filled()
        logger.info(
            "LIVE reconciled fill order %s: %s %s %s @ %s (status=%s)",
            order.id, order.side, delta, order.symbol, avg, status,
        )
        # Advance the KSS ladder on the booked quantity (same hook approve_order fires). The fill
        # is committed first: a failing hook is rolled back, and that must not take a fill the
        # venue really made with it (`_cancel_resting` drops the link right after this returns).
        db.commit()
        _fire_fill_hook(db, order, delta, avg)
        try:
            from app import notify

            notify.fill_alert(fill)
        except Exception:
            logger.debug("fill_alert failed for fill %s", fill.id)

    if not booked:
        _stamp_exchange_state()  # nothing new to book — still record the venue's state
    return booked


# --- live resting-maker model (live-readiness 1.5) ----------------------


class ExitUnsellable(ValueError):
    """The venue holds NONE of the asset a risk exit wants to sell, free or locked: there is no
    order that could ever fill, so retrying every 90 s is not an exit — it is a log full of
    -2010. Raised after the book has been reconciled to the venue; ``approve_order`` keeps the
    order REJECTED instead of re-queuing it."""


def _is_market_exit(source_ref: str | None) -> bool:
    """Whether a MARKET SELL with this ref exits a whole KSS position: ``pyramid:{id}:<kind>``, or
    an ``orphan:*`` sweep of inventory no session covers. ``:tp`` counts — the resting take-profit
    shares that ref but is a LIMIT; the MARKET one is the dynamic / trail-after-tp exit, and
    leaving it out had it refused -2010 behind its own session's resting stop on every tick."""
    ref = str(source_ref or "")
    if ref.startswith("orphan:"):
        return True
    parts = ref.split(":")
    return len(parts) == 3 and parts[0] == "pyramid"


def _retire_sibling_exits(db: Session, exit_order: PendingOrder) -> int:
    """Take the session's resting exit(s) off the book before its market exit goes out.

    Covers both a resting take-profit LIMIT (``pyramid:{sid}:tp``) and a resting
    STOP_LOSS_LIMIT (``pyramid:{sid}:stop`` — task 1.10, ``app.kss.service._maintain_live_
    stop``): either one LOCKS the position's coins on the venue exactly the same way, so a
    MARKET risk exit sent as-is is refused with -2010 until whichever is resting comes off
    the book first.

    The cancel books whatever had already filled (``_cancel_resting``), and the row is retired
    the way ``sync_resting_tp`` retires a dead session's TP, so the next pass cannot re-place
    it in front of the exit. A refused cancel does NOT hold the exit: the row is retired anyway
    (its link is kept, so ``sync_resting_orders``/the next ``_maintain_live_stop`` tick keeps
    trying the cancel) and the exit is then sized to what the venue reports as free. With the
    maker model off no such pass exists, so there the row stays PENDING and the exit's own retry
    is what tries the cancel again.

    A sibling already REJECTED but still linked (arming trail-after-tp retires the resting
    take-profit that way) locks the coins until its cancel lands, so it is taken off here too.
    Returns how many siblings were found.
    """
    sid = str(exit_order.source_ref).split(":")[1]
    rows = (
        db.query(PendingOrder)
        .filter(
            PendingOrder.id != exit_order.id,
            PendingOrder.side == "SELL",
            PendingOrder.order_type != "MARKET",
            PendingOrder.source_ref.in_([f"pyramid:{sid}:tp", f"pyramid:{sid}:stop"]),
            PendingOrder.exchange_order_id.isnot(None),
            (PendingOrder.status == PENDING)
            | ((PendingOrder.status == REJECTED)
               & (PendingOrder.exchange_status.is_(None)
                  | PendingOrder.exchange_status.notin_(_TERMINAL_EXCHANGE_STATUS))),
        )
        .all()
    )
    for sibling in rows:
        kind = "stop" if str(sibling.source_ref).endswith(":stop") else "tp"
        if not _cancel_resting(db, sibling):
            logger.warning(
                "order %s: resting %s %s could not be cancelled before the exit — "
                "placing the exit against the venue's free balance",
                exit_order.id, kind, sibling.id,
            )
            if not resting_model_active():
                continue
        if sibling.status != PENDING:
            continue  # retired before, or the cancel found it filled (EXECUTED) — leave it so
        sibling.status = REJECTED
        sibling.reviewer = "resting-tp" if kind == "tp" else "resting-stop"
        sibling.reject_reason = f"resting-{kind}: superseded by market exit"
        sibling.decided_at = utcnow()
        audit.log(db, "orders",
                  "tp_retired_for_exit" if kind == "tp" else "stop_retired_for_exit",
                  entity=f"order:{sibling.id}", symbol=sibling.symbol, exit_order=exit_order.id)
    if rows:
        db.flush()
    return len(rows)


def _size_exit_to_venue(db: Session, order: PendingOrder) -> None:
    """Shrink a MARKET SELL exit to the venue's free balance when the book holds more than the
    wallet does. A read failure keeps the booked size (today's behaviour). Free but locked
    elsewhere is raised so the guard retries once the lock clears. Held NOWHERE on the venue
    (a testnet reset ate the coins; live 2026-09-13: 8,022 PUMP the book still carried after the
    real 18,446 were sold) is a book/venue mismatch no order can fix — the position is written
    off with a loud audit row and the order is rejected for good via ``ExitUnsellable``."""
    from app import execution

    got = execution.fetch_asset_balance(order.symbol)
    if got is None:
        return
    free, locked = got
    if free >= order.quantity - 1e-9:
        return
    audit.log(db, "orders", "exit_qty_clamped", entity=f"order:{order.id}", symbol=order.symbol,
              requested=round(order.quantity, 8), venue_free=round(free, 8),
              venue_locked=round(locked, 8))
    if free > 0:
        logger.info("order %s: exit sized to the venue's free %s %s (book %s)",
                    order.id, free, order.symbol, order.quantity)
        order.quantity = free
        return
    if locked > 0:
        raise ValueError(
            f"order {order.id}: no free {order.symbol} to sell — {locked:g} locked in open "
            f"orders (book {order.quantity:g}); retrying"
        )
    pos = db.query(Position).filter(Position.symbol == order.symbol).first()
    audit.log(db, "orders", "phantom_inventory_writeoff", entity=f"order:{order.id}",
              symbol=order.symbol, book_qty=round(order.quantity, 8),
              position_qty=round(pos.quantity, 8) if pos else None,
              position_cost=round(pos.total_cost, 6) if pos else None)
    if pos is not None:
        pos.quantity = 0.0
        pos.total_cost = 0.0
    order.reject_reason = "venue holds none of this asset — phantom inventory written off"
    raise ExitUnsellable(f"order {order.id}: venue holds no {order.symbol} at all (book "
                         f"{order.quantity:g}) — written off, not retried")


def is_entry_wave(order: PendingOrder) -> bool:
    """True for a KSS session's wave 0 — the ENTRY the session is built on.

    Wave 0 is anchored AT the live market, so it is meant to fill now and cannot be a maker
    order: a BUY at the market crosses the ask and the venue rejects the post-only (-2010).
    It therefore TAKES, while waves 1..n (and the pyramid_up defensive rung) sit BELOW the
    market waiting for a dip — those rest, and still earn the maker side.
    """
    ref = str(order.source_ref or "")
    return order.source == "kss" and ref.endswith(":wave:0")


def resting_model_active() -> bool:
    """True when live orders must REST on the exchange instead of waiting for the market.

    Live **and** ``maker_orders`` only. Paper keeps its synchronous simulated fill, and live
    with maker off keeps the legacy "wait until market reaches the limit, then send a
    marketable order" model — so MAKER_ORDERS is the switch between the two live models and
    turning it off is the way back.
    """
    from app import execution

    return bool(execution.live_enabled() and settings.maker_orders)


def _cancel_resting(db: Session, order: PendingOrder) -> bool:
    """Take *order* off the book, booking anything it filled first, then unlink the row.

    False when the venue refused: the link is then KEPT so the next cycle retries. Dropping
    ``exchange_order_id`` after a failed cancel would orphan a live order nothing tracks.

    A cancel races the venue. Whatever filled before it landed is real, and ``reconcile_live_
    orders`` only looks at rows that still carry a link — so the final status is read and the
    delta booked BEFORE unlinking, or that fill would be lost for good (worst case: a session
    closing on a half-filled take-profit keeps a position it no longer holds). If that read
    fails, the link is kept and the next cycle books it.
    """
    from app import execution
    from app.data.providers import live_provider

    pair = live_provider().pair(order.symbol)
    order_id = str(order.exchange_order_id)
    try:
        execution.cancel_live_order(pair, order_id)
    except Exception as exc:
        # "The venue does not hold this order" is not a failure — it is the fill case.
        if not execution.order_is_gone(exc):
            logger.exception(
                "resting: cancel failed for order %s (exch %s)", order.id, order_id
            )
            return False
        logger.info(
            "resting: venue no longer holds order %s (exch %s) — reading its final status",
            order.id, order_id,
        )

    try:
        _book_delta(db, order, execution.fetch_live_order(pair, order_id))
    except Exception:  # cannot see what filled — keep the link and retry next cycle
        logger.exception(
            "resting: final status read failed for order %s (exch %s)", order.id, order_id
        )
        return False

    order.exchange_order_id = None
    order.exchange_status = None
    return True


def _place_resting(db: Session, order: PendingOrder) -> bool:
    """Place one queued order as a resting post-only LIMIT and link it to the row.

    Re-gates exactly like ``_live_execute``: a BUY is new exposure (veto flag, breaker,
    notional cap, cash floor) — with the same ``freeze_blocks`` exemption for a DCA-ladder
    rung of a still-active session; a SELL exit is never gated. Returns True when the order
    now rests on the exchange. Never raises — a placement failure leaves the order queued for
    the next cycle.
    """
    from app import execution
    from app.data.providers import live_provider

    # The pass places its batch one venue call at a time, so the operator can have rejected this
    # row since it was loaded; placing it anyway would leave it live until the next pass.
    db.refresh(order)
    if order.status != PENDING:
        return False

    planned = trimmed = order.quantity
    trim_record: AuditLog | None = None
    if order.side == "BUY":
        if order.auto_veto or freeze_blocks(db, order):
            return False
        notional = order.price * order.quantity
        notional_cap = capital_scale.live_order_notional_cap_usd(db).value
        if notional > notional_cap:
            logger.info(
                "resting: order %s notional %.2f exceeds cap %.2f — not placed",
                order.id, notional, notional_cap,
            )
            return False
        try:
            trim_record = _apply_cash_cap(db, order)  # may shrink the qty to what cash funds
            trimmed = order.quantity
        except InsufficientCashError:
            return False

    try:
        res = execution.place_live_order(
            live_provider().pair(order.symbol), order.side, order.quantity, order.price,
            "LIMIT", maker_orders=True,
            client_order_id=execution.client_order_id(order.id),  # idempotent (1.10)
        )
    except Exception as exc:  # exchange/filter error — stays queued, retried next cycle
        logger.exception("resting: placement failed for order %s", order.id)
        _undo_cash_trim(db, order, planned, trimmed, trim_record)
        _note_placement_failure(order, f"{type(exc).__name__}: {exc}")
        return False

    # Post-only rejected = the market is already at/through the rung, so resting there is
    # impossible right now. Leave it queued; the next cycle retries once the book moves away.
    # Does NOT feed the placement-failure streak: a rung priced at/through the book is
    # post-only-rejected EVERY cycle by design until price moves away — that is a normal market
    # condition, not a persistent problem, and the default alert threshold (3) turned it into
    # Telegram risk spam on every session with a rung sitting near the touch. The streak stays
    # reserved for exchange/filter errors (the branch above) and the synchronous placement call
    # in `_live_execute`, where 3 in a row really does mean something is stuck.
    if res.get("status") == "rejected" or res.get("raw_id") is None:
        _undo_cash_trim(db, order, planned, trimmed, trim_record)
        return False

    order.exchange_order_id = str(res["raw_id"])
    status = str(res.get("status") or "").lower()
    # A venue that already reports terminal (an immediate fill) still needs that fill booked,
    # and reconcile_live_orders skips terminal rows — so leave the status unset for it.
    order.exchange_status = None if status in _TERMINAL_EXCHANGE_STATUS else (status or None)
    audit.log(
        db, "orders", "resting_placed", entity=f"order:{order.id}", symbol=order.symbol,
        side=order.side, qty=round(order.quantity, 8), price=round(order.price, 8),
        exchange_order_id=order.exchange_order_id,
    )
    _note_placement_success(order.id)
    return True


def sync_resting_orders(db: Session) -> dict:
    """Keep the exchange's resting maker orders in step with the local queue (live only).

    The 1.5 model shift: instead of waiting for the market to reach a wave's limit and then
    sending a marketable order, every queued KSS limit is placed on the exchange IN ADVANCE
    and rests there until the venue fills it — ``reconcile_live_orders`` (1.4) books the fill
    and advances the ladder. Each cycle:

      * **cancel** a resting order whose row was rejected, or one that outlived
        ``order_fill_timeout_sec`` (0 = wait forever, the DCA default);
      * **place** every queued KSS limit that is not on the exchange yet.

    A *replace* is therefore a cancel now and a place on the next pass: the local row is the
    record of what was placed, so changing its price/qty is what drives a re-place.

    Only ``source='kss'`` limits rest — manual orders keep human approval, and risk exits
    (SL/trailing/deadline/OPUS-close) are MARKET by design and must never rest. No-op unless
    ``resting_model_active()``. Returns counts for the cycle summary.
    """
    out = {"placed": 0, "cancelled": 0}
    if not resting_model_active():
        return out

    # Release a DEAD link first. An order cancelled outside the app — an operator in the
    # exchange UI, an exchange-side expiry, a cancel-all — leaves the row PENDING with a
    # terminal exchange_status, and every query below (and reconcile, and auto-fill) then
    # excludes it: never re-placed, never cancelled, never reconciled. The session's ladder
    # just silently died while its deploy headroom stayed reserved. Anything it did fill has
    # already been booked by reconcile (which is what set the terminal status), so dropping
    # the link here loses nothing and lets the rung be placed again.
    for order in (
        db.query(PendingOrder)
        .filter(
            PendingOrder.status == PENDING,
            PendingOrder.source == "kss",          # only rows this model placed
            PendingOrder.order_type == "LIMIT",    # a MARKET risk exit is never "resting"
            PendingOrder.exchange_order_id.isnot(None),
            PendingOrder.exchange_status.in_(_TERMINAL_EXCHANGE_STATUS),
        )
        .all()
    ):
        # ASK THE VENUE FIRST. A terminal status is not proof the fill was booked: _live_execute
        # stamps the raw placement status and books nothing when the venue reports no usable
        # price, which leaves PENDING + link + terminal with a REAL fill unrecorded. Releasing
        # that link would discard the fill AND strip the "already resting" guard, so the rung
        # gets bought a second time. Booking first makes both impossible; a fully filled row
        # becomes EXECUTED and drops out of this loop on its own.
        from app import execution
        from app.data.providers import live_provider

        try:
            _book_delta(db, order, execution.fetch_live_order(
                live_provider().pair(order.symbol), str(order.exchange_order_id)))
        except Exception:  # cannot confirm — keep the link and retry next cycle
            logger.exception("resting: could not confirm dead link on order %s", order.id)
            continue
        if order.status != PENDING:
            continue  # it had filled after all; _book_delta marked it EXECUTED
        logger.info("resting: releasing dead exchange link on order %s (%s)",
                    order.id, order.exchange_status)
        audit.log(db, "orders", "resting_link_released", entity=f"order:{order.id}",
                  symbol=order.symbol, exchange_order_id=order.exchange_order_id,
                  exchange_status=order.exchange_status)
        order.exchange_order_id = None
        order.exchange_status = None
    db.commit()  # settle the releases before the loops below query these rows

    linked = (
        db.query(PendingOrder)
        .filter(
            PendingOrder.exchange_order_id.isnot(None),
            (PendingOrder.exchange_status.is_(None))
            | (PendingOrder.exchange_status.notin_(_TERMINAL_EXCHANGE_STATUS)),
        )
        .all()
    )
    timeout = settings.order_fill_timeout_sec
    now = utcnow()
    for order in linked:
        # Only rows this model owns: an order the operator rejected, or a rung that waited
        # past the timeout. APPROVED/EXECUTED rows belong to the synchronous path — a
        # partially filled one of those must keep resting for reconcile to finish it.
        if order.status == REJECTED:
            if _cancel_resting(db, order):
                out["cancelled"] += 1
        elif order.status == PENDING and timeout > 0 and order.created_at is not None:
            if (now - order.created_at).total_seconds() > timeout and _cancel_resting(db, order):
                out["cancelled"] += 1
                # The cancel may have booked a fill that was already sitting at the venue,
                # which marks the row EXECUTED — a rung that FILLED must never be recorded
                # as a timed-out rejection.
                if order.status != PENDING:
                    continue
                order.status = REJECTED
                order.reviewer = "resting-timeout"
                order.decided_at = now
                audit.log(db, "orders", "resting_timeout", entity=f"order:{order.id}",
                          symbol=order.symbol, timeout_sec=timeout)

    # Resting a rung in advance IS the auto-fill of this model, so a BUY follows the same
    # switch: with auto_trade off the operator approves by hand (the synchronous path).
    # Cancellation above is not gated — a rejected or timed-out order must always come off
    # the book.
    #
    # A SELL IS NOT GATED EITHER. This query had no side filter, so pausing new buying also
    # stopped a cancelled take-profit from ever going back on the book: the cancel path above
    # is ungated, the replacement was not, and the exit simply vanished from the venue until
    # auto-trade returned. That is 25 of the 30 exits this book has ever made, and CLAUDE.md
    # is unambiguous — exits are never gated. (Protective MARKET exits were never affected:
    # the ~90s guard force-fills them through `approve_order`, which has no such gate.) The
    # switch keeps meaning what it says: no NEW risk. Realising risk already taken is not new.
    due = (
        db.query(PendingOrder)
        .filter(
            PendingOrder.status == PENDING,
            PendingOrder.source == "kss",
            PendingOrder.order_type == "LIMIT",
            PendingOrder.price > 0,
            PendingOrder.exchange_order_id.is_(None),
        )
        .all()
    )
    if not settings.auto_trade:
        due = [o for o in due if o.side == "SELL"]
    # Same guard as the auto-fill path: a rung freed by the dead-link reaper must not be
    # re-rested on the venue for a session that has ended.
    due = [o for o in due if session_still_going(db, o.source_ref)]
    for order in due:
        # Wave 0 is the entry and takes (is_entry_wave) — the synchronous path owns it.
        # Resting it as well would put two live orders behind one row, and as a post-only
        # BUY at the market it would only be rejected anyway.
        if is_entry_wave(order):
            continue
        if _place_resting(db, order):
            out["placed"] += 1

    db.commit()
    return out


# --- paper execution ----------------------------------------------------


def _paper_execute(db: Session, order: PendingOrder, *, fill_price: float | None = None) -> Fill:
    """Simulate a fill with slippage + taker fee and update the position.

    A LIMIT order fills at the **marketable** price a real exchange would give — never worse
    than the live market: a BUY at ``min(limit, market)`` (so a DCA rung the market has gapped
    BELOW is bought at the current market, not at the now-too-high limit = no overpay), a SELL
    at ``max(limit, market)``. A MARKET order fills at the live price. Offline (no market
    price) falls back to the limit, preserving legacy/offline-test behaviour.

    ``fill_price`` (touch model, see ``auto_fill_due_orders``): a resting LIMIT the venue would
    have filled at exactly this price — no slippage (a maker never crosses the spread) and the
    maker fee."""
    if fill_price is not None and fill_price > 0:
        ref_price = effective = fill_price
        fee_pct = settings.maker_fee_pct
    else:
        mkt = get_current_prices([order.symbol]).get(order.symbol) or 0.0
        if order.price > 0:  # LIMIT — marketable fill, never worse than market
            if mkt > 0:
                ref_price = min(order.price, mkt) if order.side == "BUY" else max(order.price, mkt)
            else:
                ref_price = order.price  # offline fallback = the limit
        else:  # MARKET
            ref_price = mkt
        if ref_price <= 0:
            raise ValueError(f"No price available to execute {order.symbol}")
        slip = settings.slippage_pct / 100.0
        effective = ref_price * (1 + slip) if order.side == "BUY" else ref_price * (1 - slip)
        fee_pct = settings.taker_fee_pct
    notional = effective * order.quantity
    fee = notional * fee_pct / 100.0
    slippage_cost = abs(effective - ref_price) * order.quantity

    realized = _update_position(db, order.symbol, order.side, order.quantity, effective, fee)

    fill = Fill(
        pending_order_id=order.id,
        symbol=order.symbol,
        side=order.side,
        quantity=order.quantity,
        price=effective,
        fee=fee,
        slippage=slippage_cost,
        realized_pnl=realized,
        source_ref=order.source_ref,
        strategy_name=order.strategy_name,
    )
    db.add(fill)
    db.flush()
    return fill


def _update_position(
    db: Session, symbol: str, side: str, qty: float, price: float, fee: float
) -> float:
    """Apply a fill to the position. Returns realized P&L (non-zero only on SELL)."""
    pos = db.query(Position).filter(Position.symbol == symbol).one_or_none()
    if pos is None:
        pos = Position(symbol=symbol, quantity=0.0, avg_entry_price=0.0, total_cost=0.0)
        db.add(pos)
        db.flush()

    realized = 0.0
    if side == "BUY":
        new_qty = pos.quantity + qty
        pos.total_cost += qty * price + fee
        pos.quantity = new_qty
        pos.avg_entry_price = pos.total_cost / new_qty if new_qty > 0 else 0.0
    else:  # SELL — never sell more than is held; an empty position books NO proceeds
        # (a stale/duplicate exit hitting a flat position must not invent phantom profit).
        sell_qty = min(qty, max(pos.quantity, 0.0))
        if sell_qty > 0:
            cost_basis = pos.avg_entry_price * sell_qty
            proceeds = price * sell_qty - fee
            realized = proceeds - cost_basis
            pos.realized_pnl += realized
            pos.quantity = max(0.0, pos.quantity - sell_qty)
            pos.total_cost = max(0.0, pos.total_cost - cost_basis)
            if pos.quantity <= sell_qty * 1e-9:
                # Float residue of a full close (104.6 - 104.60000000000001 = 1e-14): flat is flat.
                # Would otherwise linger as a phantom "open" row with qty ~0.
                pos.quantity = 0.0
                pos.total_cost = 0.0
                pos.avg_entry_price = 0.0
    pos.updated_at = utcnow()
    db.flush()
    return realized


def _get_pending(db: Session, order_id: int) -> PendingOrder:
    order = db.get(PendingOrder, order_id)
    if order is None:
        raise ValueError(f"Order {order_id} not found")
    if order in db.dirty:
        db.flush()  # autoflush is off, and the refresh below would drop the caller's edits
    db.refresh(order)  # never decide on the identity map's copy — another session may have acted
    if order.status not in _ACTIONABLE:
        raise ValueError(f"Order {order_id} is not actionable (status={order.status})")
    return order
