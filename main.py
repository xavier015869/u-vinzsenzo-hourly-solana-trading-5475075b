#!/usr/bin/env python3
"""Hourly Solana momentum rotation bot (agent-fun/bars-replay/v1).

Self-contained Python 3.13 stdlib implementation of the line protocol.

Idea, designed for a 72-bar forward window with no warm-up history and a
buy-and-hold baseline to beat:
  * Rank the universe every 24 bars (first entry after 12 bars of history)
    by multi-horizon momentum (6/12/24/48-bar log returns) with a mild
    volatility penalty. Slow rotation is deliberate: at hourly frequency
    every round trip pays fee + slippage + pool impact, and fast
    rebalancing churned away far more than it earned in testing.
  * Scale total exposure by the broad market regime (median 24-bar return
    and breadth): fully invested and concentrated (top 4, 25% cap each) in
    an uptrend so it can outrun equal-weight buy-and-hold, mostly in cash
    in a downtrend so it sidesteps the drawdown buy-and-hold eats.
  * Hysteresis: a held name gets a score bonus, so it is only sold when a
    challenger beats it clearly.
  * Only hold symbols with a positive risk-adjusted score (a small
    defensive sleeve in the two least-bad names if everything is negative,
    which also keeps the trade count safely above the guardrail).
  * Hourly trailing/hard stops cut a position that rolls over between
    rebalances; rebalancing only trades weight gaps above a band so fees,
    slippage and pool impact do not churn the edge away.
  * Sells settle before buys: when a rebalance sells anything, the buys are
    sent on the next batch with the proceeds in cash.

Deterministic: no clock, no randomness, no network, explicit tie-breaks.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
REBALANCE_EVERY = 24
FIRST_TRADE_BAR = 12         # tradable bars to observe before first entry
TOP_N = 4
WEIGHT_BAND = 0.05           # ignore target/current gaps below 5% of equity
HARD_STOP = -0.10            # vs average cost
TRAIL_STOP = -0.10           # vs best close since entry
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 1000


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.closes = {s: [] for s in self.symbols}   # latest close per batch
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> (qty, cost)
        self.peak_close = {}         # symbol -> best close since entry
        self.pending_targets = None  # weights to buy next batch (after sells)
        self.next_rebalance = FIRST_TRADE_BAR
        self.order_seq = 0
        self.orders_sent = 0

    # ---------- accounting helpers ----------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0
        meta = self.meta[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            int(meta["qty_scale"]) + int(meta["price_scale"]))

    def order_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def buy(self, symbol, notional):
        return {"side": "buy", "client_id": self.order_id(), "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def sell(self, symbol, qty):
        return {"side": "sell", "client_id": self.order_id(), "symbol": symbol,
                "qty": str(int(qty)), "max_slippage_bps": SELL_SLIPPAGE_BPS}

    # ---------- signals ----------
    def log_return(self, symbol, bars):
        hist = self.closes[symbol]
        if len(hist) <= bars:
            return None
        now, then = hist[-1], hist[-1 - bars]
        if now is None or then is None or now <= 0 or then <= 0:
            return None
        return math.log(now / then)

    def volatility(self, symbol):
        hist = [c for c in self.closes[symbol][-25:] if c]
        rets = [math.log(hist[i] / hist[i - 1]) for i in range(1, len(hist))]
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.002)

    def score(self, symbol):
        """Risk-adjusted multi-horizon momentum; None without any history."""
        horizons = [(6, 0.20), (12, 0.35), (24, 0.30), (48, 0.15)]
        total_w = 0.0
        acc = 0.0
        for bars, weight in horizons:
            ret = self.log_return(symbol, bars)
            if ret is None:
                # Shorter stand-in while history builds: scale what we have.
                avail = len([c for c in self.closes[symbol] if c]) - 1
                if avail >= 1 and bars > avail:
                    ret = self.log_return(symbol, avail)
                    if ret is not None:
                        ret = ret * bars / avail * 0.5  # damped extrapolation
            if ret is not None:
                acc += weight * ret
                total_w += weight
        if total_w == 0:
            return None
        # Mild volatility penalty only: full risk adjustment systematically
        # prefers low-volatility names that are still drifting down.
        return (acc / total_w) - 0.5 * self.volatility(symbol)

    def regime_exposure(self):
        """Target gross exposure from the median trend and breadth."""
        rets24, rets12 = [], []
        for symbol in self.symbols:
            r24 = self.log_return(symbol, 24)
            if r24 is None:
                avail = len([c for c in self.closes[symbol] if c]) - 1
                if avail >= 4:
                    r = self.log_return(symbol, avail)
                    r24 = None if r is None else r * 24.0 / avail * 0.7
            if r24 is not None:
                rets24.append(r24)
            r12 = self.log_return(symbol, 12)
            if r12 is not None:
                rets12.append(r12)
        if not rets24:
            return 0.60
        rets24.sort()
        median = rets24[len(rets24) // 2]
        breadth = (sum(1 for r in rets12 if r > 0) / len(rets12)) if rets12 else 0.5
        if median > 0.010 and breadth >= 0.5:
            return 1.00
        if median > 0.0:
            return 0.90
        if median > -0.020:
            return 0.55
        if median > -0.050:
            return 0.35
        return 0.15

    def target_weights(self):
        scored = []
        for symbol in self.symbols:
            if symbol not in self.latest:
                continue
            value = self.score(symbol)
            if value is not None:
                # Hysteresis: a held name must be beaten clearly to be sold,
                # because every rotation pays fee + slippage + pool impact.
                if symbol in self.positions:
                    value += 0.012
                scored.append((symbol, value))
        if not scored:
            return {}
        scored.sort(key=lambda item: (-item[1], item[0]))
        exposure = self.regime_exposure()
        cap = self.caps["max_weight_bps"] / 10000.0
        positive = [(s, v) for s, v in scored if v > 0][:TOP_N]
        if positive:
            # Softmax-ish tilt toward the strongest names, capped per name.
            weights = {}
            raw = {s: math.exp(max(-2.0, min(v * 12.0, 2.0))) for s, v in positive}
            total = sum(raw.values())
            for symbol, _ in positive:
                weights[symbol] = min(cap, exposure * raw[symbol] / total)
            # Redistribute cap overflow to names still under the cap.
            for _ in range(4):
                leftover = exposure - sum(weights.values())
                room = [s for s, _ in positive if weights[s] < cap - 1e-9]
                if leftover <= 1e-9 or not room:
                    break
                add = leftover / len(room)
                for symbol in room:
                    weights[symbol] = min(cap, weights[symbol] + add)
            return weights
        # Everything falling: small defensive sleeve in the least-bad two.
        sleeve = min(exposure, 0.20)
        return {s: min(cap, sleeve / 2.0) for s, _ in scored[:2]}

    # ---------- trading ----------
    def stopped_out(self):
        """Symbols breaching hard/trailing stops at the latest close."""
        out = []
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            if qty <= 0 or cost <= 0:
                continue
            current = self.value(symbol, qty)
            bar = self.latest.get(symbol)
            if bar is None:
                continue
            close = int(bar["c"])
            peak = self.peak_close.get(symbol, close)
            if current <= cost * (1.0 + HARD_STOP) or close <= peak * (1.0 + TRAIL_STOP):
                out.append(symbol)
        return out

    def execute_targets(self, targets, allow_buys=True):
        """Orders moving current weights toward targets. Sells first; if any
        sell is sent, buys wait for the next batch (proceeds not yet cash)."""
        min_notional = int(self.fees["min_notional_quote_units"])
        max_orders = int(self.caps["max_orders_per_bar"])
        sells = []
        for symbol in sorted(self.positions):
            qty, _ = self.positions[symbol]
            current_w = self.value(symbol, qty) / self.equity if self.equity else 0.0
            target_w = targets.get(symbol, 0.0)
            if target_w <= 0.001 and current_w > 0.001:
                sells.append(self.sell(symbol, qty))
            elif current_w - target_w > WEIGHT_BAND:
                excess_value = (current_w - target_w) * self.equity
                frac = min(1.0, excess_value / max(self.value(symbol, qty), 1))
                sell_qty = int(qty * frac)
                if sell_qty > 0 and excess_value >= min_notional:
                    sells.append(self.sell(symbol, sell_qty))
        if sells:
            self.pending_targets = dict(targets)
            return sells[:max_orders]
        if not allow_buys:
            return []
        buys = []
        cash_left = self.cash
        cap_value = self.caps["max_weight_bps"] * self.equity // 10000
        ranked = sorted(targets.items(), key=lambda item: (-item[1], item[0]))
        for symbol, target_w in ranked:
            if symbol not in self.latest:
                continue
            qty = self.positions.get(symbol, (0, 0))[0]
            current_value = self.value(symbol, qty)
            gap = target_w * self.equity - current_value
            if gap <= WEIGHT_BAND * self.equity and qty > 0:
                continue
            notional = int(min(gap, cash_left, cap_value - current_value))
            # Keep a small cash buffer so fees/impact never reject the order.
            notional = int(notional * 0.995)
            if notional >= min_notional and len(buys) < max_orders:
                buys.append(self.buy(symbol, notional))
                cash_left -= notional
        return buys

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = bar
        for symbol in self.symbols:
            bar = self.latest.get(symbol)
            self.closes[symbol].append(int(bar["c"]) if bar else None)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                          for p in account["positions"]}
        for symbol in list(self.peak_close):
            if symbol not in self.positions:
                del self.peak_close[symbol]
        for symbol in self.positions:
            bar = self.latest.get(symbol)
            if bar is not None:
                close = int(bar["c"])
                self.peak_close[symbol] = max(self.peak_close.get(symbol, close), close)

        if seq < self.warmup:
            return []
        tradable = seq - self.warmup

        # Buys queued behind last batch's sells execute now, proceeds in cash.
        if self.pending_targets is not None:
            targets = self.pending_targets
            self.pending_targets = None
            return self.execute_targets(targets)

        # Stops run hourly, but not in the first bars after entry fills.
        if tradable >= FIRST_TRADE_BAR + 2 and self.positions:
            stopped = self.stopped_out()
            if stopped:
                targets = {s: w for s, w in self.target_weights().items()
                           if s not in stopped}
                orders = [self.sell(s, self.positions[s][0]) for s in stopped]
                self.pending_targets = targets
                return orders[: int(self.caps["max_orders_per_bar"])]

        if tradable >= self.next_rebalance:
            self.next_rebalance = tradable + REBALANCE_EVERY
            orders = self.execute_targets(self.target_weights())
            # Guardrail safeguard: in a quiet 72-bar final, hysteresis could
            # leave fewer than 8 trades. Late in the window, force one
            # weakest-held -> strongest-unheld rotation if still short.
            if not orders and tradable >= 44 and self.orders_sent < 10 and self.positions:
                scored = sorted(
                    ((s, self.score(s)) for s in self.symbols
                     if s in self.latest and self.score(s) is not None),
                    key=lambda item: (-item[1], item[0]))
                held = [s for s, _ in scored if s in self.positions]
                unheld = [s for s, _ in scored if s not in self.positions]
                if held and unheld:
                    weakest = held[-1]
                    targets = {s: (self.value(s, self.positions[s][0]) / self.equity
                                   if self.equity else 0.0)
                               for s in self.positions if s != weakest}
                    targets[unheld[0]] = min(
                        self.caps["max_weight_bps"] / 10000.0,
                        self.value(weakest, self.positions[weakest][0]) / self.equity
                        if self.equity else 0.0)
                    self.pending_targets = targets
                    orders = [self.sell(weakest, self.positions[weakest][0])]
            self.orders_sent += len(orders)
            return orders
        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
