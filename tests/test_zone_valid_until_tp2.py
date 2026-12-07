import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import config
import main
import mt5_executor
from mt5_executor import MT5Executor
from state_manager import StateManager


def _make_zone_signal(
    *,
    chat_id=-1004369388188,
    tp_levels=None,
    sl=3025.0,
    layers=None,
    market_tickets=None,
    pending_tickets=None,
    status="ACTIVE",
):
    tps = tp_levels or {
        "TP1": 3060.0,
        "TP2": 3070.0,
        "TP3": 3080.0,
        "TP4": 3090.0,
        "TP5": 3100.0,
    }
    return {
        "chat_id": chat_id,
        "symbol": "XAUUSD.s",
        "direction": "BUY",
        "status": status,
        "is_zone": True,
        "is_zone_order": True,
        "sl": sl,
        "initial_sl": sl,
        "raw_tp1": tps["TP1"],
        "raw_tp2": tps["TP2"],
        "raw_tp3": tps["TP3"],
        "raw_tp4": tps["TP4"],
        "raw_tp5": tps["TP5"],
        "final_tp": round(tps["TP1"] - 0.50, 2),
        "tp_levels": dict(tps),
        "zone": {"top": 3050.0, "bottom": 3035.0},
        "market_tickets": list(market_tickets or []),
        "pending_tickets": list(pending_tickets or []),
        "all_placed_tickets": list(market_tickets or []) + list(pending_tickets or []),
        "layers": layers or {},
    }


def _patch_main_runtime(monkeypatch, tmp_path, ex):
    sm = StateManager(file_path=tmp_path / "state.json")
    monkeypatch.setattr(main, "executor", ex)
    monkeypatch.setattr(main, "state_mgr", sm)
    monkeypatch.setattr(config, "ZONE_VALID_UNTIL_TP2_CHAT_IDS", [-1004369388188])
    monkeypatch.setattr(config, "ZONE_SCALP_ENABLED", True)
    monkeypatch.setattr(config, "ZONE_SCALP_MAX_REENTRIES", 2)
    monkeypatch.setattr(config, "ZONE_SCALP_COOLDOWN_SECONDS", 180)
    monkeypatch.setattr(main, "ZONE_VALID_UNTIL_TP2_CHAT_IDS", [-1004369388188])
    monkeypatch.setattr(main, "ZONE_SCALP_ENABLED", True)
    monkeypatch.setattr(main, "ZONE_SCALP_MAX_REENTRIES", 2)
    monkeypatch.setattr(main, "ZONE_SCALP_COOLDOWN_SECONDS", 180)
    monkeypatch.setattr(mt5_executor, "ZONE_VALID_UNTIL_TP2_CHAT_IDS", [-1004369388188])

    async def _direct_call(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _noop_notify(_msg):
        return None

    async def _noop_ledger(*_a, **_kw):
        return None

    monkeypatch.setattr(main, "_mt5_call", _direct_call)
    monkeypatch.setattr(main, "notify_saved_messages", _noop_notify)
    monkeypatch.setattr(main, "_record_signal_to_ledger", _noop_ledger)
    return sm


def _seed_signal(sm: StateManager, msg_id: str, sig: dict, chat_id: int) -> None:
    key = f"{chat_id}:{msg_id}" if ":" not in str(msg_id) else str(msg_id)
    with sm._lock:
        sm._state[key] = sig
        sm._save_state_locked(force=True)


def test_executor_channel_scoping_keeps_pending_until_tp2_for_target_channel_only(monkeypatch):
    monkeypatch.setattr(config, "ZONE_VALID_UNTIL_TP2_CHAT_IDS", [-1004369388188])
    monkeypatch.setattr(mt5_executor, "ZONE_VALID_UNTIL_TP2_CHAT_IDS", [-1004369388188])
    monkeypatch.setattr(config, "CANCEL_PENDING_ON_TP1", True)
    monkeypatch.setattr(mt5_executor, "CANCEL_PENDING_ON_TP1", True)
    monkeypatch.setattr(config, "CANCEL_PENDING_ON_BE", True)
    monkeypatch.setattr(mt5_executor, "CANCEL_PENDING_ON_BE", True)

    ex = MT5Executor(dry_run=True)
    cancelled_calls = []
    monkeypatch.setattr(
        ex,
        "cancel_signal_pending_orders",
        lambda sig: cancelled_calls.append(list(sig.get("pending_tickets") or [])) or list(sig.get("pending_tickets") or []),
    )
    monkeypatch.setattr(ex, "modify_position_sltp", lambda *a, **kw: True)
    monkeypatch.setattr(ex, "close_market_position", lambda *a, **kw: True)
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3060.5, ask=3060.8))
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    # Target channel (-1004369388188 and short -4369388188 variant): TP1 & BE keep pending orders alive
    for ch_id in (-1004369388188, -4369388188):
        sig_target = _make_zone_signal(
            chat_id=ch_id,
            market_tickets=[101],
            pending_tickets=[102, 103, 104],
            layers={
                "L1": {"ticket": 101, "status": "OPEN", "order_type": "MARKET", "entry_price": 3050.0, "sl": 3025.0, "lot": 0.01},
                "L2": {"ticket": 102, "status": "PENDING", "order_type": "LIMIT", "target_price": 3045.0, "sl": 3025.0, "lot": 0.01},
                "L3": {"ticket": 103, "status": "PENDING", "order_type": "LIMIT", "target_price": 3040.0, "sl": 3025.0, "lot": 0.01},
                "L4": {"ticket": 104, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "lot": 0.01},
            },
        )
        ex.handle_tp1_scaling_and_select_runner(sig_target)
        assert sig_target["pending_tickets"] == [102, 103, 104]
        assert sig_target["layers"]["L2"]["status"] == "PENDING"
        assert cancelled_calls == []

        ex.apply_signal_breakeven(sig_target, ["L1"], 0.0)
        assert sig_target["pending_tickets"] == [102, 103, 104]
        assert cancelled_calls == []

    # Other channel (-1003712081715): existing TP1 sweep behavior remains active
    sig_other = _make_zone_signal(
        chat_id=-1003712081715,
        market_tickets=[201],
        pending_tickets=[202, 203],
        layers={
            "L1": {"ticket": 201, "status": "OPEN", "order_type": "MARKET", "entry_price": 3050.0, "sl": 3025.0, "lot": 0.01},
            "L2": {"ticket": 202, "status": "PENDING", "order_type": "LIMIT", "target_price": 3045.0, "sl": 3025.0, "lot": 0.01},
            "L3": {"ticket": 203, "status": "PENDING", "order_type": "LIMIT", "target_price": 3040.0, "sl": 3025.0, "lot": 0.01},
        },
    )
    ex.handle_tp1_scaling_and_select_runner(sig_other)
    assert sig_other["pending_tickets"] == []
    assert sig_other["layers"]["L2"]["status"] == "CANCELLED"
    assert sig_other["layers"]["L3"]["status"] == "CANCELLED"
    assert cancelled_calls == [[202, 203]]


def test_tp2_hit_never_closes_open_market_trades_live_price_and_trailing(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    ex._dry_run_atr = 4.0

    closed_market_calls = []
    cancelled_pending_calls = []
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_market_calls.append(t) or True)
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled_pending_calls.append(t) or True)
    monkeypatch.setattr(ex, "modify_position_sltp", lambda *a, **kw: True)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    # Scenario A: live price hits TP2 in _maybe_rearm_zone_scalp_slots while L3 (#303) is OPEN and L4 (#304) is PENDING
    sig = _make_zone_signal(
        market_tickets=[303],
        pending_tickets=[304],
        status="RUNNER_ACTIVE",
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "realized_pnl": 5.0},
            "L2": {"ticket": 302, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3045.0, "realized_pnl": 4.0},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "sl": 3042.0, "initial_sl": 3025.0, "tp": 3070.0, "tp_stage": "TP2", "lot": 0.01, "remaining_lot": 0.01, "role": "CORE_RUNNER"},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "5001", sig, chat_id=-1004369388188)

    tick_tp2 = SimpleNamespace(bid=3070.2, ask=3070.5)
    res_rearm = asyncio.run(main._maybe_rearm_zone_scalp_slots("5001", sig, tick_tp2, -1004369388188))
    assert res_rearm["expired"] is True
    assert sig["tp2_reached"] is True
    assert sig["zone_expired"] is True
    assert sig["pending_tickets"] == []
    assert sig["layers"]["L4"]["status"] == "CANCELLED"
    assert cancelled_pending_calls == [304]
    # CRITICAL: L3 open market trade was NEVER closed!
    assert closed_market_calls == []
    assert sig["market_tickets"] == [303]
    assert sig["layers"]["L3"]["status"] == "OPEN"
    assert sig["status"] != "CLOSED"

    # Scenario B: evaluate_dynamic_atr_trailing_stop hits TP2 -> sweeps pending L4 (#304), NEVER closes open L3 (#303)
    cancelled_pending_calls.clear()
    sig2 = _make_zone_signal(
        market_tickets=[303],
        pending_tickets=[304],
        status="ACTIVE",
        layers={
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "sl": 3025.0, "initial_sl": 3025.0, "tp": 3070.0, "tp_stage": "TP2", "lot": 0.01, "remaining_lot": 0.01, "role": "CORE_RUNNER"},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "lot": 0.01},
        },
    )
    dt_res = ex.evaluate_dynamic_atr_trailing_stop(sig2, tick=SimpleNamespace(bid=3070.2, ask=3070.5))
    assert sig2["tp2_reached"] is True
    assert sig2["zone_expired"] is True
    assert sig2["pending_tickets"] == []
    assert 304 in dt_res["pending_swept"]
    assert cancelled_pending_calls == [304]
    assert closed_market_calls == []
    assert sig2["market_tickets"] == [303]
    assert sig2["layers"]["L3"]["status"] == "OPEN"
    assert sig2["layers"]["L3"]["tp"] == pytest.approx(3080.0)


def test_tp2_hit_via_telegram_reply_never_closes_open_market_trades(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)

    closed_market_calls = []
    cancelled_pending_calls = []
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_market_calls.append(t) or True)
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled_pending_calls.append(t) or True)
    monkeypatch.setattr(ex, "modify_position_sltp", lambda *a, **kw: True)
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3070.1, ask=3070.4))
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    # Case 1: L3 OPEN + L4 PENDING when Telegram sends "TP2 hit"
    sig = _make_zone_signal(
        market_tickets=[303],
        pending_tickets=[304],
        status="RUNNER_ACTIVE",
        layers={
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "sl": 3025.0, "tp": 3070.0, "tp_stage": "TP2", "lot": 0.01, "role": "CORE_RUNNER"},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "lot": 0.01},
        },
    )
    sig["runner_tickets"] = [303]
    sig["runner_ticket"] = 303
    sig["runner_layers"] = ["L3"]
    sig["runner_layer"] = "L3"
    _seed_signal(sm, "5002", sig, chat_id=-1004369388188)

    mgmt_tp2 = SimpleNamespace(management_action="ACTION_TP2_HIT", trail_milestone="TP2")
    asyncio.run(main._apply_adjust_or_trail_unlocked("5002", -1004369388188, sig, mgmt_tp2, source_label="Channel Reply"))

    assert sig["tp2_reached"] is True
    assert sig["zone_expired"] is True
    assert sig["pending_tickets"] == []
    assert sig["layers"]["L4"]["status"] == "CANCELLED"
    assert cancelled_pending_calls == [304]
    # CRITICAL: L3 (#303) must stay 100% OPEN (or RUNNER)!
    assert closed_market_calls == []
    assert sig["market_tickets"] == [303]
    assert sig["layers"]["L3"]["status"] in ("OPEN", "RUNNER")
    assert sig["status"] != "CLOSED"

    # Case 2: Pending-only setup receives "TP2 hit" -> cancels pending limits and closes signal cleanly
    cancelled_pending_calls.clear()
    sig_pend = _make_zone_signal(
        market_tickets=[],
        pending_tickets=[401, 402],
        status="PENDING",
        layers={
            "L1": {"ticket": 401, "status": "PENDING", "order_type": "LIMIT", "target_price": 3050.0, "sl": 3025.0, "lot": 0.01},
            "L2": {"ticket": 402, "status": "PENDING", "order_type": "LIMIT", "target_price": 3045.0, "sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "5003", sig_pend, chat_id=-1004369388188)
    asyncio.run(main._handle_trade_management_action("5099", -1004369388188, True, mgmt_tp2, "5003", -1004369388188, sig_pend))
    assert sig_pend["tp2_reached"] is True
    assert sig_pend["zone_expired"] is True
    assert sig_pend["pending_tickets"] == []
    assert sig_pend["status"] == "CLOSED"
    assert cancelled_pending_calls == [401, 402]


def test_per_layer_slot_dedup_cooldown_progress_cap_and_lot_cap(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    placed_orders = []
    next_ticket = [9000]

    def _fake_place_limit(symbol, direction, price, lot=0.01, sl=None, tp=None, comment="", exclude_tickets=None, allow_duplicate_price=False):
        next_ticket[0] += 1
        placed_orders.append((next_ticket[0], price, lot, sl, tp, comment))
        return next_ticket[0]

    monkeypatch.setattr(ex, "place_limit_order", _fake_place_limit)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)

    now = datetime.now(timezone.utc)
    recent_close = (now - timedelta(seconds=60)).isoformat()
    old_close = (now - timedelta(seconds=200)).isoformat()

    # L1 @ 3050 CLOSED (recent 60s), L2 @ 3045 CLOSED (old 200s), L3 @ 3040 OPEN, L4 @ 3035 PENDING
    sig = _make_zone_signal(
        market_tickets=[303],
        pending_tickets=[304],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": recent_close},
            "L2": {"ticket": 302, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3045.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "DYNAMIC_ATR_TRAIL_SL", "realized_pnl": 3.5, "closed_at": old_close},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "6001", sig, chat_id=-1004369388188)

    # 1. Price only at 3051.0 (< 50% progress toward TP1=3060 from L2=3045 -> 3052.5 needed): NO re-arm
    r1 = asyncio.run(main._maybe_rearm_zone_scalp_slots("6001", sig, SimpleNamespace(bid=3051.0, ask=3051.3), -1004369388188))
    assert r1["rearmed"] == []
    assert placed_orders == []

    # 2. Price at 3056.0 (>= 50% progress for both 3050 & 3045):
    #    - L2 @ 3045 (200s elapsed) re-arms once!
    #    - L1 @ 3050 (only 60s elapsed < 180s cooldown) is blocked by cooldown!
    #    - L3 @ 3040 (OPEN) & L4 @ 3035 (PENDING) are NEVER duplicated!
    r2 = asyncio.run(main._maybe_rearm_zone_scalp_slots("6001", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert len(r2["rearmed"]) == 1
    assert r2["rearmed"][0][0] == "L2"
    assert r2["rearmed"][0][2] == pytest.approx(3045.0)
    assert sig["zone_scalp_reentries"] == 1
    assert sig["layers"]["L2"]["status"] == "PENDING"
    assert 9001 in sig["pending_tickets"]

    # 3. Immediate re-check does NOT duplicate L2 @ 3045 (now PENDING), L3 @ 3040, or L4 @ 3035
    r3 = asyncio.run(main._maybe_rearm_zone_scalp_slots("6001", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert r3["rearmed"] == []

    # 4. Once L1's 180s cooldown clears, L1 @ 3050 re-arms (2nd reentry = max_reentries=2)
    sig["layers"]["L1"]["closed_at"] = old_close
    r4 = asyncio.run(main._maybe_rearm_zone_scalp_slots("6001", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert len(r4["rearmed"]) == 1
    assert r4["rearmed"][0][0] == "L1"
    assert r4["rearmed"][0][2] == pytest.approx(3050.0)
    assert sig["zone_scalp_reentries"] == 2

    # 5. Even if L2 closes again profitably after 200s, ZONE_SCALP_MAX_REENTRIES=2 blocks a 3rd re-entry!
    sig["layers"]["L2"]["status"] = "CLOSED"
    sig["layers"]["L2"]["closed_at"] = old_close
    sig["pending_tickets"] = [304, 9002]
    r5 = asyncio.run(main._maybe_rearm_zone_scalp_slots("6001", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert r5["rearmed"] == []

    # 6. Auto Lot Cap enforcement blocks re-arm when available_lots < slot_lot
    sig_cap = _make_zone_signal(
        market_tickets=[703],
        pending_tickets=[],
        layers={
            "L1": {"ticket": 701, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
            "L3": {"ticket": 703, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "6002", sig_cap, chat_id=-1004369388188)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", True)
    ex._dry_run_capital = 100.0
    monkeypatch.setattr(ex, "get_risk_exposure_status", lambda: {"available_lots": 0.0})
    r6 = asyncio.run(main._maybe_rearm_zone_scalp_slots("6002", sig_cap, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert r6["rearmed"] == []


def test_reconciler_keeps_zone_watching_on_profit_close_and_expires_on_initial_sl(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    ex._last_live_pos_query_ok = True
    ex._last_live_ord_query_ok = True

    cancelled = []
    monkeypatch.setattr(ex, "get_live_positions", lambda _s=None: [])
    monkeypatch.setattr(ex, "get_live_orders", lambda _s=None: [])
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled.append(t) or True)
    monkeypatch.setattr(ex, "invalidate_realized_pnl_cache", lambda: None)
    monkeypatch.setattr(ex, "get_account_financials", lambda: {"currency": "GBP", "formatted": ""})

    # Profit exit leaves 0 open / 0 pending -> status becomes ZONE_WATCHING (still returned by get_active_signals!)
    sig_win = _make_zone_signal(
        market_tickets=[801],
        pending_tickets=[],
        status="RUNNER_ACTIVE",
        layers={
            "L1": {"ticket": 801, "status": "OPEN", "order_type": "LIMIT", "target_price": 3050.0, "entry_price": 3050.0, "sl": 3055.0, "initial_sl": 3025.0, "tp": 3060.0, "lot": 0.01},
        },
    )
    sig_win["tp1_reached"] = True
    _seed_signal(sm, "7001", sig_win, chat_id=-1004369388188)

    async def _fake_acct_win(_s, _tickets):
        return 4.50, {801: {"profit": 4.50, "reason": "TP", "exit_price": 3059.5, "exit_deal_tickets": [91]}}

    monkeypatch.setattr(main, "_account_closed_tickets", _fake_acct_win)
    asyncio.run(main._reconcile_live_mt5_signals(sm.get_active_signals()))
    saved_win = sm.get_signal("7001", chat_id=-1004369388188)
    assert saved_win["status"] == "ZONE_WATCHING"
    assert saved_win["layers"]["L1"]["closed_at"]
    assert any(k == "-1004369388188:7001" or str(k).endswith(":7001") for k, _ in sm.get_active_signals())

    # INITIAL_SL exit -> sets sl_hit=True, zone_expired=True, sweeps remaining pending orders, marks CLOSED
    sm2 = _patch_main_runtime(monkeypatch, tmp_path / "sub", ex)
    monkeypatch.setattr(ex, "get_live_positions", lambda _s=None: [])
    monkeypatch.setattr(ex, "get_live_orders", lambda _s=None: [SimpleNamespace(ticket=802, symbol="XAUUSD.s")])
    sig_loss = _make_zone_signal(
        market_tickets=[801],
        pending_tickets=[802],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 801, "status": "OPEN", "order_type": "LIMIT", "target_price": 3050.0, "entry_price": 3050.0, "sl": 3025.0, "initial_sl": 3025.0, "tp": 3060.0, "lot": 0.01},
            "L2": {"ticket": 802, "status": "PENDING", "order_type": "LIMIT", "target_price": 3045.0, "sl": 3025.0, "initial_sl": 3025.0, "tp": 3060.0, "lot": 0.01},
        },
    )
    _seed_signal(sm2, "7002", sig_loss, chat_id=-1004369388188)

    async def _fake_acct_loss(_s, _tickets):
        return -19.25, {801: {"profit": -19.25, "reason": "SL", "exit_price": 3025.0, "exit_deal_tickets": [92]}}

    monkeypatch.setattr(main, "_account_closed_tickets", _fake_acct_loss)
    asyncio.run(main._reconcile_live_mt5_signals(sm2.get_active_signals()))
    saved_loss = sm2.get_signal("7002", chat_id=-1004369388188)
    assert saved_loss["sl_hit"] is True
    assert saved_loss["zone_expired"] is True
    assert saved_loss["pending_tickets"] == []
    assert saved_loss["status"] == "CLOSED"
    assert cancelled == [802]


def test_unentered_pending_zone_survives_tp1_until_tp2(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    cancelled = []
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled.append(t) or True)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    sig = _make_zone_signal(
        market_tickets=[],
        pending_tickets=[901, 902, 903, 904],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 901, "status": "PENDING", "order_type": "LIMIT", "target_price": 3050.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
            "L2": {"ticket": 902, "status": "PENDING", "order_type": "LIMIT", "target_price": 3045.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
            "L3": {"ticket": 903, "status": "PENDING", "order_type": "LIMIT", "target_price": 3040.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 904, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    sig["has_entered_zone"] = True
    sig["tp1_guard_armed"] = True
    _seed_signal(sm, "8001", sig, chat_id=-1004369388188)

    # Price taps TP1 (3060.5) before any limit filled -> pending orders MUST survive!
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3060.5, ask=3060.8))
    asyncio.run(main._process_pre_tp1_or_backstop_tick("-1004369388188:8001", sig))
    assert cancelled == []
    assert sig["tp1_reached"] is True
    assert sig["pending_tickets"] == [901, 902, 903, 904]
    assert sig["status"] != "CLOSED"

    # Price then hits TP2 (3070.5) -> pending orders cancel and signal closes
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3070.5, ask=3070.8))
    asyncio.run(main._process_pre_tp1_or_backstop_tick("-1004369388188:8001", sig))
    assert cancelled == [901, 902, 903, 904]
    assert sig["tp2_reached"] is True
    assert sig["zone_expired"] is True
    assert sig["pending_tickets"] == []
    assert sig["status"] == "CLOSED"


def test_sell_zone_reentry_and_never_rearm_losing_slot(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)

    placed_orders = []
    next_ticket = [9500]
    closed_market_calls = []
    cancelled_pending_calls = []

    def _fake_place_limit(symbol, direction, price, lot=0.01, sl=None, tp=None, comment="", exclude_tickets=None, allow_duplicate_price=False):
        next_ticket[0] += 1
        placed_orders.append((next_ticket[0], direction, price, sl, tp))
        return next_ticket[0]

    monkeypatch.setattr(ex, "place_limit_order", _fake_place_limit)
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_market_calls.append(t) or True)
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled_pending_calls.append(t) or True)

    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()
    sell_tps = {"TP1": 3025.0, "TP2": 3015.0, "TP3": 3005.0, "TP4": 2995.0, "TP5": 2985.0}
    sig = _make_zone_signal(
        tp_levels=sell_tps,
        sl=3060.0,
        market_tickets=[953],
        pending_tickets=[954],
        status="RUNNER_ACTIVE",
        layers={
            "L1": {"ticket": 951, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3035.0, "initial_sl": 3060.0, "lot": 0.01, "exit_reason_code": "INITIAL_SL", "realized_pnl": -25.0, "closed_at": old_close},
            "L2": {"ticket": 952, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3040.0, "initial_sl": 3060.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 10.0, "closed_at": old_close},
            "L3": {"ticket": 953, "status": "RUNNER", "order_type": "LIMIT", "target_price": 3045.0, "entry_price": 3045.0, "initial_sl": 3060.0, "lot": 0.01},
            "L4": {"ticket": 954, "status": "PENDING", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3060.0, "lot": 0.01},
        },
    )
    sig["direction"] = "SELL"
    sig["final_tp"] = 3025.50
    sig["zone"] = {"top": 3050.0, "bottom": 3035.0}
    _seed_signal(sm, "9001", sig, chat_id=-1004369388188)

    # Price drops to 3029.5 (>= 50% of 3040->3025=15 -> 3032.5):
    # - L1 closed at INITIAL_SL -> NEVER re-arms
    # - L2 closed in profit -> re-arms 1 SELL LIMIT @ 3040.0
    # - L3 (RUNNER) & L4 (PENDING) untouched
    r = asyncio.run(main._maybe_rearm_zone_scalp_slots("9001", sig, SimpleNamespace(bid=3029.2, ask=3029.5), -1004369388188))
    assert len(r["rearmed"]) == 1
    assert r["rearmed"][0][0] == "L2"
    assert placed_orders == [(9501, "SELL", 3040.0, 3060.0, 3025.5)]

    # Then price hits TP2 (3015.0): pending L2 (#9501) and L4 (#954) cancel, open L3 RUNNER (#953) NEVER closes!
    r_tp2 = asyncio.run(main._maybe_rearm_zone_scalp_slots("9001", sig, SimpleNamespace(bid=3014.7, ask=3015.0), -1004369388188))
    assert r_tp2["expired"] is True
    assert sig["tp2_reached"] is True
    assert sig["zone_expired"] is True
    assert set(cancelled_pending_calls) == {954, 9501}
    assert closed_market_calls == []
    assert sig["market_tickets"] == [953]
    assert sig["layers"]["L3"]["status"] == "RUNNER"
    assert sig["status"] != "CLOSED"


def test_full_multicycle_consolidation_to_tp2_tp3_stress(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    ex._dry_run_atr = 4.0
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))
    monkeypatch.setattr(ex, "modify_position_sltp", lambda *a, **kw: True)

    placed_orders = []
    next_ticket = [9000]
    closed_market_calls = []
    cancelled_pending_calls = []

    def _fake_place_limit(symbol, direction, price, lot=0.01, sl=None, tp=None, comment="", exclude_tickets=None, allow_duplicate_price=False):
        next_ticket[0] += 1
        placed_orders.append((next_ticket[0], price, sl, tp))
        return next_ticket[0]

    monkeypatch.setattr(ex, "place_limit_order", _fake_place_limit)
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_market_calls.append(t) or True)
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled_pending_calls.append(t) or True)

    now = datetime.now(timezone.utc)
    recent_close = (now - timedelta(seconds=90)).isoformat()
    old_close = (now - timedelta(seconds=240)).isoformat()

    sig = _make_zone_signal(
        market_tickets=[303],
        pending_tickets=[304],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": recent_close},
            "L2": {"ticket": 302, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3045.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 4.0, "closed_at": recent_close},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "sl": 3025.0, "initial_sl": 3025.0, "tp": 3060.0, "tp_stage": "TP1", "lot": 0.01, "remaining_lot": 0.01, "role": "CORE_RUNNER"},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "9101", sig, chat_id=-1004369388188)

    # 1) 50 oscillating ticks during cooldown (< 180s) -> ZERO re-arms
    for i in range(50):
        px = 3051.0 + (i % 9)  # 3051..3059
        res = asyncio.run(main._maybe_rearm_zone_scalp_slots("9101", sig, SimpleNamespace(bid=px, ask=px + 0.3), -1004369388188))
        assert res["rearmed"] == []
    assert placed_orders == []

    # 2) Cooldown elapses -> 20 ticks at 3056..3062 -> exactly 2 re-arms (L1 @ 3050, L2 @ 3045), L3 & L4 untouched
    sig["layers"]["L1"]["closed_at"] = old_close
    sig["layers"]["L2"]["closed_at"] = old_close
    for i in range(20):
        px = 3056.0 + (i % 7)  # 3056..3062
        asyncio.run(main._maybe_rearm_zone_scalp_slots("9101", sig, SimpleNamespace(bid=px, ask=px + 0.3), -1004369388188))
    assert sig["zone_scalp_reentries"] == 2
    assert len(placed_orders) == 2
    assert {p[1] for p in placed_orders} == {3050.0, 3045.0}

    # 3) Simulate L1 (#9001) & L2 (#9002) filling in MT5 alongside L3 (#303) while L4 (#304) stays PENDING
    sig["layers"]["L1"]["status"] = "OPEN"
    sig["layers"]["L1"]["entry_price"] = 3050.0
    sig["layers"]["L2"]["status"] = "OPEN"
    sig["layers"]["L2"]["entry_price"] = 3045.0
    sig["market_tickets"] = [9001, 9002, 303]
    sig["pending_tickets"] = [304]

    # 4) Drive ticks through TP1 (3060) -> TP2 (3070.5) -> TP3 (3080.5) via BOTH engines
    for px in (3060.5, 3065.0, 3070.5, 3075.0, 3080.5):
        t = SimpleNamespace(bid=px, ask=px + 0.3)
        ex.evaluate_dynamic_atr_trailing_stop(sig, tick=t)
        asyncio.run(main._maybe_rearm_zone_scalp_slots("9101", sig, t, -1004369388188))

    assert sig["tp2_reached"] is True
    assert sig["zone_expired"] is True
    assert sig["pending_tickets"] == []
    assert cancelled_pending_calls == [304]
    # CRITICAL: ZERO market positions closed; all 3 open positions stay OPEN!
    assert closed_market_calls == []
    assert sig["market_tickets"] == [9001, 9002, 303]
    assert all(sig["layers"][lk]["status"] == "OPEN" for lk in ("L1", "L2", "L3"))
    assert sig["status"] != "CLOSED"


def test_trailed_sl_above_entry_uses_initial_sl_or_skips_safely(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    placed = []
    monkeypatch.setattr(ex, "place_limit_order", lambda s, d, p, lot=0.01, sl=None, tp=None, *_args, **_kw: placed.append((p, sl, tp)) or 9601)
    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()

    # Case A: sig["sl"] was trailed to 3055.0 (above L1=3050.0!), but lv["initial_sl"]=3025.0 -> uses 3025.0 cleanly
    sig = _make_zone_signal(
        sl=3055.0,
        market_tickets=[303],
        pending_tickets=[],
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "lot": 0.01},
        },
    )
    sig["initial_sl"] = 3025.0
    _seed_signal(sm, "9201", sig, chat_id=-1004369388188)
    r = asyncio.run(main._maybe_rearm_zone_scalp_slots("9201", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert len(r["rearmed"]) == 1
    assert placed == [(3050.0, 3025.0, 3059.5)]

    # Case B: BOTH initial_sl fields missing and sig["sl"]=3055.0 (> slot=3050.0) -> safely skips instead of sending invalid SL
    placed.clear()
    sig_bad = _make_zone_signal(
        sl=3055.0,
        market_tickets=[303],
        pending_tickets=[],
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "lot": 0.01},
        },
    )
    sig_bad["initial_sl"] = None
    _seed_signal(sm, "9202", sig_bad, chat_id=-1004369388188)
    r2 = asyncio.run(main._maybe_rearm_zone_scalp_slots("9202", sig_bad, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert r2["rearmed"] == []
    assert placed == []


def test_btcusd_zone_valid_until_tp2_scaled_slots_and_tp2_protection(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    placed = []
    closed_market = []
    cancelled_pending = []
    monkeypatch.setattr(ex, "place_limit_order", lambda s, d, p, lot=0.01, sl=None, tp=None, *_args, **_kw: placed.append((s, d, p, sl, tp)) or 9701)
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_market.append(t) or True)
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled_pending.append(t) or True)

    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()
    btc_tps = {"TP1": 44500.0, "TP2": 45500.0, "TP3": 46500.0, "TP4": 47500.0, "TP5": 48500.0}
    sig = _make_zone_signal(
        tp_levels=btc_tps,
        sl=42000.0,
        market_tickets=[703],
        pending_tickets=[704],
        status="RUNNER_ACTIVE",
        layers={
            "L1": {"ticket": 701, "status": "CLOSED", "order_type": "LIMIT", "target_price": 43500.0, "initial_sl": 42000.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 10.0, "closed_at": old_close},
            "L3": {"ticket": 703, "status": "OPEN", "order_type": "LIMIT", "target_price": 43100.0, "entry_price": 43100.0, "initial_sl": 42000.0, "lot": 0.01},
            "L4": {"ticket": 704, "status": "PENDING", "order_type": "LIMIT", "target_price": 42900.0, "initial_sl": 42000.0, "lot": 0.01},
        },
    )
    sig["symbol"] = "BTCUSD"
    sig["final_tp"] = 44450.0  # 0.50 * 100.0 BTC scale
    sig["zone"] = {"top": 43500.0, "bottom": 42900.0}
    _seed_signal(sm, "9301", sig, chat_id=-1004369388188)

    # Progress >= 50% of 43500->44500 (=44000) -> re-arms L1 @ 43500 with BTC-scaled final_tp=44450
    r = asyncio.run(main._maybe_rearm_zone_scalp_slots("9301", sig, SimpleNamespace(bid=44100.0, ask=44115.0), -1004369388188))
    assert len(r["rearmed"]) == 1
    assert placed == [("BTCUSD", "BUY", 43500.0, 42000.0, 44450.0)]

    # Live price hits TP2 (45505) -> cancels pending L1 (#9701) and L4 (#704), keeps open L3 (#703) running!
    r2 = asyncio.run(main._maybe_rearm_zone_scalp_slots("9301", sig, SimpleNamespace(bid=45505.0, ask=45520.0), -1004369388188))
    assert r2["expired"] is True
    assert set(cancelled_pending) == {704, 9701}
    assert closed_market == []
    assert sig["market_tickets"] == [703]
    assert sig["status"] != "CLOSED"


def test_non_zone_market_signal_and_other_channel_isolated(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()

    sig_mkt = _make_zone_signal(
        chat_id=-1004369388188,
        market_tickets=[],
        pending_tickets=[],
        layers={"L1": {"ticket": 111, "status": "CLOSED", "target_price": 3050.0, "initial_sl": 3025.0, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close}},
    )
    sig_mkt["is_zone"] = False
    sig_mkt["is_zone_order"] = False
    assert main._is_zone_valid_until_tp2(sig_mkt) is False
    r1 = asyncio.run(main._maybe_rearm_zone_scalp_slots("9401", sig_mkt, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert r1 == {"expired": False, "rearmed": []}

    sig_other_ch = _make_zone_signal(
        chat_id=-1003712081715,
        market_tickets=[],
        pending_tickets=[],
        layers={"L1": {"ticket": 112, "status": "CLOSED", "target_price": 3050.0, "initial_sl": 3025.0, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close}},
    )
    assert main._is_zone_valid_until_tp2(sig_other_ch) is False
    r2 = asyncio.run(main._maybe_rearm_zone_scalp_slots("9402", sig_other_ch, SimpleNamespace(bid=3056.0, ask=3056.3), -1003712081715))
    assert r2 == {"expired": False, "rearmed": []}


def test_broker_rejection_corrupt_timestamp_and_idempotent_tp2_expiry(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))
    monkeypatch.setattr(ex, "place_limit_order", lambda *a, **kw: None)  # Simulate broker rejection

    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()
    sig = _make_zone_signal(
        market_tickets=[803],
        pending_tickets=[804],
        layers={
            "L1": {"ticket": 801, "status": "CLOSED", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": "not-a-date"},
            "L2": {"ticket": 802, "status": "CLOSED", "target_price": 3045.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
            "L3": {"ticket": 803, "status": "OPEN", "target_price": 3040.0, "entry_price": 3040.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 804, "status": "PENDING", "target_price": 3035.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "9501", sig, chat_id=-1004369388188)

    # Corrupt timestamp skipped safely, broker rejection leaves L2 CLOSED & reentries == 0
    r = asyncio.run(main._maybe_rearm_zone_scalp_slots("9501", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert r["rearmed"] == []
    assert sig["layers"]["L2"]["status"] == "CLOSED"
    assert sig.get("zone_scalp_reentries", 0) == 0

    # Idempotent TP2 expiry across 5 consecutive calls
    cancelled = []
    closed_mkt = []
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled.append(t) or True)
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_mkt.append(t) or True)
    for _ in range(5):
        res_exp = asyncio.run(main._maybe_rearm_zone_scalp_slots("9501", sig, SimpleNamespace(bid=3071.0, ask=3071.3), -1004369388188))
    assert cancelled == [804]
    assert closed_mkt == []
    assert sig["market_tickets"] == [803]
    assert sig["status"] != "CLOSED"


def test_runner_active_tick_tp2_cancels_pending_never_closes_runner(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    ex._dry_run_atr = 4.0
    cancelled = []
    closed_mkt = []
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3070.5, ask=3070.8))
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))
    monkeypatch.setattr(ex, "get_live_positions", lambda _s=None: [SimpleNamespace(ticket=303, symbol="XAUUSD.s", type=0, price_open=3040.0, sl=3055.0, tp=3080.0, volume=0.01, profit=30.5)])
    monkeypatch.setattr(ex, "modify_position_sltp", lambda *a, **kw: True)
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled.append(t) or True)
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_mkt.append(t) or True)

    sig = _make_zone_signal(
        market_tickets=[303],
        pending_tickets=[304],
        status="RUNNER_ACTIVE",
        layers={
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "sl": 3055.0, "initial_sl": 3025.0, "tp": 3070.0, "tp_stage": "TP2", "lot": 0.01, "remaining_lot": 0.01, "role": "CORE_RUNNER"},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    sig["tp1_reached"] = True
    sig["runner_tickets"] = [303]
    sig["runner_ticket"] = 303
    sig["runner_layers"] = ["L3"]
    sig["runner_layer"] = "L3"
    _seed_signal(sm, "9601", sig, chat_id=-1004369388188)

    asyncio.run(main._process_runner_active_tick("9601", sig))
    assert sig["tp2_reached"] is True
    assert sig["zone_expired"] is True
    assert cancelled == [304]
    assert sig["pending_tickets"] == []
    assert closed_mkt == []
    assert sig["market_tickets"] == [303]
    assert sig["status"] != "CLOSED"


def test_unentered_sell_limit_below_tp2_does_not_falsely_expire_before_entering_zone(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    cancelled = []
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled.append(t) or True)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    sig = _make_zone_signal(
        tp_levels={"TP1": 3857.0, "TP2": 3850.0, "TP3": 3840.0, "TP4": 3830.0, "TP5": 3820.0},
        sl=3880.0,
        market_tickets=[],
        pending_tickets=[601, 602, 603, 604],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 601, "status": "PENDING", "order_type": "LIMIT", "target_price": 3860.0, "sl": 3880.0, "initial_sl": 3880.0, "lot": 0.01},
            "L2": {"ticket": 602, "status": "PENDING", "order_type": "LIMIT", "target_price": 3863.33, "sl": 3880.0, "initial_sl": 3880.0, "lot": 0.01},
            "L3": {"ticket": 603, "status": "PENDING", "order_type": "LIMIT", "target_price": 3866.67, "sl": 3880.0, "initial_sl": 3880.0, "lot": 0.01},
            "L4": {"ticket": 604, "status": "PENDING", "order_type": "LIMIT", "target_price": 3870.0, "sl": 3880.0, "initial_sl": 3880.0, "lot": 0.01},
        },
    )
    sig["direction"] = "SELL"
    sig["final_tp"] = 3857.5
    sig["zone"] = {"top": 3870.0, "bottom": 3860.0}
    sig["has_entered_zone"] = False
    sig["tp1_guard_armed"] = False
    _seed_signal(sm, "9701", sig, chat_id=-1004369388188)

    # Price is 3839.4 (below TP2=3850!) BEFORE ever rallying to zone 3860-3870 -> must stay ACTIVE!
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3839.4, ask=3839.9))
    asyncio.run(main._process_pre_tp1_or_backstop_tick("-1004369388188:9701", sig))
    assert cancelled == []
    assert sig["pending_tickets"] == [601, 602, 603, 604]
    assert sig["status"] == "ACTIVE"

    # Now market rallies into zone bottom (bid >= 3860.0 -> arms guard), then drops to TP2 (3849.8) -> expires cleanly!
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3860.2, ask=3860.5))
    asyncio.run(main._process_pre_tp1_or_backstop_tick("-1004369388188:9701", sig))
    assert sig["has_entered_zone"] is True
    assert sig["pending_tickets"] == [601, 602, 603, 604]

    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3849.8, ask=3850.0))
    asyncio.run(main._process_pre_tp1_or_backstop_tick("-1004369388188:9701", sig))
    assert cancelled == [601, 602, 603, 604]
    assert sig["pending_tickets"] == []
    assert sig["tp2_reached"] is True
    assert sig["status"] == "CLOSED"


def test_restart_state_persistence_remembers_slots_and_prevents_duplicates(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    placed = []
    next_ticket = [9800]

    def _fake_place_limit(symbol, direction, price, lot=0.01, sl=None, tp=None, *_args, **_kw):
        next_ticket[0] += 1
        placed.append((next_ticket[0], price))
        return next_ticket[0]

    monkeypatch.setattr(ex, "place_limit_order", _fake_place_limit)
    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()
    tps = {"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0}
    sig = _make_zone_signal(
        tp_levels=tps,
        sl=3025.0,
        market_tickets=[303],
        pending_tickets=[304],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
            "L2": {"ticket": 302, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3045.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "DYNAMIC_ATR_TRAIL_SL", "realized_pnl": 3.5, "closed_at": old_close},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "9801", sig, chat_id=-1004369388188)

    # First run: re-arms L1 @ 3050 & L2 @ 3045; L3 @ 3040 & L4 @ 3035 untouched
    r1 = asyncio.run(main._maybe_rearm_zone_scalp_slots("9801", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert len(r1["rearmed"]) == 2
    assert placed == [(9801, 3050.0), (9802, 3045.0)]

    # Simulate full bot restart: reload state.json from disk into a fresh StateManager
    sm_restarted = StateManager(file_path=tmp_path / "state.json")
    monkeypatch.setattr(main, "state_mgr", sm_restarted)
    reloaded = sm_restarted.get_signal("9801", chat_id=-1004369388188)
    assert reloaded is not None
    assert reloaded["zone_scalp_reentries"] == 2
    assert reloaded["layers"]["L1"]["status"] == "PENDING"
    assert reloaded["layers"]["L2"]["status"] == "PENDING"
    assert reloaded["layers"]["L3"]["status"] == "OPEN"
    assert reloaded["layers"]["L4"]["status"] == "PENDING"

    # Tick after restart places ZERO duplicate orders
    placed.clear()
    r2 = asyncio.run(main._maybe_rearm_zone_scalp_slots("9801", reloaded, SimpleNamespace(bid=3058.0, ask=3058.3), -1004369388188))
    assert r2["rearmed"] == []
    assert placed == []


def test_price_outside_zone_never_chases_with_market_order(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    market_calls = []
    limit_calls = []
    monkeypatch.setattr(ex, "execute_market_order", lambda *a, **kw: market_calls.append(a) or 9999)
    monkeypatch.setattr(ex, "place_limit_order", lambda s, d, p, lot=0.01, sl=None, tp=None, *_args, **_kw: limit_calls.append((p, sl, tp)) or 9901)

    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()
    tps = {"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0}
    sig = _make_zone_signal(
        tp_levels=tps,
        sl=3025.0,
        market_tickets=[303],
        pending_tickets=[304],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "9901", sig, chat_id=-1004369388188)

    for px in (3058.0, 3065.0):
        asyncio.run(main._maybe_rearm_zone_scalp_slots("9901", sig, SimpleNamespace(bid=px, ask=px + 0.3), -1004369388188))

    assert market_calls == []
    assert limit_calls == [(3050.0, 3025.0, 3059.5)]


def test_broker_invalid_stops_10016_gap_backoff_no_spam(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    attempt_count = [0]

    def _reject_10016(*_args, **_kw):
        attempt_count[0] += 1
        ex.last_error = "retcode=10016 Invalid stops"
        return None

    monkeypatch.setattr(ex, "place_limit_order", _reject_10016)
    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()
    sig = _make_zone_signal(
        tp_levels={"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0},
        sl=3025.0,
        market_tickets=[303],
        pending_tickets=[304],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "10101", sig, chat_id=-1004369388188)

    # 10 consecutive 1s ticks after a 10016 gap rejection -> MUST only attempt ONCE (30s backoff, no retry spam!)
    for _ in range(10):
        res = asyncio.run(main._maybe_rearm_zone_scalp_slots("10101", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
        assert res["rearmed"] == []

    assert attempt_count[0] == 1
    assert sig.get("zone_scalp_reentries", 0) == 0
    assert sig["layers"]["L1"]["status"] == "CLOSED"
    assert float(sig["layers"]["L1"]["rearm_retry_after"]) > datetime.now(timezone.utc).timestamp()

    # Once backoff expires and broker accepts, it places cleanly and clears rearm_retry_after
    sig["layers"]["L1"]["rearm_retry_after"] = datetime.now(timezone.utc).timestamp() - 1.0
    monkeypatch.setattr(ex, "place_limit_order", lambda *_a, **_kw: 9951)
    res_ok = asyncio.run(main._maybe_rearm_zone_scalp_slots("10101", sig, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert len(res_ok["rearmed"]) == 1
    assert "rearm_retry_after" not in sig["layers"]["L1"]


def test_manual_mt5_close_near_entry_waits_for_progress_and_cooldown(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    ex._last_live_pos_query_ok = True
    ex._last_live_ord_query_ok = True
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))
    monkeypatch.setattr(ex, "invalidate_realized_pnl_cache", lambda: None)
    monkeypatch.setattr(ex, "get_account_financials", lambda: {"currency": "GBP", "formatted": ""})

    # Reconciler sees L1 (#301) manually closed on user's phone while L3 (#303) OPEN and L4 (#304) PENDING
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3051.0, ask=3051.3))
    monkeypatch.setattr(ex, "get_live_positions", lambda _s=None: [SimpleNamespace(ticket=303, symbol="XAUUSD.s")])
    monkeypatch.setattr(ex, "get_live_orders", lambda _s=None: [SimpleNamespace(ticket=304, symbol="XAUUSD.s")])

    async def _fake_acct_manual(_s, _tickets):
        return 1.20, {301: {"profit": 1.20, "reason": "MANUAL", "exit_price": 3051.2, "exit_deal_tickets": [901]}}

    monkeypatch.setattr(main, "_account_closed_tickets", _fake_acct_manual)

    sig = _make_zone_signal(
        tp_levels={"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0},
        sl=3025.0,
        market_tickets=[301, 303],
        pending_tickets=[304],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 301, "status": "OPEN", "order_type": "LIMIT", "target_price": 3050.0, "entry_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01},
            "L3": {"ticket": 303, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 304, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm, "10201", sig, chat_id=-1004369388188)

    asyncio.run(main._reconcile_live_mt5_signals(sm.get_active_signals()))
    saved = sm.get_signal("10201", chat_id=-1004369388188)
    assert saved["layers"]["L1"]["status"] == "CLOSED"
    assert saved["layers"]["L1"]["closed_at"]

    placed = []
    monkeypatch.setattr(ex, "place_limit_order", lambda s, d, p, *_a, **_kw: placed.append(p) or 9952)

    # 1) Hovering near 3051 (< 50% progress) AND cooldown active -> 0 re-arms
    asyncio.run(main._maybe_rearm_zone_scalp_slots("10201", saved, SimpleNamespace(bid=3051.0, ask=3051.3), -1004369388188))
    assert placed == []

    # 2) Price pulls to 3056 (>= 50%), but cooldown < 180s -> still 0 re-arms
    asyncio.run(main._maybe_rearm_zone_scalp_slots("10201", saved, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert placed == []

    # 3) Cooldown clears -> re-arms 1 LIMIT @ 3050.0
    saved["layers"]["L1"]["closed_at"] = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
    asyncio.run(main._maybe_rearm_zone_scalp_slots("10201", saved, SimpleNamespace(bid=3056.0, ask=3056.3), -1004369388188))
    assert placed == [3050.0]


def test_startup_reconcile_past_tp2_or_sl_sweeps_zombie_limits(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    ex._last_live_pos_query_ok = True
    ex._last_live_ord_query_ok = True

    cancelled = []
    closed_mkt = []
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled.append(t) or True)
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_mkt.append(t) or True)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    # Case A: Offline disconnect while all 4 limits resting; on reconnect price is past TP2 (3075.2)
    monkeypatch.setattr(ex, "get_live_positions", lambda _s=None: [])
    monkeypatch.setattr(ex, "get_live_orders", lambda _s=None: [SimpleNamespace(ticket=t, symbol="XAUUSD.s") for t in (401, 402, 403, 404)])
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3075.2, ask=3075.5))

    sig_tp2 = _make_zone_signal(
        tp_levels={"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0},
        sl=3025.0,
        market_tickets=[],
        pending_tickets=[401, 402, 403, 404],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 401, "status": "PENDING", "order_type": "LIMIT", "target_price": 3050.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
            "L2": {"ticket": 402, "status": "PENDING", "order_type": "LIMIT", "target_price": 3045.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
            "L3": {"ticket": 403, "status": "PENDING", "order_type": "LIMIT", "target_price": 3040.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 404, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    sig_tp2["has_entered_zone"] = True
    _seed_signal(sm, "10301", sig_tp2, chat_id=-1004369388188)

    asyncio.run(main._reconcile_live_mt5_signals(sm.get_active_signals()))
    saved_tp2 = sm.get_signal("10301", chat_id=-1004369388188)
    assert cancelled == [401, 402, 403, 404]
    assert saved_tp2["pending_tickets"] == []
    assert saved_tp2["status"] == "CLOSED"

    # Case B: Reconnect past TP2 with L3 (#403) OPEN and L4 (#404) PENDING -> ONLY pending #404 cancelled, L3 #403 stays OPEN!
    cancelled.clear()
    sm2 = _patch_main_runtime(monkeypatch, tmp_path / "b", ex)
    monkeypatch.setattr(ex, "get_live_positions", lambda _s=None: [SimpleNamespace(ticket=403, symbol="XAUUSD.s", type=0, price_open=3040.0, sl=3055.0, tp=3095.0, volume=0.01, profit=35.2)])
    monkeypatch.setattr(ex, "get_live_orders", lambda _s=None: [SimpleNamespace(ticket=404, symbol="XAUUSD.s")])
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3075.2, ask=3075.5))
    sig_open = _make_zone_signal(
        tp_levels={"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0},
        sl=3025.0,
        market_tickets=[403],
        pending_tickets=[404],
        status="RUNNER_ACTIVE",
        layers={
            "L3": {"ticket": 403, "status": "OPEN", "order_type": "LIMIT", "target_price": 3040.0, "entry_price": 3040.0, "sl": 3055.0, "initial_sl": 3025.0, "lot": 0.01},
            "L4": {"ticket": 404, "status": "PENDING", "order_type": "LIMIT", "target_price": 3035.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    _seed_signal(sm2, "10302", sig_open, chat_id=-1004369388188)

    asyncio.run(main._reconcile_live_mt5_signals(sm2.get_active_signals()))
    saved_open = sm2.get_signal("10302", chat_id=-1004369388188)
    assert cancelled == [404]
    assert closed_mkt == []
    assert saved_open["pending_tickets"] == []
    assert saved_open["market_tickets"] == [403]
    assert saved_open["status"] != "CLOSED"

    # Case C: Reconnect past SL (3024.8) with all pending -> cancels all & marks CLOSED
    cancelled.clear()
    sm3 = _patch_main_runtime(monkeypatch, tmp_path / "c", ex)
    monkeypatch.setattr(ex, "get_live_positions", lambda _s=None: [])
    monkeypatch.setattr(ex, "get_live_orders", lambda _s=None: [SimpleNamespace(ticket=501, symbol="XAUUSD.s"), SimpleNamespace(ticket=502, symbol="XAUUSD.s")])
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3024.5, ask=3024.8))
    sig_sl = _make_zone_signal(
        tp_levels={"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0},
        sl=3025.0,
        market_tickets=[],
        pending_tickets=[501, 502],
        status="ACTIVE",
        layers={
            "L1": {"ticket": 501, "status": "PENDING", "order_type": "LIMIT", "target_price": 3050.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
            "L2": {"ticket": 502, "status": "PENDING", "order_type": "LIMIT", "target_price": 3045.0, "sl": 3025.0, "initial_sl": 3025.0, "lot": 0.01},
        },
    )
    sig_sl["has_entered_zone"] = True
    _seed_signal(sm3, "10303", sig_sl, chat_id=-1004369388188)

    asyncio.run(main._reconcile_live_mt5_signals(sm3.get_active_signals()))
    saved_sl = sm3.get_signal("10303", chat_id=-1004369388188)
    assert cancelled == [501, 502]
    assert saved_sl["pending_tickets"] == []
    assert saved_sl["status"] == "CLOSED"


def test_full_sell_signal_mirror_4layer_rearm_and_tp2_sweep(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    placed = []
    cancelled = []
    closed_mkt = []
    nxt = [8800]

    def _place_sell(_s, d, p, lot=0.01, sl=None, tp=None, *_a, **_kw):
        nxt[0] += 1
        placed.append((nxt[0], d, p, sl, tp))
        return nxt[0]

    monkeypatch.setattr(ex, "place_limit_order", _place_sell)
    monkeypatch.setattr(ex, "cancel_pending_order", lambda t: cancelled.append(t) or True)
    monkeypatch.setattr(ex, "close_market_position", lambda t, **_kw: closed_mkt.append(t) or True)

    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()
    sell_tps = {"TP1": 3025.0, "TP2": 3010.0, "TP3": 2995.0, "TP4": 2980.0, "TP5": 2965.0}
    sig = _make_zone_signal(
        tp_levels=sell_tps,
        sl=3060.0,
        market_tickets=[703],
        pending_tickets=[704],
        status="RUNNER_ACTIVE",
        layers={
            "L1": {"ticket": 701, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3035.0, "initial_sl": 3060.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 10.0, "closed_at": old_close},
            "L2": {"ticket": 702, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3040.0, "initial_sl": 3060.0, "lot": 0.01, "exit_reason_code": "DYNAMIC_ATR_TRAIL_SL", "realized_pnl": 6.0, "closed_at": old_close},
            "L3": {"ticket": 703, "status": "OPEN", "order_type": "LIMIT", "target_price": 3045.0, "entry_price": 3045.0, "initial_sl": 3060.0, "lot": 0.01},
            "L4": {"ticket": 704, "status": "PENDING", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3060.0, "lot": 0.01},
        },
    )
    sig["direction"] = "SELL"
    sig["final_tp"] = 3025.5
    sig["zone"] = {"top": 3050.0, "bottom": 3035.0}
    _seed_signal(sm, "10401", sig, chat_id=-1004369388188)

    # Progress < 50% (ask=3033.0 -> only 2/10=20% from 3035 to 3025) -> 0 re-arms
    r_low = asyncio.run(main._maybe_rearm_zone_scalp_slots("10401", sig, SimpleNamespace(bid=3032.7, ask=3033.0), -1004369388188))
    assert r_low["rearmed"] == []

    # Progress >= 50% for both 3035 (<=3030) and 3040 (<=3032.5) at ask=3029.5 -> re-arms L1 & L2 ONLY!
    r_ok = asyncio.run(main._maybe_rearm_zone_scalp_slots("10401", sig, SimpleNamespace(bid=3029.2, ask=3029.5), -1004369388188))
    assert len(r_ok["rearmed"]) == 2
    assert [(x[1], x[2]) for x in placed] == [("SELL", 3035.0), ("SELL", 3040.0)]

    # Price drops to TP2 (3010.0) -> cancels L4 (#704) & re-armed L1/L2 (#8801, #8802), L3 (#703) stays OPEN!
    r_tp2 = asyncio.run(main._maybe_rearm_zone_scalp_slots("10401", sig, SimpleNamespace(bid=3009.7, ask=3010.0), -1004369388188))
    assert r_tp2["expired"] is True
    assert set(cancelled) == {704, 8801, 8802}
    assert closed_mkt == []
    assert sig["market_tickets"] == [703]
    assert sig["status"] != "CLOSED"


def test_concurrent_signals_same_channel_isolated(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    placed = []
    nxt = [7700]

    def _place(_s, d, p, *_a, **_kw):
        nxt[0] += 1
        placed.append((nxt[0], p))
        return nxt[0]

    monkeypatch.setattr(ex, "place_limit_order", _place)
    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()

    # Signal 1 already exhausted ZONE_SCALP_MAX_REENTRIES=2
    sig1 = _make_zone_signal(
        tp_levels={"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0},
        sl=3025.0,
        market_tickets=[],
        pending_tickets=[],
        status="ZONE_WATCHING",
        layers={
            "L1": {"ticket": 11, "status": "CLOSED", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
        },
    )
    sig1["zone_scalp_reentries"] = 2

    # Signal 2 in the SAME channel has 0 re-entries used and its own closed L1 @ 3090
    sig2 = _make_zone_signal(
        tp_levels={"TP1": 3100.0, "TP2": 3115.0, "TP3": 3125.0, "TP4": 3135.0, "TP5": 3145.0},
        sl=3065.0,
        market_tickets=[],
        pending_tickets=[],
        status="ZONE_WATCHING",
        layers={
            "L1": {"ticket": 21, "status": "CLOSED", "target_price": 3090.0, "initial_sl": 3065.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
        },
    )
    sig2["zone"] = {"top": 3090.0, "bottom": 3075.0}
    _seed_signal(sm, "10501", sig1, chat_id=-1004369388188)
    _seed_signal(sm, "10502", sig2, chat_id=-1004369388188)

    r1 = asyncio.run(main._maybe_rearm_zone_scalp_slots("10501", sig1, SimpleNamespace(bid=3096.0, ask=3096.3), -1004369388188))
    r2 = asyncio.run(main._maybe_rearm_zone_scalp_slots("10502", sig2, SimpleNamespace(bid=3096.0, ask=3096.3), -1004369388188))

    assert r1["rearmed"] == []
    assert len(r2["rearmed"]) == 1
    assert placed == [(7701, 3090.0)]
    assert sig1["zone_scalp_reentries"] == 2
    assert sig2["zone_scalp_reentries"] == 1


def test_signal_edit_mid_consolidation_zone_watching_updates_targets_no_duplicates(monkeypatch, tmp_path):
    ex = MT5Executor(dry_run=True)
    sm = _patch_main_runtime(monkeypatch, tmp_path, ex)
    monkeypatch.setattr(ex, "get_tick", lambda _s: SimpleNamespace(bid=3056.0, ask=3056.3))
    monkeypatch.setattr(ex, "get_pip_size", lambda _s: 0.10)
    monkeypatch.setattr(ex, "get_symbol_info", lambda _s: SimpleNamespace(digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0))

    placed_orders = []
    monkeypatch.setattr(ex, "place_limit_order", lambda *a, **kw: placed_orders.append(a) or 999)
    monkeypatch.setattr(ex, "execute_4layer_zone", lambda *a, **kw: placed_orders.append(a) or ([], [], {}))

    old_close = (datetime.now(timezone.utc) - timedelta(seconds=240)).isoformat()
    sig = _make_zone_signal(
        tp_levels={"TP1": 3060.0, "TP2": 3075.0, "TP3": 3085.0, "TP4": 3095.0, "TP5": 3105.0},
        sl=3025.0,
        market_tickets=[],
        pending_tickets=[],
        status="ZONE_WATCHING",
        layers={
            "L1": {"ticket": 301, "status": "CLOSED", "order_type": "LIMIT", "target_price": 3050.0, "initial_sl": 3025.0, "lot": 0.01, "exit_reason_code": "TP1_BANK", "realized_pnl": 5.0, "closed_at": old_close},
        },
    )
    sig["raw_text"] = "BUY 3050-3035\nSL 3025\nTP1 3060\nTP2 3075"
    _seed_signal(sm, 10601, sig, chat_id=-1004369388188)

    edit_ev = SimpleNamespace(
        chat_id=-1004369388188,
        message=SimpleNamespace(
            id=10601,
            message="BUY 3050-3035\nSL 3022\nTP1 3060\nTP2 3082",
            reply_to=None,
            forward=None,
            date=datetime.now(timezone.utc),
            edit_date=datetime.now(timezone.utc),
        ),
    )
    asyncio.run(main._handle_message_edited_unlocked(edit_ev))

    updated_sig = sm.get_signal(10601, chat_id=-1004369388188)
    assert updated_sig["status"] == "ZONE_WATCHING"
    assert updated_sig["tp_levels"]["TP2"] == pytest.approx(3082.0)
    assert updated_sig["sl"] == pytest.approx(3022.0)
    assert updated_sig["initial_sl"] == pytest.approx(3022.0)
    assert updated_sig["layers"]["L1"]["initial_sl"] == pytest.approx(3022.0)
    assert placed_orders == []


def test_parse_multiline_tp_levels_block_for_sniper_signal():
    """Verify 'TP LEVELS' multiline bare-price block (e.g. Msg 13813) extracts TP1..TP5."""
    import parser

    text = (
        "BUY.\n\n"
        "ZONE 3802-3792\n"
        "SL 3780\n\n"
        "TP LEVELS\n"
        "3805\n"
        "3812\n"
        "3825\n"
        "3835\n"
        "3845\n"
        "3870\n"
        "OPEN"
    )
    parsed = parser.parse_message(text, message_id=13813, live_price=3803.36)
    assert parsed is not None
    assert parsed["direction"] == "BUY"
    assert parsed["sl"] == pytest.approx(3780.0)
    assert parsed["raw_tp1"] == pytest.approx(3805.0)
    assert parsed["raw_tp2"] == pytest.approx(3812.0)
    assert parsed["tp_levels"] == {
        "TP1": 3805.0,
        "TP2": 3812.0,
        "TP3": 3825.0,
        "TP4": 3835.0,
        "TP5": 3845.0,
    }
