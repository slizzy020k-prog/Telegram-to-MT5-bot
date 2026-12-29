"""Engine telemetry, balance tiers, the requested policy and channel breakeven commands."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import config
import engine_telemetry
import policy_settings
from tests.test_instrument_matrix import CHAT, open_all_layers, rig  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parent.parent


def test_every_requested_setting_is_read_from_env(tmp_path):
    code = ("import json, config, policy_settings as p; "
            "print(json.dumps({k: p.show(getattr(config, k, None)) for k in p.KEYS}))")

    def load(lines):
        env = {k: v for k, v in os.environ.items() if k not in policy_settings.KEYS}
        env.update(lines, PYTHONPATH=os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")]),
                   COPIER_DATA_DIR=str(tmp_path))
        out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True,
                             check=True).stdout.strip().splitlines()[-1]
        return json.loads(out)

    shipped = load({})
    requested = load({key: wanted for key, _, wanted in policy_settings.POLICY})
    for key, default, wanted in policy_settings.POLICY:
        assert policy_settings.same(shipped[key], default), (key, shipped[key], default)
        assert policy_settings.same(requested[key], wanted), (key, requested[key], wanted)


def test_balance_tiers_use_the_engine_cap():
    _, bands = engine_telemetry.lot_tiers((0.01,) * 4, 1.0, False, True, 4)
    assert [(b["from"], b["layers"]) for b in bands] == [(1, 1), (100, 2), (150, 3), (200, 4)]
    _, active_only = engine_telemetry.lot_tiers((0.01,) * 4, 1.0, False, False, 4)
    assert [b["layers"] for b in active_only] == [4]


@pytest.mark.asyncio
async def test_snapshot_reports_cap_and_positions(rig, monkeypatch):  # noqa: F811
    await open_all_layers(rig, "BTCXAU", "BUY")
    rig.move("BTCXAU", "BUY", 72)
    await rig.tick()
    monkeypatch.setattr(config, "BASE_DIR", rig.path)
    engine_telemetry.publish(rig.ex, config, every=0)
    data = json.loads((rig.path / engine_telemetry.FILE_NAME).read_text())
    assert data["account"] == {"balance": 10000.0, "credit": 0.0, "equity": 10000.0, "currency": "GBP", "margin_free": 10000.0}
    cap = data["cap"]
    assert cap["open"] == 0.09 and cap["pending"] == 0 and cap["reserved"] == 0
    assert cap["remaining"] == pytest.approx(cap["limit"] - 0.09)
    assert cap["last"]["requested"] == 0.03 and data["tier"]["layers"] == 4
    assert len(data["positions"]) == 4
    for note in data["positions"]:
        assert note["atr_pips"] == 44.0 and note["profit_pips"] >= 70 and note["modified_at"]
        assert note["trailing"] == "Active" and note["stop"] >= note["entry"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_channel_breakeven_commands(rig, monkeypatch, enabled):  # noqa: F811
    monkeypatch.setattr(config, "CHANNEL_BREAKEVEN_ENABLED", enabled)
    monkeypatch.setattr(config, "DYNAMIC_ATR_AUTO_BE_ENABLED", False)
    await open_all_layers(rig, "XAUUSD.s", "BUY")
    rig.move("XAUUSD.s", "BUY", 30)
    before = len(rig.broker.requests)
    await rig.send(101, "Go breakeven!", reply_to=100)
    assert (len(rig.broker.requests) > before) is enabled
