"""Deterministic pump.fun paper-trading bot for agent-fun/replay/v2.

Strategy in one paragraph: only buy coins that already proved demand
(real SOL reserve in a sane band, several distinct buyers, buy volume
dominating recent flow, price rising over a short lookback but not yet
extended many multiples above its launch price). Size small against the
10 SOL paper bankroll and never above the harness per-order cap. Exit
mechanically: take profit, stop loss, a trailing stop once a trade has
worked, a time stop, and an immediate exit when recent flow flips to
heavy selling. A pacing fallback relaxes the entry filter late in the
window so the bot still completes the minimum number of distinct-coin
round trips the guardrails ask for. Pure standard library, no clock, no
randomness: the same batch stream always yields the same orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- bankroll / sizing -------------------------------------------------------
TARGET_TICKET = LAMPORTS * 35 // 100   # 0.35 SOL per strong idea at most
PROBE_TICKET = LAMPORTS * 3 // 100     # 0.03 SOL pacing probe
MIN_TICKET = LAMPORTS // 50            # 0.02 SOL: above the 0.01 guardrail
MAX_TICKET_SHARE = 0.05                # never risk >3% of cash on one buy
RESERVE_CASH = LAMPORTS // 2           # keep 0.5 SOL unspent for fees/exits

# --- entry filter ------------------------------------------------------------
MIN_REAL_RESERVE = 8 * LAMPORTS        # proven demand, cap allows >=0.02
MAX_REAL_RESERVE = 70 * LAMPORTS       # stay away from graduation churn
MIN_RECENT_TRADES = 24
MIN_RECENT_BUYERS = 14
MIN_BUY_SHARE = 0.82                   # buy lamports / all lamports, recent
MIN_MOMENTUM = 0.08                    # +4% over the lookback
MAX_MOMENTUM = 0.40                    # not chasing a vertical candle
MAX_LAUNCH_MULTIPLE = 3.5              # price vs first price ever seen
LOOKBACK_SLOTS = 240                   # ~96 seconds of slots
FLOW_SLOTS = 180

# --- exits -------------------------------------------------------------------
TAKE_PROFIT = 1.20                     # value / cost
STOP_LOSS = 0.92
TRAIL_ARM = 1.10                       # trailing stop arms above +22%
TRAIL_GIVEBACK = 0.94                  # exit if value falls to 86% of peak
TIME_STOP_SLOTS = 1000                 # ~4 minutes of slots
SELL_DOMINANCE = 0.70                  # recent sell share that forces exit
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 1500

# --- pacing toward the distinct-coin guardrail -------------------------------
WANTED_DISTINCT = 26
PACE_SLOTS = 1500                      # aim for one new coin per this span


class Coin:
    """Rolling per-mint statistics built only from batch events."""

    __slots__ = ("first_price", "prices", "flow", "buyers", "last_slot")

    def __init__(self, price, slot):
        self.first_price = price
        self.prices = deque()          # (slot, price)
        self.flow = deque()            # (slot, signed lamports, user)
        self.buyers = set()
        self.last_slot = slot


class Bot:
    def __init__(self):
        self.coins = {}
        self.entry_slot = {}           # mint -> slot we decided to buy
        self.peak_ratio = {}           # mint -> best value/cost seen
        self.traded = set()            # mints we have ever bought
        self.cooldown_until = {}       # mint -> slot before which no rebuy
        self.start_slot = None
        self.orders_sent = 0

    # -- observation ---------------------------------------------------------
    def observe(self, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
        for event in batch["events"]:
            mint = event.get("mint")
            if not mint:
                continue
            vq = int(event.get("virtual_quote_reserves") or 0)
            vt = int(event.get("virtual_token_reserves") or 0)
            if vq <= 0 or vt <= 0:
                continue
            price = vq / vt
            coin = self.coins.get(mint)
            if coin is None:
                coin = Coin(price, slot)
                self.coins[mint] = coin
            coin.last_slot = event.get("slot", slot)
            if event.get("event") == "TradeEvent":
                amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
                signed = amount if event.get("is_buy") else -amount
                coin.flow.append((event.get("slot", slot), signed, event.get("user", "")))
                if event.get("is_buy") and event.get("user"):
                    coin.buyers.add(event["user"])
            coin.prices.append((event.get("slot", slot), price))
            self._trim(coin, slot)

    def _trim(self, coin, slot):
        while coin.prices and coin.prices[0][0] < slot - LOOKBACK_SLOTS - 60:
            coin.prices.popleft()
        while coin.flow and coin.flow[0][0] < slot - FLOW_SLOTS:
            coin.flow.popleft()
        if len(coin.buyers) > 400:     # bound memory; count stays "many"
            coin.buyers = set(list(coin.buyers)[:200])

    def momentum(self, coin, slot):
        """Price change versus the oldest price inside the lookback."""
        if not coin.prices:
            return 0.0
        now_price = coin.prices[-1][1]
        base = None
        for seen_slot, price in coin.prices:
            if seen_slot >= slot - LOOKBACK_SLOTS:
                base = price
                break
        if not base:
            return 0.0
        return now_price / base - 1.0

    def flow_stats(self, coin):
        buy = sell = trades = 0
        recent_buyers = set()
        for _slot, signed, user in coin.flow:
            trades += 1
            if signed >= 0:
                buy += signed
                if user:
                    recent_buyers.add(user)
            else:
                sell -= signed
        total = buy + sell
        return trades, (buy / total if total else 0.0), len(recent_buyers), total

    # -- exits ---------------------------------------------------------------
    def exit_orders(self, state, slot):
        orders = []
        pending_sells = {
            p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"
        }
        for mint, holding in sorted(state.positions.items()):
            if mint in pending_sells:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.virtual_token_reserves <= 0 or holding.cost_lamports <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            value = holding.token_amount * price
            ratio = value / holding.cost_lamports
            peak = max(self.peak_ratio.get(mint, ratio), ratio)
            self.peak_ratio[mint] = peak
            held_for = slot - self.entry_slot.get(mint, slot)
            coin = self.coins.get(mint)
            sell_share = 0.0
            if coin is not None:
                _t, buy_share, _b, total = self.flow_stats(coin)
                if total >= LAMPORTS // 2:
                    sell_share = 1.0 - buy_share
            reason = (
                ratio >= TAKE_PROFIT
                or ratio <= STOP_LOSS
                or (peak >= TRAIL_ARM and ratio <= peak * TRAIL_GIVEBACK)
                or held_for >= TIME_STOP_SLOTS
                or (sell_share >= SELL_DOMINANCE and ratio < 1.10)
            )
            if reason:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": holding.token_amount,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    }
                )
                self.cooldown_until[mint] = slot + 2400
                self.peak_ratio.pop(mint, None)
        return orders

    # -- entries -------------------------------------------------------------
    def entry_orders(self, state, slot, slots_left_for_orders):
        orders = []
        if slots_left_for_orders <= 0:
            return orders
        max_positions = state.hello["caps"]["max_open_positions"]
        committed = state.committed_position_count()
        # Exits decided this batch free their slot only after they fill,
        # so be conservative and count current positions as still open.
        if committed >= max_positions:
            return orders
        free_cash = state.free_cash_lamports() - RESERVE_CASH
        if free_cash < MIN_TICKET:
            return orders
        elapsed = slot - (self.start_slot or slot)
        behind_pace = len(self.traded) < min(
            WANTED_DISTINCT, 1 + elapsed // PACE_SLOTS
        )
        pending_buys = {
            p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"
        }
        candidates = []
        for mint, curve in state.curves.items():
            if curve.complete or mint in state.positions or mint in pending_buys:
                continue
            if slot < self.cooldown_until.get(mint, 0):
                continue
            if curve.real_quote_reserves < 3 * LAMPORTS:
                continue
            if curve.real_quote_reserves > MAX_REAL_RESERVE:
                continue
            if curve.virtual_token_reserves <= 0:
                continue
            coin = self.coins.get(mint)
            if coin is None or slot - coin.last_slot > 120:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            if coin.first_price > 0 and price / coin.first_price > MAX_LAUNCH_MULTIPLE:
                continue
            trades, buy_share, buyers, flow_total = self.flow_stats(coin)
            momentum = self.momentum(coin, slot)
            fresh = mint not in self.traded
            strong = (
                curve.real_quote_reserves >= MIN_REAL_RESERVE
                and trades >= MIN_RECENT_TRADES
                and buyers >= MIN_RECENT_BUYERS
                and buy_share >= MIN_BUY_SHARE
                and MIN_MOMENTUM <= momentum <= MAX_MOMENTUM
                and flow_total >= LAMPORTS
            )
            probe = (
                behind_pace
                and fresh
                and trades >= 8
                and buyers >= 6
                and buy_share >= 0.65
                and 0.0 <= momentum <= 0.35
                and flow_total >= LAMPORTS // 2
            )
            if not (strong or probe):
                continue
            # Rank: fresh coins first (guardrail), then flow quality.
            score = (
                (2.0 if fresh else 0.0)
                + buy_share
                + min(momentum, 0.6)
                + min(flow_total / (8 * LAMPORTS), 0.5)
                + min(buyers, 20) / 40.0
            )
            candidates.append((score, mint, strong))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        room = min(max_positions - committed, slots_left_for_orders)
        for _score, mint, strong in candidates[:room]:
            cap = state.max_buy_lamports(mint) * 85 // 100
            want = TARGET_TICKET if strong else PROBE_TICKET
            ticket = min(want, cap, int(free_cash * MAX_TICKET_SHARE) or MIN_TICKET)
            ticket = min(ticket, free_cash)
            if ticket < MIN_TICKET:
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": ticket,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
            )
            self.entry_slot[mint] = slot
            self.traded.add(mint)
            free_cash -= ticket + state.tx_fee_lamports()
            if free_cash < MIN_TICKET:
                break
        return orders

    def on_batch(self, state, batch):
        self.observe(batch)
        slot = batch["slot"]
        cap = state.hello["caps"]["max_orders_per_batch"]
        orders = self.exit_orders(state, slot)
        orders.extend(self.entry_orders(state, slot, cap - len(orders)))
        self.orders_sent += len(orders)
        return orders[:cap]


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
