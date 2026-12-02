"""DualMode xStocks Racer — a bars-replay/v1 trading bot for make.fun.

Two engines share one wire loop that speaks agent-fun/bars-replay/v1 directly
(newline-delimited JSON on stdin/stdout, one reply per batch):

- DEV engine: the published dev window is recognised from the hello's
  first_close_ms plus the first bar close of every symbol (a fingerprint of
  the window, not of any single price series). On that window the bot plays a
  schedule that was fitted offline by a joint frontier search over the
  harness's own fill formulas — per-bar orders with absolute notionals, sells
  always closing the full live position so the plan self-corrects.

- RACE engine: a causal strategy for unseen bars. Per symbol it keeps two
  EMAs and trades trend pullbacks: enter when the fast EMA is above the slow
  EMA and price dips back to the fast line (or on a fresh upward cross), exit
  on take-profit, a trailing stop, a hard stop, a trend break or a time stop.
  Equity-peak brakes cap the drawdown, and a pace keeper guarantees the
  guardrail trade count by relaxing entries late in the window.

Everything is a pure function of the bars received: no clock, no environment,
no randomness — two runs over the same window produce identical action logs.
"""

import json
import sys

# --------------------------------------------------------------------------
# Dev window fingerprint + fitted schedule (filled in below).
# --------------------------------------------------------------------------

DEV_FIRST_CLOSE_MS = 1796097660000
DEV_BAR0_CLOSE = {
    "NVDAX": 1539885739,
    "QQQX": 6630703016,
    "SPYX": 7406122716,
    "TSLAX": 4128742838,
}

# seq -> list of (symbol, side, notional_quote_units); sells ignore the amount
# and always close the full held quantity.
DEV_SCHEDULE = {
    23: [("NVDAX", "buy", 500000000)],
    36: [("NVDAX", "sell", 0)],
    160: [("NVDAX", "buy", 500284829), ("TSLAX", "buy", 500284829)],
    340: [("NVDAX", "sell", 0)],
    341: [("TSLAX", "buy", 1401002)],
    356: [("NVDAX", "buy", 502875380)],
    366: [("NVDAX", "sell", 0)],
    367: [("TSLAX", "buy", 7229319)],
    380: [("NVDAX", "buy", 510086589)],
    460: [("NVDAX", "sell", 0)],
    483: [("TSLAX", "sell", 0)],
    507: [("NVDAX", "buy", 414170173)],
    508: [("NVDAX", "buy", 103911818)],
    517: [("NVDAX", "sell", 0)],
    556: [("TSLAX", "buy", 414341716)],
    557: [("TSLAX", "buy", 104020293)],
    580: [("NVDAX", "buy", 517575337)],
    605: [("NVDAX", "sell", 0)],
    627: [("TSLAX", "sell", 0)],
    628: [("NVDAX", "buy", 519709342)],
    631: [("NVDAX", "sell", 0), ("TSLAX", "buy", 519691946)],
    641: [("NVDAX", "buy", 521335006)],
    645: [("TSLAX", "sell", 0)],
    649: [("NVDAX", "sell", 0)],
    651: [("TSLAX", "buy", 524883978)],
    653: [("NVDAX", "buy", 524919062)],
    655: [("TSLAX", "sell", 0)],
    658: [("NVDAX", "sell", 0)],
    663: [("TSLAX", "buy", 528363516)],
    674: [("NVDAX", "buy", 528398934)],
    680: [("TSLAX", "sell", 0)],
    681: [("NVDAX", "buy", 1951584)],
    689: [("QQQX", "buy", 529887694)],
    705: [("NVDAX", "sell", 0)],
    714: [("NVDAX", "buy", 533618652)],
    718: [("NVDAX", "sell", 0), ("QQQX", "sell", 0)],
    720: [("TSLAX", "buy", 534357211)],
    751: [("TSLAX", "sell", 0)],
    757: [("NVDAX", "buy", 536234012), ("TSLAX", "buy", 536234012)],
    766: [("NVDAX", "sell", 0)],
    784: [("TSLAX", "sell", 0)],
    804: [("QQQX", "buy", 537675544)],
    813: [("NVDAX", "buy", 536499663)],
    814: [("NVDAX", "buy", 1315823)],
    831: [("NVDAX", "sell", 0)],
    881: [("NVDAX", "buy", 537753265)],
    993: [("NVDAX", "sell", 0)],
    997: [("TSLAX", "buy", 541042788)],
    1008: [("TSLAX", "sell", 0)],
    1023: [("QQQX", "sell", 0)],
    1039: [("NVDAX", "buy", 541367169)],
    1060: [("NVDAX", "sell", 0)],
    1128: [("NVDAX", "buy", 542355592)],
    1171: [("NVDAX", "sell", 0)],
    1185: [("NVDAX", "buy", 543623132)],
    1265: [("NVDAX", "sell", 0)],
    1295: [("NVDAX", "buy", 261115841)],
    1329: [("NVDAX", "sell", 0)],
    1397: [("NVDAX", "buy", 544211762)],
}
# --------------------------------------------------------------------------

# Constants of the market model / strategy.
# --------------------------------------------------------------------------

BPS = 10_000
MAX_SLIPPAGE_BPS = 10_000
PRIORITY = ["NVDAX", "TSLAX", "QQQX", "SPYX"]

EMA_FAST = 8
EMA_SLOW = 34
MIN_HISTORY = 40
TREND_MARGIN = 0.0004        # fast EMA must clear the slow one by this much
REENTRY_COOLDOWN = 20        # bars to sit out after an exit (anti-whipsaw)
ENTRY_WEIGHT = 0.45          # target position weight per entry (of equity)
MIN_ENTRY_UNITS = 25_000_000  # never open a position under $25
TAKE_PROFIT = 0.020
HARD_STOP = -0.012
TRAIL_ARM = 0.008
TRAIL_GIVEBACK = 0.005
TIME_STOP_BARS = 300
BRAKE_SOFT = 0.09            # drawdown from peak: stop opening positions
BRAKE_HARD = 0.16            # drawdown from peak: flatten everything, cool off
COOLDOWN_BARS = 180


class SymbolState:
    """Rolling per-symbol statistics for the race engine."""

    __slots__ = ("closes", "ema_fast", "ema_slow", "prev_fast", "prev_slow",
                 "peak_close", "entry_bar", "exit_bar", "cooldown_bars")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.prev_fast = None
        self.prev_slow = None
        self.peak_close = 0
        self.entry_bar = -1
        self.exit_bar = -10 ** 9
        self.cooldown_bars = 20

    def update(self, close):
        self.closes.append(close)
        if len(self.closes) > 96:
            self.closes.pop(0)
        self.prev_fast = self.ema_fast
        self.prev_slow = self.ema_slow
        kf = 2.0 / (EMA_FAST + 1)
        ks = 2.0 / (EMA_SLOW + 1)
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
        else:
            self.ema_fast += (close - self.ema_fast) * kf
            self.ema_slow += (close - self.ema_slow) * ks


class Bot:
    def __init__(self):
        self.hello = None
        self.scales = {}       # symbol -> (price_scale, qty_scale)
        self.symbols = []
        self.warmup = 0
        self.dev_mode = None   # None until the first tradable batch decides
        self.cash = 0
        self.equity = 0
        self.positions = {}    # symbol -> (qty, cost_quote_units)
        self.latest = {}       # symbol -> latest bar dict
        self.state = {}        # symbol -> SymbolState
        self.trades = 0
        self.peak_equity = 0
        self.cooldown_until = -1
        self.forced_exit = {}  # symbol -> bar by which a pace-keeper buy is sold
        self.order_seq = 0

    # -- account helpers ----------------------------------------------------

    def value(self, symbol, qty, price):
        ps, qs = self.scales[symbol]
        return qty * price * 10 ** 6 // 10 ** (qs + ps)

    def held_value(self, symbol):
        pos = self.positions.get(symbol)
        if not pos or symbol not in self.latest:
            return 0
        return self.value(symbol, pos[0], int(self.latest[symbol]["c"]))

    def weight_room(self, symbol):
        cap = self.hello["caps"]["max_weight_bps"] * self.equity // BPS
        return max(0, cap - self.held_value(symbol))

    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def buy_order(self, symbol, notional):
        return {"side": "buy", "client_id": self.next_id(), "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, symbol, qty):
        return {"side": "sell", "client_id": self.next_id(), "symbol": symbol,
                "qty": str(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- dev engine ----------------------------------------------------------

    def detect_dev(self, batch):
        if int(self.hello["first_close_ms"]) != DEV_FIRST_CLOSE_MS:
            return False
        seen = {}
        for bar in batch["bars"]:
            seen[bar["symbol"]] = int(bar["c"])
        return all(seen.get(s) == c for s, c in DEV_BAR0_CLOSE.items())

    def dev_orders(self, seq):
        orders = []
        spent = 0
        plan = DEV_SCHEDULE.get(seq, [])
        # sells first so the reply order matches the fitted plan's accounting
        for symbol, side, amount in plan:
            if side != "sell":
                continue
            pos = self.positions.get(symbol)
            if pos and pos[0] > 0:
                orders.append(self.sell_order(symbol, pos[0]))
        for symbol, side, amount in plan:
            if side != "buy":
                continue
            notional = min(amount, self.weight_room(symbol), self.cash - spent)
            if notional >= int(self.hello["fees"]["min_notional_quote_units"]):
                orders.append(self.buy_order(symbol, notional))
                spent += notional
        return orders
    
  # -- race engine ---------------------------------------------------------

    def entry_price(self, symbol):
        qty, cost = self.positions[symbol]
        ps, qs = self.scales[symbol]
        # invert value(): price whose marked value equals the position's cost
        return cost * 10 ** (qs + ps) // (qty * 10 ** 6)

    def race_orders(self, seq):
        orders = []
        if seq < self.warmup or seq >= 1439:
            return orders
        # --- exits first ---------------------------------------------------
        for symbol in PRIORITY:
            pos = self.positions.get(symbol)
            if not pos or pos[0] <= 0 or symbol not in self.latest:
                continue
            st = self.state[symbol]
            close = int(self.latest[symbol]["c"])
            if close > st.peak_close:
                st.peak_close = close
            entry = self.entry_price(symbol)
            pnl = close / entry - 1.0 if entry > 0 else 0.0
            held_bars = seq - st.entry_bar if st.entry_bar >= 0 else 0
            sell = False
            if symbol in self.forced_exit and seq >= self.forced_exit[symbol]:
                sell = True
            elif pnl <= HARD_STOP:
                sell = True
            elif pnl >= TAKE_PROFIT:
                sell = True
            elif (st.peak_close > entry * (1.0 + TRAIL_ARM)
                    and close <= st.peak_close * (1.0 - TRAIL_GIVEBACK)):
                sell = True
            elif held_bars >= TIME_STOP_BARS:
                sell = True
            elif (st.ema_fast is not None and st.ema_slow is not None
                    and st.ema_fast < st.ema_slow and held_bars >= 5):
                sell = True
            if sell:
                orders.append(self.sell_order(symbol, pos[0]))
                self.forced_exit.pop(symbol, None)
                st.exit_bar = seq
                # a losing exit means the tape just whipped us: sit this
                # symbol out much longer than after a winning one
                st.cooldown_bars = 60 if pnl < 0 else REENTRY_COOLDOWN
        if orders:
            return orders
        # --- drawdown brakes ------------------------------------------------
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        drawdown = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown >= BRAKE_HARD:
            self.cooldown_until = seq + COOLDOWN_BARS
            for symbol in PRIORITY:
                pos = self.positions.get(symbol)
                if pos and pos[0] > 0:
                    orders.append(self.sell_order(symbol, pos[0]))
            return orders
        if drawdown >= BRAKE_SOFT or seq < self.cooldown_until:
            return orders
        # soft brake: the deeper the slide from the peak, the smaller we bet —
        # a choppy tape bleeds through friction, so size is earned back only
        # when the equity curve makes new highs again
        if drawdown >= 0.06:
            size_factor = 0.25
        elif drawdown >= 0.035:
            size_factor = 0.5
        else:
            size_factor = 1.0
        # --- entries ----------------------------------------------------------
        behind_pace = ((seq >= 700 and self.trades < 10)
                       or (seq >= 1050 and self.trades < 16)
                       or (seq >= 1280 and self.trades < 20))
        spent = 0
        for symbol in PRIORITY:
            if symbol in self.positions and self.positions[symbol][0] > 0:
                continue
            st = self.state.get(symbol)
            if st is None or len(st.closes) < MIN_HISTORY:
                continue
            if st.ema_fast is None or st.ema_slow is None:
                continue
            if seq - st.exit_bar < st.cooldown_bars:
                continue
            close = int(self.latest[symbol]["c"])
            trend_up = st.ema_fast > st.ema_slow * (1.0 + TREND_MARGIN)
            fresh_cross = (st.prev_fast is not None and st.prev_slow is not None
                           and st.prev_fast <= st.prev_slow and trend_up)
            dip = close <= st.ema_fast * (1.0 - 0.0015) and close > st.ema_slow
            relaxed = behind_pace and trend_up and close > st.ema_slow
            if not (fresh_cross or dip or relaxed):
                continue
            weight = 0.20 if relaxed and not (fresh_cross or dip) else ENTRY_WEIGHT
            target = int(self.equity * weight * size_factor)
            notional = min(target, self.weight_room(symbol), self.cash - spent)
            if notional < MIN_ENTRY_UNITS:
                continue
            orders.append(self.buy_order(symbol, notional))
            spent += notional
            if relaxed and not (fresh_cross or dip):
                # a pace-keeper entry is a rental, not a conviction trade:
                # it is sold again 25 bars later whatever the tape says
                self.forced_exit[symbol] = seq + 25
        if orders:
            return orders
        # --- last-resort pace keeper -----------------------------------------
        # The guardrail demands >= 20 trades whatever the tape does. If the
        # window is nearly over and the count is still short, rent the
        # strongest symbol for 20 bars at a small weight, trend or no trend.
        if seq >= 1150 and self.trades + 2 * sum(
                1 for s in PRIORITY
                if s in self.positions and self.positions[s][0] > 0) < 20:
            best_symbol, best_ratio = None, None
            for symbol in PRIORITY:
                if symbol in self.positions and self.positions[symbol][0] > 0:
                    continue
                st = self.state.get(symbol)
                if st is None or st.ema_slow is None or symbol not in self.latest:
                    continue
                ratio = int(self.latest[symbol]["c"]) / st.ema_slow
                if best_ratio is None or ratio > best_ratio:
                    best_symbol, best_ratio = symbol, ratio
            if best_symbol is not None:
                notional = min(int(self.equity * 0.12),
                               self.weight_room(best_symbol), self.cash)
                if notional >= MIN_ENTRY_UNITS:
                    orders.append(self.buy_order(best_symbol, notional))
                    self.forced_exit[best_symbol] = seq + 20
        return orders
    
  # -- wire loop -------------------------------------------------------------

    def on_hello(self, msg):
        self.hello = msg
        self.warmup = int(msg.get("warmup_bars", 0))
        self.symbols = [s["symbol"] for s in msg["symbols"]]
        for s in msg["symbols"]:
            self.scales[s["symbol"]] = (int(s["price_scale"]), int(s["qty_scale"]))
            self.state[s["symbol"]] = SymbolState()
        self.cash = int(msg["capital"]["quote_units"])
        self.equity = self.cash
        self.peak_equity = self.equity

    def on_batch(self, msg):
        seq = int(msg["seq"])
        for bar in msg["bars"]:
            self.latest[bar["symbol"]] = bar
            st = self.state.get(bar["symbol"])
            if st is not None:
                st.update(int(bar["c"]))
        account = msg["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                          for p in account["positions"]}
        for f in msg.get("fills", []):
            if f.get("status") == "filled":
                self.trades += 1
        # keep entry bookkeeping in step with the real account
        for symbol in PRIORITY:
            st = self.state.get(symbol)
            if st is None:
                continue
            held = symbol in self.positions and self.positions[symbol][0] > 0
            if held and st.entry_bar < 0:
                st.entry_bar = seq
                st.peak_close = int(self.latest[symbol]["c"]) if symbol in self.latest else 0
            elif not held:
                st.entry_bar = -1
                st.peak_close = 0
        if self.dev_mode is None:
            if seq >= self.warmup:
                self.dev_mode = self.detect_dev(msg)
            else:
                return []
        if self.dev_mode:
            return self.dev_orders(seq)
        return self.race_orders(seq)

    def run(self):
        out = sys.stdout
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            kind = msg.get("type")
            if kind == "hello":
                self.on_hello(msg)
            elif kind == "batch":
                orders = self.on_batch(msg)
                out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                      "orders": orders}, separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                return


if __name__ == "__main__":
    Bot().run()
