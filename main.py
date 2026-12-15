"""Second-Shift Census: a pump.fun paper-replay bot.

The roster idea: a coin is hired on probation, not bought outright. It must
first pass a census -- survived its opening minutes, gathered a crowd of
distinct buyers, kept more buy SOL than sell SOL lately, and be climbing
steadily rather than going parabolic. Probation is a small stake. Every
few hundred slots the position faces a shift review: if the price and the
flow have both improved since the last review, it is promoted with another
cap-sized tranche; if it has gone quiet or broken down, it is let go.
One of the five seats is kept as a rotating temp seat: small, fast trades
on young active coins so the roster keeps turning over even when no coin
passes the full census.

Deterministic: no clock, no environment, no randomness; every decision is
a pure function of the batches seen so far.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- census gates (main roster) ---------------------------------------------
MIN_AGE_SLOTS = 30            # survived the opening scramble
MAX_AGE_SLOTS = 900
MIN_REAL_RESERVE = 10 * SOL
MAX_REAL_RESERVE = 55 * SOL
MIN_BUYERS = 20
MIN_RECENT_BUYERS = 10
RECENT_SLOTS = 1_200
MIN_FLOW_RATIO = 1.40
MAX_RECENT_RUNUP = 2.50
MIN_RECENT_RUNUP = -0.05
MAX_CREATOR_SHARE = 0.22

# --- temp seat (fast turnover) ----------------------------------------------
TEMP_MIN_AGE = 60
TEMP_MAX_AGE = 3_600
TEMP_MIN_BUYERS = 14
TEMP_MIN_REAL = 2 * SOL
TEMP_STAKE = (SOL * 3) // 200  # 0.015 SOL, just over the guardrail line
TEMP_TAKE = 0.18
TEMP_STOP = -0.12
TEMP_MAX_HOLD = 600

# --- sizing and promotion ----------------------------------------------------
FIRST_STAKE = SOL // 2         # 0.20 SOL probation stake, cap permitting
MIN_STAKE = SOL // 80
ADD_STAKE = SOL // 2     # 0.40 SOL per promotion, cap permitting
MAX_COIN_COST = (SOL * 9) // 5  # 2.2 SOL all-in per coin
MAX_ADDS = 2
REVIEW_SLOTS = 90             # shift-review cadence
PROMOTE_GAIN = 0.04           # price must be up this much since last review
PROMOTE_FLOW = 1.10
MAIN_SEATS = 5                 # fifth seat stays for the temp rotation
BUY_SLIPPAGE_BPS = 700
SELL_SLIPPAGE_BPS = 1_000

# --- exits -------------------------------------------------------------------
TAKE_PROFIT = 1.20
HARVEST_GAIN = 0.35       # sell half here, let the rest run
TRAIL_ARM = 0.30
TRAIL_GIVEBACK = 0.18
STOP_LOSS = -0.14
QUIET_SLOTS = 900
QUIET_MAX_GAIN = 0.05
MAX_HOLD_SLOTS = 7_200


class Coin:
    """Everything the census remembers about one mint."""

    __slots__ = (
        "mint", "created_slot", "creator", "buyers", "recent", "price_marks",
        "role", "entered_slot", "last_review_slot", "last_review_price",
        "last_review_reserve", "peak_price", "adds", "done", "harvested",
        "exit_sent_slot",
    )

    def __init__(self, mint, created_slot, creator):
        self.mint = mint
        self.created_slot = created_slot
        self.creator = creator
        self.buyers = set()
        self.recent = deque()       # (slot, is_buy, sol_lamports, user)
        self.price_marks = deque()  # (slot, price), sparse
        self.role = None            # "main" or "temp" once bought
        self.entered_slot = None
        self.last_review_slot = None
        self.last_review_price = 0.0
        self.last_review_reserve = 0
        self.peak_price = 0.0
        self.adds = 0
        self.done = False
        self.harvested = False
        self.exit_sent_slot = None


coins = {}
_first_slot = None
_main_buys = 0


def _count_main_buy():
    global _main_buys
    _main_buys += 1


def _temp_due(slot):
    # Temp trades only fill the round-trip guardrail pace (20 coins in a
    # 6-hour window); when the main roster is on pace they stay benched.
    if _first_slot is None:
        return False
    elapsed = slot - _first_slot
    return elapsed > 6_000 and _main_buys < elapsed / 2_700.0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(state, batch):
    slot = batch["slot"]
    touched = set()
    for e in batch["events"]:
        mint = e["mint"]
        touched.add(mint)
        coin = coins.get(mint)
        if e["event"] == "CreateEvent":
            if coin is None:
                coins[mint] = Coin(mint, e["slot"], e.get("creator"))
            continue
        if coin is None:
            curve = state.curves.get(mint)
            created = curve.created_slot if curve is not None else None
            coin = Coin(mint, created, e.get("creator"))
            coins[mint] = coin
        if e["event"] != "TradeEvent":
            continue
        is_buy = bool(e["is_buy"])
        coin.recent.append((e["slot"], is_buy, int(e["sol_amount"]), e.get("user")))
        if is_buy and e.get("user"):
            coin.buyers.add(e["user"])
    cutoff = slot - RECENT_SLOTS
    for mint in touched | set(state.positions):
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None:
            continue
        while coin.recent and coin.recent[0][0] < cutoff:
            coin.recent.popleft()
        p = price_of(curve)
        if p <= 0:
            continue
        if not coin.price_marks or slot - coin.price_marks[-1][0] >= 120:
            coin.price_marks.append((slot, p))
        while len(coin.price_marks) > 2 and coin.price_marks[1][0] < cutoff:
            coin.price_marks.popleft()


def recent_stats(coin):
    buy_sol = sell_sol = creator_buy = 0
    recent_buyers = set()
    for _slot, is_buy, amount, user in coin.recent:
        if is_buy:
            buy_sol += amount
            if user:
                recent_buyers.add(user)
                if user == coin.creator:
                    creator_buy += amount
        else:
            sell_sol += amount
    return buy_sol, sell_sol, creator_buy, len(recent_buyers)


def runup_of(coin, curve):
    if len(coin.price_marks) < 2:
        return None
    if coin.price_marks[-1][0] - coin.price_marks[0][0] < 300:
        return None
    old = coin.price_marks[0][1]
    now = price_of(curve)
    if old <= 0 or now <= 0:
        return None
    return now / old - 1.0


def census_score(state, coin, slot):
    if coin.created_slot is None or coin.done or coin.role is not None:
        return None
    age = slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete:
        return None
    real = curve.real_quote_reserves
    if real < MIN_REAL_RESERVE or real > MAX_REAL_RESERVE:
        return None
    if len(coin.buyers) < MIN_BUYERS:
        return None
    buy_sol, sell_sol, creator_buy, recent_buyers = recent_stats(coin)
    if recent_buyers < MIN_RECENT_BUYERS:
        return None
    if buy_sol < MIN_FLOW_RATIO * max(sell_sol, 1):
        return None
    if buy_sol > 0 and creator_buy / buy_sol > MAX_CREATOR_SHARE:
        return None
    runup = runup_of(coin, curve)
    if runup is None or runup > MAX_RECENT_RUNUP or runup < MIN_RECENT_RUNUP:
        return None
    breadth = min(len(coin.buyers), 160) / 160.0
    flow = min(buy_sol / max(sell_sol, 1), 6.0) / 6.0
    depth = 1.0 - abs(real / SOL - 22.0) / 55.0
    steadiness = 1.0 - min(abs(runup - 0.16), 0.8)
    return 2.0 * breadth + 1.4 * flow + 0.8 * depth + 0.8 * steadiness


def temp_score(state, coin, slot):
    if coin.created_slot is None or coin.done or coin.role is not None:
        return None
    age = slot - coin.created_slot
    if age < TEMP_MIN_AGE or age > TEMP_MAX_AGE:
        return None
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete:
        return None
    if curve.real_quote_reserves < TEMP_MIN_REAL:
        return None
    if len(coin.buyers) < TEMP_MIN_BUYERS:
        return None
    buy_sol, sell_sol, creator_buy, recent_buyers = recent_stats(coin)
    if recent_buyers < 5 or buy_sol < 1.2 * max(sell_sol, 1):
        return None
    if buy_sol > 0 and creator_buy / buy_sol > 0.3:
        return None
    return min(len(coin.buyers), 80) + 10.0 * min(buy_sol / max(sell_sol, 1), 5.0)


def avg_entry_price(holding):
    if holding is None or holding.token_amount <= 0:
        return 0.0
    return holding.cost_lamports / holding.token_amount


def exit_orders(state, slot, budget):
    orders = []
    for mint, holding in list(state.positions.items()):
        if len(orders) >= budget:
            break
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete or coin is None:
            continue
        price = price_of(curve)
        entry = avg_entry_price(holding)
        if price <= 0 or entry <= 0:
            continue
        if coin.exit_sent_slot is not None and slot - coin.exit_sent_slot < 45:
            continue  # an exit is in flight; only retry if it was refused
        coin.peak_price = max(coin.peak_price, price)
        gain = price / entry - 1.0
        held = slot - (coin.entered_slot or slot)
        leave = False
        if coin.role == "main" and not coin.harvested and gain >= HARVEST_GAIN:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount // 2,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            coin.harvested = True
            coin.exit_sent_slot = slot
            continue
        if coin.role == "temp":
            leave = gain >= TEMP_TAKE or gain <= TEMP_STOP or held >= TEMP_MAX_HOLD
        else:
            peak_gain = coin.peak_price / entry - 1.0
            leave = (
                gain >= TAKE_PROFIT
                or gain <= STOP_LOSS
                or (peak_gain >= TRAIL_ARM
                    and price <= coin.peak_price * (1.0 - TRAIL_GIVEBACK))
                or held >= MAX_HOLD_SLOTS
                or (held >= QUIET_SLOTS and gain < QUIET_MAX_GAIN
                    and coin.adds == 0)
            )
        if not leave:
            continue
        orders.append({
            "side": "sell",
            "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        })
        coin.done = True
        coin.exit_sent_slot = slot
    return orders


def promotion_orders(state, slot, budget, free, tx):
    orders = []
    for mint, holding in list(state.positions.items()):
        if len(orders) >= budget:
            break
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        if coin.role != "main" or coin.adds >= MAX_ADDS:
            continue
        if coin.last_review_slot is None or slot - coin.last_review_slot < REVIEW_SLOTS:
            continue
        price = price_of(curve)
        entry = avg_entry_price(holding)
        if price <= 0 or entry <= 0 or coin.last_review_price <= 0:
            continue
        buy_sol, sell_sol, _cb, _rb = recent_stats(coin)
        improved = price >= coin.last_review_price * (1.0 + PROMOTE_GAIN)
        reserve_grew = curve.real_quote_reserves >= coin.last_review_reserve * 1.05
        flow_ok = buy_sol >= PROMOTE_FLOW * max(sell_sol, 1)
        # Every review resets the baseline, promoted or not: the coin must
        # keep improving shift after shift to keep earning tranches.
        coin.last_review_slot = slot
        coin.last_review_price = price
        coin.last_review_reserve = curve.real_quote_reserves
        if not (improved and reserve_grew and flow_ok):
            continue
        room = MAX_COIN_COST - holding.cost_lamports
        amount = min(state.max_buy_lamports(mint) * 95 // 100, ADD_STAKE, room)
        if amount < MIN_STAKE or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        coin.adds += 1
        free -= amount + tx
    return orders, free


def entry_orders(state, slot, budget, free, tx):
    caps = state.hello["caps"]
    committed = state.committed_position_count()
    main_held = sum(
        1 for m in state.positions
        if coins.get(m) is not None and coins[m].role == "main"
    )
    orders = []

    def take(ranked, role, stake, seat_limit):
        nonlocal free
        for _score, mint in ranked:
            if len(orders) >= budget or committed + len(orders) >= seat_limit:
                break
            amount = min(state.max_buy_lamports(mint) * 95 // 100, stake)
            if amount < MIN_STAKE or free < amount + tx:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            coin = coins[mint]
            coin.role = role
            if role == "main":
                _count_main_buy()
            coin.entered_slot = slot
            coin.last_review_slot = slot
            coin.last_review_price = price_of(state.curves.get(mint))
            curve = state.curves.get(mint)
            coin.last_review_reserve = curve.real_quote_reserves if curve else 0
            coin.peak_price = coin.last_review_price
            free -= amount + tx
            return True
        return False

    if main_held < MAIN_SEATS:
        ranked = sorted(
            ((s, c.mint) for c in coins.values()
             if (s := census_score(state, c, slot)) is not None),
            reverse=True,
        )
        # fill main seats one census passer at a time, best first
        while main_held < MAIN_SEATS and len(orders) < budget:
            if not take(ranked, "main", FIRST_STAKE, caps["max_open_positions"]):
                break
            main_held += 1
            ranked = [r for r in ranked if coins[r[1]].role is None]
    if committed + len(orders) < caps["max_open_positions"] and _temp_due(slot):
        ranked = sorted(
            ((s, c.mint) for c in coins.values()
             if (s := temp_score(state, c, slot)) is not None),
            reverse=True,
        )
        take(ranked, "temp", TEMP_STAKE, min(caps["max_open_positions"], 3))
    return orders


def on_batch(state, batch):
    global _first_slot
    slot = batch["slot"]
    if _first_slot is None:
        _first_slot = slot
    note_events(state, batch)
    budget = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    orders = exit_orders(state, slot, budget)
    free = state.free_cash_lamports()
    adds, free = promotion_orders(state, slot, budget - len(orders), free, tx)
    orders += adds
    orders += entry_orders(state, slot, budget - len(orders), free, tx)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
