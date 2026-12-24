"""Small instrument facts shared by the parser and the engine. No broker access.

BTCXAU is the only instrument quoted below 1000, so price rounding and parsing are decided from that.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

BTCXAU_PIP = 0.0001
US30_TOKENS = ("DJ30", "US30")
# Prices a BTCXAU signal may carry. The parser works on them multiplied by SCALE.
BTCXAU_MIN, BTCXAU_MAX = 1.0, 1000.0
SCALE = 1000.0

BTCXAU_TICKER_RE = re.compile(r"\b(?:BTC\s*/?\s*XAU|BTCXAU)\b", re.IGNORECASE)


def _config(name: str, default: Any) -> Any:
    import config

    return getattr(config, name, default)


def btcxau_names() -> tuple:
    return tuple(n for n in ("BTCXAU", "XBTXAU", str(_config("BTCXAU_SYMBOL", "")).upper()) if n)


def is_btcxau(symbol: Any) -> bool:
    upper = str(symbol or "").upper().replace("/", "").replace(" ", "")
    return any(upper.startswith(name) for name in btcxau_names())


def mentions_btcxau(text: str) -> bool:
    if BTCXAU_TICKER_RE.search(text or ""):
        return True
    alias = str(_config("BTCXAU_SYMBOL", "") or "")
    return bool(alias) and re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", text or "", re.IGNORECASE) is not None


def is_us30(symbol: Any) -> bool:
    return any(token in str(symbol or "").upper() for token in US30_TOKENS)


def btcxau_trading_enabled() -> bool:
    return bool(_config("BTCXAU_TRADING_ENABLED", False))


def gold_dollar_scale(symbol: Any) -> float:
    """Factor for fixed gold-dollar tolerances: the same number of pips for BTCXAU, unchanged elsewhere."""
    return BTCXAU_PIP / 0.10 if is_btcxau(symbol) else 1.0


# Broker names for each instrument, in order of preference.
SYMBOL_VARIANTS = (
    ("XAUUSD", "XAUUSD.r", "XAUUSD.s", "XAUUSD247", "GOLD"),
    ("DJ30.r", "DJ30ft.r", "DJ30.s", "DJ30", "US30", "US30.r", "US30.s"),
    ("BTCUSD", "BTCUSD.r", "BTCUSD.s"),
    ("BTCXAU", "BTCXAU.r", "XBTXAU"),
)


def symbol_variants(symbol: Any) -> tuple:
    """The other names this instrument may have, else nothing."""
    upper = str(symbol or "").upper()
    for family in SYMBOL_VARIANTS:
        if any(upper == name.upper() or upper.startswith(name.upper() + ".") for name in family):
            return family
    return ()


def may_auto_select(info: Any) -> bool:
    """False for a missing symbol, a `.crp` one, or one the broker has disabled (trade_mode 0)."""
    if info is None:
        return False
    name = getattr(info, "name", "")
    if isinstance(name, str) and name.lower().endswith(".crp"):
        return False
    return getattr(info, "trade_mode", None) != 0


def round_price(value: Any) -> float:
    """Two decimals as before; five for BTCXAU-sized prices."""
    number = float(value)
    return round(number, 5 if abs(number) < 1000.0 else 2)


_OTHER_INSTRUMENT_RE = re.compile(r"\b(?:gold|xau(?:usd)?(?:\.\w+)?|btc(?:usd)?|bitcoin|us30|dj30(?:\.\w+)?|dow)\b", re.IGNORECASE)
_DECIMAL_PRICE_RE = re.compile(r"(?<![\w.])\d{1,3}\.\d{1,5}(?![\w%]|\.\d)(?!\s*(?:pips?|lots?)\b)", re.IGNORECASE)
_LARGE_PRICE_RE = re.compile(r"(?<![\w.+])\d{4,}(?:\.\d+)?(?![\w%])(?!\s*(?:pips?|lots?)\b)", re.IGNORECASE)


def could_be_btcxau_follow_up(text: str) -> bool:
    """False when the message names BTCXAU or another instrument, or carries a price BTCXAU cannot have."""
    return not (mentions_btcxau(text) or _OTHER_INSTRUMENT_RE.search(text or "") or _LARGE_PRICE_RE.search(text or ""))


def has_small_decimal_price(text: str) -> bool:
    return _DECIMAL_PRICE_RE.search(text or "") is not None


def fit_layers(lots, remaining: float, vol_min: float, vol_step: float, decimals: int = 2) -> list:
    """Fill layers in order while their total stays within `remaining`. Rounds down only."""
    allocation = []
    for lot in lots:
        take = int((min(lot, remaining) + vol_step * 1e-7) / vol_step) * vol_step
        take = round(take, decimals) if lot > 0.0 and take >= vol_min - 1e-9 else 0.0
        allocation.append(take)
        remaining = round(remaining - take, 6)
    return allocation


def write_lot_cap_status(status: dict, folder: Optional[Path] = None) -> None:
    """What the engine last enforced, for the dashboard to show. Failure is never fatal."""
    try:
        target = Path(folder or _config("BASE_DIR", ".")) / "lot_cap_status.json"
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(status), encoding="utf-8")
        os.replace(temp, target)
    except (OSError, TypeError, ValueError):
        pass


def price_text(value: Any) -> str:
    """A price distance for messages: two decimals as before, five when it is BTCXAU-sized."""
    number = float(value or 0.0)
    return f"{number:.5f}" if 0 < abs(number) < 0.1 else f"{number:.2f}"
