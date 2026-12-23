"""Runner for docs/frontier-2026-12-24: breaker re-arm policies and a small deadline x coverage grid.

The model is the calibrated runner of docs/calibration-2026-12-24 (its primary variant, mode
"dd+cap+k7+dl5+anchor+fresh"), imported, not re-implemented: its `LiveBook` and its `_step`. Added here:
  * `PolicyBreaker`: the breaker re-arm policies A0..A4;
  * `simulate`: the engine's hourly loop with caches and shortcuts (only bars on which a session can
    neither fill, take profit nor expire skip `step_session`). `verify.py` proves it returns the same
    curves, to the cent, as `run_portfolio` and as the numbers committed by the calibration.

    python docs/frontier-2026-12-24/frontier_run.py --stage partA      # 2024-2025 only
    python docs/frontier-2026-12-24/frontier_run.py --stage grid       # 2024-2025 only
    python docs/frontier-2026-12-24/frontier_run.py --stage holdout    # refuses unless selection.json is committed
    python docs/frontier-2026-12-24/frontier_run.py --stage years,starts
"""
from __future__ import annotations

import argparse
import gc
import json
import multiprocessing as mp
import random
import subprocess
import sys
import time
from array import array
from collections import deque
from datetime import date, timedelta
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "calibration-2026-12-24"))
import calib_run as cal  # noqa: E402

from app import costengine  # noqa: E402

oos, cps, HOUR = cal.oos, cal.cps, cal.HOUR
DAY = 24 * HOUR
MECH = "dd+cap+k7+dl5+anchor+fresh"      # calibration's primary variant (`_rungs_d40`)
SEEDS, BOUNDS = 20, ("pess", "opt")
SEL = ("2024-01-01", "2025-12-31")
HOLD = ("2026-01-01", "2026-12-22")

# policy -> (freeze above %, rolling-peak days, probation days); None = not used. "A1" = never freezes.
POLICIES = {
    "A0": (15.0, None, None), "A1": (1e9, None, None),
    "A2n30": (15.0, 30, None), "A2n90": (15.0, 90, None),
    "A3f14": (15.0, None, 14), "A3f30": (15.0, None, 30),
    "A4": (25.0, None, None),
}
ALTERNATIVES = [p for p in POLICIES if p != "A0"]
DEADLINES, COVERAGES = (14, 21, 30, 45, 60), (30, 60, 100)


def name(cov: int, deadline: int, policy: str) -> str:
    return f"c{cov}_d{deadline}_{policy}"


PART_A = [name(30, d, p) for d in (180, 60) for p in POLICIES]
BASELINES = [name(30, 180, "A0"), name(30, 60, "A0")]
START_DATES = [f"{y}-{m:02d}-23" for y in (2024, 2025, 2026) for m in (1, 4, 7, 10)]
START_DAYS = 56


class PolicyBreaker(oos.Breaker):
    """app/circuit.py's freeze/re-arm on hourly mark-to-market equity, with the peak and the
    thresholds of `POLICIES`. A0 must equal oos.Breaker mode "dd" (checked by verify.py)."""

    policy = "A0"

    def on_bar(self, curve):
        if not curve:
            return
        if not hasattr(self, "win"):
            self.limit, self.roll, self.probation = POLICIES[self.policy]
            self.win, self.t, self.frozen_since, self.resets = deque(), 0, 0, 0
        row = curve[-1]
        eq = row["nav_own"]
        self.t += 1
        if self.roll:
            while self.win and self.win[-1][1] <= eq:
                self.win.pop()
            self.win.append((self.t, eq))
            while self.win[0][0] <= self.t - self.roll * 24:
                self.win.popleft()
            self.peak = self.win[0][1]
        else:
            self.peak = max(self.peak, eq)
        if self.frozen and self.probation and self.t - self.frozen_since >= self.probation * 24:
            self.peak = eq
            self.resets += 1
        dd = (self.peak - eq) / self.peak * 100
        if not self.frozen:
            if dd > self.limit:
                self.frozen, self.frozen_since = True, self.t
                self.freezes.append(row["date"])
        elif dd <= self.limit - oos.REARM_MARGIN_PCT:
            self.frozen = False
        self.frozen_bars += self.frozen
        self.cfg.max_sessions = 0 if self.frozen else self.allowed


class PolicyBook(cal.LiveBook, PolicyBreaker):
    """LiveBook.on_bar -> super() -> PolicyBreaker.on_bar."""


class FastState(cps.SessionState):
    __slots__ = ("avg", "tp")

    def refresh(self, cfg):
        self.avg = cps._avg_price(self)
        self.tp = self.avg * cps._tp_factor(cfg, cps._waves_touched(self))


class Data:
    """One window's bars, bar index per hour, and the point-in-time list of openable pairs per hour."""

    def __init__(self, db: Path, universe: Path, since: str, until: str):
        uni = np.load(universe, allow_pickle=False)
        syms, t0 = [str(s) for s in uni["syms"]], int(uni["t0"])
        self.since, self.until = cps._to_ts(since), cps._to_ts(until) + 23 * HOUR
        lo, hi = (self.since - t0) // HOUR, (self.until - t0) // HOUR + 1
        member = oos.membership(uni["qv24"][lo:hi], oos.TOP_N)
        listed = oos.listing_ts_from_1d(db)
        used = [s for j, s in enumerate(syms) if s in listed and member[:, j].any()]
        self.series = oos.load_series(db, used, self.since, self.until)
        n = hi - lo
        self.at: dict[str, array] = {}
        self.openable: list[list[str]] = [[] for _ in range(n)]
        col = {s: j for j, s in enumerate(syms)}
        for s, bars in self.series.items():
            ix = array("i", [-1]) * n
            for i, b in enumerate(bars):
                ix[(b["ts"] - self.since) // HOUR] = i
            self.at[s] = ix
            has = np.frombuffer(ix, np.int32) >= 0
            ts = self.since + np.arange(n, dtype=np.int64) * HOUR
            for h in np.flatnonzero(member[:, col[s]] & has & (ts - listed[s] >= oos.MIN_LISTING_AGE_DAYS * DAY)):
                self.openable[h].append(s)
        # the arguments of the untouched engine, for verify.py
        self.elig = {s: oos.Eligible(listed[s], member[:, col[s]].tobytes(), self.since) for s in self.series}


def simulate(data: Data, cfg, brk, since: int, until: int) -> dict:
    """`cps.run_portfolio` for this study's settings: gate=reserve, no floor, no backstop, no brake, trail 0."""
    rng, ledger, live = random.Random(cfg.seed), cps.Ledger(cfg.capital), {}
    oos.CAPTURE["breaker"] = brk
    at, series, step, off = data.at, data.series, cal._step, (since - data.since) // HOUR
    row, daily, closed_log, n_open, day, new_today = None, [], [], 0, "", 0
    for h in range(off, (until - data.since) // HOUR + 1):
        ts = data.since + h * HOUR
        if (h - off) % 24 == 0:
            day, new_today = cps._date_str(ts), 0
        brk.on_bar([row] if row else [])
        sizing_eq = row["nav_own"] if row else cfg.capital
        for sym in list(live):
            st, i = live[sym], at[sym][h]
            if i < 0:
                if ts <= series[sym][-1]["ts"]:
                    continue
                c = cps._close_delisted(st, cfg)
            else:
                bar = series[sym][i]
                n = st.next_rung
                if (bar["high"] < st.tp and (n >= cfg.max_waves or bar["low"] > st.targets[n])
                        and (ts - st.entry_ts) / DAY < brk.deadline_days):
                    st.capital_days_acc += st.deployed_usd * (ts - st.prev_ts) / DAY
                    st.prev_ts, st.last_close = ts, bar["close"]
                    brk.depth.append(n)
                    continue
                c = step(st, bar, i, cfg, ledger)["closed"]
            if c is None:
                st.refresh(cfg)
            else:
                ledger.cash += c["deployed_usd"] * (1 + c["pnl_pct"] / 100.0)
                closed_log.append(c | {"date": day})
                del live[sym]
        cands = [s for s in data.openable[h] if s not in live]
        rng.shuffle(cands)
        if len(live) < cfg.max_sessions and new_today < cfg.max_new_per_day and cands:
            w0 = max(cfg.wave0_floor, min(cfg.wave0_pct / 100.0 * sizing_eq, cfg.wave0_cap))
            fund = cps.full_ladder_cost(cfg.distance_pct, cfg.max_waves, w0)
            need = cfg.coverage_pct / 100.0 * fund
            locked = sum(cps._session_lock(st, cfg) for st in live.values())
            budget = max(0.0, sizing_eq) * max(0.0, 100.0 - cfg.equity_backup_pct) / 100.0
            for sym in cands:
                if len(live) >= cfg.max_sessions or new_today >= cfg.max_new_per_day:
                    break
                if locked + need > budget or ledger.cash - ledger.floor < w0:
                    break           # same w0 for every candidate of this bar: none later can fit either
                st = FastState(sym, series[sym], at[sym][h], cfg, wave0=w0, fund=fund)
                st.refresh(cfg)
                ledger.cash -= w0
                live[sym] = st
                brk.opened += 1
                n_open += 1
                new_today += 1
                locked += cps._session_lock(st, cfg)
        dep = unreal = 0.0
        for st in live.values():
            pct = (st.last_close / st.avg - 1) * 100.0 if st.avg > 0 else 0.0
            dep += st.deployed_usd
            unreal += st.deployed_usd * pct / 100.0
        row = {"date": day, "nav_own": round(ledger.cash + dep + unreal, 2), "open_n": len(live)}
        if (h - off) % 24 == 23 or ts == until:
            old = sum(ts - st.entry_ts > 30 * DAY for st in live.values())
            daily.append((row["nav_own"], row["nav_own"] - round(ledger.cash, 2), round(dep, 2), len(live), old,
                          brk.frozen, n_open, len(closed_log)))
    return {"daily": np.array(daily, np.float64), "closed": closed_log, "opened": n_open, "open_end": len(live)}


def config(nm: str, pess: bool, seed: int):
    cov, dl, _pol = nm.split("_")
    return oos.deep_engine.DeepConfig(
        **(oos.FIXED | {"coverage_pct": float(cov[1:]), "deadline_days": float(dl[1:])}), pessimistic=pess, seed=seed,
        cost_pct=costengine.round_trip_cost_pct(), tp_fee_buffer_pct=costengine.tp_fee_buffer_pct())


def book_for(cfg, nm: str, since: int):
    cal.RUN.update({"since": since, "cap_from": since, "pace": {}})
    b = PolicyBook(cfg, MECH)
    b.policy = nm.split("_")[2]
    return b


def quarters(nav: np.ndarray, since: str) -> float:
    """Worst calendar-quarter return (%), quarters cut short by the window included."""
    d0, last, worst = date.fromisoformat(since), 0, 0.0
    for i in range(1, len(nav)):
        a, b = d0 + timedelta(days=i - 1), d0 + timedelta(days=i)
        if i == len(nav) - 1 or (a.month - 1) // 3 != (b.month - 1) // 3:
            worst = min(worst, 100 * (nav[i] / nav[last] - 1))
            last = i
    return worst


def run_one(data: Data, nm: str, pess: bool, seed: int, since: str, until: str) -> tuple[dict, np.ndarray]:
    s, u = cps._to_ts(since), cps._to_ts(until) + 23 * HOUR
    cfg = config(nm, pess, seed)
    b = book_for(cfg, nm, s)
    r = simulate(data, cfg, b, s, u)
    d = r["daily"]
    nav = np.concatenate([[oos.CAPITAL], d[:, 0]])
    by = {k: [c for c in r["closed"] if c["reason"] == k] for k in ("tp", "deadline", "delisted")}
    return {
        "ret": round(100 * (nav[-1] / oos.CAPITAL - 1), 3),
        "dd": round(float(100 * np.max(1 - nav / np.maximum.accumulate(nav))), 3),
        "worst_q": round(quarters(nav, since), 3), "expo": round(float(100 * np.mean(d[:, 1] / d[:, 0])), 2),
        "opened": r["opened"], "open_end": r["open_end"], "frozen_pct": round(100 * b.frozen_bars / b.bar, 2),
        "n_freezes": len(b.freezes), "freeze": b.freezes[0] if b.freezes else None, "resets": b.resets,
        "frozen_end": bool(b.frozen), "n_tp": len(by["tp"]), "n_deadline": len(by["deadline"]),
        "usd_deadline": round(sum(c["pnl_usd"] for c in by["deadline"]), 1),
        "capped_pct": round(100 * b.capped_bars / b.bar, 1),
    }, d


DATA: Data | None = None


def _job(j):
    key, nm, b, seed, since, until, npy = j
    row, d = run_one(DATA, nm, b == "pess", seed, since, until)
    np.save(npy, d.astype(np.float32))
    return key, row


def selection() -> dict:
    """The committed selection; anything past 2025 is refused without it."""
    f = HERE / "selection.json"
    g = ["git", "-C", str(HERE)]
    ok = subprocess.run([*g, "ls-files", "--error-unmatch", f.name], capture_output=True).returncode == 0 and \
        subprocess.run([*g, "diff", "--quiet", "HEAD", "--", f.name]).returncode == 0
    if not ok:
        raise SystemExit("selection.json is not committed: holdout refused")
    return json.loads(f.read_text())


def stage_jobs(stage: str) -> list[tuple[str, str, str, str, list[str]]]:
    """(load since, load until, run since, run until, configs) blocks."""
    if stage == "partA":
        return [(*SEL, *SEL, PART_A)]
    if stage == "grid":
        alt = json.loads((HERE / "alternative.json").read_text())["chosen"]
        return [(*SEL, *SEL, [name(c, d, p) for p in ("A0", alt) for c in COVERAGES for d in DEADLINES])]
    top = selection()["top3"]
    if stage == "holdout":
        return [(*HOLD, *HOLD, list(dict.fromkeys([*PART_A, *top])))]
    if stage == "years":
        return [(f"{y}-01-01", f"{y}-12-31") * 2 + (list(dict.fromkeys([*top, *BASELINES])),) for y in (2024, 2025)]
    if stage == "starts":
        out = []
        for s in START_DATES:
            e = str(date.fromisoformat(s) + timedelta(days=START_DAYS - 1))
            out.append((s, e, s, e, [BASELINES[0]]))
        return out
    raise SystemExit(stage)


def main() -> None:
    global DATA
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/tmp/oos/market.db")
    ap.add_argument("--universe", default="/tmp/oos/universe.npz")
    ap.add_argument("--work", default="/tmp/frontier")
    ap.add_argument("--stage", required=True)
    ap.add_argument("--procs", type=int, default=2)
    a = ap.parse_args()
    work = Path(a.work)
    (work / "daily").mkdir(parents=True, exist_ok=True)
    out = HERE / "results.json"
    res = json.loads(out.read_text()) if out.exists() else {}
    for stage in a.stage.split(","):
        for ls, lu, rs, ru, names in stage_jobs(stage):
            jobs = []
            for nm in names:
                for b in BOUNDS:
                    for seed in range(SEEDS):
                        key = f"{rs}..{ru}|{nm}|{b}|{seed}"
                        if key not in res:
                            jobs.append((key, nm, b, seed, rs, ru, str(work / "daily" / (key.replace("|", "_") + ".npy"))))
            if not jobs:
                continue
            t = time.time()
            DATA = Data(Path(a.db), Path(a.universe), ls, lu)
            gc.collect()
            gc.freeze()
            print(f"[{stage} {rs}..{ru}] {len(jobs)} runs, load {time.time() - t:.0f}s", flush=True)
            t = time.time()
            with mp.get_context("fork").Pool(a.procs) as pool:
                for i, (key, row) in enumerate(pool.imap_unordered(_job, jobs), 1):
                    res[key] = row
                    if i % 40 == 0 or i == len(jobs):
                        out.write_text(json.dumps(res, separators=(",", ":"), sort_keys=True))
                        print(f"{i}/{len(jobs)} {time.time() - t:.0f}s {key} ret {row['ret']}", flush=True)
            DATA = None
            gc.unfreeze()
            gc.collect()


if __name__ == "__main__":
    main()
