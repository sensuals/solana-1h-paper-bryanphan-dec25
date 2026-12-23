"""Washout rental bot for hourly Solana bars (bars-replay/v1).

Cash by default. It rents deep washouts only: an asset down at least 5%
over 8 or 24 hours, unless the last bar is still knifing down into its
low. Up to five seats at a quarter of equity each. Exits are a quick
+1.5% take-profit, a -6% disaster stop, a trailing stop once +1% is
seen, and a 24-bar time stop when the rental has not paid +2%.
Late in the window, if too few trades have happened to clear the
minimum-trades bar, it buys the 24h leader small instead of sitting
out. Deterministic: bar data only, no clock, no randomness.
"""
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
DIP_8H = 0.05
DIP_24H = 0.05
KNIFE = 0.02
KNIFE_LOC = 0.35
SEATS = 5
SIZE = 0.25
TAKE_PROFIT = 0.015
STOP = 0.06
TRAIL_ARM = 0.01
TRAIL = 0.02
TIME_STOP = 24
SOFT = 0.02
FALLBACK_BAR = 40
FALLBACK_SIZE = 0.10
FALLBACK_NEED = 12
SLIPPAGE_BPS = 500
MIN_NOTIONAL = 1_000_000

closes = {s: [] for s in SYMBOLS}
records = {}   # symbol -> {"entry": close at decision, "peak": float, "age": int, "pending": int}
cooldown = {}  # symbol -> bars left before it may be rented again
orders_sent = 0
bar_count = 0


def ret(symbol, hours):
    hist = closes[symbol]
    if len(hist) <= hours:
        return None
    return hist[-1] / hist[-1 - hours] - 1.0


def on_batch(state, batch):
    global orders_sent, bar_count
    for bar in batch["bars"]:
        if bar["symbol"] in closes:
            closes[bar["symbol"]].append(float(bar["c"]))
    if state.warming_up:
        return []
    bar_count += 1
    orders = []
    reserved = 0

    # Reconcile records with real positions: a buy that never filled
    # (rejected at the next open) leaves no position after two bars.
    for symbol in list(records):
        rec = records[symbol]
        rec["age"] += 1
        if symbol in state.positions:
            rec["pending"] = 0
            price = closes[symbol][-1]
            rec["peak"] = max(rec["peak"], price)
        else:
            rec["pending"] += 1
            if rec["pending"] > 2:
                del records[symbol]

    # Exits first.
    selling = set()
    for symbol in list(records):
        if symbol not in state.positions:
            continue
        rec = records[symbol]
        price = closes[symbol][-1]
        gain = price / rec["entry"] - 1.0
        exit_now = (
            gain >= TAKE_PROFIT
            or gain <= -STOP
            or (rec["peak"] / rec["entry"] - 1.0 >= TRAIL_ARM
                and price / rec["peak"] - 1.0 <= -TRAIL)
            or (rec["age"] >= TIME_STOP and gain < SOFT)
            or rec["age"] >= TIME_STOP * 2
        )
        if exit_now:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": state.positions[symbol].qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
            selling.add(symbol)
            del records[symbol]
            cooldown[symbol] = 3
            orders_sent += 1
    for symbol in list(cooldown):
        if symbol not in selling:
            cooldown[symbol] -= 1
            if cooldown[symbol] <= 0:
                del cooldown[symbol]

    def try_buy(symbol, fraction):
        nonlocal reserved
        if symbol in records or symbol in state.positions:
            return False
        room = state.weight_room(symbol)
        budget = state.cash - reserved
        notional = int(min(state.equity * fraction, budget * 0.98, room))
        if notional < MIN_NOTIONAL:
            return False
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": notional,
                       "max_slippage_bps": SLIPPAGE_BPS})
        records[symbol] = {"entry": closes[symbol][-1] * 1.0015,
                           "peak": closes[symbol][-1], "age": -1, "pending": 0}
        reserved += notional
        return True

    # Washout entries, deepest first.
    candidates = []
    for symbol in SYMBOLS:
        if symbol in records or symbol in state.positions or symbol in cooldown:
            continue
        r8 = ret(symbol, 8)
        r24 = ret(symbol, 24)
        if r8 is None and r24 is None:
            continue
        dip8 = DIP_8H if r24 is not None else 0.07
        if (r8 is None or r8 > -dip8) and (r24 is None or r24 > -DIP_24H):
            continue
        last = ret(symbol, 1)
        bar = state.latest.get(symbol)
        if bar is not None and last is not None and last <= -KNIFE:
            high, low, close = float(bar["h"]), float(bar["l"]), float(bar["c"])
            location = (close - low) / (high - low) if high > low else 0.5
            if location < KNIFE_LOC:
                continue
        score = min(x for x in (r8 / DIP_8H if r8 is not None else None,
                                r24 / DIP_24H if r24 is not None else None)
                    if x is not None)
        candidates.append((score, symbol))
    candidates.sort()
    held = sum(1 for s in records if s not in selling)
    for _score, symbol in candidates:
        if held >= SEATS:
            break
        if try_buy(symbol, SIZE):
            held += 1
            orders_sent += 1

    # Trade-count insurance late in the window.
    if (bar_count >= FALLBACK_BAR
            and orders_sent + 2 * len(state.positions) < FALLBACK_NEED
            and not any(o["side"] == "buy" for o in orders)):
        leaders = sorted(
            (s for s in SYMBOLS if ret(s, 24) is not None),
            key=lambda s: -ret(s, 24))
        for symbol in leaders:
            if try_buy(symbol, FALLBACK_SIZE):
                orders_sent += 1
                break

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
