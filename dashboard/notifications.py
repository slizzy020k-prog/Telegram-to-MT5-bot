"""Desktop notification choice, de-duplication and rate limit. Information only."""

from __future__ import annotations

import time
from collections import deque
from typing import Callable, Dict, Optional, Tuple

INFO, WARNING, CRITICAL = 0, 1, 2
SEVERITIES = ("Everything", "Warnings and errors", "Errors only")
CATEGORIES: Dict[str, Tuple[str, int]] = {
    "signal_received": ("Signal received", INFO), "signal_rejected": ("Signal rejected", WARNING),
    "opened": ("Trade opened", INFO), "closed": ("Trade closed", INFO),
    "stop_loss": ("Stop-loss triggered", WARNING), "take_profit": ("Take-profit reached", INFO),
    "breakeven": ("Breakeven activated", INFO), "lost": ("Connection lost", WARNING),
    "restored": ("Connection restored", INFO), "risk": ("Risk protection", WARNING),
    "error": ("Critical system error", CRITICAL), "market": ("High-impact event", INFO),
}
REPEAT_AFTER, BURST, WINDOW = 300.0, 4, 30.0


def classify(event: dict) -> Optional[Tuple[str, str]]:
    """(category, message) for an audit event, or None when it is not worth interrupting for."""
    kind, reason = event.get("kind"), str(event.get("reason") or "")
    data = event.get("data") or {}
    if kind == "signal_received" or (kind == "signal_rejected" and event.get("signal")) \
            or (kind == "breakeven" and event.get("ticket")):  # not every log line that mentions them
        return kind, reason
    if kind == "broker_response" and data.get("retcode") == 10009 and data.get("opening"):
        return "opened", f"{event.get('symbol') or ''} order filled at {data.get('price')}".strip()
    if kind == "position_closed":
        text = f"{event.get('symbol') or 'Trade'} closed: {reason}, {data.get('pnl')} {data.get('currency') or ''}"
        upper = reason.upper()
        category = ("stop_loss" if "STOP_LOSS" in upper or upper in ("SL", "STOP LOSS") else
                    "take_profit" if upper.startswith("TP") or "TAKE_PROFIT" in upper else "closed")
        return category, text.strip()
    if kind == "risk_check" and any(w in reason.lower() for w in ("loss", "drawdown", "cap", "force")):
        return "risk", reason
    if kind == "connection":
        lower = reason.lower()
        if "restored" in lower or "reconnected" in lower:
            return "restored", reason
        return ("lost", reason) if "lost" in lower or "disconnected" in lower else None
    if kind == "error":
        return "error", reason
    return None


class Notifier:
    def __init__(self, send: Callable[[str, str], None], clock: Callable[[], float] = time.time):
        self._send, self._clock = send, clock
        self.enabled = False
        self.minimum = INFO
        self.muted: set = set()
        self._recent: Dict[Tuple[str, str], float] = {}
        self._sent: deque = deque()
        self.suppressed = 0

    def notify(self, category: str, message: str) -> bool:
        title, severity = CATEGORIES[category]
        if not self.enabled or category in self.muted or severity < self.minimum:
            return False
        now = self._clock()
        key = (category, message)
        if now - self._recent.get(key, -1e18) < REPEAT_AFTER:
            return False
        while self._sent and now - self._sent[0] > WINDOW:
            self._sent.popleft()
        if len(self._sent) >= BURST and severity < CRITICAL:
            self.suppressed += 1
            return False
        self._recent[key] = now
        if len(self._recent) > 500:
            self._recent = {k: v for k, v in self._recent.items() if now - v < REPEAT_AFTER}
        self._sent.append(now)
        if self.suppressed:
            message += f"  (+{self.suppressed} more in System Logs)"
            self.suppressed = 0
        self._send(title, message[:200])
        return True
