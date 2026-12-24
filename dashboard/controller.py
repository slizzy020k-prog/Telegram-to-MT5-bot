"""CopierController: the only object the UI talks to.

Commands go onto a queue.Queue and run on one worker thread; results come back on
`events`; the UI reads a cached immutable snapshot, so it never blocks on the engine.
"""

from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Callable, Dict, Optional

import entry_gate
from dashboard import market as md, models as m
from dashboard.live_backend import LiveBackend
from dashboard.log_bridge import LogBridge
from dashboard.settings_store import SettingsStore
from dashboard.sim_backend import SimBackend

log = logging.getLogger("copier.dashboard")


class CopierController:
    def __init__(self, store: Optional[SettingsStore] = None, simulation: bool = False,
                 live_backend: Optional[Any] = None, refresh_seconds: float = 1.0,
                 market_source: Optional[Any] = None):
        self.store = store or SettingsStore()
        self.logs = LogBridge()
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self._live = live_backend or LiveBackend(self.store, self.logs)
        self._sim = SimBackend(self.logs)
        self._backend = self._sim if simulation else self._live
        self._commands: "queue.Queue[Optional[Callable[[], None]]]" = queue.Queue()
        self._refresh = refresh_seconds
        self._snapshot = self._backend.snapshot()
        self._worker = threading.Thread(target=self._work, name="copier-controller", daemon=True)
        self._worker.start()
        self._market_live = market_source or md.Mt5Source(data_dir=self.store.data_dir, on_attach=self.logs.attach)
        self._market_sim = md.SimSource()
        self.market = md.MarketWorker(
            self._market_sim if simulation else self._market_live, self.store.refresh_ms(),
            engine_alive=lambda: self._live.alive, on_error=lambda text: self.events.put(("error", text)))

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
        self._submit(lambda: self._backend.start())

    def stop_engine(self) -> None:
        self._submit(lambda: self._backend.stop())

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
                log.warning(f"Settings saved to .env: {', '.join(saved)}")
                self.events.put(("info", "Saved. Close and reopen the app for changes to take effect."))
            else:
                self.events.put(("info", "Nothing changed."))

        self._submit(run)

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

    def _work(self) -> None:
        while True:
            try:
                command = self._commands.get(timeout=self._refresh)
            except queue.Empty:
                command = lambda: setattr(self, "_snapshot", self._backend.snapshot())
            if command is None:
                return
            try:
                command()
            except Exception as exc:
                log.error(f"Dashboard command failed: {exc}")
                self.events.put(("error", str(exc)))
