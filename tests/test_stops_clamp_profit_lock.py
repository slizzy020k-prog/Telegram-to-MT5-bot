"""The stops-level clamp: it may pull a stop CLOSER to the market, never ACROSS the entry.

Live case (Msg 10932, 2026-11-30): a BUY 0.02 @ 3661.20 whose operator stop was
3635.00 (a 26.2-point risk for a 3.3-point target). The price gave back the
excursion and came back through the entry, so every profit-lock candidate (the
BE lock 3662.40, the MFE lock 3662.66 and the interim floor 3663.02) sat ABOVE
the market - where a BUY stop cannot be placed at any price.

The old clamp rewrote that winner to "market - clamp" (3651.53), which the
broker accepts, and the position was closed 4 seconds later for -GBP 14.81
instead of riding the operator's own 3635.00 stop. The clamp was bought to
survive the tick race (a stop pinned at the broker minimum is refused with
10016 the moment the price moves), but converting a PROFIT-targeting stop into a
LOSS-targeting one is a self-inflicted close.

The rule now: the clamp may only pull a candidate while the pulled value stays
on the profitable side of the entry. A profit lock is never dragged through the
entry. When the price has come back through the entry the candidate is left
untouched, the stops-level choke point refuses it (it cannot be placed), the
operator's/original stop stands, and the breakeven is retried once the trade is
back in profit.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

import dynamic_risk
import mt5_executor


def _policy(**overrides):
    base = dict(interim_floor_enabled=True, interim_floor_k=0.50)
    base.update(overrides)
    return dynamic_risk.DynamicRiskPolicy(**base)


def test_a_profit_lock_above_the_market_is_never_pinned_to_the_broker_minimum():
    """The live case: the price came back through the entry, so the clamp stands down."""
    entry, live, peak = 3661.20, 3653.53, 3663.66
    res = dynamic_risk.compute_dynamic_atr_trail_stop(
        direction="BUY",
        entry_price=entry,
        live_price=live,
        prev_peak=peak,
        current_sl=3635.00,
        atr=3.64,
        policy=_policy(),
        digits=2,
        stops_buffer=2.00,          # the broker's minimum stop distance
        clamp_buffer=2.00,          # the tick-race tolerance on top of it
    )
    # The winner is the interim floor (entry + 0.5 x ATR) and it is NOT rewritten
    # to "market - clamp" (3651.53), which would have closed the trade at a loss.
    assert res["candidate_sl"] == pytest.approx(3663.02)
    assert res["candidate_sl"] != pytest.approx(live - 2.00)
    # It still stays on the PROFITABLE side of the entry: the clamp may never
    # convert a profit-targeting stop into a loss-targeting one.
    assert res["candidate_sl"] > entry
    # And it still tightens the operator's stop, so the forward-only guard lets
    # it through - the stops-level choke point then refuses to place it and the
    # operator's 3635.00 stop stands.
    assert res["should_update"] is True
    assert res["candidate_sl"] > 3635.00


def test_a_profit_lock_is_never_dragged_through_the_entry_on_the_sell_side():
    """The mirror image: a SELL's profit lock is never pulled above the entry."""
    entry, live, best = 3661.20, 3665.00, 3655.00
    res = dynamic_risk.compute_dynamic_atr_trail_stop(
        direction="SELL",
        entry_price=entry,
        live_price=live,
        prev_peak=best,
        current_sl=3700.00,
        atr=3.64,
        policy=_policy(),
        digits=2,
        stops_buffer=2.00,
        clamp_buffer=2.00,
    )
    # "market + clamp" (3667.00) is ABOVE the entry: pulling the stop up there
    # would turn the profit lock into a loss-targeting stop.
    assert res["candidate_sl"] != pytest.approx(live + 2.00)
    assert res["candidate_sl"] < entry


def test_a_stop_below_the_market_is_still_clamped_to_the_broker_minimum():
    """The clamp still applies to a correctly-placed stop that is too close."""
    entry, live = 3661.20, 3664.50
    res = dynamic_risk.compute_dynamic_atr_trail_stop(
        direction="BUY",
        entry_price=entry,
        live_price=live,
        prev_peak=live,
        current_sl=3640.00,
        atr=3.64,
        policy=_policy(),
        digits=2,
        stops_buffer=2.00,
        clamp_buffer=2.00,
    )
    # The interim floor (entry + 0.5 x ATR = 3663.02) sits inside the stops level
    # below the market, so it is pulled to the closest placeable distance - and
    # that pulled value is still on the profitable side of the entry.
    assert res["candidate_sl"] == pytest.approx(live - 2.00)
    assert res["candidate_sl"] > entry


def test_the_underwater_profit_lock_never_reaches_the_broker():
    """End to end: the operator's own stop is what stays on the position.

    The live case (Msg 10932) ended with the position closed at 3651.53 for
    -GBP 14.81 because the clamp rewrote the profit lock into a loss-targeting
    stop. The profit lock now survives the clamp untouched, it is on the wrong
    side of the market, and the stops-level choke point refuses it - so NO order
    is sent and the operator's 3635.00 stop stays on the position.
    """
    ex = mt5_executor.MT5Executor(dry_run=False)
    ex._connected = True
    sym = SimpleNamespace(digits=2, point=0.01, trade_stops_level=100)
    pos = SimpleNamespace(ticket=160406711, symbol="XAUUSD.s", type=0, volume=0.02,
                           price_open=3661.20, sl=3635.00, tp=None, magic=777001)
    tick = SimpleNamespace(bid=3653.53, ask=3653.60, time=1700000000.0)

    res = dynamic_risk.compute_dynamic_atr_trail_stop(
        direction="BUY",
        entry_price=3661.20,
        live_price=3653.53,
        prev_peak=3663.66,
        current_sl=3635.00,
        atr=3.64,
        policy=_policy(),
        digits=2,
        stops_buffer=2.00,
        clamp_buffer=2.00,
    )
    assert res["candidate_sl"] > 3653.53, "the profit lock is above the market"

    sent = []
    with patch.object(ex, "_ensure_connected", return_value=True), \
         patch.object(ex, "get_symbol_info", return_value=sym), \
         patch.object(mt5_executor.mt5, "positions_get", return_value=[pos]), \
         patch.object(ex, "get_tick", return_value=tick), \
         patch.object(mt5_executor.mt5, "order_send",
                      side_effect=lambda req: (sent.append(dict(req)),
                                               SimpleNamespace(retcode=10009, comment="Request executed"))[1]):
        ok = ex.modify_position_sltp(pos.ticket, sl=res["candidate_sl"], tp=None)

    assert ok is False
    assert not sent, "no order may be sent for a stop above the market"
    assert ex.last_modify_result["retcode"] == 10016
    assert ex.last_modify_result["sl_ok"] is False
    # The position keeps the operator's stop: the trade is not closed at a loss.
    assert pos.sl == 3635.00


def test_the_clamp_is_inactive_when_the_candidate_is_already_clear_of_the_market():
    """A candidate that is already far enough from the market is left untouched."""
    entry, live = 3661.20, 3664.50
    res = dynamic_risk.compute_dynamic_atr_trail_stop(
        direction="BUY",
        entry_price=entry,
        live_price=live,
        prev_peak=live,
        current_sl=3640.00,
        atr=3.64,
        policy=_policy(),
        digits=2,
        stops_buffer=0.25,
        clamp_buffer=0.50,          # a tolerance the candidate already clears
    )
    assert res["candidate_sl"] == pytest.approx(3663.02)
    assert res["candidate_sl"] > entry
