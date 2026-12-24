"""CopierController: the only object the UI talks to.

Commands go onto a queue.Queue and run on one worker thread; results come back on
`events`; the UI reads a cached immutable snapshot, so it never blocks on the engine.
"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import json
import time
from typing import Any, Callable, Dict, Optional

import audit
import entry_gate
from dashboard import analytics, intelligence, market as md, market_intel, models as m
from dashboard import health
from dashboard.health import ConnectionMonitor
from dashboard.live_backend import LiveBackend
from dashboard.channels import ChannelStats, channel_stats
from dashboard.log_bridge import LogBridge
from dashboard.settings_store import SettingsStore, parse_channels
from dashboard.sim_backend import SimBackend
from dashboard.telegram_service import ChannelInfo, TelegramService

log = logging.getLogger("copier.dashboard")


class CopierController:
    def __init__(self, store: Optional[SettingsStore] = None, simulation: bool = False,
                 live_backend: Optional[Any] = None, refresh_seconds: float = 1.0,
                 market_source: Optional[Any] = None, telegram: Optional[TelegramService] = None):
        self.store = store or SettingsStore()
        self.restart_required = False
        self.results: Dict[str, Any] = {}  # answers to read-only questions, for the screens
        self._stats: tuple = (0.0, {})
        self._trades: tuple = (None, None)  # (file stamp, trades)
        self.trades_version = 0
        self._us30: tuple = (0.0, [])
        self._records: tuple = (None, {})
        self._audit: tuple = (0.0, [])
        self._policies: dict = {}
        self._atr: dict = {}  # ticket -> [(time, atr, stop)] observed while running
        self.monitor = ConnectionMonitor(self._link_event)
        self._sim_started = time.time()
        self._intel = None
        self.logs = LogBridge()
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self._live = live_backend or LiveBackend(self.store, self.logs)
        self._sim = SimBackend(self.logs)
        self._backend = self._sim if simulation else self._live
        self._attach_market = False
        self._commands: "queue.Queue[Optional[Callable[[], None]]]" = queue.Queue()
        self._refresh = refresh_seconds
        self._snapshot = self._backend.snapshot()
        self.telegram = telegram or TelegramService(
            self.store, engine_client=lambda: getattr(self._live, "telegram_client", lambda: None)(),
            engine_alive=lambda: self._live.alive)
        self._worker = threading.Thread(target=self._work, name="copier-controller", daemon=True)
        self._worker.start()
        self._alerts: queue.Queue = queue.Queue()
        self._alert_thread: Optional[threading.Thread] = None
        self._market_live = market_source or md.Mt5Source(data_dir=self.store.data_dir, on_attach=self.logs.attach)
        self._market_sim = md.SimSource()
        self.market = md.MarketWorker(
            self._market_sim if simulation else self._market_live, self.store.refresh_ms(),
            engine_alive=lambda: self._live.alive, on_error=lambda text: self.events.put(("error", text)))

    # -- market intelligence (information only) ---------------------------------
    @property
    def intel(self) -> market_intel.MarketIntel:
        if self._intel is None:
            self._intel = market_intel.MarketIntel(self.store.data_dir)
        return self._intel

    def market_alerts(self) -> list:
        """New informational alerts. Feeds are only fetched in the background if an alert needs them."""
        intel = self.intel
        if any(v for k, v in intel.alerts.items() if k != "sessions"):
            intel.refresh()
        messages = intel.due_alerts() if any(intel.alerts.values()) else []
        for message in messages:
            self.logs.add("info", f"Market alert: {message}", time.time())
        return messages

    def poll_market_alerts(self) -> list:
        """Alerts found by the last background check, then starts the next one. Safe on the window thread."""
        ready: list = []
        while not self._alerts.empty():
            ready += self._alerts.get_nowait()
        if self._alert_thread is None or not self._alert_thread.is_alive():
            def check() -> None:
                try:
                    self._alerts.put(self.market_alerts())
                except Exception as exc:  # an unreadable feed cache is not worth an error box
                    log.warning(f"Market alerts: {exc}")

            self._alert_thread = threading.Thread(target=check, name="market-alerts", daemon=True)
            self._alert_thread.start()
        return ready

    # -- history (read-only) ----------------------------------------------------
    def data_file(self, setting: str, name: str):
        from pathlib import Path

        return Path(self.store.get(setting) or self.store.data_dir / name)

    def trades(self):
        """Closed trades from the ledger, re-read only when it changes. None when there is no ledger."""
        if self.simulation:
            stamp = "simulated"
        else:
            try:
                info = self.data_file("TRADES_LEDGER_PATH", "trades_ledger.jsonl").stat()
                stamp = (info.st_mtime_ns, info.st_size)
            except OSError:
                stamp = "missing"
        if stamp != self._trades[0]:
            found = (analytics.sample_trades() if stamp == "simulated" else
                     analytics.load_trades(self.data_file("TRADES_LEDGER_PATH", "trades_ledger.jsonl")))
            self._trades = (stamp, found)
            self.trades_version += 1
        extra = self._us30_history()
        if not extra:
            return self._trades[1]
        return sorted([*(self._trades[1] or ()), *extra], key=lambda x: x.closed)

    def _us30_history(self) -> list:
        """US30 results from the broker (live only), refreshed once a minute."""
        at, found = self._us30
        if not self.simulation and time.time() - at > 60:
            self._us30 = (time.time(), found)

            def done(result, error) -> None:
                if result is not None and not error and result != self._us30[1]:
                    self._us30 = (self._us30[0], result)
                    self.trades_version += 1

            self.market.ask(lambda source: source.us30_history(), done)
        return found

    def all_provider_trades(self) -> list:
        return list(self.trades() or ())

    def equity_samples(self, account, span):
        if self.simulation:
            total, rows = 1000.0, []
            for trade in self.trades():
                total += trade.pnl
                if (span[0] is None or analytics.local_day(trade.closed) >= span[0]) and (
                        span[1] is None or analytics.local_day(trade.closed) <= span[1]):
                    rows.append((trade.closed, round(total, 2), round(total + (trade.pnl % 3) - 1.5, 2)))
            return rows
        return analytics.equity_observations(self.store.data_dir / "equity_history.jsonl", account, span)

    def signal_records(self) -> dict:
        """The engine's saved signals. A half-written or unreadable file keeps the last good copy."""
        if self.simulation:
            market = self.get_market_snapshot()
            return intelligence.records_from_positions(market.positions or (), self._sim_started)
        path = health.state_path(self.store)
        try:
            info = path.stat()
            stamp = (info.st_mtime_ns, info.st_size)
            if stamp != self._records[0]:
                loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
                self._records = (stamp, loaded if isinstance(loaded, dict) else {})
        except FileNotFoundError:
            self._records = (None, {})
        except (OSError, ValueError):
            pass
        return self._records[1]

    def signal_views(self) -> list:
        market = self.get_market_snapshot()
        views = intelligence.build(self.signal_records(), market.positions or (), market.quotes)
        now = time.time()
        for view in views:
            for layer in view.open_layers:
                samples = self._atr.setdefault(layer.ticket, [])
                if not samples or (layer.atr, layer.sl) != samples[-1][1:]:
                    samples.append((now, layer.atr, layer.sl))
                    del samples[:-500]
        return views

    def atr_history(self, ticket) -> list:
        return self._atr.get(ticket, [])

    def policies(self, symbol: str):
        """The engine's effective risk settings for a symbol; None until it can be asked."""
        if self.simulation:
            return intelligence.default_policies()
        at, value = self._policies.get(symbol, (0.0, None))
        if time.time() - at > 10:
            self._policies[symbol] = (time.time(), value)

            def done(result, error, symbol=symbol) -> None:
                if result and not error:
                    self._policies[symbol] = (time.time(), intelligence.Policies(*result))

            self.market.ask(lambda source: source.policies(symbol), done)
        return value

    def audit_events(self) -> list:
        if self.simulation:
            positions = [p for p in self.get_market_snapshot().positions or ()]
            rows = [(self._sim_started - 6, "signal_received", None, "BUY XAUUSD parsed (simulated)", {})]
            for i, p in enumerate(positions):
                at = self._sim_started - 4 + i
                rows.append((at, "order_request", p.ticket, "open", {"volume": p.volume, "sl": p.initial_sl}))
                rows.append((at + .5, "broker_response", p.ticket, "Simulated: accepted", {"price": p.entry, "retcode": 10009}))
            return [{"at": at, "kind": kind, "signal": "1001", "chat": "SIM-1", "ticket": ticket, "reason": reason,
                     "data": data} for at, kind, ticket, reason, data in rows]
        at, rows = self._audit
        if time.time() - at > 3:
            rows = audit.query(self.store.data_dir / "audit.db", since=time.time() - 30 * 86400, limit=5000)
            self._audit = (time.time(), rows)
        return rows

    def chart_history(self, overlays) -> tuple:
        """(markers, stop lines) for the charted instrument, in broker server time."""
        market = self.get_market_snapshot()
        key, offset = market.chart_key, market.server_offset
        positions = [p for p in market.positions or () if p.key == key]
        markers, lines = [], []
        if "Open/close markers" in overlays:
            markers = [(p.opened, p.entry, "open", p.side == "BUY") for p in positions if p.opened]
            for trade in (self.trades() or [])[-200:]:
                if not trade.symbol.upper().startswith(key) or trade.dry_run:
                    continue
                if trade.opened and trade.entry:
                    markers.append((trade.opened + offset, trade.entry, "open", trade.side == "BUY"))
                if trade.exit:
                    markers.append((trade.closed + offset, trade.exit, "close", trade.side == "BUY"))
        if "Stop history" in overlays:
            if self.simulation:
                lines = [[(p.opened, p.initial_sl), (p.opened + 1800, p.sl)] for p in positions if p.opened]
            else:
                history = intelligence.stop_history(self.audit_events())
                lines = [[(at + offset, sl) for at, sl in history.get(p.ticket, [])] for p in positions]
        return markers, [line for line in lines if line]

    def trade_costs(self, key: str, tickets) -> None:
        """Commission and swap from the broker's deals, when MT5 is connected."""
        def done(result, error) -> None:
            self.results[f"costs:{key}"] = (time.time(), None if error else result)

        self.market.ask(lambda source: source.deal_costs(tickets), done)

    # -- connection health (reports only) -------------------------------------
    def check_links(self, snap: m.Snapshot, market: md.MarketSnapshot) -> None:
        tg = {"TG CONNECTED": True, "TG DISCONNECTED": False}.get(snap.telegram)
        self.monitor.update("Telegram", None if self.simulation else tg)
        if self.simulation or market.link != md.CONNECTING:
            self.monitor.update("MT5", None if self.simulation else
                                {md.CONNECTED: True, md.FEED_LOST: False, md.ERROR: False}.get(market.link))

    def _link_event(self, level: str, name: str, message: str) -> None:
        self.logs.add(level, message, time.time())
        if not audit.enabled():
            audit.configure(self.store.data_dir / "audit.db", "dry_run" if self.store.is_dry_run() else "live")
        audit.record("connection", reason=message, link=name)

    # -- market data (never trades) ----------------------------------------
    def connect_mt5(self) -> None:
        self.market.connect()

    def disconnect_mt5(self) -> None:
        self.market.disconnect()

    def select_chart(self, key: str, timeframe: str) -> None:
        self.market.select(key, timeframe)

    def set_refresh_ms(self, value: int) -> None:
        if value in md.REFRESH_CHOICES:
            self.market.refresh_ms = value
            self.store.save_refresh_ms(value)

    def get_market_snapshot(self) -> md.MarketSnapshot:
        return self.market.snapshot

    # -- public API (safe to call from the GUI thread) ---------------------
    @property
    def simulation(self) -> bool:
        return self._backend is self._sim

    def start_engine(self) -> None:
        def run() -> None:
            if not self.simulation:
                if self.restart_required:
                    raise RuntimeError("Settings changed since they were loaded. Close and reopen the app first.")
                if self.telegram.busy:
                    raise RuntimeError("Finish or cancel the Telegram sign-in first.")
                account, expected = self.get_market_snapshot().account, self.store.get("MT5_LOGIN")
                if not self.store.is_dry_run() and account and expected and account.login != expected:
                    raise RuntimeError("The MT5 terminal is logged in to a different account from the one "
                                       "configured. Fix this before trading live.")
            self._backend.start()
            # Live: only the engine connects to MT5. The price monitor attaches once it has.
            self._attach_market = not self.simulation

        self._submit(run)

    def stop_engine(self) -> None:
        def run() -> None:
            self._attach_market = False
            self._backend.stop()

        self._submit(run)

    def toggle_pause(self) -> None:
        def run() -> None:
            paused = self._sim.paused if self.simulation else entry_gate.is_paused()
            self._backend.set_paused(not paused)

        self._submit(run)

    def toggle_channel(self, channel_id: str, enabled: bool) -> None:
        self._submit(lambda: self._backend.set_channel(str(channel_id), bool(enabled)))

    def save_settings(self, config: Dict[str, str]) -> None:
        values = dict(config)

        def run() -> None:
            if self.simulation:
                raise RuntimeError("Settings are not saved in Simulation mode.")
            saved, errors = self.store.save(values)
            if errors:
                self.events.put(("error", "\n".join(errors)))
            elif saved:
                self._saved(saved)
            else:
                self.events.put(("info", "Nothing changed."))

        self._submit(run)

    def _saved(self, keys) -> None:
        log.warning(f"Settings saved to .env: {', '.join(keys)}")
        if "config" in sys.modules:  # already loaded, so the old values stay until restart
            self.restart_required = True
        self.events.put(("info", "Saved. Close and reopen the app for changes to take effect."))

    def save_setup(self, changes: Dict[str, str]) -> None:
        values = dict(changes)

        def run() -> None:
            self._need_real("Connection settings are not saved in Simulation mode.")
            saved, errors = self.store.save_setup(values)
            if errors:
                self.events.put(("error", "\n".join(errors)))
            elif saved:
                self._saved(saved)
            else:
                self.events.put(("info", "Nothing changed."))

        self._submit(run)

    def engine_running_elsewhere(self) -> bool:
        """True when another copier (for example `python main.py`) holds this data folder's lock."""
        from startup_checks import acquire_single_instance_lock, release_single_instance_lock

        lock = acquire_single_instance_lock(self.store.get("LOCK_FILE_PATH") or self.store.data_dir / "copier.lock")
        if lock is None:
            return True
        release_single_instance_lock(lock)
        return False

    def _need_real(self, message: str) -> None:
        if self.simulation:
            raise RuntimeError(message)

    # -- channels -------------------------------------------------------------
    def channel_ids(self) -> list:
        if self.simulation:
            return [c.chat_id for c in self._snapshot.channels]
        return self.store.channel_ids()

    def channel_info(self, chat_id: str) -> ChannelInfo:
        if self.simulation:
            names = {c.chat_id: c.name for c in self._snapshot.channels}
            return ChannelInfo(names.get(chat_id, ""), True, "Simulated channel")
        return self.telegram.channels.get(chat_id, ChannelInfo())

    def channel_stats(self) -> Dict[str, ChannelStats]:
        if self.simulation:
            return self._sim.channel_stats()
        ids = tuple(self.channel_ids())
        stamp, cached = self._stats
        if time.monotonic() - stamp > 3 or tuple(cached) != ids:
            self._stats = (time.monotonic(), channel_stats(self.store, ids))
        return self._stats[1]

    def channel_enabled(self, chat_id: str) -> bool:
        if self.simulation:
            return chat_id not in self._sim.disabled
        return entry_gate.is_chat_enabled(chat_id)

    def refresh_channels(self) -> None:
        if not self.simulation:
            self.telegram.refresh_channels(self.channel_ids())

    def add_channel(self, text: str) -> None:
        def run() -> None:
            added = parse_channels(text)
            if len(added) != 1:
                raise RuntimeError("Enter one channel ID or @username.")
            if self.simulation:
                self._sim.add_channel(added[0])
                return
            current = self.store.channel_ids()
            if entry_gate.chat_key(added[0]) in {entry_gate.chat_key(c) for c in current}:
                raise RuntimeError("That channel is already in the list.")
            if current == ["-1001234567890"]:
                current = []
            saved, errors = self.store.save_setup({"CHANNEL_IDS": ",".join([*current, added[0]])})
            if errors:
                raise RuntimeError("\n".join(errors))
            if saved:
                self._saved(saved)

        self._submit(run)

    def remove_channel(self, chat_id: str) -> None:
        def run() -> None:
            if self.simulation:
                self._sim.remove_channel(chat_id)
                return
            current = self.store.channel_ids()
            left = [c for c in current if c != chat_id]
            if not left:
                raise RuntimeError("Keep at least one channel. Add the new one first, or disable this one.")
            if channel_stats(self.store, [chat_id])[chat_id].open_records:
                raise RuntimeError("This channel still has open trades or pending orders. Disable it instead, and "
                                   "remove it after they close.")
            saved, errors = self.store.save_setup({"CHANNEL_IDS": ",".join(left)})
            if errors:
                raise RuntimeError("\n".join(errors))
            if saved:
                self._saved(saved)

        self._submit(run)

    # -- read-only broker questions --------------------------------------------
    def validate_symbol(self, key: str, name: str) -> None:
        def done(result, error) -> None:
            self.results[f"symbol:{key}"] = (time.time(), error or result or f"{name} is available.",
                                             not (error or result))

        self.market.ask(lambda source: source.check_symbol(name), done)

    def discover_symbols(self, key: str) -> None:
        def done(result, error) -> None:
            self.results[f"discover:{key}"] = (time.time(), tuple(result or ()), error)

        self.market.ask(lambda source: source.discover(key), done)

    def test_mt5(self) -> None:
        """Attach read-only, then run the engine's own preflight and report it."""
        self.connect_mt5()

        def work(source) -> str:
            if self.simulation:
                return "Simulation: no broker is contacted."
            if not source.connected:
                raise RuntimeError(source.error or "MT5 is not connected.")
            return source.preflight()

        def done(result, error) -> None:
            self.results["mt5"] = (time.time(), error or result, not error and result.startswith(("Passed", "Simul")))

        self.market.ask(work, done)

    def simulate_signal(self) -> None:
        self._submit(lambda: self._backend.simulate_signal())

    def set_simulation(self, enabled: bool) -> None:
        def run() -> None:
            if self._live.alive:
                raise RuntimeError("Stop the engine before switching mode.")
            self._backend = self._sim if enabled else self._live
            self.market.use(self._market_sim if enabled else self._market_live)

        self._submit(run)

    def get_dashboard_snapshot(self) -> m.Snapshot:
        return self._snapshot

    @property
    def engine_alive(self) -> bool:
        return self._live.alive

    def shutdown(self) -> None:
        """Ask the engine to stop (positions and pending orders are left untouched) and end the worker."""
        self._submit(lambda: self._live.stop())
        self._commands.put(None)
        if self.telegram.busy:
            self.telegram.cancel()

    def close_market(self) -> None:
        """Call after the engine has stopped."""
        self.market.shutdown()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        done = threading.Event()
        self._commands.put(done.set)
        return done.wait(timeout)

    # -- worker ------------------------------------------------------------
    def _submit(self, command: Callable[[], None]) -> None:
        def run() -> None:
            command()
            self._snapshot = self._backend.snapshot()

        self._commands.put(run)

    def _tick(self) -> None:
        self._snapshot = snap = self._backend.snapshot()
        if not self._attach_market:
            return
        if snap.mt5 in ("MT5 CONNECTED", "MT5 NOT USED (DRY RUN)"):
            self._attach_market = False
            self.market.connect()
        elif snap.engine == m.STOPPED:
            self._attach_market = False

    def _work(self) -> None:
        while True:
            try:
                command = self._commands.get(timeout=self._refresh)
            except queue.Empty:
                command = self._tick
            if command is None:
                return
            try:
                command()
            except Exception as exc:
                log.error(f"Dashboard command failed: {exc}")
                self.events.put(("error", str(exc)))
