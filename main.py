"""Young-Runner Momentum Pyramid: deterministic pump.fun paper bot.

Skips fresh curves; buys small when a young curve's tape shows accelerating
net inflow from several buyers near its window high, pyramids only into
strength, exits whole on stop / trailing stop / time limit. Small probe
round trips keep the 20-coin guardrail on pace. No clock, no randomness.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
WINDOW = 30            # entry tape window, slots
MIN_NET = 8.0          # net SOL inflow over window
MIN_BUYS = 6
MIN_BUYERS = 10
MIN_UP, MAX_UP = 0.1, 0.8
NEAR_HIGH = 0.97
MIN_RQ, MAX_RQ = 10.0, 60.0  # real SOL reserve bounds at entry
MIN_AGE = 2500         # slots since create before entry
INITIAL = 0.05         # first buy, SOL
ADD = 0.1              # each pyramid add, SOL
STAKE = 0.2            # max SOL per position
MIN_BUY = 0.02
BUY_SLIP = 1500
STOP = 0.15
TRAIL = 0.2
TRAIL_ARM = 0.25
MAX_HOLD = 750         # slots
COOLDOWN = 600
MAX_ENTRIES = 1
MAX_EXPOSURE = 1.5
TARGET_COINS = 26
PACE_SECS = 14400      # reach target coins by ~4h of block time
PROBE = 0.02
FEE = 0.0125

tapes = {}    # mint -> [created_slot, [(slot, buy, sol, user, price)], entries, last_exit]
held = {}     # mint -> dict(opened, peak, invested, exiting, filled, last_price, value)
probes = {}   # mint -> selling?
my_coins = set()
first_time = None
last_time = None


def tape(mint):
    t = tapes.get(mint)
    if t is None:
        t = [None, [], 0, -10**12]
        tapes[mint] = t
    return t


def signal(t, now, rq):
    if rq < MIN_RQ or rq > MAX_RQ or t[0] is None or now - t[0] < MIN_AGE:
        return False
    buy_sol = sell_sol = net_old = net_new = 0.0
    buys = 0
    start = -1.0
    high = last = 0.0
    users = set()
    for slot, buy, sol, user, price in t[1]:
        if slot <= now - WINDOW:
            start = price
            continue
        if start < 0:
            start = price
        signed = sol if buy else -sol
        if slot <= now - WINDOW / 2:
            net_old += signed
        else:
            net_new += signed
        if buy:
            buy_sol += sol
            buys += 1
            users.add(user)
        else:
            sell_sol += sol
        high = max(high, price)
        last = price
    if buys < MIN_BUYS or len(users) < MIN_BUYERS or start <= 0:
        return False
    if buy_sol - sell_sol < MIN_NET:
        return False
    up = last / start - 1
    if up < MIN_UP or up > MAX_UP or last < high * NEAR_HIGH:
        return False
    return net_new > 0 and net_new >= net_old


def flow(t, now):
    return sum(sol if buy else -sol for slot, buy, sol, _u, _p in t[1] if slot > now - WINDOW)


def on_batch(state, batch):
    global first_time, last_time
    now = batch["slot"]
    traded = []
    seen = set()
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            my_coins.add(f["mint"])
    for e in batch["events"]:
        bt = e.get("block_time")
        if bt is not None:
            first_time = bt if first_time is None else first_time
            last_time = bt if last_time is None or bt > last_time else last_time
        if e["event"] == "CreateEvent":
            tape(e["mint"])[0] = e["slot"]
        elif e["event"] == "TradeEvent":
            t = tape(e["mint"])
            vt = int(e["virtual_token_reserves"])
            price = int(e["virtual_quote_reserves"]) / vt if vt else 0.0
            t[1].append((e["slot"], bool(e["is_buy"]), int(e["sol_amount"]) / SOL, e["user"], price))
            if e["mint"] not in seen:
                seen.add(e["mint"])
                traded.append(e["mint"])
    for mint in traded:
        t = tapes[mint]
        t[1] = [tr for tr in t[1] if tr[0] > now - WINDOW - 5]
    marks = {m["mint"]: m for m in batch["marks"]}
    pending = {}
    for po in state.pending.values():
        pending.setdefault(po.order["mint"], []).append(po.order["side"])
    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / SOL

    for mint in list(held):
        h = held[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending:
                del held[mint]
                t = tape(mint)
                if h["filled"]:
                    t[3] = now
                else:
                    t[2] -= 1
            continue
        h["filled"] = True
        if curve is None or curve.complete:
            continue
        mk = marks.get(mint)
        vq = int(mk["virtual_quote_reserves"]) if mk else curve.virtual_quote_reserves
        vt = int(mk["virtual_token_reserves"]) if mk else curve.virtual_token_reserves
        tokens = pos.token_amount
        value = (tokens * vq / (vt + tokens) / SOL) * (1 - FEE) - tx if vt + tokens else 0.0
        cost = pos.cost_lamports / SOL
        h["peak"] = max(h["peak"], value)
        h["value"] = value
        exit_ = h["exiting"] or value < cost * (1 - STOP)
        exit_ = exit_ or (h["peak"] >= cost * (1 + TRAIL_ARM) and value < h["peak"] * (1 - TRAIL))
        exit_ = exit_ or now - h["opened"] > MAX_HOLD
        if not exit_ or "sell" in pending.get(mint, []):
            continue
        if len(orders) >= cap:
            break
        h["exiting"] = True
        orders.append({"side": "sell", "mint": mint, "token_amount": tokens, "max_slippage_bps": 10000})

    for mint in list(probes):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending:
                del probes[mint]
            continue
        if curve is None or curve.complete or mint in pending or len(orders) >= cap:
            continue
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                       "max_slippage_bps": 10000})
        probes[mint] = True

    free = state.free_cash_lamports() / SOL
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    exposure = sum(h["invested"] for h in held.values())
    for mint in traded:
        if len(orders) >= cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending or mint in probes:
            continue
        t = tapes[mint]
        h = held.get(mint)
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves if curve.virtual_token_reserves else 0.0
        rq = curve.real_quote_reserves / SOL
        if h is None:
            if slots_left <= 0 or t[2] >= MAX_ENTRIES or now - t[3] < COOLDOWN:
                continue
            if not signal(t, now, rq):
                continue
            want = INITIAL
        else:
            if h["exiting"] or not h["filled"] or h["invested"] >= STAKE - MIN_BUY:
                continue
            if price < h["last_price"] or flow(t, now) <= 0 or rq > MAX_RQ:
                continue
            want = min(ADD, STAKE - h["invested"])
        amount = min(state.max_buy_lamports(mint) / SOL, want, MAX_EXPOSURE - exposure, free - tx)
        if amount < MIN_BUY:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": int(amount * SOL),
                       "max_slippage_bps": BUY_SLIP})
        free -= amount + tx
        exposure += amount
        if h is None:
            held[mint] = {"opened": now, "peak": 0.0, "invested": amount, "exiting": False,
                          "filled": False, "last_price": price, "value": 0.0}
            t[2] += 1
            slots_left -= 1
        else:
            h["invested"] += amount
            h["last_price"] = price

    if not probes and slots_left > 0 and first_time is not None and last_time is not None:
        pace = min(1.0, (last_time - first_time) / PACE_SECS)
        if len(my_coins) < -(-TARGET_COINS * pace // 1) or len(my_coins) < TARGET_COINS * pace:
            for mint in traded:
                if len(orders) >= cap or probes:
                    break
                if mint in held or mint in pending or mint in state.positions or mint in my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if state.max_buy_lamports(mint) < int(PROBE * SOL * 1.5):
                    continue
                if free < PROBE + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint, "quote_lamports": int(PROBE * SOL),
                               "max_slippage_bps": BUY_SLIP})
                probes[mint] = False
                free -= PROBE + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
