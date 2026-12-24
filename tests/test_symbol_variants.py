"""Broker names for the four instruments: STARTRADER variants resolve; `.crp` and disabled ones never do."""

from types import SimpleNamespace

import pytest

import config
import mt5_executor
from dashboard import market as md


def broker(monkeypatch, symbols):
    """symbols: {name: trade_mode}. Returns a connected executor and a connected price monitor."""
    infos = {n: SimpleNamespace(name=n, trade_mode=mode) for n, mode in symbols.items()}
    fake = SimpleNamespace(symbol_info=infos.get, symbols_get=lambda: tuple(infos.values()))
    monkeypatch.setattr(mt5_executor, "mt5", fake)
    ex = mt5_executor.MT5Executor(dry_run=False)
    ex._connected = True
    monitor = md.Mt5Source(gateway=lambda: None)
    monitor._gateway = SimpleNamespace(executor=ex, config=config)
    monitor._mt5 = fake
    return ex, monitor


def resolved(monitor, key):
    return monitor.resolve(next(i for i in md.INSTRUMENTS if i.key == key))


@pytest.mark.parametrize("key, configured, offered, expected, pip", [
    ("XAUUSD", "XAUUSD", ["XAUUSD.crp", "XAUUSD", "XAUUSD247"], "XAUUSD", 0.10),
    ("XAUUSD", "XAUUSD", ["XAUUSD.crp", "XAUUSD247"], "XAUUSD247", 0.10),
    ("XAUUSD", "XAUUSD", ["XAUUSD.s", "XAUUSD.r"], "XAUUSD.r", 0.10),
    ("DJ30", "DJ30.r", ["DJ30ft.r", "DJ30.r"], "DJ30.r", 1.0),
    ("DJ30", "DJ30.r", ["DJ30ft.r"], "DJ30ft.r", 1.0),
    ("BTCUSD", "BTCUSD", ["BTCUSD.r"], "BTCUSD.r", 10.0),
    ("BTCXAU", "BTCXAU", ["XBTXAU"], "XBTXAU", 0.0001),
])
def test_engine_and_monitor_choose_the_same_broker_name(monkeypatch, key, configured, offered, expected, pip):
    ex, monitor = broker(monkeypatch, {n: (0 if n.endswith(".crp") else 4) for n in offered})
    assert ex.resolve_symbol(configured) == expected == resolved(monitor, key)
    assert ex.get_pip_size(expected) == pip
    base = ex._get_dynamic_risk_policy("XAUUSD").trail_min_dollars
    assert ex._get_dynamic_risk_policy(expected).trail_min_dollars == pytest.approx(base * pip / 0.10)


def test_disabled_and_crp_symbols_are_never_chosen(monkeypatch):
    ex, monitor = broker(monkeypatch, {"XAUUSD": 0, "XAUUSD.crp": 4, "XAUUSD247": 4})
    assert ex.resolve_symbol("XAUUSD") == "XAUUSD247" == resolved(monitor, "XAUUSD")


def test_shipped_symbol_defaults():
    from dashboard.settings_store import FIELDS

    shipped = {f.key: f.default for f in FIELDS.values()}
    assert shipped["DEFAULT_SYMBOL"] == "XAUUSD" and shipped["US30_SYMBOL"] == "DJ30.r"
