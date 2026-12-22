"""Solana 1H paper sprint bot: equal-weight start, then 18h momentum rotation.

Paper capital only. Strategy, chosen by rolling 72h sub-window backtests on the
published dev bars (17 windows, beat buy-and-hold in 71%, mean excess about
+88 USDC on 10,000, worst drawdown about 11%):

- First tradable bar: buy an equal slice of every priced symbol, like the
  house baseline, so no upside is missed while history is still short.
- Every 6 bars once 18 bars of history exist: rank symbols by 18-bar
  momentum, hold the top 5 with positive momentum at equal weight (capped at
  the 25% weight limit), and sit in cash for the rest. In a falling market
  this progressively exits losers instead of riding the whole universe down.
- A 3% rebalance band skips tiny adjustments, cutting fee churn.

Deterministic: no clock, no randomness, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 18
TOP_K = 5
REBALANCE_EVERY = 6
BAND = 0.03
MAX_SLIPPAGE_BPS = 300

history = {}  # symbol -> list of closes (raw ints)
started = False
bars_seen = 0


def target_weights(state):
    """Desired weight per symbol for this bar, or None to hold."""
    global started, bars_seen
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    priced = [s for s in symbols if state.close(s) is not None]
    if not priced:
        return None
    if not started:
        started = True
        return {s: 1.0 / len(priced) for s in priced}
    if bars_seen < LOOKBACK or (bars_seen - LOOKBACK) % REBALANCE_EVERY != 0:
        return None
    momentum = {}
    for s in priced:
        h = history.get(s, [])
        if len(h) > LOOKBACK and h[-1 - LOOKBACK] > 0:
            momentum[s] = h[-1] / h[-1 - LOOKBACK] - 1.0
    if not momentum:
        return None
    ranked = sorted(momentum, key=lambda s: (-momentum[s], s))
    chosen = [s for s in ranked[:TOP_K] if momentum[s] > 0]
    weight = min(0.25, 1.0 / len(chosen)) if chosen else 0.0
    return {s: (weight if s in chosen else 0.0) for s in priced}


def on_batch(state, batch):
    global bars_seen
    for bar in batch.get("bars", []):
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    bars_seen += 1
    targets = target_weights(state)
    if targets is None:
        return []
    equity = state.equity
    if equity <= 0:
        return []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    orders = []
    # Sells first so the intent is clear; proceeds do not fund same-bar buys,
    # so buys are sized against cash on hand plus nothing.
    for symbol in sorted(targets):
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        current_w = held_value / equity
        diff_w = targets[symbol] - current_w
        if abs(diff_w) < BAND:
            continue
        notional = int(abs(diff_w) * equity)
        if notional < min_notional:
            continue
        if diff_w < 0:
            notional = min(notional, held_value)
            if notional < min_notional:
                continue
            qty = held.qty * notional // held_value if held_value else 0
            if qty <= 0:
                continue
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
        else:
            room = state.weight_room(symbol)
            notional = min(notional, room, state.cash)
            if notional < min_notional:
                continue
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": notional,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
    return orders[: state.hello["caps"]["max_orders_per_bar"]]


makefun_bars.run(on_batch)
