"""Broker profiles and strategy profiles. Neither ever holds a password, API key or session.

A broker profile is one MT5 account with its own symbols, risk settings, channels, trade state and
trade records. Only one is active; switching needs the engine stopped and the app reopened.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dashboard.settings_store import FIELDS, SettingsStore, parse_channels, validate, validate_setup

ACCOUNT_KEYS = ("MT5_LOGIN", "MT5_SERVER", "MT5_PATH", "CHANNEL_IDS")
FILE_KEYS = {"STATE_FILE_PATH": "signals_state.json", "TRADES_LEDGER_PATH": "trades_ledger.jsonl"}
US30_STATE = "us30_channel_state.json"
BROKERS = ("PU Prime", "StarTrader", "Other broker")


def _read(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except FileNotFoundError:
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(temp, path)


def _name(text: str, taken) -> str:
    name = " ".join(str(text).split())[:40]
    if not name:
        raise ValueError("Give the profile a name.")
    if name.lower() in {t.lower() for t in taken}:
        raise ValueError(f"A profile called {name} already exists.")
    return name


def checked(values: Dict[str, Any]) -> Dict[str, str]:
    """Only known, valid, non-secret settings; anything else is refused."""
    unknown = sorted(set(values) - set(FIELDS))
    if unknown:
        raise ValueError(f"Not a strategy setting: {', '.join(unknown[:5])}")
    clean, errors = validate({k: str(v) for k, v in values.items()})
    if errors:
        raise ValueError(" ".join(errors))
    return clean


def differences(first: Dict[str, str], second: Dict[str, str]) -> List[Tuple[str, str, str]]:
    a, b = validate(first)[0], validate(second)[0]
    return [(FIELDS[k].label, a.get(k, "default"), b.get(k, "default"))
            for k in FIELDS if a.get(k) != b.get(k)]


class StrategyProfiles:
    def __init__(self, store: SettingsStore):
        self.store = store
        self.path = store.data_dir / "strategy_profiles.json"

    def all(self) -> Dict[str, Dict[str, str]]:
        return _read(self.path, {}).get("profiles", {})

    def previous(self) -> Optional[Dict[str, str]]:
        return _read(self.path, {}).get("previous")

    def _save(self, profiles=None, previous=None) -> None:
        data = _read(self.path, {})
        if profiles is not None:
            data["profiles"] = profiles
        if previous is not None:
            data["previous"] = previous
        _write(self.path, data)

    def create(self, name: str, values: Optional[Dict[str, str]] = None) -> str:
        profiles = self.all()
        name = _name(name, profiles)
        profiles[name] = checked(values if values is not None else self.store.values())
        self._save(profiles)
        return name

    def duplicate(self, name: str) -> str:
        profiles = self.all()
        copy, number = f"{name} copy", 2
        while copy in profiles:
            copy, number = f"{name} copy {number}", number + 1
        return self.create(copy, profiles[name])

    def rename(self, old: str, new: str) -> str:
        profiles = self.all()
        new = _name(new, [n for n in profiles if n != old])
        profiles[new] = profiles.pop(old)
        self._save(profiles)
        return new

    def delete(self, name: str) -> None:
        profiles = self.all()
        profiles.pop(name, None)
        self._save(profiles)

    def export(self, name: str, path: str) -> None:
        _write(Path(path), {"kind": "copier-strategy-profile", "version": 1, "name": name,
                            "settings": self.all()[name]})

    def import_file(self, path: str) -> str:
        if Path(path).stat().st_size > 100_000:
            raise ValueError("That file is too large to be a profile.")
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("kind") != "copier-strategy-profile" \
                or not isinstance(data.get("settings"), dict):
            raise ValueError("That file is not a strategy profile.")
        name, number = str(data.get("name") or "Imported"), 2
        profiles = self.all()
        while name in profiles:
            name, number = f"{data.get('name')} {number}", number + 1
        return self.create(name, data["settings"])

    def apply(self, values: Dict[str, str]) -> List[str]:
        """Write to .env (the caller checks the engine is stopped). The old values are kept for restore."""
        values = checked(values)
        before = self.store.values()
        saved, errors = self.store.save(values)
        if errors:
            raise ValueError(" ".join(errors))
        if saved:
            self._save(previous=before)
        return saved


class BrokerProfiles:
    def __init__(self, store: SettingsStore):
        self.store = store
        self.path = store.data_dir / "broker_profiles.json"

    def all(self) -> Dict[str, dict]:
        return _read(self.path, {}).get("profiles", {})

    @property
    def active(self) -> str:
        return _read(self.path, {}).get("active", "")

    def _save(self, profiles: dict, active: str) -> None:
        _write(self.path, {"profiles": profiles, "active": active})

    def _capture(self, record: dict) -> dict:
        """The live settings as they are now, folded back into the active profile."""
        record.update({key: self.store.get(key) for key in ACCOUNT_KEYS})
        record["settings"] = self.store.values()
        return record

    def create_from_current(self, name: str, broker: str = "") -> str:
        """The first profile: keeps the existing state and trade files where they are."""
        profiles = self.all()
        name = _name(name, profiles)
        record = self._capture({"broker": broker})
        if profiles:
            raise ValueError("Use New account for further profiles.")
        if not record["MT5_LOGIN"]:
            raise ValueError("Set the MT5 account on Connection & Setup first.")
        record["files"] = {key: self.store.get(key) for key in FILE_KEYS}
        profiles[name] = record
        self._save(profiles, name)
        return name

    def create(self, name: str, broker: str, login: str, server: str, terminal: str = "") -> str:
        """Another account, starting from the current symbols, risk settings and channels."""
        profiles = self.all()
        if not profiles:
            raise ValueError("Save the current account as a profile first.")
        name = _name(name, profiles)
        account = {"MT5_LOGIN": validate_setup("MT5_LOGIN", login), "MT5_SERVER": validate_setup("MT5_SERVER", server),
                   "MT5_PATH": validate_setup("MT5_PATH", terminal)}
        if not account["MT5_LOGIN"]:
            raise ValueError("Enter the MT5 account number.")
        folder = self.store.data_dir / "profiles" / (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "account")
        number = 2
        base = folder
        while folder.exists():
            folder, number = base.with_name(f"{base.name}-{number}"), number + 1
        folder.mkdir(parents=True)
        profiles[name] = {"broker": broker, **account, "CHANNEL_IDS": self.store.get("CHANNEL_IDS"),
                          "settings": self.store.values(),
                          "files": {key: str(folder / file) for key, file in FILE_KEYS.items()}}
        self._save(profiles, self.active)
        return name

    def delete(self, name: str) -> None:
        if name == self.active:
            raise ValueError("Switch to another profile before removing this one.")
        profiles = self.all()
        profiles.pop(name, None)  # its files are kept on disk
        self._save(profiles, self.active)

    def note_currency(self, login: str, currency: str) -> None:
        profiles = self.all()
        record = profiles.get(self.active)
        if record and record.get("MT5_LOGIN") == login and currency and record.get("currency") != currency:
            record["currency"] = currency
            self._save(profiles, self.active)

    def switch(self, name: str) -> None:
        """Apply another profile to .env. The caller must have checked the engine is stopped."""
        profiles = self.all()
        if name not in profiles:
            raise ValueError("That profile no longer exists.")
        if name == self.active:
            raise ValueError("That profile is already active.")
        current = profiles.get(self.active)
        if current:
            self._capture(current)
            current["files"] = {key: self.store.get(key) for key in FILE_KEYS}
        target = profiles[name]
        changes = {key: target.get(key, "") for key in ACCOUNT_KEYS}
        if changes["CHANNEL_IDS"] and not parse_channels(changes["CHANNEL_IDS"]):
            raise ValueError("That profile's channel list is empty.")
        changes.update(checked(target.get("settings", {})))
        changes.update({key: target.get("files", {}).get(key, "") for key in FILE_KEYS})
        if changes["MT5_LOGIN"] != self.store.get("MT5_LOGIN") and self.store.get("MT5_PASSWORD"):
            changes["MT5_PASSWORD"] = ""  # never send one account's password to another
        changes = {k: v for k, v in changes.items() if v != self.store.get(k)}
        _, errors = self.store._write(changes)  # first: nothing else moves if .env cannot be written
        if errors:
            raise ValueError(" ".join(errors))
        self._carry_watermarks(current, target)
        self._swap_us30_state(self.active, name)
        self._save(profiles, name)

    def _state_file(self, record: Optional[dict]) -> Path:
        saved = (record or {}).get("files", {}).get("STATE_FILE_PATH")
        return Path(saved) if saved else self.store.data_dir / FILE_KEYS["STATE_FILE_PATH"]

    def _carry_watermarks(self, current: Optional[dict], target: dict) -> None:
        """The other account must not catch up on messages this one has already seen."""
        source, destination = self._state_file(current), self._state_file(target)
        old, new = _read(source, {}), _read(destination, {})
        seen = old.get("_meta", {}).get("catchup_watermarks", {})
        if not seen:
            return
        meta = new.setdefault("_meta", dict(old.get("_meta", {})))
        marks = meta.setdefault("catchup_watermarks", {})
        for chat, mark in seen.items():
            number = lambda m: int(m.get("last_msg_id", m.get("msg_id", 0))) if isinstance(m, dict) else int(m or 0)
            if chat not in marks or number(mark) > number(marks[chat]):
                marks[chat] = mark
        _write(destination, new)

    def _swap_us30_state(self, old: str, new: str) -> None:
        """Pending orders belong to one account; processed message numbers are shared by all."""
        live = self.store.data_dir / US30_STATE
        folder = self.store.data_dir / "profiles" / "us30"
        key = lambda name: folder / (re.sub(r"[^a-z0-9]+", "-", name.lower()) + ".json")
        current = _read(live, {})
        processed = current.get("processed_msg_ids", [])
        if current and old:
            _write(key(old), current)
        target = _read(key(new), {"pending_orders": {}, "open_positions": {}, "processed_msg_ids": []})
        target["processed_msg_ids"] = sorted(set(target.get("processed_msg_ids", [])) | set(processed))[-200:]
        if current or key(new).exists():
            _write(live, target)


def stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")
