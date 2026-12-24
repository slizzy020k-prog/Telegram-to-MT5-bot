"""Operator switches that block NEW orders only (stdlib, thread-safe).

Closing, cancelling and stop/target changes never consult this module. With nothing
paused or disabled (the default for `python main.py`) it has no effect.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, Iterable, Iterator, List, Optional

import audit

_lock = threading.Lock()
_paused = False
_disabled: frozenset = frozenset()

# Telegram chat whose message is being processed. asyncio tasks and asyncio.to_thread
# copy the context, so delayed entries and worker-thread order calls keep it.
_source_chat: contextvars.ContextVar = contextvars.ContextVar("entry_source_chat", default=None)

# Entry signals seen by this process (read by the dashboard, never by trading logic).
_signals: Deque[Dict[str, Any]] = deque(maxlen=200)

# Refused signals, saved so that an edit after a restart cannot execute them.
_skipped: List[str] = []
_skip_file: Optional[str] = None


def use_skip_file(path: Any) -> None:
    global _skip_file, _skipped
    with _lock:
        _skip_file = str(path)
        try:
            with open(_skip_file, encoding="utf-8") as handle:
                saved = [str(item) for item in json.load(handle)]
        except FileNotFoundError:
            saved = []
        except (OSError, ValueError, TypeError) as exc:
            raise RuntimeError(f"Cannot read {_skip_file}; fix or delete it before starting: {exc}") from exc
        _skipped = list(dict.fromkeys(saved + _skipped))[-1000:]


def chat_key(chat_id: Any) -> str:
    """Canonical form so `-100123`, `123` and `"-100123"` compare equal."""
    text = str(chat_id).strip()
    if text.startswith("-100") and text[4:].isdigit():
        return text[4:]
    return text.lstrip("-") if text.lstrip("-").isdigit() else text.lower()


def set_paused(paused: bool) -> None:
    global _paused
    with _lock:
        _paused = bool(paused)


def is_paused() -> bool:
    return _paused


def set_disabled_chats(chat_ids: Iterable[Any]) -> None:
    global _disabled
    with _lock:
        _disabled = frozenset(chat_key(c) for c in chat_ids)


def load_disabled_file(path: Any) -> None:
    """Apply the dashboard's channel switches, so every way of starting the copier enforces them."""
    try:
        with open(str(path), encoding="utf-8") as handle:
            disabled = json.load(handle).get("disabled_channels")
        if disabled is None:
            return
        if not isinstance(disabled, list):
            raise ValueError("disabled_channels is not a list")
    except FileNotFoundError:
        return
    except (OSError, ValueError, AttributeError) as exc:
        raise RuntimeError(f"Cannot read {path}; fix or delete it before starting: {exc}") from exc
    set_disabled_chats(disabled)


def is_chat_enabled(chat_id: Any) -> bool:
    return chat_id is None or chat_key(chat_id) not in _disabled


def block_reason(chat_id: Any = None) -> Optional[str]:
    """Why a new order must not be sent now, or None when entries are allowed."""
    if _paused:
        return "parsing is paused from the dashboard"
    chat = chat_id if chat_id is not None else _source_chat.get()
    if not is_chat_enabled(chat):
        return f"channel {chat} is disabled in the dashboard"
    return None


def source_chat() -> Any:
    """The chat whose message is being handled, or None."""
    return _source_chat.get()


@contextlib.contextmanager
def from_chat(chat_id: Any) -> Iterator[None]:
    token = _source_chat.set(chat_id)
    try:
        yield
    finally:
        _source_chat.reset(token)


def record_signal(chat_id: Any, msg_id: Any, symbol: str, direction: str, skipped: Optional[str] = None) -> None:
    audit.record("signal_rejected" if skipped else "signal_received", signal=msg_id, chat=chat_id, symbol=symbol,
                 reason=skipped or f"{direction} {symbol} parsed", direction=direction)
    with _lock:
        _signals.append({
            "chat_id": chat_id, "msg_id": msg_id, "symbol": symbol, "direction": direction,
            "skipped": skipped, "at": time.time(),
        })
        key = f"{chat_key(chat_id)}:{msg_id}"
        if skipped and key not in _skipped:
            _skipped.append(key)
            del _skipped[:-1000]
            if _skip_file:
                with open(_skip_file + ".tmp", "w", encoding="utf-8") as handle:
                    json.dump(_skipped, handle)
                os.replace(_skip_file + ".tmp", _skip_file)


def was_skipped(chat_id: Any, msg_id: Any) -> bool:
    """A signal refused while paused/disabled must never execute later through an edit."""
    with _lock:
        return f"{chat_key(chat_id)}:{msg_id}" in _skipped


def recent_signals() -> list:
    with _lock:
        return [dict(s) for s in _signals]


def reset() -> None:
    set_paused(False)
    set_disabled_chats(())
    global _skip_file
    with _lock:
        _signals.clear()
        _skipped.clear()
        _skip_file = None
