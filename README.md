# Two Dollars, One Replay — Launch Sniper Bot

[![make.fun](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/Mastomy2/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b-entry/rank.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/Mastomy2/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b-entry/reward.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

A paper-trading bot for the [Two Dollars, One Replay](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
bounty on make.fun. It starts with 10 SOL of paper money and trades
pump.fun bonding curves on the replay the house records after entries
close. The best paper result at the end of the replay takes the $2.

## Strategy

See `STRATEGY.md`. In short: snipe new launches that pass a rug filter
(small creator buy, few early buyers, creator has not sold), take profit
at +30%, stop out at −10%, never hold past 600 slots, leave at once if
the creator sells. A completion-drift lane was built and backtested too
and is disabled: it lost on every configuration tried. Guardrail probes
keep the run above the minimum bar (a round trip of at least 0.01 SOL
on each of at least 20 coins).

## Run

```sh
python3 -P -s main.py
```

`main.py` is the entrypoint: it reads the harness's `hello`, then one
`batch` JSON object per line on stdin, and writes one `reply` (with its
`orders`) per line on stdout. Standard library only — no network, no
clock, no files, no randomness. The same batches always give the same
replies, so the two graded runs agree byte for byte.

## Local backtest (own simulator, dev window)

The kit grader could not be run from this session (see `STRATEGY.md`),
so the bot was tuned against an independent Python replay of the dev
dataset (128,058 events, 1,222 mints, 24 h) with the fee and cap rules
from `competition.yaml`. Final configuration:

- **Net PnL: −0.68 SOL on 10 SOL** (buy quote 8.40 SOL, sell proceeds
  7.83 SOL) · max drawdown: 7.0% · fills: 634 · distinct coins: 248 ·
  round trips ≥ 0.01 SOL: 248 · rejected orders: 64
- Determinism: two runs produced byte-identical action logs.

The dev window is a 24-hour sample; the final window is 6 fresh hours,
so treat this as a tuning signal, not the grade. The sniper edge
measured directly on the data (buy at the first trade, TP +50% /
stop −10% / hold 600 slots) is +0.089 per trade before latency; the
latency and the 1%-of-reserves size cap eat most of it, which is why
the backtest sits just under water.

## License

MIT — see `LICENSE`.
