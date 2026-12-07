from types import SimpleNamespace

import pytest

import config
from dynamic_risk import read_dynamic_risk_policy, scale_dynamic_risk_policy
from mt5_executor import MT5Executor
from parser import finalize_signal_sanity, parse_message


def test_parse_btcusd_sell_now_signal():
    text = (
        "Sell btc usd now\n\n"
        "Tp 42500\n"
        "Tp 41500\n"
        "Tp 40000\n\n"
        "Sl 44700"
    )
    parsed = parse_message(text, message_id=99001, live_price=43130.0)
    assert parsed is not None
    finalized = finalize_signal_sanity(parsed, live_price=43130.0, log_output=False)
    assert finalized is not None
    assert finalized.symbol == "BTCUSD"
    assert finalized.direction == "SELL"
    assert finalized.is_instant_now is True
    assert finalized.sl == pytest.approx(44700.0)
    assert finalized.sl_valid is True
    assert finalized.raw_tp1 == pytest.approx(42500.0)
    assert finalized.raw_tp2 == pytest.approx(41500.0)
    assert finalized.raw_tp3 == pytest.approx(40000.0)
    assert finalized.tp_levels["TP4"] == pytest.approx(39000.0)
    assert finalized.final_tp == pytest.approx(42500.0 + config.TP_FRONT_RUN_OFFSET * 100.0)
    assert finalized.proximity_close_price == pytest.approx(
        42500.0 + config.TP1_CLOSE_PROXIMITY_PIPS * 10.0
    )


def test_btcusd_pip_size_and_spread_spike():
    ex = MT5Executor(dry_run=True)
    assert ex.get_pip_size("BTCUSD") == pytest.approx(10.0)
    assert ex.get_pip_size("XAUUSD.s") == pytest.approx(0.10)

    normal_btc_tick = SimpleNamespace(bid=43128.94, ask=43146.05)
    is_spike, spread, eff_max = ex.check_spread_spike("BTCUSD", normal_btc_tick)
    assert is_spike is False
    assert spread == pytest.approx(17.11)
    assert eff_max >= 80.0

    wide_btc_tick = SimpleNamespace(bid=43000.0, ask=43160.0)
    is_spike_wide, _, _ = ex.check_spread_spike("BTCUSD", wide_btc_tick)
    assert is_spike_wide is True


def test_scale_dynamic_risk_policy_and_btcusd_trailing(monkeypatch):
    monkeypatch.setattr(config, "DYNAMIC_ATR_BE_LOCK_ENABLED", True)
    monkeypatch.setattr(config, "BE_AFTER_TP1", True)
    monkeypatch.setattr(config, "DYNAMIC_ATR_TRAIL_MIN_ACTIVATION_DOLLARS", 0.0)
    monkeypatch.setattr(config, "DYNAMIC_ATR_TRAIL_ACTIVATION_CEILING_DOLLARS", 4.0)
    base_pol = read_dynamic_risk_policy(config)
    btc_pol = scale_dynamic_risk_policy(base_pol, 100.0)
    assert btc_pol.trail_min_dollars == pytest.approx(base_pol.trail_min_dollars * 100.0)
    assert btc_pol.trail_extended_max_dollars == pytest.approx(base_pol.trail_extended_max_dollars * 100.0)
    assert btc_pol.trail_extended_mfe_dollars == pytest.approx(base_pol.trail_extended_mfe_dollars * 100.0)

    ex = MT5Executor(dry_run=True)
    ex._dry_run_atr = 512.0
    btc_tick = SimpleNamespace(bid=42500.0, ask=42515.0)
    ex.get_tick = lambda _sym: btc_tick
    ex.get_symbol_info = lambda _sym: SimpleNamespace(
        digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0
    )

    sig = {
        "symbol": "BTCUSD",
        "direction": "SELL",
        "status": "ACTIVE",
        "tp_levels": {"TP1": 42500.0, "TP2": 41500.0, "TP3": 40000.0},
        "layers": {
            "L1": {
                "ticket": 55501,
                "status": "OPEN",
                "entry_price": 43130.0,
                "sl": 44700.0,
                "initial_sl": 44700.0,
                "tp": 42550.0,
                "lot": 0.01,
                "remaining_lot": 0.01,
                "role": "SOLO_RUNNER",
            }
        },
    }
    res = ex.evaluate_dynamic_atr_trailing_stop(sig, tick=btc_tick)
    assert res["enabled"] is True
    assert res["paused_by_spread"] is False
    assert sig["layers"]["L1"]["be_locked"] is True
    assert sig["layers"]["L1"]["broker_sl"] < 43130.0
