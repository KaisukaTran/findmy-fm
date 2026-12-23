"""
Dead price-feed watch: tells the operator when an open position cannot be priced.

Every exit rule needs a price. With the feed down the 90s guard skips each session it cannot
price, yet still completes and stamps itself healthy, so nothing used to say that stop-losses
were not being checked.

Split in two so that alerting can never slow an exit:

- ``observe`` is called by the guard each tick. Memory only: no network, no DB, no lock.
- ``tick`` runs on its own scheduler loop (outside ``_work_lock``, own session). It writes the
  audit row and makes the blocking notify call.

Observability only: nothing here places, cancels, blocks or delays an order.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app import audit, market, notify
from app.config import settings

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

# Alert state, touched only by ``tick``.
_announced: set[str] = set()  # alerted and not back yet
_recovered: set[str] = set()  # back, waiting for the rest of the same outage
_last_alert: dict[str, float] = {}


def reset() -> None:
    """Forget everything (used in tests)."""
    global _last
    _last = None
    _announced.clear()
    _recovered.clear()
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


def snapshot() -> dict:
    """Feed state for /health and the header badge. Memory only, so it is safe on the event loop.
    Every value is None when unknown (the guard has not run)."""
    obs = _current()
    if obs is None:
        return {"price_feed_ok": None, "unpriced_positions": None, "oldest_price_sec": None,
                "price_feed_down": None}
    ages = [a for a in map(market.price_age, obs.held) if a is not None]
    return {
        "price_feed_ok": not obs.misses,
        "unpriced_positions": len(obs.misses),
        "oldest_price_sec": round(max(ages), 1) if ages else None,
        # Not one held position could be priced: the feed itself, not a single coin.
        "price_feed_down": bool(obs.held) and len(obs.misses) == len(obs.held),
    }


def tick(db: Session) -> None:
    """Alert on held symbols that stayed unpriced (or whose market is halted, which leaves a
    frozen but fresh-looking price), and send one message when all of them are back."""
    obs = _current()
    if obs is None:
        return
    unpriced = {s for s, n in obs.misses.items() if n >= MISSES_BEFORE_ALERT}
    halted = market.known_non_trading_bases() & obs.held
    bad = unpriced | halted

    _announced.intersection_update(obs.held)  # a closed position needs no recovery message
    back = {s for s in _announced if s not in bad and s not in obs.misses}
    _announced.difference_update(back)
    _recovered.update(back)
    _recovered.difference_update(bad)

    now = time.monotonic()
    if any(now - _last_alert.get(s, float("-inf")) >= ALERT_COOLDOWN_SEC for s in bad):
        _last_alert.update(dict.fromkeys(bad, now))
        _announced.update(bad)
        _report(db, "price_feed_down", _alert_text(obs, unpriced, halted),
                unpriced=sorted(unpriced), halted=sorted(halted), held=len(obs.held))
    elif _recovered and not _announced:
        names = sorted(_recovered)
        _recovered.clear()
        _report(db, "price_feed_recovered",
                f"✅ Đã có giá trở lại: {', '.join(names)}. Cắt lỗ / chốt lời hoạt động bình thường.",
                symbols=names)


def _alert_text(obs: _Observation, unpriced: set[str], halted: set[str]) -> str:
    lines = []
    if unpriced:
        scope = ("MẤT GIÁ TOÀN BỘ" if unpriced == obs.held
                 else f"MẤT GIÁ {len(unpriced)}/{len(obs.held)} vị thế")
        lines.append(f"📡 {scope}: {', '.join(sorted(unpriced))}. "
                     "Cắt lỗ / chốt lời của các coin này KHÔNG được kiểm tra cho tới khi có giá lại.")
    if halted:
        lines.append(f"⛔ Sàn đang NGỪNG giao dịch: {', '.join(sorted(halted))}. "
                     "Giá đang đông cứng, không phản ánh thị trường.")
    return "\n".join(lines)


def _report(db: Session, action: str, text: str, **detail) -> None:
    """Audit row + operator alert. Each is best-effort: a DB error must not swallow the alert."""
    logger.warning("%s: %s", action, detail)
    try:
        audit.log(db, "price-watch", action, **detail)
        db.commit()
    except Exception:
        logger.exception("price watch: audit failed")
        db.rollback()
    try:
        notify.event("risk", text)  # Telegram + Discord fan-out
    except Exception:
        logger.exception("price watch: notify failed")
