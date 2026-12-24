"""The entry blackout window and the balance-based auto lot sizing.

Both ship OFF and are switched on/off from Saved Messages:
  /blackout on|off      -> ENTRY_BLACKOUT_ENABLED (blocks new entries in a UTC window)
  /autoadjust on|off    -> AUTO_ADJUST_LOTS_TO_BALANCE (scales the ladder to the balance)
"""
from __future__ import annotations

import pytest

import config
import main
import risk_controls


def test_the_blackout_ships_off(shipped_config):
    assert config.ENTRY_BLACKOUT_ENABLED is False
    assert config.AUTO_ADJUST_LOTS_TO_BALANCE is False


def test_the_blackout_command_toggles_the_window():
    cfg = config
    changed, reply = risk_controls.apply_blackout_command(cfg, "")
    assert changed is False
    assert "OFF" in reply

    changed, reply = risk_controls.apply_blackout_command(cfg, "on")
    assert changed is True
    assert cfg.ENTRY_BLACKOUT_ENABLED is True
    assert "ON" in reply

    changed, reply = risk_controls.apply_blackout_command(cfg, "off")
    assert changed is True
    assert cfg.ENTRY_BLACKOUT_ENABLED is False
    assert "OFF" in reply

    changed, reply = risk_controls.apply_blackout_command(cfg, "bogus")
    assert changed is False
    assert "Usage" in reply


def test_the_auto_adjust_command_toggles_the_balance_sizing():
    cfg = config
    changed, reply = risk_controls.apply_auto_adjust_command(cfg, "")
    assert changed is False
    assert "OFF" in reply

    changed, reply = risk_controls.apply_auto_adjust_command(cfg, "on")
    assert changed is True
    assert cfg.AUTO_ADJUST_LOTS_TO_BALANCE is True
    assert "ON" in reply

    changed, reply = risk_controls.apply_auto_adjust_command(cfg, "off")
    assert changed is True
    assert cfg.AUTO_ADJUST_LOTS_TO_BALANCE is False
    assert "OFF" in reply

    changed, reply = risk_controls.apply_auto_adjust_command(cfg, "nonsense")
    assert changed is False
    assert "Usage" in reply


@pytest.mark.asyncio
async def test_the_blackout_command_is_reachable_from_saved_messages(tmp_path, monkeypatch):
    from tests.test_copier_scenarios import MockTelethonEvent
    from tests.test_unlimited_defaults_and_saved_controls import _reset_main_for_test

    _reset_main_for_test(tmp_path, "blackout_cmd", balance=100.0)
    monkeypatch.setattr(config, "ENTRY_BLACKOUT_ENABLED", False, raising=False)

    evt_on = MockTelethonEvent(msg_id=91001, text="/blackout on", chat_id="me")
    await main.handle_saved_messages_command(evt_on)
    assert config.ENTRY_BLACKOUT_ENABLED is True
    assert any("Blackout" in r for r in evt_on.replies)

    evt_off = MockTelethonEvent(msg_id=91002, text="/blackout off", chat_id="me")
    await main.handle_saved_messages_command(evt_off)
    assert config.ENTRY_BLACKOUT_ENABLED is False
    assert any("Blackout" in r for r in evt_off.replies)


@pytest.mark.asyncio
async def test_the_auto_adjust_command_is_reachable_from_saved_messages(tmp_path, monkeypatch):
    from tests.test_copier_scenarios import MockTelethonEvent
    from tests.test_unlimited_defaults_and_saved_controls import _reset_main_for_test

    _reset_main_for_test(tmp_path, "autoadjust_cmd", balance=100.0)
    monkeypatch.setattr(config, "AUTO_ADJUST_LOTS_TO_BALANCE", False, raising=False)

    evt_on = MockTelethonEvent(msg_id=91003, text="/autoadjust on", chat_id="me")
    await main.handle_saved_messages_command(evt_on)
    assert config.AUTO_ADJUST_LOTS_TO_BALANCE is True
    assert any("Auto Balance Lot Sizing" in r for r in evt_on.replies)

    evt_off = MockTelethonEvent(msg_id=91004, text="/autoadjust off", chat_id="me")
    await main.handle_saved_messages_command(evt_off)
    assert config.AUTO_ADJUST_LOTS_TO_BALANCE is False
    assert any("Auto Balance Lot Sizing" in r for r in evt_off.replies)


def test_the_blackout_window_is_reported(monkeypatch):
    monkeypatch.setattr(config, "ENTRY_BLACKOUT_UTC_START_HOUR", 1, raising=False)
    monkeypatch.setattr(config, "ENTRY_BLACKOUT_UTC_END_HOUR", 3, raising=False)
    _, reply = risk_controls.apply_blackout_command(config, "")
    assert "01:00-03:00 UTC" in reply


def test_subset_and_market_stub_do_not_bypass_auto_adjust(monkeypatch):
    """Regression: max_layers=1 / subset execution must obey AUTO_ADJUST_LOTS_TO_BALANCE
    instead of pulling stale L1 from BASE_LAYER_LOTS (root cause of Msg 10958 0.10 lot).
    """
    from mt5_executor import MT5Executor, ZoneInfo

    monkeypatch.setattr(config, "BASE_LAYER_LOTS", [0.10, 0.01, 0.01, 0.03])
    monkeypatch.setattr(config, "AUTO_ADJUST_LOTS_TO_BALANCE", True)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)

    ex = MT5Executor(dry_run=True)
    ex.connect()
    ex._dry_run_capital = 46.38  # £46.38 -> dynamic L1 = 0.01

    mkt_tix, _, mkt_layers = ex.execute_4layer_market("XAUUSD.s", "BUY", max_layers=1)
    assert len(mkt_tix) == 1
    assert list(mkt_layers.keys()) == ["L1"]
    assert mkt_layers["L1"]["lot"] == pytest.approx(0.01)

    zone_tix, zone_pend, zone_layers = ex.execute_4layer_zone(
        "XAUUSD.s",
        "BUY",
        ZoneInfo(top=2650.0, mid=2645.0, bottom=2640.0),
        sl=2630.0,
        final_tp=2660.0,
        max_layers=2,
    )
    assert len(mkt_tix) == 1
    assert len(zone_tix) + len(zone_pend) == 2
    assert [zone_layers[k]["lot"] for k in ("L1", "L2")] == [0.01, 0.01]


def test_shipped_flat_0_01_ladder_places_0_01_on_all_four_layers(shipped_config):
    """With shipped defaults (AUTO_ADJUST=False, BASE_LAYER_LOTS=[0.01]*4), L1..L4 all get 0.01."""
    from mt5_executor import MT5Executor, ZoneInfo

    assert shipped_config.BASE_LAYER_LOTS == [0.01, 0.01, 0.01, 0.01]
    assert shipped_config.AUTO_ADJUST_LOTS_TO_BALANCE is False

    ex = MT5Executor(dry_run=True)
    ex.connect()
    ex._dry_run_capital = 50.0

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
        alloc, warn = ex.allocate_4layer_lots("XAUUSD.s")
        assert warn is None
        assert alloc == [0.01, 0.01, 0.01, 0.01]

        _, _, layers = ex.execute_4layer_zone(
            "XAUUSD.s",
            "BUY",
            ZoneInfo(top=2650.0, mid=2645.0, bottom=2640.0),
            sl=2630.0,
            final_tp=2660.0,
        )
        assert [layers[k]["lot"] for k in ("L1", "L2", "L3", "L4")] == [0.01, 0.01, 0.01, 0.01]


def test_cap_trades_to_lot_cap_scales_trade_count_by_balance(monkeypatch):
    """When CAP_TRADES_TO_LOT_CAP is enabled, order count per signal is capped to fit the Risk Guide lot cap."""
    monkeypatch.setattr(config, "LOT_CAP_INCLUDE_PENDING", False)  # earlier active-only policy
    from mt5_executor import MT5Executor, ZoneInfo

    monkeypatch.setattr(config, "AUTO_ADJUST_LOTS_TO_BALANCE", True)
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", True)
    monkeypatch.setattr(config, "CAP_TRADES_TO_LOT_CAP", True)

    ex = MT5Executor(dry_run=True)
    ex.connect()

    # £24 -> high_risk_lots=0.01 -> max 1 trade (L1=0.01)
    ex._dry_run_capital = 24.0
    _, _, layers_24 = ex.execute_4layer_zone(
        "XAUUSD.s", "BUY", ZoneInfo(top=2650.0, mid=2645.0, bottom=2640.0), sl=2630.0, final_tp=2660.0
    )
    assert list(layers_24.keys()) == ["L1"]
    assert layers_24["L1"]["lot"] == 0.01

    # £100 -> high_risk_lots=0.02 -> max 2 trades (L1..L2=0.01 each, 0.02 total)
    ex._dry_run_pending_orders.clear()
    ex._dry_run_pending_ticket_lots.clear()
    ex._dry_run_capital = 100.0
    _, _, layers_50 = ex.execute_4layer_zone(
        "XAUUSD.s", "BUY", ZoneInfo(top=2650.0, mid=2645.0, bottom=2640.0), sl=2630.0, final_tp=2660.0
    )
    assert list(layers_50.keys()) == ["L1", "L2"]
    assert [layers_50[k]["lot"] for k in ("L1", "L2")] == [0.01, 0.01]

    # Active trade at cap (0.01/0.01 on £24) still allows placing a pending LIMIT L1=0.01,
    # while blocking new MARKET entries.
    ex._dry_run_pending_orders.clear()
    ex._dry_run_pending_ticket_lots.clear()
    ex._dry_run_capital = 24.0
    ex._dry_run_ticket_lots = {999: 0.01}
    mk_lim, pd_lim, layers_lim = ex.execute_4layer_zone(
        "XAUUSD.s", "BUY", ZoneInfo(top=2640.0, mid=2635.0, bottom=2630.0), sl=2620.0, final_tp=2650.0
    )
    assert mk_lim == []
    assert len(pd_lim) == 1
    assert list(layers_lim.keys()) == ["L1"]
    assert layers_lim["L1"]["lot"] == 0.01

    # £100 with 0.01 already open -> 0.01 remaining -> max 1 trade (L1)
    ex._dry_run_pending_orders.clear()
    ex._dry_run_pending_ticket_lots.clear()
    ex._dry_run_ticket_lots = {101: 0.01}
    _, _, layers_50_rem = ex.execute_4layer_zone(
        "XAUUSD.s", "BUY", ZoneInfo(top=2650.0, mid=2645.0, bottom=2640.0), sl=2630.0, final_tp=2660.0
    )
    assert list(layers_50_rem.keys()) == ["L1"]

    # £200 -> high_risk_lots=0.04 -> all 4 trades ([0.01, 0.01, 0.01, 0.01]) fit
    ex._dry_run_pending_orders.clear()
    ex._dry_run_pending_ticket_lots.clear()
    ex._dry_run_ticket_lots = {}
    ex._dry_run_capital = 200.0
    _, _, layers_100 = ex.execute_4layer_zone(
        "XAUUSD.s", "BUY", ZoneInfo(top=2650.0, mid=2645.0, bottom=2640.0), sl=2630.0, final_tp=2660.0
    )
    assert list(layers_100.keys()) == ["L1", "L2", "L3", "L4"]
    assert [layers_100[k]["lot"] for k in ("L1", "L2", "L3", "L4")] == [0.01, 0.01, 0.01, 0.01]


@pytest.mark.asyncio
async def test_manual_human_positions_get_30pip_be_and_atr_trailing(monkeypatch):
    """Manual human trades (magic=0) auto-set SL/TP and receive 30-pip BE + Dynamic ATR SL & TP trailing."""
    from types import SimpleNamespace
    from mt5_executor import MT5Executor

    monkeypatch.setattr(config, "MANAGE_MANUAL_TRADES_ATR", True)
    monkeypatch.setattr(config, "DYNAMIC_ATR_TRAIL_ENABLED", True)
    monkeypatch.setattr(config, "DYNAMIC_ATR_AUTO_BE_ENABLED", True)
    monkeypatch.setattr(config, "DYNAMIC_ATR_AUTO_BE_PIPS", 30.0)
    monkeypatch.setattr(config, "DYNAMIC_ATR_TP_TRAIL_ENABLED", True)
    monkeypatch.setattr(config, "DYNAMIC_ATR_SLTP_ENABLED", True)

    ex = MT5Executor(dry_run=True)
    ex.connect()
    ex._dry_run_ticket_lots = {777001: 0.0}
    pos = SimpleNamespace(
        ticket=888001,
        magic=0,
        symbol="XAUUSD.s",
        type=0,  # BUY
        price_open=2650.0,
        sl=0.0,
        tp=0.0,
        volume=0.01,
    )
    ex._dry_run_manual_positions = [pos]

    modified_calls = []

    def _rec_mod(ticket, sl=None, tp=None):
        modified_calls.append((ticket, sl, tp))
        if sl is not None:
            pos.sl = sl
        if tp is not None:
            pos.tp = tp
        ex.last_modify_result = {"retcode": 10009, "applied_sl": sl, "applied_tp": tp}
        return True

    monkeypatch.setattr(ex, "modify_position_sltp", _rec_mod)
    monkeypatch.setattr(ex, "get_atr", lambda *a, **k: 2.0)
    tick_ref = {"bid": 2650.2, "ask": 2650.4}
    monkeypatch.setattr(ex, "get_tick", lambda *a, **k: SimpleNamespace(bid=tick_ref["bid"], ask=tick_ref["ask"], time=0))
    monkeypatch.setattr(main, "executor", ex)
    main._manual_atr_states.clear()

    # Tick 1 at entry: auto-sets initial SL & TP1
    await main._process_manual_positions_atr_tick()
    assert 888001 in main._manual_atr_states
    assert pos.sl > 0.0 and pos.sl < 2650.0
    assert pos.tp > 2650.0
    assert main._manual_atr_states[888001]["tp_levels"].get("TP2", 0.0) > pos.tp

    # Tick 2 at +4.00 ($40 pips, approaching TP1): 30-pip BE/ATR SL moves >= entry AND TP lifts toward TP2
    tp1_initial = pos.tp
    tick_ref["bid"] = max(2654.0, tp1_initial - 0.3)
    tick_ref["ask"] = tick_ref["bid"] + 0.2
    await main._process_manual_positions_atr_tick()
    assert pos.sl >= 2650.0
    assert pos.tp > tp1_initial

    # When manual trade closes, state entry is pruned
    ex._dry_run_manual_positions = []
    await main._process_manual_positions_atr_tick()
    assert 888001 not in main._manual_atr_states
