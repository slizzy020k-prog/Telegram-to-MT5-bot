"""Trade Intelligence reads the engine's state and policy. Read-only; no broker."""

from __future__ import annotations

import copy

import pytest

import dynamic_risk
import risk_lifecycle
from dashboard import intelligence as ti, market as md
from dashboard.chart import OVERLAYS, overlay_levels

RECORD = {"-100:7": {"message_id": 7, "chat_id": -100, "symbol": "XAUUSD", "direction": "BUY", "status": "ACTIVE",
                     "created_at": "2026-12-24T10:00:00+00:00", "active_stop_source": "BE_LOCK",
                     "layers": {
                         "L1": {"ticket": 11, "status": "OPEN", "lot": 0.02, "entry_price": 2600.0, "initial_sl": 2595.0,
                                "mfe_dollars": 6.0, "mfe_peak_price": 2606.0, "dynamic_atr_trail_atr": 4.0,
                                "be_locked": True, "be_sl": 2601.2, "sl": 2601.2},
                         "L2": {"ticket": 12, "status": "OPEN", "lot": 0.01, "entry_price": 2598.0, "initial_sl": 2595.0},
                         "L3": {"ticket": None, "status": "PENDING", "lot": 0.01, "target_price": 2596.0},
                         "L4": {"ticket": 11, "status": "OPEN", "lot": 0.02, "entry_price": 2600.0}}},
          "-100:8": {"message_id": 8, "status": "CLOSED", "layers": {}},
          "_meta": {"status": "ACTIVE"}}


def position(ticket, volume, entry, sl, profit):
    return md.Position(ticket, "XAUUSD", "XAUUSD", "BUY", volume, entry, sl, 2610.0, profit)


def view():
    quotes = (md.Quote("XAUUSD", "Gold", bid=2604.0, ask=2604.2),)
    positions = (position(11, 0.02, 2600.0, 2601.2, 8.0), position(12, 0.01, 2598.0, 2595.0, 6.0))
    (only,) = ti.build(RECORD, positions, quotes)
    return only


def test_layers_are_shown_once_and_totals_do_not_double_count():
    original = copy.deepcopy(RECORD)
    v = view()
    assert [x.name for x in v.layers] == ["L1", "L2", "L3"]  # L4 repeats L1's ticket
    assert (v.lots, v.floating) == (0.03, 14.0)
    assert v.entry == pytest.approx((2600 * .02 + 2598 * .01) / .03)
    assert not v.layers[2].live and RECORD == original


def test_thresholds_are_the_engines_own():
    layer = view().layers[0]
    policies = ti.default_policies()
    expected = dynamic_risk.compute_dynamic_atr_trail_stop("BUY", 2600.0, 2606.0, 2606.0, None, 4.0,
                                                           policies.dynamic)
    assert ti.thresholds(layer, "BUY", policies) == {"be": expected["be_threshold"],
                                                     "trail": expected["trail_activation_threshold"]}
    assert ti.thresholds(view().layers[1], "BUY", policies) == {"be": None, "trail": None}  # no ATR recorded


def test_risk_excursion_and_r_lock():
    first, second, _ = view().layers
    assert ti.price_risk(first, "BUY", first.sl) == 0 and ti.price_risk(second, "BUY", second.sl) == 3.0
    moves = ti.excursion(first, "BUY")
    assert (moves["mfe"], moves["current"], moves["given_back"]) == (6.0, 4.0, 2.0)
    assert moves["capture"] == pytest.approx(4 / 6) and moves["stop_protects"] == pytest.approx(1.2)
    off = ti.r_lock(first, "BUY", ti.default_policies())
    assert not off["enabled"] and off["protected"] is None and off["highest"] == pytest.approx(1.2)
    on = ti.Policies(dynamic_risk.DynamicRiskPolicy(),
                     risk_lifecycle.LifecyclePolicy(r_lock_enabled=True, r_lock_tiers=((0.5, 0.0), (1.0, 0.25),
                                                                                       (2.0, 0.75))))
    r = ti.r_lock(first, "BUY", on)
    assert (r["stage"], r["protected"], r["next"]) == (1.0, 0.25, 2.0)
    assert r["held"] is False  # 2601.2 is below entry + 0.25R = 2601.25


def test_timeline_keeps_only_recorded_reasons_for_this_signal():
    events = [{"at": 2.0, "kind": "breakeven", "signal": None, "chat": None, "ticket": 11, "reason": "BE moved",
               "data": {}},
              {"at": 1.0, "kind": "signal_received", "signal": "7", "chat": "-100", "ticket": None, "reason": "BUY",
               "data": {}},
              {"at": 3.0, "kind": "signal_received", "signal": "7", "chat": "-999", "ticket": None, "reason": "other",
               "data": {}}]
    rows = ti.timeline(events, "7", "-100", [11], created=0.5, closed=(9.0, "TP1"))
    assert [(r.kind, r.at) for r in rows] == [("signal_received", 1.0), ("breakeven", 2.0), ("position_closed", 9.0)]


def test_stop_history_keeps_only_accepted_requests():
    def pair(at, sl, retcode):
        return [{"at": at, "kind": "order_request", "ticket": 11, "data": {"sl": sl}},
                {"at": at + .1, "kind": "broker_response", "ticket": 11, "data": {"retcode": retcode}}]

    assert ti.stop_history(pair(1, 2599, 10009) + pair(2, 2600, 10016)) == {11: [(1.0, 2599.0)]}


def test_chart_overlays_are_opt_in():
    p = md.Position(1, "XAUUSD", "XAUUSD", "BUY", .01, 2600.0, 2601.0, 2610.0, 1.0, initial_sl=2595.0,
                    peak=2606.0, trail_stop=2601.5)
    assert {name for _, _, name in overlay_levels([p])} == {"BUY", "SL", "TP"}
    assert {name for _, _, name in overlay_levels([p], set(OVERLAYS))} == {"BUY", "SL", "TP", "SL0", "MFE", "ATR"}
    assert overlay_levels([p], set()) == []
