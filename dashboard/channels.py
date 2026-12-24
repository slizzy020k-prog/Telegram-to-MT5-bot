"""Per-channel figures, read from the copier's own state file and trade ledger. Never writes."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

import entry_gate
from dashboard.settings_store import SettingsStore

_OPEN = ("ACTIVE", "BE_APPLIED", "PARTIAL_CLOSED", "RUNNER_ACTIVE", "PENDING", "PENDING_DELAY")
_REFUSED = ("CLOSED", "FULL_CLOSED", "INVALIDATED_TP1", "ABORTED_PRICE_GUARD")


@dataclass(frozen=True)
class ChannelStats:
    """None means unavailable, never zero."""

    last_signal: Optional[float] = None
    received: Optional[int] = None
    executed: Optional[int] = None
    rejected: Optional[int] = None
    open_positions: Optional[int] = None
    open_records: int = 0
    realised: Optional[float] = None
    currency: str = ""


def _when(value: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _path(store: SettingsStore, key: str, name: str) -> Path:
    return Path(store.get(key) or store.data_dir / name)


def _records(store: SettingsStore) -> Optional[list]:
    try:
        state = json.loads(_path(store, "STATE_FILE_PATH", "signals_state.json").read_text(encoding="utf-8"))
        return [(str(k).rsplit(":", 1)[-1], r) for k, r in state.items()
                if not str(k).startswith("_") and isinstance(r, dict)]
    except (OSError, ValueError, AttributeError):
        return None


def _ledger(store: SettingsStore) -> Optional[list]:
    try:
        text = _path(store, "TRADES_LEDGER_PATH", "trades_ledger.jsonl").read_text(encoding="utf-8")
    except OSError:
        return None
    trades = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and not row.get("dry_run"):
            trades.append(row)
    return trades


def _has_orders(record: Dict[str, Any]) -> bool:
    return any(record.get(k) for k in ("market_tickets", "pending_tickets", "mt5_order_tickets",
                                       "accounted_tickets"))


def channel_stats(store: SettingsStore, chat_ids: Iterable[str]) -> Dict[str, ChannelStats]:
    records, ledger = _records(store), _ledger(store)
    events = entry_gate.recent_signals()
    today = datetime.now().date()

    def is_today(stamp: Optional[float]) -> bool:
        return stamp is not None and datetime.fromtimestamp(stamp).date() == today

    result = {}
    for chat_id in chat_ids:
        chat = entry_gate.chat_key(chat_id)
        mine = None if records is None else [
            (msg, r) for msg, r in records if entry_gate.chat_key(r.get("chat_id")) == chat]
        seen = [e for e in events if entry_gate.chat_key(e["chat_id"]) == chat]
        stamps = [e["at"] for e in seen]
        received = executed = rejected = open_positions = None
        open_records = 0
        if mine is not None:
            stamps += [s for s in (_when(r.get("timestamp")) for _, r in mine) if s]
            live = [r for _, r in mine if r.get("status") in _OPEN]
            open_records = len(live)
            open_positions = sum(len(r.get("market_tickets") or []) for r in live)
        if mine is not None or seen:
            todays = {msg: r for msg, r in (mine or []) if is_today(_when(r.get("timestamp")))}
            now_seen = [e for e in seen if is_today(e["at"])]
            received = len(set(todays) | {str(e["msg_id"]) for e in now_seen})
            executed = sum(1 for r in todays.values() if _has_orders(r))
            skipped = {str(e["msg_id"]) for e in now_seen if e["skipped"]}
            refused = {msg for msg, r in todays.items()
                       if not _has_orders(r) and str(r.get("status")).upper() in _REFUSED}
            rejected = len(skipped | refused)
        realised, currency = None, ""
        if ledger is not None:
            trades = [t for t in ledger if entry_gate.chat_key(t.get("chat_id")) == chat]
            currencies = {str(t.get("currency") or "") for t in trades}
            if len(currencies) <= 1:  # never add different currencies together
                realised = round(sum(float(t.get("realized_pnl") or 0) for t in trades), 2)
                currency = next(iter(currencies), "")
        result[str(chat_id)] = ChannelStats(max(stamps) if stamps else None, received, executed, rejected,
                                            open_positions, open_records, realised, currency)
    return result
