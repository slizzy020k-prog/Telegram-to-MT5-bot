"""The one path to `MetaTrader5.initialize()` in this process.

The engine and the read-only market monitor share one terminal. Two initialize calls at the same
moment can fail on Windows with "IPC send failed" or "IPC timeout", so they take turns here, each
with a time limit. Nothing here places, changes or closes an order.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Tuple


def _timeout_ms() -> int:
    try:
        return min(60_000, max(1_000, int(os.getenv("MT5_INIT_TIMEOUT_MS", "5000"))))
    except ValueError:
        return 5_000


_lock = threading.Lock()
HELP = "Open MetaTrader 5, log in to your account, then try again."


def busy() -> bool:
    """True while a connection attempt is in progress; other MT5 calls should wait."""
    return _lock.locked()


def initialize(module: Any, path: str = "") -> Tuple[bool, str]:
    """(connected, message). Never waits longer than about two time limits."""
    timeout = _timeout_ms()
    if not _lock.acquire(timeout=timeout / 1000 + 2):
        return False, f"MetaTrader 5 is not answering an earlier connection attempt. {HELP}"
    try:
        options = {"timeout": timeout}
        if path:
            options["path"] = path
        try:
            connected = module.initialize(**options)
        except TypeError:  # a build or stand-in that does not take a time limit
            options.pop("timeout")
            connected = module.initialize(**options)
        if connected:
            return True, ""
        return False, f"Could not connect to MetaTrader 5 ({module.last_error()}). {HELP}"
    finally:
        _lock.release()
