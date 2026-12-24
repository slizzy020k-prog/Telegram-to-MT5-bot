"""Audit trail, state health checks and connection monitoring. No broker, no network."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from types import SimpleNamespace

import pytest

import audit
import entry_gate
import mt5_executor
from dashboard import market as md
from dashboard.health import ConnectionMonitor, state_issues
from dashboard.pages import csv_safe
from dashboard.settings_store import SettingsStore
from state_manager import StateManager


@pytest.fixture
def trail(tmp_path):
    path = tmp_path / "audit.db"
    audit.configure(path, "live")
    yield path
    audit.close()
    entry_gate.reset()


def events(path, **kw):
    assert audit.flush()
    return audit.query(path, **kw)


def test_nothing_is_recorded_until_configured(tmp_path):
    audit.close()
    audit.record("x", reason="ignored")
    assert audit.query(tmp_path / "none.db") == []


def test_signals_orders_and_engine_reasons_are_recorded_without_secrets(trail, monkeypatch):
    entry_gate.record_signal(-1001, 42, "XAUUSD", "BUY")
    entry_gate.record_signal(-1001, 43, "XAUUSD", "BUY", skipped="parsing is paused from the dashboard")
    sent = SimpleNamespace(retcode=10009, order=900001, price=3895.0, comment="Request executed")
    monkeypatch.setattr(mt5_executor.mt5, "order_send", lambda request: sent, raising=False)
    executor = mt5_executor.MT5Executor(dry_run=False)
    assert executor._order_send({"action": 6, "position": 555001, "sl": 3890.0, "symbol": "XAUUSD.s"}) is sent
    log = logging.getLogger("audit-test")
    audit.attach(log)
    log.warning("Moved Layer L1 (Ticket #555001) to Breakeven api_hash=" + "ab" * 16)
    rows = events(trail)
    assert [r["kind"] for r in rows] == ["signal_received", "signal_rejected", "order_request",
                                         "broker_response", "breakeven"]
    assert rows[2]["reason"] == "modify_stops" and rows[2]["data"]["sl"] == 3890.0
    assert rows[4]["ticket"] == 555001 and "ab" * 16 not in rows[4]["reason"]
    assert [r["signal"] for r in events(trail, signal=43)] == ["43"]
    assert {r["kind"] for r in events(trail, ticket=555001)} == {"order_request", "broker_response", "breakeven"}


def test_dry_run_requests_never_reach_the_broker_or_the_order_audit(trail):
    assert mt5_executor.MT5Executor(dry_run=True)._order_send({"action": 1}) is None
    assert not [r for r in events(trail) if r["kind"].startswith(("order", "broker"))]


def test_an_unwritable_audit_file_never_raises(tmp_path):
    (tmp_path / "blocked").mkdir()
    audit.configure(tmp_path / "blocked", "live")
    started = time.monotonic()
    for _ in range(50):
        audit.record("x", reason="y")
    assert time.monotonic() - started < 1 and audit.flush()
    audit.close()


def test_state_that_is_not_an_object_is_kept_as_a_backup(tmp_path, monkeypatch):
    monkeypatch.delenv("STATE_FILE_PATH", raising=False)
    path = tmp_path / "signals_state.json"
    path.write_text("[1, 2]")
    StateManager(path)
    assert [p.read_text() for p in tmp_path.glob("signals_state.bak.*")] == ["[1, 2]"]
    issues = state_issues(SettingsStore(tmp_path), md.MarketSnapshot())
    assert "corrupted" in issues[0].title


def test_saved_state_is_compared_with_the_broker_and_nothing_is_changed(tmp_path, monkeypatch):
    for key in ("STATE_FILE_PATH", "DRY_RUN"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "signals_state.json"
    text = json.dumps({"1": {"status": "ACTIVE", "market_tickets": [10, 11]}})
    path.write_text(text)
    position = lambda t: md.Position(t, "XAUUSD", "XAUUSD", "BUY", 0.01, 1.0, None, None, 0.0)
    market = md.MarketSnapshot(link=md.CONNECTED, positions=(position(11), position(12)))
    titles = " | ".join(i.title for i in state_issues(SettingsStore(tmp_path), market))
    assert "#10" in titles and "#12" in titles and "#11" not in titles
    assert path.read_text() == text


def test_losses_and_recoveries_are_reported_once_and_deliberate_stops_are_not():
    seen, now = [], [100.0]
    monitor = ConnectionMonitor(lambda *a: seen.append(a[0]), lambda: now[0])
    monitor.update("MT5", False)  # never connected: not a loss
    monitor.update("MT5", True)
    monitor.update("MT5", False)
    monitor.update("MT5", False)
    now[0] = 130.0
    monitor.update("MT5", True)
    monitor.update("MT5", None)  # the user disconnected
    monitor.update("MT5", False)
    assert seen == ["WARNING", "SUCCESS"] and monitor.down == []


def test_reconnect_wait_doubles_to_a_limit():
    now = [0.0]
    attempts = []
    source = md.Mt5Source(clock=lambda: now[0])
    source.connected = True
    source._gateway = SimpleNamespace(executor=SimpleNamespace(dry_run=False), config=SimpleNamespace())
    source._call = lambda name, *a: None
    source._initialize = lambda: attempts.append(now[0]) or False
    while now[0] < 300:
        source.poll("XAUUSD", "M5")
        now[0] += 1
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    assert gaps[:3] == [11, 21, 41] and max(gaps) == 61


def test_exported_cells_cannot_start_a_formula():
    assert csv_safe("=HYPERLINK(1)") == "'=HYPERLINK(1)" and csv_safe(-4.5) == -4.5
