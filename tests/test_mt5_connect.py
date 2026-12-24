"""A slow or failing MetaTrader5.initialize() must not freeze the window or the controller loop."""

import threading
import time
from types import SimpleNamespace

import pytest

import mt5_executor
import mt5_link
from dashboard import market as md
from dashboard.controller import CopierController
from dashboard.settings_store import SettingsStore


class SlowMT5:
    """initialize() blocks until released, like a terminal that is not open or not logged in."""

    def __init__(self, ok=False):
        self.ok, self.release = ok, threading.Event()
        self.calls, self.running, self.most = [], 0, 0

    def initialize(self, **kwargs):
        self.calls.append(kwargs)
        self.running += 1
        self.most = max(self.most, self.running)
        self.release.wait(5)
        self.running -= 1
        return self.ok

    def last_error(self):
        return (-10005, "IPC timeout")

    def terminal_info(self):
        return SimpleNamespace(connected=True, trade_allowed=True)

    def account_info(self):
        return None

    def shutdown(self):
        return True


def wait_for(condition, seconds=3.0):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.01)
    return condition()


def test_engine_and_monitor_initialize_one_at_a_time_without_the_trading_lock(monkeypatch):
    fake = SlowMT5(ok=True)
    monkeypatch.setattr(mt5_executor, "mt5", fake)
    monkeypatch.setattr(mt5_executor, "_cfg", lambda name, default=None: "")
    ex = mt5_executor.MT5Executor(dry_run=False)
    monitor = md.Mt5Source(gateway=lambda: None)
    monitor._gateway = SimpleNamespace(executor=ex, config=SimpleNamespace(MT5_PATH=""))
    monitor._mt5 = fake
    threads = [threading.Thread(target=ex.connect), threading.Thread(target=monitor._initialize)]
    for thread in threads:
        thread.start()
    assert wait_for(mt5_link.busy)
    assert ex._mt5_lock.acquire(timeout=0.5), "the trading lock is held across initialize()"
    ex._mt5_lock.release()
    with pytest.raises(md._Busy):
        monitor._call("terminal_info")  # no other MT5 call while connecting
    fake.release.set()
    for thread in threads:
        thread.join(3)
    assert fake.most == 1 and len(fake.calls) == 2
    assert all(c["timeout"] == 10_000 for c in fake.calls)


def test_failure_gives_a_clear_message(monkeypatch):
    fake = SlowMT5()
    fake.release.set()
    ok, message = mt5_link.initialize(fake, "")
    assert not ok and "IPC timeout" in message and "log in" in message


def test_a_stuck_earlier_attempt_does_not_block_the_next_for_ever(monkeypatch):
    monkeypatch.setattr(mt5_link, "_timeout_ms", lambda: 100)
    mt5_link._lock.acquire()
    try:
        started = time.monotonic()
        ok, message = mt5_link.initialize(SlowMT5(), "")
        assert not ok and "not answering" in message and time.monotonic() - started < 4
    finally:
        mt5_link._lock.release()


def test_connect_and_start_return_at_once_while_mt5_is_stuck(tmp_path):
    fake = SlowMT5()
    ex = SimpleNamespace(dry_run=False, _mt5_lock=threading.RLock(), keep_terminal_open=False)
    gateway = md.Gateway(fake, ex, SimpleNamespace(MT5_PATH="", MT5_LOGIN=""), dict)
    started = threading.Event()

    class Engine:
        alive = False

        def start(self):
            started.set()

        def snapshot(self):
            return controller._sim.snapshot()

    controller = CopierController(SettingsStore(tmp_path), simulation=False,
                                  market_source=md.Mt5Source(gateway=lambda: gateway, data_dir=tmp_path))
    controller._live = controller._backend = Engine()
    try:
        began = time.monotonic()
        controller.connect_mt5()
        controller.start_engine()
        controller.get_dashboard_snapshot(), controller.get_market_snapshot(), controller.poll_market_alerts()
        assert time.monotonic() - began < 0.5, "the window thread was blocked"
        assert wait_for(lambda: controller.get_market_snapshot().link == md.CONNECTING)
        assert started.wait(2), "the controller loop stalled behind the connection attempt"
        fake.release.set()
        assert wait_for(lambda: controller.get_market_snapshot().link == md.ERROR)
        assert "Could not connect" in controller.get_market_snapshot().detail
    finally:
        fake.release.set()
        controller.shutdown()


@pytest.mark.asyncio
async def test_channel_names_are_looked_up_together_without_delaying_the_snapshot(tmp_path):
    import asyncio

    from dashboard.live_backend import LiveBackend

    backend = LiveBackend(SettingsStore(tmp_path), SimpleNamespace())
    backend._channel_ids = lambda: ["-1001", "-1002", "-1003"]

    async def get_entity(target):
        await asyncio.sleep(0.2)
        return SimpleNamespace(title=f"Channel {target}")

    began = time.monotonic()
    backend._look_up_names(SimpleNamespace(get_entity=get_entity))
    assert time.monotonic() - began < 0.05 and not backend._names
    await backend._name_task
    assert time.monotonic() - began < 0.5 and backend._names["-1002"] == "Channel -1002"
