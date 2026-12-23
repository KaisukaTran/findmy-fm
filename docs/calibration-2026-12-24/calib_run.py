"""Old-book calibration, one real-book mechanism at a time, plus the two OOS pairs under the
calibrated runner. Reuses docs/oos-2026-12-23/run.py (its data, universe, breaker); neither
`run_portfolio` nor app/ is edited. Resumable, one process.

    python docs/calibration-2026-12-24/calib_run.py --db market.db --book old.db --work /tmp/calib --plan book,oos

A mode string is a '+'-joined list of mechanisms:
  dd      the 15%/13% drawdown breaker of the original study
  set     the settings the book really had, hour by hour (TIMELINE below), first wave = 0.4% of an
          equity anchor that only moves on a 10% drift
  cap     app.scanner.effective_max_sessions: sessions <= budget / ladder cost at the open book's mean
          depth, floored at 2 rungs. In `book` runs it starts 2026-10-04 10:51 as in the app
  scan    5 new sessions per 15-minute scan (20/hour), no per-day limit
  pace    new sessions only in the hours, and at most in the number, the real book opened them
  k7      a DCA rung is refused unless cash pays >= 50% of it (kss_partial_rung_min_pct, new book)
  dl5     at most 5 deadline closes per rolling 24 h, oldest session first (deadline_max_closes_per_day)
  anchor  the next rung is re-anchored one step below the market when it is queued (replay.reanchor)
  fresh   a rung the market is already past does not fill until price comes back above it and falls
          through again (current app rule; the old book's auto-approver did not respect it)
"""
from __future__ import annotations

import argparse
import gc
import importlib.util
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from replay import reanchor  # noqa: E402

_spec = importlib.util.spec_from_file_location("oos_run", HERE.parent / "oos-2026-12-23/run.py")
oos = importlib.util.module_from_spec(_spec)
sys.modules["oos_run"] = oos
_spec.loader.exec_module(oos)
cps, HOUR = oos.cps, oos.HOUR


def ms(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


# (first hour in force, Config field, value): audit_log + runtime_config of the old book, see report.md
TIMELINE = [
    (0, "coverage_pct", 30.0), (0, "equity_backup_pct", 24.8), (0, "cash_floor_pct", 20.0),
    (0, "trail_after_tp_pct", 3.0), (0, "max_sessions", 80),
    (ms("2026-09-22 07:00"), "trail_after_tp_pct", 0.0),
    (ms("2026-09-28 10:00"), "coverage_pct", 1.0),
    (ms("2026-10-04 10:00"), "equity_backup_pct", 10.0), (ms("2026-10-04 10:00"), "max_sessions", 150),
    (ms("2026-10-10 09:00"), "cash_floor_pct", 0.0),
]
CAP_FROM, COVER_RUNGS = ms("2026-10-04 10:00"), 2.0
KEEP = ("ret", "dd", "opened", "open_end", "starved", "freeze", "freeze_last", "frozen_pct")
RUN: dict = {}          # since, pace, cap_from of the current window


def ladder_cost(w0: float, rungs: float) -> float:
    c = [w0 * (n + 1) * (1 - oos.STEP_PCT / 100) ** n for n in range(oos.RUNGS)]
    lo = int(rungs)
    return sum(c[:lo]) + (rungs - lo) * (c[lo] if lo < oos.RUNGS else 0.0)


class LiveBook(oos.Breaker):
    """The original wrapper plus the mechanisms named in `mode`."""

    def __init__(self, cfg, mode):
        super().__init__(cfg, "dd")
        self.on = set(mode.split("+"))
        self.bar, self.anchor, self.depth, self.opened = 0, oos.CAPITAL, [], 0
        self.day_open, self.day_i, self.capped_bars = 0, -1, 0
        self.deadline_days, self.expired = cfg.deadline_days, []

    def on_bar(self, curve):
        cfg, ts = self.cfg, RUN["since"] + self.bar * HOUR
        self.bar += 1
        eq = curve[-1]["nav_own"] if curve else oos.CAPITAL
        if "set" in self.on:
            for at, field, value in TIMELINE:
                if at <= ts:
                    if field == "max_sessions":
                        self.allowed = value
                    else:
                        setattr(cfg, field, value)
        cfg.max_sessions = self.allowed
        if "dd" in self.on:
            super().on_bar(curve)
        if {"set", "cap"} & self.on:
            if abs(eq / self.anchor - 1) > 0.10:
                self.anchor = eq
            cfg.wave0_pct = oos.WAVE0_PCT * self.anchor / max(eq, 1e-9)
        if "cap" in self.on and ts >= RUN["cap_from"] and curve:
            n = curve[-1]["open_n"]
            d = self.depth + [1] * max(0, n - len(self.depth))
            r = min(max(COVER_RUNGS, sum(d) / len(d) if d else 0.0), float(oos.RUNGS))
            w0 = max(oos.WAVE0_FLOOR, min(oos.WAVE0_CAP, oos.WAVE0_PCT / 100 * self.anchor))
            cap = int(self.anchor * (100 - cfg.equity_backup_pct) / 100 / ladder_cost(w0, r) + 1e-9)
            self.capped_bars += cap <= n
            cfg.max_sessions = min(cfg.max_sessions, cap)
        self.depth = []
        day = ts // (24 * HOUR)
        if day != self.day_i:
            self.day_i, self.day_open = day, self.opened
        if "scan" in self.on or "pace" in self.on:
            quota = RUN["pace"].get(ts, 0) if "pace" in self.on else 20
            cfg.max_new_per_day = self.opened - self.day_open + quota


_step0, _State = oos._breaker_step, cps.SessionState


def _step(state, bar, idx, cfg, ledger):
    b = oos.CAPTURE["breaker"]
    hold = None
    if "k7" in b.on and state.next_rung < cfg.max_waves and bar["low"] <= state.targets[state.next_rung]:
        n = state.next_rung
        cost = (n + 1) * state.unit_qty * min(state.targets[n], bar["open"])
        if ledger.cash - ledger.floor < cost / 2:
            hold, cfg.partial_last_rung = cfg.partial_last_rung, False
    if "dl5" in b.on:
        b.expired = [t for t in b.expired if t > bar["ts"] - 24 * HOUR]
        cfg.deadline_days = b.deadline_days if len(b.expired) < 5 else 1e9
    before, stale = state.next_rung, None
    if "fresh" in b.on and before < cfg.max_waves and max(bar["open"], state.last_close) <= state.targets[before]:
        stale, state.targets[before] = state.targets[before], -1.0
    r = _step0(state, bar, idx, cfg, ledger)
    if stale is not None:
        state.targets[before] = stale
    if "anchor" in b.on:
        reanchor(state, before, bar["close"])
    if "dl5" in b.on:
        cfg.deadline_days = b.deadline_days
        if r["closed"] and r["closed"]["reason"] == "deadline":
            b.expired.append(bar["ts"])
    if hold is not None:
        cfg.partial_last_rung = hold
    if r["closed"] is None:
        b.depth.append(state.next_rung)
    return r


def _state(*a, **k):
    oos.CAPTURE["breaker"].opened += 1
    return _State(*a, **k)


OLD180 = oos.OLD | {"deadline_days": 180.0}
HOLD = {"since": "2026-09-21 09:00"}
CONFIGS = {
    # book window: cumulative ladder of mechanisms, then controls
    "b0_study": (oos.OLD, "dd"),
    "b1_deadline180": (OLD180, "dd"),
    "b2_settings": (OLD180, "dd+set"),
    "b3_cap": (OLD180, "dd+set+cap"),
    "b4_scan": (OLD180, "dd+set+cap+scan"),
    "b5_pace": (OLD180, "dd+set+cap+pace"),
    "b6_anchor": (OLD180, "dd+set+cap+pace+anchor"),
    "c_full_deadline60": (oos.OLD, "dd+set+cap+pace"),          # leave the deadline out of the full model
    "c_only_settings": (oos.OLD, "dd+set"),
    "c_only_cap": (oos.OLD, "dd+cap"),
    "c_only_pace": (oos.OLD, "dd+pace"),
    # OOS pairs, new-book settings (backup 10, floor 0, coverage 30) under the calibrated runner
    "new180": (oos.NEW, "dd+cap+scan+k7+dl5"),
    "new60": (oos.NEW | {"deadline_days": 60.0}, "dd+cap+scan+k7+dl5"),
    "cov1_180": (oos.NEW | {"coverage_pct": 1.0}, "dd+cap+scan+k7+dl5"),
    "cov1_60": (oos.NEW | {"coverage_pct": 1.0, "deadline_days": 60.0}, "dd+cap+scan+k7+dl5"),
    "new180_nobrk": (oos.NEW, "cap+scan+k7+dl5"),
    "new60_nobrk": (oos.NEW | {"deadline_days": 60.0}, "cap+scan+k7+dl5"),
    "cov1_180_nobrk": (oos.NEW | {"coverage_pct": 1.0}, "cap+scan+k7+dl5"),
    "cov1_60_nobrk": (oos.NEW | {"coverage_pct": 1.0, "deadline_days": 60.0}, "cap+scan+k7+dl5"),
    # ... plus the current app's rung rules
    # `_d40`: the study's 40 new sessions a day instead of `scan` (the real book averaged ~25 a day at
    # coverage 1). PRIMARY for the report, fixed before these runs: `_rungs_d40`, with the breaker.
    **{f"{n}{tag}{x}": (oos.NEW | {"coverage_pct": c, "deadline_days": d}, ("" if x else "dd+") + mech)
       for x in ("", "_nobrk")
       for tag, mech in (("_rungs", "cap+scan+k7+dl5+anchor+fresh"), ("_d40", "cap+k7+dl5"),
                         ("_rungs_d40", "cap+k7+dl5+anchor+fresh"))
       for n, c, d in (("new180", 30.0, 180.0), ("new60", 30.0, 60.0),
                       ("cov1_180", 1.0, 180.0), ("cov1_60", 1.0, 60.0))},
    # same pairs as the original study ran them (its random 40/day, no cap)
    "orig_new180": (oos.NEW, "dd"),
    "orig_cov1_180": (oos.NEW | {"coverage_pct": 1.0}, "dd"),
    "orig_new60": (oos.NEW | {"deadline_days": 60.0}, "dd"),
    "orig_cov1_60": (oos.OLD, "dd"),
    "orig_new180_nobrk": (oos.NEW, "none"),
    "orig_cov1_180_nobrk": (oos.NEW | {"coverage_pct": 1.0}, "none"),
    "orig_new60_nobrk": (oos.NEW | {"deadline_days": 60.0}, "none"),
    "orig_cov1_60_nobrk": (oos.OLD, "none"),
}
PLANS = {
    "book": ("2026-09-21 00:00", [c for c in CONFIGS if c[0] in "bc" and c[1] in "0123456789_"]),
    "oos": ("2026-08-01 00:00", [c for c in CONFIGS if c.startswith(("new", "cov1", "orig"))]),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--book", required=True, help="the old paper book, only for the hourly open counts")
    ap.add_argument("--work", required=True)
    ap.add_argument("--plan", default="book,oos")
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default=str(HERE / "results.json"))
    a = ap.parse_args()
    work, out = Path(a.work), Path(a.out)
    (work / "daily").mkdir(parents=True, exist_ok=True)
    uni = oos.build_universe(Path(a.db), work / "universe.npz", "2026-12-22")
    syms, t0 = [str(s) for s in uni["syms"]], int(uni["t0"])
    member = oos.membership(uni["qv24"], oos.TOP_N)
    del uni
    listed = oos.listing_ts_from_1d(Path(a.db))
    con = sqlite3.connect(f"file:{a.book}?mode=ro", uri=True)
    RUN["pace"] = Counter(ms(r[0][:13] + ":00") for r in con.execute("SELECT created_at FROM kss_sessions"))
    con.close()
    oos.install()
    cps.step_session, cps.SessionState, oos.Breaker = _step, _state, LiveBook
    res = json.loads(out.read_text()) if out.exists() else {}
    for plan in a.plan.split(","):
        start, names = PLANS[plan]
        names = [n for n in names if not a.only or n in a.only.split(",")]
        jobs = [(n, b, s) for n in names for b in ("pess", "opt") for s in range(a.seeds)
                if f"{plan}|{n}|{b}|{s}" not in res]
        if not jobs:
            continue
        until = ms("2026-12-22 23:00")
        lo, hi = (ms(start) - t0) // HOUR, (until - t0) // HOUR + 1
        elig = {s: oos.Eligible(listed[s], member[:, j].tobytes(), t0) for j, s in enumerate(syms) if s in listed}
        used = sorted(s for j, s in enumerate(syms) if s in elig and member[lo:hi, j].any())
        series = oos.load_series(Path(a.db), used, ms(start), until)
        gc.collect()
        gc.freeze()
        for n, b, s in jobs:
            over, mode = CONFIGS[n]
            # the real book placed its first order at 09:34 UTC
            since = ms(HOLD["since"]) if plan == "book" and "set" in mode else ms(start)
            RUN.update({"since": since, "cap_from": CAP_FROM if plan == "book" and "set" in mode else since})
            oos.CONFIGS[n] = (over, mode, oos.TOP_N)
            t = time.time()
            row, daily = oos.run_one(series, elig, n, b == "pess", s, since, until)
            brk = oos.CAPTURE["breaker"]
            row = {k: row[k] for k in KEEP if k in row}
            row["capped_pct"] = round(100 * brk.capped_bars / brk.bar, 1)
            np.save(work / "daily" / f"{plan}_{n}_{b}_{s}.npy", daily)
            res[f"{plan}|{n}|{b}|{s}"] = row
            out.write_text(json.dumps(res, separators=(",", ":")))
            print(f"{plan} {n} {b} {s} {time.time() - t:.1f}s ret {row['ret']} opened {row['opened']} "
                  f"open_end {row['open_end']} freeze {row.get('freeze')}", flush=True)


if __name__ == "__main__":
    main()
