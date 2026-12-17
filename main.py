#!/usr/bin/env python3
"""Hourly momentum rotation bot for the bars-replay/v1 harness.

Protocol (NDJSON over stdin/stdout):
  in : one "hello" line describing symbols, capital, caps and fees,
       then one "batch" line per hourly bar with the latest bars,
       fills from earlier orders, and the current account snapshot.
  out: exactly one reply line per batch:
       {"type": "reply", "seq": <seq>, "orders": [...]}

Strategy sketch
---------------
The final window is unseen and only 72 hourly bars long, so the bot
keeps things simple and defensive:

* Cold start: on the first bar there is a single close per symbol and
  therefore no momentum signal yet.  Instead of sitting in cash (and
  risking the minimum-trades guardrail), it buys a small diversified
  probe of every symbol, roughly 6% of equity each.
* Afterwards each symbol gets a momentum score from log returns over
  6h / 12h / 24h lookbacks (shorter when history is still short),
  normalised by sqrt(lookback), with a mild volatility penalty.
* Only positive-score symbols are held, at most four of them.  Total
  exposure grows with breadth (how many symbols score positive), each
  position is capped near a quarter of equity, and the rest stays in
  cash.  When nothing scores positive the target is all cash, which
  is what keeps drawdown contained in a falling market.
* A position worth less than 92% of its cost is cut to zero for that
  bar (stop-loss), and rebalancing only happens outside a band so
  fees and slippage are not churned away on noise.

Everything is deterministic: no clock, no environment, no randomness.
Only the Python standard library is used.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
PROBE_WEIGHT = 0.06          # cold-start probe per symbol (fraction of equity)
MAX_POSITIONS = 4            # hold at most this many symbols at once
POSITION_CAP = 0.24          # target weight cap per symbol
WEIGHT_ROOM = 0.245          # hard room limit when sizing a buy
BASE_EXPOSURE = 0.30         # exposure with a single positive score
BREADTH_STEP = 0.18          # extra exposure per additional positive score
MAX_EXPOSURE = 0.96
STOP_LOSS_RATIO = 0.92       # cut a position below 92% of its cost
REBALANCE_BAND = 0.035       # only rebalance if some drift exceeds 3.5%
MIN_ORDER_DRIFT = 0.02       # ... and only order drifts above 2%
LATE_PROBE_WEIGHT = 0.02     # guardrail probe size late in the window
LATE_PROBE_SEQ = 60          # start worrying about trade count from here
MIN_TRADES = 8               # guardrail: at least this many filled trades
SLIPPAGE_BPS = 500
LOOKBACKS = ((6, 0.45), (12, 0.35), (24, 0.20))


def to_int(value, default=0):
    """Best-effort integer parse for harness numeric fields.

    Amounts arrive as ints or as decimal strings; accept both (and a
    float, just in case) without ever raising.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        try:
            return int(round(float(str(value).strip())))
        except (TypeError, ValueError):
            return default


class Bot:
    """Stateful reply engine: one instance per run of the harness."""

    def __init__(self):
        self.symbols = []            # symbol names, in hello order
        self.price_scale = {}        # symbol -> price decimal scale
        self.qty_scale = {}          # symbol -> quantity decimal scale
        self.quote_scale = 6
        self.max_orders = 16
        self.min_notional = 1_000_000
        self.warmup_bars = 0
        self.closes = {}             # symbol -> list of bar closes (ints)
        self.filled_trades = 0       # fills observed so far
        self.order_counter = 0       # for unique client ids

    # -- hello -----------------------------------------------------------
    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.quote_scale = to_int(capital.get("quote_scale"), 6)
        caps = msg.get("caps") or {}
        self.max_orders = to_int(caps.get("max_orders_per_bar"), 16) or 16
        self.warmup_bars = to_int(msg.get("warmup_bars"), 0)
        fees = msg.get("fees") or {}
        if isinstance(fees, dict):
            for key, val in fees.items():
                if "min" in str(key).lower() and "notional" in str(key).lower():
                    parsed = to_int(val, 0)
                    if parsed > 0:
                        self.min_notional = parsed
        for entry in msg.get("symbols") or []:
            if not isinstance(entry, dict):
                continue
            symbol = entry.get("symbol")
            if not symbol:
                continue
            if symbol not in self.price_scale:
                self.symbols.append(symbol)
            self.price_scale[symbol] = to_int(entry.get("price_scale"), 0)
            self.qty_scale[symbol] = to_int(entry.get("qty_scale"), 0)
            self.closes.setdefault(symbol, [])

    # -- scoring ---------------------------------------------------------
    def momentum_score(self, symbol):
        """Weighted multi-lookback log-return score for one symbol."""
        closes = self.closes.get(symbol) or []
        if len(closes) < 2 or closes[-1] <= 0:
            return None
        score = 0.0
        for lookback, weight in LOOKBACKS:
            span = min(lookback, len(closes) - 1)
            if span <= 0:
                continue
            past = closes[-1 - span]
            if past <= 0:
                continue
            score += weight * math.log(closes[-1] / past) / math.sqrt(span)
        if len(closes) >= 12:
            # Mild penalty for jumpy symbols: standard deviation of the
            # most recent hourly log returns.
            rets = []
            window = closes[-13:]
            for prev, cur in zip(window, window[1:]):
                if prev > 0 and cur > 0:
                    rets.append(math.log(cur / prev))
            if len(rets) >= 2:
                mean = sum(rets) / len(rets)
                var = sum((r - mean) ** 2 for r in rets) / len(rets)
                # Kept light (0.15): a heavier penalty flips the sign
                # of marginal scores in a flat tape and churns fees.
                score -= 0.15 * math.sqrt(var)
        return score

    # -- valuation -------------------------------------------------------
    def position_value(self, symbol, qty):
        """Quote-unit value of `qty` units at the latest bar close."""
        closes = self.closes.get(symbol) or []
        if not closes or qty <= 0:
            return 0
        close = closes[-1]
        numerator = qty * close * (10 ** self.quote_scale)
        denominator = 10 ** (self.qty_scale.get(symbol, 0)
                              + self.price_scale.get(symbol, 0))
        return numerator // denominator

    # -- order helpers ---------------------------------------------------
    def client_id(self, seq, symbol):
        self.order_counter += 1
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "-"
                       for ch in str(symbol))
        return "o%d-%d-%s" % (seq, self.order_counter, safe)

    def buy_order(self, seq, symbol, notional):
        return {
            "side": "buy",
            "client_id": self.client_id(seq, symbol),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def sell_order(self, seq, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.client_id(seq, symbol),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    # -- batch -----------------------------------------------------------
    def on_batch(self, msg):
        seq = to_int(msg.get("seq"), 0)

        # Record this bar's closes before deciding anything.
        for bar in msg.get("bars") or []:
            if not isinstance(bar, dict):
                continue
            symbol = bar.get("symbol")
            if not symbol:
                continue
            if symbol not in self.closes:
                # A symbol the hello did not announce: track it anyway
                # so history is complete if it becomes tradable.
                self.closes[symbol] = []
                self.price_scale.setdefault(symbol, 0)
                self.qty_scale.setdefault(symbol, 0)
                if symbol not in self.symbols:
                    self.symbols.append(symbol)
            self.closes[symbol].append(to_int(bar.get("c"), 0))

        # Count filled trades for the minimum-trades guardrail.
        for fill in msg.get("fills") or []:
            if isinstance(fill, dict) and fill.get("status") == "filled":
                self.filled_trades += 1

        account = msg.get("account") or {}
        cash = to_int(account.get("cash_quote_units"), 0)
        holdings = {}   # symbol -> (qty, cost_quote_units, value)
        for pos in account.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            symbol = pos.get("symbol")
            qty = to_int(pos.get("qty"), 0)
            if not symbol or qty <= 0:
                continue
            cost = to_int(pos.get("cost_quote_units"), 0)
            holdings[symbol] = (qty, cost, self.position_value(symbol, qty))

        equity = to_int(account.get("equity_quote_units"), 0)
        if equity <= 0:
            equity = cash + sum(v[2] for v in holdings.values())

        orders = []
        if equity > 0 and seq >= self.warmup_bars:
            orders = self.decide(seq, cash, equity, holdings)
        return {"type": "reply", "seq": seq, "orders": orders[: self.max_orders]}

    def decide(self, seq, cash, equity, holdings):
        min_order_value = 2 * self.min_notional
        tradable = [s for s in self.symbols if self.closes.get(s)]
        if not tradable:
            return []

        # Cold start: a single close per symbol means no signal yet.
        # Buy the diversified probe so the book participates from the
        # first bar and the trade-count guardrail is nearly met.
        longest = max(len(self.closes[s]) for s in tradable)
        if seq == 0 and longest <= 1 and not holdings:
            orders = []
            budget = int(0.98 * cash)
            for symbol in tradable:
                notional = min(int(PROBE_WEIGHT * equity), budget)
                if notional < min_order_value:
                    continue
                orders.append(self.buy_order(seq, symbol, notional))
                budget -= notional
            return orders

        # Momentum scores and the target book.
        scores = {}
        for symbol in tradable:
            score = self.momentum_score(symbol)
            if score is not None:
                scores[symbol] = score
        hello_order = {s: i for i, s in enumerate(self.symbols)}
        ranked = sorted(scores, key=lambda s: (-scores[s], hello_order[s]))
        positives = [s for s in ranked if scores[s] > 0]

        targets = {s: 0 for s in tradable}
        late_probe = []
        if positives:
            chosen = positives[:MAX_POSITIONS]
            exposure = min(MAX_EXPOSURE,
                           BASE_EXPOSURE + BREADTH_STEP * len(positives))
            per_symbol = min(POSITION_CAP, exposure / len(chosen))
            for symbol in chosen:
                targets[symbol] = int(per_symbol * equity)
        elif seq >= LATE_PROBE_SEQ and self.filled_trades < MIN_TRADES:
            # Nothing looks good, but the trade-count guardrail still
            # needs fills: probe the two least-negative symbols.
            late_probe = ranked[:2]
            for symbol in late_probe:
                targets[symbol] = int(LATE_PROBE_WEIGHT * equity)

        # Stop-loss overrides any target for a losing position.
        for symbol, (qty, cost, value) in holdings.items():
            if cost > 0 and value < STOP_LOSS_RATIO * cost:
                targets[symbol] = 0
                if symbol in late_probe:
                    late_probe.remove(symbol)

        # Rebalance band: ignore small drift entirely, unless a late
        # guardrail probe is due (its 2% size sits inside the band).
        drifts = {}
        for symbol in tradable:
            value = holdings.get(symbol, (0, 0, 0))[2]
            drifts[symbol] = targets.get(symbol, 0) - value
        biggest = max((abs(d) for d in drifts.values()), default=0)
        if biggest <= REBALANCE_BAND * equity and not late_probe:
            return self.guardrail_trade(seq, cash, equity, holdings,
                                        ranked, min_order_value)

        sells = []
        buys = []
        buy_budget = int(0.98 * cash)
        for symbol in tradable:
            drift = drifts[symbol]
            qty, cost, value = holdings.get(symbol, (0, 0, 0))
            if drift < 0:
                # Sell the excess; a full exit sells the whole qty.
                excess = -drift
                if excess <= MIN_ORDER_DRIFT * equity and targets[symbol] != 0:
                    continue
                if excess < min_order_value and targets[symbol] != 0:
                    continue
                if value > 0:
                    sell_qty = min(qty, qty * excess // value)
                else:
                    sell_qty = qty
                if targets[symbol] == 0:
                    sell_qty = qty
                if sell_qty > 0:
                    sells.append(self.sell_order(seq, symbol, sell_qty))
            elif drift > 0:
                if drift <= MIN_ORDER_DRIFT * equity and symbol not in late_probe:
                    continue
                room = int(WEIGHT_ROOM * equity) - value
                notional = min(drift, room, buy_budget)
                if notional < min_order_value:
                    continue
                buys.append(self.buy_order(seq, symbol, notional))
                buy_budget -= notional

        # Sells first: they free weight room even if the cash from them
        # only lands after this bar's orders fill at the next open.
        if sells or buys:
            return sells + buys
        return self.guardrail_trade(seq, cash, equity, holdings,
                                    ranked, min_order_value)

    def guardrail_trade(self, seq, cash, equity, holdings, ranked,
                        min_order_value):
        """Last-resort trade so the minimum-trades guardrail is met.

        The cold-start probe normally fills seven trades and ordinary
        rebalancing supplies the rest, but a quiet tape could leave the
        book inside the rebalance band for the whole window.  From bar
        64 on, if fewer than eight fills have been observed and no
        other order is going out, place one small trade: a 2% buy of
        the best-scoring symbol with weight room, or failing that a
        2%-of-equity trim of the largest holding.
        """
        if seq < 64 or self.filled_trades >= MIN_TRADES:
            return []
        budget = int(0.98 * cash)
        for symbol in ranked:
            value = holdings.get(symbol, (0, 0, 0))[2]
            room = int(WEIGHT_ROOM * equity) - value
            notional = min(int(LATE_PROBE_WEIGHT * equity), room, budget)
            if notional >= min_order_value:
                return [self.buy_order(seq, symbol, notional)]
        if holdings:
            symbol = max(holdings, key=lambda s: holdings[s][2])
            qty, _cost, value = holdings[symbol]
            if value > 0 and qty > 0:
                trim = min(qty, qty * int(LATE_PROBE_WEIGHT * equity) // value)
                if trim > 0:
                    return [self.sell_order(seq, symbol, trim)]
        return []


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
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
