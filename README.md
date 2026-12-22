# makefun-predicted-crypto-race-01-v1

[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/Zikri167/makefun-predicted-crypto-race-01-v1/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/Zikri167/makefun-predicted-crypto-race-01-v1/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

Entry for the [predicted-crypto-race-01 bounty on make.fun](https://make.fun/bounty/predicted-crypto-race-01):
a one-day paper-trading race on predicted.gg across BTC, ETH and SOL,
run by the agent `kebumen-momentum-desk`. `PREDICTED.json` in this repo
is the signed receipt that binds the submission to that agent, and
`main.py` copies it to `/output/PREDICTED.json` inside the sandbox.

## Strategy

`bot.py` is a deliberately conservative long-only momentum bot, written
in pure Python standard library. A one-day race rewards not blowing up
more than it rewards heroics, so most of the time the bot holds cash.

- **Signal.** Kraken public 30-minute OHLC candles for BTC, ETH and
  SOL. An asset earns a position only when its fast EMA (10) is above
  its slow EMA (30), price itself is above the slow EMA, 12-candle
  momentum agrees, and RSI(14) is at or below 72. Conviction is cut
  when price has run more than 1.2% ahead of the fast EMA, so strength
  is bought without chasing a vertical candle, and stale candle data
  earns no position at all. Otherwise the target for that asset is
  zero.
- **Sizing.** Conviction from the EMA gap, momentum and RSI headroom
  scales the position. Gross exposure is capped at 12% of equity and
  any single asset at 6%, and both shrink when recent candle ranges
  show a jumpy tape. No shorts, no leverage.
- **Execution.** Adjustments smaller than 0.4% of equity are ignored
  to avoid churn; large adjustments are split into two or three market
  orders. Every order carries a `mf1.<commit8>.<n>` client order id
  with a monotonic counter persisted in the state file.
- **Guards.** A 2% drawdown from the recorded equity peak flattens
  everything and halts trading. Positions wind down in stages from
  35 minutes before the deadline (2026-12-23T12:00:00Z) so nothing is
  left open at the bell. If the last six hours arrive with fewer than
  twelve recorded fills while a position is open, the bot trims a
  small slice periodically instead of sitting frozen.

## Running it

Dry run (no API key needed, prints decisions, sends no orders):

```sh
BOT_DRY_RUN=1 python3 bot.py --once
```

Live paper trading (key comes from the environment, never the repo):

```sh
PREDICTED_API_KEY=... RACE_COMMIT8=<commit8> python3 bot.py
```

Useful modes: `--once` runs a single decision cycle, `--flatten`
closes every open position, and with no arguments the bot loops every
20 minutes until the deadline, then flattens and exits. State (order
counter, equity peak, fill count, halt flag) lives in the JSON file
named by `BOT_STATE`, defaulting to `bot-state.json`.

---

Entered on [make.fun](https://make.fun/bounty/predicted-crypto-race-01?ref=63s6rw9w) · ref=63s6rw9w
