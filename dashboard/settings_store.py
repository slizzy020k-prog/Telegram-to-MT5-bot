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
    Field("CAP_TRADES_TO_LOT_CAP", "Reduce layers to fit the lot cap", "bool", "false"),
    Field("RISK_LOT_MULTIPLIER", "Lot multiplier", "float", "1.0", 0.01, 100),
    Field("MAX_ORDERS_PER_SIGNAL", "Maximum orders per signal", "int", "4", 1, 8),
    Field("ENFORCE_HIGH_RISK_LOT_CAP", "High-risk lot cap", "bool", "false"),
    Field("AUTO_ADJUST_LOTS_TO_BALANCE", "Auto-adjust lots to balance", "bool", "false"),
    Field("DAILY_LOSS_PAUSE_PCT", "Daily loss pause % (0 = off)", "float", "0.0", 0, 100),
    Field("EMERGENCY_CUTOFF_LOSS_PCT", "Maximum drawdown cut-off % (0 = off)", "float", "0.0", 0, 100),
    Field("FLOAT_LOSS_FORCE_CLOSE_PCT", "Floating loss force-close % (0 = off)", "float", "0.0", 0, 100),
    Field("DAILY_LOSS_LIMIT_GBP", "Daily loss limit, account currency (0 = off)", "float", "0.0", 0, 100000),
    Field("R_LOCK_ENABLED", "R-Lock profit floor", "bool", "false"),
    Field("DAILY_LOSS_CLOSE_OPEN_TRADES", "Close open trades at daily loss", "bool", "false"),
    Field("BE_AFTER_TP1", "Breakeven after TP1", "bool", "true"),
    Field("BE_OFFSET_PIPS", "Breakeven offset (pips)", "float", "12.0", 0, 50),
    Field("DYNAMIC_ATR_TRAIL_ENABLED", "ATR trailing stop", "bool", "true"),
    Field("DYNAMIC_ATR_BE_LOCK_ENABLED", "ATR breakeven lock", "bool", "true"),
    Field("DYNAMIC_ATR_AUTO_BE_ENABLED", "Automatic breakeven", "bool", "false"),
    Field("DYNAMIC_ATR_MFE_LOCK_ENABLED", "MFE profit lock", "bool", "false"),
    Field("MANAGE_MANUAL_TRADES_ATR", "Monitor manual positions", "bool", "false"),
    Field("SWING_TRADE_MODE", "Swing trade mode (1000p slow H1 ATR)", "bool", "false"),
)
SYMBOL_FIELDS: Tuple[Field, ...] = (
    Field("DEFAULT_SYMBOL", "GOLD / XAUUSD", "symbol", "XAUUSD"),
    Field("BTC_SYMBOL", "BTC / BTCUSD / BITCOIN", "symbol", "BTCUSD"),
    Field("US30_SYMBOL", "US30 / DJ30 channel", "symbol", "DJ30.r"),
    Field("BTCXAU_SYMBOL", "BTCXAU / BTC-XAU", "symbol", "BTCXAU"),
)
FIELDS: Dict[str, Field] = {f.key: f for f in RISK_FIELDS + SYMBOL_FIELDS}
# Connection settings. Saved by the Connection & Setup and Channels screens, never by the risk forms.
SETUP_KEYS = ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_PHONE", "CHANNEL_IDS", "MT5_LOGIN",
              "MT5_SERVER", "MT5_PATH")
PLACEHOLDERS = {"TELEGRAM_API_ID": ("12345678", "0"), "TELEGRAM_API_HASH": ("your_telegram_api_hash",
                "your_api_hash", "0123456789abcdef0123456789abcdef"), "CHANNEL_IDS": ("[-1001234567890]",
                "-1001234567890"), "MT5_LOGIN": ("12345678",)}
_CHANNEL_RE = re.compile(r"^(-?\d{5,20}|@?[A-Za-z][A-Za-z0-9_]{4,31})$")


def parse_channels(raw: str) -> List[str]:
    """Same forms config.py accepts: a JSON list or comma-separated values."""
    text = (raw or "").strip()
    if text.startswith("["):
        try:
            return [str(c).strip() for c in json.loads(text) if str(c).strip()]
        except ValueError:
            text = text.strip("[]")
    return [c.strip().strip("\"'") for c in text.split(",") if c.strip().strip("\"'")]


def validate_setup(key: str, raw: str) -> str:
    """Normalised value, or ValueError with a message that never repeats the value."""
    text = str(raw).strip()
    if key not in SETUP_KEYS:
        raise ValueError(f"{key} cannot be edited from the dashboard.")
    if any(c in text for c in "\r\n\0"):
        raise ValueError(f"{key} must be a single line.")
    if key == "CHANNEL_IDS":
        channels = parse_channels(text)
        if not channels or not all(_CHANNEL_RE.match(c) for c in channels):
            raise ValueError("Enter at least one channel ID (for example -1001234567890) or @username.")
        return json.dumps([int(c) if c.lstrip("-").isdigit() else c for c in channels], separators=(",", ":"))
    rules = {"TELEGRAM_API_ID": (r"[1-9]\d{3,11}", "API ID must be the number from my.telegram.org."),
             "TELEGRAM_API_HASH": (r"[0-9a-fA-F]{32}", "API Hash must be 32 letters/digits from my.telegram.org."),
             "TELEGRAM_PHONE": (r"\+?[0-9 ]{7,20}", "Enter the phone number with country code, e.g. +44…"),
             "MT5_LOGIN": (r"[1-9]\d{2,14}", "MT5 login must be the account number."),
             "MT5_SERVER": (r"[^#'\"=]{2,64}", "Enter the broker server name exactly as MT5 shows it."),
             "MT5_PATH": (r"[^#'\"]{3,260}", "Enter the full path to terminal64.exe.")}
    pattern, message = rules[key]
    if not text and key in ("TELEGRAM_PHONE", "MT5_SERVER", "MT5_PATH", "MT5_LOGIN"):
        return ""
    if not re.fullmatch(pattern, text):
        raise ValueError(message)
    return text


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
        # Variables that existed before the engine loaded .env into the process. Only these override .env.
        self._external = frozenset(os.environ)

    def get(self, key: str, default: str = "") -> str:
        """Effective value: a real environment variable beats `.env`, as load_dotenv does."""
        if key in self._external and key in os.environ:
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
        return self._write(changed)

    def save_setup(self, changes: Dict[str, str]) -> Tuple[List[str], List[str]]:
        """Connection settings. A blank API Hash keeps the saved one."""
        clean: Dict[str, str] = {}
        errors: List[str] = []
        for key, raw in changes.items():
            if key == "TELEGRAM_API_HASH" and not str(raw).strip():
                continue
            try:
                value = validate_setup(key, raw)
            except ValueError as exc:
                errors.append(str(exc))
                continue
            current = self.get(key)
            if key == "CHANNEL_IDS" and current and parse_channels(current) == parse_channels(value):
                continue
            if value != current:
                clean[key] = value
        return ([], errors) if errors else self._write(clean)

    def channel_ids(self) -> List[str]:
        # Telegram reports this supergroup with the -100 prefix; the engine does the same mapping.
        return ["-1002439412709" if c == "-2439412709" else c for c in parse_channels(self.get("CHANNEL_IDS"))]

    def _write(self, changed: Dict[str, str]) -> Tuple[List[str], List[str]]:
        shadowed = [k for k in changed if k in self._external and k in os.environ]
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

    def preferences(self) -> dict:
        try:
            saved = json.loads(self.prefs_path.read_text(encoding="utf-8")).get("preferences", {})
        except (FileNotFoundError, ValueError, AttributeError):
            return {}
        return dict(saved) if isinstance(saved, dict) else {}

    def save_preferences(self, value: dict) -> None:
        self._save_pref("preferences", dict(value))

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
