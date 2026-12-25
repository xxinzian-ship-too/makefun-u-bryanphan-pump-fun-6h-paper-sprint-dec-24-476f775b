"""Paper sprint bot: chase curves whose real quote reserves are climbing.

Deterministic, standard library only, no network and no real funds.  The
vendor shim owns the wire protocol; this file only turns each batch snapshot
into a short list of buy/sell orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# Tuning knobs, kept together so the whole risk posture is visible at once.
RESERVE_FLOOR = 3 * SOL          # ignore curves with almost no real quote in them
GROWTH_WINDOW = 6                # batches of reserve history used for momentum
GROWTH_MIN = 0.12                # reserves must be up at least this fraction
STAKE_FRACTION = 0.10            # of free cash, per fresh entry
STAKE_CEILING = SOL // 2         # never more than half a SOL on one curve
STOP_LOSS = -0.28
TAKE_PROFIT = 0.90
TRAIL_ARM = 0.35                 # trailing exit only arms after this gain
TRAIL_DROP = 0.28                # give back this much from the peak, then leave
MAX_HOLD_BATCHES = 500
BUY_SLIPPAGE_BPS = 700
SELL_SLIPPAGE_BPS = 900


class ReserveTape:
    """Rolling memory of real quote reserves, one short deque per mint."""

    def __init__(self):
        self.samples = {}

    def note(self, mint, reserves):
        tape = self.samples.get(mint)
        if tape is None:
            tape = self.samples[mint] = deque(maxlen=GROWTH_WINDOW + 1)
        if not tape or tape[-1] != reserves:
            tape.append(reserves)

    def climb(self, mint):
        """Fractional reserve growth across the tape, or None if too short."""
        tape = self.samples.get(mint)
        if not tape or len(tape) < 3 or tape[0] <= 0:
            return None
        return tape[-1] / tape[0] - 1.0


class PositionDiary:
    """When we first saw each holding, and the best mark it has shown."""

    def __init__(self):
        self.first_seen = {}
        self.best_mark = {}

    def refresh(self, state, marks):
        live = set(state.positions)
        for mint in list(self.first_seen):
            if mint not in live:
                del self.first_seen[mint]
                self.best_mark.pop(mint, None)
        for mint in live:
            self.first_seen.setdefault(mint, state.seq)
            mark = marks.get(mint)
            if mark is not None:
                self.best_mark[mint] = max(mark, self.best_mark.get(mint, mark))


def curve_mark(state, mint):
    """Rough lamport value of the holding at the curve's virtual price."""
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None:
        return None
    if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
        return None
    return holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves


def exit_orders(state, diary, marks, budget):
    """Sell anything that hit a stop, a target, a trail, or its time limit."""
    orders = []
    for mint, holding in sorted(state.positions.items()):
        if len(orders) >= budget:
            break
        curve = state.curves.get(mint)
        mark = marks.get(mint)
        cost = holding.cost_lamports
        gain = (mark / cost - 1.0) if (mark is not None and cost > 0) else None
        peak = diary.best_mark.get(mint)
        aged = state.seq - diary.first_seen.get(mint, state.seq)
        reason = None
        if curve is not None and curve.complete:
            reason = "complete"
        elif gain is not None and gain <= STOP_LOSS:
            reason = "stop"
        elif gain is not None and gain >= TAKE_PROFIT:
            reason = "target"
        elif (peak is not None and mark is not None and cost > 0
              and peak / cost - 1.0 >= TRAIL_ARM and mark <= peak * (1.0 - TRAIL_DROP)):
            reason = "trail"
        elif aged >= MAX_HOLD_BATCHES:
            reason = "time"
        if reason:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
    return orders


def entry_candidates(state, tape):
    """Rank fresh curves by reserve climb, skipping anything already touched."""
    busy = set(state.positions)
    for pending in state.pending.values():
        busy.add(pending.order["mint"])
    ranked = []
    for mint, curve in state.curves.items():
        if mint in busy or curve.complete:
            continue
        if curve.real_quote_reserves < RESERVE_FLOOR:
            continue
        climb = tape.climb(mint)
        if climb is None or climb < GROWTH_MIN:
            continue
        # Prefer strong climbs, with a mild bonus for deeper reserves.
        score = climb + min(curve.real_quote_reserves / (100 * SOL), 0.25)
        ranked.append((score, mint))
    ranked.sort(reverse=True)
    return [mint for _, mint in ranked]


def make_handler():
    tape = ReserveTape()
    diary = PositionDiary()

    def on_batch(state, batch):
        for mint, curve in state.curves.items():
            tape.note(mint, curve.real_quote_reserves)
        marks = {mint: curve_mark(state, mint) for mint in state.positions}
        diary.refresh(state, marks)

        order_cap = state.hello["caps"]["max_orders_per_batch"]
        orders = exit_orders(state, diary, marks, order_cap)

        room = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        # Sells decided now do not free a slot until they fill, so stay strict.
        fee = state.tx_fee_lamports()
        cash = state.free_cash_lamports()
        for mint in entry_candidates(state, tape):
            if room <= 0 or len(orders) >= order_cap:
                break
            stake = min(int(cash * STAKE_FRACTION), STAKE_CEILING, state.max_buy_lamports(mint))
            if stake <= fee * 20 or stake + fee > cash:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": stake,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            cash -= stake + fee
            room -= 1
        return orders

    return on_batch


if __name__ == "__main__":
    makefun_bot.run(make_handler())
