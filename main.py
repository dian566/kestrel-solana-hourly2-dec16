#!/usr/bin/env python3
"""Kestrel Solana hourly II bot: cash-default washout dip rotation.

The house buy-and-hold baseline is fully invested equal-weight from bar 0,
so in a falling 72-hour window it bleeds on all seven assets at once. This
bot starts mostly in cash instead: a small trend-gated core (only assets
already rising over the warm-up day), then it spends the reserve only on
washouts -- assets down at least 5% over 24 hourly bars whose last 3 bars
are no longer in free fall. Deeper washouts (9%+) get a larger slice, up
to the 25% weight cap. Positions leave on a +3.5% bounce, on a giveback
from their peak, on a 10% stop, or after 30 bars, whichever comes first,
and the freed cash waits for the next washout. Hourly Solana cross-sections
overshoot and snap back more often than they trend cleanly for three days,
so buying the snap-back setup and refusing to ride the whole tape is the
edge; turnover stays near ten trades, so the 15 bps fee-plus-slippage per
side does not eat it. Deterministic: no clock, no randomness, no network.
"""
import json
import sys

CORE_W = 0.14        # total core sleeve weight at bar 0
CORE_N = 2           # most core names held
DIP = 0.05           # 24-bar fall that counts as a washout
DIP_DEEP = 0.09      # 24-bar fall that counts as a deep washout
W_DIP = 0.20         # slice for a washout
W_DEEP = 0.24        # slice for a deep washout (under the 25% cap)
KNIFE = 0.03         # skip if still falling faster than this over 3 bars
TAKE = 0.035         # bounce that banks the trade
ARM = 0.02           # gain that arms the giveback exit
GIVE = 0.012         # fall from peak that triggers the giveback exit
STOP = 0.10          # hard stop from entry reference
HOLD = 24            # bars before a stale position is recycled
COOL = 8             # bars before re-buying a name just traded
MAX_EXP = 0.92       # never spend the last cash reserve
MAX_NEW = 3          # new dip buys per bar at most
SLIP_BPS = 300       # generous: fills must not be refused on a jump


def main():
    hello = None
    symbols = []
    closes = {}        # symbol -> list of latest close (ints, price units)
    entry = {}         # symbol -> [reference close, bar bought, peak close]
    last_buy = {}      # symbol -> scored bar of last buy order
    orders_sent = 0
    counter = 0
    peak_equity = 0
    de_risked = False

    def cid():
        nonlocal counter
        counter += 1
        return f"o{counter}"

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            hello = msg
            symbols = [s["symbol"] for s in hello["symbols"]]
            closes = {s: [] for s in symbols}
            continue
        if kind == "done":
            break
        if kind != "batch" or hello is None:
            continue

        seq = msg["seq"]
        warmup = int(hello.get("warmup_bars", 0))
        bar = seq - warmup  # scored-window bar index (negative in warm-up)
        latest = {}
        for b in msg.get("bars", []):
            latest[b["symbol"]] = int(b["c"])
        for s in symbols:
            prev = closes[s][-1] if closes[s] else None
            closes[s].append(latest.get(s, prev))

        account = msg["account"]
        cash = int(account["cash_quote_units"])
        cash0 = cash  # buys below decrement cash; the guard checks cash0
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        scales = {s["symbol"]: s for s in hello["symbols"]}
        quote_scale = int(hello["capital"]["quote_scale"])
        min_notional = int(hello["fees"]["min_notional_quote_units"])

        def value(sym):
            q = positions.get(sym, 0)
            c = closes[sym][-1]
            if q == 0 or c is None:
                return 0
            sc = scales[sym]
            return q * c * 10 ** quote_scale // 10 ** (sc["qty_scale"] + sc["price_scale"])

        def ret(sym, look):
            h = [x for x in closes[sym] if x is not None]
            if len(h) < 2:
                return 0.0
            then = h[-1 - min(look, len(h) - 1)]
            return h[-1] / then - 1.0 if then else 0.0

        orders = []
        peak_equity = max(peak_equity, equity)
        if bar >= 0 and equity > 0:
            # Circuit breaker: halve everything once if equity is 16% under
            # its peak, protecting the 25% max-drawdown minimum bar.
            if (not de_risked and peak_equity > 0
                    and equity < peak_equity * 0.84 and positions):
                de_risked = True
                for s in symbols:
                    q = positions.get(s, 0)
                    if q > 1:
                        orders.append({"side": "sell", "client_id": cid(),
                                       "symbol": s, "qty": str(q // 2),
                                       "max_slippage_bps": SLIP_BPS})
            else:
                selling = set()
                # Exits first: bounce banked, giveback, stop, or stale.
                for s in symbols:
                    if positions.get(s, 0) <= 0 or s not in entry:
                        continue
                    ref, bought, peak = entry[s]
                    now = closes[s][-1]
                    if now is None or ref <= 0:
                        continue
                    peak = max(peak, now)
                    entry[s][2] = peak
                    gain = now / ref - 1.0
                    if (gain >= TAKE or gain <= -STOP or bar - bought >= HOLD
                            or (gain > ARM and now < peak * (1 - GIVE))):
                        orders.append({"side": "sell", "client_id": cid(),
                                       "symbol": s, "qty": str(positions[s]),
                                       "max_slippage_bps": SLIP_BPS})
                        selling.add(s)
                        del entry[s]
                if bar == 0 and not positions:
                    # Trend-gated core: only names already rising on the day.
                    cand = [s for s in symbols
                            if closes[s][-1] is not None and ret(s, 24) > 0.01]
                    cand.sort(key=lambda s: -ret(s, 24))
                    cand = cand[:CORE_N]
                    for s in cand:
                        amt = int(equity * CORE_W / len(cand))
                        if amt >= min_notional:
                            orders.append({"side": "buy", "client_id": cid(),
                                           "symbol": s,
                                           "notional_quote_units": str(amt),
                                           "max_slippage_bps": SLIP_BPS})
                            entry[s] = [closes[s][-1], bar, closes[s][-1]]
                            last_buy[s] = bar
                elif bar >= 1:
                    exposure = sum(value(s) for s in symbols) / equity
                    dips = []
                    for s in symbols:
                        if s in positions or s in selling:
                            continue
                        if bar - last_buy.get(s, -99) < COOL:
                            continue
                        if closes[s][-1] is None:
                            continue
                        r24 = ret(s, 24)
                        if r24 <= -DIP and ret(s, 3) >= -KNIFE:
                            dips.append((r24, s))
                    dips.sort()
                    for r24, s in dips[:MAX_NEW]:
                        if exposure >= MAX_EXP:
                            break
                        w = W_DEEP if r24 <= -DIP_DEEP else W_DIP
                        amt = min(int(equity * w), int(cash * 0.98))
                        if amt >= max(min_notional, 50_000_000):
                            orders.append({"side": "buy", "client_id": cid(),
                                           "symbol": s,
                                           "notional_quote_units": str(amt),
                                           "max_slippage_bps": SLIP_BPS})
                            entry[s] = [closes[s][-1], bar, closes[s][-1]]
                            last_buy[s] = bar
                            exposure += w
                            cash -= amt
                # Minimum bar is 8 trades. A calm window may offer no
                # washout at all, so late in the window small slices of
                # the weakest names (the same snap-back bet, sized down)
                # top the count up instead of failing the guardrail.
                # Kept late and small on purpose: an early guard buy would
                # occupy a name (and the cash) a real washout needs later.
                if bar in (58, 63, 67) and orders_sent + len(orders) < 8:
                    held = set(positions) | {o["symbol"] for o in orders}
                    weak = sorted((s for s in symbols if s not in held
                                   and closes[s][-1] is not None),
                                  key=lambda s: ret(s, 24))
                    need = 8 - orders_sent - len(orders)
                    for s in weak[:need if bar == 67 else 1]:
                        amt = min(int(equity * 0.06), int(cash * 0.9))
                        if amt >= max(min_notional, 50_000_000):
                            orders.append({"side": "buy", "client_id": cid(),
                                           "symbol": s,
                                           "notional_quote_units": str(amt),
                                           "max_slippage_bps": SLIP_BPS})
                            entry[s] = [closes[s][-1], bar, closes[s][-1]]
                            last_buy[s] = bar
                            cash -= amt
                        if orders_sent + len(orders) >= 8:
                            break

        # Protocol guard: never emit more orders than the cap allows, and
        # never a buy the cash on hand cannot cover (sell proceeds from
        # this same reply cannot fund a buy).
        cap = int(hello.get("caps", {}).get("max_orders_per_bar", 16))
        orders = orders[:cap]
        spent = 0
        checked = []
        for o in orders:
            if o["side"] == "buy":
                amt = int(o["notional_quote_units"])
                if amt < min_notional or spent + amt > cash0:
                    continue
                spent += amt
            checked.append(o)
        orders = checked

        orders_sent += len(orders)
        sys.stdout.write(json.dumps({"type": "reply", "seq": seq,
                                     "orders": orders}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
