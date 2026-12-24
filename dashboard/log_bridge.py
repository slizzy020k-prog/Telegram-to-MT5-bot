"""Adapter over the copier's existing logger: a bounded, thread-safe copy of its records."""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Deque, List, Tuple

from dashboard.redact import redact

LogEntry = Tuple[int, float, str, str]  # sequence, timestamp, level, message
_SUCCESS_MARKERS = ("successfully", "Opened Market", "Placed Limit", "Placed Stop", "is LIVE")


class LogBridge(logging.Handler):
    def __init__(self, capacity: int = 2000):
        super().__init__(logging.INFO)
        self._entries: Deque[LogEntry] = deque(maxlen=capacity)
        self._seq = 0
        self._guard = threading.Lock()

    def add(self, level: str, message: str, created: float) -> None:
        with self._guard:
            self._seq += 1
            self._entries.append((self._seq, created, level, redact(message)))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.levelno >= logging.ERROR:
                level = "ERROR"
            elif record.levelno >= logging.WARNING:
                level = "WARNING"
            else:
                level = "SUCCESS" if any(m in message for m in _SUCCESS_MARKERS) else "INFO"
            self.add(level, message, record.created)
        except Exception:
            self.handleError(record)

    def since(self, seq: int) -> List[LogEntry]:
        with self._guard:
            return [e for e in self._entries if e[0] > seq]

    def attach(self) -> None:
        """Call only AFTER `main` is imported: its setup_logger() skips a logger that has handlers."""
        for name in ("copier", "telethon"):
            log = logging.getLogger(name)
            if self not in log.handlers:
                log.addHandler(self)
