"""Read-only price summary for the /prices command. Never places, changes or closes anything."""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any, Sequence, Tuple

STALE_AFTER = 60.0


def _block(executor: Any, name: str, symbol: str, period: int) -> str:
    resolved = executor.resolve_symbol(symbol)
    head = f"{name} ({resolved})"
    if executor.dry_run:
        return f"{head}\nUnavailable: DRY_RUN has no broker prices."
    if not getattr(executor, "_connected", False):
        return f"{head}\nUnavailable: MT5 is not connected."
    tick = executor.get_tick(resolved)
    info = executor.get_symbol_info(resolved)
    bid = float(getattr(tick, "bid", 0) or 0) if tick else 0.0
    ask = float(getattr(tick, "ask", 0) or 0) if tick else 0.0
    if info is None or bid <= 0 or ask <= 0:
        return f"{head}\nUnavailable: the broker gave no quote for this symbol."
    digits = int(getattr(info, "digits", 2))
    pip = executor.get_pip_size(resolved)
    spread = (ask - bid) / pip if pip > 0 else 0.0
    atr = executor.get_atr(resolved, "M5", period)
    if atr and math.isfinite(atr) and atr > 0:
        atr_text = f"M5 ATR: {atr:.{digits}f} ({atr / pip:.1f}p)"
    else:
        atr_text = "M5 ATR: not enough history"
    stamp = float(getattr(tick, "time", 0) or 0)
    updated, status = "unknown", "LIVE"
    if stamp > 0:
        utc = stamp - float(executor.get_server_time_offset_seconds() or 0)
        updated = f"{datetime.fromtimestamp(utc, timezone.utc):%H:%M:%S} UTC"
        if time.time() - utc > STALE_AFTER:
            status = "STALE (market closed or feed stopped)"
    else:
        status = "no quote time"
    return (f"{head}\nBid: {bid:.{digits}f} | Ask: {ask:.{digits}f} | Spread: {spread:.1f}p\n"
            f"{atr_text} | Updated: {updated}\nStatus: {status}")


def build_price_report(executor: Any, instruments: Sequence[Tuple[str, str]], period: int = 14) -> str:
    blocks = []
    for name, symbol in instruments:
        try:
            blocks.append(_block(executor, name, symbol, period))
        except Exception as exc:  # one broken symbol must not hide the others
            blocks.append(f"{name} ({symbol})\nUnavailable: {type(exc).__name__}")
    return "📊 LIVE MARKET PRICES\n\n" + "\n\n".join(blocks)
