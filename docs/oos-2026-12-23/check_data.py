"""Dataset facts quoted in report.md: counts, delistings, gaps, 1h-vs-1d agreement.
    python docs/oos-2026-12-23/check_data.py /tmp/oos/market.db
"""
import sqlite3
import sys

H, D = 3_600_000, 86_400_000
FROM, END = 1704067200000, 1797897600000            # 2024-01-01, 2026-12-22
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
db.execute("PRAGMA temp_store=MEMORY")
span = {s: (a, b, n) for s, a, b, n in db.execute(
    "SELECT symbol, MIN(ts), MAX(ts), COUNT(*) FROM candles WHERE interval='1h' AND ts>=? GROUP BY symbol", (FROM,))}
dead = sorted(s for s, (_a, b, _n) in span.items() if b < END + 23 * H)
print("1h pairs since 2024-01-01:", len(span), " bars:", sum(v[2] for v in span.values()))
print("listed after 2024-01-01:", sum(a > FROM for a, _b, _n in span.values()), " ended before the end:", len(dead))
print("alive at each year start:", {y: sum(a <= t <= b for a, b, _ in span.values())
                                    for y, t in (("2024", FROM), ("2025", 1735689600000), ("2026", 1767225600000), ("end", END))})
holes = {s: (b - a) // H + 1 - n for s, (a, b, n) in span.items()}
worst = sorted(((round(100 * h / ((span[s][1] - span[s][0]) / H + 1), 2), h, s) for s, h in holes.items() if h), reverse=True)
print("pairs with missing hours:", len(worst), " total missing:", sum(holes.values()), " worst (%, hours, pair):", worst[:8])
bad = db.execute("""SELECT COUNT(*) FROM candles WHERE interval='1h' AND (low<=0 OR high<low OR close>high*1.0000001
                    OR close<low*0.9999999 OR open>high*1.0000001 OR open<low*0.9999999)""").fetchone()[0]
print("impossible bars:", bad)
diff = tot = 0
for s in span:
    days: dict[int, list] = {}
    for t, h, lo, c in db.execute("SELECT ts, high, low, close FROM candles WHERE symbol=? AND interval='1h' AND ts>=? ORDER BY ts", (s, FROM)):
        r = days.setdefault(t // D * D, [h, lo, c])
        r[0], r[1], r[2] = max(r[0], h), min(r[1], lo), c
    for t, h, lo, c in db.execute("SELECT ts, high, low, close FROM candles WHERE symbol=? AND interval='1d' AND ts>=?", (s, FROM)):
        tot += 1
        diff += t not in days or any(abs(x / y - 1) > 1e-6 for x, y in zip(days[t], (h, lo, c), strict=True))
print(f"days where 1h aggregated != 1d: {diff} of {tot}")
# jumps that look like redenominations rather than trades
jump = [(s, t, c / p) for s in span for (p, c, t) in db.execute(
    "SELECT LAG(close) OVER (ORDER BY ts), open, ts FROM candles WHERE symbol=? AND interval='1h' AND ts>=?", (s, FROM))
    if p and not 0.4 < c / p < 2.5]
print("bar-to-bar jumps beyond x2.5:", [(s, __import__("datetime").datetime.fromtimestamp(t / 1000, __import__("datetime").timezone.utc).strftime("%Y-%m-%d %H"), round(x, 3)) for s, t, x in jump])
