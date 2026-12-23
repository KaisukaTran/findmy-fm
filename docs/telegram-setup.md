# Telegram — alerts & remote control (runbook)

The infrastructure lives in [`app/notify.py`](../app/notify.py): it sends alerts
and runs a command poller that only obeys one allowed chat. Follow the four steps
below to get the commands and the dashboard **Test** button working.

Once configured, the bot supports status queries (`/summary`, `/status`,
`/pending`, `/positions`, `/kss`), remote control (`/fullauto`, `/pause`,
`/resume`, `/freeze`, `/reset`), automatic push on fills and risk events, and an
optional periodic digest.

## Step 1 — Create the bot, get the TOKEN

1. Open Telegram and chat with **@BotFather**.
2. Send `/newbot` → set a name and a username ending in `bot` (e.g. `findmy_fm_bot`).
3. BotFather returns a **token** like `123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxx`. Keep it secret.

## Step 2 — Get the CHAT_ID (the chat that receives alerts & sends commands)

Option A (quick): chat with **@userinfobot**; it replies with your `Id` — that is your `chat_id`.

Option B (precise, also for groups/channels):

1. Send any message to the bot you just created (e.g. `hello`).
2. Open in a browser: `https://api.telegram.org/bot<TOKEN>/getUpdates`
3. Find `"chat":{"id": <number>}` — that number is the `chat_id` (groups are negative).

> Only **this exact chat_id** receives alerts and is allowed to send commands —
> every other chat is ignored (the auth boundary lives in
> [`app/notify.py`](../app/notify.py)).

## Step 3 — Declare it in `.env`

Add/edit in your `.env` file (do **not** commit it):

```
TELEGRAM_ENABLED=true
TELEGRAM_BOT_TOKEN=123456789:AAE...     # token from BotFather
TELEGRAM_CHAT_ID=123456789              # chat_id from Step 2
TELEGRAM_POLL_INTERVAL=5                # seconds between command polls (default 5)
TELEGRAM_NOTIFY_TRADES=true             # push an alert on each fill
TELEGRAM_NOTIFY_RISK=true               # push on risk events (SL/trailing/breaker/veto)
TELEGRAM_DIGEST_HOURS=0                 # hours between periodic digest pushes (0 = off)
```

## Step 4 — Restart & verify

1. Restart the app (uvicorn). The boot log prints `notify poller started`.
2. **On the dashboard**: status bar → **TELEGRAM** → click **Test** → you should
   receive "FINDMY-FM test alert". (You can also toggle Telegram on/off here.)
3. **In Telegram**: send `/status` to the bot → you receive the automation +
   circuit-breaker status.

## Commands

| Command | Effect |
|---------|--------|
| `/summary` | Equity, cash, market value, realized/unrealized P&L, plus one scoreboard line. |
| `/score` | Scoreboard: NAV vs cash / BTC since the book started, drawdown, stuck sessions, breaker ([scoreboard.md](scoreboard.md)). |
| `/status` | Automation status + breaker metrics (drawdown / daily-loss / consecutive-loss). |
| `/pending` | Orders waiting for approval. |
| `/positions` | Open positions. |
| `/kss` | KSS sessions. |
| `/fullauto on\|off` | Turn Full-Auto on/off (explicit alias for resume/pause). |
| `/resume` | Enable Full-Auto + scheduler. |
| `/pause` | Disable Full-Auto + scheduler. |
| `/freeze` | Freeze the breaker (blocks auto-approve; manual approval still works). |
| `/reset` | Unfreeze the breaker. |
| `/help` | List commands. |

## Automatic push

- **Trades** — an alert on each fill, gated by `TELEGRAM_NOTIFY_TRADES`.
- **Risk events** — alerts on stop-loss / trailing exits and breaker freeze,
  gated by `TELEGRAM_NOTIFY_RISK`.
- **Digest** — a periodic summary (equity + today's P&L + open counts + one scoreboard line) every
  `TELEGRAM_DIGEST_HOURS` hours (`0` = off).

Each push has its own kill switch so you can silence the noisy ones.

## Operator alerts: price feed

Every exit rule needs a price. When a held position has none, its stop-loss and take-profit are not
being checked, and the bot says so (`app/price_watch.py`, gated by `TELEGRAM_NOTIFY_RISK`):

- **Lost price** (`📡 MẤT GIÁ …`): a coin of an active KSS session after three position-guard passes
  without a price; any other held position (orphan, OPUS) once its last known price is older than
  two scan cycles plus 5 minutes. The message names the two groups apart. Positions under $0.01 are
  ignored.
- **Halted pair** (`⛔ … NGỪNG giao dịch`): the exchange stopped trading it, so its price is frozen.
- **Back** (`✅ Đã có giá trở lại`): one message when all of them are priced again.

A running outage is repeated every hour. A message that could not be delivered is tried again about
every 30 seconds.

`GET /health` carries the same state. All three are `null` while the guard has not run recently:

| Field | Meaning |
|---|---|
| `price_feed_ok` | `false` when at least one held position has no price. |
| `unpriced_positions` | How many. |
| `oldest_price_sec` | Age in seconds of the oldest last-known price among the held positions. |

They never set `stalled`: the watchdog restarts the app on that, and a restart cannot bring an
exchange back.

## Security

- The token is a `SecretStr` and is never logged. Never commit `.env`.
- Only the declared `TELEGRAM_CHAT_ID` can control the bot; all other chats are ignored.
