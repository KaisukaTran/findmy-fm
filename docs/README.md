# FINDMY-FM — Documentation Index

Documentation for the v2 lean rebuild (`app/`). Start with the
[root README](../README.md) for an overview and quick start, then dive in here.

## Core docs

| Document | What it covers |
|----------|----------------|
| [REBUILD.md](REBUILD.md) | v2 architecture, what changed from the legacy v1 tree, and the Claude Code agent/skill workflow. |
| [kss.md](kss.md) | **KSS Pyramid DCA** strategy — wave formulas, session lifecycle, REST endpoints. |
| [AGENTS.md](AGENTS.md) | **Multi-agent scanner** + backtested auto-trading: universe → backtest → vote → gate → act. |
| [scoreboard.md](scoreboard.md) | What each scoreboard number means, and how to mark the start of a new book. |
| [go-live.md](go-live.md) | Operator runbook to arm the **real-money** execution path (shipped OFF). |
| [testnet-setup.md](testnet-setup.md) | Set up Binance **Spot testnet** keys and validate the live path with fake funds first. |
| [telegram-setup.md](telegram-setup.md) | Telegram bot setup, command reference, and security boundary. |

## Plans & proposals

Working documents for in-progress or proposed features. They describe intent, not
necessarily shipped behavior.

- [plan/live-readiness-plan.md](plan/live-readiness-plan.md) — make the OFF live path production-ready (maker orders, async fills, 5m candles).
- [opus-orchestrator-plan.md](opus-orchestrator-plan.md) — OPUS orchestrator mode (advanced, paper-only).
- [kss-accounting-upgrade-plan.md](kss-accounting-upgrade-plan.md) — KSS accounting-consistency proposal.

Plans for shipped features are not kept here — progress lives in the project's working memory.

## Studies

- [oos-2026-12-23/report.md](oos-2026-12-23/report.md) — out-of-sample replay 2024-01 → 2026-12-22: session deadline, edge vs altcoin beta, calibration against the real paper book, D3 (Vietnamese).
- [calibration-2026-12-24/report.md](calibration-2026-12-24/report.md) — why the study looked 17–20 points better than the real old book: wrong settings history, not an engine error; which OOS comparisons survive (Vietnamese).
- [frontier-2026-12-24/report.md](frontier-2026-12-24/report.md) — breaker re-arm policies and a 30-configuration grid selected on 2024–2025, held out on 2026: nothing survives; what the running book should look like after 4 and 8 weeks (Vietnamese).

## Configuration

The canonical configuration reference is [`.env.example`](../.env.example) at the
repository root — every setting is listed and commented there. Settings are
defined in `app/config.py`.
