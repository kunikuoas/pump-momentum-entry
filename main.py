"""Pump.fun 6H paper-trading entry: confirmed-momentum rotation.

Capital is 10 SOL, at most 5 open positions, one buy capped at 1% of a
curve's real quote reserve, and qualification needs at least 20 distinct
mints traded with drawdown under 50%. So this bot trades small and rotates:

- A newly created coin is only watched. It becomes buyable once its real
  quote reserve reaches 1.5 SOL (other buyers have actually committed),
  it has seen at least 12 trades, and its curve price
  (virtual_quote / virtual_token) is at least 25% above the first price
  observed for it: momentum confirmed, not a lone create.
- Stake is 0.04 SOL, further capped by the 1%-of-reserve order cap; a
  coin whose cap is under 0.01 SOL is skipped for now, not forever.
- Exits, checked every batch against the curve price: take profit at
  2.2x cost, stop loss at 0.45x cost, and a time exit after 4500 slots
  (about 30 minutes) so slots keep freeing up for fresh mints and the
  20-distinct-mints guardrail is met by rotation, not by holding.
- A mint is bought at most once, ever: re-entering a faded coin is how
  paper accounts bleed fees. Slippage allowance is wide because fills
  are priced by the curve anyway and a refused fill costs a rotation.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = SOL * 4 // 100          # 0.04 SOL per coin
MIN_CAP = SOL // 100            # need the order cap to allow >= 0.01 SOL
MIN_REAL_RESERVE = SOL * 6 // 5  # 1.2 SOL of real quote in the curve
MIN_TRADES = 12
MOMENTUM_NUM, MOMENTUM_DEN = 5, 4   # price >= 1.25x first observed
TAKE_PROFIT_NUM, TAKE_PROFIT_DEN = 11, 5   # value >= 2.2x cost
STOP_LOSS_NUM, STOP_LOSS_DEN = 9, 20       # value <= 0.45x cost
MAX_HOLD_SLOTS = 4500
MAX_SLIPPAGE_BPS = 10_000

first_price = {}   # mint -> (virtual_quote, virtual_token) first seen
bought = set()     # mints ever bought (never re-enter)
entry_slot = {}    # mint -> slot of the batch that decided the buy
selling = set()    # mints with a sell already sent


def price_above(curve, num, den, base):
    """curve price >= num/den * base price, cross-multiplied exactly."""
    bq, bt = base
    return curve.virtual_quote_reserves * bt * den >= num * bq * curve.virtual_token_reserves


def position_value(curve, tokens):
    """Lamport value of `tokens` at the curve price (before impact)."""
    if curve.virtual_token_reserves == 0:
        return 0
    return tokens * curve.virtual_quote_reserves // curve.virtual_token_reserves


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    # Remember the first price of every curve we see.
    for mint, curve in state.curves.items():
        if mint not in first_price and curve.virtual_token_reserves > 0:
            first_price[mint] = (curve.virtual_quote_reserves, curve.virtual_token_reserves)

    # Exits first: they free position slots for the buys below.
    for mint, holding in list(state.positions.items()):
        if mint in selling or len(orders) >= caps["max_orders_per_batch"]:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        value = position_value(curve, holding.token_amount)
        cost = holding.cost_lamports
        age = state.slot - entry_slot.get(mint, state.slot)
        if (
            value * TAKE_PROFIT_DEN >= cost * TAKE_PROFIT_NUM
            or value * STOP_LOSS_DEN <= cost * STOP_LOSS_NUM
            or age >= MAX_HOLD_SLOTS
        ):
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            selling.add(mint)

    # Buys: confirmed momentum only, one shot per mint.
    slots = caps["max_open_positions"] - state.committed_position_count()
    for e in batch["events"]:
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        mint = e["mint"]
        if mint in bought or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < MIN_REAL_RESERVE or curve.trades < MIN_TRADES:
            continue
        base = first_price.get(mint)
        if base is None or not price_above(curve, MOMENTUM_NUM, MOMENTUM_DEN, base):
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_CAP:
            continue
        amount = min(cap, STAKE)
        if free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })
        bought.add(mint)
        entry_slot[mint] = state.slot
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
