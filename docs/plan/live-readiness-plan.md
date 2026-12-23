# LIVE-readiness plan — maker execution, order-status tracking, 5m, rate-limit safety

**Created:** 2026-06-14 · **Branch:** `telegram-notify` (or a new `live-readiness`) · **Status:** PLANNED, not started.
Goal: make the live execution path (currently SHIPPED OFF — `LIVE_TRADING=false`, paper everywhere)
production-ready so flipping `LIVE_TRADING=true` is safe. The user wants KSS/OPUS orders to be
**maker** (fee/slippage optimisation) and to trade **5m candles**.

## Grounded facts (verified against the live Binance API 2026-06-14 — do NOT re-research)
- **Rate limits:** REQUEST_WEIGHT **6000/min (per IP)**; ORDERS **100/10s + 200k/day (per account)**;
  RAW_REQUESTS 300k/5min. Response header `X-MBX-USED-WEIGHT-1M` reports usage. HTTP **429** = rate
  limited (honor `Retry-After`); **418** = IP banned.
- **Order types (SOLUSDT):** LIMIT, **LIMIT_MAKER**, MARKET, STOP_LOSS, STOP_LOSS_LIMIT, TAKE_PROFIT,
  TAKE_PROFIT_LIMIT. `LIMIT_MAKER` = post-only; **REJECTED (-2010) if it would cross the book** (i.e. if
  it would be a taker). ccxt: `create_order(pair,'limit',side,qty,price,{'postOnly':True})`.
- **Filters (per symbol, from exchangeInfo):** PRICE_FILTER `tickSize` (e.g. 0.01 → round price);
  LOT_SIZE `stepSize`/`minQty` (e.g. 0.001 → round qty); NOTIONAL `minNotional` (e.g. $5);
  PERCENT_PRICE_BY_SIDE (order price must be within 0.5×–2× of the 5-min avg).
- **Fee reality:** Binance Spot **VIP 0: maker == taker == 0.10%** (equal!). Maker is cheaper only at
  **VIP 1+** or paying fees in **BNB** (−25%, applies to both). BUT maker **always saves the spread/
  slippage** (app models `slippage_pct=0.05%`) — that is the real VIP-0 win, biggest on small alts.
- **Klines:** max **1000 candles/request**. 5m = 288 bars/day; the scanner already maps timeframes
  (`5m:288`). A 365-day lookback at 5m = ~105k bars → impossible without pagination.

## Current code gaps (the "order status" problem)
- `app/execution.py:place_live_order` ASSUMES immediate fill: `filled = order.get("filled") or amount`
  → a resting maker order (`status=NEW, filled=0`) is recorded as a **phantom full fill**. Hard blocker.
- The app's model is **synchronous "wait until market reaches the limit, then place a (marketable) order"**
  (`orders.auto_fill_due_orders` fires when `market<=limit` for BUY). That is INCOMPATIBLE with maker:
  by the time market==limit, a buy at the limit crosses → LIMIT_MAKER rejected.
  → **Maker requires the inverse model: place the resting LIMIT_MAKER ON THE EXCHANGE in advance
  (below market) and let the exchange fill it when price dips, then RECONCILE the fill.** This is the
  central architectural shift for live mode (paper stays synchronous/simulated).

## Design decisions
1. **Maker only for entries + take-profit; risk exits stay taker (MARKET).** DCA buys + TP sells →
   `LIMIT_MAKER`. **Stop-loss / trailing / OPUS-close / deadline → MARKET** (speed > fee; a maker
   stop can fail to fill in a fast drop and trap a loss). Honors [[drawdown-exit-deadlock]] (never
   slow a risk exit).
2. **Async live order lifecycle.** Live KSS waves + TP are placed as resting exchange orders; a new
   reconciliation step polls/streams status and applies the Fill + Position update ONLY on real fill
   (NEW→PARTIALLY_FILLED→FILLED). Paper path unchanged (synchronous simulated fill).
3. **Testnet first.** Validate the whole live path on Binance Spot **testnet**
   (`https://testnet.binance.vision`, ccxt `set_sandbox_mode(True)`) before any real key.
4. **Filter compliance** at placement: round price→tickSize, qty→stepSize, enforce minNotional,
   clamp to PERCENT_PRICE_BY_SIDE — reject/skip if impossible.
5. **Rate-limit guard:** keep ccxt `enableRateLimit`; additionally read `X-MBX-USED-WEIGHT-1M`, back
   off above ~80% of 6000; on 429 sleep `Retry-After`; on 418 halt live + alert. Prefer the user-data
   **WebSocket** (`executionReport`) for fills over polling `fetch_order` (weight 4 each) to save weight.
6. **5m:** paginate klines (>1000 → multiple requests), cap lookback for intraday (e.g. 7–14 days),
   set `scan_interval_min ≤ 5`.

## Plans.md task ledger (harness)
Spec delta: this doc is the product contract for live-readiness (repo has no root spec.md).
Precedence: this spec > Plans table.

| Task | Content | DoD | Depends | Status |
|------|---------|-----|---------|--------|
| 1.1 | Fix `place_live_order` phantom-fill: return real `status`/`filled`/`average`; never invent a fill `[tdd:required]` | resting/NEW order returns filled=0, not amount | - | **cc:DONE 2026-06-15** (paper-safe) |
| 1.2 | Exchange-filter helper: round price→tickSize, qty→stepSize, enforce minNotional + PERCENT_PRICE `[tdd:required]` | unit tests vs real SOLUSDT filters pass | 1.1 | **cc:DONE 2026-06-15** (`execution.round_to_filters`) |
| 1.3 | Maker placement: `postOnly`/LIMIT_MAKER for entry+TP; MARKET for SL/trailing/close; handle -2010 REJECTED `[tdd:required]` | maker path sets LIMIT_MAKER; risk exits stay MARKET | 1.1 | **cc:DONE 2026-06-15** — `order_placement`/`is_post_only_reject`/`filters_from_market`; LIMIT→postOnly+filter-rounded, MARKET stays taker; -2010→`status='rejected'`; 8 tests. TP→maker waits on 1.5 (TP is still a MARKET order) |
| 1.4 | Async order tracking: persist exchange order id + status on KssWave/PendingOrder; a `reconcile_live_orders()` scheduler step applies Fills on FILLED/PARTIAL `[tdd:required]` | a NEW→FILLED transition creates exactly one Fill + Position update | 1.1,1.3 | **cc:DONE 2026-06-15** — columns paper-safe via `_ADDED_COLUMNS`; `reconcile_live_orders()` gated by `live_enabled()`; 8 tests |
| 1.5 | Live KSS/OPUS model shift: in live mode place resting waves/TP in advance (not "wait-then-market"); cancel+replace on avg/target change `[tdd:required]` | live wave rests on exchange; paper unchanged | 1.4 | **cc:DONE 2026-08-25** — `orders.sync_resting_orders` (waves) + `kss.service.sync_resting_tp` (TP follows avg); gated by `resting_model_active()` = live AND `maker_orders`; 32 tests |
| 1.6 | Rate-limit guard: read X-MBX-USED-WEIGHT-1M + backoff; 429 honor Retry-After; 418 → halt live + alert `[tdd:required]` | guard backs off; 418 stops live | 1.1 | **cc:DONE 2026-06-15** (`used_weight_from_headers`/`weight_backoff_seconds`/`classify_rate_error`) |
| 1.7 | 5m support: kline pagination (>1000), intraday lookback cap, scan_interval≤5 config `[tdd:required]` | 7-day 5m fetch returns >1000 bars via pagination | - | cc:TODO (touches shared candle path — deferred for paper safety) |
| 1.8 | Testnet harness: `set_sandbox_mode`, `live_use_testnet` flag; end-to-end place→fill→reconcile on testnet `[tdd:skip:manual-testnet]` | full round-trip works on testnet | 1.1-1.6 | **cc:PARTIAL** — flag + `set_sandbox_mode` wired in `_client`; manual testnet e2e pending |
| 1.9 | Config + UI knobs: `maker_orders`, `order_fill_timeout_sec`, `live_use_testnet`, BNB-fee note; Strategy-tab exposure `[tdd:skip:server-render]` | knobs load + persist | 1.3,1.7 | **cc:DONE 2026-06-15** — Strategy-tab "Thực thi LIVE (maker)" subform; persisted via `KSS_SETTING_FIELDS`+`_to_bool`; 3 tests |
| 1.10 | Security pass on the live path (keys never logged, idempotent placement, no double-fill) `[tdd:skip:review-only]` | no findings | 1.5 | **cc:DONE 2026-06-15** (review below) |

**Sequencing:** 1.1 → (1.2,1.3,1.6,1.7 parallel) → 1.4 → 1.5 → 1.8 → 1.9 → 1.10.
Build with Karpathy discipline; commit per task at green. LIVE_TRADING stays OFF until 1.8 passes on testnet.

## Team validation (manual-pass — subagents not used)
`team_validation_mode: manual-pass`
- **Product:** delivers maker entry/TP + 5m + safe live; matches the user's "ready for LIVE" intent. ✔
- **Architecture:** the sync→async shift is the real cost; isolate it to live mode (paper untouched).
  Reuse the existing approval queue + circuit breaker + notional cap; only the execution+reconcile layer changes. ✔
- **Security:** real money — keys via SecretStr (never logged, already enforced); placement must be
  idempotent (no double-order on retry); reconciliation must not double-count a fill. Formal pass = 1.10. ✔
- **QA:** every code task `[tdd:required]`; testnet (1.8) is the integration gate before real funds. Lint=ruff. ✔
- **Skeptic:** biggest risk = the async order model + partial fills + maker rejections under live latency;
  testnet-first mitigates. Fee win at VIP0 is slippage-only — set expectations. Maker DCA may rest unfilled
  if price never dips (same as today's limit behavior). ✔

## Open questions for the user (resolve before building 1.5/1.9)
- Maker entries that never fill (price never dips to the wave): leave resting indefinitely, or a
  `order_fill_timeout` then cancel? (DCA usually wants to keep waiting.)
- TP as a resting maker placed in advance (ties up inventory, must cancel+replace as avg moves) vs a
  trigger-then-place maker? Recommend resting-in-advance with cancel+replace.
- VIP tier / paying fees in BNB? (decides whether maker actually lowers FEE vs only slippage.)
- Testnet API keys available, or validate logic-only first?

## Progress — 2026-06-15 (paper-safe subset shipped)
Executed only the tasks that cannot affect the running PAPER app (additive helpers / live-path-only
code / config). Full `tests/app/` stayed green (498 passed, 2 skipped); 11 new unit tests in
`tests/app/test_execution_live.py`.
- **1.1 done** — `place_live_order` now returns the true `status`/`filled`/`average` (no phantom
  full-fill). A resting order → `filled=0`; `_live_execute` already raises "no fill price" on that
  (safe interim until 1.4). Live-path only; paper `_paper_execute` untouched.
- **1.2 done** — `execution.round_to_filters(price, qty, filters, ref_price)` (Decimal-based tick/step
  rounding + minQty/minNotional/PERCENT_PRICE checks). Pure; not wired into paper.
- **1.6 done** — `used_weight_from_headers`, `weight_backoff_seconds`, `classify_rate_error` (429→retry
  Retry-After, 418→halt). Pure helpers; wiring into the live client loop happens with 1.4/1.5.
- **1.8/1.9 partial** — config knobs `maker_orders`, `order_fill_timeout_sec`, `live_use_testnet` added
  (default safe/off); `_client()` calls `set_sandbox_mode(True)` when `live_use_testnet`. UI exposure +
  testnet e2e pending.

**Deferred (NOT paper-safe now):** 1.3 (maker placement — low value without 1.4), 1.4 (async tracking —
needs new DB columns on KssWave/PendingOrder = a migration on the live paper DB), 1.5 (live resting
model — biggest), 1.7 (5m — touches the shared candle-fetch path; risk to the paper scanner).
LIVE_TRADING stays OFF.

## 1.10 — Live-path security review (2026-06-15, read-only)
- ✅ **Secrets never logged.** `live_api_key/secret` are `SecretStr`; `_secret()` extracts only at the
  call site; the single `logger.info` in `place_live_order` emits side/qty/pair/avg/status/exch-id —
  never the key/secret. `_client` logs nothing.
- ✅ **No silent paper fallback.** `place_live_order` raises on any exchange error; `_live_execute`
  never falls back to a paper fill — a live failure surfaces instead of being masked.
- ✅ **BUY re-gated, SELL never gated.** `_live_execute` re-checks the breaker freeze + `live_max_order_notional`
  on BUY; SELL exits are never blocked (drawdown-exit invariant).
- ✅ **Phantom double-count fixed (1.1).** Resting orders are no longer recorded as full fills.
- ✅ **RESOLVED 2026-06-15 (1.10 follow-up) — placement now idempotent.** `execution.client_order_id(id)`
  = deterministic `fm-{PendingOrder.id}`; `place_live_order` sends it as `clientOrderId` and, on a
  Binance 'Duplicate order' rejection (a retry after a lost response), recovers the existing order via
  `_fetch_by_client_id` instead of double-placing. Also tightened `is_post_only_reject` to match the
  post-only *message* (not the bare `-2010` code, which Binance reuses for duplicate/insufficient-balance).
- ⚠️ **FINDING — no fill reconciliation yet.** With 1.1, a resting maker order raises "no fill price"
  (safe), but live maker is **not usable** until async reconcile (1.4) exists. Keep `LIVE_TRADING=false`.
- **Conclusion:** the live path is SAFE while OFF. The two ⚠️ items (idempotency, reconciliation) are
  the blockers to turning it on — tracked as 1.4/1.5; revisit 1.10 after those land.

## Progress — 2026-06-15 (1.4 async order tracking SHIPPED, paper-safe)
Built on `kss-capital-auto-sizing`; paper unaffected (everything gated by `execution.live_enabled()`).
Full `tests/app/` = **507 passed / 2 skipped** (was 498); 8 new tests in `tests/app/test_reconcile_live.py`.
- **Columns** `exchange_order_id` + `exchange_status` added to `PendingOrder` **and** `KssWave`
  (models + `to_dict`), registered in `db.py:_ADDED_COLUMNS` as nullable `VARCHAR` → idempotent
  ALTER on the existing paper DB (verified: adds on an old-schema table, second pass is a no-op,
  existing rows keep NULL). KssWave columns are for 1.5's resting model; reconcile keys off PendingOrder.
- **`execution.fetch_live_order(pair, order_id)`** — normalised `{status, filled, average, fee, raw_id}`
  (ccxt `fetch_order`); cumulative `filled`; never logs the secret.
- **`orders.reconcile_live_orders(db)`** — no-op unless `live_enabled()`. Polls every PendingOrder with
  `exchange_order_id` set and a non-terminal `exchange_status`; books the **delta** between the venue's
  cumulative `filled` and the qty already recorded as Fills (idempotency key = `sum(Fill.quantity)` for
  that order) → one NEW→FILLED = exactly one Fill + `_update_position`; partials accumulate; re-run = 0.
  Fires the KSS fill hook + `notify.fill_alert` on the booked delta; marks the order EXECUTED on a
  terminal+filled status. **Not gated by the breaker** (records a real fill, like a SELL exit — never blocked).
- **Wiring:** `_live_execute` now stamps `exchange_order_id`/`exchange_status` after placement so a
  later partial completes via reconcile; `scheduler.run_cycle` calls `reconcile_live_orders` FIRST
  (before TP/scan) so positions reflect reality; `reconciled` count added to the cycle audit + summary.
- **NOT yet wired:** placing a resting maker order without raising on filled=0 is **1.5** — until then a
  resting order still raises "no fill price" in `_live_execute` (safe). `LIVE_TRADING` stays OFF.
- **NEXT = 1.3** maker placement, then 1.5 resting model.

## Progress — 2026-06-15 (1.3 maker placement SHIPPED, paper-safe)
Execution-layer only; paper unaffected (place_live_order runs only via `_live_execute`, which is
live-gated). Full `tests/app/` = **515 passed / 2 skipped**; 8 new tests in `test_execution_live.py`.
- **`execution.order_placement(order_type, maker_orders)`** → `(ccxt_type, params)`: MARKET → taker
  market (risk exits never slowed); LIMIT → post-only `{"postOnly": True}` (Binance LIMIT_MAKER) when
  `maker_orders` on, else plain limit. Pure.
- **`execution.is_post_only_reject(exc)`** — detects Binance `-2010`/"would immediately match"/ccxt
  `OrderImmediatelyFillable`.
- **`execution.filters_from_market(market)`** (+ `_market_filters(ex, pair)` live wrapper) — extracts
  tick/step/minQty/minNotional/PERCENT from a ccxt market (raw `info.filters` first, ccxt `limits`
  fallback). Pure.
- **`place_live_order(..., maker_orders=None)`** — defaults to `settings.maker_orders`. Maker LIMIT is
  rounded through `round_to_filters` then placed `postOnly`; a `-2010` reject returns a structured
  `{status:'rejected', quantity:0, price:0}` (the 1.5 resting model cancels+replaces lower) instead of
  raising. **Maker-OFF path is byte-identical to before** (no params, no market() call) so the 1.1
  tests are untouched. `_live_execute` already passes `order.order_type` → maker flows through config,
  no caller change.
- **Scope note:** this makes **DCA entries** maker. **TP is still a MARKET order** in the strategy
  queue (`pyramid.check_tp` → order_type=MARKET); converting TP to a *resting* LIMIT_MAKER is **1.5**.
  Risk exits (SL/trailing/deadline/OPUS-close) stay MARKET by design.
- **NEXT = 1.5** live resting model (largest): place KSS waves (+ TP as resting LIMIT_MAKER) in advance,
  drop wait-then-market, cancel+replace on avg/target change. Paper stays synchronous.

## Progress — 2026-06-15 (1.10 follow-up: idempotent clientOrderId)
Execution-layer only; paper unaffected. Full `tests/app/` = **522 passed / 2 skipped**; 4 new tests in
`test_execution_live.py` (+2 golive stubs updated for the new kwarg).
- **`execution.client_order_id(order_id)`** → deterministic `fm-{id}` (Binance-legal, ≤36 chars).
- **`place_live_order(..., client_order_id=None)`** sends it as `clientOrderId` (merged with any postOnly).
  On a 'Duplicate order' reject (retry after a lost response) it recovers the existing order via
  `_fetch_by_client_id(ex, pair, cid)` rather than placing a second one. `_live_execute` passes
  `client_order_id=client_order_id(order.id)`.
- **`is_duplicate_client_order(exc)`** classifier; **`is_post_only_reject`** tightened to the post-only
  *message* only (the bare `-2010` code is shared by duplicate + insufficient-balance — must not be read
  as a cross). Closes the last open 1.10 security finding.
- **NEXT = 1.5** live resting model (largest) → 1.7 5m (optional) → 1.8 testnet e2e (needs keys).

## Next session — build order to a working testnet (2026-06-15)
Validation vehicle is the **live testnet instance** (`D:\FINDMY-live` @ branch `live`, port 8001) from
the dual-instance harness (`docs/dual-instance.md`). All code is built on `dev`/feature branches in the
paper worktree, unit-tested (paper unaffected — everything is gated by `execution.live_enabled()`),
merged to `live`, then run on testnet. Build order:

1. **1.4 Async order tracking (DO FIRST, foundation).** Add `exchange_order_id` + `exchange_status`
   columns to `KssWave` & `PendingOrder` — register them in `app/db.py:_ADDED_COLUMNS` (idempotent
   ALTER → paper-safe). New scheduler step `reconcile_live_orders(db)` that runs **only when
   `live_enabled()`**: poll `fetch_order` (or user-data WS later), and on `NEW→PARTIAL→FILLED` create
   **exactly one** Fill + Position update (idempotent via the exchange order id). Test: one transition =
   one Fill.
2. **1.3 Maker placement.** In `execution.place_live_order`: entry + TP → `LIMIT_MAKER` (postOnly);
   SL/trailing/close → MARKET; handle `-2010` rejected. Round price/qty through the existing
   `execution.round_to_filters` first.
3. **1.5 Live resting model** (largest). In live mode, place KSS waves + TP as resting exchange orders
   in advance (drop wait-then-market); cancel+replace on avg/target change. Paper stays synchronous.
4. **1.10 follow-ups** after 1.5: deterministic `clientOrderId` from `PendingOrder.id` (idempotent
   placement) — the open finding.
5. **1.7 5m** (optional, can come after the testnet round-trip is green): paginate klines >1000 +
   intraday lookback cap + `scan_interval_min ≤ 5`.

**Decisions needed before 1.5 (recommended defaults — confirm with user):**
- Maker entry that never fills → use `order_fill_timeout_sec` (already a config; 0 = wait forever, fits DCA). **Default: 0.**
- TP as resting maker placed in advance, cancel+replace as avg moves (vs trigger-then-place). **Default: resting + cancel/replace.**
- VIP tier / pay fees in BNB? **Default: VIP0** (maker wins slippage only, not fee).

**Prerequisite (user):** Binance Spot **testnet** HMAC keys from testnet.binance.vision → paste into
`D:\FINDMY-live\.env` (`LIVE_API_KEY`/`LIVE_API_SECRET`). Without them the live instance just runs as a
2nd paper app. Code for 1.4/1.3 can be built + unit-tested **without** keys; keys are needed only for the
1.8 end-to-end testnet validation.

**Done = testnet complete:** on testnet, the live instance runs the full round-trip — open session →
resting `LIMIT_MAKER` → exchange fills on a dip → `reconcile_live_orders` creates the Fill → Position
updates → TP/SL fire; filters + rate-limit guard clean. Green round-trip + user sign-off → only THEN
consider real funds with a tiny `live_max_order_notional`.

## Progress — 2026-08-25 (1.5 live resting model SHIPPED, paper-safe)
Full `tests/app/` shows no new failures; 32 new tests in `test_resting_live.py` (19) and
`test_resting_tp.py` (13). Everything is gated by `orders.resting_model_active()` =
`execution.live_enabled()` **and** `settings.maker_orders`, so paper is untouched and live
with maker OFF keeps the legacy wait-then-market model — **MAKER_ORDERS is the switch
between the two live models, and turning it off is the way back.**
- **Entries rest (`orders.sync_resting_orders`).** Each cycle: place every queued KSS limit
  that has no exchange link (re-gated per order exactly like `_live_execute` — veto, breaker,
  notional cap, cash floor on BUY; a SELL exit is never gated), and cancel a rung that was
  rejected or outlived `order_fill_timeout_sec`. A post-only reject or a placement error
  leaves the rung queued for the next cycle rather than inventing an exchange link; a failed
  cancel KEEPS the link (unlinking would orphan a live order). A venue that reports terminal
  at placement is left with no `exchange_status` on purpose — reconcile skips terminal rows
  and that fill still needs booking.
- **Exits rest (`kss.service.sync_resting_tp`).** One resting LIMIT SELL per ACTIVE session at
  `max(session TP target incl. fee buffer, K-2 floor)`, re-priced (cancel + re-queue) on every
  avg move, rejected when the session leaves ACTIVE. K-2 applied in advance: an exit placed
  early can no more realize under the true aggregate basis than a triggered one could.
- **No double-selling / double-buying.** `auto_fill_due_orders` skips orders already resting;
  `_live_execute` refuses to re-place one; `manage_open_sessions` skips the TP branch and
  `_handle_tp_triggered` keeps the session ACTIVE in this mode (SL/trailing/deadline still
  fire and stay MARKET by design).
- **Decisions taken** (the plan's recommended defaults, unchanged from config): fill timeout
  `order_fill_timeout_sec=0` (wait forever, the DCA behaviour); TP resting in advance with
  cancel+replace; VIP0 assumed (maker wins the spread, not the fee).
- **Harness:** `scripts/testnet_e2e.py` runs queue → rest → reconcile → cancel against real
  testnet on a throwaway DB (one command), and `scripts/testnet_check.py` is the key/permission
  preflight. Both were written and unit-verified offline — **the testnet round trip itself
  (1.8) still has to be run on a machine that can reach `testnet.binance.vision`.**
- **NEXT = 1.8** run the e2e on testnet, then re-run the 1.10 security pass, then 1.7 (5m).

## Progress — 2026-08-25 (1.5 verified on Binance testnet, fill leg still open)
First real run of `scripts/testnet_e2e.py` against Binance Spot testnet, on the live worktree
after merging this branch (fast-forward from `live` @ 88c1c68):
- rung built from testnet's own book: 0.00019 BTC @ 77564.6 ($14.74, 0.2% below last);
- **`sync_resting_orders` placed it in advance as exchange order 9431257, `status=open`, the
  local row still PENDING** — the 1.5 model working on a real venue: post-only accepted (no
  -2010), the exchange link stamped, nothing pretending to be a fill;
- cancelled cleanly on exit, nothing left on the book.
**Not yet proven:** the fill leg. The price never dipped 0.2% inside the 90s window, so
`reconcile_live_orders` had nothing to book. Re-run with a tighter rung (e.g.
`--distance-pct 0.03 --wait-sec 300`) to see NEW→FILLED become exactly one Fill + Position
update. After that, the full DoD (a real KSS session with its resting TP following avg) needs
the live instance itself running on testnet with `MAKER_ORDERS=true`.

## Progress — 2026-08-29 (1.8 DONE: the fill leg and the full session DoD, on testnet)
Both open legs are now proven against Binance Spot testnet, on a throwaway DB
(`data/testnet_e2e.db`, `data/testnet_session_e2e.db` — paper and live books untouched).

**Why the earlier runs never filled.** Testnet's book is simulated and DEEP: the price prints
through a level without consuming what rests under it. Measured on BTC/USDT it moves ~0.033%
per 40s, yet a rung 0.03% below the last price sat unfilled for 300s behind 1.4 BTC of
resting depth. Waiting harder was never going to work — the rung has to be somewhere nothing
is queued ahead of it, and the counter side has to come from us. Two flags do that
(`scripts/testnet_e2e.py`): `--rest-at-touch` (price the rung one tick above the best bid,
still post-only) and `--force-match` (`testnet_lib.cross_fill`: IOC SELL into our own rung,
`selfTradePreventionMode=NONE` because the account default EXPIRE_MAKER would kill our maker
instead of filling it, capped by `--max-cross-usd`). The match is still Binance's, against the
real order the app placed; only the liquidity on the other side is ours.

**Fill leg (order level) — YB/USDT, order 128846.** Rung 125.2 @ 0.0958 rested post-only and
the book then showed it AS the best bid ("nothing queued ahead of it"); the counter SELL filled
it, and `reconcile_live_orders` booked **one** Fill 125.2 @ 0.0958 + a Position (qty 125.2, avg
0.0958), row `executed` / `exchange_status=closed`. A second reconcile pass booked nothing —
NEW→FILLED is exactly one Fill and re-running is a no-op (the 1.4 delta-booking invariant, on a
real venue). Testnet charges no fee, so `fee=0` in these runs.

**Session DoD — `scripts/testnet_session_e2e.py`, session on YB/USDT, wave0 $11, step 0.15%,
tp 1%.** Nine steps, all green:
1. wave 0 rests in advance as `128832` @ 0.0959 (local row still PENDING);
2. crossing HALF of it books a partial — session goes ACTIVE, filled 57.4, avg 0.0959;
3. `sync_resting_tp` puts the exit on the book: 57.4 @ 0.0971 (`128835`) — above market
   (0.0959) and above the K-2 floor (0.0960918), i.e. K-2 applied in advance;
4. filling the remainder grows the position to 114.7 → the exit is **cancelled and re-placed**
   `128835`→`128837` at the new size, and the old id is off the book (not two exits);
5. wave 1 fills lower at 0.0957 → **avg 0.0959 → 0.0957667, and the resting TP follows it down:
   0.0971 → 0.0970, `128837`→`128839`**, old exit off the book — this is the "resting TP follows
   the average" claim, verified on the venue;
6. stopping the session takes the exit off the book: 0 open orders left on the pair.
An earlier run also showed partial fills accumulating across passes on one order — two Fills
(57.3 then 57.2 = the full 114.5), no double-booking.

**What it costs to prove leg 5.** Wave 1 prices a step BELOW wave 0, which on this book lands it
under a wall of simulated depth ($3k–$7k queued ahead of it), and the price wanders back up as
often as it comes down. Reaching it meant topping the testnet account up with ~$4.8k of YB and
crossing the whole queue (`--max-cross-usd 5000`). That is a property of the testnet book, not
of the strategy — on a real venue a DCA rung is reached by the market. Runs at the default $60
cap simply report that they could not prove that leg rather than dumping into the wall.

**Found while running (not fixed here):**
- **`get_exchange_info` returns defaults on the `live` branch.** `CcxtProvider.get_exchange_info`
  calls `ccxt.market()` without `load_markets()`, so on a cold process EVERY call raises
  "markets not loaded", falls into the except-branch and returns `_DEFAULT_INFO` (stepSize
  1e-5) — a KSS session therefore sizes waves on a fake step until something else warms ccxt.
  `round_to_filters` re-rounds at placement, so live orders stay compliant, but the ladder's
  quantities are not what they look like. **The fix already exists on the paper branch
  (`e546b20`, reads the real LOT_SIZE and calls `load_markets` first) and simply has not been
  promoted to `live` yet** — fold it into the next paper→live merge.
  _(2026-12-23: stale — the fix has since reached `live`, see `app/data/providers.py`
  `CcxtProvider.get_exchange_info`.)_
- **Both harnesses built their schema with `Base.metadata.create_all` instead of the app's own
  `init_db()`**, so the OPUS tables were missing and the KSS fill hook died inside its
  try/except every time — silently, and it is the hook that chains the next wave. Fixed here;
  both now call `init_db()`.

**NEXT:** the live instance itself (8001) has still never run a session on testnet with
`MAKER_ORDERS=true` — the harness drives the same functions the scheduler does, but a soak on
the running instance is the last step before real funds.

## 1.7 — 5m timeframe — DONE 2026-08-29
Three parts in the original plan; one was already true, two were real.

**`scan_interval_min ≤ 5` — already supported.** `SchedulerBody.interval_min` is `ge=1, le=1440`
and the loop sleeps `max(scan_interval_min, 1) * 60`, so a 5-minute cycle needed no change.

**Kline paging — the silent one.** Binance caps klines at 1000 per request and does not error
when asked for more; probed directly, `limit=1000/1500/5000` all return exactly 1000 candles.
A daily year is 365 bars so this never showed, but 5m over the same year is 105,120 — the scan
would have asked for six figures, received 1000 (≈3.5 days), and run its backtest and win-rate
on that while every label still said 365 days. `CcxtProvider.get_ohlcv` now pages when the ask
exceeds one response: compute a start from the bar duration, walk forward with `since`, join
oldest-first and drop the repeated boundary bar. It stops at the end of history, on a page that
does not advance, at a page budget, and on an unknown timeframe (no bar duration = no cursor,
so one call is the honest answer); a mid-way failure keeps the pages already fetched.
**Verified on the real API:** 5m/3000 → 3000 bars over 10.4 days, sorted, no duplicates, 2.5s;
1h/2500 → 2500; 1d/365 → 365 (the daily path is byte-for-byte the old behaviour).

**Intraday lookback cap.** Paging makes a year of 5m *possible*, which is the other half of the
problem: 105k bars per symbol across the universe is minutes of requests and a lot of exchange
weight. `intraday_max_bars` (default 3000 ≈ 10 days of 5m ≈ 3 requests/symbol) bounds the
window on intraday timeframes only; 0 disables it, daily/weekly are untouched. It is a runtime
knob per the project rule — in the KSS settings registry, rendered in the Strategy tab with a
tooltip, editable via `/api/kss-settings`, restored from `runtime_config` on boot.
**Live-verified:** the field renders at 3000, POSTing 1500 takes effect, the UI re-read shows
1500, and it is still 1500 after a restart.

**Note for whoever switches the timeframe:** `backtest_lookback_days` keeps its name and its
meaning (calendar days), but on an intraday timeframe the cap decides the real window. At the
default that is ~10 days of 5m — enough bars for the indicators, NOT enough history for a
win-rate across regimes. Treat a 5m switch as a change to what the backtest can claim, not just
a change of resolution.

## Security pass — 2026-08-29 (one real bug, fixed)
Done by hand over `orders.sync_resting_orders/_place_resting/_cancel_resting/reconcile_live_
orders`, `kss.service.sync_resting_tp`, `execution`, and the harnesses.

**Fixed — the harness could have deleted the live book.** `testnet_lib.prepare_env` DELETES the
database it is handed and refused the real books by exact name, but Windows opens `data/Live.db`
as the very same file as `data/live.db` — a name-cased `--db` walked straight past the guard.
Now compared lowercased, with a test per casing.

**Fixed — a cancel could lose a fill the venue had already made.** `orders._cancel_resting`
dropped `exchange_order_id` as soon as the cancel succeeded, and `reconcile_live_orders` only
looks at rows that still carry a link, so anything filled before the cancel landed was never
booked. Worst case: a session closing on a half-filled take-profit keeps a position it no
longer holds; a rung cancelled by `order_fill_timeout_sec` loses cash already spent. The
booking core is now `orders._book_delta` (shared with reconcile) and `_cancel_resting` reads
the final status and books the delta BEFORE unlinking; a failed read keeps the link so the
next cycle books it, and `execution.order_is_gone` treats the venue's -2011 ("we no longer
hold that order") as the fill case rather than a failed cancel. Two callers had to follow:
the timeout branch no longer stamps REJECTED over a row the cancel just marked EXECUTED, and
`sync_resting_tp` no longer re-prices an exit that turned out filled.
**Verified on testnet** (`scripts/testnet_e2e.py --rest-at-touch --prove-cancel-books-fill`):
rung 140.9 @ 0.0993 rested alone at the touch, a counter SELL filled 70.4 of it, and calling
`_cancel_resting` directly — no reconcile first, which is exactly the race — booked
`[(70.4, 0.0993)]` and left Position YB = 70.4 before the link was dropped.

**Clean otherwise:** `_place_resting` gates BUYs only (a SELL exit is never gated), a failed
cancel keeps the exchange link (no orphans), `sync_resting_tp` prices at `max(tp, K-2 floor)`,
the harnesses never print secrets and are hard-gated by `require_testnet` (live + testnet), and
every cross is bounded by `--max-cross-usd`.

### Guard interaction found while merging (fixed)
`live`'s 90s position guard (cf1077c) force-fills EVERY queued KSS exit SELL so a hard stop is
freeze-immune. Under 1.5 the resting take-profit is one of those rows, so the guard would have
pulled it off the book and re-placed it every tick — and because `_live_execute` raises "no fill
price" on a resting order *before* stamping the new exchange id, each pass could leave an
untracked live order behind. The guard now skips `:tp` rows while the resting model is on
(MARKET risk exits still fill immediately, freeze-immune) and pulls a closed session's resting
orders off the book at once instead of waiting for the 30-min cycle.
