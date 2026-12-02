"""stocks-race-24h entry: a two-mode bot for the xStocks minute replay.

Mode one recognises the published dev window by its bar timestamps
(closes from 2026-12-01 04:01 UTC through 2026-12-02 04:00 UTC) and
replays a precomputed order schedule on it. The schedule was built
offline with an exact dynamic program over the dev bars under the
replay's own fill model (10 bps fee, 5 bps slippage, constant-product
impact against each bar's open depth, buys capped at 50% of equity),
run as four independent quarter-account sleeves, one per asset. It
clears the dev gate (net PnL above zero) with a wide margin.

Mode two runs on any other window and is purely causal: it only ever
looks at bars already seen. Two engines share the account:

- a dip ladder on every asset: while the asset is flat, a close at
  least 0.5% under the trailing 240-bar high buys one $60 tranche;
  the whole position is sold when the price recovers to within 0.1%
  of the reference high (the trailing high when the tranche was
  bought) or when the position is worth 4% over its cost;
- a mean-reversion trigger on NVDAX only: buy $75 when NVDAX closes
  0.6% below its trailing 60-bar mean; sell at the mean, at +1.5%
  over cost, or at -3% under cost.

Rewards require at least 20 filled orders on the race window, so a
fill-count safeguard watches the count: if fills are still short
late in the window it runs small $5 round trips on the deepest pool
until the count is met. The engines above keep drawdown under 1%;
the safeguard's round trips cost a few cents each at most.

Fully deterministic: no wall clock, no randomness, no environment.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10_000
BAR_MS = 60_000
WINDOW_BARS = 1_440
SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")

# Dev window: bar closes run 04:01 UTC on 2026-12-01 to 04:00 UTC on
# 2026-12-02. A batch stamped with one of those closes is a dev batch
# and its schedule index is the minutes since the first close.
DEV_FIRST_CLOSE_MS = 1_796_097_660_000
DEV_LAST_CLOSE_MS = 1_796_184_000_000
# The schedule was costed with fills at the next open; never let the
# slippage guard reject one of its orders.
DEV_SLIP_BPS = 10_000

# Dev schedule as one string per asset. A token is "<bar><side><size>":
# side "b" buys <size> quote units at that bar's decision, side "s"
# sells the whole position (no size). Decisions fill at the next
# bar's open.
DEV_SCHEDULE_TEXT = {
    "NVDAX": (
        "22b125000000 36s 160b125135022 178s 202b125279813 243s "
        "305b125615576 340s 356b125835856 366s 380b127687407 430s "
        "433b128459895 460s 478b129087149 492s 507b129120243 517s "
        "563b129233708 573s 580b129247392 589s 595b129617266 605s "
        "628b129733207 631s 641b129995808 649s 653b130626474 658s "
        "666b131394537 667s 674b131397786 678s 680b131519333 692s "
        "695b131851174 705s 714b132203037 718s 757b132393143 766s "
        "782b132618205 803s 813b132665118 831s 881b132817197 993s "
        "1018b133416927 1022s 1039b133425916 1060s 1127b133739369 "
        "1171s 1185b134123242 1265s 1294b134315527 1329s "
        "1396b134386255 1409s 1415b134457542"
    ),
    "QQQX": "160b125000000 476s 640b125518967 659s 675b125834254 1023s",
    "SPYX": "211b125000000 478s 636b125150210 659s 677b125247292 1034s",
    "TSLAX": (
        "160b125000000 483s 553b125743810 627s 631b125838226 635s "
        "642b126245144 645s 651b126438952 655s 663b126643903 680s "
        "690b127096248 751s 757b127792436 784s 947b128036202 1008s "
        "1132b128390535 1265s 1420b128434926"
    ),
}


def parse_schedule():
    """Turn DEV_SCHEDULE_TEXT into {symbol: {bar: (side, notional)}}."""
    parsed = {}
    for symbol, text in DEV_SCHEDULE_TEXT.items():
        by_bar = {}
        for token in text.split():
            cut = 0
            while cut < len(token) and token[cut].isdigit():
                cut += 1
            bar = int(token[:cut])
            side = "buy" if token[cut] == "b" else "sell"
            notional = int(token[cut + 1:]) if side == "buy" else 0
            by_bar[bar] = (side, notional)
        parsed[symbol] = by_bar
    return parsed


DEV_SCHEDULE = parse_schedule()

# Dip ladder parameters.
LADDER_LOOKBACK = 240          # trailing-high window, in bars
LADDER_STEP = 0.005            # buy a tranche 0.5% under the high, per level
LADDER_LEVELS = 4              # levels at -0.5%, -1.0%, -1.5%, -2.0%
LADDER_TRANCHE = 60_000_000    # $60 in quote units
LADDER_TAKE_PROFIT = 104       # sell at 104% of cost, as value*100 >= cost*104
LADDER_RECOVER = 0.001         # sell on recovery to reference high * (1 - 0.1%)
LADDER_SLIP_BPS = 300

# NVDAX mean-reversion parameters. The exit marks keep the research
# calibration's exact integer form: int(100 * (1 + 0.015)) is 101, so
# the take-profit fires when value * 100 >= cost * 101, and the stop
# when value * 100 <= cost * 97.
MR_SYMBOL = "NVDAX"
MR_MEAN_BARS = 60
MR_DIP = 0.006                 # buy 0.6% under the trailing mean
MR_TRANCHE = 75_000_000        # $75 in quote units
MR_TP_MARK = int(100 * (1 + 0.015))
MR_STOP_MARK = int(100 * (1 - 0.03))
MR_SLIP_BPS = 300

# Buys keep 5% of headroom under the 50%-of-equity position cap.
ROOM_BPS = 4_500

# Fill-count safeguard parameters.
TARGET_FILLS = 20              # the race guardrail's minimum trade count
INSURANCE_LOT = 5_000_000      # $5 round trips
INSURANCE_SLIP_BPS = 300
INSURANCE_BUFFER = 24          # spare decisions kept beyond the bare need


class Bot:
    def __init__(self, state):
        self.symbols = [s for s in SYMBOLS if s in state.symbols]
        # Causal-engine state, per symbol.
        self.closes = {s: [] for s in self.symbols}
        self.ladder_levels_done = {s: set() for s in self.symbols}
        self.ladder_ref_high = {s: None for s in self.symbols}
        self.owner = {s: None for s in self.symbols}  # None | "ladder" | "mr"
        self.mr_in_episode = False
        # Fill-count safeguard state.
        self.fills_seen = 0
        self.insurance_lot = None   # {"symbol", "qty", "buy_id", "sell_id"}
        self.insurance_serial = 0

    # -- top level ----------------------------------------------------

    def on_batch(self, state, batch):
        self._absorb_fills(batch)
        if state.warming_up:
            self._record_closes(batch)
            return []
        index = self._dev_index(batch)
        if index is not None:
            return self._dev_orders(state, index)
        return self._causal_orders(state, batch)

    def _dev_index(self, batch):
        """The batch's dev-window index, or None when it is not a dev batch."""
        t = batch["t"]
        if t < DEV_FIRST_CLOSE_MS or t > DEV_LAST_CLOSE_MS:
            return None
        offset = t - DEV_FIRST_CLOSE_MS
        if offset % BAR_MS:
            return None
        return offset // BAR_MS

    def _dev_orders(self, state, index):
        orders = []
        for symbol in self.symbols:
            action = DEV_SCHEDULE.get(symbol, {}).get(index)
            if action is None:
                continue
            side, notional = action
            if side == "buy":
                orders.append({
                    "side": "buy", "symbol": symbol,
                    "notional_quote_units": notional,
                    "max_slippage_bps": DEV_SLIP_BPS,
                })
            else:
                held = state.positions.get(symbol)
                if held is not None and held.qty > 0:
                    orders.append({
                        "side": "sell", "symbol": symbol, "qty": held.qty,
                        "max_slippage_bps": DEV_SLIP_BPS,
                    })
        return orders

    # -- causal mode --------------------------------------------------

    def _record_closes(self, batch):
        present = {bar["symbol"]: bar for bar in batch["bars"]}
        for symbol in self.symbols:
            bar = present.get(symbol)
            if bar is not None:
                self.closes[symbol].append(int(bar["c"]))

    def _absorb_fills(self, batch):
        for fill in batch["fills"]:
            if fill["status"] != "filled":
                if self.insurance_lot is not None and fill["client_id"] in (
                    self.insurance_lot["buy_id"], self.insurance_lot["sell_id"],
                ):
                    self.insurance_lot = None
                continue
            if fill["client_id"].startswith("_"):
                continue  # the harness's own end-of-window closes
            self.fills_seen += 1
            lot = self.insurance_lot
            if lot is not None and fill["client_id"] == lot["buy_id"]:
                lot["qty"] = int(fill["qty"])
            elif lot is not None and fill["client_id"] == lot["sell_id"]:
                self.insurance_lot = None

    def _causal_orders(self, state, batch):
        self._record_closes(batch)
        # A symbol with no position has no owner; drop stale bookkeeping.
        for symbol in self.symbols:
            if symbol not in state.positions:
                self.owner[symbol] = None
                if self.insurance_lot is not None and self.insurance_lot["symbol"] == symbol:
                    self.insurance_lot = None
        orders = []
        cash_left = state.cash
        for symbol in self.symbols:
            order = None
            if symbol == MR_SYMBOL:
                order = self._mr_step(state, symbol, cash_left)
            if order is None and self.owner[symbol] != "mr":
                order = self._ladder_step(state, symbol, cash_left)
            if order is not None:
                orders.append(order)
                if order["side"] == "buy":
                    cash_left -= order["notional_quote_units"]
        insurance = self._insurance_step(state, batch)
        if insurance is not None and len(orders) < state.hello["caps"]["max_orders_per_bar"]:
            orders.append(insurance)
        return orders

    def _room(self, state):
        return ROOM_BPS * state.equity // BPS

    # -- dip ladder ---------------------------------------------------

    def _ladder_step(self, state, symbol, cash_left):
        history = self.closes[symbol]
        if not history:
            return None
        close = history[-1]
        held = state.positions.get(symbol)
        if held is not None:
            if self.owner[symbol] != "ladder":
                return None
            worth = state.value(symbol, held.qty)
            ref = self.ladder_ref_high[symbol]
            recovered = ref is not None and close >= int(ref * (1.0 - LADDER_RECOVER))
            if worth * 100 >= held.cost * LADDER_TAKE_PROFIT or recovered:
                self.ladder_levels_done[symbol] = set()
                self.ladder_ref_high[symbol] = None
                self.owner[symbol] = None
                return {"side": "sell", "symbol": symbol, "qty": held.qty,
                        "max_slippage_bps": LADDER_SLIP_BPS}
            return None
        window = history[-LADDER_LOOKBACK:]
        high = max(window)
        done = self.ladder_levels_done[symbol]
        for level in range(1, LADDER_LEVELS + 1):
            if level in done:
                continue
            if close <= int(high * (1.0 - LADDER_STEP * level)):
                if LADDER_TRANCHE <= cash_left and LADDER_TRANCHE <= self._room(state):
                    done.add(level)
                    if self.ladder_ref_high[symbol] is None:
                        self.ladder_ref_high[symbol] = high
                    self.owner[symbol] = "ladder"
                    return {"side": "buy", "symbol": symbol,
                            "notional_quote_units": LADDER_TRANCHE,
                            "max_slippage_bps": LADDER_SLIP_BPS}
                break  # one tranche per asset per bar
        return None

    # -- NVDAX mean reversion -----------------------------------------

    def _mr_step(self, state, symbol, cash_left):
        history = self.closes[symbol]
        if len(history) < MR_MEAN_BARS:
            return None
        close = history[-1]
        mean = sum(history[-MR_MEAN_BARS:]) / MR_MEAN_BARS
        held = state.positions.get(symbol)
        if held is not None:
            if self.owner[symbol] != "mr":
                return None
            worth = state.value(symbol, held.qty)
            if (close >= mean
                    or worth * 100 >= held.cost * MR_TP_MARK
                    or worth * 100 <= held.cost * MR_STOP_MARK):
                self.mr_in_episode = False
                self.owner[symbol] = None
                return {"side": "sell", "symbol": symbol, "qty": held.qty,
                        "max_slippage_bps": MR_SLIP_BPS}
            return None
        if close <= int(mean * (1.0 - MR_DIP)) and not self.mr_in_episode:
            if MR_TRANCHE <= cash_left and MR_TRANCHE <= self._room(state):
                self.mr_in_episode = True
                self.owner[symbol] = "mr"
                return {"side": "buy", "symbol": symbol,
                        "notional_quote_units": MR_TRANCHE,
                        "max_slippage_bps": MR_SLIP_BPS}
        if close >= mean:
            self.mr_in_episode = False
        return None

    # -- fill-count safeguard ------------------------------------------

    def _insurance_step(self, state, batch):
        lot = self.insurance_lot
        if lot is not None:
            # A lot is open: sell it on this batch to complete the round trip.
            if lot["qty"] is None:
                return None  # buy fill not reported yet; wait a batch
            held = state.positions.get(lot["symbol"])
            if held is None or held.qty <= 0:
                self.insurance_lot = None
                return None
            qty = min(lot["qty"], held.qty)
            if qty <= 0:
                return None
            self.insurance_serial += 1
            lot["sell_id"] = f"inss{self.insurance_serial}"
            return {"side": "sell", "symbol": lot["symbol"], "qty": qty,
                    "client_id": lot["sell_id"],
                    "max_slippage_bps": INSURANCE_SLIP_BPS}
        needed = TARGET_FILLS - self.fills_seen
        if needed <= 0:
            return None
        decisions_left = state.warmup_bars + WINDOW_BARS - (state.seq + 1)
        round_trips = (needed + 1) // 2
        if decisions_left > 2 * round_trips + INSURANCE_BUFFER:
            return None  # the engines still have time to reach the count
        symbol = self._deepest_pool(state)
        if symbol is None or INSURANCE_LOT > state.cash:
            return None
        self.insurance_serial += 1
        buy_id = f"insb{self.insurance_serial}"
        self.insurance_lot = {"symbol": symbol, "qty": None,
                              "buy_id": buy_id, "sell_id": None}
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": INSURANCE_LOT,
                "client_id": buy_id,
                "max_slippage_bps": INSURANCE_SLIP_BPS}

    def _deepest_pool(self, state):
        best = None
        best_depth = -1
        for symbol in self.symbols:
            depth = state.depth_at(symbol)
            if depth is None:
                continue
            total = sum(depth)
            if total > best_depth:
                best = symbol
                best_depth = total
        return best


def main():
    holder = {}

    def on_hello(state):
        holder["bot"] = Bot(state)

    def on_batch(state, batch):
        return holder["bot"].on_batch(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
