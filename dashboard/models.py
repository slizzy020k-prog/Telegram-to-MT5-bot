"""Immutable snapshots handed from backends to the UI. `None` always means "unavailable", never zero."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional, Tuple

SIMULATION, DRY_RUN, LIVE = "SIMULATION MODE", "DRY RUN", "LIVE"
STOPPED, STARTING, RUNNING, PAUSED = "ENGINE STOPPED", "ENGINE STARTING", "ENGINE RUNNING", "ENGINE PAUSED"
STOPPING, ERROR, HALTED = "ENGINE STOPPING", "CONNECTION ERROR", "TRADING HALTED"


@dataclass(frozen=True)
class SignalRow:
    time: float
    channel: str
    symbol: str
    side: str
    lot: Optional[float]
    sl: Optional[float]
    tp: Optional[float]
    status: str


@dataclass(frozen=True)
class Channel:
    chat_id: str
    name: str
    enabled: bool


@dataclass(frozen=True)
class Snapshot:
    mode: str
    engine: str = STOPPED
    paused: bool = False
    telegram: str = "TG NOT STARTED"
    mt5: str = "MT5 NOT STARTED"
    balance: Optional[float] = None
    currency: str = ""
    day_pct: Optional[float] = None
    open_pl: Optional[float] = None
    active_trades: Optional[int] = None
    received: Optional[int] = None
    executed: Optional[int] = None
    failed: Optional[int] = None
    signals: Tuple[SignalRow, ...] = ()
    channels: Tuple[Channel, ...] = ()
    running_values: Tuple[Tuple[str, str], ...] = ()
    detail: str = ""

    @property
    def success_rate(self) -> Optional[float]:
        if self.executed is None or self.failed is None or not (self.executed + self.failed):
            return None
        return 100.0 * self.executed / (self.executed + self.failed)


def replace_detail(snapshot: Snapshot, detail: str) -> Snapshot:
    return replace(snapshot, detail=detail)
