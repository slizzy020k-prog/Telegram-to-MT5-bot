"""Reads and writes the few settings the dashboard may edit. `.env` stays the authority.

This module deliberately does not import `config`: config caches `.env` at first import,
which must not happen until the engine is actually started.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import dotenv_values, set_key


def resolve_data_dir() -> Path:
    """Same rule as config.BASE_DIR (a test keeps the two in step)."""
    override = os.environ.get("COPIER_DATA_DIR", "").strip()
    if not override and getattr(sys, "frozen", False):
        override = str(Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "TelegramMT5Copier")
    if override:
        path = Path(override).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    return Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str  # lots | float | int | bool | symbol
    default: str  # shipped default from config.py (a test verifies these)
    low: float = 0.0
    high: float = 0.0


RISK_FIELDS: Tuple[Field, ...] = (
    Field("BASE_LAYER_LOTS", "Lot size per layer (L1, L2, L3, L4)", "lots", "[0.01, 0.01, 0.01, 0.01]", 0.01, 100),
    Field("RISK_LOT_MULTIPLIER", "Lot multiplier", "float", "1.0", 0.01, 100),
    Field("MAX_ORDERS_PER_SIGNAL", "Maximum orders per signal", "int", "4", 1, 8),
    Field("ENFORCE_HIGH_RISK_LOT_CAP", "High-risk lot cap", "bool", "false"),
    Field("AUTO_ADJUST_LOTS_TO_BALANCE", "Auto-adjust lots to balance", "bool", "false"),
    Field("DAILY_LOSS_PAUSE_PCT", "Daily loss pause % (0 = off)", "float", "0.0", 0, 100),
    Field("EMERGENCY_CUTOFF_LOSS_PCT", "Maximum drawdown cut-off % (0 = off)", "float", "0.0", 0, 100),
    Field("FLOAT_LOSS_FORCE_CLOSE_PCT", "Floating loss force-close % (0 = off)", "float", "0.0", 0, 100),
    Field("DAILY_LOSS_LIMIT_GBP", "Daily loss limit, account currency (0 = off)", "float", "0.0", 0, 100000),
    Field("R_LOCK_ENABLED", "R-Lock profit floor", "bool", "false"),
)
SYMBOL_FIELDS: Tuple[Field, ...] = (
    Field("DEFAULT_SYMBOL", "GOLD / XAUUSD", "symbol", "XAUUSD.s"),
    Field("BTC_SYMBOL", "BTC / BTCUSD / BITCOIN", "symbol", "BTCUSD"),
    Field("US30_SYMBOL", "US30 / DJ30 channel", "symbol", "DJ30.s"),
    Field("BTCXAU_SYMBOL", "BTCXAU (Market Watch only)", "symbol", "BTCXAU"),
)
FIELDS: Dict[str, Field] = {f.key: f for f in RISK_FIELDS + SYMBOL_FIELDS}
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9._#+-]{2,32}$")
_TRUE, _FALSE = {"1", "true", "yes", "on"}, {"0", "false", "no", "off"}


def validate(changes: Dict[str, str], current: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, str], List[str]]:
    """Return (normalised values, errors). Unknown keys are refused."""
    clean: Dict[str, str] = {}
    errors: List[str] = []
    for key, raw in changes.items():
        field = FIELDS.get(key)
        if field is None:
            errors.append(f"{key} cannot be edited from the dashboard.")
            continue
        text = str(raw).strip()
        try:
            if field.kind == "symbol":
                if not _SYMBOL_RE.match(text):
                    raise ValueError("use 2-32 letters, digits or . _ # + -")
                clean[key] = text
            elif field.kind == "bool":
                if text.lower() not in _TRUE | _FALSE:
                    raise ValueError("use true or false")
                clean[key] = "true" if text.lower() in _TRUE else "false"
            elif field.kind == "lots":
                values = [float(v) for v in text.strip("[]").split(",")]
                if len(values) != 4 or not all(field.low <= v <= field.high for v in values):
                    raise ValueError(f"enter four lots between {field.low} and {field.high:g}")
                clean[key] = json.dumps(values)
            else:
                number = float(text)
                if not math.isfinite(number) or not field.low <= number <= field.high:
                    raise ValueError(f"must be between {field.low:g} and {field.high:g}")
                if field.kind == "int":
                    if number != int(number):
                        raise ValueError("must be a whole number")
                    clean[key] = str(int(number))
                else:
                    clean[key] = str(number)
        except ValueError as exc:
            message = str(exc)
            if message.startswith("could not convert"):
                message = "enter a number"
            errors.append(f"{field.label}: {message}.")

    merged = {**(current or {}), **clean}
    try:
        pause = float(merged.get("DAILY_LOSS_PAUSE_PCT") or 0)
        cutoff = float(merged.get("EMERGENCY_CUTOFF_LOSS_PCT") or 0)
        if pause > 0 and cutoff > 0 and cutoff <= pause:
            errors.append("The drawdown cut-off % must be higher than the daily loss pause %.")
    except ValueError:
        errors.append("The saved loss percentages are not numbers; correct both.")
    return clean, errors


class SettingsStore:
    def __init__(self, data_dir: Optional[Path] = None):
        self.data_dir = Path(data_dir) if data_dir else resolve_data_dir()
        self.env_path = self.data_dir / ".env"
        self.prefs_path = self.data_dir / "dashboard_config.json"

    def get(self, key: str, default: str = "") -> str:
        """Effective value: a real environment variable beats `.env`, as load_dotenv does."""
        if key in os.environ:
            return os.environ[key]
        if self.env_path.exists():
            value = dotenv_values(self.env_path).get(key)
            if value not in (None, ""):
                return value
        return default

    def values(self) -> Dict[str, str]:
        return {key: self.get(key, field.default) for key, field in FIELDS.items()}

    def is_dry_run(self) -> bool:
        return self.get("DRY_RUN", "false").strip().lower() in _TRUE

    def save(self, changes: Dict[str, str]) -> Tuple[List[str], List[str]]:
        """Validate then write only changed keys, after backing up `.env`. Returns (saved, errors)."""
        current = self.values()
        clean, errors = validate(changes, current)
        if errors:
            return [], errors
        changed = {k: v for k, v in clean.items() if _canonical(k, current[k]) != v}
        shadowed = [k for k in changed if k in os.environ]
        if shadowed:
            return [], [f"{k} is set as a system environment variable, which overrides .env." for k in shadowed]
        if not changed:
            return [], []
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temp = self.data_dir / ".env.tmp"
        if self.env_path.exists():
            shutil.copy2(self.env_path, self.data_dir / f".env.bak-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.copy2(self.env_path, temp)
        else:
            temp.write_text("", encoding="utf-8")
        for key, value in changed.items():
            set_key(temp, key, value, quote_mode="never")
        os.replace(temp, self.env_path)
        return sorted(changed), []

    def disabled_channels(self) -> List[str]:
        try:
            data = json.loads(self.prefs_path.read_text(encoding="utf-8"))
            return [str(c) for c in data.get("disabled_channels", [])]
        except FileNotFoundError:
            return []

    def save_disabled_channels(self, chat_ids: List[str]) -> None:
        self._save_pref("disabled_channels", sorted(chat_ids))

    def refresh_ms(self) -> int:
        try:
            return int(json.loads(self.prefs_path.read_text(encoding="utf-8")).get("market_refresh_ms", 500))
        except (FileNotFoundError, ValueError, TypeError):
            return 500

    def save_refresh_ms(self, value: int) -> None:
        self._save_pref("market_refresh_ms", int(value))

    def _save_pref(self, key: str, value) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(self.prefs_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        data[key] = value
        temp = self.prefs_path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temp, self.prefs_path)


def _canonical(key: str, value: str) -> str:
    clean, _ = validate({key: value})
    return clean.get(key, value)
