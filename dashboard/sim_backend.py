"""Pure in-memory demo data. Imports nothing from the engine, so it cannot reach MT5 or Telegram."""

from __future__ import annotations

import random
import time
from dataclasses import replace
from typing import List

from dashboard import models as m
from dashboard.channels import ChannelStats
from dashboard.log_bridge import LogBridge

_CHANNELS = (("SIM-1", "Simulated Gold Channel"), ("SIM-2", "Simulated Crypto Channel"))


class SimBackend:
    mode = m.SIMULATION

    def __init__(self, logs: LogBridge, seed: int | None = None):
        self.logs = logs
        self._random = random.Random(seed)
        self.running = False
        self.paused = False
        self.disabled: set = set()
        self.channels: List[tuple] = list(_CHANNELS)
        self.rows: List[m.SignalRow] = []
        self.balance = 10_000.0
        self.realized = 0.0
        self.received = self.executed = self.failed = 0

    def _log(self, level: str, message: str) -> None:
        self.logs.add(level, f"[SIMULATION] {message}", time.time())

    def start(self) -> None:
        self.running = True
        self._log("SUCCESS", "Simulated engine started. Nothing is connected to Telegram or MT5.")

    def stop(self) -> None:
        self.running = False
        self._log("INFO", "Simulated engine stopped.")

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        self._log("WARNING" if paused else "INFO", "Parsing paused." if paused else "Parsing resumed.")

    def set_channel(self, chat_id: str, enabled: bool) -> None:
        (self.disabled.discard if enabled else self.disabled.add)(chat_id)
        self._log("INFO", f"Channel {chat_id} {'enabled' if enabled else 'disabled'}.")

    def add_channel(self, chat_id: str) -> None:
        if chat_id not in dict(self.channels):
            self.channels.append((chat_id, "Simulated channel " + chat_id))

    def remove_channel(self, chat_id: str) -> None:
        self.channels = [c for c in self.channels if c[0] != chat_id]

    def channel_stats(self):
        result = {}
        for chat_id, name in self.channels:
            rows = [r for r in list(self.rows) if r.channel == name]
            result[chat_id] = ChannelStats(
                max((r.time for r in rows), default=None), len(rows),
                sum(r.status not in ("SKIPPED", "FAILED") for r in rows),
                sum(r.status in ("SKIPPED", "FAILED") for r in rows),
                sum(r.status in ("FILLED", "TP1 HIT", "SL → BE") for r in rows), 0, None, "SIM")
        return result

    def simulate_signal(self) -> None:
        if not self.running:
            self.start()
        index = self._random.randrange(len(_CHANNELS))
        chat_id, name = _CHANNELS[index]
        symbol, price, step = (("XAUUSD", 3890.0, 5.0), ("BTCUSD", 95000.0, 300.0))[index]
        side = self._random.choice(("BUY", "SELL"))
        sign = 1 if side == "BUY" else -1
        price = round(price + self._random.uniform(-step, step), 2)
        self.received += 1
        self._log("INFO", f"Signal received from {name}: {side} {symbol} @ {price}")
        if self.paused or chat_id in self.disabled:
            status, lot = "SKIPPED", None
            self._log("WARNING", "Signal skipped: parsing paused or channel disabled.")
        elif self._random.random() < 0.8:
            status, lot = "FILLED", 0.01
            self.executed += 1
            self.realized += round(self._random.uniform(-8, 14), 2)
            self._log("SUCCESS", "Signal parsed, validated and filled (no real order).")
        else:
            status, lot = "FAILED", None
            self.failed += 1
            self._log("ERROR", "Simulated broker rejection (no real order).")
        self.rows.insert(0, m.SignalRow(
            time.time(), name, symbol, side, lot,
            round(price - sign * step, 2), round(price + sign * step, 2), status,
        ))
        # Older fills progress so the lifecycle badges can be seen.
        for i, row in enumerate(self.rows[1:4], start=1):
            nxt = {"FILLED": "TP1 HIT", "TP1 HIT": "SL → BE", "SL → BE": "CLOSED"}.get(row.status)
            if nxt and self._random.random() < 0.5:
                self.rows[i] = replace(row, status=nxt)
        del self.rows[50:]

    def snapshot(self) -> m.Snapshot:
        open_rows = [r for r in self.rows if r.status in ("FILLED", "TP1 HIT", "SL → BE")]
        engine = m.STOPPED if not self.running else (m.PAUSED if self.paused else m.RUNNING)
        return m.Snapshot(
            mode=self.mode, engine=engine, paused=self.paused,
            telegram="TG SIMULATED", mt5="SIMULATION MODE",
            balance=round(self.balance + self.realized, 2), currency="SIM",
            day_pct=round(100.0 * self.realized / self.balance, 2),
            open_pl=round(3.5 * len(open_rows), 2), active_trades=len(open_rows),
            received=self.received, executed=self.executed, failed=self.failed,
            signals=tuple(self.rows),
            channels=tuple(m.Channel(c, n, c not in self.disabled) for c, n in self.channels),
            detail="All figures on this screen are made up for testing.",
        )
