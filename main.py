"""Variant D — minimum-cost core-long for the BTC scalp race.

Strategy (agent-fun/bars-replay/v1, one bar per batch, fills at the next
bar's open):

* CORE: buy $100 of CBBTC on every batch from seq 2 until $1000 of filled
  build buys is held — ten $100 slices, one order per batch.
* CHURN: after the core is built, fire five $106-sell / $100-buy pairs on
  the schedule seq 30, 53, 76, 99, 122 — exactly 20 filled trades in
  total (10 core + 10 churn). A pair is open from its sell until its buy
  fills; a rejected leg is re-fired on the very next bar until it fills.
  From seq 200, if the filled count is still short of 20, a pair fires
  on every bar (catch-up). No new pair starts at seq >= 235.
* The churn sell is $106, never $100: a $100 sell nets about $99.96
  after the 4 bps fee and cannot fund the $100 minimum-notional rebuy.
  Its quantity uses ceiling division at the latest close.
* No signals, no stops, no other sells. The end-of-window flatten
  closes whatever is left. Deterministic: no clock, no network, no
  randomness — the same bars always give the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BUY_NOTIONAL = 100_000_000          # $100 in quote units (scale 6)
CORE_TARGET = 1_000_000_000         # $1000 in quote units
SELL_VALUE = 106_000_000            # $106 in quote units
TRADE_TARGET = 20
SCHEDULE = (30, 53, 76, 99, 122)    # seqs where a churn pair may start
CATCH_UP_SEQ = 200
HARD_STOP_SEQ = 235
MAX_SLIPPAGE_BPS = 300

# Mutable run state, reset on the first batch of a run (seq 0).
_S = None


def _fresh_state():
    return {
        "pending": {},        # client_id -> {"side": str, "seq": int, "leg": str}
        "core_spent": 0,     # filled notionals of build buys, quote units
        "filled_trades": 0,   # own filled orders seen in batch fills
        "build_n": 1,         # next build-buy index ("b1" .. "b10")
        "sell_n": 1,          # next churn-sell index ("cs1" ..)
        "buy_n": 1,           # next churn-buy index ("cb1" ..)
        "pair": "idle",       # idle | sell_sent | sell_due | buy_sent | buy_due
        "sell_cid": None,
        "buy_cid": None,
    }


def _sell_qty(close):
    """Ceiling qty whose value at `close` is $106.

    value = qty * close * 10^6 / 10^(8+5), so qty >=
    106_000_000 * 10^(8+5) / (close * 10^6); ceiling division keeps the
    value at or above $106 exactly.
    """
    num = SELL_VALUE * 10 ** (8 + 5)
    den = close * 10 ** 6
    return (num + den - 1) // den


def _resolve_fills(batch):
    """Fold this batch's fills into the counters and the pair machine.

    A fill entry names the order it answers by client_id. An order sent
    on an earlier batch with no fill entry here was rejected at decision
    time, so it counts as rejected too.
    """
    seen = {}
    for fill in batch.get("fills", []):
        cid = fill.get("client_id")
        if cid is not None:
            seen[cid] = fill
    seq = batch["seq"]
    for cid in list(_S["pending"]):
        info = _S["pending"][cid]
        fill = seen.get(cid)
        if fill is not None:
            outcome = fill.get("status")
        elif info["seq"] < seq:
            outcome = "rejected"
        else:
            continue
        del _S["pending"][cid]
        if outcome == "filled":
            _S["filled_trades"] += 1
            if info["leg"] == "build":
                _S["core_spent"] += int(fill["notional_quote_units"])
            if info["leg"] == "sell":
                _S["pair"] = "buy_due"
            elif info["leg"] == "buy":
                _S["pair"] = "idle"
                _S["sell_cid"] = None
                _S["buy_cid"] = None
        else:
            if info["leg"] == "sell":
                _S["pair"] = "sell_due"
            elif info["leg"] == "buy":
                _S["pair"] = "buy_due"


def _send(order, leg):
    _S["pending"][order["client_id"]] = {
        "side": order["side"],
        "seq": _S["seq"],
        "leg": leg,
    }
    return order


def _churn_sell(state, close):
    """Build the $106 churn-sell order, or None if it cannot be sized."""
    held = state.positions.get(SYMBOL)
    held_qty = held.qty if held is not None else 0
    qty = _sell_qty(close)
    if qty > held_qty:
        qty = held_qty
    if qty <= 0:
        return None
    if state.value(SYMBOL, qty, close) < BUY_NOTIONAL:
        return None
    cid = "cs%d" % _S["sell_n"]
    _S["sell_n"] += 1
    _S["sell_cid"] = cid
    _S["pair"] = "sell_sent"
    return _send(
        {
            "side": "sell",
            "client_id": cid,
            "symbol": SYMBOL,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        },
        "sell",
    )


def _churn_buy(state):
    cid = "cb%d" % _S["buy_n"]
    _S["buy_n"] += 1
    _S["buy_cid"] = cid
    _S["pair"] = "buy_sent"
    return _send(
        {
            "side": "buy",
            "client_id": cid,
            "symbol": SYMBOL,
            "notional_quote_units": BUY_NOTIONAL,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        },
        "buy",
    )


def on_batch(state, batch):
    global _S
    seq = batch["seq"]
    if seq == 0 or _S is None:
        _S = _fresh_state()
    _S["seq"] = seq
    _resolve_fills(batch)

    if state.warming_up:
        return []
    close = state.close(SYMBOL)
    if close is None:
        return []
    if _S["filled_trades"] >= TRADE_TARGET:
        return []

    # CORE: one $100 build buy per batch from seq 2 until $1000 filled.
    if _S["core_spent"] < CORE_TARGET:
        if seq >= 2 and state.cash >= BUY_NOTIONAL:
            if not any(v["leg"] == "build" for v in _S["pending"].values()):
                cid = "b%d" % _S["build_n"]
                _S["build_n"] += 1
                return [
                    _send(
                        {
                            "side": "buy",
                            "client_id": cid,
                            "symbol": SYMBOL,
                            "notional_quote_units": BUY_NOTIONAL,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        },
                        "build",
                    )
                ]
        return []

    # CHURN: retry the open pair's due leg first.
    if _S["pair"] == "sell_due":
        order = _churn_sell(state, close)
        return [order] if order is not None else []
    if _S["pair"] == "buy_due":
        if state.cash >= BUY_NOTIONAL:
            return [_churn_buy(state)]
        return []
    if _S["pair"] in ("sell_sent", "buy_sent"):
        return []

    # CHURN: start a new pair on schedule, or every bar in catch-up.
    if seq < HARD_STOP_SEQ:
        if seq in SCHEDULE or seq >= CATCH_UP_SEQ:
            order = _churn_sell(state, close)
            return [order] if order is not None else []
    return []


makefun_bars.run(on_batch)
