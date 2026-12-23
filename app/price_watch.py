"""
Dead price-feed watch: tells the operator when an open position cannot be priced.

Every exit rule needs a price. With the feed down the 90s guard skips each session it cannot
price, yet still completes and stamps itself healthy, so nothing used to say that stop-losses
were not being checked.

Split in two so that alerting can never slow an exit:

- ``observe`` is called by the guard each tick. Memory only: no network, no DB, no lock.
- ``tick`` runs on its own scheduler loop (outside ``_work_lock``, own session). It adds the held
  positions no ACTIVE session owns (orphans, OPUS), writes the audit row and makes the blocking
  notify call. It never fetches a price.

Observability only: nothing here places, cancels, blocks or delays an order.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app import audit, market, notify
from app.config import settings
from app.models import Position
from app.portfolio import DUST_USD

logger = logging.getLogger(__name__)

# Consecutive guard ticks without a price before a symbol is alerted (one failed poll is noise).
MISSES_BEFORE_ALERT = 3
# Per symbol: how long before a still-running outage is repeated, or a flapping one re-alerted.
ALERT_COOLDOWN_SEC = 3600.0


@dataclass(frozen=True)
class _Observation:
    """What the last guard tick saw. Replaced whole, so readers on other threads need no lock."""

    at: float
    held: frozenset[str]
    misses: dict[str, int] = field(default_factory=dict)  # symbol -> consecutive unpriced ticks


_last: _Observation | None = None
# The same for the held positions outside those sessions; written by ``tick``.
_others: _Observation | None = None

# Alert state, touched only by ``tick``.
_announced: set[str] = set()  # alerted and not back yet
_recovered: set[str] = set()  # back, waiting for the rest of the same outage
_lost: set[str] = set()  # unpriced (not merely halted) at the last tick
_watched_since: dict[str, float] = {}  # positions outside sessions: when first seen
_last_alert: dict[str, float] = {}
_down_unsent = False  # the current outage's alert has not been delivered yet: retry each tick
_up_unsent = False  # same for the recovery message


def reset() -> None:
    """Forget everything (used in tests)."""
    global _last, _others, _down_unsent, _up_unsent
    _last = _others = None
    _down_unsent = _up_unsent = False
    _announced.clear()
    _recovered.clear()
    _lost.clear()
    _watched_since.clear()
    _last_alert.clear()


def observe(held: set[str], prices: dict[str, float]) -> None:
    """Record one guard tick: the symbols holding inventory and the prices it got for them."""
    global _last
    before = _last.misses if _last else {}
    _last = _Observation(
        at=time.monotonic(),
        held=frozenset(held),
        misses={s: before.get(s, 0) + 1 for s in held if not prices.get(s)},
    )


def _current() -> _Observation | None:
    """The last observation, or None when the guard has not run recently: an old one says
    nothing about the feed now (same bound as /health's ``guard_stalled``)."""
    obs = _last
    max_age = max(10 * settings.kss_exit_check_sec, 600)
    return obs if obs is not None and time.monotonic() - obs.at <= max_age else None


def _merged(obs: _Observation) -> _Observation:
    """Session-owned and other held positions as one. The guard's word wins for a coin in both."""
    others = _others
    if others is None:
        return obs
    return _Observation(at=obs.at, held=obs.held | others.held,
                        misses={**{s: n for s, n in others.misses.items() if s not in obs.held},
                                **obs.misses})


def _observe_others(db: Session, guard: _Observation) -> None:
    """Which held positions no ACTIVE session owns have gone without a price.

    From memory only, by the age of the last price anybody got: the circuit breaker and the orphan
    sweep price every position once per cycle. Fetching here would queue on the provider's lock
    ahead of the guard's own fetch, i.e. slow an exit, and most of all during an outage."""
    global _others
    try:
        # Cost basis against the dust line: there is no price to value an unpriced coin with.
        held = {s for (s,) in db.query(Position.symbol).filter(
            Position.quantity > 0, Position.total_cost >= DUST_USD)} - guard.held
    except Exception:
        logger.exception("price watch: could not read the positions outside sessions")
        db.rollback()
        return
    now = time.monotonic()
    for s in _watched_since.keys() - held:
        del _watched_since[s]
    # Two missed cycles (plus the time a cycle takes): one is noise.
    limit = 2 * settings.scan_interval_min * 60 + 300
    misses: dict[str, int] = {}
    for s in held:
        since = now - _watched_since.setdefault(s, now)
        age = market.known_price_age(s)
        if s in _lost:  # back only with a price newer than the alert
            missing = age is None or age >= now - _last_alert.get(s, now)
        else:  # never priced (a fresh boot): counted from when it was first seen
            missing = (since if age is None else age) > limit
        if missing:
            misses[s] = MISSES_BEFORE_ALERT
    _others = _Observation(at=guard.at, held=frozenset(held), misses=misses)


def snapshot() -> dict:
    """Feed state for /health and the header badge. Memory only, so it is safe on the event loop.
    Every value is None when unknown (the guard has not run)."""
    obs = _current()
    if obs is None:
        return {"price_feed_ok": None, "unpriced_positions": None, "oldest_price_sec": None,
                "price_feed_down": None}
    # Not one session-owned position could be priced: the feed itself, not a single coin. The
    # others are noticed later (see _observe_others), so they only decide when alone.
    by_guard = obs if obs.held else _merged(obs)
    down = bool(by_guard.held) and len(by_guard.misses) == len(by_guard.held)
    ages = [a for a in [market.price_age(s) for s in obs.held]
            + [market.known_price_age(s) for s in _merged(obs).held - obs.held] if a is not None]
    obs = _merged(obs)
    return {
        "price_feed_ok": not obs.misses,
        "unpriced_positions": len(obs.misses),
        "oldest_price_sec": round(max(ages), 1) if ages else None,
        "price_feed_down": down,
    }


def tick(db: Session) -> None:
    """Alert on held symbols that stayed unpriced (or whose market is halted, which leaves a
    frozen but fresh-looking price), and send one message when all of them are back. A message
    that did not go out is tried again on the next tick; its audit row is written once."""
    global _down_unsent, _up_unsent
    guard = _current()
    if guard is None:
        return
    _observe_others(db, guard)
    obs = _merged(guard)
    unpriced = {s for s, n in obs.misses.items() if n >= MISSES_BEFORE_ALERT}
    halted = market.known_non_trading_bases() & obs.held
    bad = unpriced | halted
    _lost.clear()
    _lost.update(unpriced)

    _announced.intersection_update(obs.held)  # a closed position needs no recovery message
    back = {s for s in _announced if s not in bad and s not in obs.misses}
    _announced.difference_update(back)
    _recovered.update(back)
    _recovered.difference_update(bad)

    now = time.monotonic()
    _down_unsent = _down_unsent and bool(bad)
    _up_unsent = _up_unsent and bool(_recovered)
    due = any(now - _last_alert.get(s, float("-inf")) >= ALERT_COOLDOWN_SEC for s in bad)
    if due or _down_unsent:
        no_session = bad - guard.held
        if due:
            _last_alert.update(dict.fromkeys(bad, now))
            _record(db, "price_feed_down", unpriced=sorted(unpriced), halted=sorted(halted),
                    held=len(obs.held), **({"no_session": sorted(no_session)} if no_session else {}))
        _announced.update(bad)
        _down_unsent = not _deliver(_alert_text(obs, unpriced, halted, no_session))
    elif _recovered and not _announced:
        names = sorted(_recovered)
        if not _up_unsent:
            _record(db, "price_feed_recovered", symbols=names)
        _up_unsent = not _deliver(
            f"✅ Đã có giá trở lại: {', '.join(names)}. Cắt lỗ / chốt lời hoạt động bình thường.")
        if not _up_unsent:
            _recovered.clear()


def _alert_text(obs: _Observation, unpriced: set[str], halted: set[str],
                no_session: set[str]) -> str:
    lines = []
    if unpriced:
        scope = ("MẤT GIÁ TOÀN BỘ" if unpriced == obs.held
                 else f"MẤT GIÁ {len(unpriced)}/{len(obs.held)} vị thế")
        lines.append(f"📡 {scope}: {', '.join(sorted(unpriced))}. "
                     "Cắt lỗ / chốt lời của các coin này KHÔNG được kiểm tra cho tới khi có giá lại.")
    if halted:
        lines.append(f"⛔ Sàn đang NGỪNG giao dịch: {', '.join(sorted(halted))}. "
                     "Giá đang đông cứng, không phản ánh thị trường.")
    if no_session:
        owned = (unpriced | halted) - no_session
        if owned:
            lines.append(f"Thuộc phiên KSS: {', '.join(sorted(owned))}.")
        lines.append("Không thuộc phiên KSS nào (vị thế lẻ / OPUS): "
                     f"{', '.join(sorted(no_session))}.")
    return "\n".join(lines)


def _record(db: Session, action: str, **detail) -> None:
    """Audit row, best-effort: a DB error must not swallow the alert that follows."""
    logger.warning("%s: %s", action, detail)
    try:
        audit.log(db, "price-watch", action, **detail)
        db.commit()
    except Exception:
        logger.exception("price watch: audit failed")
        db.rollback()


def _deliver(text: str) -> bool:
    """Telegram + Discord. False when no channel took it (``notify`` reports that, or raises)."""
    try:
        return notify.event("risk", text) is not False
    except Exception:
        logger.exception("price watch: notify failed")
        return False
