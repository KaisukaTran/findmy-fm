"""
Audit log → meaningful, categorised feed for the dashboard "Nhật ký" tab.

Turns raw (actor, action, entity, detail) rows into a human-readable Vietnamese message
with a category (trade/risk/opus/system), severity, and icon. The write side
(`app.audit.log`) is untouched; this is purely a read/render layer.
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app import timefmt
from app.models import AuditLog

# Categories (used as CSS classes cat-<x> + the filter buttons).
TRADE, RISK, OPUS, SYSTEM = "trade", "risk", "opus", "system"


def _detail(row: AuditLog) -> dict:
    if not row.detail:
        return {}
    try:
        d = json.loads(row.detail)
        return d if isinstance(d, dict) else {"value": d}
    except (ValueError, TypeError):
        return {}


def _symbol(row: AuditLog, d: dict) -> str | None:
    sym = d.get("symbol")
    if sym:
        return str(sym)
    ent = row.entity or ""
    # bare-symbol entities (scanner skips log entity=symbol); skip "kss:14"/"order:7" forms.
    if ent and ":" not in ent and ent.isupper():
        return ent
    return None


def _money(v) -> str:
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def render(row: AuditLog) -> dict:
    """Enrich one AuditLog row → {category, severity, icon, message, symbol, ...}."""
    a, act = row.actor, row.action
    d = _detail(row)
    sym = _symbol(row, d)
    s = sym or ""

    cat, sev, icon, msg = SYSTEM, "info", "•", f"{a} · {act}"

    if act == "session_open":
        cat, sev, icon = TRADE, "good", "🟢"
        msg = f"Mở session KSS {s} ({d.get('mode', 'auto')})"
    elif act == "tp_queued":
        cat, sev, icon = TRADE, "good", "💰"
        msg = f"Chốt lời {s} @ {_money(d.get('price'))} — đưa lệnh bán vào hàng chờ"
    elif act == "stop_queued":
        kind = d.get("kind", "")
        cat, sev, icon = RISK, "danger", "🛑"
        label = "Cắt lỗ" if kind == "stop_loss" else ("Trailing-stop" if kind == "trailing_stop" else "Stop")
        msg = f"{label} {s} @ {_money(d.get('price'))}"
    elif act == "tp_deferred":
        cat, sev, icon = RISK, "warn", "⏸️"
        msg = f"Hoãn chốt lời {s} @ {_money(d.get('price'))} — dưới giá vốn tổng + phí (K-2)"
    elif act == "trailing_deferred":
        cat, sev, icon = RISK, "warn", "⏸️"
        msg = f"Hoãn trailing {s} @ {_money(d.get('price'))} — chỉ chốt khi có lãi (K-trail)"
    elif act == "orphan_tp":
        cat, sev, icon = TRADE, "good", "💰"
        msg = f"Chốt lời vị thế lẻ {s} (+{d.get('upnl_pct', 0)}%) — không còn session quản"
    elif act == "orphan_sl":
        cat, sev, icon = RISK, "danger", "🛑"
        msg = f"Cắt lỗ vị thế lẻ {s} ({d.get('upnl_pct', 0)}%)"
    elif act == "auto_approve":
        cat, sev, icon = TRADE, "good", "✅"
        msg = f"Tự duyệt lệnh {row.entity or ''}"
    # --- OPUS lifecycle ---
    elif a == "opus" and act == "decide":
        cat, sev, icon = OPUS, "info", "🧠"
        msg = (f"OPUS ra quyết định: {d.get('intents', 0)} ý định"
               f" · cost ${_money(d.get('billed_cost'))}"
               + (" · SHADOW" if d.get("shadow") else ""))
    elif a == "grok" and act == "decide":
        cat, sev, icon = OPUS, "info", "🛰️"
        msg = f"GROK ra quyết định: {d.get('intents', 0)} ý định · cost ${_money(d.get('billed_cost'))}"
    elif a == "grok" and act.startswith("decide_"):
        cat, sev, icon = OPUS, "warn", "⚠️"
        msg = f"GROK lỗi khi quyết định ({act})"
    # --- Grok scanner gate (AI xAI thẩm định rủi ro, soát ứng viên đã qua mọi cổng lọc) ---
    elif a == "grok" and act == "scanner_veto":
        cat, sev, icon = RISK, "warn", "⛔"
        msg = f"Grok (AI thẩm định rủi ro, xAI) PHỦ QUYẾT mở {s}: {d.get('reason', '')}"
    elif a == "grok" and act == "scanner_review":
        cat, sev, icon = OPUS, "info", "🛰️"
        msg = (f"Grok soát {d.get('reviewed', 0)} ứng viên scanner (đã qua mọi cổng lọc) — "
               f"phủ quyết {d.get('vetoed', 0)}")
    elif a == "grok" and act in ("scanner_error", "scanner_parse_error"):
        cat, sev, icon = OPUS, "warn", "⚠️"
        msg = f"Grok lỗi khi thẩm định scanner ({d.get('error', act)}) — bỏ qua, vẫn cho lệnh qua (fail-open)"
    elif a == "consensus" and act == "merge":
        cat, sev, icon = OPUS, "info", "🤝"
        msg = (f"Đồng thuận OPUS+GROK: mở {d.get('agreed_open', 0)}/"
               f"{max(d.get('opus_open', 0), d.get('grok_open', 0))} (cả hai đồng ý) · "
               f"đóng {d.get('closes', 0)}")
    elif a == "opus" and act == "open":
        cat, sev, icon = TRADE, "good", "🤖"
        msg = f"OPUS mở {s} ${_money(d.get('notional'))} @ {_money(d.get('price'))}"
    elif a == "opus" and act == "close":
        r = d.get("realized", 0) or 0
        cat, sev, icon = OPUS, ("good" if r >= 0 else "danger"), "🤖"
        msg = f"OPUS đóng {s} — đã chốt ${_money(r)}"
    elif a == "opus" and act == "ride":
        cat, sev, icon = OPUS, "good", "🏄"
        msg = f"OPUS giữ ride {s} (thắng sau 3h, uPnL ${_money(d.get('upnl'))})"
    elif a == "opus" and act in ("rescue", "kss_rescue"):
        cat, sev, icon = RISK, "warn", "🆘"
        msg = f"OPUS chuyển {s} sang KSS (rescue — lỗ sau 3h)"
    elif a == "opus" and act == "ride_stop":
        cat, sev, icon = RISK, "danger", "🛑"
        msg = f"OPUS hard-stop ride {s} @ {_money(d.get('price'))}"
    elif a == "opus" and act == "shadow_intent":
        cat, sev, icon = OPUS, "info", "👤"
        msg = f"OPUS (shadow) đề xuất {d.get('intent_action', '')} {s} — không thực thi"
    elif a == "opus" and act.startswith("decide_"):
        cat, sev, icon = OPUS, "warn", "⚠️"
        msg = f"OPUS lỗi khi quyết định ({act})"
    # --- circuit breaker ---
    elif a == "circuit" and act in ("freeze", "freeze_again"):
        cat, sev, icon = RISK, "danger", "🚨"
        # app.circuit nests the payload: {"detail": {"reasons": [...], <metrics>}}.
        inner = d["detail"] if isinstance(d.get("detail"), dict) else d
        msg = f"Circuit-breaker ĐÓNG BĂNG auto: {', '.join(inner.get('reasons') or []) or 'ngưỡng rủi ro'}"
        if inner.get("by"):
            msg = f"Circuit-breaker được ĐÓNG BĂNG thủ công ({inner['by']})"
    elif a == "circuit" and act == "rearm":
        cat, sev, icon = RISK, "good", "🔓"
        msg = "Circuit-breaker tự gỡ băng (hết cooldown)"
    elif a == "circuit" and act == "reset":
        cat, sev, icon = RISK, "good", "🔓"
        msg = "Circuit-breaker được gỡ băng thủ công" + (f" ({d['by']})" if d.get("by") else "")
    elif act == "setting_changed":
        cat, sev, icon = SYSTEM, "info", "⚙️"
        change = " (giá trị ẩn)" if d.get("redacted") else f": {d.get('old')} → {d.get('new')}"
        msg = f"Đổi cài đặt {row.entity or '?'}{change} ({a})"
    # --- system / noise ---
    elif act in ("skipped_cooldown", "skipped_concentration", "skipped_opus_owned", "skipped_cap",
                 "skipped_entry_timing", "skipped_rel_strength", "skipped_mae_quartile"):
        reasons = {"skipped_cooldown": "đang cooldown sau stop-loss",
                   "skipped_concentration": "đã đủ session/coin",
                   "skipped_opus_owned": "OPUS đang giữ coin này",
                   "skipped_cap": d.get("reason", "vượt trần vốn"),
                   "skipped_entry_timing": d.get("reason", "thời điểm vào lệnh xấu"),
                   "skipped_rel_strength": d.get("reason", "yếu hơn BTC"),
                   "skipped_mae_quartile": "drawdown lịch sử thuộc quartile sâu nhất"}
        cat, sev, icon = SYSTEM, "info", "⏭️"
        msg = f"Bỏ qua {s}: {reasons.get(act, '')}"
    elif act == "cycle":
        cat, sev, icon = SYSTEM, "info", "⚙️"
        msg = (f"Chu kỳ quét: {d.get('candidates', 0)} ứng viên · "
               f"{d.get('auto_approved', 0)} tự duyệt · {d.get('auto_filled', 0)} khớp"
               + (" · FROZEN" if d.get("frozen") else ""))
    elif act == "universe_degraded":
        cat, sev, icon = SYSTEM, "warn", "📡"
        src = d.get("source")
        msg = (f"Nguồn dữ liệu lỗi tạm thời — dùng lại danh sách {d.get('reused', 0)} mã đã cache"
               if src == "cache"
               else "Nguồn dữ liệu lỗi — chỉ quét được watchlist (BTC/ETH/SOL) lượt này")
    elif act in ("scan_start", "candidate"):
        cat, sev, icon = SYSTEM, "info", "🔎"
        msg = (f"Quét {s} → {d.get('decision', '')}" if act == "candidate"
               else f"Bắt đầu quét ({d.get('universe', '')} coin)")

    return {
        "id": row.id,
        "time": timefmt.local_hms(row.created_at),
        "full_time": timefmt.local_dt(row.created_at),
        "category": cat,
        "severity": sev,
        "icon": icon,
        "message": msg,
        "symbol": sym or "",
        "actor": a,
        "action": act,
        "detail": row.detail or "",
    }


def audit_view(db: Session, limit: int = 300) -> list[dict]:
    """Most-recent enriched audit rows (newest first)."""
    rows = db.query(AuditLog).order_by(AuditLog.id.desc()).limit(limit).all()
    return [render(r) for r in rows]


# High-volume SYSTEM actions (scan cycles / skips). Dropped in SQL when a meaningful
# category is requested so 20 trade/risk/opus rows are never buried under scan noise.
_NOISE_ACTIONS = {
    "skipped_cooldown", "skipped_concentration", "skipped_opus_owned", "skipped_cap",
    "cycle", "scan_cycle", "candidate", "scan_start", "universe_degraded",
}

# Filter key -> Vietnamese label (drives the buttons + the empty-state text).
CATEGORY_LABELS = {
    "important": "Quan trọng", "trade": "Giao dịch", "risk": "Rủi ro",
    "opus": "OPUS", "system": "Hệ thống", "all": "Tất cả",
}


def recent_by_category(
    db: Session, category: str = "important", limit: int = 20, offset: int = 0,
    scan_cap: int = 6000,
) -> tuple[list[dict], bool]:
    """One page (`offset`..`offset+limit`) of most-recent audit rows whose DERIVED category
    matches `category`. Returns ``(rows, has_next)``.

    `important` = everything except system noise; `all` = no filter. For the meaningful
    categories the bulk system actions are dropped in SQL first (cheap), then the exact
    category is confirmed via render() — the single source of truth for categorisation.
    `scan_cap` bounds the rows examined so deep pages of a sparse category stay cheap.
    """
    q = db.query(AuditLog).order_by(AuditLog.id.desc())
    if category in ("trade", "risk", "opus", "important"):
        q = q.filter(AuditLog.action.notin_(_NOISE_ACTIONS))
    need = offset + limit + 1  # +1 sentinel so we can tell whether a next page exists
    out: list[dict] = []
    for row in q.limit(scan_cap):
        r = render(row)
        if (
            category == "all"
            or (category == "important" and r["category"] != "system")
            or r["category"] == category
        ):
            out.append(r)
            if len(out) >= need:
                break
    return out[offset: offset + limit], len(out) > offset + limit
