from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import parser
import us30_channel


SAMPLE_US30_MSG = """Hello traders,
These are my first orders for today:
Please note:
Trading involves risk and may not be suitable for everyone]This is not financial advice, just my personal opinion. Always trade responsibly.
Instrument: US30
Cronos Markets data:
SELL STOP
Entry: 50618
SL: 50903 (-2850 pips)
TP: 50484 (+1340 pips)
BUY STOP
Entry: 50900
SL: 50615(-2850 pips)
TP: 51034 (+1340 pips)

Funding Dynasty data:
SELL STOP
Entry: 50618
SL: 50903 (-2850 pips)
TP: 50484 (+1340 pips)

BUY STOP
Entry: 50900
SL: 50615 (-2850 pips)
TP: 51034 (+1340 pips)
"""


class FakeUS30Executor:
    def __init__(self) -> None:
        self._next_ticket = 1000
        self.pending: Dict[int, SimpleNamespace] = {}
        self.positions: Dict[int, SimpleNamespace] = {}
        self.last_error: Optional[str] = None
        self.cancelled_calls: List[int] = []
        self.closed_calls: List[int] = []

    def resolve_symbol(self, symbol: str) -> str:
        return "DJ30.s" if symbol.upper() in ("US30", "DJ30.S") else symbol

    def get_bot_pending_orders(self, symbol: Optional[str] = None) -> List[SimpleNamespace]:
        if symbol is None:
            return list(self.pending.values())
        return [o for o in self.pending.values() if o.symbol == symbol]

    def get_bot_positions(self, symbol: Optional[str] = None) -> List[SimpleNamespace]:
        if symbol is None:
            return list(self.positions.values())
        return [p for p in self.positions.values() if p.symbol == symbol]

    def place_limit_order(
        self,
        symbol: str,
        direction: str,
        price: float,
        lot: float = 0.1,
        sl: Optional[float] = None,
        tp: Optional[float] = None,
        comment: str = "",
        exclude_tickets=None,
        allow_duplicate_price: bool = False,
    ) -> Optional[int]:
        self._next_ticket += 1
        t = self._next_ticket
        otype = 2 if direction.upper() == "BUY" else 3
        self.pending[t] = SimpleNamespace(
            ticket=t,
            symbol=symbol,
            type=otype,
            price_open=float(price),
            sl=float(sl or 0.0),
            tp=float(tp or 0.0),
            volume=float(lot),
            comment=comment,
        )
        return t

    def place_stop_order(
        self,
        symbol: str,
        direction: str,
        price: float,
        lot: float = 0.1,
        sl: Optional[float] = None,
        tp: Optional[float] = None,
        comment: str = "",
        exclude_tickets=None,
        allow_duplicate_price: bool = False,
    ) -> Optional[int]:
        self._next_ticket += 1
        t = self._next_ticket
        otype = 4 if direction.upper() == "BUY" else 5
        self.pending[t] = SimpleNamespace(
            ticket=t,
            symbol=symbol,
            type=otype,
            price_open=float(price),
            sl=float(sl or 0.0),
            tp=float(tp or 0.0),
            volume=float(lot),
            comment=comment,
        )
        return t

    def cancel_pending_order(self, ticket: int) -> bool:
        self.cancelled_calls.append(ticket)
        return self.pending.pop(ticket, None) is not None

    def close_market_position(self, ticket: int) -> bool:
        self.closed_calls.append(ticket)
        return self.positions.pop(ticket, None) is not None

    def simulate_fill(self, ticket: int) -> None:
        order = self.pending.pop(ticket)
        ptype = 0 if order.type in (2, 4) else 1
        self.positions[ticket] = SimpleNamespace(
            ticket=ticket,
            symbol=order.symbol,
            type=ptype,
            price_open=order.price_open,
            sl=order.sl,
            tp=order.tp,
            volume=order.volume,
        )


def test_parse_exact_user_sample_deduplicates_brokers():
    parsed = us30_channel.parse_us30_message(SAMPLE_US30_MSG)
    assert parsed["action"] == "PLACE_STOP_ORDERS"
    assert parsed["instrument"] == "US30"
    orders = parsed["orders"]
    assert len(orders) == 2
    assert orders[0] == {
        "direction": "SELL",
        "order_kind": "STOP",
        "order_type": "SELL_STOP",
        "entry": 50618.0,
        "sl": 50903.0,
        "tp": 50484.0,
    }
    assert orders[1] == {
        "direction": "BUY",
        "order_kind": "STOP",
        "order_type": "BUY_STOP",
        "entry": 50900.0,
        "sl": 50615.0,
        "tp": 51034.0,
    }


def test_parse_limit_orders_and_triggered_announcement_headers():
    msg_buy_limit = """SELL STOP triggered, placed new BUY LIMIT
    Entry: 50550
    SL: 50265 (-2850 pips)
    TP: 50684 (+1340 pips)"""
    parsed = us30_channel.parse_us30_message(msg_buy_limit)
    assert parsed["action"] == "PLACE_STOP_ORDERS"
    assert parsed["orders"] == [{
        "direction": "BUY",
        "order_kind": "LIMIT",
        "order_type": "BUY_LIMIT",
        "entry": 50550.0,
        "sl": 50265.0,
        "tp": 50684.0,
    }]

    msg_sell_limit = """BUY STOP triggered, placed new SELL LIMIT
    Entry: 50950
    SL: 51235 (-2850 pips)
    TP: 50816 (+1340 pips)"""
    parsed2 = us30_channel.parse_us30_message(msg_sell_limit)
    assert parsed2["action"] == "PLACE_STOP_ORDERS"
    assert parsed2["orders"] == [{
        "direction": "SELL",
        "order_kind": "LIMIT",
        "order_type": "SELL_LIMIT",
        "entry": 50950.0,
        "sl": 51235.0,
        "tp": 50816.0,
    }]


def test_parse_delete_and_close_variants():
    assert us30_channel.parse_us30_message("delete sell stop") == {
        "action": "DELETE_STOP",
        "directions": ["SELL"],
    }
    assert us30_channel.parse_us30_message("Please delete buy stop") == {
        "action": "DELETE_STOP",
        "directions": ["BUY"],
    }
    assert us30_channel.parse_us30_message("delete buy limit") == {
        "action": "DELETE_STOP",
        "directions": ["BUY"],
    }
    assert us30_channel.parse_us30_message("delete sell limit") == {
        "action": "DELETE_STOP",
        "directions": ["SELL"],
    }
    assert us30_channel.parse_us30_message("cancel both pending orders") == {
        "action": "DELETE_STOP",
        "directions": ["SELL", "BUY"],
    }
    assert us30_channel.parse_us30_message("Hello traders colse manually for for today") == {
        "action": "CLOSE_ALL"
    }
    assert us30_channel.parse_us30_message("Close manually now") == {"action": "CLOSE_ALL"}
    assert us30_channel.parse_us30_message("Good morning traders!")["action"] == "IGNORE"


def test_oco_sell_fills_cancels_buy_and_places_new_buy_limit_then_vice_versa(tmp_path):
    ex = FakeUS30Executor()
    st = us30_channel.US30ChannelState(tmp_path / "us30_state.json")

    act = us30_channel.parse_us30_message(SAMPLE_US30_MSG)
    res = us30_channel.execute_us30_action(act, ex, st, symbol="DJ30.s", lot=0.1, msg_id=1)
    assert len(res["placed"]) == 2
    sell_ticket = res["placed"][0]["ticket"]
    buy_ticket = res["placed"][1]["ticket"]
    assert ex.pending[sell_ticket].type == 5
    assert ex.pending[buy_ticket].type == 4

    # 1. SELL STOP triggers -> must cancel BUY STOP immediately
    ex.simulate_fill(sell_ticket)
    ev = us30_channel.reconcile_us30_oco(ex, st, symbol="DJ30.s")
    assert len(ev["oco_cancelled"]) == 1
    assert ev["oco_cancelled"][0]["ticket"] == buy_ticket
    assert ev["oco_cancelled"][0]["direction"] == "BUY"
    assert len(ex.pending) == 0
    assert sell_ticket in ex.positions

    # 2. Provider sends replacement BUY LIMIT -> must place type=2 BUY_LIMIT and stay live
    rep_msg = """Instrument: US30
    Cronos Markets data:
    SELL STOP triggered, placed new BUY LIMIT
    Entry: 50550
    SL: 50265 (-2850 pips)
    TP: 50684 (+1340 pips)
    """
    rep_res = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message(rep_msg),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=2,
    )
    assert len(rep_res["placed"]) == 1
    assert rep_res["placed"][0]["order_type"] == "BUY_LIMIT"
    new_buy_limit_ticket = rep_res["placed"][0]["ticket"]
    assert ex.pending[new_buy_limit_ticket].type == 2
    ev2 = us30_channel.reconcile_us30_oco(ex, st, symbol="DJ30.s")
    assert ev2["oco_cancelled"] == []
    assert new_buy_limit_ticket in ex.pending

    # 3. Vice versa: BUY LIMIT + new SELL STOP -> BUY LIMIT fills -> SELL STOP cancels -> new SELL LIMIT places (type=3)
    rep_sell_res = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message("SELL STOP\nEntry: 50450\nSL: 50735\nTP: 50316"),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=3,
    )
    new_sell_stop_ticket = rep_sell_res["placed"][0]["ticket"]

    ex.simulate_fill(new_buy_limit_ticket)
    ev3 = us30_channel.reconcile_us30_oco(ex, st, symbol="DJ30.s")
    assert len(ev3["oco_cancelled"]) == 1
    assert ev3["oco_cancelled"][0]["ticket"] == new_sell_stop_ticket
    assert ev3["oco_cancelled"][0]["direction"] == "SELL"
    assert len(ex.pending) == 0

    sell_limit_res = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message(
            "BUY LIMIT triggered, placed new SELL LIMIT\nEntry: 50950\nSL: 51235\nTP: 50816"
        ),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=4,
    )
    assert sell_limit_res["placed"][0]["order_type"] == "SELL_LIMIT"
    sl_ticket = sell_limit_res["placed"][0]["ticket"]
    assert ex.pending[sl_ticket].type == 3


def test_delete_specific_stop_or_limit_and_close_manually(tmp_path):
    ex = FakeUS30Executor()
    st = us30_channel.US30ChannelState(tmp_path / "us30_state.json")
    # Unrelated XAUUSD position must never be touched by US30 close/delete
    ex.positions[9999] = SimpleNamespace(
        ticket=9999, symbol="XAUUSD.s", type=0, price_open=3770.0, sl=3750.0, tp=3790.0, volume=0.01
    )

    res = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message(SAMPLE_US30_MSG),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=10,
    )
    sell_ticket = res["placed"][0]["ticket"]
    buy_ticket = res["placed"][1]["ticket"]

    # Delete sell stop only -> buy stop remains pending
    del_res = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message("delete sell stop"),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=11,
    )
    assert [c["ticket"] for c in del_res["cancelled"]] == [sell_ticket]
    assert set(ex.pending.keys()) == {buy_ticket}

    # Buy triggers, new sell limit added, then "delete sell limit" cancels only that limit
    ex.simulate_fill(buy_ticket)
    us30_channel.reconcile_us30_oco(ex, st, symbol="DJ30.s")
    s2 = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message("SELL LIMIT\nEntry: 50980\nSL: 51265\nTP: 50846"),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=12,
    )["placed"][0]["ticket"]
    del_lim = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message("delete sell limit"),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=13,
    )
    assert [c["ticket"] for c in del_lim["cancelled"]] == [s2]

    # Add another BUY LIMIT, then "colse manually for for today" -> closes DJ30 position & cancels pending, leaves XAUUSD
    b2 = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message("BUY LIMIT\nEntry: 50800\nSL: 50515\nTP: 50934"),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=14,
    )["placed"][0]["ticket"]

    close_res = us30_channel.execute_us30_action(
        us30_channel.parse_us30_message("Hello traders colse manually for for today"),
        ex,
        st,
        symbol="DJ30.s",
        lot=0.1,
        msg_id=15,
    )
    assert close_res["closed"] == [buy_ticket]
    assert [c["ticket"] for c in close_res["cancelled"]] == [b2]
    assert list(ex.pending.keys()) == []
    assert list(ex.positions.keys()) == [9999]


def test_channel_isolation_and_other_channels_unchanged():
    assert us30_channel.is_us30_channel(-1209897023, [-1209897023]) is True
    assert us30_channel.is_us30_channel(-1001209897023, [-1209897023]) is True
    assert us30_channel.is_us30_channel(-1209897023, [-1001209897023]) is True
    assert us30_channel.is_us30_channel(-1004369388188, [-1209897023, -1001209897023]) is False
    assert us30_channel.is_us30_channel(-1003712081715, [-1209897023, -1001209897023]) is False

    # Existing legacy parser for Gold channels still ignores US30
    res = parser.parse_message(SAMPLE_US30_MSG)
    assert res is None


def test_startup_history_sync_places_untriggered_sell_stop_and_skips_crossed_buy_stop():
    plan = us30_channel.compute_us30_pending_from_history(
        [(101, "Hello traders good morning"), (102, SAMPLE_US30_MSG)],
        bid=50949.9,
        ask=50954.1,
    )
    assert plan["last_msg_id"] == 102
    assert len(plan["orders"]) == 1
    assert plan["orders"][0]["order_type"] == "SELL_STOP"
    assert plan["orders"][0]["entry"] == 50618.0
    assert len(plan["skipped_crossed"]) == 1
    assert plan["skipped_crossed"][0]["order_type"] == "BUY_STOP"

    # Follow-up BUY LIMIT at 50800 is valid below ask=50954.1; delete sell stop removes SELL_STOP
    plan2 = us30_channel.compute_us30_pending_from_history(
        [
            (102, SAMPLE_US30_MSG),
            (103, "delete sell stop"),
            (104, "BUY LIMIT\nEntry: 50800\nSL: 50515\nTP: 50934"),
        ],
        bid=50949.9,
        ask=50954.1,
    )
    assert len(plan2["orders"]) == 1
    assert plan2["orders"][0]["order_type"] == "BUY_LIMIT"
    assert plan2["orders"][0]["entry"] == 50800.0


def test_us30_auto_lot_scaling_by_balance():
    expected = [
        (10.0, 0.1),
        (50.0, 0.1),
        (100.0, 0.2),
        (200.0, 0.4),
        (500.0, 0.9),
        (1000.0, 1.9),
        (2000.0, 3.8),
    ]
    for cap, exp_lot in expected:
        assert us30_channel.compute_us30_auto_lot(cap, vol_min=0.1, vol_step=0.1, vol_max=500.0) == exp_lot

    class _MockExec:
        dry_run = False
        _connected = True

        def __init__(self, balance: float, equity: float) -> None:
            self._bal = balance
            self._eq = equity

        def resolve_symbol(self, sym: str) -> str:
            return sym

        def get_account_financials(self) -> Dict[str, Any]:
            return {"balance": self._bal, "credit": 0.0, "equity": self._eq}

        def get_symbol_info(self, sym: str) -> SimpleNamespace:
            return SimpleNamespace(volume_min=0.1, volume_step=0.1, volume_max=500.0)

    # Uses balance (not equity): balance £95 even with equity £150 stays at 0.1; balance £105 scales to 0.2
    ex_low = _MockExec(balance=95.0, equity=150.0)
    assert us30_channel.resolve_us30_order_lot(ex_low, "DJ30.s", fallback_lot=0.1, auto_scale=True) == 0.1
    ex_105 = _MockExec(balance=105.0, equity=105.0)
    assert us30_channel.resolve_us30_order_lot(ex_105, "DJ30.s", fallback_lot=0.1, auto_scale=True) == 0.2
    # auto_scale=False falls back to configured fallback_lot
    assert us30_channel.resolve_us30_order_lot(ex_105, "DJ30.s", fallback_lot=0.3, auto_scale=False) == 0.3


def test_dj30_10x_atr_scaling_and_tp_lift():
    import pytest
    import dynamic_risk
    from mt5_executor import MT5Executor

    ex = MT5Executor(dry_run=True)
    assert ex.get_pip_size("DJ30.s") == 1.0

    base_pol = dynamic_risk.DynamicRiskPolicy(
        trail_enabled=True,
        trail_atr_mult=1.05,
        trail_extended_mfe_dollars=10.00,
        trail_extended_atr_mult=0.88,
        trail_homerun_mfe_dollars=18.00,
        trail_homerun_atr_mult=0.82,
        trail_activation_atr_mult=0.70,
        trail_activation_ceiling_dollars=0.01,
        trail_min_activation_dollars=0.0,
        trail_min_dollars=2.50,
        trail_max_dollars=5.50,
        trail_extended_min_dollars=2.20,
        trail_extended_max_dollars=5.50,
        trail_homerun_min_dollars=2.00,
        trail_homerun_max_dollars=4.50,
        trail_distance_tiers="6:4.125,8:3.67,10:3.21,13:2.933,16:2.75,22:2.567,30:2.429,40:2.292",
        trail_distance_scale_mult=1.091,
        be_lock_enabled=False,
        auto_be_enabled=True,
        auto_be_pips=50.0,
        auto_be_offset_pips=20.0,
        tp_trail_enabled=True,
        tp_lift_atr_mult=1.50,
        tp_lift_progress_pct=0.35,
        tp1_lift_min_progress_pct=0.25,
    )
    dj_pol = dynamic_risk.scale_dynamic_risk_policy(base_pol, 10.0)
    assert dj_pol.trail_activation_ceiling_dollars == pytest.approx(0.10)
    assert dj_pol.trail_min_activation_dollars == pytest.approx(0.0)

    tp_levels = parser.derive_tp_levels([50554.0], direction="SELL", pip_size=1.0, step_pips=[100.0, 100.0, 100.0, 100.0])
    assert tp_levels == {"TP1": 50554.0, "TP2": 50454.0, "TP3": 50354.0, "TP4": 50254.0, "TP5": 50154.0}

    # Replay #165210669 at 50589.80 (+25.40 pts): ATR already armed in profit (50649.80), Auto-BE still off (<50 pts), TP Lift -> TP2
    tp_step = dynamic_risk.compute_dynamic_tp_step(
        direction="SELL",
        entry_price=50615.20,
        live_price=50589.80,
        peak_price=50589.80,
        atr=65.80,
        tp_levels=tp_levels,
        current_stage_idx=1,
        max_stage=5,
        cleared_milestones=[],
        policy=dj_pol,
        digits=2,
        stops_buffer=0.50,
        be_locked=False,
    )
    assert tp_step["should_lift"] is True
    assert tp_step["target_stage_name"] == "TP2"
    assert tp_step["target_tp"] == pytest.approx(50454.0)

    r25 = dynamic_risk.compute_dynamic_atr_trail_stop(
        direction="SELL",
        entry_price=50615.20,
        live_price=50589.80,
        prev_peak=50589.80,
        current_sl=50900.0,
        atr=65.80,
        policy=dj_pol,
        digits=2,
        apply_tp1_be_milestone=False,
        auto_be_threshold=50.0,
        auto_be_offset=20.0,
    )
    assert r25["trail_armed"] is True
    assert r25["auto_be_sl"] is None
    assert r25["stop_source"] == "ATR_TRAIL"
    assert r25["candidate_sl"] == pytest.approx(50649.80, abs=0.05)

    # At +50.0 pts (50565.20): Auto-BE locks +20 pts profit (50595.20), beating 60-pt trail
    r50 = dynamic_risk.compute_dynamic_atr_trail_stop(
        direction="SELL",
        entry_price=50615.20,
        live_price=50565.20,
        prev_peak=50565.20,
        current_sl=50649.80,
        atr=65.80,
        policy=dj_pol,
        digits=2,
        apply_tp1_be_milestone=False,
        auto_be_threshold=50.0,
        auto_be_offset=20.0,
    )
    assert r50["auto_be_sl"] == pytest.approx(50595.20)
    assert r50["trail_armed"] is True
    assert r50["stop_source"] == "AUTO_BE"
    assert r50["candidate_sl"] == pytest.approx(50595.20)

    # At +70.0 pts (50545.20, >= +60 pts stage 1): ATR_TRAIL tightens to ~45.00 pts (50590.20), beating +20 pts Auto-BE
    r70 = dynamic_risk.compute_dynamic_atr_trail_stop(
        direction="SELL",
        entry_price=50615.20,
        live_price=50545.20,
        prev_peak=50545.20,
        current_sl=50595.20,
        atr=65.80,
        policy=dj_pol,
        digits=2,
        apply_tp1_be_milestone=False,
        auto_be_threshold=50.0,
        auto_be_offset=20.0,
    )
    assert r70["stop_source"] == "ATR_TRAIL"
    assert r70["trail_dist"] == pytest.approx(45.00, abs=0.05)
    assert r70["candidate_sl"] == pytest.approx(50590.20, abs=0.05)

    # Tier progression: 9 levels scaled 10x on DJ30.s (60 -> 45 -> 40 -> 35 -> 32 -> 30 -> 28 -> 26.5 -> 25 pts)
    for mfe_pts, exp_pts in [
        (50.0, 60.00),
        (60.0, 45.00),
        (80.0, 40.00),
        (100.0, 35.00),
        (130.0, 32.00),
        (160.0, 30.00),
        (220.0, 28.00),
        (300.0, 26.50),
        (400.0, 25.00),
    ]:
        rt = dynamic_risk.compute_dynamic_atr_trail_stop(
            direction="SELL",
            entry_price=50615.20,
            live_price=50615.20 - mfe_pts,
            prev_peak=50615.20 - mfe_pts,
            current_sl=50900.0,
            atr=80.0,
            policy=dj_pol,
            digits=2,
            auto_be_threshold=50.0,
            auto_be_offset=20.0,
        )
        assert rt["trail_dist"] == pytest.approx(exp_pts, abs=0.05)


def test_startup_sync_skips_already_processed_order_msg_despite_later_chatter(tmp_path):
    st = us30_channel.US30ChannelState(tmp_path / "us30_state.json")
    st.mark_processed_msg(9450)
    st.save()

    plan = us30_channel.compute_us30_pending_from_history(
        [(9450, SAMPLE_US30_MSG), (9454, "Nice move traders!")],
        bid=50623.2,
        ask=50626.8,
    )
    assert plan["last_msg_id"] == 9454
    assert len(plan["orders"]) == 2
    assert all(o.get("msg_id") == 9450 for o in plan["orders"])

    unprocessed = [o for o in plan["orders"] if not st.has_processed_msg(o.get("msg_id"))]
    assert unprocessed == []
