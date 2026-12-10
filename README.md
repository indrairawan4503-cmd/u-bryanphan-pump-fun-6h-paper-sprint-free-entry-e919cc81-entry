# Pump.fun 6h Paper Sprint — Mean Reversion Bot (Variant B)

A deterministic paper-trading bot for the Pump.fun 6h Paper Sprint. It fades
over-extended moves on pump.fun bonding curves: it buys sharp dips only after
buyers start stepping back in (a bounce off the local low), then exits quickly
on a partial rebound, a tight stop, or a time limit. No shorts, no leverage,
no network — everything runs from this repo.

## Strategy

- Track every curve's trade tape; price is `virtual_quote_reserves /
  virtual_token_reserves`.
- Enter when a coin sits 25–50% below its recent high (last ~1800 slots),
  holds at least 2 SOL of real reserves, and shows a bounce: the latest price
  is at least 4% above the low of the last 12 trades, the last trade is a buy,
  and net SOL flow over the last 8 trades is non-negative.
- One entry per coin per cycle (no averaging down), sized at most 0.12 SOL and
  capped by the harness per-batch buy cap.
- Exit the whole position on +12% take-profit, −7% stop-loss, 500-slot max
  hold, or a 60% recovery of the dip gap with a positive gain.
- 240-slot cooldown per coin after an exit; at most 5 open positions.

## Badges

[![Bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![Rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/indrairawan4503-cmd/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81-entry/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![Reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/indrairawan4503-cmd/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81-entry/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)

## Run

The grader runs `python3 -P -s main.py` under the `agent-fun/replay/v2`
protocol; the bot speaks it through the vendored `vendor/makefun_bot.py` shim.
