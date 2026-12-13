"""Pump.fun 6h paper replay bot — deterministic momentum scalper.

Idea in one breath: most fresh pump.fun coins die within minutes, but a
coin that is already pulling in many distinct buyers, with buy volume
dwarfing sell volume and real SOL piling into the curve, often has one
more leg up. Buy that confirmation (never the launch itself), size by
the curve's own depth, and leave fast: a fixed take-profit, a hard stop,
a trailing give-back cap, and a time stop so no position can rot.

Everything is a pure function of the batches seen: no clock, no random,
no environment. Candidates are ranked by a score with the mint string
as tiebreak, so two runs of the same replay emit identical orders.
"""
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_REAL_SOL = 2 * SOL # curve must already hold real money
MAX_REAL_SOL = 30 * SOL # near graduation the easy leg is gone
MIN_BUYERS = 8 # distinct buyers in the lookback window
MIN_BUY_SELL_RATIO = 2.2 # buy SOL / sell SOL in the window
MIN_RISE_BPS = 500 # implied rise at least 5% over the window
MAX_RISE_BPS = 6000 # ...but not already vertical (+60%)
MAX_WHALE_SHARE_BPS = 4500      # one buyer may not be >45% of buy volume
WINDOW_SLOTS = 1200 # ~8 minutes of flow
COOLDOWN_SLOTS = 3600 # no re-entry into a mint we just left

# --- sizing / exits ------------------------------------------------------
TARGET_BUY = SOL // 5  # strict-tier size
MIN_BUY = 2 * SOL // 100        # 0.02 SOL: clears the 0.01 round-trip bar
TAKE_PROFIT_BPS = 7000 # +70% over cost: take it
STOP_BPS = -2200 # -22%: the leg is not coming
TRAIL_ARM_BPS = 3000 # once well in profit, protect the gain...
TRAIL_GIVEBACK_BPS = 2000 # ...selling if price falls 20% off peak
TIME_STOP_SLOTS = 1200 # ~8 minutes without working = leave
SLIPPAGE_BPS = 900


class Coin:
    """Rolling flow stats for one mint, built only from TradeEvents."""

    __slots__ = ("trades", "first_slot", "last_price", "peak_since_entry")

    def __init__(self, slot):
        self.trades = deque()   # (slot, is_buy, sol_amount, user)
        self.first_slot = slot
        self.last_price = 0.0   # virtual SOL per token, scaled
        self.peak_since_entry = 0.0


coins = {}
entered_at = {}     # mint -> slot our buy was decided
left_at = {}        # mint -> slot we last sold (cooldown anchor)
traded_mints = set()


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(state, batch):
    """Fold this batch's trades into per-coin windows; return touched mints."""
    touched = []
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(batch["slot"])
        coin.trades.append(
            (batch["slot"], bool(e["is_buy"]), int(e["sol_amount"]), e["user"])
        )
        coin.last_price = price_of(state.curves.get(mint)) or coin.last_price
        if mint not in touched:
            touched.append(mint)
    # Trim windows lazily for touched coins only: untouched ones are
    # never scored, and their stale trades are dropped when next seen.
    cutoff = batch["slot"] - WINDOW_SLOTS
    for mint in touched:
        trades = coins[mint].trades
        while trades and trades[0][0] < cutoff:
            trades.popleft()
    return touched


def window_stats(coin):
    buy_sol = sell_sol = 0
    buyers = {}
    for _slot, is_buy, sol, user in coin.trades:
        if is_buy:
            buy_sol += sol
            buyers[user] = buyers.get(user, 0) + sol
        else:
            sell_sol += sol
    whale = max(buyers.values()) if buyers else 0
    return buy_sol, sell_sol, len(buyers), whale


def entry_score(state, mint, slot):
    """Score a candidate, or None if any hard filter fails."""
    curve = state.curves.get(mint)
    coin = coins.get(mint)
    if curve is None or coin is None or curve.complete:
        return None
    if not (MIN_REAL_SOL <= curve.real_quote_reserves <= MAX_REAL_SOL):
        return None
    if slot - left_at.get(mint, -10**9) < COOLDOWN_SLOTS:
        return None
    buy_sol, sell_sol, n_buyers, whale = window_stats(coin)
    strict = (
        n_buyers >= MIN_BUYERS
        and buy_sol >= SOL // 5
        and buy_sol >= MIN_BUY_SELL_RATIO * max(sell_sol, 1)
    )
    loose = n_buyers >= 3 and buy_sol >= SOL // 10 and buy_sol >= sell_sol
    if not (strict or loose):
        return None
    if whale * 10_000 > MAX_WHALE_SHARE_BPS * buy_sol:
        return None
    # Price rise across the window: compare the curve price now with
    # the price implied by the oldest trade still in the window. We do
    # not store old reserves, so approximate the start price from the
    # flow: net SOL in over the window against current real reserves.
    net_in = buy_sol - sell_sol
    base = max(curve.real_quote_reserves - net_in, SOL)
    rise_bps = int(10_000 * net_in / base)
    if strict and not (MIN_RISE_BPS <= rise_bps <= MAX_RISE_BPS):
        return None
    if not strict and not (-2000 <= rise_bps <= 8000):
        return None
    # Prefer broad, one-sided flow into a deepening curve; prefer mints
    # we have not traded yet so the 20-coin guardrail fills early.
    fresh_bonus = 0 if mint in traded_mints else 10**18
    tier_bonus = 10**21 if strict else 0
    return tier_bonus + fresh_bonus + buy_sol * n_buyers // max(sell_sol, SOL // 100), strict


def exit_orders(state, slot):
    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in sorted(state.positions):
        if mint in pending_mints:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        coin = coins.get(mint)
        price = price_of(curve)
        if price <= 0 or holding.cost_lamports <= 0:
            continue
        value = holding.token_amount * price
        gain_bps = int(10_000 * (value - holding.cost_lamports) / holding.cost_lamports)
        if coin is not None:
            coin.peak_since_entry = max(coin.peak_since_entry, price)
        held_slots = slot - entered_at.get(mint, slot)
        reason = None
        if gain_bps >= TAKE_PROFIT_BPS:
            reason = "take-profit"
        elif gain_bps <= STOP_BPS:
            reason = "stop"
        elif (
            coin is not None
            and coin.peak_since_entry > 0
            and gain_bps >= TRAIL_ARM_BPS // 2
            and price * 10_000 <= coin.peak_since_entry * (10_000 - TRAIL_GIVEBACK_BPS)
        ):
            reason = "trailing give-back"
        elif held_slots >= TIME_STOP_SLOTS and gain_bps < 800:
            reason = "time stop"
        if reason:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }
            )
            left_at[mint] = slot
            if coin is not None:
                coin.peak_since_entry = 0.0
    return orders


def entry_orders(state, touched, slot, slots_left):
    orders = []
    if slots_left <= 0:
        return orders
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    scored = []
    for mint in touched:
        if mint in state.positions or mint in pending_mints:
            continue
        scored_entry = entry_score(state, mint, slot)
        if scored_entry is not None:
            score, strict = scored_entry
            if strict or (mint not in traded_mints and len(traded_mints) < 80):
                scored.append((-score, mint, strict))
    scored.sort()
    free_cash = state.free_cash_lamports()
    open_count = state.committed_position_count()
    max_open = state.hello["caps"]["max_open_positions"]
    for _neg_score, mint, strict in scored:
        if len(orders) >= slots_left or open_count >= max_open:
            break
        cap = state.max_buy_lamports(mint)
        target = TARGET_BUY if strict else 21 * SOL // 1000
        amount = min(target, cap * 9 // 10, free_cash // 2)
        if amount < MIN_BUY:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            }
        )
        entered_at[mint] = slot
        traded_mints.add(mint)
        coin = coins.get(mint)
        if coin is not None:
            coin.peak_since_entry = price_of(state.curves.get(mint))
        free_cash -= amount + state.tx_fee_lamports()
        open_count += 1
    return orders


def on_batch(state, batch):
    touched = note_events(state, batch)
    slot = batch["slot"]
    max_orders = state.hello["caps"]["max_orders_per_batch"]
    orders = exit_orders(state, slot)
    orders += entry_orders(state, touched, slot, max_orders - len(orders))
    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
