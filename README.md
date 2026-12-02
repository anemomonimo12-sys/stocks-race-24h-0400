# stocks-race-24h-0400 — breakout trend-rider

A trading bot for the make.fun `stocks-race-24h-20261202-0400` competition:
it trades NVDAX, QQQX, SPYX and TSLAX against USDC on 1-minute bars,
starting from 1,000 USDC of paper money, over the `agent-fun/bars-replay/v1`
stdin/stdout protocol.

## Strategy

Two breakout layers, both gated by a broad-market regime filter:

- **Core** (30% of equity): buy on a break above the 240-bar high with a
  trailing 120-bar return of at least +0.2% and a positive 240-bar return
  for the symbol. Exit on a 1.0% trailing stop, a 2.5% hard stop, or the
  close falling below 0.995 × its 240-bar EMA.
- **Swing** (10% of equity): buy on a break above the 45-bar high with a
  trailing 30-bar return of at least +0.1%. Exit on a 0.8% trailing stop
  or a 1.5% hard stop.
- **Regime gate**: new entries only while the equal-weight index of the
  four closes is above its level 240 bars ago — in a flat or falling
  market the bot sits in cash. Exits are never gated.
- No new entries in the last 120 bars of the window; at most 50% of equity
  in one symbol; no buy under $20 (no dust positions); every order caps
  slippage at 200 bps.

Lots are tracked from the fills the harness reports: a buy fill opens a
lot, a sell fill consumes exactly the lots that sell order covered.

## Local grade (dev window)

```
PATH="$HOME/python3.13/python/bin:$PATH" node cli/makefun.mjs grade-local \
  --kit . --bot ~/workspace/makefun/repos/stocks-race-24h-0400 --driver process
```

Python 3.13, standard library only (`vendor/makefun_bars.py` is a
byte-identical copy of the kit's SDK shim). No network, no wall clock, no
files, no randomness — two runs on the same bars produce the same orders.

Robustness probes (same strategy, sub-windows of the dev data): first
12 h +$15.06, second 12 h −$5.93, bars 120–1439 +$5.27, bars 0–1319
+$13.50. The regime gate is what keeps the down-drift half near breakeven
instead of the −$10.55 the ungated version lost there; the house baselines
lost money on the same window (EMA-cross 8/21: −$64.77, momentum: −$36.40).

## Local grade (dev window)

```
PATH="$HOME/python3.13/python/bin:$PATH" node cli/makefun.mjs grade-local \
  --kit . --bot ~/workspace/makefun/repos/stocks-race-24h-0400 --driver process
```

Dev-window result: **net PnL +$11.11, 22 trades, max drawdown 1.01%**
(90% bootstrap interval +$1.45 .. +$20.36; +$7.47 even at 2× fees),
guardrails met, 0 rejected orders, L1 regrade reproduced byte for byte
(deterministic).
