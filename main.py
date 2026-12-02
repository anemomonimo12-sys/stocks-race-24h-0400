"""Breakout trend-rider for the stocks-race-24h-20261202-0400 competition.

Strategy (long only, 1-minute bars, four xStocks vs USDC, $1,000 paper):
two breakout layers, both gated by a broad-market regime filter.

* Core layer: buy when the close breaks above its 240-bar high, the trailing
  120-bar return is at least +0.2%, and the symbol's own 240-bar return is
  positive. Size 30% of equity. Exit on a 1.0% trailing stop from the lot's
  peak, a 2.5% hard stop below the lot's entry, or the close falling below
  0.995 x its 240-bar EMA.
* Swing layer: buy when the close breaks above its 45-bar high with a
  trailing 30-bar return of at least +0.1%. Size 10% of equity. Exit on a
  0.8% trailing stop or a 1.5% hard stop. No EMA exit, so it can ride a
  pullback the core layer has already left.
* Regime gate: new entries only while the equal-weight index of the four
  closes is above where it was 240 bars ago (index 240-bar return > 0).
  In a flat or falling market the bot sits in cash instead of chasing
  breakouts that reverse. Exits are never gated: a stop always fires.
* Risk caps: at most 50% of equity in one symbol (the harness cap), buys
  sized off equity at decision time, no buy under $20 (no dust positions),
  no new entries in the last 120 bars (a late entry cannot earn back its
  ~30 bps round-trip cost), at most 16 orders per reply, max slippage
  200 bps on every order.

Lots are tracked from the fills the harness reports: a buy fill opens a lot
(entry = fill price, peak = fill price, kind = core/swing); a sell fill
consumes exactly the lots that sell order covered. All state is per-symbol
close history plus these lots, so two runs on the same bars produce the
same orders. No network, no wall clock, no files, no randomness:
standard library only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

# --- parameters (chosen on the dev window; broad plateau, not a sharp peak) ---
CORE_LB = 240          # core breakout lookback (bars)
CORE_W_NUM = 30        # core size: 30% of equity
SWING_LB = 45          # swing breakout lookback (bars)
SWING_W_NUM = 10       # swing size: 10% of equity
CORE_TRAIL = 0.010     # core trailing stop below the lot's peak
CORE_STOP = 0.025      # core hard stop below the lot's entry
SWING_TRAIL = 0.008    # swing trailing stop below the lot's peak
SWING_STOP = 0.015     # swing hard stop below the lot's entry
EMA_SPAN = 240         # slow EMA for the core exit
EMA_BREAK = 0.995      # core exits when close < EMA * this
MOM_MIN = 0.002        # core needs 120-bar return >= +0.2%
SWING_MOM = 0.001      # swing needs 30-bar return >= +0.1%
REGIME_LB = 240        # broad-market regime lookback (bars)
LAST_ENTRY = 1320      # no new entries after this batch (after any warm-up)
MAX_SLIPPAGE_BPS = 200
MIN_NOTIONAL = 1_000_000       # 1 USDC, in quote units (the harness floor)
MIN_BUY = 20_000_000          # $20: never open a dust position


class Ema:
    """EMA seeded by the mean of its first span of closes."""

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def step(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / self.span


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.warmup = hello.get("warmup_bars", 0)
        self.state = {}
        for symbol in self.symbols:
            self.state[symbol] = {
                "closes": [],
                "ema": Ema(EMA_SPAN),
                "lots": [],
            }
        self.index_closes = []
        self._next_id = 1
        self._kind_by_id = {}
        self._lots_by_id = {}

    def _client_id(self):
        cid = "t%d" % self._next_id
        self._next_id += 1
        return cid

    def on_batch(self, state, batch):
        # Fold the fills of the previous batch's orders into the lots.
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            symbol = fill["symbol"]
            entry = self.state.get(symbol)
            if entry is None:
                continue
            qty = int(fill["qty"])
            price = int(fill["price"])
            if fill["side"] == "buy":
                kind = self._kind_by_id.pop(fill["client_id"], "swing")
                entry["lots"].append(
                    {"qty": qty, "entry": price, "peak": price, "kind": kind}
                )
            else:
                covered = self._lots_by_id.pop(fill["client_id"], None)
                if covered is not None:
                    for lot, taken in covered:
                        lot["qty"] -= taken
                    entry["lots"] = [lot for lot in entry["lots"] if lot["qty"] > 0]
                else:
                    # Fallback (should not happen): consume oldest first.
                    left = qty
                    while left > 0 and entry["lots"]:
                        lot = entry["lots"][0]
                        take = lot["qty"] if lot["qty"] < left else left
                        lot["qty"] -= take
                        left -= take
                        if lot["qty"] == 0:
                            entry["lots"].pop(0)

        # Update per-symbol history from this batch's bars.
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            entry = self.state.get(symbol)
            if entry is None:
                continue
            close = int(bar["c"])
            entry["closes"].append(float(close))
            entry["ema"].step(float(close))

        # Equal-weight index level (each close over its own first close).
        level = 0.0
        for symbol in self.symbols:
            closes = self.state[symbol]["closes"]
            if closes:
                level += closes[-1] / closes[0]
            else:
                level += 1.0
        self.index_closes.append(level / len(self.symbols))

        if state.warming_up:
            return []

        regime_ok = True
        if len(self.index_closes) > REGIME_LB:
            regime_ok = (
                self.index_closes[-1] / self.index_closes[-REGIME_LB - 1] - 1.0
                > 0.0
            )

        orders = []
        entries = []
        for symbol in self.symbols:
            entry = self.state[symbol]
            closes = entry["closes"]
            if not closes:
                continue
            close = closes[-1]
            lots = entry["lots"]
            held = state.positions.get(symbol)
            held_qty = held.qty if held is not None else 0

            # Exits: per lot, trailing stop / hard stop / (core) EMA break.
            sell_qty = 0
            covered = []
            if lots:
                for lot in list(lots):
                    if close > lot["peak"]:
                        lot["peak"] = close
                    if lot["kind"] == "core":
                        trail = CORE_TRAIL
                        stop = CORE_STOP
                    else:
                        trail = SWING_TRAIL
                        stop = SWING_STOP
                    exit_sig = False
                    if (
                        lot["kind"] == "core"
                        and entry["ema"].value is not None
                        and close < entry["ema"].value * EMA_BREAK
                    ):
                        exit_sig = True
                    if close <= lot["peak"] * (1.0 - trail):
                        exit_sig = True
                    if close <= lot["entry"] * (1.0 - stop):
                        exit_sig = True
                    if exit_sig:
                        sell_qty += lot["qty"]
                        covered.append((lot, lot["qty"]))
                if sell_qty > 0:
                    if sell_qty > held_qty:
                        sell_qty = held_qty
                    if sell_qty > 0 and state.value(symbol, sell_qty) >= MIN_NOTIONAL:
                        cid = self._client_id()
                        self._lots_by_id[cid] = covered
                        orders.append(
                            {
                                "side": "sell",
                                "symbol": symbol,
                                "qty": sell_qty,
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                "client_id": cid,
                            }
                        )

            # Entries (never in the last bars, never without enough history).
            if state.seq > self.warmup + LAST_ENTRY:
                continue
            if len(closes) <= CORE_LB:
                continue
            if not regime_ok:
                continue
            if closes[-1] / closes[-REGIME_LB - 1] - 1.0 <= 0.0:
                continue
            has_core = any(lot["kind"] == "core" for lot in lots)
            if not has_core:
                high = max(closes[-CORE_LB - 1 : -1])
                ret120 = closes[-1] / closes[-121] - 1.0
                if close > high and ret120 >= MOM_MIN:
                    entries.append((symbol, CORE_W_NUM, "core"))
            if len(closes) > SWING_LB:
                has_swing = any(lot["kind"] == "swing" for lot in lots)
                if not has_swing:
                    high = max(closes[-SWING_LB - 1 : -1])
                    ret30 = closes[-1] / closes[-31] - 1.0
                    if close > high and ret30 >= SWING_MOM:
                        entries.append((symbol, SWING_W_NUM, "swing"))

        # Size the buys: weight of equity, within the 50% per-symbol cap,
        # within this reply's remaining cash (sells of this reply fund nothing).
        equity = state.equity
        cash = state.cash
        bought = {}
        for symbol, weight_num, kind in entries:
            if len(orders) >= state.hello["caps"]["max_orders_per_bar"]:
                break
            held = state.positions.get(symbol)
            held_qty = held.qty if held is not None else 0
            room = (
                state.hello["caps"]["max_weight_bps"] * equity // 10000
                - state.value(symbol, held_qty)
                - bought.get(symbol, 0)
            )
            size = weight_num * equity // 100
            if size > room:
                size = room
            if size > cash:
                size = cash
            if size < MIN_BUY:
                continue
            cid = self._client_id()
            self._kind_by_id[cid] = kind
            orders.append(
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": size,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": cid,
                }
            )
            bought[symbol] = bought.get(symbol, 0) + size
            cash -= size
        return orders


def _on_hello(state):
    state.bot = Bot(state.hello)


def _on_batch(state, batch):
    return state.bot.on_batch(state, batch)


makefun_bars.run(_on_batch, on_hello=_on_hello)
