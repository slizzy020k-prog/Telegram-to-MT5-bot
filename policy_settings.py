"""The trading policy the user asked for, beside what the code ships with. Pure data."""

from __future__ import annotations

from typing import Any

# (setting, shipped default, requested value)
POLICY = (
    ("DYNAMIC_ATR_AUTO_BE_ENABLED", "false", "true"),
    ("DYNAMIC_ATR_AUTO_BE_PIPS", "30", "40"),
    ("DYNAMIC_ATR_AUTO_BE_OFFSET_PIPS", "0", "0"),
    ("BE_AFTER_TP1", "true", "false"),
    ("DYNAMIC_ATR_BE_LOCK_ENABLED", "true", "false"),
    ("DYNAMIC_ATR_MFE_LOCK_ENABLED", "false", "false"),
    ("R_LOCK_ENABLED", "false", "false"),
    ("DYNAMIC_ATR_INTERIM_FLOOR_ENABLED", "false", "false"),
    ("DYNAMIC_ATR_TRAIL_ACTIVATION_CEILING_DOLLARS", "0", "4.00"),
    ("DYNAMIC_ATR_TRAIL_MIN_ACTIVATION_DOLLARS", "0", "4.00"),
    ("DYNAMIC_ATR_TRAIL_DISTANCE_SCALE_MULT", "1", "1.127"),
    ("DYNAMIC_ATR_TRAIL_DISTANCE_TIERS", "", "10:4.44,16:4.00,24:3.55,32:3.10,40:2.66"),
    ("DYNAMIC_ATR_TP_TRAIL_ENABLED", "true", "true"),
    ("DYNAMIC_ATR_TP_LIFT_ALL_LAYERS", "false", "true"),
    ("DYNAMIC_ATR_TP_LIFT_PROGRESS_PCT", "0.75", "0.35"),
    ("DYNAMIC_ATR_TP1_LIFT_MIN_PROGRESS_PCT", "0.5", "0.25"),
    ("LOT_CAP_INCLUDE_PENDING", "true", "true"),
    ("CHANNEL_BREAKEVEN_ENABLED", "false", "false"),
)
KEYS = tuple(key for key, _, _ in POLICY)


def show(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:g}"
    return "" if value is None else str(value)


def same(first: str, second: str) -> bool:
    a, b = str(first).strip().lower(), str(second).strip().lower()
    if a == b:
        return True
    try:
        return abs(float(a) - float(b)) < 1e-9
    except ValueError:
        return False


def env_block() -> str:
    return "".join(f"{key}={requested}\n" for key, _, requested in POLICY)
