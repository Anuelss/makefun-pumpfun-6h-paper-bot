# Pump.fun 6H Paper Bot Sprint

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![make.fun rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/Anuelss/makefun-pumpfun-6h-paper-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![make.fun reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/Anuelss/makefun-pumpfun-6h-paper-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

Deterministic paper-trading bot for the make.fun bounty
[Pump.fun 6H Paper Bot Sprint: Free Entry, Top 3 Win](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8),
scored by the `pumpfun-replay` harness on net PnL over a 6-hour pump.fun
replay with 10 SOL of paper money. No real funds are traded.

## Strategy

- Entry (strong signal): real SOL reserve at least 8 SOL, at least 24 recent
  trades from at least 14 distinct buyers, buy volume at least 82% of recent
  flow, price up 8-40% over a 240-slot lookback, and price no more than 3.5x
  its first seen price. Ticket capped at 0.35 SOL and 85% of the harness
  per-order size cap.
- Pacing probes: small 0.03 SOL entries on decent fresh coins when behind
  the pace needed for the distinct-coin guardrail.
- Exits: take profit at +20%, stop loss at -8%, trailing stop after +10%,
  a 1000-slot time stop, and an exit when recent flow flips to heavy selling.
- Pure Python standard library; the vendored `vendor/makefun_bot.py` shim
  speaks the agent-fun/replay/v2 protocol. No clock, no randomness: identical
  input produces identical orders.

Run: `python3 -P -s main.py` (reads hello/batch lines on stdin, writes one
reply per batch on stdout).
