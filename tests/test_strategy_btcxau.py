"""Strategy Lab with BTCXAU: the same decisions, in pips, as gold; channel breakeven and follow-ups."""

from datetime import datetime, timezone

import pytest

import config
from dashboard import strategy as lab

START = datetime(2026, 12, 14, 7, tzinfo=timezone.utc).timestamp()
GOLD, CROSS = 3600.0, 13.0


def to_cross(price):
    return round(CROSS + (price - GOLD) * 0.001, 5)


def candles(convert):
    path = [3600 + (i % 4) * 0.5 for i in range(120)] + [3600 + i * 0.4 for i in range(40)] + \
           [3616 - i * 0.5 for i in range(60)]
    steps = []
    for i, price in enumerate(path):
        step = lab.Step(START + i * 60, convert(price), convert(price + 0.6), convert(price - 0.6),
                        convert(price + 0.1), 0.2 if convert(GOLD) == GOLD else 0.0002)
        steps.append(step)
    return steps


def message(name, convert, minute=118, provider="one", text=None):
    levels = [f"{convert(v):.5f}" for v in (3600, 3597, 3585, 3610, 3620, 3630)]
    top, low, sl, tp1, tp2, tp3 = levels
    return {"time": START + minute * 60, "provider": provider,
            "text": text or f"{name} BUY {top}-{low}\nSL {sl}\nTP1 {tp1}\nTP2 {tp2}\nTP3 {tp3}"}


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    for name, value in {"DYNAMIC_ATR_AUTO_BE_ENABLED": True, "DYNAMIC_ATR_AUTO_BE_PIPS": 40.0,
                        "BTCXAU_TRADING_ENABLED": True, "CHANNEL_BREAKEVEN_ENABLED": False}.items():
        monkeypatch.setattr(config, name, value)


def run(name, convert, extra=()):
    return lab.replay(candles(convert), [message(name, convert), *extra], lab.test_settings({}), lab.Costs())


def test_btcxau_matches_gold_pip_for_pip():
    (gold,), _ = run("XAUUSD", lambda p: p)
    (cross,), notes = run("BTCXAU", to_cross)
    assert cross.symbol == "BTCXAU" and not notes
    assert [(x.name, x.state, x.reason) for x in cross.layers] == [(x.name, x.state, x.reason) for x in gold.layers]
    for mine, theirs in zip(cross.layers, gold.layers):
        for field in ("sl", "initial_sl") + (("entry", "exit") if theirs.state == "closed" else ()):
            assert getattr(mine, field) == pytest.approx(to_cross(getattr(theirs, field)), abs=0.00006), field
    assert any(x.reason != "STOP_LOSS" for x in cross.layers)


@pytest.mark.parametrize("text", ["Go breakeven!", "BTCXAU breakeven"])
def test_lab_ignores_channel_breakeven(text):
    plain, _ = run("BTCXAU", to_cross)
    with_message, notes = run("BTCXAU", to_cross, [message("BTCXAU", to_cross, 122, text=text)])
    assert [x.pnl for x in with_message[0].layers] == [x.pnl for x in plain[0].layers]
    assert any("breakeven is ignored" in n for n in notes)


def test_unnamed_follow_up_closes_btcxau_only_when_unambiguous():
    close = message("", to_cross, 125, text="close now")
    (signal,), _ = run("BTCXAU", to_cross, [close])
    assert any("Channel message: close" in e for _, e in signal.events)
    other = dict(close, provider="two")
    (signal,), _ = run("BTCXAU", to_cross, [other])
    assert not any("Channel message: close" in e for _, e in signal.events)


def test_prices_for_another_instrument_are_refused():
    signals, notes = lab.replay(candles(lambda p: p), [message("BTCXAU", to_cross)], lab.test_settings({}), lab.Costs())
    assert not signals and any("not BTCXAU prices" in n for n in notes)
