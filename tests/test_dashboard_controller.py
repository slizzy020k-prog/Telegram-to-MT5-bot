"""Dashboard controller, gate, settings and engine-lifecycle tests. No live Telegram or MT5."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import entry_gate
import main
import mt5_executor
from dashboard import models as m
from dashboard.controller import CopierController
from dashboard.live_backend import LiveBackend, status_label
from dashboard.log_bridge import LogBridge
from dashboard.settings_store import FIELDS, SettingsStore, resolve_data_dir, validate

ROOT = Path(__file__).resolve().parent.parent
CHAT = -1001234567890


@pytest.fixture(autouse=True)
def clean_gate(monkeypatch):
    for key in FIELDS:
        monkeypatch.delenv(key, raising=False)
    entry_gate.reset()
    yield
    entry_gate.reset()


def wait_for(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# -- gate ------------------------------------------------------------------
def test_gate_blocks_paused_and_disabled_channel_in_any_id_form():
    assert entry_gate.block_reason(CHAT) is None
    entry_gate.set_disabled_chats([str(CHAT)])
    assert "disabled" in entry_gate.block_reason(1234567890)
    with entry_gate.from_chat(CHAT):
        assert "disabled" in entry_gate.block_reason()
    assert entry_gate.block_reason() is None
    entry_gate.set_paused(True)
    assert "paused" in entry_gate.block_reason()


def test_executor_refuses_new_orders_but_never_closes():
    executor = mt5_executor.MT5Executor(dry_run=True)
    entry_gate.set_paused(True)
    for action in (1, 5):
        ok, _ = executor.send_order_with_filling_fallback({"action": action, "symbol": "XAUUSD.s"})
        assert not ok
    ok, _ = executor.send_order_with_filling_fallback({"action": 1, "symbol": "XAUUSD.s", "position": 7})
    assert ok


@pytest.mark.asyncio
async def test_gate_context_reaches_worker_threads_and_delayed_tasks():
    entry_gate.set_disabled_chats([CHAT])

    async def delayed():
        return await asyncio.to_thread(entry_gate.block_reason)

    with entry_gate.from_chat(CHAT):
        task = asyncio.create_task(delayed())
    assert "disabled" in await task


@pytest.mark.asyncio
async def test_real_handler_skips_blocked_signal_and_its_later_edit(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "state_mgr", main.StateManager(tmp_path / "state.json"))
    executor = mt5_executor.MT5Executor(dry_run=True)
    monkeypatch.setattr(main, "executor", executor)
    calls = []
    for name in ("execute_4layer_zone", "execute_4layer_single_price", "execute_4layer_market"):
        monkeypatch.setattr(executor, name, lambda *a, **k: calls.append(1))
    message = SimpleNamespace(id=4242, message="XAUUSD BUY 3895-3887 SL 3875 TP1 3900", date=None,
                              reply_to=None, reply_to_msg_id=None, forward=None)
    event = SimpleNamespace(message=message, chat_id=CHAT, is_reply=False)

    entry_gate.set_paused(True)
    await main.handle_new_message(event)
    entry_gate.set_paused(False)
    main._recent_messages.clear()
    main._recent_message_texts.clear()
    await main.handle_new_message(event)

    assert calls == []
    assert main.state_mgr.get_signal(4242, chat_id=CHAT) is None
    assert all(s["skipped"] for s in entry_gate.recent_signals())


# -- settings --------------------------------------------------------------
@pytest.mark.parametrize("key,value", [
    ("BASE_LAYER_LOTS", "0.01,0.01"), ("BASE_LAYER_LOTS", "0,0,0,0"), ("RISK_LOT_MULTIPLIER", "nan"),
    ("MAX_ORDERS_PER_SIGNAL", "2.5"), ("DAILY_LOSS_PAUSE_PCT", "101"), ("DEFAULT_SYMBOL", "XAU USD\nDRY_RUN=false"),
    ("R_LOCK_ENABLED", "maybe"), ("TELEGRAM_API_HASH", "x"), ("DRY_RUN", "false"), ("MAGIC_NUMBER", "1"),
])
def test_invalid_or_protected_settings_are_refused(key, value):
    clean, errors = validate({key: value})
    assert errors and key not in clean


def test_cutoff_must_exceed_pause():
    assert validate({"DAILY_LOSS_PAUSE_PCT": "50"}, {"EMERGENCY_CUTOFF_LOSS_PCT": "40"})[1]


def test_save_backs_up_env_and_keeps_other_lines(tmp_path):
    original = "# keep me\nTELEGRAM_API_HASH=abc\nMAX_ORDERS_PER_SIGNAL=4\n"
    (tmp_path / ".env").write_text(original)
    store = SettingsStore(tmp_path)
    saved, errors = store.save({**store.values(), "MAX_ORDERS_PER_SIGNAL": "2"})
    assert (saved, errors) == (["MAX_ORDERS_PER_SIGNAL"], [])
    text = (tmp_path / ".env").read_text()
    assert "# keep me" in text and "TELEGRAM_API_HASH=abc" in text and "MAX_ORDERS_PER_SIGNAL=2" in text
    assert next(tmp_path.glob(".env.bak-*")).read_text() == original


def test_unchanged_or_invalid_save_leaves_env_untouched(tmp_path):
    (tmp_path / ".env").write_text("BASE_LAYER_LOTS=0.01,0.01,0.01,0.01\n")
    store = SettingsStore(tmp_path)
    assert store.save(store.values()) == ([], [])
    assert store.save({"MAX_ORDERS_PER_SIGNAL": "99"})[1]
    assert not list(tmp_path.glob(".env.bak-*"))


def test_form_defaults_match_shipped_config(shipped_config):
    for key, field in FIELDS.items():
        actual = getattr(shipped_config, key)
        if field.kind == "bool":
            assert actual is (field.default == "true"), key
        elif field.kind == "symbol":
            assert actual == field.default, key
        elif field.kind == "lots":
            assert actual == [0.01] * 4, key
        else:
            assert actual == float(field.default), key


def test_data_dir_rule_matches_config(tmp_path, monkeypatch):
    import config

    monkeypatch.setenv("COPIER_DATA_DIR", str(tmp_path))
    assert resolve_data_dir() == config._resolve_base_dir() == tmp_path.resolve()
    monkeypatch.delenv("COPIER_DATA_DIR")
    assert resolve_data_dir() == config._resolve_base_dir() == ROOT
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert resolve_data_dir() == config._resolve_base_dir() == (tmp_path / "TelegramMT5Copier").resolve()


# -- controller ------------------------------------------------------------
class FakeBackend:
    mode = m.DRY_RUN

    def __init__(self):
        self.calls, self.threads, self.alive = [], set(), False

    def _call(self, name, *args):
        self.calls.append((name, *args))
        self.threads.add(threading.current_thread().name)

    def start(self): self._call("start")
    def stop(self): self._call("stop")
    def set_paused(self, value): self._call("paused", value)
    def set_channel(self, *args): self._call("channel", *args)
    def simulate_signal(self): raise RuntimeError("Simulation is only available in Simulation mode.")
    def snapshot(self): return m.Snapshot(mode=self.mode)


@pytest.fixture
def controller(tmp_path):
    backend = FakeBackend()
    ctl = CopierController(SettingsStore(tmp_path), live_backend=backend, refresh_seconds=0.05)
    ctl.backend = backend
    yield ctl
    ctl.shutdown()


def test_commands_run_in_order_off_the_caller_thread(controller):
    controller.start_engine()
    controller.toggle_pause()
    controller.toggle_channel("-1", False)
    controller.stop_engine()
    assert controller.wait_idle()
    assert controller.backend.calls == [("start",), ("paused", True), ("channel", "-1", False), ("stop",)]
    assert controller.backend.threads == {"copier-controller"}


def test_command_errors_become_events_and_worker_survives(controller):
    controller.simulate_signal()
    controller.start_engine()
    assert controller.wait_idle()
    assert controller.events.get_nowait()[0] == "error"
    assert ("start",) in controller.backend.calls


def test_snapshot_is_immutable_and_unavailable_is_not_zero(controller):
    snap = controller.get_dashboard_snapshot()
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.balance = 1.0
    assert snap.balance is None and snap.open_pl is None and snap.success_rate is None


def test_simulation_updates_kpis_and_refuses_settings(tmp_path):
    ctl = CopierController(SettingsStore(tmp_path), simulation=True, live_backend=FakeBackend())
    for _ in range(12):
        ctl.simulate_signal()
    ctl.save_settings({"MAX_ORDERS_PER_SIGNAL": "1"})
    assert ctl.wait_idle()
    snap = ctl.get_dashboard_snapshot()
    assert snap.mode == m.SIMULATION and snap.received == 12 and len(snap.signals) == 12
    assert snap.executed + snap.failed == 12
    assert ctl.events.get_nowait()[0] == "error" and not (tmp_path / ".env").exists()
    ctl.shutdown()


def test_simulation_never_loads_the_engine_mt5_or_telegram(tmp_path):
    code = (
        "import sys\n"
        "from dashboard.controller import CopierController\n"
        "c = CopierController(simulation=True)\n"
        "for _ in range(20): c.simulate_signal()\n"
        "c.toggle_pause(); c.simulate_signal(); c.stop_engine(); assert c.wait_idle()\n"
        "c.connect_mt5(); c.select_chart('DJ30', 'H1'); assert c.market.wait_idle(); c.close_market()\n"
        "bad = {'main', 'config', 'mt5_executor', 'MetaTrader5', 'telethon'} & set(sys.modules)\n"
        "assert not bad, bad\n"
    )
    env = {**os.environ, "COPIER_DATA_DIR": str(tmp_path),
           "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])}
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_log_bridge_levels_and_bounded_history():
    bridge = LogBridge(capacity=3)
    log = logging.getLogger("test.bridge")
    log.setLevel(logging.INFO)
    log.addHandler(bridge)
    log.info("plain")
    log.info("Opened Market BUY Order #1")
    log.warning("careful")
    log.error("broken")
    assert [e[2] for e in bridge.since(0)] == ["SUCCESS", "WARNING", "ERROR"]
    log.removeHandler(bridge)


@pytest.mark.parametrize("record,label", [
    ({"status": "ACTIVE", "market_tickets": [1]}, "FILLED"),
    ({"status": "ACTIVE", "pending_tickets": [1]}, "PENDING"),
    ({"status": "BE_APPLIED", "market_tickets": [1]}, "SL → BE"),
    ({"status": "RUNNER_ACTIVE", "market_tickets": [1], "tp1_reached": True}, "TP1 HIT"),
    ({"status": "CLOSED", "market_tickets": [1]}, "CLOSED"),
    ({"status": "INVALIDATED_TP1"}, "REJECTED"),
    ({"status": "ACTIVE"}, "FAILED"),
])
def test_status_labels(record, label):
    assert status_label(record) == label


# -- real engine lifecycle with fake Telegram -------------------------------
class FakeTelegram:
    instances: list = []
    authorized = True

    def __init__(self, *args, **kwargs):
        self.connected = False
        self.disconnects = 0
        self._done = None
        FakeTelegram.instances.append(self)

    def add_event_handler(self, *args): pass
    async def connect(self): self.connected = True
    async def is_user_authorized(self): return self.authorized
    async def start(self): self.connected = True
    async def get_dialogs(self, limit=100): return []
    async def get_messages(self, *args, **kwargs): return []
    async def get_entity(self, target): return SimpleNamespace(title="Fake Gold")
    def is_connected(self): return self.connected

    async def run_until_disconnected(self):
        self._done = asyncio.Event()
        await self._done.wait()

    async def disconnect(self):
        self.connected = False
        self.disconnects += 1
        if self._done:
            self._done.set()


@pytest.fixture
def engine(tmp_path, monkeypatch):
    FakeTelegram.instances, FakeTelegram.authorized = [], True
    monkeypatch.setattr(main, "TelegramClient", FakeTelegram)
    monkeypatch.setattr(main, "state_mgr", main.StateManager(tmp_path / "state.json"))
    monkeypatch.setattr(main, "executor", mt5_executor.MT5Executor(dry_run=True))
    monkeypatch.setattr(main, "CHANNEL_IDS", [CHAT])
    monkeypatch.setattr(main, "TRADING_HALTED", False)
    monkeypatch.setattr(main, "_daily_loss_locked", False)
    monkeypatch.setattr(main, "_daily_win_terminate_requested", False)
    monkeypatch.setattr(main, "_daily_loss_terminate_requested", False)
    monkeypatch.setattr(main, "telethon_client", None)
    monkeypatch.setattr(main, "LOCK_FILE_PATH", tmp_path / "engine.lock")
    monkeypatch.setattr(main, "BASE_DIR", tmp_path)
    backend = LiveBackend(SettingsStore(tmp_path), LogBridge(), import_engine=lambda: main)
    yield backend
    backend.stop()
    if backend._thread:
        backend._thread.join(8)


def test_engine_start_snapshot_stop_restart_reuses_one_connection_each_run(engine):
    for run in (1, 2):
        engine.start()
        engine.start()  # a second press must not create a second engine
        assert wait_for(lambda: engine.snapshot().engine == m.RUNNING), engine.snapshot()
        snap = engine.snapshot()
        assert snap.mode == m.DRY_RUN and snap.telegram == "TG CONNECTED"
        assert snap.balance is None and snap.open_pl is None
        assert snap.channels[0].name == "Fake Gold"
        assert len(FakeTelegram.instances) == run
        engine.stop()
        assert wait_for(lambda: not engine.alive)
        assert engine.snapshot().engine == m.STOPPED, engine.snapshot().detail
        assert FakeTelegram.instances[-1].disconnects >= 1


def test_engine_stop_never_closes_or_cancels(engine, monkeypatch):
    touched = []
    for name in ("close_market_position", "cancel_pending_order", "close_all_bot_exposure",
                 "cancel_all_pending_orders", "close_signal_exposure"):
        monkeypatch.setattr(main.executor, name, lambda *a, _n=name, **k: touched.append(_n))
    main.state_mgr.create_signal(1, "XAUUSD.s", "BUY", chat_id=CHAT, market_tickets=[11])
    engine.start()
    assert wait_for(lambda: engine.snapshot().engine == m.RUNNING)
    engine.stop()
    assert wait_for(lambda: not engine.alive)
    assert touched == []


def test_engine_without_telegram_login_reports_error_instead_of_prompting(engine):
    FakeTelegram.authorized = False
    engine.start()
    assert wait_for(lambda: not engine.alive)
    snap = engine.snapshot()
    assert snap.engine == m.ERROR and "auth.py" in snap.detail


def test_second_copier_for_same_account_is_refused(engine):
    other = main.acquire_single_instance_lock(main._account_lock_name())
    try:
        engine.start()
        assert wait_for(lambda: not engine.alive)
        assert engine.snapshot().engine == m.ERROR
        assert FakeTelegram.instances == []
    finally:
        main.release_single_instance_lock(other)


def test_daily_limit_exit_blocks_restart(engine):
    engine._after_exit(88)
    with pytest.raises(RuntimeError, match="daily"):
        engine.start()


def test_paused_us30_replacement_keeps_the_resting_order(tmp_path):
    import us30_channel

    cancelled = []
    resting = SimpleNamespace(ticket=9, type=4, price_open=100.0, sl=0.0, tp=0.0)
    executor = SimpleNamespace(get_bot_pending_orders=lambda symbol: [resting],
                               cancel_pending_order=lambda ticket: cancelled.append(ticket) or True)
    state = us30_channel.US30ChannelState(tmp_path / "us30.json")
    entry_gate.set_paused(True)
    result = us30_channel.execute_us30_action(
        {"action": "PLACE_STOP_ORDERS", "orders": [{"direction": "BUY", "entry": 200.0}]},
        executor, state, symbol="DJ30.s", lot=0.1,
    )
    assert cancelled == [] and "paused" in result["failed"][0]["error"]


def test_skipped_signal_is_remembered_after_restart(tmp_path):
    entry_gate.use_skip_file(tmp_path / "skipped.json")
    entry_gate.record_signal(CHAT, 77, "XAUUSD.s", "BUY", skipped="paused")
    entry_gate.reset()
    entry_gate.use_skip_file(tmp_path / "skipped.json")
    assert entry_gate.was_skipped(CHAT, 77)


def test_closes_and_stop_changes_reach_mt5_while_paused(monkeypatch):
    sent = []
    done = SimpleNamespace(retcode=10009, order=1, comment="")
    position = SimpleNamespace(ticket=7, symbol="XAUUSD.s", type=0, volume=0.01, sl=3870.0, tp=3900.0,
                               price_open=3885.0, price_current=3890.0, magic=777001, profit=0.0)
    monkeypatch.setattr(mt5_executor.mt5, "positions_get", lambda **k: [position])
    monkeypatch.setattr(mt5_executor.mt5, "order_send", lambda request: sent.append(dict(request)) or done)
    executor = mt5_executor.MT5Executor(dry_run=False)
    monkeypatch.setattr(executor, "_ensure_connected", lambda: True)
    monkeypatch.setattr(executor, "get_symbol_info", lambda s: SimpleNamespace(
        digits=2, point=0.01, trade_stops_level=0, trade_freeze_level=0, filling_mode=2,
        volume_min=0.01, volume_max=100.0, volume_step=0.01))
    monkeypatch.setattr(executor, "get_tick", lambda s: SimpleNamespace(bid=3890.0, ask=3890.2))
    entry_gate.set_paused(True)
    entry_gate.set_disabled_chats([CHAT])
    with entry_gate.from_chat(CHAT):
        assert executor.close_market_position(7)
        assert executor.modify_position_sltp(ticket=7, sl=3886.0, tp=3900.0)
    assert [r.get("position") for r in sent] == [7, 7]
    assert sent[1]["sl"] == 3886.0


@pytest.mark.asyncio
@pytest.mark.parametrize("text,method", [
    ("Close all now", "close_signal_exposure"), ("BE", "apply_signal_breakeven"),
])
async def test_provider_management_still_acts_while_paused_and_disabled(tmp_path, monkeypatch, text, method):
    monkeypatch.setattr(main, "state_mgr", main.StateManager(tmp_path / "state.json"))
    executor = mt5_executor.MT5Executor(dry_run=True)
    monkeypatch.setattr(main, "executor", executor)
    # Isolate from flags and de-duplication caches other tests leave on `main`.
    for flag in ("TRADING_HALTED", "_daily_loss_locked", "_daily_win_terminate_requested",
                 "_daily_loss_terminate_requested"):
        monkeypatch.setattr(main, flag, False)
    for cache in ("_recent_messages", "_recent_message_texts", "_deleted_messages"):
        monkeypatch.setattr(main, cache, {})
    calls = []
    real = getattr(executor, method)
    monkeypatch.setattr(executor, method, lambda *a, **k: calls.append(1) or real(*a, **k))
    main.state_mgr.create_signal(500, "XAUUSD.s", "BUY", chat_id=CHAT, market_tickets=[11])
    entry_gate.set_paused(True)
    entry_gate.set_disabled_chats([CHAT])
    message = SimpleNamespace(id=501, message=text, date=None, forward=None, reply_to_msg_id=500,
                              reply_to=SimpleNamespace(reply_to_msg_id=500))
    await main.handle_new_message(SimpleNamespace(message=message, chat_id=CHAT, is_reply=True))
    assert calls


def test_us30_order_refused_while_paused_is_not_replayed_on_restart(tmp_path, monkeypatch):
    import us30_channel

    placed = []
    text = "BUY STOP\nEntry: 51500\nSL: 51200\nTP: 51800"
    executor = SimpleNamespace(
        dry_run=True, get_bot_pending_orders=lambda symbol: [], resolve_symbol=lambda s: s,
        ensure_symbol=lambda s: True, get_tick=lambda s: SimpleNamespace(bid=51000.0, ask=51001.0),
        place_stop_order=lambda **k: placed.append(k) or 1, cancel_pending_order=lambda t: True)

    async def get_messages(chat, limit):
        return [SimpleNamespace(id=77, message=text, date=None)]

    async def quiet(*_a, **_k):
        return None

    assert us30_channel.parse_us30_message(text)["action"] == "PLACE_STOP_ORDERS"
    monkeypatch.setattr(main, "executor", executor)
    monkeypatch.setattr(main, "telethon_client", SimpleNamespace(get_messages=get_messages))
    monkeypatch.setattr(main, "notify_saved_messages", quiet)
    monkeypatch.setattr(main, "resolve_us30_order_lot", lambda *a, **k: 0.1)
    monkeypatch.setattr(main, "session_trading_blocked", lambda: False)
    monkeypatch.setattr(main, "_us30_state", us30_channel.US30ChannelState(tmp_path / "us30.json"))
    entry_gate.set_paused(True)
    asyncio.run(main.handle_us30_channel_message(
        SimpleNamespace(message=SimpleNamespace(id=77, message=text), chat_id=-1001209897023)))
    entry_gate.set_paused(False)  # app reopened: pause is reset, state comes from disk
    monkeypatch.setattr(main, "_us30_state", us30_channel.US30ChannelState(tmp_path / "us30.json"))
    asyncio.run(main.sync_us30_channel_startup(-1001209897023))
    assert placed == []
    monkeypatch.setattr(main, "_us30_state", us30_channel.US30ChannelState(tmp_path / "other.json"))
    asyncio.run(main.sync_us30_channel_startup(-1001209897023))
    assert len(placed) == 1  # control: without the memory the same message would be placed
