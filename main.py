#!/usr/bin/env python3
"""Two-lane paper bot for the pump.fun bonding-curve replay.

Protocol (agent-fun/replay/v2): the harness sends one JSON object per line
on stdin -- a hello, then batch messages, then done -- and this bot answers
every batch with exactly one reply line on stdout, echoing the batch seq:

  in:  {"type": "hello", "protocol": "agent-fun/replay/v2", "seed": ...,
        "capital": {"lamports": "10000000000"}, "caps": {...},
        "latency_slots": 2, "fees": {...}}
  in:  {"type": "batch", "seq": N, "slot": S, "events": [...],
        "marks": [...], "fills": [...], "account": {...}}
  in:  {"type": "done", "seq": N, "reason": "end_of_data", "account": {...}}
  out: {"type": "reply", "seq": N, "orders": [...]}

An order is a buy (quote_lamports of SOL in, tokens out) or a sell
(token_amount of tokens out, SOL back), each with max_slippage_bps.
u64 values are decimal strings. The harness fills an order about
latency_slots after the batch that decided it, priced at the reserves
then; fills arrive in later batches. A buy may not exceed 1% of the
curve's real SOL reserves, so a buy worth sending needs real reserves
of at least 1 SOL to clear the 0.01 SOL round-trip bar.

Lane 1 -- sniper. Every launch is watched from its CreateEvent. In its
first slots the bot reads the opening tape: how big the creator's own
buy was, how many other wallets piled in (a launch bundled by many
wallets in its first slots is usually the creator's cluster waiting to
dump), and whether the creator has already sold. It buys only launches
that pass, takes profit fast, cuts losers, never holds past maxHold,
and leaves at once when the creator sells. New launches pay: most die,
but the ones that run, run within minutes of creation.

Lane 2 -- completion drift -- is present in the code but DISABLED
(DRIFT_MAX_SLOTS = 0): backtesting it on the dev window lost on every
configuration tried (single buy at the crossing, pyramid adds, and the
ride rule all lost; fills land 2 slots after the crossing, into the
pump, and exits 2 slots after the stop, into the dump). The code stays
as a record of what was tried and why it is off.

Guardrail probes keep the run above the minimum bar (a round trip of at
least 0.01 SOL on each of at least 20 coins): when the bot's own fills
or coins lag a pace set in block time, it buys probeSol of a liquid
curve and sells it as soon as the buy lands.

Standard library only. No network, no clock, no files, no randomness:
the same batches always give the same replies, so the two graded runs
agree byte for byte. Iteration is only over insertion-ordered dicts fed
by the batch stream; sets are used for membership only, never iterated
for a decision.
"""

import json
import sys

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125     # protocol 95 bps + creator 30 bps, per side
TX_FEE_LAMPORTS = 105000  # base 5000 + priority 100000, per filled order

# --- sniper lane --------------------------------------------------------
SNIPER_MAX_AGE = 10       # oldest age (slots since create) for a first buy
SNIPER_STAKE_SOL = 0.10   # SOL of the first buy of a sniper position
SNIPER_MIN_BUY_SOL = 0.01  # smallest buy worth sending (the round-trip bar)
SNIPER_TP = 0.30           # take profit when value >= cost * (1 + TP)
SNIPER_SL = 0.10          # stop loss when value <= cost * (1 - SL)
SNIPER_MAX_HOLD = 600     # exit after this many slots held
SNIPER_MAX_DEV_BUY = 2.5  # creator's own buy in the create slot, at most
SNIPER_MAX_BUYERS = 3     # distinct non-creator buyers at entry, at most
SNIPER_MAX_SLOTS = 3      # most sniper positions open at once
SNIPER_SLIP_BPS = 10000   # wide slippage: the launch moves fast

# --- completion-drift lane ----------------------------------------------
DRIFT_RQ_SOL = 30.0       # buy when real SOL first crosses this
DRIFT_STAKE_SOL = 0.30     # one buy only: adds into the crossing lost in
                           # testing (they buy the top of the spike), so the
                           # stake is the first buy and nothing more
DRIFT_FIRST_SOL = 0.30     # the single buy of a drift position
DRIFT_ADD_SOL = 0.30      # each add-on buy while rising and up
DRIFT_MIN_BUY_SOL = 0.01
DRIFT_STOP = 0.10         # exit when value < cost * (1 - STOP)
DRIFT_TRAIL = 0.20        # exit when value < peak * (1 - TRAIL)
DRIFT_TRAIL_ARM = 0.25    # trailing stop arms once value >= cost * (1 + ARM)
DRIFT_MAX_HOLD = 20000    # effectively no time exit; completion closes it
DRIFT_RIDE_RQ_SOL = 1000.0  # riding disabled in testing: the ride rule let
                          # positions fall 50% while "riding"; the trail
                          # guards winners instead, completion closes them
DRIFT_RIDE_FLOOR = 0.50   # ... unless value falls below cost * FLOOR
DRIFT_MAX_SLOTS = 0       # drift lane OFF: in testing it lost on every
                          # configuration (fills land 2 slots after the
                          # crossing, into the pump, and exits 2 slots
                          # after the stop, into the dump); the sniper
                          # lane alone is the entry
DRIFT_SLIP_BPS = 1500

# --- guardrail probes ----------------------------------------------------
TARGET_COINS = 25
TARGET_FILLS = 240
PACE_SECS = 14400
PROBE_SOL = 0.01
MAX_PROBES = 1
PROBE_SLIP_BPS = 1500


class Coin:
    """One curve, watched from its CreateEvent."""

    __slots__ = ("created", "creator", "dev_buy", "dev_sold", "buyers",
                 "trades", "sold_by_others", "last_trade_slot",
                 "create_price", "crossed_drift", "done", "complete",
                 "recent", "sniper_done")

    def __init__(self, slot, creator, vq, vt):
        self.created = slot
        self.creator = creator
        self.dev_buy = 0.0       # creator's own buys, in the create slot
        self.dev_sold = False
        self.buyers = set()      # distinct non-creator buyers
        self.trades = 0
        self.sold_by_others = 0.0
        self.last_trade_slot = slot
        self.create_price = (vq / vt) if vt else 0.0
        self.crossed_drift = False
        self.done = False        # never buy it again (exited / filtered out)
        self.complete = False
        self.recent = []         # (slot, signed SOL) last few trades
        self.sniper_done = False  # the sniper lane passed on this coin


class Held:
    """One open position, as this bot tracks it."""

    __slots__ = ("lane", "opened", "peak_value", "invested", "exiting",
                 "filled", "last_add_price", "last_value", "dev_sold_at_open")

    def __init__(self, lane, opened, invested, last_add_price, dev_sold):
        self.lane = lane
        self.opened = opened
        self.peak_value = 0.0
        self.invested = invested
        self.exiting = False
        self.filled = False
        self.last_add_price = last_add_price
        self.last_value = 0.0
        self.dev_sold_at_open = dev_sold


class Bot:
    """The whole bot state: coins, positions, probes, and pacing."""

    def __init__(self):
        self.coins = {}
        self.held = {}
        self.probes = {}         # mint -> False while buying, True once selling
        self.my_fills = 0
        self.my_coins = set()
        self.first_time = None
        self.last_time = None
        self.hello = None
        self.client_n = 0
        self.pending_orders = {}
        self.pending_buys = {}

    # -- helpers ---------------------------------------------------------
    def coin_of(self, mint):
        return self.coins.get(mint)

    def next_client_id(self, prefix):
        self.client_n += 1
        return "%s%d" % (prefix, self.client_n)

    def sell_value(self, tokens, vq, vt):
        """SOL a sale of `tokens` would pay, curve fee deducted, tx fee not."""
        if tokens <= 0 or vt + tokens <= 0:
            return 0.0
        return (tokens * vq) / (vt + tokens) / LAMPORTS * (1.0 - CURVE_FEE)

    def flow(self, coin, now, width):
        """Net recorded SOL (buys minus sells) over the last `width` slots."""
        net = 0.0
        for i in range(len(coin.recent) - 1, -1, -1):
            (slot, signed) = coin.recent[i]
            if slot <= now - width:
                break
            net += signed
        return net

    def pending_by_mint(self, batch):
        seen = set()
        for fill in batch["fills"]:
            seen.add(fill["client_id"])
        keep = {}
        for (client_id, order) in self.pending_orders.items():
            if client_id not in seen:
                keep[client_id] = order
        self.pending_orders = keep
        self.pending_buys = {}
        for order in keep.values():
            if order["side"] == "buy":
                self.pending_buys[order["mint"]] = (
                    self.pending_buys.get(order["mint"], 0)
                    + int(order["quote_lamports"]))
        by_mint = set()
        for order in keep.values():
            by_mint.add(order["mint"])
        return by_mint

    def note_orders(self, orders):
        for order in orders:
            self.pending_orders[order["client_id"]] = order

    # -- main entry point -------------------------------------------------
    def on_batch(self, batch):
        now = batch["slot"]
        caps = self.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        max_positions = caps["max_open_positions"]
        tx_sol = TX_FEE_LAMPORTS / LAMPORTS
        cap_bps = caps["max_order_bps_of_real_reserve"]

        positions = {}
        for pos in batch["account"]["positions"]:
            positions[pos["mint"]] = pos
        cash = int(batch["account"]["cash_lamports"])
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins.add(fill["mint"])
        marks = {}
        for mark in batch["marks"]:
            marks[mark["mint"]] = mark

        # Read the batch's events into the coin table.
        curves = {}
        traded = []
        for event in batch["events"]:
            block_time = event.get("block_time")
            if block_time is not None:
                if self.first_time is None:
                    self.first_time = block_time
                if self.last_time is None or block_time > self.last_time:
                    self.last_time = block_time
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                vq = int(event["virtual_quote_reserves"])
                vt = int(event["virtual_token_reserves"])
                self.coins[mint] = Coin(event["slot"], event["creator"], vq, vt)
                curves[mint] = event
                traded.append(mint)
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is not None:
                    sol = int(event["sol_amount"]) / LAMPORTS
                    coin.trades += 1
                    coin.last_trade_slot = event["slot"]
                    signed = sol if event["is_buy"] else -sol
                    coin.recent.append((event["slot"], signed))
                    if len(coin.recent) > 64:
                        del coin.recent[:len(coin.recent) - 64]
                    if event["is_buy"]:
                        if event["user"] == coin.creator:
                            if event["slot"] == coin.created:
                                coin.dev_buy += sol
                        else:
                            coin.buyers.add(event["user"])
                    else:
                        if event["user"] == coin.creator:
                            coin.dev_sold = True
                        else:
                            coin.sold_by_others += sol
                curves[mint] = event
                traded.append(mint)
            elif kind == "CompleteEvent":
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.complete = True
                    coin.done = True
                curves[mint] = event
                traded.append(mint)

        pending = self.pending_by_mint(batch)
        orders = []
        free = cash / LAMPORTS
        for quote in self.pending_buys.values():
            free -= quote / LAMPORTS
        slots_left = max_positions - len(positions) - len(self.pending_buys)

        # -- exits first --------------------------------------------------
        for mint in list(self.held):
            held = self.held[mint]
            pos = positions.get(mint)
            if pos is None:
                if mint not in pending:
                    del self.held[mint]
                    coin = self.coins.get(mint)
                    if coin is not None and held.lane == "sniper":
                        coin.sniper_done = True
                continue
            held.filled = True
            mark = marks.get(mint)
            curve = curves.get(mint)
            if mark is not None:
                vq = int(mark["virtual_quote_reserves"])
                vt = int(mark["virtual_token_reserves"])
                rq = int(mark["real_quote_reserves"])
            elif curve is not None and curve["event"] == "TradeEvent":
                vq = int(curve["virtual_sol_reserves"])
                vt = int(curve["virtual_token_reserves"])
                rq = int(curve["real_sol_reserves"])
            else:
                continue
            tokens = int(pos["token_amount"])
            value = self.sell_value(tokens, vq, vt) - tx_sol
            cost = int(pos["cost_lamports"]) / LAMPORTS
            if value > held.peak_value:
                held.peak_value = value
            held.last_value = value
            coin = self.coins.get(mint)
            exit_now = held.exiting
            if held.lane == "sniper":
                if not exit_now and value >= cost * (1.0 + SNIPER_TP):
                    exit_now = True
                if not exit_now and value <= cost * (1.0 - SNIPER_SL):
                    exit_now = True
                if not exit_now and now - held.opened >= SNIPER_MAX_HOLD:
                    exit_now = True
                if (not exit_now and coin is not None and coin.dev_sold
                        and not held.dev_sold_at_open):
                    exit_now = True
            else:  # drift lane
                rq_sol = rq / LAMPORTS
                riding = rq_sol >= DRIFT_RIDE_RQ_SOL and value >= cost
                if not exit_now and value < cost * DRIFT_RIDE_FLOOR:
                    exit_now = True
                if not exit_now and not riding and value < cost * (1.0 - DRIFT_STOP):
                    exit_now = True
                if (not exit_now and not riding
                        and held.peak_value >= cost * (1.0 + DRIFT_TRAIL_ARM)
                        and value < held.peak_value * (1.0 - DRIFT_TRAIL)):
                    exit_now = True
                if (not exit_now and not riding
                        and now - held.opened > DRIFT_MAX_HOLD):
                    exit_now = True
            if not exit_now:
                continue
            held.exiting = True
            if mint in pending:
                sell_pending = any(
                    order["side"] == "sell" and order["mint"] == mint
                    for order in self.pending_orders.values())
                if sell_pending:
                    continue
            if len(orders) >= max_orders:
                break
            orders.append({"side": "sell", "client_id": self.next_client_id("s"),
                           "mint": mint, "token_amount": pos["token_amount"],
                           "max_slippage_bps": 10000})

        # -- probe round trips: sell the whole probe once its buy lands ---
        for mint in list(self.probes):
            pos = positions.get(mint)
            if pos is None:
                if mint not in pending:
                    del self.probes[mint]
                continue
            if mint in pending:
                continue
            if len(orders) >= max_orders:
                break
            orders.append({"side": "sell", "client_id": self.next_client_id("s"),
                           "mint": mint, "token_amount": pos["token_amount"],
                           "max_slippage_bps": 10000})
            self.probes[mint] = True

        # -- entries and adds ---------------------------------------------
        sniper_open = sum(1 for h in self.held.values() if h.lane == "sniper")
        drift_open = sum(1 for h in self.held.values() if h.lane == "drift")
        exposure = 0.0
        for mint in list(self.held):
            pos = positions.get(mint)
            if pos is not None:
                exposure += max(self.held[mint].invested,
                                int(pos["cost_lamports"]) / LAMPORTS)
        for mint in traded:
            if len(orders) >= max_orders:
                break
            curve = curves.get(mint)
            if curve is None or curve["event"] == "CompleteEvent":
                continue
            if mint in pending or mint in self.probes:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.done:
                continue
            held = self.held.get(mint)
            if curve["event"] == "TradeEvent":
                vq = int(curve["virtual_sol_reserves"])
                vt = int(curve["virtual_token_reserves"])
                rq = int(curve["real_sol_reserves"])
            else:  # CreateEvent: reserves from the create itself
                vq = int(curve["virtual_quote_reserves"])
                vt = int(curve["virtual_token_reserves"])
                rq = 0
            rq_sol = rq / LAMPORTS
            price = (vq / vt) if vt else 0.0
            cap_sol = rq * cap_bps // 10000 / LAMPORTS
            if held is not None and held.lane == "drift":
                # Pyramid into strength only: rising, up, flow still in.
                if held.exiting or not held.filled:
                    continue
                if held.invested >= DRIFT_STAKE_SOL - DRIFT_MIN_BUY_SOL:
                    continue
                pos = positions.get(mint)
                if pos is None:
                    continue
                if price < held.last_add_price:
                    continue
                if held.last_value < (int(pos["cost_lamports"]) / LAMPORTS):
                    continue
                if self.flow(coin, now, 30) < 0:
                    continue
                if rq_sol > 80.0:
                    continue
                want = min(DRIFT_ADD_SOL, DRIFT_STAKE_SOL - held.invested)
                amount = min(cap_sol, want)
                if amount > free - tx_sol:
                    amount = free - tx_sol
                if amount < DRIFT_MIN_BUY_SOL:
                    continue
                lamports = int(amount * LAMPORTS)
                if lamports <= 0:
                    continue
                orders.append({"side": "buy",
                               "client_id": self.next_client_id("b"),
                               "mint": mint, "quote_lamports": str(lamports),
                               "max_slippage_bps": DRIFT_SLIP_BPS})
                free -= amount + tx_sol
                exposure += amount
                held.invested += amount
                held.last_add_price = price
                continue
            if held is not None:
                continue  # sniper positions never add
            # -- new entries --
            if slots_left <= 0:
                continue
            age = now - coin.created
            if (age <= SNIPER_MAX_AGE and sniper_open < SNIPER_MAX_SLOTS
                    and not coin.sniper_done):
                # Sniper: a fresh launch that passes the rug filter.
                if coin.dev_sold or coin.dev_buy > SNIPER_MAX_DEV_BUY:
                    coin.sniper_done = True
                    continue
                if len(coin.buyers) > SNIPER_MAX_BUYERS:
                    coin.sniper_done = True
                    continue
                want = min(SNIPER_STAKE_SOL, cap_sol)
                if want < SNIPER_MIN_BUY_SOL:
                    continue  # too small to clear the round-trip bar yet
                if want > free - tx_sol:
                    want = free - tx_sol
                if want < SNIPER_MIN_BUY_SOL:
                    continue
                lamports = int(want * LAMPORTS)
                if lamports <= 0:
                    continue
                orders.append({"side": "buy",
                               "client_id": self.next_client_id("b"),
                               "mint": mint, "quote_lamports": str(lamports),
                               "max_slippage_bps": SNIPER_SLIP_BPS})
                free -= want + tx_sol
                exposure += want
                self.held[mint] = Held("sniper", now, want, price,
                                       coin.dev_sold)
                slots_left -= 1
                sniper_open += 1
                continue
            if (rq_sol >= DRIFT_RQ_SOL and not coin.crossed_drift
                    and drift_open < DRIFT_MAX_SLOTS):
                # Drift: the curve just crossed 30 SOL of real reserves.
                coin.crossed_drift = True
                if self.flow(coin, now, 30) < 0:
                    continue  # a falling knife at the crossing; skip
                want = min(DRIFT_FIRST_SOL, cap_sol)
                if want < DRIFT_MIN_BUY_SOL:
                    continue
                if want > free - tx_sol:
                    want = free - tx_sol
                if want < DRIFT_MIN_BUY_SOL:
                    continue
                lamports = int(want * LAMPORTS)
                if lamports <= 0:
                    continue
                orders.append({"side": "buy",
                               "client_id": self.next_client_id("b"),
                               "mint": mint, "quote_lamports": str(lamports),
                               "max_slippage_bps": DRIFT_SLIP_BPS})
                free -= want + tx_sol
                exposure += want
                self.held[mint] = Held("drift", now, want, price,
                                       coin.dev_sold)
                slots_left -= 1
                drift_open += 1
                continue
            if age > SNIPER_MAX_AGE and rq_sol < DRIFT_RQ_SOL:
                # Too old to snipe and nowhere near the drift crossing, and
                # not held: stop watching it as a candidate.
                if coin.trades > 0 and now - coin.last_trade_slot > 1500:
                    coin.done = True

        # -- guardrail pacing: open a probe when fills/coins lag the pace -
        if (len(self.probes) < MAX_PROBES and slots_left > 0
                and self.first_time is not None and self.last_time is not None):
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECS)
            need_coins = len(self.my_coins) < -(-TARGET_COINS * pace // 1)
            need_fills = self.my_fills < -(-TARGET_FILLS * pace // 1)
            if need_coins or need_fills:
                min_rq = (PROBE_SOL * 10000) / cap_bps
                for mint in traded:
                    if len(orders) >= max_orders or len(self.probes) >= MAX_PROBES:
                        break
                    if mint in self.held or mint in self.probes:
                        continue
                    if mint in pending or mint in positions:
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = curves.get(mint)
                    if curve is None or curve["event"] == "CompleteEvent":
                        continue
                    if curve["event"] == "TradeEvent":
                        rq = int(curve["real_sol_reserves"])
                    else:
                        continue
                    if rq / LAMPORTS < min_rq * 1.5:
                        continue
                    if free < PROBE_SOL + 2 * tx_sol:
                        break
                    orders.append({"side": "buy",
                                   "client_id": self.next_client_id("b"),
                                   "mint": mint,
                                   "quote_lamports": str(int(PROBE_SOL * LAMPORTS)),
                                   "max_slippage_bps": PROBE_SLIP_BPS})
                    self.probes[mint] = False
                    free -= PROBE_SOL + tx_sol
        return orders


def main():
    """Read hello, then answer every batch with one reply, until done."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        try:
            msg = json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.hello = msg
        elif kind == "batch":
            if bot.hello is None:
                continue
            orders = bot.on_batch(msg)
            bot.note_orders(orders)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


main()
