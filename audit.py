"""Append-only execution audit trail in SQLite (audit.db in the data folder).

Recording never blocks or breaks trading: events go onto a bounded queue, one background thread
writes them, and every failure is swallowed. Nothing is recorded until configure() is called.
Reasons are the engine's own words; nothing is inferred.
"""

from __future__ import annotations

import atexit
import json
import logging
import queue
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from dashboard.redact import redact

_COLUMNS = ("at", "mode", "kind", "signal", "chat", "ticket", "symbol", "reason", "data")
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at REAL NOT NULL, mode TEXT, kind TEXT NOT NULL,"
    " signal TEXT, chat TEXT, ticket INTEGER, symbol TEXT, reason TEXT, data TEXT)",
    "CREATE INDEX IF NOT EXISTS events_at ON events(at)",
    "CREATE INDEX IF NOT EXISTS events_signal ON events(signal)",
    "CREATE INDEX IF NOT EXISTS events_ticket ON events(ticket)",
)
_ACTIONS = {1: "deal", 5: "place_pending", 6: "modify_stops", 7: "modify_pending", 8: "cancel_pending"}

_queue: "queue.Queue[Optional[tuple]]" = queue.Queue(maxsize=5000)
_thread: Optional[threading.Thread] = None
_path: Optional[Path] = None
_mode = ""
dropped = 0


def configure(path: Any, mode: str) -> None:
    global _path, _mode, _thread
    _path, _mode = Path(path), mode
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(target=_write, name="audit-writer", daemon=True)
        _thread.start()


def enabled() -> bool:
    return _path is not None


def record(kind: str, *, signal: Any = None, chat: Any = None, ticket: Any = None, symbol: Any = None,
           reason: str = "", **values: Any) -> None:
    global dropped
    if _path is None:
        return
    try:
        number = int(ticket) if str(ticket).isdigit() else None
        row = (time.time(), _mode, str(kind), None if signal is None else str(signal),
               None if chat is None else str(chat), number, None if symbol is None else str(symbol),
               redact(str(reason))[:600], redact(json.dumps(values, default=str))[:2000] if values else None)
        _queue.put_nowait((_path, row))
    except queue.Full:
        dropped += 1
    except Exception:
        dropped += 1


def pending() -> int:
    return _queue.qsize()


def flush(timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while _queue.unfinished_tasks:
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def close() -> None:
    global _path
    flush(2.0)
    _path = None


def _write() -> None:
    global dropped
    connections: Dict[Path, sqlite3.Connection] = {}
    warned = False
    while True:
        item = _queue.get()
        try:
            path, row = item
            db = connections.get(path)
            if db is None or not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                db = connections[path] = sqlite3.connect(str(path), timeout=5)
                db.execute("PRAGMA journal_mode=WAL")
                for statement in _SCHEMA:
                    db.execute(statement)
            db.execute(f"INSERT INTO events ({','.join(_COLUMNS)}) VALUES ({','.join('?' * len(_COLUMNS))})", row)
            db.commit()
        except Exception as exc:
            dropped += 1
            if not warned:
                warned = True
                print(f"Audit trail is not being saved: {exc}", file=sys.stderr)
        finally:
            _queue.task_done()


def query(path: Any, *, signal: Any = None, ticket: Optional[int] = None, chat: Any = None,
          since: float = 0.0, limit: int = 500) -> List[Dict[str, Any]]:
    """Newest last. Read-only; an absent or unreadable database gives an empty list."""
    where, args = ["at >= ?"], [since]
    for column, value in (("signal", signal), ("ticket", ticket), ("chat", chat)):
        if value is not None:
            where.append(f"{column} = ?")
            args.append(value if column == "ticket" else str(value))
    sql = f"SELECT {','.join(_COLUMNS)} FROM events WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?"
    try:
        db = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=2)
        try:
            rows = db.execute(sql, (*args, limit)).fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return []
    events = [dict(zip(_COLUMNS, row)) for row in reversed(rows)]
    for event in events:
        try:
            event["data"] = json.loads(event["data"]) if event["data"] else {}
        except ValueError:
            event["data"] = {}
    return events


# -- broker requests ----------------------------------------------------------
def order_request(request: Dict[str, Any]) -> None:
    if _path is None:
        return
    try:
        action = _ACTIONS.get(request.get("action"), str(request.get("action")))
        if action == "deal":
            action = "close" if request.get("position") else "open"
        record("order_request", ticket=request.get("position") or request.get("order"),
               symbol=request.get("symbol"), reason=action,
               **{k: request[k] for k in ("type", "volume", "price", "sl", "tp", "comment") if k in request})
    except Exception:
        pass


def broker_response(request: Dict[str, Any], result: Any) -> None:
    if _path is None:
        return
    try:
        record("broker_response",
               ticket=request.get("position") or request.get("order") or getattr(result, "order", None),
               symbol=request.get("symbol"), reason=str(getattr(result, "comment", "no response from broker")),
               retcode=getattr(result, "retcode", None), order=getattr(result, "order", None),
               price=getattr(result, "price", None),
               opening=request.get("action") == 1 and not request.get("position"))
    except Exception:
        pass


# -- the engine's own log lines --------------------------------------------------
_KINDS = tuple((kind, re.compile(pattern)) for kind, pattern in (
    ("r_lock", r"(?i)\br-lock"),
    ("mfe", r"\bMFE\b"),
    ("breakeven", r"(?i)break-?even|\bto BE\b|\bAuto-BE\b"),
    ("atr_trail", r"(?i)\btrail"),
    ("risk_check", r"(?i)lot cap|daily loss|drawdown|float(ing)? (loss|cap)|spread (guard|too)|blackout"),
    ("signal_rejected", r"(?i)not executed|rejected|skipp|blocked|aborted"),
    ("connection", r"(?i)connection|reconnect|disconnect"),
    ("recovery", r"(?i)hydrat|reconcil|backfill|state file|orphan"),
    ("take_profit", r"\bTP[1-5]\b.*(?i:hit|reached|lift|cleared|bank)"),
    ("stop_change", r"(?i)modified (position|pending)|SL/TP|stop.?loss"),
    ("position", r"(?i)opened market|placed (limit|stop)|closed (market )?position|partial close|cancelled pending"),
    ("signal", r"(?i)pre-flight|new signal|parsed"),
))
_TICKET = re.compile(r"(?i)(?:#|ticket[ =]#?)(\d{5,})")
_SIGNAL = re.compile(r"(?i)\b(?:msg(?: id)?|signal|message_id=)\s*#?(\d+)\b")
_SYMBOL = re.compile(r"\b(XAUUSD(?:\.\w+)?|BTCUSD(?:\.\w+)?|DJ30(?:\.\w+)?|US30)\b")


class LogHandler(logging.Handler):
    """Copies the engine's decision messages into the audit trail."""

    def emit(self, log_record: logging.LogRecord) -> None:
        try:
            if _path is None:
                return
            message = log_record.getMessage()
            kind = next((k for k, pattern in _KINDS if pattern.search(message)), None)
            if kind is None:
                if log_record.levelno < logging.WARNING:
                    return
                kind = "warning" if log_record.levelno < logging.ERROR else "error"
            ticket, signal, symbol = _TICKET.search(message), _SIGNAL.search(message), _SYMBOL.search(message)
            record(kind, ticket=ticket and ticket.group(1), signal=signal and signal.group(1),
                   symbol=symbol and symbol.group(1), reason=message)
        except Exception:
            pass


_handler = LogHandler(logging.INFO)


def attach(logger: logging.Logger) -> None:
    if _handler not in logger.handlers:
        logger.addHandler(_handler)


atexit.register(close)
