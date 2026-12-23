"""Every number in report.md, from results.json + the daily curves in --work. Rules: preregistration.md.

    python docs/frontier-2026-12-24/analyze.py alternative     # part A on 2024-2025 -> alternative.json
    python docs/frontier-2026-12-24/analyze.py select          # part B grid -> selection.json
    python docs/frontier-2026-12-24/analyze.py final           # everything -> summary.json, tables on stdout
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import frontier_run as fr  # noqa: E402

_s = importlib.util.spec_from_file_location("oos_analyze", HERE.parent / "oos-2026-12-23/analyze.py")
oa = importlib.util.module_from_spec(_s)
_s.loader.exec_module(oa)
RES = json.loads((HERE / "results.json").read_text())
WORK = Path("/tmp/frontier")
S = range(fr.SEEDS)
SEL, HOLD = (f"{a}..{b}" for a, b in (fr.SEL, fr.HOLD))
MAX_DD = 40.0


def col(w, c, b, k) -> np.ndarray:
    return np.array([RES[f"{w}|{c}|{b}|{s}"][k] for s in S], float)


def daily(w, c, b) -> np.ndarray:
    return np.stack([np.load(WORK / "daily" / f"{w}_{c}_{b}_{s}.npy") for s in S]).astype(np.float64)


def book_ret(w, c, b) -> np.ndarray:
    """Seed-mean daily return."""
    nav = daily(w, c, b)[:, :, 0]
    nav = np.concatenate([np.full((len(nav), 1), fr.oos.CAPITAL), nav], axis=1)
    return (nav[:, 1:] / nav[:, :-1] - 1).mean(0)


def level(w, c, b) -> dict:
    r = col(w, c, b, "ret")
    out = {k: round(float(np.median(col(w, c, b, k))), 1) for k in
           ("ret", "dd", "worst_q", "expo", "frozen_pct", "n_freezes", "opened", "n_deadline")}
    return out | {"lose": round(100 * float((r < 0).mean())), "p5": round(float(np.percentile(r, 5)), 1),
                  "p95": round(float(np.percentile(r, 95)), 1),
                  "frozen_end": round(100 * float(col(w, c, b, "frozen_end").mean()))}


def paired(w, x, y, b) -> dict:
    d = {k: oa.seed_ci(col(w, x, b, k) - col(w, y, b, k)) for k in ("ret", "dd", "worst_q")}
    return d | {"time": oa.time_ci(book_ret(w, x, b) - book_ret(w, y, b))}


def show(w, cs) -> dict:
    out = {}
    print(f"\n== {w}: median ret% / DD% / worst quarter% / exposure% / frozen% of hours / freezes / opened / "
          "deadline exits / losing seeds% / [5;95] / frozen at end%")
    for c in cs:
        for b in fr.BOUNDS:
            m = out[f"{c}|{b}"] = level(w, c, b)
            print(f"{c:14s}{b:5s}{m['ret']:7.1f}{m['dd']:6.1f}{m['worst_q']:7.1f}{m['expo']:6.1f}{m['frozen_pct']:6.1f}"
                  f"{m['n_freezes']:5.0f}{m['opened']:7.0f}{m['n_deadline']:6.0f}{m['lose']:5d}  "
                  f"[{m['p5']:.1f}; {m['p95']:.1f}]{m['frozen_end']:5d}")
    return out


def alternative() -> None:
    show(SEL, fr.PART_A)
    rows = []
    for p in fr.ALTERNATIVES:
        m = [level(SEL, fr.name(30, d, p), "pess") for d in (180, 60)]
        rows.append({"policy": p, "score": float(np.mean([x["ret"] for x in m])), "dd": [x["dd"] for x in m],
                     "ok": all(x["dd"] <= MAX_DD for x in m)})
    pool = [r for r in rows if r["ok"]] or rows
    best = max(pool, key=lambda r: (r["score"], -float(np.mean(r["dd"]))))
    (HERE / "alternative.json").write_text(json.dumps({"chosen": best["policy"], "constraint_met": best["ok"], "table": rows}, indent=1))
    print(json.dumps(rows, indent=0), "\nCHOSEN", best)


def grid() -> list[str]:
    alt = json.loads((HERE / "alternative.json").read_text())["chosen"]
    return [fr.name(c, d, p) for p in ("A0", alt) for c in fr.COVERAGES for d in fr.DEADLINES]


def select() -> None:
    g = grid()
    lv = show(SEL, g)
    ok = {c: lv[f"{c}|pess"]["dd"] <= MAX_DD and lv[f"{c}|pess"]["lose"] < 50 for c in g}
    med = {c: float(np.median(col(SEL, c, "pess", "ret"))) for c in g}      # unrounded for ranking
    order = sorted(g, key=lambda c: (not ok[c], -med[c]))
    top = order[:3]
    (HERE / "selection.json").write_text(json.dumps(
        {"top3": top, "constraint_met": [ok[c] for c in top], "n_eligible": sum(ok.values()), "n_grid": len(g),
         "ranking": [{"config": c, "eligible": ok[c], **{k: lv[f"{c}|pess"][k] for k in ("ret", "dd", "lose", "worst_q")},
                      "ret_opt": lv[f"{c}|opt"]["ret"]} for c in order]}, indent=1))
    print("\neligible", sum(ok.values()), "of", len(g), "TOP3", top)


def bench(mk, a, b) -> dict:
    lo, hi = mk.day(a), mk.day(b)
    e, t = mk.ew(lo, hi), mk.btc_ret(lo, hi)
    cum = [np.concatenate([[1], np.cumprod(1 + x)]) for x in (t, e)]
    return {"btc": 100 * (cum[0][-1] - 1), "btc_dd": oa.maxdd(cum[0]), "ew": 100 * (cum[1][-1] - 1),
            "ew_dd": oa.maxdd(cum[1]), "ew_monthly": mk.ew_monthly(lo, hi)}


def final() -> None:
    sel = fr.selection()
    top, out = sel["top3"], {"selection": sel}
    mk = oa.Market(Path("/tmp/oos"))
    wins = {"sel": fr.SEL, "hold": fr.HOLD, "y2024": ("2024-01-01", "2024-12-31"), "y2025": ("2025-01-01", "2025-12-31")}
    out["bench"] = {k: {x: round(float(y), 1) for x, y in bench(mk, *v).items()} for k, v in wins.items()}
    print("BENCH", json.dumps(out["bench"], indent=0))
    held = list(dict.fromkeys([*top, *fr.BASELINES]))
    out["sel"] = show(SEL, list(dict.fromkeys([*fr.PART_A, *grid()])))
    out["hold"] = show(HOLD, list(dict.fromkeys([*fr.PART_A, *top])))
    for y in ("y2024", "y2025"):
        out[y] = show("..".join(wins[y]), held)

    def f(t):
        return oa.fmt(t)

    print("\n== PART A: policy - A0 | A0 - A1 (mean diff, 95% seed CI | time CI %/yr)")
    out["A"] = {}
    for d in (180, 60):
        a0 = fr.name(30, d, "A0")
        for p in fr.ALTERNATIVES:
            for w in (SEL, HOLD):
                for b in fr.BOUNDS:
                    q = out["A"][f"{d}|{p}|{w[:4]}|{b}"] = paired(w, fr.name(30, d, p), a0, b)
                    print(f"d{d:<4}{p + '-A0':10s}{w[:4]} {b:5s} ret {f(q['ret'])} | DD {f(q['dd'])} | "
                          f"worstQ {f(q['worst_q'])} | time {f(q['time'])}")
    print("\n== DOMINANCE over A0")
    out["dominance"] = {}
    for p in fr.ALTERNATIVES:
        for d in (180, 60):
            qs = {(w, b): out["A"][f"{d}|{p}|{w[:4]}|{b}"] for w in (SEL, HOLD) for b in fr.BOUNDS}
            r_ok = all(q["ret"][0] >= 0 for q in qs.values())
            d_ok = all(q["dd"][0] <= 0 for q in qs.values())
            diff = any(q["ret"][0] or q["dd"][0] for q in qs.values())
            seed = all(qs[w, b]["ret"][1] > 0 or qs[w, b]["dd"][2] < 0 for w in (SEL, HOLD) for b in fr.BOUNDS)
            tm = all(q["ret"][1] > 0 and q["time"][1] > 0 for q in qs.values())
            v = out["dominance"][f"{p}|{d}"] = {"dominates": r_ok and d_ok and diff, "ret_ok": r_ok, "dd_ok": d_ok, "seed_ci": seed, "time_ci": tm}
            print(p, d, v)
    print("\n== BREAKER vs NONE (A0 - A1): protects capital? costs return?")
    for d in (180, 60):
        for w in (SEL, HOLD):
            for b in fr.BOUNDS:
                q = out["A"][f"{d}|A1|{w[:4]}|{b}"]
                print(d, w[:4], b, "DD(A0)<DD(A1):", q["dd"][1] > 0, " ret(A0)<ret(A1):", q["ret"][1] > 0, " ret(A0)>ret(A1):", q["ret"][2] < 0)

    print("\n== PART B on the holdout: survival rule (pessimistic)")
    lo, hi = mk.day(fr.HOLD[0]), mk.day(fr.HOLD[1])
    bt = mk.btc_ret(lo, hi)
    out["B"] = {}
    for c in held:
        for b in fr.BOUNDS:
            y, med = book_ret(HOLD, c, b), float(np.median(col(HOLD, c, b, "ret")))
            cash, vb = oa.time_ci(y), oa.time_ci(y - bt)
            r = out["B"][f"{c}|{b}"] = {"ret": med, "seed": oa.seed_ci(col(HOLD, c, b, "ret")), "vs_cash": cash, "vs_btc": vb,
                                        "pos": med > 0, "beats_btc": med > out["bench"]["hold"]["btc"], "ci_cash_above_0": cash[1] > 0}
            r["survives"] = r["pos"] and r["beats_btc"] and r["ci_cash_above_0"]
            sc = oa.time_ci(book_ret(SEL, c, b))
            r["sel_vs_cash"] = sc
            print(f"{c:14s}{b:5s} ret {med:.1f} seed {f(r['seed'])} vs cash {f(cash)} vs BTC {f(vb)} "
                  f"pos {r['pos']} beats {r['beats_btc']} CI {r['ci_cash_above_0']} SURVIVES {r['survives']} | 2024-25 vs cash {f(sc)}")

    print("\n== PART B: paired against the running configuration")
    out["Bpair"] = {}
    for w in (SEL, HOLD):
        for c in held:
            for ref in fr.BASELINES:
                if c != ref:
                    for b in fr.BOUNDS:
                        q = out["Bpair"][f"{w[:4]}|{c}-{ref}|{b}"] = paired(w, c, ref, b)
                        print(f"{w[:4]} {c}-{ref} {b:5s} ret {f(q['ret'])} | DD {f(q['dd'])} | time {f(q['time'])}")

    print("\n== PART C: running book, 12 start dates; day 28 / 56")
    out["C"] = {}
    ks = {"nav": 0, "deployed": 2, "open_n": 3, "old30": 4, "opened": 6, "closed": 7}
    wk = [w for w in {k.split("|")[0] for k in RES} if w[8:10] == "23"]
    wk.sort()
    arr = {w: np.concatenate([daily(w, fr.BASELINES[0], b) for b in fr.BOUNDS]) for w in wk}
    if wk:
        for day in (28, 56):
            rows = {}
            for w in wk:
                a = arr[w][:, day - 1]
                v = {k: a[:, i] for k, i in ks.items()}
                v["ret"] = 100 * (v["nav"] / fr.oos.CAPITAL - 1)
                v["cash_pct"] = 100 * (1 - a[:, 1] / a[:, 0])
                v["old30_pct"] = 100 * v["old30"] / np.maximum(1, v["open_n"])
                v["frozen"] = a[:, 5]
                rows[w] = v
            for k in ("ret", "deployed", "cash_pct", "open_n", "old30_pct", "opened", "closed", "frozen"):
                m = np.concatenate([rows[w][k] for w in wk])
                per = [float(np.median(rows[w][k]) if k != "frozen" else rows[w][k].mean()) for w in wk]
                q = out["C"][f"{day}|{k}"] = {"p5": float(np.percentile(m, 5)), "p50": float(np.median(m)), "p95": float(np.percentile(m, 95)),
                                              "mean": float(m.mean()), "by_start": dict(zip([w[:10] for w in wk], [round(x, 1) for x in per], strict=True))}
                print(day, k, {x: round(y, 1) if isinstance(y, float) else y for x, y in q.items()})
        fz, per = [], {}
        for w in wk:
            d0 = np.datetime64(w[:10])
            days = [int((np.datetime64(f0) - d0).astype(int)) + 1 if (f0 := RES[f"{w}|{fr.BASELINES[0]}|{b}|{s}"]["freeze"]) else 999
                    for b in fr.BOUNDS for s in S]
            fz += days
            per[w[:10]] = [round(100 * np.mean([x <= 56 for x in days])), float(np.median(days))]
        fz = np.array(fz)
        out["C"]["first_freeze"] = {"by28": float((fz <= 28).mean()), "by56": float((fz <= 56).mean()),
                                    "median_day_if_frozen": float(np.median(fz[fz <= 56])) if (fz <= 56).any() else None,
                                    "by_start_pct_and_median_day": per}
        print("first freeze", out["C"]["first_freeze"])
    out["later"] = later(mk, held, wk, arr)
    (HERE / "summary.json").write_text(json.dumps(out, indent=1, default=float))


def later(mk, held, wk, arr) -> dict:
    """ADDED AFTER the holdout was seen; no decision rule uses it."""
    out = {}
    print("\n== ADDED LATER: deadline 60 - 180 without a breaker / with it")
    for w in (SEL, HOLD):
        for p in ("A1", "A0"):
            for b in fr.BOUNDS:
                q = out[f"{w[:4]}|60-180|{p}|{b}"] = paired(w, fr.name(30, 60, p), fr.name(30, 180, p), b)
                print(w[:4], p, b, "ret", oa.fmt(q["ret"]), "| DD", oa.fmt(q["dd"]))
    print("== ADDED LATER: exposure. Basket return on the same coin weight; book minus that, %/yr, time CI")
    for w, span in ((SEL, fr.SEL), (HOLD, fr.HOLD)):
        e = mk.ew(mk.day(span[0]), mk.day(span[1]))
        for c in held:
            for b in fr.BOUNDS:
                d = daily(w, c, b)
                wt = np.concatenate([np.zeros((len(d), 1)), d[:, :-1, 1] / d[:, :-1, 0]], axis=1).mean(0)
                q = out[f"{w[:4]}|expo|{c}|{b}"] = {"ret_per_100_expo": float(np.median(col(w, c, b, "ret")) / wt.mean()),
                                                     "vs_basket_same_weight": oa.time_ci(book_ret(w, c, b) - wt * e)}
                print(w[:4], f"{c:14s}{b:5s} median ret / mean weight {q['ret_per_100_expo']:.0f}  vs basket {oa.fmt(q['vs_basket_same_weight'])}")
    print("== ADDED LATER: part C, book vs market over the same days (median of 40 runs per start)")
    for n in (28, 56):
        x, xb, y, sd = [], [], [], []
        for w in wk:
            lo = mk.day(w[:10])
            x.append(100 * (np.prod(1 + mk.ew(lo, lo + n - 1)) - 1))
            xb.append(100 * (np.prod(1 + mk.btc_ret(lo, lo + n - 1)) - 1))
            r = 100 * (arr[w][:, n - 1, 0] / fr.oos.CAPITAL - 1)
            y.append(float(np.median(r)))
            sd.append(float(r.std()))
            print(n, w[:10], f"basket {x[-1]:.1f} BTC {xb[-1]:.1f} book {y[-1]:.1f} [{np.percentile(r, 5):.1f}; {np.percentile(r, 95):.1f}]")
        k = np.polyfit(x, y, 1)
        res = np.array(y) - np.polyval(k, x)
        out[f"C{n}"] = {"slope": k[0], "intercept": k[1], "resid_sd": float(res.std(ddof=2)), "corr": float(np.corrcoef(x, y)[0, 1]),
                        "corr_btc": float(np.corrcoef(xb, y)[0, 1]), "within_start_sd": float(np.mean(sd))}
        kb = np.polyfit(xb, y, 1)
        out[f"C{n}"] |= {"btc_slope": kb[0], "btc_intercept": kb[1],
                         "btc_resid_sd": float((np.array(y) - np.polyval(kb, xb)).std(ddof=2))}
        print(n, {a: round(float(v), 2) for a, v in out[f"C{n}"].items()})
    print("max sessions open at any day end:", int(max(a[:, :, 3].max() for a in arr.values())),
          "| 95th pct of the 56-day max:", float(np.percentile(np.concatenate([a[:, :, 3].max(1) for a in arr.values()]), 95)))
    print("open sessions day 7: ", np.percentile(np.concatenate([a[:, 6, 3] for a in arr.values()]), [5, 50, 95]))
    z = {n: np.concatenate([a[:, n - 1] for a in arr.values()]) for n in (28, 56)}
    for n, a in z.items():
        r = 100 * (a[:, 0] / fr.oos.CAPITAL - 1)
        full = a[:, 1] / a[:, 0] > 0.9
        print(n, "share with <10% cash", round(float(full.mean()), 2), "their median ret", round(float(np.median(r[full])), 1),
              "| corr(ret, deployed)", round(float(np.corrcoef(r, a[:, 2])[0, 1]), 2))
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("alternative", "select", "final"))
    globals()[ap.parse_args().what]()
