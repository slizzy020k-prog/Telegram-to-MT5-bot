"""Market Watch and dry-run safety. A fake MetaTrader5 only; nothing connects anywhere."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

import entry_gate
import mt5_executor
from dashboard import market as md
from dashboard import models as m
from dashboard.chart import overlay_levels
from dashboard.controller import CopierController
from dashboard.settings_store import SettingsStore

DAY = 1_800_000_000 // 86400 * 86400


class FakeMT5:
    """Records every call; any order_send reaching it is a failure in dry run."""

    def __init__(self, symbols=("DJ30.s", "BTCUSD", "XAUUSD.s")):
        self.symbols = set(symbols)
        self.orders, self.calls = [], []
        self.link_up = True
        self.bid = 2668.0
        self.initialized = False
        self.positions = [SimpleNamespace(ticket=7, symbol="XAUUSD.s", type=0, volume=0.02, price_open=2660.0,
                                          sl=2655.0, tp=2680.0, profit=16.0, swap=-0.5, magic=777001)]

    def initialize(self, **kwargs):
        self.initialized = True
        return True

    def shutdown(self):
        self.initialized = False

    def last_error(self):
        return (0, "")

    def order_send(self, request):
        self.orders.append(request)
        return SimpleNamespace(retcode=10009, order=1, comment="")

    def terminal_info(self):
        return SimpleNamespace(connected=self.link_up)

    def account_info(self):
        return SimpleNamespace(login=123, currency="GBP", balance=100.0, equity=122.5, credit=7.0, profit=15.5)

    def symbol_info(self, name):
        return SimpleNamespace(visible=True, digits=2, trade_mode=4) if name in self.symbols else None

    def symbols_get(self):
        return [SimpleNamespace(name=n) for n in self.symbols]

    def symbol_info_tick(self, name):
        return SimpleNamespace(bid=self.bid, ask=self.bid + 0.2, time=DAY + 3600, time_msc=int(self.bid * 1000))

    def symbol_select(self, name, on):
        return True

    def copy_rates_from_pos(self, symbol, timeframe, start, count):
        self.calls.append((symbol, timeframe, count))
        step = 86400 if timeframe == 16408 else 60
        return [{"time": DAY - (count - 1 - i) * step, "open": 2650.0, "high": 2670.0, "low": 2640.0,
                 "close": 2650.0, "tick_volume": 10} for i in range(count)]

    def positions_get(self):
        return self.positions

    def history_deals_get(self, start, end):
        deal = lambda kind, profit: SimpleNamespace(type=kind, profit=profit, commission=0.0, swap=0.0, fee=0.0,
                                                    time=DAY + 60)
        return [deal(0, 5.0), deal(1, -2.0), deal(2, 50.0), deal(3, 7.0)]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


CONFIG = SimpleNamespace(US30_SYMBOL="DJ30.s", BTC_SYMBOL="BTCUSD", BTCXAU_SYMBOL="BTCXAU",
                         DEFAULT_SYMBOL="XAUUSD", MAGIC_NUMBER=777001, MT5_PATH="", MT5_LOGIN="")


def build(tmp_path, dry_run=True, fake=None, records=None):
    fake = fake or FakeMT5()
    executor = mt5_executor.MT5Executor(dry_run=dry_run)
    clock = Clock()
    source = md.Mt5Source(lambda: md.Gateway(fake, executor, CONFIG, lambda: records or {}), tmp_path,
                          clock=clock)
    return source, fake, executor, clock


def tick(source, fake, clock, bid=None, key="XAUUSD", timeframe="M5"):
    clock.now += 1.1
    if bid:
        fake.bid = bid
    return source.poll(key, timeframe)


def test_quotes_symbol_aliases_and_unavailable(tmp_path):
    source, fake, _, clock = build(tmp_path)
    source.connect()
    snap = tick(source, fake, clock)
    assert snap.link == md.CONNECTED
    gold = snap.quote("XAUUSD")
    assert gold.symbol == "XAUUSD.s"  # configured "XAUUSD" resolved to the broker suffix
    assert (gold.bid, round(gold.spread, 2), gold.high, gold.low) == (2668.0, 0.2, 2670.0, 2640.0)
    assert gold.change_pct == pytest.approx(100 * 18 / 2650)
    assert snap.quote("BTCXAU").status == md.UNAVAILABLE and snap.quote("BTCXAU").bid is None
    other = build(tmp_path, fake=FakeMT5(("US30.cash", "GOLDm", "BTCUSDT")))
    other[0].connect()
    snap = tick(other[0], other[1], other[3])
    assert snap.quote("DJ30").symbol == "US30.cash" and snap.quote("XAUUSD").symbol == "GOLDm"
    assert snap.quote("BTCUSD").status == md.UNAVAILABLE  # USDT is a different instrument


def test_price_is_live_only_while_it_changes(tmp_path):
    source, fake, _, clock = build(tmp_path)
    source.connect()
    assert tick(source, fake, clock).quote("XAUUSD").status == md.WAITING
    assert tick(source, fake, clock, 2668.5).quote("XAUUSD").status == md.LIVE_TICK
    clock.now += md.STALE_AFTER + 1
    assert tick(source, fake, clock).quote("XAUUSD").status == md.STALE
    fake.link_up = False
    lost = tick(source, fake, clock, 2669.0)
    assert lost.link == md.FEED_LOST and lost.quote("XAUUSD").status == md.STALE
    assert lost.positions is None and lost.account is None
    fake.link_up = True
    assert tick(source, fake, clock).quote("XAUUSD").status == md.WAITING


def test_account_positions_levels_and_credit_is_not_profit(tmp_path):
    records = {"a": {"tp_levels": {"TP1": 2680.0, "TP2": 2690.0},
                     "layers": {"L2": {"ticket": 7, "be_sl": 2660.5}}}}
    source, fake, _, clock = build(tmp_path, records=records)
    source.connect()
    tick(source, fake, clock)
    snap = tick(source, fake, clock)
    position, = snap.positions
    assert (position.key, position.layer, position.breakeven, position.profit) == ("XAUUSD", "L2", 2660.5, 15.5)
    assert snap.account.realised_today == 3.0 and snap.account.transfers_today == 50.0
    assert snap.account.credit == 7.0
    assert [(p, n) for p, _, n in overlay_levels(snap.positions)] == [
        (2690.0, "TGT"), (2680.0, "TP"), (2660.5, "BE"), (2660.0, "BUY L2"), (2655.0, "SL")]
    fake.positions[0].sl = 2662.0
    assert tick(source, fake, clock).positions[0].sl == 2662.0
    assert (tmp_path / "equity_history.jsonl").exists()


def test_no_recorded_levels_means_none_are_invented(tmp_path):
    source, fake, _, clock = build(tmp_path)
    fake.positions[0].sl = fake.positions[0].tp = 0.0
    source.connect()
    tick(source, fake, clock)
    position, = tick(source, fake, clock).positions
    assert (position.sl, position.tp, position.breakeven, position.targets) == (None, None, None, ())


def test_timeframe_history_is_cached_and_updated_incrementally(tmp_path):
    source, fake, _, clock = build(tmp_path)
    source.connect()
    tick(source, fake, clock)
    first = tick(source, fake, clock, timeframe="H1")
    assert len(first.candles) == md.HISTORY_BARS and first.timeframe == "H1"
    fake.calls.clear()
    again = tick(source, fake, clock, timeframe="H1")
    assert ("XAUUSD.s", 16385, 3) in fake.calls and len(again.candles) == md.HISTORY_BARS
    cache = [md.Candle(1, 1, 2, 0, 1, 1)]
    md.merge_candles(cache, [md.Candle(1, 1, 3, 0, 2, 2), md.Candle(2, 2, 2, 2, 2, 1)])
    assert [(c.time, c.close) for c in cache] == [(1, 2), (2, 2)]


def test_busy_trading_lock_is_never_waited_on(tmp_path):
    source, fake, executor, _ = build(tmp_path)
    source.connect()
    held, release = threading.Event(), threading.Event()

    def trading():
        with executor._mt5_lock:
            held.set()
            release.wait(5)

    thread = threading.Thread(target=trading)
    thread.start()
    assert held.wait(2)
    started = time.monotonic()
    snap = source.poll("XAUUSD", "M5")
    assert time.monotonic() - started < 0.5 and "busy" in snap.detail
    release.set()
    thread.join()


# -- DRY_RUN can never trade ---------------------------------------------------
def test_market_link_has_no_way_to_trade(tmp_path):
    proxy = md.ReadOnlyMT5(FakeMT5())
    for name in ("order_send", "order_check", "login"):
        with pytest.raises(PermissionError):
            getattr(proxy, name)


def test_connected_dry_run_blocks_every_order_path(tmp_path, monkeypatch):
    fake = FakeMT5()
    monkeypatch.setattr(mt5_executor, "mt5", fake)
    source, _, executor, _ = build(tmp_path, fake=fake)
    source.connect()
    assert fake.initialized
    executor.send_order_with_filling_fallback({"action": 1, "symbol": "XAUUSD.s", "volume": 0.01, "type": 0})
    executor.send_order_with_filling_fallback({"action": 1, "symbol": "XAUUSD.s", "position": 7})
    executor.modify_position_sltp(ticket=7, sl=2650.0, tp=2700.0)
    executor.close_market_position(7)
    executor.cancel_pending_order(7)
    executor.close_all_bot_exposure()
    executor.cancel_all_pending_orders()
    assert executor._order_send({"action": 1}) is None  # the executor's own choke point
    assert fake.order_send({"action": 1}) is None  # and the process-wide block for any other code
    assert fake.orders == []


def test_live_executor_still_sends_through_the_choke_point(monkeypatch):
    fake = FakeMT5()
    monkeypatch.setattr(mt5_executor, "mt5", fake)
    mt5_executor.MT5Executor(dry_run=False)._order_send({"action": 1})
    assert fake.orders == [{"action": 1}]


def test_order_send_is_only_reached_through_the_choke_point():
    import inspect

    assert inspect.getsource(mt5_executor).count("mt5.order_send(request)") == 1


# -- connection lifecycle -------------------------------------------------------
def test_engine_stop_keeps_the_monitor_connected(tmp_path, monkeypatch):
    fake = FakeMT5()
    monkeypatch.setattr(mt5_executor, "mt5", fake)
    source, _, executor, _ = build(tmp_path, dry_run=False, fake=fake)
    source.connect()
    executor._connected = True
    executor.shutdown()  # what the engine does when it stops
    assert fake.initialized and source.connected
    source.disconnect()
    assert not fake.initialized and not executor.keep_terminal_open


def test_disconnect_is_refused_while_live_engine_manages_trades(tmp_path):
    source, fake, executor, _ = build(tmp_path, dry_run=False)
    source.connect()
    with pytest.raises(RuntimeError, match="Stop the engine"):
        source.disconnect(engine_alive=True)
    assert fake.initialized
    source.disconnect(engine_alive=False)
    dry = build(tmp_path)
    dry[0].connect()
    dry[0].disconnect(engine_alive=True)  # a dry-run engine does not use MT5
    assert not dry[1].initialized


class FakeEngine:
    mode = m.DRY_RUN
    alive = False

    def start(self): self.alive = True
    def stop(self): self.alive = False
    def set_paused(self, value): entry_gate.set_paused(value)
    def snapshot(self): return m.Snapshot(mode=self.mode)


def test_prices_keep_updating_when_trading_is_stopped_or_paused(tmp_path):
    entry_gate.reset()
    source, fake, _, _ = build(tmp_path)
    controller = CopierController(SettingsStore(tmp_path), live_backend=FakeEngine(), market_source=source)
    try:
        controller.connect_mt5()
        for action, price in ((controller.start_engine, 2670.0), (controller.toggle_pause, 2671.0),
                              (controller.stop_engine, 2672.0)):
            action()
            assert controller.wait_idle()
            fake.bid = price
            assert controller.market.wait_idle()
            snap = controller.get_market_snapshot()
            assert snap.link == md.CONNECTED and snap.quote("XAUUSD").bid == price
    finally:
        controller.shutdown()
        controller.close_market()
        entry_gate.reset()
    assert not fake.initialized and fake.orders == []


def test_refresh_interval_is_limited_and_saved(tmp_path):
    controller = CopierController(SettingsStore(tmp_path), simulation=True)
    controller.set_refresh_ms(250)
    controller.set_refresh_ms(10)
    assert controller.market.refresh_ms == 250 and SettingsStore(tmp_path).refresh_ms() == 250
    assert controller.market.wait_idle()
    snap = controller.get_market_snapshot()
    assert snap.simulated and len(snap.quotes) == 4 and all(q.bid for q in snap.quotes)
    controller.shutdown()
    controller.close_market()
