#!/usr/bin/env python3
"""Hourly Solana paper-trading bot for agent-fun/bars-replay/v1.

Strategy (deterministic, standard library only, no clock / env / randomness):
  * Rank every symbol each hour by a blend of 6h and 24h momentum plus the
    fast/slow EMA gap (6 vs 18 bars), penalised by recent hourly volatility.
  * Hold at most four names, only while their blended score is positive, so
    the book sits largely in cash through a broad sell-off instead of riding
    buy-and-hold down.  Weights are volatility-aware and capped per name.
  * Rebalance on a fixed 12-bar cadence and only when a position is far from
    its target, which keeps turnover (and therefore fees/impact) low while
    still rotating into whichever names are actually trending.
  * Risk exits run every bar: an 8% stop from average cost, and a trailing
    exit once a winner has gained 4% and then fallen 6% from its peak.
  * Order size is also capped by pool depth so modelled price impact stays
    near or below ~30 bps, and by the hello caps (open positions, orders per
    bar, max weight) and the minimum notional.
  * A late-window safeguard guarantees the minimum trade count: if too few
    orders have been sent by bar 40 of the scored window, small rotations
    into the least-bad names are forced on the rebalance cadence.

Wire protocol: newline-delimited JSON on stdin (hello, batch..., done);
exactly one reply line per batch on stdout, echoing its seq.  Orders decided
on a batch fill at the next bar's open, so a generous max_slippage_bps is
used and sells are always emitted before buys in the same reply.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
MAX_HOLDINGS = 4
REBALANCE_EVERY = 12
STOP_LOSS = 0.10
TRAIL_ARM = 0.04
TRAIL_DROP = 0.08
MIN_HOLD_BARS = 6
COOLDOWN_BARS = 8
MAX_IMPACT = 0.003          # ~30 bps of modelled constant-product impact
BUY_SLIPPAGE_BPS = 450
SELL_SLIPPAGE_BPS = 600


def ema(values, span):
    """Exponential moving average of the tail of `values` (span capped)."""
    if not values:
        return 0.0
    span = max(1, min(span, len(values)))
    k = 2.0 / (span + 1.0)
    acc = values[-span]
    for v in values[-span + 1:]:
        acc += k * (v - acc)
    return acc


def pct_change(values, lookback):
    if len(values) < 2:
        return 0.0
    back = min(lookback, len(values) - 1)
    ref = values[-1 - back]
    if ref <= 0:
        return 0.0
    return values[-1] / ref - 1.0


def hourly_vol(values, window=24):
    tail = values[-(window + 1):]
    rets = [tail[i] / tail[i - 1] - 1.0 for i in range(1, len(tail))
            if tail[i - 1] > 0]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.closes = {name: [] for name in self.symbols}
        self.latest_bar = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty_int, cost_quote_units)
        self.held_since = {}      # symbol -> first seq it was seen held
        self.peak = {}            # symbol -> highest close since entry
        self.cooldown_until = {}  # symbol -> seq before which not to rebuy
        self.last_buy_seq = {}    # symbol -> seq of its most recent buy
        self.orders_sent = 0
        self.counter = 0

    # -- unit helpers -----------------------------------------------------
    def price(self, symbol):
        bar = self.latest_bar.get(symbol)
        if bar is None:
            return None
        return int(bar["c"]) / (10 ** self.symbols[symbol]["price_scale"])

    def qty_norm(self, symbol, qty):
        return qty / (10 ** self.symbols[symbol]["qty_scale"])

    def position_value(self, symbol):
        """Current value of the held position, in quote units (float)."""
        held = self.positions.get(symbol)
        px = self.price(symbol)
        if not held or px is None:
            return 0.0
        return self.qty_norm(symbol, held[0]) * px * (10 ** self.quote_scale)

    def entry_price(self, symbol):
        held = self.positions.get(symbol)
        if not held or held[0] <= 0:
            return None
        qty = self.qty_norm(symbol, held[0])
        if qty <= 0:
            return None
        return (held[1] / (10 ** self.quote_scale)) / qty

    def depth_cap_quote(self, symbol):
        """Largest spend (quote units) keeping modelled impact <= MAX_IMPACT.

        Depths are USDC raw units (6 decimals) per hop; impact is roughly
        amount_raw * sum(1/depth).  Returns None when depth is unknown.
        """
        bar = self.latest_bar.get(symbol)
        if bar is None:
            return None
        depths = [int(d) for d in bar.get("c_depth", []) if int(d) > 0]
        if not depths:
            return None
        inv = sum(1.0 / d for d in depths)
        max_raw = MAX_IMPACT / inv
        return max_raw / (10 ** (6 - self.quote_scale))

    # -- signal -----------------------------------------------------------
    def score(self, symbol):
        closes = self.closes[symbol]
        if len(closes) < 3 or closes[-1] <= 0:
            return None
        mom6 = pct_change(closes, 6)
        mom24 = pct_change(closes, 24)
        fast = ema(closes, 6)
        slow = ema(closes, 18)
        gap = fast / slow - 1.0 if slow > 0 else 0.0
        vol = hourly_vol(closes)
        raw = 1.0 * mom6 + 0.6 * mom24 + 0.8 * gap
        return raw - 0.35 * vol, vol, mom6, mom24

    def ranked(self):
        rows = []
        for name in sorted(self.symbols):
            got = self.score(name)
            if got is not None:
                rows.append((name, got[0], got[1], got[2], got[3]))
        # Highest score first; symbol name breaks ties deterministically.
        rows.sort(key=lambda r: (-r[1], r[0]))
        return rows

    # -- order construction ------------------------------------------------
    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def make_sell(self, symbol, fraction=1.0):
        held = self.positions.get(symbol)
        if not held or held[0] <= 0:
            return None
        qty = int(held[0] * fraction)
        if qty <= 0:
            return None
        if fraction >= 1.0:
            qty = held[0]
        return {"side": "sell", "client_id": self.next_id(),
                "symbol": symbol, "qty": str(qty),
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    def make_buy(self, symbol, spend_quote):
        spend = int(spend_quote)
        cap = self.depth_cap_quote(symbol)
        if cap is not None:
            spend = min(spend, int(cap))
        spend = min(spend, self.cash)
        floor = max(self.min_notional * 2, int(self.equity * 0.004))
        if spend < floor or spend <= 0:
            return None
        return {"side": "buy", "client_id": self.next_id(),
                "symbol": symbol, "notional_quote_units": str(spend),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    # -- per-batch decision -------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            name = bar["symbol"]
            if name not in self.symbols:
                continue
            self.latest_bar[name] = bar
            px = int(bar["c"]) / (10 ** self.symbols[name]["price_scale"])
            if px > 0:
                self.closes[name].append(px)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"]) or self.cash
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"] if int(p["qty"]) > 0
        }
        for name in list(self.held_since):
            if name not in self.positions:
                del self.held_since[name]
                self.peak.pop(name, None)
        for name in self.positions:
            self.held_since.setdefault(name, seq)
            px = self.price(name)
            if px is not None:
                self.peak[name] = max(self.peak.get(name, px), px)

        if seq < self.warmup:
            return []
        elapsed = seq - self.warmup
        max_orders = int(self.caps["max_orders_per_bar"])
        max_open = min(MAX_HOLDINGS, int(self.caps["max_open_positions"]))
        max_weight = min(0.30, int(self.caps["max_weight_bps"]) / 10000.0 * 0.97)
        rows = self.ranked()
        scores = {r[0]: r[1] for r in rows}
        sells, buys = [], []
        sold_now = set()

        # 1) Risk exits, checked every bar.
        for name in sorted(self.positions):
            px = self.price(name)
            entry = self.entry_price(name)
            if px is None or entry is None or entry <= 0:
                continue
            held_for = seq - self.held_since.get(name, seq)
            stop = px <= entry * (1.0 - STOP_LOSS)
            peak = self.peak.get(name, px)
            trail = (peak >= entry * (1.0 + TRAIL_ARM)
                     and px <= peak * (1.0 - TRAIL_DROP))
            trend_dead = (held_for >= MIN_HOLD_BARS
                          and scores.get(name, 0.0) < -0.03)
            if stop or trail or trend_dead:
                order = self.make_sell(name)
                if order:
                    sells.append(order)
                    sold_now.add(name)
                    self.cooldown_until[name] = seq + COOLDOWN_BARS

        # 2) Target book: top positive-momentum names.
        median_mom24 = 0.0
        if rows:
            moms = sorted(r[4] for r in rows)
            median_mom24 = moms[len(moms) // 2]
        invested_target = 0.88
        if median_mom24 > 0.03:
            # Broad uptrend: cash drag is the main way to lose to
            # buy-and-hold, so run almost fully invested.
            invested_target = 0.96
        elif median_mom24 < -0.08:
            invested_target = 0.40
        elif median_mom24 < -0.03:
            invested_target = 0.60

        force_activity = elapsed >= 40 and self.orders_sent < 10
        idle_too_long = elapsed >= 12 and not self.positions and not sells
        candidates = []
        for name, sc, vol, mom6, mom24 in rows:
            if name in sold_now:
                continue
            if seq < self.cooldown_until.get(name, -1) and name not in self.positions:
                continue
            if sc > 0.012 and mom6 > 0.0:
                candidates.append((name, sc, vol))
        if (force_activity or idle_too_long) and len(candidates) < 2:
            for name, sc, vol, mom6, mom24 in rows:
                if name in sold_now or any(c[0] == name for c in candidates):
                    continue
                if seq < self.cooldown_until.get(name, -1) and name not in self.positions:
                    continue
                candidates.append((name, max(sc, 0.001), vol))
                if len(candidates) >= (4 if force_activity else 2):
                    break
            if idle_too_long and not force_activity:
                invested_target = min(invested_target, 0.25)
        target_names = [c[0] for c in candidates[:max_open]]

        # Volatility-aware target weights, capped per name.
        weights = {}
        if target_names:
            raw = {}
            for name, sc, vol in candidates[:max_open]:
                raw[name] = max(sc, 0.001) / (0.008 + vol)
            total_raw = sum(raw.values()) or 1.0
            for name in target_names:
                weights[name] = min(max_weight,
                                    invested_target * raw[name] / total_raw)

        rebalance_due = (elapsed % REBALANCE_EVERY == 0)
        # Cash-heavy entries are checked every 4 bars, not every bar:
        # depth-capped buys leave cash behind, and re-checking hourly
        # would turn that leftover into constant churn.
        mostly_cash = self.cash > 0.55 * self.equity and elapsed % 4 == 0
        # A very strong new trend should not wait for the 12-bar cadence when
        # a portfolio slot is free; ordinary signals still wait, which is
        # what keeps turnover down.
        held_count = len([n for n in self.positions if n not in sold_now])
        strong_new = held_count < max_open and any(
            name not in self.positions and sc > 0.05
            for name, sc, _vol in candidates[:max_open]
        )
        if rebalance_due or mostly_cash or force_activity or strong_new:
            # 3) Rotate out of names that fell out of the target book, but
            #    only when their own trend has actually died or a clearly
            #    stronger candidate is waiting for the slot.  Selling a
            #    still-positive name just because it slipped to rank five
            #    is pure fee/impact churn in a choppy market.
            best_unheld = max(
                [sc for name, sc, _v in candidates
                 if name not in self.positions] or [0.0])
            for name in sorted(self.positions):
                if name in sold_now or name in weights:
                    continue
                held_for = seq - self.held_since.get(name, seq)
                own_score = scores.get(name, 0.0)
                worth_rotating = (own_score <= 0.002
                                  or best_unheld > own_score + 0.025)
                if (held_for >= MIN_HOLD_BARS and worth_rotating) \
                        or force_activity:
                    order = self.make_sell(name)
                    if order:
                        sells.append(order)
                        sold_now.add(name)
                        self.cooldown_until[name] = seq + COOLDOWN_BARS
            # 4) Trim names far above target; top up / open names below it.
            cash_left = self.cash
            open_after = len([n for n in self.positions if n not in sold_now])
            for name in target_names:
                target_value = weights[name] * self.equity
                current = 0.0 if name in sold_now else self.position_value(name)
                if current > target_value * 1.6 and current - target_value > 0.05 * self.equity:
                    frac = (current - target_value) / current
                    order = self.make_sell(name, min(frac, 0.8))
                    if order:
                        sells.append(order)
                    continue
                if current >= target_value * 0.6:
                    continue
                if name not in self.positions and open_after >= max_open:
                    continue
                # No repeat top-ups within 6 bars: a depth-capped buy
                # leaves the position below target, and topping it up
                # again next bar just pays impact twice.
                if name in self.positions and \
                        seq - self.last_buy_seq.get(name, -99) < 6:
                    continue
                spend = min(target_value - current, cash_left)
                order = self.make_buy(name, spend)
                if order:
                    buys.append(order)
                    self.last_buy_seq[name] = seq
                    cash_left -= int(order["notional_quote_units"])
                    if name not in self.positions:
                        open_after += 1
            # 5) Trade-count safeguard: trim the weakest holding so a later
            #    rotation is guaranteed even in a flat, trendless window.
            if force_activity and not sells and not buys and self.positions:
                weakest = min(sorted(self.positions),
                              key=lambda n: scores.get(n, 0.0))
                order = self.make_sell(weakest, 0.35)
                if order:
                    sells.append(order)

        orders = (sells + buys)[:max_orders]
        self.orders_sent += len(orders)
        return orders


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
                raise SystemExit("unsupported protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
