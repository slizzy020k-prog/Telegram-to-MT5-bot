"""Small instrument facts shared by the parser and the engine. No broker access.

BTCXAU is the only instrument quoted below 500, so price rounding and parsing are decided from that.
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
BTCXAU_MIN, BTCXAU_MAX = 1.0, 100.0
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


def round_price(value: Any) -> float:
    """Two decimals as before; five for BTCXAU-sized prices."""
    number = float(value)
    return round(number, 5 if abs(number) < 500.0 else 2)


def write_lot_cap_status(status: dict, folder: Optional[Path] = None) -> None:
    """What the engine last enforced, for the dashboard to show. Failure is never fatal."""
    try:
        target = Path(folder or _config("BASE_DIR", ".")) / "lot_cap_status.json"
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(status), encoding="utf-8")
        os.replace(temp, target)
    except (OSError, TypeError, ValueError):
        pass
