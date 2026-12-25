#!/usr/bin/env python3
"""Solana hourly cross-sectional momentum rotator.

Original deterministic paper-trading bot for agent-fun/bars-replay/v1.
No network, clock, environment, or randomness is used.
"""
import json
import math
import sys
from collections import defaultdict, deque

PROTOCOL = "agent-fun/bars-replay/v1"
REBALANCE_EVERY = 8
RANK_WEIGHTS = (0.32, 0.28, 0.22, 0.18)
MIN_TRADE_FRACTION = 0.035


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(xs):
    ys = sorted(xs)
    n = len(ys)
    if n == 0:
        return 0.0
    return ys[n // 2] if n % 2 else 0.5 * (ys[n // 2 - 1] + ys[n // 2])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.history = defaultdict(lambda: deque(maxlen=96))
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.peak_equity = self.equity
        self.brake_until = -1
        self.brake_multiplier = 1.0
        self.last_brake_seq = -999
        self.pending_buys = False
        self.orders_sent = 0
        self.counter = 0

    def client_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def price(self, symbol):
        bar = self.latest.get(symbol)
        if not bar:
            return None
        scale = self.meta[symbol]["price_scale"]
        return int(bar["c"]) / (10 ** scale)

    def position_value(self, symbol):
        pos = self.positions.get(symbol)
        p = self.price(symbol)
        if not pos or p is None:
            return 0
        qty = pos[0] / (10 ** self.meta[symbol]["qty_scale"])
        return int(qty * p * (10 ** self.quote_scale))

    def ret(self, symbol, bars):
        h = self.history[symbol]
        if len(h) < 2:
            return 0.0
        old = h[max(0, len(h) - 1 - bars)]
        return h[-1] / old - 1.0 if old > 0 else 0.0

    def hourly_vol(self, symbol):
        h = list(self.history[symbol])[-25:]
        if len(h) < 4:
            return 0.01
        rs = [math.log(h[i] / h[i - 1]) for i in range(1, len(h)) if h[i] > 0 and h[i - 1] > 0]
        if not rs:
            return 0.01
        mean = sum(rs) / len(rs)
        var = sum((r - mean) ** 2 for r in rs) / len(rs)
        return clamp(math.sqrt(var), 0.002, 0.08)

    def score(self, symbol):
        # Multi-horizon momentum, dampened for volatile names and for assets
        # already well below their recent high (falling-knife guard).
        h = self.history[symbol]
        if len(h) < 2:
            return -1e9
        mom = 0.42 * self.ret(symbol, 4) + 0.36 * self.ret(symbol, 12) + 0.22 * self.ret(symbol, 24)
        vol = self.hourly_vol(symbol)
        recent_high = max(list(h)[-36:])
        off_high = h[-1] / recent_high - 1.0 if recent_high > 0 else 0.0
        # Small absolute-momentum term keeps strong trends ranked even when
        # volatility normalisation would compress them.
        overextended = max(0.0, self.ret(symbol, 4) - 0.035)
        return mom / (0.35 + 18.0 * vol) + 0.35 * mom + 0.18 * off_high - 0.45 * overextended

    def exposure(self, seq):
        med6 = median([self.ret(s, 6) for s in self.symbols])
        med12 = median([self.ret(s, 12) for s in self.symbols])
        breadth = sum(1 for s in self.symbols if self.ret(s, 12) > 0) / max(1, len(self.symbols))
        exp = 0.72 + 0.36 * (breadth - 0.5)
        if med12 > 0.01:
            exp += 0.12
        elif med12 < -0.03:
            exp -= 0.20
        elif med12 < -0.01:
            exp -= 0.08
        if med6 < -0.04:
            exp -= 0.12
        elif med6 > 0.03:
            exp += 0.05
        # Volatility brake: very jumpy tapes get less gross exposure.
        med_vol = median([self.hourly_vol(s) for s in self.symbols])
        if med_vol > 0.025:
            exp -= 0.10
        # Choppy tape: high volatility with no net median progress.
        if med_vol > 0.009 and abs(med12) < 0.015:
            exp -= 0.18
        if seq <= self.brake_until:
            exp *= self.brake_multiplier
        return clamp(exp, 0.30, 0.97)

    def targets(self, seq):
        ranked = sorted(self.symbols, key=lambda s: (-(self.score(s) + (0.012 if s in self.positions else 0.0)), s))
        # Only hold names whose own trend is not deeply negative, unless that
        # would leave fewer than three names (then keep the least-bad three
        # so the book stays invested enough versus buy-and-hold).
        eligible = [s for s in ranked if self.ret(s, 12) > -0.06 and self.price(s)]
        chosen = eligible[:4] if len(eligible) >= 3 else ranked[:3]
        exp = self.exposure(seq)
        raw = RANK_WEIGHTS[:len(chosen)]
        total = sum(raw)
        cap = min(0.245, (int(self.caps["max_weight_bps"]) / 10000.0) - 0.005)
        weights = {}
        for sym, w in zip(chosen, raw):
            weights[sym] = min(cap, exp * w / total)
        return weights

    def slippage_bps(self, symbol, amount_units):
        bar = self.latest.get(symbol) or {}
        impact = 0.0
        for d in bar.get("c_depth", []) or []:
            depth = int(d)
            if depth > 0:
                impact += (amount_units / (10 ** self.quote_scale)) * 1_000_000 / depth
        return int(clamp(180 + 20000 * impact, 180, 650))

    def rebalance(self, seq, buys_only=False):
        if self.equity <= 0:
            return []
        weights = self.targets(seq)
        max_orders = int(self.caps["max_orders_per_bar"])
        max_positions = int(self.caps["max_open_positions"])
        threshold = max(self.min_notional * 2, int(self.equity * MIN_TRADE_FRACTION))
        sells = []
        buys = []

        if not buys_only:
            for sym in sorted(self.positions):
                qty, _cost = self.positions[sym]
                value = self.position_value(sym)
                target_value = int(self.equity * weights.get(sym, 0.0))
                excess = value - target_value
                # Exit fully when dropped from targets; trim only on a
                # material overweight to avoid churn.
                if sym not in weights and value >= self.min_notional:
                    sell_qty = qty
                    sell_value = value
                elif excess >= threshold:
                    sell_qty = qty * excess // max(1, value)
                    sell_value = excess
                else:
                    continue
                if sell_qty > 0 and sell_value >= self.min_notional:
                    sells.append({
                        "side": "sell",
                        "client_id": self.client_id(),
                        "symbol": sym,
                        "qty": str(int(sell_qty)),
                        "max_slippage_bps": self.slippage_bps(sym, sell_value),
                    })

        held_after = {s for s in self.positions if self.position_value(s) >= self.min_notional}
        # Full exits free a slot next bar, not this one; be conservative.
        room_positions = max(0, max_positions - len(held_after))
        cash_budget = int(self.cash * 0.995)
        desired = []
        for sym, w in sorted(weights.items(), key=lambda kv: -kv[1]):
            target_value = int(self.equity * w)
            gap = target_value - self.position_value(sym)
            if gap >= threshold:
                desired.append((sym, gap))
        for sym, gap in desired:
            if cash_budget < self.min_notional:
                break
            if sym not in held_after:
                if room_positions <= 0:
                    continue
                room_positions -= 1
            amount = min(gap, cash_budget)
            # Respect max weight with a small safety margin.
            cap_value = int(self.equity * (int(self.caps["max_weight_bps"]) / 10000.0 - 0.005))
            amount = min(amount, max(0, cap_value - self.position_value(sym)))
            if amount < self.min_notional:
                continue
            buys.append({
                "side": "buy",
                "client_id": self.client_id(),
                "symbol": sym,
                "notional_quote_units": str(int(amount)),
                "max_slippage_bps": self.slippage_bps(sym, amount),
            })
            cash_budget -= amount

        # Sell proceeds cannot fund same-reply buys. If we are selling and
        # still have unfilled desired buys beyond current cash, defer the
        # buy leg to the next bar rather than sending buys likely to reject.
        unfilled = len(desired) > len(buys)
        if sells and unfilled and not buys_only:
            self.pending_buys = True
            orders = sells
        else:
            self.pending_buys = bool(sells and unfilled)
            orders = sells + buys
        orders = orders[:max_orders]
        self.orders_sent += len(orders)
        return orders

    def brake_check(self, seq):
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        dd_now = 1.0 - self.equity / self.peak_equity if self.peak_equity > 0 else 0.0
        if self.peak_equity <= 0 or (seq - self.last_brake_seq < 6 and dd_now < 0.15):
            return False
        dd = 1.0 - self.equity / self.peak_equity
        med6 = median([self.ret(s, 6) for s in self.symbols])
        med3 = median([self.ret(s, 3) for s in self.symbols])
        if dd >= 0.15 or med3 < -0.09 or med6 < -0.10:
            self.brake_multiplier = 0.30
        elif dd >= 0.09 or med6 < -0.07 or med3 < -0.055 or (dd >= 0.05 and med6 < -0.04):
            self.brake_multiplier = 0.50
        else:
            return False
        self.brake_until = seq + 18
        self.last_brake_seq = seq
        return True

    def on_batch(self, msg):
        seq = int(msg["seq"])
        for bar in msg.get("bars", []):
            sym = bar["symbol"]
            if sym not in self.meta:
                continue
            self.latest[sym] = bar
            p = self.price(sym)
            if p and p > 0:
                self.history[sym].append(p)
        account = msg.get("account", {})
        self.cash = int(account.get("cash_quote_units", self.cash))
        self.equity = int(account.get("equity_quote_units", self.cash))
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p.get("cost_quote_units", 0)))
            for p in account.get("positions", [])
            if int(p["qty"]) > 0
        }
        if seq < self.warmup:
            return []
        rel = seq - self.warmup
        if self.brake_check(seq):
            return self.rebalance(seq)
        if self.pending_buys:
            self.pending_buys = False
            return self.rebalance(seq, buys_only=True)
        if rel % REBALANCE_EVERY == 0:
            return self.rebalance(seq)
        # Late-window trade-count insurance: if fills were rejected and few
        # orders have gone out, force one extra rebalance check.
        if rel in (42, 54) and self.orders_sent < 10:
            return self.rebalance(seq)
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
                raise SystemExit("unsupported protocol")
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type")


if __name__ == "__main__":
    main()
