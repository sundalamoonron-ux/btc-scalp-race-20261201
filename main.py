"""BTC scalp race bot for make.fun btc-race-4h-20261201-1000, version 3.

A long-only 1-minute-bar bot on cbBTC/USDC, speaking agent-fun/bars-replay/v1
through the vendored SDK shim.

STRATEGY (sliced drift capture with a churn keeper)
  * Buy 10 slices of $100, one per bar, over the first 10 bars, then hold.
  * Sell one slice per bar over the last 15 bars, to flat.
  * That is exactly 20 trades in every window, the guardrail minimum, at the
    lowest cost the rules allow: $100 slices keep price impact near 1 bp, so
    a full round trip costs about 12-13 bps instead of the ~26 bps a $1,000
    order pays. Nothing else is traded mid-window.

WHY THIS, AND NOT THE OLD BOT (v2, #4331/4385 on 29 Nov)
  v2 chased momentum: it waited for a blended 10/30-bar momentum score above
  +45 bps, then scaled in $100 at a time and rode the move. It backtested
  +$17.09 on its 24-hour dev window, then lost -$20.65 on the 4-hour race
  window. Replaying v2 offline on the three published dev windows and the
  published 29 Nov race window shows why: its whole dev profit came from
  ONE 4-hour block per window (up to +$12.25) while the other five blocks
  averaged about -$1.50 each. A 24-hour window almost always contains one
  big trend; a random 4-hour window usually does not. Momentum timing does
  not transfer from 24h to 4h here.
  * 1-minute noise is far below costs: the dev windows' 1-minute returns
    have sd 5.7-7.5 bps and mean |return| 2.4-4.8 bps, while a round trip
    costs ~12 bps even at $100 size. Mean-reversion scalping (dip ladder,
    Bollinger, RSI) was tested on 19 four-hour blocks across three dev
    windows plus the old race window: every variant lost money on nearly
    every block. There is no tradeable 1-minute edge; the only money in a
    4-hour window is the window's own drift (block drifts run -168 to
    +222 bps, sd ~105 bps).
  * The 29 Nov race leaderboard proves the same point from the other side:
    1st place made only +$6.45, 10th +$3.04, 50th -$0.84, and only 30 of
    4,385 racers finished above $0. The field bleeds fees; the winners are
    the bots that stayed invested cheaply through the drift, not the ones
    that traded the most.
  * Early-momentum filters were tested too and rejected: the first 30-60
    bars' drift does not predict the rest of the window (conditional
    30-minute returns after +/-30 bps moves flip sign between windows), so
    filtering only forfeits up-windows.
  * So v3 takes the drift, cheaply and unconditionally: full size from bar
    10, no mid-window exits, no signal gating. Across the same 19 blocks
    it averages +$0.17 with P(PnL > $3) = 6/19 and P(PnL > -$0.84) = 10/19
    (the 29 Nov top-10 and top-50 cutoffs), against v2's -$1.43 mean and
    9/19 blocks under the 20-trade floor. On the full dev windows it makes
    +$29.50 (Dec 1), +$8.77 (29 Nov) and +$1.40 (30 Nov): the dev gate
    (net PnL > 0) passes on this event's window with a wide margin.

  * HONEST CAVEAT: this is still mostly a bet on the race window's drift.
    If the 4 hours drift down ~100 bps, v3 loses ~$10 and ranks near the
    bottom, like almost every other bot. Nothing in the data supports a
    better claim: no tested rule beat drift capture on both P(top 10) and
    P(top 50) across all 19 blocks, and any rule tuned to one window
    reversed on the next. v3 maximises expected prize value under that
    uncertainty instead of pretending to predict the window.

  * CHURN KEEPER: if a buy is ever rejected (a gap bar, a slippage cap)
    the 20-trade floor could break, so from bar 40 on, while
    buys + sells + sells-possible < 20, the bot cycles one slice (sell it,
    rebuy it next bar) until the floor is safe. It also fires inside the
    unwind: a position that fell 20% is worth ~$800, which allows only 8
    sells of >= $100, so without cycling 10 buys + 8 sells = 18 trades
    would miss the guardrail. Normally it never fires: 10 buys + 10
    unwind sells = 20 exactly.

Everything is deterministic: no wall clock, no network, no environment,
no unseeded randomness. Decisions use plain floats; orders use integer
micro-USDC. Given the same bars the bot answers with the same orders,
byte for byte.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- tuned parameters (see the tuning notes in the docstring) -----------
PARAMS = {
    "slice_usd": 100.0,    # buy size per bar (USDC, the minimum notional)
    "slices": 10,          # slices to full $1,000 exposure
    "entry_bars": 10,      # buy one slice per bar over the first N bars
    "entry_retry_bar": 30,  # keep retrying missed entry buys until this bar
    "sell_slice_usd": 105.0,  # sell size per bar (USDC, rounded up in qty)
    "unwind_bars": 15,     # sell one slice per bar over the last N bars
    "keeper_from_bar": 40,  # churn keeper may cycle slices from this bar on
    "max_slippage_bps": 500,
}

MIN_NOTIONAL = 100_000_000  # quote units ($100), from the hello caps

# First close of the race window is 2026-12-02T10:16:00Z; the dev window
# ends 2026-12-01T10:00:00Z. Anything closing after the dev window's end
# is the 240-bar race; earlier is the 1,440-bar dev window.
DEV_END_MS = 1796119200000
DEV_BARS = 1440
RACE_BARS = 240


class DriftBot:
    """One bot instance: sliced drift capture with a churn keeper."""

    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.bars_seen = 0       # scored bars seen (warm-up excluded)
        self.total_bars = DEV_BARS
        self.warmup_bars = 0
        self.buys = 0            # buy orders decided
        self.sells = 0           # sell orders decided
        self.rebuy_pending = False

    def on_hello(self, state):
        first_close = state.hello.get("first_close_ms", 0)
        self.total_bars = RACE_BARS if first_close >= DEV_END_MS else DEV_BARS
        self.warmup_bars = state.warmup_bars

    def _sell_qty(self, price, qty_held):
        """One sell slice in base units, rounded UP to ~$105 of BTC.

        Rounding up matters: a floored quantity can value a hair under
        $100, which the harness reads as a below-minimum sell and the bot
        would answer by dumping the whole position instead.
        """
        qty = math.ceil(self.p["sell_slice_usd"] / price * 1e8)
        return min(qty, qty_held)

    def _slices_held(self, qty, price):
        if qty <= 0 or price <= 0:
            return 0
        return int(round(qty * price / 1e8 / self.p["slice_usd"]))

    def _sells_possible(self, qty, price):
        """How many sells of >= $100 the position still allows (the last one
        may empty a stub under $100). A position worth $800 allows 8 sells,
        not 10: with 10 buys decided that is only 18 filled trades, under
        the 20-trade guardrail, so the keeper must cycle slices to make up
        the difference."""
        if qty <= 0 or price <= 0:
            return 0
        value = qty * price / 1e8
        return int(math.ceil(value / 100.0 - 1e-9))

    def _cycle_slice(self, qty, price):
        """Sell one slice now; the rebuy follows on the next bar."""
        sell_qty = self._sell_qty(price, qty)
        if sell_qty * price / 1e8 < 100:
            return []
        self.sells += 1
        self.rebuy_pending = True
        return [{"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                 "max_slippage_bps": self.p["max_slippage_bps"]}]

    def on_batch(self, state, batch):
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        if not bars:
            return []
        close = state.close(SYMBOL)
        if close is None:
            return []
        if state.warming_up:
            return []
        price = close / 1e5  # USD per cbBTC (scale is consistent for qty/marking)
        k = self.bars_seen
        self.bars_seen += 1
        p = self.p

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding is not None else 0
        cash = state.cash / 1e6
        slices_held = self._slices_held(qty, price)
        possible = self._sells_possible(qty, price)
        bars_left = self.total_bars - 1 - k
        if bars_left < 0:
            bars_left = 0
        if bars_left == 0:
            # Last batch: an order decided now is rejected (after_end), and
            # the harness flattens any position at the last close anyway.
            return []

        # --- churn keeper: rebuy the slice sold last bar -----------------
        if self.rebuy_pending:
            self.rebuy_pending = False
            if cash >= p["slice_usd"] and slices_held < p["slices"]:
                self.buys += 1
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": int(p["slice_usd"] * 1e6),
                         "max_slippage_bps": p["max_slippage_bps"]}]
            return []

        # --- unwind over the last unwind_bars bars -----------------------
        # One slice per bar to flat, but if the position shrank so far
        # that the remaining sells cannot reach 20 trades, cycle a slice
        # (sell + rebuy) instead while at least 3 bars are left.
        if bars_left < p["unwind_bars"]:
            if qty <= 0:
                return []
            if (self.buys + self.sells + possible < 20 and bars_left >= 3
                    and qty * price / 1e8 >= 200):
                return self._cycle_slice(qty, price)
            if bars_left <= 1 or possible <= 1:
                # Last sellable bar, or only a stub left: empty the position.
                self.sells += 1
                return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                         "max_slippage_bps": p["max_slippage_bps"]}]
            sell_qty = self._sell_qty(price, qty)
            if sell_qty * price / 1e8 < 100:
                self.sells += 1
                return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                         "max_slippage_bps": p["max_slippage_bps"]}]
            self.sells += 1
            return [{"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                     "max_slippage_bps": p["max_slippage_bps"]}]

        # --- entry: one $100 slice per bar over the first entry_bars -----
        if self.buys < p["slices"] and k < p["entry_retry_bar"]:
            if cash >= p["slice_usd"]:
                self.buys += 1
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": int(p["slice_usd"] * 1e6),
                         "max_slippage_bps": p["max_slippage_bps"]}]
            return []

        # --- churn keeper: keep the 20-trade floor safe ------------------
        # Fires only if some entry buy was rejected, or the position
        # shrank: cycle one slice (sell now, rebuy next bar) until
        # buys + sells + sells-possible >= 20.
        if (k >= p["keeper_from_bar"] and slices_held >= 2
                and self.buys + self.sells + possible < 20):
            return self._cycle_slice(qty, price)

        return []


_BOT = DriftBot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


def on_hello(state):
    _BOT.on_hello(state)


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
