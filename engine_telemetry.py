"""What the running engine knows about its lot cap, settings and open positions.

The engine writes `engine_telemetry.json`; the dashboard only reads it. Nothing here places,
changes or closes an order, and a failure is never allowed to reach the trading loop.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List

from instruments import fit_layers
from policy_settings import KEYS, show

logger = logging.getLogger("copier.telemetry")
FILE_NAME = "engine_telemetry.json"
STALE_AFTER = 15.0
_last = 0.0


def _tier(balance: float, base_lots, multiplier: float, auto: bool, include_pending: bool, max_layers: int):
    """Cap, layer count and lots for one new signal with nothing else open, using the engine's own functions."""
    from mt5_executor import calculate_risk_guide_thresholds, compute_dynamic_layer_lots_for_balance, scale_layer_lots

    cap = calculate_risk_guide_thresholds(balance)["high_risk_lots"]
    raw = compute_dynamic_layer_lots_for_balance(balance) if auto else list(base_lots)
    lots = [lot if i < max_layers else 0.0 for i, lot in enumerate(scale_layer_lots(raw, multiplier))]
    fitted = fit_layers(lots, cap if include_pending else float("inf"), 0.01, 0.01)
    return cap, sum(1 for lot in fitted if lot > 0), fitted


@functools.lru_cache(maxsize=4)
def lot_tiers(base_lots: tuple, multiplier: float, auto: bool, include_pending: bool, max_layers: int):
    """(the arguments, balance bands up to 1000 grouped by the number of layers permitted)."""
    args = (base_lots, multiplier, auto, include_pending, max_layers)
    bands: List[Dict[str, Any]] = []
    for balance in range(1, 1001):
        cap, layers, _ = _tier(balance, *args)
        if bands and bands[-1]["layers"] == layers:
            bands[-1].update(to=balance, cap_to=cap)
        else:
            bands.append({"from": balance, "to": balance, "cap_from": cap, "cap_to": cap, "layers": layers})
    return args, bands


def snapshot(executor: Any, config: Any) -> Dict[str, Any]:
    include = bool(getattr(config, "LOT_CAP_INCLUDE_PENDING", True))
    enforced = bool(getattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False) or
                    getattr(config, "CAP_TRADES_TO_LOT_CAP", False))
    status = executor.get_risk_exposure_status()
    financials = executor.get_account_financials()
    capital = float(status.get("capital", 0.0))
    used = executor._cap_exposure(None, False)
    limit = float(status.get("high_risk_lots", 0.0)) if capital > 0 else 0.0
    reserved = float(executor.reserved_lots)
    now = time.time()
    executor.position_telemetry = {
        ticket: note for ticket, note in executor.position_telemetry.items() if now - note.get("seen", 0) < 30
    }
    tiers = lot_tiers(
        tuple(getattr(config, "BASE_LAYER_LOTS", [0.01] * 4)),
        float(getattr(config, "RISK_LOT_MULTIPLIER", 1.0)),
        bool(getattr(config, "AUTO_ADJUST_LOTS_TO_BALANCE", False)), include,
        int(getattr(config, "MAX_ORDERS_PER_SIGNAL", 4)),
    )
    current = None
    if capital > 0:
        cap, layers, lots = _tier(capital, *tiers[0])
        current = {"balance": capital, "cap": cap, "layers": layers, "lots": lots}
    return {
        "at": now,
        "dry_run": bool(executor.dry_run),
        "account": {k: financials.get(k) for k in ("balance", "credit", "equity", "currency", "margin_free")},
        "cap": {
            "enforced": enforced, "include_pending": include, "limit": limit,
            "open": status.get("open_lots"), "pending": status.get("pending_lots"), "reserved": reserved,
            "remaining": None if used is None else max(0.0, round(limit - used - reserved, 2)),
            "last": executor.last_cap_decision, "rejection": executor.last_rejection,
        },
        "tier": current,
        "tiers": tiers[1],
        "settings": {key: show(getattr(config, key, None)) for key in KEYS},
        "positions": sorted(executor.position_telemetry.values(), key=lambda n: n["ticket"]),
    }


def publish(executor: Any, config: Any, every: float = 2.0) -> None:
    global _last
    if time.monotonic() - _last < every:
        return
    _last = time.monotonic()
    try:
        target = Path(config.BASE_DIR) / FILE_NAME
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(snapshot(executor, config), default=str), encoding="utf-8")
        os.replace(temp, target)
    except Exception as exc:  # telemetry must never disturb trading
        logger.debug(f"Telemetry not written: {type(exc).__name__}: {exc}")
