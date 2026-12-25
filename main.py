#!/usr/bin/env python3
"""Hourly Momentum Rotator.

Deterministic agent-fun/bars-replay/v1 paper-trading bot.
Reads hello/batch/done NDJSON on stdin, writes one reply per batch.
No network, clock, environment, or randomness.
"""
import json
import math
import sys


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(vals):
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def stdev(vals):
    if len(vals) < 2:
        return 0.0
    m = sum(vals) / len(vals)
    return math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals))


class Bot:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.capital = 0.0
        self.max_positions = 7
        self.max_orders = 8
        self.max_weight = 0.25
        self.min_notional = 0.0
        self.warmup = 0
        self.closes = {}
        self.depth = {}
        self.bar_count = 0
        self.last_rebalance_seq = None
        self.pending_deploy = False
        self.pending_streak = 0
        self.peak_equity = 0.0
        self.brake_until_seq = -1
        self.brake_cap = 1.0
        self.filled_trades = 0
        self.seen_fill_ids = set()

    def on_hello(self, msg):
        for s in msg.get("symbols", []):
            name = s["symbol"]
            self.symbols.append(name)
            self.price_scale[name] = int(s.get("price_scale", 6))
            self.qty_scale[name] = int(s.get("qty_scale", 6))
            self.closes[name] = []
        cap = msg.get("capital", {})
        self.quote_scale = int(cap.get("quote_scale", 6))
        self.capital = float(cap.get("quote_units", "0") or 0)
        caps = msg.get("caps", {})
        self.max_positions = int(caps.get("max_open_positions", 7))
        self.max_orders = int(caps.get("max_orders_per_bar", 8))
        self.max_weight = int(caps.get("max_weight_bps", 2500)) / 10000.0
        fees = msg.get("fees", {})
        self.min_notional = float(fees.get("min_notional_quote_units", "0") or 0)
        self.warmup = int(msg.get("warmup_bars", 0) or 0)
        self.peak_equity = self.capital

    def ret(self, sym, bars):
        h = self.closes.get(sym, [])
        if len(h) <= bars or h[-1 - bars] <= 0:
            return None
        return h[-1] / h[-1 - bars] - 1.0

    def volatility(self, sym, bars=12):
        h = self.closes.get(sym, [])
        rets = []
        for i in range(max(1, len(h) - bars), len(h)):
            if h[i - 1] > 0 and h[i] > 0:
                rets.append(math.log(h[i] / h[i - 1]))
        return stdev(rets)

    def score(self, sym, held):
        parts = []
        for bars, w in ((4, 0.45), (12, 0.35), (24, 0.20)):
            r = self.ret(sym, bars)
            if r is not None:
                parts.append((r, w))
        if not parts:
            return -1e9
        mom = sum(r * w for r, w in parts) / sum(w for _, w in parts)
        vol = self.volatility(sym)
        h = self.closes[sym]
        hi = max(h[-24:]) if h else 0.0
        dd = (1.0 - h[-1] / hi) if hi > 0 else 0.0
        s = mom / (1.0 + 14.0 * vol) - 0.30 * dd
        if held:
            # Strong stickiness: synthetic chop tests showed a small bonus
            # still let near-tie challengers rotate the book every cycle,
            # paying fees and slippage for noise. A challenger must now
            # beat an incumbent by a clear margin to displace it.
            s += 0.02
        return s

    def slippage_cap(self, sym, notional, urgent=False):
        depth = self.depth.get(sym, 0.0)
        impact_bps = (notional / depth * 10000.0) if depth > 0 else 120.0
        cap = int(70 + impact_bps * 1.15)
        return int(clamp(cap, 70, 400 if urgent else 260))

    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        self.bar_count += 1
        for bar in msg.get("bars", []):
            sym = bar.get("symbol")
            if sym not in self.closes:
                continue
            scale = 10 ** self.price_scale[sym]
            close = float(bar.get("c", "0") or 0) / scale
            if close > 0:
                self.closes[sym].append(close)
            depths = bar.get("c_depth") or bar.get("o_depth") or []
            vals = [float(d) for d in depths if float(d) > 0]
            if vals:
                self.depth[sym] = min(vals)
        for fill in msg.get("fills", []):
            cid = fill.get("client_id", "")
            if fill.get("status") == "filled" and cid not in self.seen_fill_ids:
                self.seen_fill_ids.add(cid)
                self.filled_trades += 1

        account = msg.get("account", {})
        cash = float(account.get("cash_quote_units", "0") or 0)
        equity = float(account.get("equity_quote_units", "0") or 0)
        if equity <= 0:
            equity = cash
        held_qty = {}
        held_val = {}
        for pos in account.get("positions", []):
            sym = pos.get("symbol")
            qty_raw = int(pos.get("qty", "0") or 0)
            if sym in self.closes and qty_raw > 0 and self.closes[sym]:
                held_qty[sym] = qty_raw
                qty = qty_raw / (10 ** self.qty_scale[sym])
                held_val[sym] = qty * self.closes[sym][-1] * (10 ** self.quote_scale)
        equity = max(equity, cash)
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 0.0
        if self.peak_equity > 0:
            drawdown = 1.0 - equity / self.peak_equity
        if drawdown >= 0.17:
            self.brake_until_seq = seq + 12
            self.brake_cap = 0.35
        elif drawdown >= 0.11:
            if seq > self.brake_until_seq:
                self.brake_cap = 0.55
            else:
                self.brake_cap = min(self.brake_cap, 0.55)
            self.brake_until_seq = seq + 12

        orders = []
        warm = self.bar_count <= self.warmup or seq < self.warmup
        ready = [s for s in self.symbols if len(self.closes[s]) >= 5]
        if warm or len(ready) < 3 or equity <= 0:
            return {"type": "reply", "seq": seq, "orders": orders}

        r12 = {s: self.ret(s, 12) for s in ready}
        r6 = {s: self.ret(s, 6) for s in ready}
        r4 = {s: self.ret(s, 4) for s in ready}
        r12v = [v for v in r12.values() if v is not None]
        breadth = (sum(1 for v in r12v if v > 0) / len(r12v)) if r12v else 0.5
        med12 = median(r12v)
        med6 = median([v for v in r6.values() if v is not None])
        med4 = median([v for v in r4.values() if v is not None])
        medvol = median([self.volatility(s) for s in ready])

        exposure = 0.62 + 0.35 * (breadth - 0.5)
        exposure += clamp(med12 * 1.1, -0.18, 0.15)
        exposure += clamp(med6 * 0.7, -0.08, 0.07)
        exposure -= clamp((medvol - 0.012) * 4.0, 0.0, 0.18)
        if breadth >= 0.7 and med12 > 0:
            exposure = max(exposure, 0.88)
        if breadth <= 0.25:
            exposure = min(exposure, 0.45)
        crash = med4 < -0.06 or (breadth == 0 and med12 < -0.08)
        if crash:
            exposure = min(exposure, 0.35)
        if seq <= self.brake_until_seq:
            exposure = min(exposure, self.brake_cap)
        exposure = clamp(exposure, 0.30, 0.97)

        invested = sum(held_val.values())
        invested_frac = invested / equity if equity > 0 else 0.0
        since = None if self.last_rebalance_seq is None else seq - self.last_rebalance_seq
        due = since is None or since >= 8 or self.pending_deploy
        if (not due and (crash or drawdown >= 0.11)
                and invested_frac > exposure + 0.15
                and (since is None or since >= 4 or med4 < -0.10)):
            due = True
        if not due:
            return {"type": "reply", "seq": seq, "orders": orders}

        scored = sorted(ready, key=lambda s: (-self.score(s, s in held_val), s))
        healthier = [s for s in scored if (r12.get(s) is None or r12[s] > -0.03)]
        pool = scored
        if len(healthier) >= 3:
            pool = [s for s in scored if r12.get(s) is None or r12[s] > -0.08] or scored
        # Retention hysteresis: a held name whose score is within a
        # small margin of the fourth ranked name keeps its slot.
        # Full exits on tiny rank changes were the main churn source
        # in synthetic chop tests.
        picks = pool[:4]
        if len(pool) > 4 and held_val:
            cutoff = self.score(pool[3], pool[3] in held_val)
            retained = [s for s in pool[4:]
                        if s in held_val and self.score(s, True) >= cutoff - 0.025]
            for sym in retained:
                replaceable = [s for s in reversed(picks) if s not in held_val]
                if not replaceable:
                    break
                picks[picks.index(replaceable[0])] = sym
            picks.sort(key=lambda s: (-self.score(s, s in held_val), s))
        if len(picks) > self.max_positions:
            picks = picks[: self.max_positions]

        raw = [0.30, 0.27, 0.23, 0.20][: len(picks)]
        cap_w = min(self.max_weight - 0.01, 0.24)
        weights = {}
        remaining = exposure
        left = list(zip(picks, raw))
        while left:
            tot = sum(w for _, w in left) or 1.0
            capped = []
            for sym, w in left:
                share = remaining * w / tot
                if share >= cap_w:
                    weights[sym] = cap_w
                    capped.append(sym)
            if not capped:
                for sym, w in left:
                    weights[sym] = remaining * w / tot
                break
            remaining -= cap_w * len(capped)
            left = [(s, w) for s, w in left if s not in capped]
            if remaining <= 0:
                for sym, _ in left:
                    weights[sym] = 0.0
                break
        targets = {s: weights.get(s, 0.0) * equity for s in picks}

        # Anti-churn: after the initial deployment, only gaps of at
        # least 5 percent of equity justify paying fees again. The one
        # exception is the minimum-trades rule: if fewer than eight
        # trades have filled well into the scored window, gradually
        # loosen so exact rebalancing toward target weights (trimming
        # overweight winners, topping up laggards) supplies the rest.
        thresh = 0.05 * equity
        if self.filled_trades < 4:
            thresh = 0.018 * equity
        elif self.filled_trades < 8:
            scored_bars = self.bar_count - self.warmup
            if scored_bars >= 56:
                thresh = 0.005 * equity
            elif scored_bars >= 32:
                thresh = 0.01 * equity
        min_notional = max(self.min_notional, 1.0)

        sells = []
        for sym in sorted(held_val):
            cur = held_val[sym]
            tgt = targets.get(sym, 0.0)
            if sym not in targets:
                if cur >= min_notional:
                    sells.append((0, sym, cur, crash))
            elif cur - tgt > thresh and cur - tgt >= min_notional:
                sells.append((1, sym, cur - tgt, crash))
        sells.sort(key=lambda x: (x[0], x[1]))

        buys = []
        for rank, sym in enumerate(picks):
            cur = held_val.get(sym, 0.0)
            gap = targets[sym] - cur
            if gap > thresh and gap >= min_notional:
                buys.append((rank, sym, gap))
        buys.sort()

        spendable = max(0.0, cash * 0.997)
        open_after = len(held_val)
        deferred = False
        planned = []

        for _, sym, value, urgent in sells:
            if len(planned) >= self.max_orders:
                deferred = True
                break
            cur = held_val[sym]
            frac = clamp(value / cur, 0.0, 1.0) if cur > 0 else 0.0
            qty = int(held_qty[sym] * frac)
            if frac >= 0.999:
                qty = held_qty[sym]
            if qty <= 0:
                continue
            planned.append({
                "side": "sell",
                "client_id": "r%d-%s-s" % (seq, sym.lower()),
                "symbol": sym,
                "qty": str(qty),
                "max_slippage_bps": self.slippage_cap(sym, value, urgent),
            })
            if frac >= 0.999:
                open_after -= 1

        for rank, sym, gap in buys:
            if len(planned) >= self.max_orders:
                deferred = True
                break
            is_new = sym not in held_val
            if is_new and len(held_val) >= self.max_positions:
                deferred = True
                continue
            if is_new and open_after >= self.max_positions and not sells:
                deferred = True
                continue
            room = cap_w * equity - held_val.get(sym, 0.0)
            amount = min(gap, spendable, room)
            depth = self.depth.get(sym, 0.0)
            if depth > 0 and amount > depth * 0.025:
                amount = depth * 0.025
            if amount < min_notional:
                if gap >= min_notional:
                    deferred = True
                continue
            notional = int(amount)
            if notional <= 0:
                continue
            planned.append({
                "side": "buy",
                "client_id": "r%d-%s-b" % (seq, sym.lower()),
                "symbol": sym,
                "notional_quote_units": str(notional),
                "max_slippage_bps": self.slippage_cap(sym, notional),
            })
            spendable -= notional
            if is_new:
                open_after += 1
            if notional < gap - min_notional:
                deferred = True

        # Deploy sell proceeds on the next bar, but cap consecutive
        # deferred retries at two: synthetic chop tests showed an
        # uncapped retry loop rebalancing almost every bar.
        if deferred and (sells or buys) and self.pending_streak < 2:
            self.pending_deploy = True
            self.pending_streak += 1
        else:
            self.pending_deploy = False
            self.pending_streak = 0
        self.last_rebalance_seq = seq
        return {"type": "reply", "seq": seq, "orders": planned}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
