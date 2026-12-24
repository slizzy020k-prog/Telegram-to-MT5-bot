"""Read-only checks of the saved trade state and connection health. Changes and recreates nothing."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from dashboard import market as md
from dashboard.diagnostics import FAIL, WARN, Issue
from dashboard.settings_store import SettingsStore

_OPEN = ("ACTIVE", "BE_APPLIED", "PARTIAL_CLOSED", "RUNNER_ACTIVE")


def state_path(store: SettingsStore) -> Path:
    return Path(store.get("STATE_FILE_PATH") or store.data_dir / "signals_state.json")


def state_issues(store: SettingsStore, market: md.MarketSnapshot) -> List[Issue]:
    path = state_path(store)
    issues: List[Issue] = []
    recent = []
    for backup in path.parent.glob(path.stem + ".bak.*"):
        stamp = backup.suffix.lstrip(".")
        if stamp.isdigit() and time.time() - int(stamp) < 7 * 86400:
            recent.append(backup.name)
    if recent:
        issues.append(Issue(FAIL, "A corrupted trade-state file was set aside in the last 7 days",
                            f"Check open positions in MT5 by hand. The old file is {sorted(recent)[-1]}."))
    records: dict = {}
    if path.exists():
        try:
            records = json.loads(path.read_text(encoding="utf-8") or "{}")
            if not isinstance(records, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as exc:
            return issues + [Issue(FAIL, "The trade-state file cannot be read",
                                   f"{type(exc).__name__}. Back it up before starting the engine.")]
    # Comparing with the broker needs real, current positions.
    if market.simulated or market.link != md.CONNECTED or market.positions is None or store.is_dry_run():
        return issues
    tracked = set()
    for key, record in records.items():
        if not str(key).startswith("_") and isinstance(record, dict) and record.get("status") in _OPEN:
            tracked.update(int(t) for t in record.get("market_tickets") or [] if str(t).isdigit())
    at_broker = {p.ticket for p in market.positions if p.bot}
    if tracked - at_broker:
        missing = ", ".join(f"#{t}" for t in sorted(tracked - at_broker)[:5])
        issues.append(Issue(WARN, f"Tracked as open but not at the broker: {missing}",
                            "The engine reconciles these when it runs; nothing is reopened."))
    if at_broker - tracked:
        unknown = ", ".join(f"#{t}" for t in sorted(at_broker - tracked)[:5])
        issues.append(Issue(WARN, f"Copier positions missing from saved state: {unknown}",
                            "They may not be fully managed. Check them in MT5."))
    return issues


class ConnectionMonitor:
    """Notices losses and recoveries. It only reports: it never starts, stops or unpauses anything."""

    def __init__(self, notify: Callable[[str, str, str], None], clock: Callable[[], float] = time.time):
        self._notify = notify  # (level, link name, message)
        self._clock = clock
        self._lost: Dict[str, float] = {}
        self.last_ok: Dict[str, float] = {}
        self.failures: List[tuple] = []  # (time, link)

    def update(self, name: str, ok: Optional[bool]) -> None:
        """ok=None means not in use (stopped or disconnected on purpose): nothing to report."""
        now = self._clock()
        if ok is None:
            self._lost.pop(name, None)
            self.last_ok.pop(name, None)
        elif ok:
            since = self._lost.pop(name, None)
            if since is not None:
                self._notify("SUCCESS", name, f"{name} connection restored after {int(now - since)}s.")
            self.last_ok[name] = now
        elif name in self.last_ok and name not in self._lost:
            self._lost[name] = now
            self.failures = (self.failures + [(now, name)])[-20:]
            self._notify("WARNING", name, f"{name} connection lost. Waiting for it to recover.")

    @property
    def down(self) -> List[str]:
        return sorted(self._lost)
