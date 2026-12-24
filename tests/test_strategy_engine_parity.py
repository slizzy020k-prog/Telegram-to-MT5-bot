"""The same tick path through the real engine (mock broker) and the Strategy Lab, compared layer by layer.

A failure prints every layer on which the two disagree: that is a change in the copier the Lab does not
follow yet. Either mirror it in `dashboard/strategy.py` or add it to `NOT_MODELLED`.
"""

from __future__ import annotations

import math
import random
from collections import Counter
from datetime import datetime, timezone

import pytest

import config
import main
import mt5_executor
from dashboard import strategy as lab
from engine_replay import engine_replay

START = datetime(2026, 12, 14, 7, tzinfo=timezone.utc).timestamp()
TICK = 5.0
WARMUP, EVERY = 1200, 700  # ticks: ATR history before the first message, then one signal per hour
EVERY_LAYER = {"STAGED_MARKET_ENTRY": False, "SINGLE_PRICE_CONSOLIDATE_ORDERS": False}
PROTECTIONS = {**EVERY_LAYER, "R_LOCK_ENABLED": True, "DYNAMIC_ATR_MFE_LOCK_ENABLED": True,
               "DYNAMIC_ATR_AUTO_BE_ENABLED": True, "LIMIT_ENTRY_FRONT_RUN_OFFSET": 0.5}
FOLLOW_UPS = ("Close all now", "Move SL to breakeven", "cancel pending", "TP1 hit")


def price_path(seed: int, count: int = 5000, volatility: float = 0.35, spikes: bool = False):
    rng = random.Random(seed)
    price, ticks = 2650.0, []
    for i in range(count):
        price = round(price + 0.04 * math.sin(i / 300 + seed) + rng.gauss(0, volatility), 2)
        spread = 3.0 if spikes and i % 97 < 12 else 0.2
        ticks.append((START + i * TICK, price, round(price + spread, 2)))
    return ticks


def channel_messages(ticks, seed: int, follow_ups: bool = False):
    rng = random.Random(seed + 100)
    out = []
    for i in range(WARMUP, len(ticks) - 600, EVERY):
        when, bid, _ = ticks[i]
        side = rng.choice(["Buy", "Sell"])
        s = 1 if side == "Buy" else -1
        stops = f"\nTP1 {bid + s * 7:.0f}\nSL {bid - s * 11:.0f}"
        out.append((when, {
            "zone": f"{side} XAUUSD {bid:.0f}-{bid - s * 6:.0f}\nTP1 {bid + s * 7:.0f}\nTP2 {bid + s * 14:.0f}\n"
                    f"SL {bid - s * 11:.0f}",
            "now": f"{side} XAUUSD now",
            "now_with_levels": f"{side} XAUUSD now{stops}",
            "single": f"{side} XAUUSD @ {bid - s * 2:.0f}{stops}",
        }[rng.choice(["zone", "now", "now_with_levels", "single"])]))
    if follow_ups:
        out += [(when + rng.randint(10, 400) * TICK, rng.choice(FOLLOW_UPS)) for when, _ in list(out)]
    return sorted(out)


def lab_replay(ticks, messages, stops_distance: float):
    steps = [lab.Step(t, bid, bid, bid, bid, ask - bid) for t, bid, ask in ticks]
    signals, notes = lab.replay(steps, [{"time": t, "text": x} for t, x in messages], lab.test_settings({}),
                                lab.Costs(latency=0.0, stops_distance=stops_distance))
    return [layer for row in lab.rows_from(signals) for layer in row["layers"]], notes


def differences(engine, simulated):
    """Layers that only one side has, as readable lines."""
    def key(row):
        return row["layer"], round(row["entry"], 2), round(row["exit"], 2), round(row["lot"], 2)

    real, test = Counter(map(key, engine)), Counter(map(key, simulated))
    return ([f"engine only: {k[0]} entry {k[1]} exit {k[2]} lot {k[3]} x{n}" for k, n in (real - test).items()]
            + [f"lab only:    {k[0]} entry {k[1]} exit {k[2]} lot {k[3]} x{n}" for k, n in (test - real).items()])


@pytest.mark.parametrize("seed, settings, options", [
    pytest.param(1, {}, {}, id="default-one-layer-entries"),
    pytest.param(3, {}, {}, id="default-zones"),
    pytest.param(9, EVERY_LAYER, {"follow_ups": True}, id="all-layers-with-follow-ups"),
    pytest.param(5, PROTECTIONS, {"follow_ups": True}, id="every-protection-on"),
    pytest.param(5, {**EVERY_LAYER, "BANK_ALL_AT_TP1": True}, {"follow_ups": True}, id="bank-all-at-tp1"),
    pytest.param(5, {**EVERY_LAYER, "DYNAMIC_ATR_TRAIL_ENABLED": False}, {}, id="trailing-off"),
    pytest.param(7, EVERY_LAYER, {"spikes": True}, id="spread-spikes"),
    pytest.param(9, EVERY_LAYER, {"follow_ups": True, "stops_level": 20}, id="broker-minimum-stop-distance"),
])
def test_lab_matches_the_engine_on_the_same_prices(seed, settings, options, monkeypatch, tmp_path):
    for name, value in settings.items():
        for module in (config, main, mt5_executor):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, value)
    ticks = price_path(seed, volatility=(0.2, 0.35, 0.6)[seed % 3], spikes=options.get("spikes", False))
    messages = channel_messages(ticks, seed, options.get("follow_ups", False))

    level = options.get("stops_level", 0)  # the broker's minimum, in points of 0.01
    engine = engine_replay(ticks, messages, monkeypatch, tmp_path, stops_level=level)
    simulated, notes = lab_replay(ticks, messages, stops_distance=level * 0.01)

    assert engine, "the scenario produced no engine trades"
    report = differences(engine, simulated)
    assert not report, "\n".join([*report, *notes, *(f"{t - START:.0f}s {m!r}" for t, m in messages)])
    assert sum(x["pnl"] for x in simulated) == pytest.approx(sum(x["pnl"] for x in engine), abs=0.05)


def test_the_comparison_reports_a_difference():
    layer = {"layer": "L1", "entry": 2600.0, "exit": 2605.0, "lot": 0.02}
    assert differences([layer], [dict(layer, exit=2604.0)]) == [
        "engine only: L1 entry 2600.0 exit 2605.0 lot 0.02 x1", "lab only:    L1 entry 2600.0 exit 2604.0 lot 0.02 x1"]
