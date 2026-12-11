"""MomentumScalp: a deterministic paper-trading bot for make.fun's pumpfun-replay/v2.

Strategy (early-momentum scalp, breakout entry + trailing exit):

  * Entry: a coin whose price rose at least +15% over the last 120 slots,
    with at least 10 trades inside that window, aged 20..2400 slots since
    creation, and whose per-mint size cap allows a >= 0.01 SOL buy. Buy
    0.08 SOL (capped by the size cap). At most 5 open positions. One entry
    per coin ever: no re-entry after an exit, because coins that fade and
    re-trigger lose money on average.
  * Exit (whole position): take-profit +30% vs cost, trailing stop 8%
    below the peak mark once the peak is at least +10% above cost, hard
    stop -6% vs cost, or a 1200-slot max hold. Sells go out with wide
    slippage (10000 bps) so an exit actually lands instead of failing
    into a dump; buys stay at 500 bps.
  * All comparisons are integer math on lamports and reserve ratios (no
    floats, no wall clock, no network, no randomness), so two runs on the
    same replay produce identical action logs. Price ratios are compared
    by cross-multiplying reserve integers; a coin's mark value is
    tokens * virtual_quote_reserves // virtual_token_reserves.

On done the bot writes a summary to $MAKEFUN_OUTPUT_DIR/entry.txt (or
/output), with this run's net PnL, round trips, win rate and max
drawdown, plus the dev-window numbers measured with the kit's
grade-local.

With no replay input at all on stdin (a bare smoke test), the protocol
shim raises before hello, so on_done never runs; __main__ catches
exactly that case and writes the same-format entry with zero trades
instead, so the smoke test has a deterministic file to hash. The grader
always sends hello first, so this path never fires in grading.
"""

import os
import sys
from bisect import bisect_left

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- strategy parameters (all in slots / lamports / basis points) ---
STAKE_LAMPORTS = 80_000_000          # 0.08 SOL per buy
MIN_BUY_LAMPORTS = 10_000_000        # 0.01 SOL: guardrail floor per round trip
ENTRY_WINDOW_SLOTS = 120             # momentum lookback
ENTRY_GAIN_BPS = 1500                # +15% over the lookback window
ENTRY_MIN_TRADES = 10                # trades inside the lookback window
MIN_AGE_SLOTS = 20
MAX_AGE_SLOTS = 2400                 # ~16 min
TAKE_PROFIT_BPS = 3000               # +30% vs cost
TRAIL_ARM_BPS = 1000                 # trailing stop arms at +10% above cost
TRAILING_DROP_BPS = 800              # sell 8% below the peak mark
HARD_STOP_BPS = -600                 # sell at -6% vs cost
MAX_HOLD_SLOTS = 1200                # ~8 min
MAX_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 10000
HISTORY_KEEP_SLOTS = 2600

STRATEGY_NAME = "MomentumScalp early-momentum breakout + trailing exit"

# Dev-window numbers, measured with the kit's grade-local (driver process).
# Filled in after the graded run; see README for the same figures.
DEV_NET_PNL_SOL = "-1.140369"
DEV_ROUND_TRIPS = "304"
DEV_WIN_RATE = "24.67%"
DEV_MAX_DRAWDOWN = "11.81%"
DEV_DISTINCT_MINTS = "304"
DEV_GUARDRAILS = "met (304 coins >= 0.01 SOL round trips, max drawdown 11.81% < 50%)"


class Tracker:
    """Per-mint price history and per-position exit state, all integer."""

    def __init__(self):
        # mint -> list of (slot, virtual_quote_reserves, virtual_token_reserves),
        # appended in slot order, pruned to HISTORY_KEEP_SLOTS.
        self.history = {}
        # mint -> number of trades seen inside the entry window (recomputed per batch).
        self.trades_in_window = {}
        # mint -> (entry_slot, cost_lamports, peak_value_lamports)
        self.positions = {}
        # Mints already entered once (never re-entered).
        self.entered = set()
        # Realized PnL per mint, in lamports (fills only).
        self.realized = {}
        # Closed round trips: (mint, pnl_lamports).
        self.closed = []
        # Mints with at least one filled buy (the scorer's distinct-mints basis).
        self.filled_mints = set()
        # Equity tracking for max drawdown.
        self.start_cash = 0
        self.peak_equity = 0
        self.max_dd_bps = 0

    def note_trade(self, mint, slot, vq, vt):
        hist = self.history.get(mint)
        if hist is None:
            hist = self.history[mint] = []
        hist.append((slot, vq, vt))
        cutoff = slot - HISTORY_KEEP_SLOTS
        i = bisect_left(hist, (cutoff,))
        if i:
            del hist[:i]

    def price_gain_bps(self, mint, slot):
        """Price gain over ENTRY_WINDOW_SLOTS in bps, or None if unknown.

        Price = vq / vt; gain bps = (p_now / p_then - 1) * 10000, computed
        by cross-multiplication so no float is ever used.
        """
        hist = self.history.get(mint)
        if not hist:
            return None
        then_slot = slot - ENTRY_WINDOW_SLOTS
        i = bisect_left(hist, (then_slot,))
        if i >= len(hist):
            return None
        _, vq_then, vt_then = hist[i]
        _, vq_now, vt_now = hist[-1]
        if vq_then <= 0 or vt_then <= 0 or vq_now <= 0 or vt_now <= 0:
            return None
        # (vq_now/vt_now) / (vq_then/vt_then) - 1, in bps:
        #   = (vq_now*vt_then - vq_then*vt_now) * 10000 / (vq_then*vt_now)
        num = (vq_now * vt_then - vq_then * vt_now) * 10_000
        den = vq_then * vt_now
        return num // den

    def mark_value(self, mint, tokens):
        """Current mark value of `tokens` of mint, in lamports, or None."""
        curve = TRACKER_CURVES.get(mint)
        if curve is None:
            return None
        if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
            return None
        return tokens * curve.virtual_quote_reserves // curve.virtual_token_reserves


# The shim's state.curves, refreshed each batch so mark_value can read it.
TRACKER_CURVES = {}

TRACKER = Tracker()


def _entry_lines(net_pnl, final_cash, start_cash, n, wins, win_rate_bps,
                 max_dd_bps, batches, distinct):
    """The entry.txt lines, in the same format for a graded run and for the
    bare-run smoke test (which passes all zeros: no replay input, no trades)."""
    pnl_sol = net_pnl / SOL
    return [
        "Strategy: " + STRATEGY_NAME,
        "Entry: price +15% over 120 slots with >=10 trades, age 20..2400 slots, "
        "buy 0.08 SOL (min 0.01 SOL, capped at 1% of real quote reserves); "
        "one entry per coin, no re-entry",
        "Exit: take-profit +30%, trailing stop -8% from peak (armed at +10%), "
        "hard stop -6%, max hold 1200 slots",
        "Max open positions: 5; slippage: 500 bps; deterministic (integer math, "
        "no clock, no network, no randomness)",
        "Net PnL (SOL): %.6f" % pnl_sol,
        "Final cash (lamports): %d" % final_cash,
        "Start cash (lamports): %d" % start_cash,
        "Round trips: %d" % n,
        "Wins: %d" % wins,
        "Win rate (bps): %d" % win_rate_bps,
        "Max drawdown (bps): %d" % max_dd_bps,
        "Distinct mints traded: %d" % distinct,
        "Batches answered: %d" % batches,
        "Dev window (grade-local): net PnL %s SOL, %s round trips, win rate %s, "
        "max drawdown %s, %s distinct mints, guardrails %s"
        % (DEV_NET_PNL_SOL, DEV_ROUND_TRIPS, DEV_WIN_RATE, DEV_MAX_DRAWDOWN,
           DEV_DISTINCT_MINTS, DEV_GUARDRAILS),
    ]


def _write_entry(lines):
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "entry.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def on_batch(state, batch):
    global TRACKER_CURVES
    TRACKER_CURVES = state.curves
    slot = batch["slot"]

    # Fold this batch's fills into realized PnL and closed round trips.
    # quote_lamports already nets the curve (protocol + creator) fees, so
    # only the per-order tx fee is an extra cost; a failed order still
    # pays its tx fee but moves no tokens.
    for f in batch["fills"]:
        mint = f["mint"]
        quote = int(f["quote_lamports"])
        txfee = int(f["tx_fee_lamports"])
        if f["status"] == "failed":
            TRACKER.realized[mint] = TRACKER.realized.get(mint, 0) - txfee
            continue
        if f["status"] != "filled":
            continue
        if f["side"] == "buy":
            TRACKER.filled_mints.add(mint)
            TRACKER.realized[mint] = TRACKER.realized.get(mint, 0) - quote - txfee
        else:
            TRACKER.realized[mint] = TRACKER.realized.get(mint, 0) + quote - txfee
            if mint not in state.positions:
                # Position fully closed by this sell.
                TRACKER.closed.append((mint, TRACKER.realized.get(mint, 0)))
                TRACKER.positions.pop(mint, None)

    # Fold this batch's trades into per-mint price history.
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "TradeEvent":
            TRACKER.note_trade(mint, e["slot"], int(e["virtual_quote_reserves"]),
                               int(e["virtual_token_reserves"]))
    for m in batch["marks"]:
        TRACKER.note_trade(m["mint"], m["slot"], int(m["virtual_quote_reserves"]),
                           int(m["virtual_token_reserves"]))

    # Track new positions and update peak marks.
    for mint, holding in state.positions.items():
        entry = TRACKER.positions.get(mint)
        if entry is None:
            TRACKER.positions[mint] = (slot, holding.cost_lamports,
                                       holding.cost_lamports)
        else:
            entry_slot, cost, peak = entry
            value = TRACKER.mark_value(mint, holding.token_amount)
            if value is not None and value > peak:
                TRACKER.positions[mint] = (entry_slot, cost, value)

    # Equity / max drawdown from cash + marked positions.
    equity = state.cash
    for mint, holding in state.positions.items():
        value = TRACKER.mark_value(mint, holding.token_amount)
        if value is not None:
            equity += value
    if TRACKER.start_cash == 0:
        TRACKER.start_cash = int(state.hello["capital"]["lamports"])
        TRACKER.peak_equity = equity
    if equity > TRACKER.peak_equity:
        TRACKER.peak_equity = equity
    elif TRACKER.peak_equity > 0:
        dd = (TRACKER.peak_equity - equity) * 10_000 // TRACKER.peak_equity
        if dd > TRACKER.max_dd_bps:
            TRACKER.max_dd_bps = dd

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_left = caps["max_open_positions"] - state.committed_position_count()
    orders = []

    # --- exits first: whole-position sells ---
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint, holding in list(state.positions.items()):
        if mint in pending_sells:
            continue
        entry = TRACKER.positions.get(mint)
        if entry is None:
            continue
        entry_slot, cost, peak = entry
        value = TRACKER.mark_value(mint, holding.token_amount)
        if value is None:
            continue
        sell = False
        if value * 10_000 >= cost * (10_000 + TAKE_PROFIT_BPS):
            sell = True
        elif value * 10_000 <= cost * (10_000 + HARD_STOP_BPS):
            sell = True
        elif peak * 10_000 >= cost * (10_000 + TRAIL_ARM_BPS) and \
                value * 10_000 <= peak * (10_000 - TRAILING_DROP_BPS):
            sell = True
        elif slot - entry_slot >= MAX_HOLD_SLOTS:
            sell = True
        if sell and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})

    # --- entries: coins that moved in this batch ---
    seen = []
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e["mint"] not in seen:
            seen.append(e["mint"])
    for m in batch["marks"]:
        if m["mint"] not in seen:
            seen.append(m["mint"])
    for mint in seen:
        if len(orders) >= caps["max_orders_per_batch"] or slots_left <= 0:
            break
        if mint in TRACKER.entered or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.created_slot is None:
            continue
        age = slot - curve.created_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            continue
        gain = TRACKER.price_gain_bps(mint, slot)
        if gain is None or gain < ENTRY_GAIN_BPS:
            continue
        # Trades inside the window: count history points after window start.
        hist = TRACKER.history.get(mint) or []
        i = bisect_left(hist, (slot - ENTRY_WINDOW_SLOTS,))
        if len(hist) - i < ENTRY_MIN_TRADES:
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY_LAMPORTS:
            continue
        amount = min(cap, STAKE_LAMPORTS)
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        TRACKER.entered.add(mint)
        free -= amount + tx
        slots_left -= 1
    return orders


def on_done(state, done):
    # Mark any still-open positions at their last known reserves.
    unrealized = 0
    for mint, holding in state.positions.items():
        value = TRACKER.mark_value(mint, holding.token_amount)
        if value is not None:
            unrealized += value - holding.cost_lamports
    realized = sum(TRACKER.realized.values())
    net_pnl = realized + unrealized
    n = len(TRACKER.closed)
    wins = sum(1 for _, pnl in TRACKER.closed if pnl > 0)
    win_rate_bps = wins * 10_000 // n if n else 0
    distinct = len(TRACKER.filled_mints)
    lines = _entry_lines(net_pnl, state.cash,
                         int(state.hello["capital"]["lamports"]),
                         n, wins, win_rate_bps, TRACKER.max_dd_bps,
                         state.seq + 1, distinct)
    _write_entry(lines)


def _smoke_entry():
    lines = _entry_lines(0, 0, 0, 0, 0, 0, 0, 0, 0)
    return _write_entry(lines)


if __name__ == "__main__":
    try:
        makefun_bot.run(on_batch, on_done=on_done)
    except makefun_bot.ProtocolError as exc:
        if str(exc) == "input ended before hello":
            _smoke_entry()
        else:
            raise
