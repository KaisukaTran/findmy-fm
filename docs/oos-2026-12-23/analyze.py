"""Every number in report.md: reads results.json + the daily curves run.py left in --work.

    python docs/oos-2026-12-23/analyze.py --work /tmp/oos      # prints tables, writes summary.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run  # noqa: E402

BOOT, BLOCK = 10_000, 20
REAL_RETURN, REAL_FREEZE = -49.4, dt.date(2026, 10, 29)
RNG_SEED = 20261223


def seed_ci(d: np.ndarray, level: float = 95.0) -> tuple[float, float, float]:
    rng = np.random.default_rng(RNG_SEED)
    m = d[rng.integers(0, len(d), (BOOT, len(d)))].mean(1)
    a = (100 - level) / 2
    return float(d.mean()), float(np.percentile(m, a)), float(np.percentile(m, 100 - a))


def block_index(n: int) -> np.ndarray:
    """BOOT circular-block resamples of day indices."""
    rng = np.random.default_rng(RNG_SEED)
    k = -(-n // BLOCK)
    starts = rng.integers(0, n, (BOOT, k))
    return ((starts[:, :, None] + np.arange(BLOCK)) % n).reshape(BOOT, -1)[:, :n]


def time_ci(x: np.ndarray, level: float = 95.0) -> tuple[float, float, float]:
    """Mean of a daily series x 365, in % per year."""
    m = np.concatenate([x[ix].mean(1) for ix in np.array_split(block_index(len(x)), 20)])
    a = (100 - level) / 2
    return tuple(float(36500 * v) for v in (x.mean(), np.percentile(m, a), np.percentile(m, 100 - a)))


def ols(y: np.ndarray, xs: list[np.ndarray]) -> np.ndarray:
    return np.linalg.lstsq(np.column_stack([np.ones(len(y)), *xs]), y, rcond=None)[0]


def alpha(y: np.ndarray, xs: list[np.ndarray], levels: tuple[float, ...] = (95.0,)) -> dict:
    """Intercept x 365 (%/yr) and betas; day-block bootstrap of (y, x) pairs."""
    b = ols(y, xs)
    X = np.column_stack([np.ones(len(y)), *xs])
    draws = []
    for ix in np.array_split(block_index(len(y)), 50):
        Xb, yb = X[ix], y[ix]
        A = np.einsum("bni,bnj->bij", Xb, Xb)
        draws.append(np.linalg.solve(A, np.einsum("bni,bn->bi", Xb, yb)[:, :, None])[:, :, 0])
    d = np.concatenate(draws)
    out = {"alpha": 36500 * b[0], "se": 36500 * d[:, 0].std(), "beta": b[1:].tolist(),
           "beta_ci": np.percentile(d[:, 1:], [2.5, 97.5], axis=0).T.tolist(),
           "r2": 1 - ((y - X @ b) ** 2).sum() / ((y - y.mean()) ** 2).sum()}
    for lv in levels:
        out[f"ci{lv:g}"] = [36500 * float(np.percentile(d[:, 0], q)) for q in ((100 - lv) / 2, (100 + lv) / 2)]
    return out


class Market:
    """Daily benchmark returns on the same closes the book is marked at (23:00 bar, UTC)."""

    def __init__(self, work: Path):
        u = np.load(work / "universe.npz")
        self.t0 = int(u["t0"])
        syms = [str(s) for s in u["syms"]]
        close = u["close"]
        ff = close.copy()                       # last known price: a delisted coin keeps its last close
        for i in range(1, len(ff)):
            gone = np.isnan(ff[i])
            ff[i, gone] = ff[i - 1, gone]
        listed = run.listing_ts_from_1d(Path(work / "market.db"))
        age_ok = np.array([[self.t0 + (23 + 24 * d) * run.HOUR - listed.get(s, 2**62)
                            >= run.MIN_LISTING_AGE_DAYS * 24 * run.HOUR for s in syms]
                           for d in range(len(close) // 24)])
        self.px = ff[23::24]
        self.member = run.membership(u["qv24"][23::24], run.TOP_N) & age_ok
        self.alive = age_ok & ~np.isnan(close[23::24])
        self.btc = self.px[:, syms.index("BTCUSDT")]
        self.syms = syms

    def day(self, date: str) -> int:
        return (run.cps._to_ts(date) - self.t0) // (24 * run.HOUR)

    def ew(self, lo: int, hi: int, pool: str = "member") -> np.ndarray:
        """Daily returns, days lo..hi inclusive; members fixed at the previous day's close.

        pool "member" = the book's own top-100 (preregistered). "alive" = every listed pair, no volume
        rank: ADDED LATER (before any full-period run) because a daily volume ranking keeps buying
        coins that have just pumped, which could make the preregistered basket too easy to beat."""
        return np.array([np.nanmean(self.px[d, m] / self.px[d - 1, m]) - 1
                         for d in range(lo, hi + 1) for m in [getattr(self, pool)[d - 1]]])

    def ew_monthly(self, lo: int, hi: int) -> float:
        """Total return with membership and weights reset every 30 days."""
        v, d = 1.0, lo - 1
        while d < hi:
            e = min(d + 30, hi)
            m = self.member[d]
            v *= float(np.nanmean(self.px[e, m] / self.px[d, m]))
            d = e
        return 100 * (v - 1)

    def btc_ret(self, lo: int, hi: int) -> np.ndarray:
        return self.btc[lo:hi + 1] / self.btc[lo - 1:hi] - 1


def maxdd(nav: np.ndarray) -> float:
    return float(100 * np.max(1 - nav / np.maximum.accumulate(nav)))


def fmt(t, unit: str = "") -> str:
    return f"{t[0]:+.1f} [{t[1]:+.1f}; {t[2]:+.1f}]{unit}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", default="/tmp/oos")
    a = ap.parse_args()
    work = Path(a.work)
    res = json.loads((HERE / "results.json").read_text())
    mk = Market(work)
    S = range(run.SEEDS)
    out: dict = {"levels": {}, "benchmarks": {}, "paired": {}, "alpha": {}, "oos_slice": {}, "calibration": {}}

    def have(w, c):
        return all(f"{w}|{c}|{b}|{s}" in res for b in ("pess", "opt") for s in S)

    def col(w, c, b, k):
        return np.array([res[f"{w}|{c}|{b}|{s}"][k] for s in S], float)

    def curves(w, c, b):
        return np.stack([np.load(work / "daily" / f"{w}_{c}_{b}_{s}.npy") for s in S])

    def book(w, c, b):
        """(20-seed mean daily return, 20-seed mean coin weight at the PREVIOUS close)."""
        d = curves(w, c, b)
        nav = np.concatenate([np.full((len(d), 1), run.CAPITAL), d[:, :, 0]], axis=1)
        wt = np.concatenate([np.zeros((len(d), 1)), d[:, :-1, 1] / d[:, :-1, 0]], axis=1)
        return nav[:, 1:] / nav[:, :-1] - 1, wt

    print("== BENCHMARKS (total %, max DD %)")
    for w, (s0, s1) in run.WINDOWS.items():
        lo, hi = mk.day(s0), mk.day(s1)
        e, bt = mk.ew(lo, hi), mk.btc_ret(lo, hi)
        ne, nb = np.concatenate([[1], np.cumprod(1 + e)]), np.concatenate([[1], np.cumprod(1 + bt)])
        out["benchmarks"][w] = r = {"days": hi - lo + 1, "btc": 100 * (nb[-1] - 1), "btc_dd": maxdd(nb),
                                    "ew": 100 * (ne[-1] - 1), "ew_dd": maxdd(ne), "ew_monthly": mk.ew_monthly(lo, hi),
                                    "ew_all": 100 * (np.prod(1 + mk.ew(lo, hi, "alive")) - 1)}
        print(w, {k: round(float(v), 1) for k, v in r.items()})

    print("\n== LEVELS: median ret / CAGR / DD / exposure% / opened / tp$ / deadline n,$ / deep n,$ / delist$ / open-end unreal$ / share<0 / 5-95% ret")
    for w in run.WINDOWS:
        for c in run.CONFIGS:
            if not have(w, c):
                continue
            for b in ("pess", "opt"):
                r = col(w, c, b, "ret")
                m = {k: float(np.median(col(w, c, b, k))) for k in
                     ("ret", "cagr", "dd", "expo", "opened", "usd_tp", "n_deadline", "usd_deadline", "n_deep",
                      "usd_deep", "usd_delisted", "unreal", "starved")}
                m |= {"neg": float((r < 0).mean()), "p5": float(np.percentile(r, 5)), "p95": float(np.percentile(r, 95))}
                bm = out["benchmarks"][w]
                m["ew_x_expo"] = bm["ew"] * m["expo"] / 100
                m["ret_per_expo"] = m["ret"] / (m["expo"] / 100)
                out["levels"][f"{w}|{c}|{b}"] = m
                print(f"{w:6s}{c:15s}{b:5s} {m['ret']:7.1f} {m['cagr']:7.1f} {m['dd']:5.1f} {m['expo']:5.1f} "
                      f"{m['opened']:6.0f} {m['usd_tp']:7.0f} {m['n_deadline']:4.0f} {m['usd_deadline']:7.0f} {m['n_deep']:4.0f} "
                      f"{m['usd_deep']:7.0f} {m['usd_delisted']:6.0f} {m['unreal']:7.0f} {m['neg']:4.0%} "
                      f"[{m['p5']:.1f}; {m['p95']:.1f}] expo*EW {m['ew_x_expo']:.1f}")

    print("\n== PAIRED (mean diff [95% seed CI] {98.33% seed CI} | time CI on daily diff, %/yr)")
    pairs = [(c, "new180") for c in ("new90", "new60", "new30", "new180_D3")] + \
            [(f"{c}_brk", "new180_brk") for c in ("new90", "new60", "new30", "new180_D3")] + \
            [("new180_brk", "new180"), ("new60_brk", "new60"), ("old", "new180")] + \
            [("new30", "new60"), ("new180_D3", "new60"), ("new180_D3", "new30")]      # added later
    for w in run.WINDOWS:
        for x, y in pairs:
            if not (have(w, x) and have(w, y)):
                continue
            for b in ("pess", "opt"):
                k = "cagr" if w == "full" else "ret"
                d, dd = col(w, x, b, k) - col(w, y, b, k), col(w, x, b, "dd") - col(w, y, b, "dd")
                diff = (book(w, x, b)[0] - book(w, y, b)[0]).mean(0)
                p = {"metric": k, "d": seed_ci(d), "d9833": seed_ci(d, 98.333), "win": int((d > 0).sum()),
                     "dd": seed_ci(dd), "dd9833": seed_ci(dd, 98.333), "time": time_ci(diff), "time9833": time_ci(diff, 98.333)}
                out["paired"][f"{w}|{x}-{y}|{b}"] = p
                print(f"{w:6s}{x + ' - ' + y:28s}{b:5s} d{k} {fmt(p['d'])} {{{p['d9833'][1]:+.1f}; {p['d9833'][2]:+.1f}}} win {p['win']}/20"
                      f" | dDD {fmt(p['dd'])} | time {fmt(p['time'])}")

    print("\n== FULL-PERIOD BOOK, 2026-08-01..12-22 SLICE (deadline can fire)")
    lo, hi = (mk.day(x) - mk.day(run.WINDOWS["full"][0]) for x in run.WINDOWS["oos"])
    for c in run.CONFIGS:
        if have("full", c):
            for b in ("pess", "opt"):
                n = curves("full", c, b)[:, :, 0]
                r = 100 * (n[:, hi] / n[:, lo - 1] - 1)
                dd = np.array([maxdd(q[lo - 1:hi + 1]) for q in n])
                out["oos_slice"][f"{c}|{b}"] = {"ret": float(np.median(r)), "dd": float(np.median(dd)), "per_seed": r.round(2).tolist()}
                base = curves("full", "new180", b)[:, :, 0]
                d = seed_ci(r - 100 * (base[:, hi] / base[:, lo - 1] - 1))
                out["oos_slice"][f"{c}|{b}"]["vs_new180"] = d
                print(f"{c:15s}{b:5s} ret {np.median(r):6.1f} dd {np.median(dd):5.1f}  vs new180 {fmt(d)}")

    print("\n== ALPHA (seed-mean daily return; %/yr, 95% block-bootstrap)")
    for w in run.WINDOWS:
        lo, hi = mk.day(run.WINDOWS[w][0]), mk.day(run.WINDOWS[w][1])
        e, bt, ea = mk.ew(lo, hi), mk.btc_ret(lo, hi), mk.ew(lo, hi, "alive")
        for c in run.CONFIGS:
            if not have(w, c):
                continue
            for b in ("pess", "opt"):
                r, wt = book(w, c, b)
                y = r.mean(0)
                p = alpha(y, [e], (95.0, 100 - 5 / 6))
                p["two_factor"] = alpha(y, [e, bt])
                p["vs_all_pairs"], p["vs_btc"] = alpha(y, [ea]), alpha(y, [bt])
                p["exposure_matched"] = time_ci((r - wt * e).mean(0))
                p["seeds_alpha_pos"] = int(sum(ols(q, [e])[0] > 0 for q in r))
                out["alpha"][f"{w}|{c}|{b}"] = p
                print(f"{w:6s}{c:15s}{b:5s} a {p['alpha']:+6.1f} [{p['ci95'][0]:+.1f}; {p['ci95'][1]:+.1f}] se {p['se']:.1f} "
                      f"b {p['beta'][0]:.2f} R2 {p['r2']:.2f} | 2f a {p['two_factor']['alpha']:+.1f} "
                      f"[{p['two_factor']['ci95'][0]:+.1f}; {p['two_factor']['ci95'][1]:+.1f}] | expo-matched {fmt(p['exposure_matched'])}"
                      + "".join(f" | {k} {p[k]['alpha']:+.1f} [{p[k]['ci95'][0]:+.1f}; {p[k]['ci95'][1]:+.1f}] b {p[k]['beta'][0]:.2f}"
                                for k in ("vs_all_pairs", "vs_btc")) +
                      f" | seeds a>0 {p['seeds_alpha_pos']}/20")
    kill = {b: out["alpha"].get(f"full|new180|{b}", {}).get("ci95") for b in ("pess", "opt")}
    if all(kill.values()):
        out["kill_criterion_met"] = not all(v[0] > 0 for v in kill.values())
        print("KILL CRITERION MET:", out["kill_criterion_met"], kill)

    print("\n== BREAKER ON THE FULL PERIOD (median first freeze, % of hours frozen)")
    for c in run.CONFIGS:
        if c.endswith("_brk") and have("full", c):
            for b in ("pess", "opt"):
                fz = sorted(res[f"full|{c}|{b}|{s}"]["freeze"] or "never" for s in S)
                pc = col("full", c, b, "frozen_pct")
                out["calibration"][f"full|{c}|{b}"] = {"first_freeze_median": fz[len(fz) // 2], "frozen_pct_median": float(np.median(pc))}
                print(f"{c:15s}{b:5s} {fz[len(fz) // 2]} {np.median(pc):.0f}% [{pc.min():.0f}; {pc.max():.0f}]")

    print("\n== CALIBRATION, 2026-09-21..12-22 (real -49.4%, freeze 2026-10-29)")
    for c in run.CONFIGS:
        if not have("book", c):
            continue
        for b in ("pess", "opt"):
            rows = [res[f"book|{c}|{b}|{s}"] for s in S]
            r = np.array([x["ret"] for x in rows])
            fz = sorted(x["freeze"] for x in rows if x.get("freeze"))
            q = {"median": float(np.median(r)), "p5": float(np.percentile(r, 5)), "p95": float(np.percentile(r, 95)),
                 "min": float(r.min()), "gap": float(np.median(r) - REAL_RETURN), "dd": float(np.median([x["dd"] for x in rows])),
                 "opened": float(np.median([x["opened"] for x in rows])), "expo": float(np.median([x["expo"] for x in rows])),
                 "frozen_seeds": len(fz), "freeze_median": fz[len(fz) // 2] if fz else None,
                 "freeze_range": [fz[0], fz[-1]] if fz else None}
            last = sorted(x["freeze_last"] for x in rows if x.get("freeze_last"))
            q["last_freeze_median"] = last[len(last) // 2] if last else None        # added later
            q["last_freeze_range"] = [last[0], last[-1]] if last else None
            q["return_ok"] = q["p5"] <= REAL_RETURN <= q["p95"]
            q["freeze_ok"] = bool(fz) and abs((dt.date.fromisoformat(q["freeze_median"]) - REAL_FREEZE).days) <= 7
            out["calibration"][f"{c}|{b}"] = q
            print(f"{c:15s}{b:5s}", {k: round(v, 1) if isinstance(v, float) else v for k, v in q.items()})
    (HERE / "summary.json").write_text(json.dumps(out, indent=1, default=float))


if __name__ == "__main__":
    main()
