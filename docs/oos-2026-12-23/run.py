"""Runner for docs/oos-2026-12-23: replays the KSS paper book on S3 bars, one process, resumable.

Every setting taken from the book is a named constant below; change it and rerun when the live
runtime values are confirmed. Nothing in app/ or the engine is edited: the point-in-time universe
goes in through `listing_ts`, D3 through docs/deep-ladder-tail-2026-10-11/deep_engine.py, and the
circuit breaker through the once-per-bar equity call (see `Breaker`).

    python docs/oos-2026-12-23/run.py --db /tmp/oos/market.db --work /tmp/oos --plan oos,q3,years,full
"""
from __future__ import annotations

import argparse
import gc
import json
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "docs/deep-ladder-tail-2026-10-11")]

import deep_engine  # noqa: E402

import scripts.capital_portfolio_study as cps  # noqa: E402
from app import costengine  # noqa: E402
from scripts.capital_hourly_grid import listing_ts_from_1d  # noqa: E402

# ----------------------------------------------------------------- the book's settings
CAPITAL = 7000.0
STEP_PCT, RUNGS = 7.0, 10
TP_PCT, TP_STEP_PCT = 5.0, 0.5
SL_PCT = 0.0
WAVE0_PCT, WAVE0_CAP, WAVE0_FLOOR = 0.4, 40.0, 10.0
DEEP_LOCK_RUNGS = 4
MAX_SESSIONS = 150
EQUITY_BACKUP_PCT = 10.0
CASH_FLOOR_PCT = 0.0
MIN_LISTING_AGE_DAYS = 24
NEW_COVERAGE_PCT, NEW_DEADLINE_DAYS = 30.0, 180.0
OLD_COVERAGE_PCT, OLD_DEADLINE_DAYS = 1.0, 60.0
# ----------------------------------------------------------------- assumptions about entries
TOP_N = 100                 # scan_max_symbols
MIN_QUOTE_VOLUME = 1e6      # min_quote_volume, trailing 24h
MAX_NEW_PER_DAY = 40
# ----------------------------------------------------------------- breaker (app/circuit.py + config defaults)
MAX_DRAWDOWN_PCT, REARM_MARGIN_PCT = 15.0, 2.0
DAILY_LOSS_HARD_PCT, MAX_CONSECUTIVE_LOSSES = 5.0, 4
# ----------------------------------------------------------------- D3
D3_DAYS = 30.0              # and >= 5 fills: DeepConfig.deep_k

HOUR = 3_600_000
SEEDS = 20
DATA_FROM = "2023-12-01"
# Redenominations under the SAME ticker: prices before `ts` are rescaled, else a 1:10 token swap
# reads as a -90% crash. Found by check_data.py (bar-to-bar jumps beyond x2.5: this is the only one).
SPLITS = {"STRAXUSDT": (1711612800000, 0.1)}        # 2024-03-28 08:00 UTC

FIXED = {
    "capital": CAPITAL, "gate": "reserve", "distance_pct": STEP_PCT, "max_waves": RUNGS,
    "tp_pct": TP_PCT, "tp_step_pct": TP_STEP_PCT, "sl_pct": SL_PCT, "trail_after_tp_pct": 0.0,
    "wave0_usd": 28.0, "wave0_pct": WAVE0_PCT, "wave0_cap": WAVE0_CAP, "wave0_floor": WAVE0_FLOOR,
    "warmup": MIN_LISTING_AGE_DAYS, "max_sessions": MAX_SESSIONS, "deep_lock_rungs": DEEP_LOCK_RUNGS,
    "partial_last_rung": True, "backstop": False, "equity_backup_pct": EQUITY_BACKUP_PCT,
    "cash_floor_pct": CASH_FLOOR_PCT, "max_new_per_day": MAX_NEW_PER_DAY,
}
NEW = {"coverage_pct": NEW_COVERAGE_PCT, "deadline_days": NEW_DEADLINE_DAYS}
OLD = {"coverage_pct": OLD_COVERAGE_PCT, "deadline_days": OLD_DEADLINE_DAYS}

# name -> (Config overrides, breaker mode, universe size)
CONFIGS: dict[str, tuple[dict, str, int]] = {
    "new180": (NEW, "", TOP_N),
    "new90": (NEW | {"deadline_days": 90.0}, "", TOP_N),
    "new60": (NEW | {"deadline_days": 60.0}, "", TOP_N),
    "new30": (NEW | {"deadline_days": 30.0}, "", TOP_N),
    "new180_D3": (NEW | {"deep_exit_days": D3_DAYS}, "", TOP_N),
    "old": (OLD, "", TOP_N),
    # the breaker as production runs it: blocks new opens only, never a rung or an exit
    "new180_brk": (NEW, "dd", TOP_N),
    "new90_brk": (NEW | {"deadline_days": 90.0}, "dd", TOP_N),
    "new60_brk": (NEW | {"deadline_days": 60.0}, "dd", TOP_N),
    "new30_brk": (NEW | {"deadline_days": 30.0}, "dd", TOP_N),
    "new180_D3_brk": (NEW | {"deep_exit_days": D3_DAYS}, "dd", TOP_N),
    "old_brk": (OLD, "dd", TOP_N),
    # Q3 sensitivity only
    "old_brkfull": (OLD, "full", TOP_N),
    "old_brk_n5": (OLD | {"max_new_per_day": 5}, "dd", TOP_N),
    "old_brk_top50": (OLD, "dd", 50),
    "old_brk_top200": (OLD, "dd", 200),
}
WINDOWS = {
    "full": ("2024-01-01", "2026-12-22"),
    "y2024": ("2024-01-01", "2024-12-31"),
    "y2025": ("2025-01-01", "2025-12-31"),
    "y2026": ("2026-01-01", "2026-12-22"),
    "oos": ("2026-08-01", "2026-12-22"),
    "book": ("2026-09-21", "2026-12-22"),       # the old paper book's life
}
Q1 = ["new180", "new90", "new60", "new30"]
PLANS = {
    "oos": ("oos", [*Q1, "new180_D3", "old", *[f"{c}_brk" for c in Q1], "new180_D3_brk"]),
    "q3": ("book", ["old", "old_brk", "old_brkfull", "old_brk_n5", "old_brk_top50", "old_brk_top200"]),
    "years": (("y2024", "y2025", "y2026"), Q1),
    "full": ("full", [*Q1, "new180_D3", "old"]),
    "fullbrk": ("full", ["new180_brk", "new60_brk", "new90_brk", "new30_brk", "new180_D3_brk"]),
}


class Breaker:
    """app/circuit.py's freeze/rearm rule, evaluated once per hourly bar on the state the previous
    bar left (the app evaluates each scheduler cycle). Frozen = no NEW session; rungs and exits run
    (`breaker_blocks_ladder_rungs` is False).

    Freeze: drawdown from the peak hourly mark-to-market equity > 15%. Rearm: at least 60 minutes
    later AND drawdown <= 13%. Mode "full" adds the daily-realized-loss (5%, rearm at 3%) and the
    4-losing-exits-in-a-row arms.

    Hook: run_portfolio asks `_sizing_equity(equity_curve, capital)` once at the start of each bar.
    That call sees the finished previous bar and precedes the open step, so setting
    `cfg.max_sessions = 0` there blocks this bar's opens without touching the engine or the RNG."""

    def __init__(self, cfg: cps.Config, mode: str):
        self.cfg, self.mode, self.allowed = cfg, mode, cfg.max_sessions
        self.peak, self.frozen, self.frozen_bars = 0.0, False, 0
        self.freezes: list[str] = []
        self.day, self.day_loss, self.pending_loss, self.streak = "", 0.0, 0.0, 0

    def on_exit(self, pnl_usd: float) -> None:
        self.streak = self.streak + 1 if pnl_usd < 0 else 0
        self.pending_loss += max(0.0, -pnl_usd)

    def on_bar(self, equity_curve: list[dict]) -> None:
        if not equity_curve:
            return
        row = equity_curve[-1]
        eq = row["nav_own"]
        self.peak = max(self.peak, eq)
        dd = (self.peak - eq) / self.peak * 100
        if row["date"] != self.day:
            self.day, self.day_loss = row["date"], 0.0
        self.day_loss += self.pending_loss      # exits of the bar this row closed
        self.pending_loss = 0.0
        full = self.mode == "full"
        daily = self.day_loss / max(eq, 1e-9) * 100 if full else 0.0
        over = dd > MAX_DRAWDOWN_PCT or daily > DAILY_LOSS_HARD_PCT
        if not self.frozen:
            if over or (full and self.streak >= MAX_CONSECUTIVE_LOSSES):
                self.frozen = True
                self.freezes.append(row["date"])
        elif dd <= MAX_DRAWDOWN_PCT - REARM_MARGIN_PCT and daily <= DAILY_LOSS_HARD_PCT - REARM_MARGIN_PCT:
            self.frozen = False
        self.frozen_bars += self.frozen
        self.cfg.max_sessions = 0 if self.frozen else self.allowed


class Eligible:
    """Stands in for a listing timestamp. The engine asks `ts - listing >= 24 days`; this answers
    the real age while the coin is in the point-in-time top-N, and -1 (too young) otherwise."""

    __slots__ = ("listed", "member", "t0")

    def __init__(self, listed: int, member: bytes, t0: int):
        self.listed, self.member, self.t0 = listed, member, t0

    def __rsub__(self, ts: int) -> int:
        return ts - self.listed if self.member[(ts - self.t0) // HOUR] else -1


def build_universe(db: Path, cache: Path, until: str) -> dict:
    """Hourly close and trailing-24h quote volume for every pair, on one dense grid. The volume at
    hour h covers bars h-23..h, all closed when a session opens at h's close: no lookahead."""
    if cache.exists():
        return dict(np.load(cache, allow_pickle=False))
    t0, t1 = cps._to_ts(DATA_FROM), cps._to_ts(until) + 23 * HOUR
    n = (t1 - t0) // HOUR + 1
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    syms = [r[0] for r in con.execute("SELECT DISTINCT symbol FROM parts WHERE kind='klines:1h' ORDER BY 1")]
    qv = np.zeros((n, len(syms)), np.float64)
    close = np.full((n, len(syms)), np.nan, np.float64)
    for j, s in enumerate(syms):
        a = np.array(con.execute(
            "SELECT ts, close, quote_volume FROM candles WHERE symbol=? AND interval='1h' AND ts BETWEEN ? AND ?",
            (s, t0, t1)).fetchall(), np.float64)
        if len(a):
            i = ((a[:, 0] - t0) // HOUR).astype(np.int64)
            at, k = SPLITS.get(s, (0, 1.0))
            close[i, j], qv[i, j] = np.where(a[:, 0] < at, a[:, 1] * k, a[:, 1]), a[:, 2]
    con.close()
    c = np.cumsum(qv, axis=0)
    c[24:] -= c[:-24].copy()
    out = {"syms": np.array(syms), "close": close, "qv24": np.where(np.isnan(close), 0.0, c), "t0": np.int64(t0)}
    np.savez(cache, **out)
    return out


def membership(qv24: np.ndarray, top_n: int) -> np.ndarray:
    m = np.zeros(qv24.shape, bool)
    order = np.argsort(-qv24, axis=1, kind="stable")[:, :top_n]
    np.put_along_axis(m, order, True, axis=1)
    return m & (qv24 >= MIN_QUOTE_VOLUME)


def load_series(db: Path, syms: list[str], since: int, until: int) -> dict[str, list[dict]]:
    """The dict `liquidity_tier_study.load` + `to_candles` would build, for these pairs and hours
    only (volume left out: the engine never reads it, and the memory is needed)."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    out = {}
    for s in syms:
        bars = [{"ts": t, "open": o or c, "high": h, "low": lo, "close": c} for t, h, lo, c, o in con.execute(
            "SELECT ts, high, low, close, open FROM candles WHERE symbol=? AND interval='1h' "
            "AND ts BETWEEN ? AND ? ORDER BY ts", (s, since, until))]
        at, k = SPLITS.get(s, (0, 1.0))
        for b in bars:
            if b["ts"] < at:
                b.update({f: b[f] * k for f in ("open", "high", "low", "close")})
        if bars:
            out[s] = bars
    con.close()
    return out


CAPTURE: dict = {}
_build, _size, _step = cps._build_report, cps._sizing_equity, deep_engine.step_session


def _capture_build(cfg, ledger, open_sessions, equity_curve, monthly, closed_log, ladder_cost):
    CAPTURE["daily"], CAPTURE["closed"] = equity_curve, closed_log
    return _build(cfg, ledger, open_sessions, equity_curve, monthly, closed_log, ladder_cost)


def _breaker_size(equity_curve, capital):
    if CAPTURE.get("breaker"):
        CAPTURE["breaker"].on_bar(equity_curve)
    return _size(equity_curve, capital)


def _breaker_step(state, bar, idx, cfg, ledger):
    r = _step(state, bar, idx, cfg, ledger)
    if r["closed"] is not None and CAPTURE.get("breaker"):
        CAPTURE["breaker"].on_exit(r["closed"]["pnl_usd"])
    return r


def install() -> None:
    cps._build_report, cps._sizing_equity, cps.step_session = _capture_build, _breaker_size, _breaker_step


def run_one(series, listing, name: str, pess: bool, seed: int, since: int, until: int) -> tuple[dict, np.ndarray]:
    over, mode, _top = CONFIGS[name]
    cfg = deep_engine.DeepConfig(**(FIXED | over), pessimistic=pess, seed=seed,
                                 cost_pct=costengine.round_trip_cost_pct(),
                                 tp_fee_buffer_pct=costengine.tp_fee_buffer_pct())
    brk = CAPTURE["breaker"] = Breaker(cfg, mode) if mode else None
    t = cps.run_portfolio(series, cfg, since, until, listing_ts=listing)["totals"]
    daily = np.array([(r["nav_own"], r["nav_own"] - r["cash"], r["deployed"], r["open_n"])
                      for r in CAPTURE["daily"]], np.float64)
    nav = np.concatenate([[CAPITAL], daily[:, 0]])
    closed = CAPTURE["closed"]

    def usd(reason: str) -> float:
        return round(sum(c["pnl_usd"] for c in closed if c["reason"] == reason), 2)

    row = {
        "ret": round(100 * (nav[-1] / CAPITAL - 1), 3), "cagr": t["cagr_own_pct"],
        "dd": round(float(100 * np.max(1 - nav / np.maximum.accumulate(nav))), 3),
        "expo": round(float(100 * np.mean(daily[:, 1] / daily[:, 0])), 3),
        "opened": t["sessions_opened"], "open_end": t["sessions_still_open_at_end"],
        "unreal": t["open_at_end_unrealized_usd"], "starved": t["starved_rungs_distinct"],
        "n_tp": sum(c["reason"] == "tp" for c in closed), "usd_tp": usd("tp"),
        "n_deadline": sum(c["reason"] == "deadline" for c in closed), "usd_deadline": usd("deadline"),
        "n_deep": sum(c["reason"] == "deadline_deep" for c in closed), "usd_deep": usd("deadline_deep"),
        "n_delisted": t["delisted_exits"], "usd_delisted": t["delisted_exits_usd"],
    }
    if brk:
        row |= {"freeze": brk.freezes[0] if brk.freezes else None, "n_freezes": len(brk.freezes),
                "freeze_last": brk.freezes[-1] if brk.freezes else None,
                "frozen_pct": round(100 * brk.frozen_bars / max(1, 24 * len(daily)), 2)}
    return row, daily


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--work", required=True, help="cache + daily curves (large, not committed)")
    ap.add_argument("--plan", default="oos,q3,years,full,fullbrk")
    ap.add_argument("--seeds", type=int, default=SEEDS)
    ap.add_argument("--out", default=str(HERE / "results.json"))
    a = ap.parse_args()
    db, work, out = Path(a.db), Path(a.work), Path(a.out)
    (work / "daily").mkdir(parents=True, exist_ok=True)
    uni = build_universe(db, work / "universe.npz", max(u for _s, u in WINDOWS.values()))
    syms, qv24, t0 = [str(s) for s in uni["syms"]], uni["qv24"], int(uni["t0"])
    del uni
    listed = listing_ts_from_1d(db)
    res = json.loads(out.read_text()) if out.exists() else {}
    install()
    for plan in a.plan.split(","):
        wins, names = PLANS[plan]
        for win in [wins] if isinstance(wins, str) else wins:
            jobs = [(n, b, s) for n in names for b in ("pess", "opt") for s in range(a.seeds)
                    if f"{win}|{n}|{b}|{s}" not in res]
            if not jobs:
                continue
            since, until = cps._to_ts(WINDOWS[win][0]), cps._to_ts(WINDOWS[win][1]) + 23 * HOUR
            lo, hi = (since - t0) // HOUR, (until - t0) // HOUR + 1
            elig, used = {}, set()
            for top in {CONFIGS[n][2] for n, _b, _s in jobs}:
                m = membership(qv24, top)
                elig[top] = {s: Eligible(listed[s], m[:, j].tobytes(), t0) for j, s in enumerate(syms) if s in listed}
                used |= {s for j, s in enumerate(syms) if m[lo:hi, j].any() and s in listed}
            tl = time.time()
            series = load_series(db, sorted(used), since, until)
            gc.collect()
            gc.freeze()         # millions of immortal bars: keep them out of every GC pass
            print(f"[{win}] {len(series)} pairs, {sum(map(len, series.values())):,} bars, "
                  f"load {time.time() - tl:.0f}s, {len(jobs)} runs", flush=True)
            for n, b, s in jobs:
                ts = time.time()
                key = f"{win}|{n}|{b}|{s}"
                row, daily = run_one(series, elig[CONFIGS[n][2]], n, b == "pess", s, since, until)
                np.save(work / "daily" / (key.replace("|", "_") + ".npy"), daily)
                res[key] = row
                out.write_text(json.dumps(res, separators=(",", ":")))
                print(f"{key} {time.time() - ts:.1f}s ret {row['ret']} dd {row['dd']} expo {row['expo']} "
                      f"freeze {row.get('freeze')}", flush=True)
            del series
            gc.unfreeze()
            gc.collect()


if __name__ == "__main__":
    main()
