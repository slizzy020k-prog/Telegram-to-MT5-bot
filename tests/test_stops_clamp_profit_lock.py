"""The stops-level clamp: when a profit lock can no longer be placed, cut the risk.

Live case (Msg 10932, 2026-11-30): a BUY at 3661.20 whose operator stop was 3635.00.
The price came back through the entry, so every profit-lock candidate (BE lock,
MFE ladder, interim floor) sat ABOVE the market - where a BUY stop cannot be
placed at any price. The clamp rewrites the winner to "market - clamp" so the
broker accepts it, and the risk is cut instead of riding the wide stop.

The cut SAVED money here: the position closed at 3651.53 for -GBP 14.81 instead
of running to the operator's own 3635.00 stop (-GBP 42). This test pins that
behaviour, which the 2026-11-27 live evidence made necessary (14,488 "Invalid
stops" rejections and 90.7% of peak profit surrendered on winning trades).
"""
from __future__ import annotations

import pytest

import dynamic_risk


def _policy(**overrides):
    base = dict(interim_floor_enabled=True, interim_floor_k=0.50)
    base.update(overrides)
    return dynamic_risk.DynamicRiskPolicy(**base)


def test_a_profit_lock_above_the_market_is_cut_to_the_minimum_distance():
    """An un-placeable profit lock is replaced by a stop just below the market."""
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
    # The winner (a profit lock above the market) is rewritten to the closest
    # placeable distance below the market.
    assert res["candidate_sl"] == pytest.approx(live - 2.00)
    # And it still tightens the existing stop, so the forward-only guard lets it
    # through (a BUY stop further from the market would widen the protection).
    assert res["candidate_sl"] > 3635.00
    assert res["should_update"] is True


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
    # below the market, so it is pulled to the closest placeable distance.
    assert res["candidate_sl"] == pytest.approx(live - 2.00)
