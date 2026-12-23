# Scoreboard

The scoreboard answers one question about the current book: is the strategy making more money than
holding cash, or than holding BTC? It is reporting only. Code: `app/scoreboard.py`, `app/book.py`.

Where to see it: the first panel on the Overview tab, `GET /api/scoreboard`, Telegram `/score`, and
one line in `/summary` and the digest. While the circuit breaker is frozen, a full-width banner on
the dashboard shows the reason and how long it has lasted.

A dash (`null` in the JSON) means "unknown", never zero. If a held coin has no price, every number
that depends on NAV is a dash and the coin is named.

## Numbers

| Number | Meaning |
|---|---|
| NAV | Cash plus the market value of all positions, the same as Total equity. |
| Return | (realized + unrealized since the start) ÷ (starting capital + deposits). A deposit is not a gain. |
| Fees | Sum of the fee on every fill. Already inside realized and unrealized P&L; do not subtract it again. |
| vs cash | The return itself, because cash returns 0%. |
| vs BTC | Our return minus BTC's, in percentage points. BTC gets the same dollars on the same dates: starting capital at the first hourly BTC price of the book (up to about 1 hour after the start), each deposit at the next hourly price. No buying fee is charged to it. |
| Holding the coins | One equal amount into each session's coin at that session's entry price, held until now. It measures money placed in coins, while NAV also includes idle cash, so it is a reference and no difference is shown. One coin without a price makes it a dash, since dropping the coin would flatter the result. |
| Max drawdown | Deepest fall from a peak in hourly mark-to-market equity, deposits removed, with the starting capital as the first point. |
| Sessions older than 30 / 60 / 90 days | Active sessions strictly older than the bound, the capital in them and their unrealized P&L. The groups overlap: a 95-day session is in all three. |
| Closed by deadline | Sessions closed because their time ran out, and their realized P&L. |
| Average capital used | Cost of positions summed over time ÷ equity summed over time. A missing hour keeps the last value. |
| Breaker total | Days frozen since the book started, from the audit rows `circuit` freeze / rearm / reset plus the current state. |
| Missing hours | Finished hours without an equity snapshot. Many missing hours can hide a deeper drawdown. |
| Win-rate | Counts sells only. A losing session that has not sold is not in it, so the open sessions and their unrealized P&L are shown beside it. |

A manual freeze (Telegram `/freeze`) writes the same rows with who did it. One made before this was
added has no row: its time counts while it is active, but not after it is reset.

Not included: an equal-weight basket bought on day one. It needs coin candles that are not cached,
and the panel does not fetch market history on a page load.

## Marking the start of a book

A book starts with the starting capital and no position. Mark it as the last step of a reset, from
the repository root:

```bash
python scripts/mark_book_start.py
python scripts/mark_book_start.py --at 2026-12-24T00:00:00+07:00   # a book already running
```

This adds one audit row (actor `book`, action `start`) with the start time, `ACCOUNT_EQUITY`, the
KSS settings in force and the git commit. The panel then shows the settings the book started with
and what changed since. `heartbeat_url` is left out because it can contain a token.

## Settings changed during a book

Every change of a KSS setting, from the dashboard, the API or autotune, adds one audit row: action
`setting_changed`, the actor, the key, the old and the new value. For `heartbeat_url` the row says
only that it changed. The panel shows how many changes there were since the book started and lists
them with their times; the JSON has them in `book.config_timeline`. Split the measurement at those
times: results before and after a change belong to different settings.

A value that differs from the start without such a row (an edit of `.env`, or a change made before
this was added) is listed as changed at an unknown time. Switches that are not KSS settings
(full-auto, auto-trade, auto-approve, consensus weights) are not in the timeline.

With `--at`, the settings and commit stored are those at the moment you run the script, not those at
the start time. Run it before changing any setting.

A time without an offset is UTC. The script refuses:

- a second row for the same book;
- a start after the book's first fill;
- a start while hourly snapshots still show the earlier book trading (choose a later time).

`--force` overrides these three. A start in the future is always refused.

Without the row, the book starts at its first fill and the settings shown are labelled as current.
A row left over from a deleted book is ignored when the snapshots after it show that other book
trading.
