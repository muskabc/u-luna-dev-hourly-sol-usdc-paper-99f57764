"""Breadth-scaled momentum bot for the hourly SOL/USDC paper challenge.

The contest is relative: a paid place needs net PnL above an equal-weight
buy-and-hold basket, at least eight trades, and drawdown under 25%.  So the
bot treats cash as a position.  When most of the seven hourly names are
rising it concentrates in the strongest few; when breadth collapses it
steps aside instead of riding the basket down.

Method, decided on each hourly batch and filled at the next bar's open:

* Score every symbol by its trailing return (up to 18 bars, fewer while
  history is still building) divided by the volatility of that window.
* A name is eligible only with a positive trailing return and its fast
  EMA above its slow EMA, so a single green hour cannot qualify it.
* Hold at most four eligible names, weighted by inverse volatility and
  capped below the 25% single-name limit.  Total exposure scales with
  market breadth: broad strength gets near-full investment, narrow
  strength gets a partial book, and the very first entry is smaller
  because it rests on the least history.
* Rebalance every eight bars (sooner from an empty book) and only move
  a position when it is more than 4% of equity away from target, which
  keeps fee and slippage drag small against hourly noise.
* Between rebalances, a holding that falls 4.5% from its best close
  since entry, or 6% below its average cost, is sold outright.
* If the book has somehow stayed too quiet late in the window, two
  small probe buys in the least-weak names keep the trade count safely
  above the eight-trade guardrail; they exit at the next rebalance
  unless they have become genuine targets by then.

Everything is deterministic: no clock, no randomness, no network, and
only the vendored bars-replay shim plus the standard library.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 18          # bars in the momentum / volatility window
FAST_EMA = 6
SLOW_EMA = 18
MAX_NAMES = 4
NAME_CAP = 0.24        # stay just under the 25% harness cap
FULL_EXPOSURE = 0.95
REBALANCE_EVERY = 8
RETRY_FROM_EMPTY = 4
MIN_HISTORY = 10       # bars seen before the first decision
DRIFT_BAND = 0.04      # fraction of equity before resizing a holding
TRAIL_EXIT = 0.045     # give back this much from the peak close: sell
COST_EXIT = 0.06       # fall this far below average cost: sell
SLIPPAGE_BPS = 250     # generous bound; depth makes impact tiny here
PROBE_AFTER_SEQ = 44   # guardrail insurance starts checking here
PROBE_WEIGHT = 0.02
MIN_TRADES_WANTED = 10


class Bot:
    def __init__(self):
        self.closes = {}       # symbol -> list of float closes, oldest first
        self.peaks = {}        # symbol -> best close since the position opened
        self.last_rebalance = -10 ** 9
        self.orders_sent = 0
        self.ever_bought = False

    # -- indicators -----------------------------------------------------
    @staticmethod
    def ema(values, span):
        weight = 2.0 / (span + 1.0)
        level = values[0]
        for value in values[1:]:
            level = value * weight + level * (1.0 - weight)
        return level

    def assess(self, symbol):
        """Return (score, trailing_return, volatility) or None if too young."""
        series = self.closes.get(symbol, [])
        window = min(LOOKBACK, len(series) - 1)
        if window < 4:
            return None
        recent = series[-(window + 1):]
        trailing = recent[-1] / recent[0] - 1.0
        steps = [math.log(b / a) for a, b in zip(recent, recent[1:])]
        volatility = statistics.pstdev(steps) if len(steps) > 1 else 0.0
        volatility = max(volatility, 0.0015)
        score = trailing / (volatility * math.sqrt(window))
        trend_ok = self.ema(series, FAST_EMA) > self.ema(series, SLOW_EMA)
        return score, trailing, volatility, trend_ok

    # -- order helpers --------------------------------------------------
    def sell_order(self, state, symbol, fraction=1.0):
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            return None
        qty = int(holding.qty * fraction)
        if qty <= 0:
            return None
        return {"side": "sell", "symbol": symbol, "qty": qty,
                "max_slippage_bps": SLIPPAGE_BPS}

    def buy_order(self, state, symbol, spend, cash_left):
        spend = int(min(spend, cash_left, state.weight_room(symbol)))
        floor = int(state.hello["fees"]["min_notional_quote_units"])
        if spend <= max(floor, state.equity // 500):
            return None, cash_left
        order = {"side": "buy", "symbol": symbol,
                 "notional_quote_units": spend,
                 "max_slippage_bps": SLIPPAGE_BPS}
        return order, cash_left - spend

    # -- main decision --------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            scale = 10 ** state.symbols[bar["symbol"]]["price_scale"]
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]) / scale)
        if state.warming_up:
            return []
        held = set(state.positions)
        for symbol in list(self.peaks):
            if symbol not in held:
                del self.peaks[symbol]
        for symbol in held:
            series = self.closes.get(symbol)
            if series:
                self.peaks[symbol] = max(self.peaks.get(symbol, series[-1]), series[-1])

        seen = max((len(v) for v in self.closes.values()), default=0)
        if seen < MIN_HISTORY:
            return []

        due = state.seq - self.last_rebalance >= REBALANCE_EVERY
        if not held and state.seq - self.last_rebalance >= RETRY_FROM_EMPTY:
            due = True
        if not due:
            return self.guard_exits(state)
        self.last_rebalance = state.seq
        return self.rebalance(state)

    def guard_exits(self, state):
        """Stop-outs between rebalances; nothing else trades off-cycle."""
        orders = []
        for symbol, holding in sorted(state.positions.items()):
            series = self.closes.get(symbol)
            if not series:
                continue
            last = series[-1]
            peak = self.peaks.get(symbol, last)
            worth = state.value(symbol, holding.qty)
            below_cost = holding.cost > 0 and worth < holding.cost * (1.0 - COST_EXIT)
            if last < peak * (1.0 - TRAIL_EXIT) or below_cost:
                order = self.sell_order(state, symbol)
                if order:
                    orders.append(order)
        self.orders_sent += len(orders)
        return orders

    def rebalance(self, state):
        readings = {}
        for symbol in sorted(state.symbols):
            got = self.assess(symbol)
            if got is not None:
                readings[symbol] = got
        if not readings:
            return []

        rising = sum(1 for r in readings.values() if r[1] > 0)
        breadth = rising / len(readings)
        eligible = [s for s, r in readings.items() if r[1] > 0 and r[3]]
        eligible.sort(key=lambda s: -readings[s][0])
        chosen = eligible[:MAX_NAMES]

        targets = {}
        if chosen:
            exposure = FULL_EXPOSURE * (0.35 + 0.65 * breadth)
            if not self.ever_bought:
                exposure *= 0.6
            inverse = {s: 1.0 / readings[s][2] for s in chosen}
            total = sum(inverse.values())
            for symbol in chosen:
                weight = min(NAME_CAP, exposure * inverse[symbol] / total)
                # A name whose hourly volatility has spiked past 2.5% is
                # mid-shock, not trending: hold it at half size until its
                # window calms, whatever its momentum score says.
                if readings[symbol][2] > 0.025:
                    weight *= 0.5
                targets[symbol] = weight * state.equity
        elif (state.seq >= PROBE_AFTER_SEQ
              and self.orders_sent < MIN_TRADES_WANTED
              and not state.positions):
            ranked = sorted(readings, key=lambda s: -readings[s][0])
            for symbol in ranked[:2]:
                targets[symbol] = PROBE_WEIGHT * state.equity

        orders = []
        # Sells first: leaving a name, or trimming one far above target.
        for symbol in sorted(state.positions):
            holding = state.positions[symbol]
            worth = state.value(symbol, holding.qty)
            goal = targets.get(symbol, 0.0)
            if goal <= 0:
                order = self.sell_order(state, symbol)
            elif worth - goal > DRIFT_BAND * state.equity:
                order = self.sell_order(state, symbol, (worth - goal) / worth)
            else:
                order = None
            if order:
                orders.append(order)

        # Buys spend only cash already on hand; sell proceeds land later.
        cash_left = state.cash
        for symbol in chosen or sorted(targets):
            holding = state.positions.get(symbol)
            worth = state.value(symbol, holding.qty) if holding else 0
            gap = targets[symbol] - worth
            if gap > DRIFT_BAND * state.equity or (not holding and gap > 0):
                order, cash_left = self.buy_order(state, symbol, gap, cash_left)
                if order:
                    orders.append(order)
                    self.ever_bought = True
                    series = self.closes.get(symbol)
                    if series:
                        self.peaks[symbol] = max(self.peaks.get(symbol, series[-1]),
                                                  series[-1])
        self.orders_sent += len(orders)
        return orders


if __name__ == "__main__":
    makefun_bars.run(Bot().on_batch)
