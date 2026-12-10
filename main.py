"""Mean-reversion paper-trading bot for the pump.fun 6h replay (variant B).

Hello! This bot fades over-extended moves on pump.fun bonding curves: it buys
a sharp dip only once buyers start stepping back in, then exits fast on a
partial rebound, a tight stop, or a time limit. It never shorts, never uses
leverage, never touches the network, and every decision is a pure function of
the batches the harness sends, so two runs produce byte-identical action logs.

How the batch / orders / slot mechanics shape the design: the harness hands us
one batch per slot and we answer each batch with a batch of orders (at most 16,
and buys on one mint share one per-batch size cap). Every order carries a
2-slot latency: an order decided on the batch at slot S only fills at S+2, so
the price we decide on is always two slots stale. That is why entries demand a
bounce confirmation (the dip must already be turning, with the last trade a buy
and non-negative net flow) instead of catching a falling knife, and why exits
are judged on the liquidation value from the latest marks rather than on the
stale entry price.

Entry (one entry per coin per cycle, no averaging down):
  * price 15-35% below its high over the last ~1800 slots, the drop from
    high to low within ~300 slots (a panic dump, not a slow bleed);
  * at least 2 SOL of real reserves (so the per-batch buy cap still allows a
    round trip of >= 0.01 SOL);
  * bounce: latest price >= 27% above the low of the last 12 trades (a weak
    4% bounce was noise on the dev window — it lost on nearly every trade;
    only a strong bounce predicts continuation), last trade a buy, net SOL
    flow over the last 8 trades >= 0;
  * at most 2 new entries per batch, at most 5 open positions.

Exit:
  * bank half the position at +12% (liquidation value vs cost), sell the rest
    at +22% take-profit, -10% stop-loss, or a 150-slot max hold; a trailing
    exit sells the rest if a spiked position gives back 8 points of gain.
A 600-slot cooldown follows every exit on that coin.

Results are written to /output first (summary.json); any copy to the repo root
is wrapped in try/except so a read-only grader sandbox still exits 0.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- tunable parameters (chosen for robustness, not a single dev-window peak) ---
HIGH_WINDOW_SLOTS = 1800      # lookback for the recent high
HIGH_FRESH_SLOTS = 1200       # the recent high must have occurred within this many slots (a dip from a stale high is just a low price, not a dip)
FAST_DIP_SLOTS = 300          # the high-to-low drop must happen within this many slots (a panic dump reverts; a slow bleed does not)
DIP_MIN = 0.15                # enter when >= 15% below the recent high
DIP_MAX = 0.35                # ... and no more than 35% below it (deeper dips keep falling)
MIN_REAL_SOL = 2 * SOL        # curve must hold this much real SOL at entry
MIN_NET_FLOW = 0              # net SOL flow over FLOW_TRADES trades must be >= this (lamports)
BOUNCE_MIN = 0.27             # price must be >= 27% above the low of the last 12 trades: a weak 4% bounce was noise (EV -3% on the dev window); only a strong bounce — aggressive buying already underway — predicts continuation. Sweep v5: 0.27 was the best of 0.20/0.25/0.27 (sim +0.036 SOL at hold 150, vs -0.087 at 0.20/300).
FLOW_TRADES = 8               # net-flow window (trades)
LOW_TRADES = 12               # bounce low window (trades)
MIN_TICKS = 20                # trades observed before a coin is eligible (thin tapes give noisy highs)
STAKE = 120_000_000           # 0.12 SOL per entry (before the per-batch buy cap)
MIN_BUY = 20_000_000          # 0.02 SOL: smallest buy worth sending
TAKE_PROFIT = 0.22            # sell all when the position's liquidation value reaches cost * 1.22 (≈ +25% price, the best EV point for strong-bounce signals)
PARTIAL_TP = 0.12             # bank half the position at +12% (the fat tail pays for the tight stop)
STOP_LOSS = 0.10             # stop when liquidation value falls to cost * 0.90
MAX_HOLD_SLOTS = 150         # exit after holding this many slots regardless (sweep v5: 150 beat 300 — stale holds bleed on the dev window)
COOLDOWN_SLOTS = 600         # after an exit, ignore the coin for this many slots: a coin that just stopped out is usually still dying, and re-entering its next dip is how the bot bled on the dev window (each re-entry lost again); one entry per dip episode
SIGNAL_COOLDOWN_SLOTS = 300  # signal pacing ON: after the entry rule fires on a coin (entered or not), ignore its re-firings for 300 slots — with a 20% bounce threshold the price keeps rising while the rule holds, and entering on a later re-firing means buying the top of the bounce
TRAIL_DROP = 0.08            # trailing exit: once a position's peak gain reaches PARTIAL_TP, sell the rest if its gain falls this far below the peak (bank the spike instead of riding it back to the stop)
MAX_ENTRIES_PER_BATCH = 2
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 3000
FEE_BPS = 125                 # protocol 95 bps + creator 30 bps fallback

# ticks kept per mint (slot, price, is_buy, sol_lamports); pruned by age.
MAX_TICKS = 400


class Book:
    """Per-mint tape and entry state."""

    __slots__ = ("ticks", "entry_price", "entry_high", "entry_slot", "cool_until", "exiting", "partial", "last_signal", "peak_gain")

    def __init__(self):
        self.ticks = []
        self.entry_price = 0.0
        self.entry_high = 0.0
        self.entry_slot = -1
        self.cool_until = -1
        self.exiting = False
        self.partial = False
        self.last_signal = -10**9
        self.peak_gain = 0.0


books = {}


def book_for(mint):
    b = books.get(mint)
    if b is None:
        b = Book()
        books[mint] = b
    return b


def buy_cap(state, mint):
    """Per-batch buy cap with a small margin: the harness checks it against
    reserves shifted by our own earlier flow, which can sit a little below the
    recorded ones the SDK keeps."""
    return state.max_buy_lamports(mint) * 97 // 100


def liquidation_value(curve, tokens):
    """What selling `tokens` would pay, curve fees deducted, against the
    curve's latest recorded reserves (integer math)."""
    if curve is None or tokens <= 0:
        return 0
    vq = curve.virtual_quote_reserves
    vt = curve.virtual_token_reserves
    rq = curve.real_quote_reserves
    if vt + tokens == 0:
        return 0
    q = tokens * vq // (vt + tokens)
    if q > rq:
        q = rq
    return q - (q * FEE_BPS + 9999) // 10000


def on_batch(state, batch):
    slot = batch["slot"]
    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()

    # 1. Fold this batch's trades into the per-mint tapes.
    touched = []
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        b = book_for(mint)
        vt = int(e["virtual_token_reserves"])
        vq = int(e["virtual_quote_reserves"])
        price = (vq / vt) if vt else 0.0
        b.ticks.append((slot, price, bool(e["is_buy"]), int(e["sol_amount"])))
        if len(b.ticks) > MAX_TICKS:
            del b.ticks[: len(b.ticks) - MAX_TICKS]
        if mint not in touched:
            touched.append(mint)

    # 2. Resolve fills: a completed sell (or a buy that never filled) resets
    #    the coin's entry state; a completed sell starts its cooldown.
    for f in batch["fills"]:
        b = books.get(f["mint"])
        if b is None:
            continue
        if f["side"] == "sell":
            b.exiting = False
            if f["mint"] not in state.positions:
                b.entry_price = 0.0
                b.entry_high = 0.0
                b.entry_slot = -1
                b.partial = False
                b.peak_gain = 0.0
                b.cool_until = slot + COOLDOWN_SLOTS
        elif f["status"] != "filled" and f["mint"] not in state.positions:
            still_pending = any(
                p.order["mint"] == f["mint"] for p in state.pending.values()
            )
            if not still_pending:
                b.entry_price = 0.0
                b.entry_high = 0.0
                b.entry_slot = -1
                b.partial = False
                b.peak_gain = 0.0

    pending_mints = {p.order["mint"] for p in state.pending.values()}

    # 3. Exits first, in sorted mint order (deterministic): bank half at the
    #    partial take-profit, sell all at the take-profit, stop, or stale hold.
    for mint in sorted(state.positions):
        if len(orders) >= cap:
            break
        holding = state.positions[mint]
        b = book_for(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete or b.exiting:
            continue
        if mint in pending_mints:
            continue
        value = liquidation_value(curve, holding.token_amount)
        cost = holding.cost_lamports
        gain = (value - cost) / cost if cost > 0 else 0.0
        if gain > b.peak_gain:
            b.peak_gain = gain
        entry_slot = b.entry_slot if b.entry_slot >= 0 else slot
        tp = gain >= TAKE_PROFIT
        sl = gain <= -STOP_LOSS
        stale = slot - entry_slot >= MAX_HOLD_SLOTS
        # Trailing exit: once the position spiked to at least the partial
        # take-profit, sell the rest if it gives back TRAIL_DROP of gain —
        # pump.fun spikes retrace fast, and riding one back to the stop
        # turns a winner into a full loss.
        trail = b.peak_gain >= PARTIAL_TP and gain <= b.peak_gain - TRAIL_DROP
        if tp or sl or stale or trail:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )
            b.exiting = True
            pending_mints.add(mint)
        elif not b.partial and gain >= PARTIAL_TP:
            half = holding.token_amount // 2
            if half > 0:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": half,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    }
                )
                b.partial = True
                pending_mints.add(mint)

    # 4. New entries on coins that traded in this batch, in event order.
    entries = 0
    open_slots = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    for mint in touched:
        if len(orders) >= cap or entries >= MAX_ENTRIES_PER_BATCH:
            break
        if open_slots <= 0:
            break
        if mint in state.positions or mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        b = book_for(mint)
        if slot < b.cool_until:
            continue
        ticks = b.ticks
        if len(ticks) < MIN_TICKS:
            continue
        last_slot, last_price, last_buy, _ = ticks[-1]
        if last_price <= 0 or curve.real_quote_reserves < MIN_REAL_SOL:
            continue
        # Recent high within the window, and fresh: a dip measured from a
        # high set long ago is just a low price, not a dip worth fading.
        hi = 0.0
        hi_slot = -1
        for t_slot, t_price, _, _ in reversed(ticks):
            if slot - t_slot > HIGH_WINDOW_SLOTS:
                break
            if t_price > hi:
                hi = t_price
                hi_slot = t_slot
        if hi <= 0 or hi_slot < 0 or slot - hi_slot > HIGH_FRESH_SLOTS:
            continue
        dip = 1.0 - last_price / hi
        if dip < DIP_MIN or dip > DIP_MAX:
            continue
        # Bounce confirmation: price up from the low of the last LOW_TRADES
        # trades, last trade a buy, net flow over FLOW_TRADES trades >= 0.
        # Fast dip: the high-to-low drop must be a panic dump (<= 300 slots),
        # not a slow bleed — slow bleeds keep bleeding.
        recent = ticks[-LOW_TRADES:]
        low = min(t[1] for t in recent)
        low_slot = min(recent, key=lambda t: t[1])[0]
        if low <= 0 or last_price < low * (1.0 + BOUNCE_MIN):
            continue
        if low_slot - hi_slot > FAST_DIP_SLOTS:
            continue
        if not last_buy:
            continue
        flow = ticks[-FLOW_TRADES:]
        net = 0
        for _, _, is_buy, sol in flow:
            net += sol if is_buy else -sol
        if net < MIN_NET_FLOW:
            continue
        # Signal pacing: the rule fired on this coin; record it even if the
        # buy below is skipped (no slot / no cash), and ignore re-firings
        # within SIGNAL_COOLDOWN_SLOTS — the echo of a dip is a lower low.
        if slot - b.last_signal < SIGNAL_COOLDOWN_SLOTS:
            continue
        b.last_signal = slot
        amount = STAKE
        size_cap = buy_cap(state, mint)
        if amount > size_cap:
            amount = size_cap
        if amount < MIN_BUY:
            continue
        if state.free_cash_lamports() - amount - tx < 0:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        b.entry_price = last_price
        b.entry_high = hi
        b.entry_slot = slot
        b.exiting = False
        b.partial = False
        b.peak_gain = 0.0
        pending_mints.add(mint)
        entries += 1
        open_slots -= 1

    return orders


def on_done(state, done):
    """Write a run summary to /output first; a repo-root copy is best-effort
    only (the grader sandbox may be read-only). Never fail the run here."""
    summary = {
        "final_cash_lamports": state.cash,
        "open_positions": len(state.positions),
        "batches_answered": state.seq + 1,
    }
    try:
        os.makedirs("/output", exist_ok=True)
        with open("/output/summary.json", "w", encoding="utf-8") as fh:
            json.dump(summary, fh, sort_keys=True)
    except Exception:
        pass
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "summary.json"), "w", encoding="utf-8") as fh:
            json.dump(summary, fh, sort_keys=True)
    except Exception:
        pass


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=on_done)
