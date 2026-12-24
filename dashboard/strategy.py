"""Strategy Lab replay. Runs in its own process and has no way to reach a broker.

It imports the signal parser and the engine's pure risk functions, never MetaTrader5, the executor
or the engine. Test settings are applied to a throwaway namespace: `.env` is only read.

The order routing and position management that live in `mt5_executor` / `main` are mirrored here;
`tests/test_strategy_engine_parity.py` replays the same prices through both and fails when they drift.
What is left out is listed in `NOT_MODELLED` and shown with every result.
"""

from __future__ import annotations

import csv
import json
import math
import random
import sys
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

from instruments import (BTCXAU_MAX, BTCXAU_PIP, could_be_btcxau_follow_up, gold_dollar_scale, is_btcxau,
                         price_text)

PIP = {"XAUUSD": 0.10, "GOLD": 0.10, "BTCUSD": 10.0, "DJ30": 1.0, "US30": 1.0, "BTCXAU": BTCXAU_PIP}
CONTRACT = {"XAUUSD": 100.0, "GOLD": 100.0, "BTCUSD": 1.0, "DJ30": 1.0, "US30": 1.0, "BTCXAU": 1.0}
LAYERS = ("L1", "L2", "L3", "L4")
NOT_MODELLED = (
    "Edited, replied-to and deleted messages (for example levels added later to a 'now' entry, which opens more layers).",
    "Follow-up messages other than close all, breakeven, cancel pending and 'TP1 hit' before entry.",
    "Daily loss limit, daily win target, drawdown pause and floating-loss cut-offs.",
    "Lot caps, balance-based lot sizes, broker rejections, freeze levels and the delayed 'now' timer.",
    "The copier checks prices every second; this test only sees the prices in the file.",
    "Only gold has been compared with the copier; US30 channel orders follow their own rules.",
    "Trading Central FX rules apply only to rows whose provider is 'Trading Central FX' or its channel ID.",
    "BTCXAU profit is in gold: set the rate to your account-currency value of one XAU.",
)
TIMEFRAMES = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600}
MAX_STEPS = 500_000

# Settings a test configuration may change. Everything else comes from the current configuration.
KNOBS: Tuple[Tuple[str, str], ...] = (
    ("DYNAMIC_SLTP_MODE", "SL/TP mode"), ("DYNAMIC_SL_ATR_MULT", "SL × ATR"), ("DYNAMIC_TP_ATR_MULT", "TP × ATR"),
    ("DYNAMIC_ATR_TRAIL_ENABLED", "ATR trail on"), ("DYNAMIC_ATR_TRAIL_MULT", "Trail × ATR"),
    ("DYNAMIC_ATR_TRAIL_ACTIVATION_MULT", "Trail starts × ATR"), ("DYNAMIC_ATR_TRAIL_DISTANCE_TIERS", "Trail tiers"),
    ("DYNAMIC_ATR_BE_LOCK_ENABLED", "Breakeven on"), ("DYNAMIC_ATR_BE_ACTIVATION_MULT", "BE starts × ATR"),
    ("DYNAMIC_ATR_BE_LOCK_OFFSET_DOLLARS", "BE offset"), ("DYNAMIC_ATR_MFE_LOCK_ENABLED", "MFE lock on"),
    ("DYNAMIC_ATR_MFE_LOCK_TIERS", "MFE stages"), ("R_LOCK_ENABLED", "R-Lock on"), ("R_LOCK_TIERS", "R-Lock stages"),
    ("BASE_LAYER_LOTS", "Lots L1-L4"), ("RISK_LOT_MULTIPLIER", "Lot multiplier"),
    ("MAX_ORDERS_PER_SIGNAL", "Max layers"),
)


@dataclass
class Costs:
    spread: float = 0.20          # price units, used when the data has no ask
    slippage: float = 0.0         # price units, against market and stop fills
    commission: float = 0.0       # account currency per lot, round turn
    swap: float = 0.0             # account currency per lot per night held
    contract: float = 0.0         # 0 = the usual size for the symbol
    rate: float = 1.0             # account currency per 1 unit of the symbol's profit currency
    stops_distance: float = 0.20  # broker minimum stop distance, price units
    latency: float = 1.0          # seconds between the message and the order
    volume_min: float = 0.01
    volume_step: float = 0.01
    digits: int = 2
    balance: float = 1000.0


class Step:
    """One tick, or one candle. Bid prices; ask = bid + spread."""

    __slots__ = ("time", "open", "high", "low", "close", "spread")

    def __init__(self, time: float, open: float, high: float, low: float, close: float, spread: float):
        self.time, self.open, self.high, self.low, self.close, self.spread = time, open, high, low, close, spread


def parse_time(value: str) -> float:
    text = str(value).strip().replace("Z", "+00:00").replace(".", "-", 2)
    try:
        return float(text)
    except ValueError:
        stamp = datetime.fromisoformat(text)
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()


def read_prices(path: str, spread: float) -> Tuple[List[Step], bool]:
    """(steps, is_ticks). Candles: time,open,high,low,close. Ticks: time,bid[,ask]. Times are UTC."""
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        names = {n.strip().lower(): n for n in reader.fieldnames or ()}
        ticks = "bid" in names
        need = ("time", "bid") if ticks else ("time", "open", "high", "low", "close")
        missing = [n for n in need if n not in names]
        if missing:
            raise ValueError(f"price file needs column(s): {', '.join(missing)}")
        steps = []
        narrow = None
        for number, row in enumerate(reader, start=2):
            if len(steps) >= MAX_STEPS:
                raise ValueError(f"price file has more than {MAX_STEPS:,} rows; use a shorter period")
            try:
                when = parse_time(row[names["time"]])
                if ticks:
                    bid = float(row[names["bid"]])
                    if narrow is None:  # the spread setting is in gold dollars; BTCXAU quotes are far smaller
                        narrow = spread * (BTCXAU_PIP / 0.10 if bid < BTCXAU_MAX else 1.0)
                    ask = float(row[names["ask"]]) if "ask" in names and row[names["ask"]] else bid + narrow
                    steps.append(Step(when, bid, bid, bid, bid, max(0.0, ask - bid)))
                else:
                    o, h, l, c = (float(row[names[k]]) for k in ("open", "high", "low", "close"))
                    if not (l <= min(o, c) <= max(o, c) <= h) or l <= 0:
                        raise ValueError
                    if narrow is None:
                        narrow = spread * (BTCXAU_PIP / 0.10 if o < BTCXAU_MAX else 1.0)
                    steps.append(Step(when, o, h, l, c, narrow))
            except (ValueError, TypeError):
                raise ValueError(f"price file row {number} cannot be read") from None
    steps.sort(key=lambda s: s.time)
    if len(steps) < 2:
        raise ValueError("price file needs at least two rows")
    return steps, ticks


def read_signals(path: str) -> List[dict]:
    """CSV with time (UTC), text and optionally provider."""
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not {"time", "text"} <= set(reader.fieldnames or ()):
            raise ValueError("signal file needs the columns time and text")
        signals = []
        for number, row in enumerate(reader, start=2):
            try:
                signals.append({"time": parse_time(row["time"]), "text": row["text"],
                                "provider": row.get("provider") or ""})
            except ValueError:
                raise ValueError(f"signal file row {number}: time cannot be read") from None
    return signals


# -- settings -----------------------------------------------------------------
def coerce(name: str, current: Any, text: str) -> Any:
    text = str(text).strip()
    if isinstance(current, bool):
        if text.lower() not in ("true", "false", "yes", "no", "on", "off", "1", "0"):
            raise ValueError(f"{name}: enter true or false")
        return text.lower() in ("true", "yes", "on", "1")
    try:
        if isinstance(current, int):
            return int(text)
        if isinstance(current, float):
            value = float(text)
            if not math.isfinite(value) or value < 0:
                raise ValueError
            return value
        if isinstance(current, (list, tuple)):
            values = [float(x) for x in text.strip("[]").split(",") if x.strip()]
            if len(values) != 4 or any(v <= 0 for v in values):
                raise ValueError
            return values
    except ValueError:
        raise ValueError(f"{name}: '{text}' is not a valid value") from None
    return text


def test_settings(overrides: Dict[str, str]) -> SimpleNamespace:
    """A copy of the current configuration with the test values applied."""
    import config

    settings = SimpleNamespace(**{k: v for k, v in vars(config).items() if k.isupper()})
    allowed = {name for name, _ in KNOBS}
    for name, text in overrides.items():
        if name not in allowed:
            raise ValueError(f"{name} cannot be changed in the Strategy Lab")
        if str(text).strip() != "":
            setattr(settings, name, coerce(name, getattr(settings, name), text))
    return settings


def current_values() -> Dict[str, str]:
    import config

    show = lambda v: ",".join(f"{x:g}" for x in v) if isinstance(v, (list, tuple)) else str(v)
    return {name: show(getattr(config, name)) for name, _ in KNOBS}


# -- ATR from completed bars only ------------------------------------------------
class Atr:
    def __init__(self, seconds: int, period: int):
        self.seconds, self.period = seconds, max(2, period)
        self.bar: Optional[list] = None  # [bucket, high, low, close]
        self.ranges: List[float] = []
        self.previous: Optional[float] = None
        self.cached: Optional[tuple] = None

    def roll(self, when: float) -> None:
        """Count the last bar as soon as a price for a later one arrives, as the engine's history does."""
        if self.bar and int(when // self.seconds) != self.bar[0]:
            _, high, low, close = self.bar
            previous = self.previous
            if previous is not None:
                self.ranges.append(max(high - low, abs(high - previous), abs(low - previous)))
                del self.ranges[:-self.period]
            self.previous, self.bar = close, None

    def add(self, step: Step) -> None:
        bucket = int(step.time // self.seconds)
        self.roll(step.time)
        if self.bar:
            self.bar[1:] = [max(self.bar[1], step.high), min(self.bar[2], step.low), step.close]
        else:
            self.bar = [bucket, step.high, step.low, step.close]

    @property
    def value(self) -> float:
        return sum(self.ranges) / len(self.ranges) if self.ranges else 0.0

    def read(self, when: float) -> float:
        """The value the engine would use: it asks again only after a minute."""
        if self.cached and when - self.cached[0] < 60.0:
            return self.cached[1]
        value = round(self.value, 8 if self.value < 0.1 else 4)  # as the engine does
        if value > 0:
            self.cached = (when, value)
        return value


# -- positions -----------------------------------------------------------------
@dataclass
class Layer:
    name: str
    kind: str          # market, limit or stop
    price: float
    lot: float
    sl: float = 0.0
    tp: Optional[float] = None
    initial_sl: float = 0.0
    state: str = "waiting"  # waiting, pending, open, closed, cancelled
    role: str = ""          # BANK_TP1, STAGE2_BANKER, CORE_RUNNER, SOLO_RUNNER or LATE_RECOVERY
    stage: int = 1          # which TP the broker target is at
    be_locked: bool = False
    be_done: bool = False   # reached by the all-layer breakeven sweep
    trailed: bool = False
    entry: float = 0.0
    opened: float = 0.0
    closed: float = 0.0
    exit: float = 0.0
    reason: str = ""
    peak: Optional[float] = None
    mfe: float = 0.0
    mae: float = 0.0
    zone: Optional[str] = None
    mfe_pct: Optional[float] = None
    mfe_profit: Optional[float] = None
    stop_source: str = ""
    pnl: float = 0.0


@dataclass
class Signal:
    number: int
    at: float
    side: str
    symbol: str
    provider: str
    layers: List[Layer]
    tp1: Optional[float]
    original_tp: Optional[float]
    pip: float
    atr_at_entry: float = 0.0
    events: List[Tuple[float, str]] = field(default_factory=list)
    levels: Dict[str, float] = field(default_factory=dict)  # TP1..TP5
    armed: bool = True      # TP1 may cancel orders that have not filled yet
    stop_entry: bool = False
    tp1_reached: bool = False
    cleared: List[str] = field(default_factory=list)
    runners: List[str] = field(default_factory=list)
    running: bool = False   # past TP1 with a designated runner
    stage: int = 1
    roles_locked: bool = False
    be_armed: bool = False


def lots_for(settings: SimpleNamespace, costs: Costs, count: int) -> List[float]:
    step = costs.volume_step or 0.01
    lots = []
    for lot in list(settings.BASE_LAYER_LOTS)[:count]:
        sized = math.floor(lot * settings.RISK_LOT_MULTIPLIER / step + 1e-9) * step
        lots.append(round(max(costs.volume_min, sized), 4))
    return lots


def _reduced(lots: List[float], multiplier: float, costs: Costs) -> List[float]:
    """A channel's low-lot reduction: rounded down, and 0 (not placed) below the broker's minimum."""
    step = costs.volume_step or 0.01
    smaller = [round(math.floor(lot * multiplier / step + 1e-7) * step, 4) for lot in lots]
    return [lot if lot >= costs.volume_min - 1e-9 else 0.0 for lot in smaller]


def _front_run(price: float, side: str, final_tp, raw_tp1, pip: float, settings, digits: int) -> float:
    """Limit entries sit slightly towards the market, unless that leaves too little room to the target."""
    offset = float(settings.LIMIT_ENTRY_FRONT_RUN_OFFSET) * (pip / 0.10)
    sign = 1.0 if side == "BUY" else -1.0
    if offset <= 0:
        return round(price, digits)
    shifted = round(price + sign * offset, digits)
    bound = final_tp if final_tp and final_tp > 0 else raw_tp1
    if bound and bound > 0 and sign * (shifted - (bound - sign * 10 * pip)) >= -1e-9:
        return round(price, digits)
    return shifted


def _route(intent: str, side: str, price: float, bid: float, ask: float, pip: float, settings,
           buffer: bool) -> str:
    buy = side == "BUY"
    if intent == "STOP":
        return "market" if (ask >= price if buy else bid <= price) else "stop"
    slack = float(settings.AUTO_MARKET_SLIPPAGE_PIPS) * pip if intent == "AUTO" and buffer else 0.0
    return "market" if (ask <= price + slack if buy else bid >= price - slack) else "limit"


def _preflight(side: str, bid: float, ask: float, raw_tp1, sl, reference: float, pending: bool, pip: float,
               settings) -> str:
    """The engine's entry checks. Returns why the signal would be refused, or ''."""
    spread = ask - bid
    minimum = float(settings.MIN_TP1_SPREAD_MULTIPLE) * spread
    if raw_tp1 and minimum > 0 and abs(raw_tp1 - reference) < minimum:
        return "TP1 is too close to the entry for the spread"
    if pending:
        return ""
    near = float(settings.TP1_CLOSE_PROXIMITY_PIPS) * pip
    buffer = float(settings.MIN_SL_BUFFER_PIPS) * pip
    sign = 1.0 if side == "BUY" else -1.0
    quote = ask if side == "BUY" else bid
    if raw_tp1 and sign * (quote - (raw_tp1 - sign * near)) >= 0:
        return "price is already at TP1"
    if sl is not None and sign * (quote - (sl + sign * buffer)) <= 0:
        return "price is too close to the stop loss"
    return ""


def plan_signal(number: int, raw: dict, bid: float, spread: float, atr: float, settings: SimpleNamespace,
                costs: Costs, policy, parsed) -> Tuple[Optional[Signal], str]:
    """Turn a parsed message into layer orders, using only what is known at that moment."""
    from dynamic_risk import scale_sl_tp_by_atr
    from parser import derive_tp_levels

    symbol = str(parsed.get("symbol") or "XAUUSD").split(".")[0].upper()
    side = parsed["direction"].upper()
    sign = 1.0 if side == "BUY" else -1.0
    pip = PIP.get(symbol, 0.10)
    digits = costs.digits
    ask = bid + spread
    quote = ask if side == "BUY" else bid
    most = max(1, min(4, int(settings.MAX_ORDERS_PER_SIGNAL)))
    sl = parsed.get("sl") if parsed.get("sl_valid", True) else None
    levels = dict(parsed.get("tp_levels") or {})
    final_tp = parsed.get("final_tp")
    raw_tp1 = parsed.get("raw_tp1") or levels.get("TP1")
    single = parsed.get("single_price")
    zone = parsed.zone
    stop_entry = bool(parsed.get("is_stop_order"))
    intent = str(parsed.get("order_intent") or ("STOP" if stop_entry else "AUTO")).upper()

    # Trading Central FX: limit orders at the stated prices, and the provider's own stop and targets.
    limit_only = bool(parsed.get("tcfx"))
    if limit_only:
        policy = replace(policy, sltp_mode="FALLBACK_ONLY")

    def entry_at(value: float) -> float:
        return round(value, digits) if limit_only else _front_run(value, side, final_tp, raw_tp1, pip, settings, digits)

    if parsed.is_zone and zone:
        tiers = zone.get_tiers(side)
        shifted = {k: entry_at(float(v)) for k, v in tiers.items()}
        orders = [(_route("AUTO", side, shifted[n], bid, ask, pip, settings, n == "L1"), shifted[n])
                  for n in LAYERS[:most]]
        every = [float(v) for v in tiers.values()] + list(shifted.values())
        sl_anchor, tp_anchor = (min(every) if side == "BUY" else max(every)), shifted["L1"]
        edge = zone.top if side == "BUY" else zone.bottom
        pending = sign * (quote - edge) > 0
        reference = quote if orders[0][0] == "market" else orders[0][1]
    elif single:
        single = round(float(single), digits)
        stub = sl is None and not levels and not stop_entry and not parsed.get("is_limit_order")
        count = 1 if (stub or limit_only or parsed.get("collapsed")
                      or settings.SINGLE_PRICE_CONSOLIDATE_ORDERS) else most
        stop_entry = stop_entry or intent == "STOP"
        price = single if stop_entry else entry_at(single)
        kind_of = "STOP" if stop_entry else intent
        orders = [(_route(kind_of, side, price, bid, ask, pip, settings, i == 0), price) for i in range(count)]
        sl_anchor = tp_anchor = price
        pending = sign * (quote - single) < 0 if stop_entry else sign * (quote - single) > 0
        reference = quote if orders[0][0] == "market" else price
        edge = single
    else:
        count = 1 if settings.STAGED_MARKET_ENTRY or (sl is None and not levels) else most
        orders = [("market", quote)] * count
        sl_anchor = tp_anchor = reference = quote
        pending, edge = False, None

    if limit_only:  # a price the market has passed is missed, never chased
        orders = [("limit", level) for _, level in orders if sign * (quote - level) > 0]
        if not orders:
            return None, "the market is already past the entry price"
        reference = orders[0][1]
    refusal = _preflight(side, bid, ask, raw_tp1, sl, reference, pending, pip, settings)
    if refusal:
        return None, refusal
    front_run = float(settings.TP_FRONT_RUN_OFFSET) * (pip / 0.10)
    if not single and not (parsed.is_zone and zone) and sl is None and not levels and final_tp is None and not raw_tp1:
        # The engine's market stub: SL 10, TP 5 until the message is edited.
        stop, target = (100 * pip, 50 * pip) if is_btcxau(symbol) else (10.0, 5.0)
        sl, final_tp = round(quote - sign * stop, digits), round(quote + sign * target, digits)
        levels, raw_tp1 = {"TP1": final_tp}, final_tp
    step_scale = 1.0
    scaled = scale_sl_tp_by_atr(side, sl_anchor, tp_anchor, atr, policy, digits, sl, raw_tp1, levels or None,
                                final_tp, front_run)
    if scaled["applied"]:
        sl, final_tp, levels = scaled["sl"], scaled["final_tp"], dict(scaled["tp_levels"] or {})
        step_scale = float(scaled.get("vol_ratio") or 1.0)
    if len(levels) < 2 or scaled["applied"]:
        seed = []
        for i in range(1, 6):
            if levels.get(f"TP{i}") is None:
                break
            seed.append(levels[f"TP{i}"])
        if not seed and final_tp is not None:
            seed = [final_tp]
        if seed:
            steps = [float(getattr(settings, f"TP{i}_STEP_PIPS")) * step_scale for i in range(2, 6)]
            levels = {**derive_tp_levels(seed, direction=side, pip_size=pip, step_pips=steps), **levels}
    anchor = orders[0][1]
    if sl is None:
        sl = round(anchor - sign * float(settings.FALLBACK_SL_PIPS) * pip, digits)
    if final_tp is None:
        tp1 = levels.get("TP1") or anchor + sign * float(settings.FALLBACK_TP1_PIPS) * pip
        final_tp = round(tp1 - sign * front_run, digits)
    lots = lots_for(settings, costs, len(orders))
    reduce = float(parsed.get("tcfx_lot_multiplier") or 1.0)
    if reduce < 1.0:
        lots = _reduced(lots, reduce, costs)
        if not any(lots):
            return None, "the low lot size would be below the broker's minimum volume"
    layers = [Layer(f"L{i + 1}", kind, level, lots[i], sl=float(sl), initial_sl=float(sl), tp=float(final_tp))
              for i, (kind, level) in enumerate(orders) if lots[i] > 0]
    # Orders that have not filled are only cancelled by TP1 once price has been at the entry.
    armed = any(k == "market" for k, _ in orders) or edge is None
    if not armed:
        entry_quote = ask if side == "BUY" else bid
        armed = sign * (entry_quote - edge) >= -1e-9 if stop_entry else sign * (entry_quote - edge) <= 1e-9
    return Signal(number, raw["time"], side, symbol, raw.get("provider", ""), layers,
                  levels.get("TP1"), levels.get("TP1") or final_tp, pip, atr, levels=levels, armed=armed,
                  stop_entry=stop_entry), ""


def _close(layer: Layer, signal: Signal, price: float, when: float, reason: str, costs: Costs) -> None:
    sign = 1.0 if signal.side == "BUY" else -1.0
    contract = costs.contract or CONTRACT.get(signal.symbol, 100.0)
    nights = int(when // 86400 - layer.opened // 86400)
    layer.state, layer.exit, layer.closed, layer.reason = "closed", round(price, costs.digits), when, reason
    layer.pnl = round(sign * (layer.exit - layer.entry) * layer.lot * contract * costs.rate
                      - costs.commission * layer.lot - costs.swap * layer.lot * nights, 2)
    signal.events.append((when, f"{layer.name} closed at {layer.exit:.10g} ({reason}), {layer.pnl:+.2f}"))


def _open_layers(signal: Signal) -> List[Layer]:
    return [x for x in signal.layers if x.state == "open"]


def _cancel_pending(signal: Signal, when: float, why: str) -> None:
    for layer in signal.layers:
        if layer.state == "pending":
            layer.state = "cancelled"
            signal.events.append((when, f"{layer.name} pending order cancelled: {why}"))


def _max_stage(signal: Signal, settings) -> int:
    configured = max(1, min(5, int(settings.RUNNER_MAX_TP_STAGE)))
    highest = max((i for i in range(1, 6) if signal.levels.get(f"TP{i}")), default=0)
    return min(configured, highest) if highest else configured


def _assign_roles(signal: Signal, settings) -> None:
    """Which open layers bank at TP1 and which run on. Mirrors `assign_or_preserve_layer_roles`."""
    opened = _open_layers(signal)
    if not opened:
        return
    if not signal.roles_locked and (signal.be_armed or signal.tp1_reached
                                    or any(x.be_locked for x in opened)):
        signal.roles_locked = any(x.stage > 1 and x.role for x in opened)
    if signal.roles_locked:
        for layer in opened:
            layer.role = layer.role or "LATE_RECOVERY"
    else:
        for layer in opened[:-1]:
            layer.role = "BANK_TP1"
        if len(opened) == 1:
            opened[0].role = "SOLO_RUNNER"
        else:
            opened[-1].role = "CORE_RUNNER"
            if len(opened) >= 4 and settings.TIERED_STAGE_BANKING_ENABLED:
                opened[-2].role = "STAGE2_BANKER"
    runners = [x for x in opened if x.role in ("SOLO_RUNNER", "CORE_RUNNER")]
    if not runners:
        runners = ([x for x in opened if x.role != "BANK_TP1"] or opened)[-1:]
    signal.runners = [x.name for x in runners]


def _margins(costs: Costs, settings) -> Tuple[float, float]:
    """(distance a new level needs, distance a stop is pulled back to), from the broker's minimum."""
    distance = costs.stops_distance
    if distance <= 0:
        return 0.0, 0.0
    safety = float(settings.STOP_LEVEL_SAFETY_BUFFER_DOLLARS) * (BTCXAU_PIP / 0.10 if costs.digits >= 5 else 1.0)
    return (distance + safety,
            distance * max(1.0, float(settings.STOP_LEVEL_STOPS_DISTANCE_MULT)))


def _move_stop(signal: Signal, layer: Layer, stop: float, quote: float, costs: Costs, settings) -> bool:
    """Send a new stop the way the engine does: too close is pulled back, never loosening the old one."""
    sign = 1.0 if signal.side == "BUY" else -1.0
    clamp = _margins(costs, settings)[1]
    limit = round(quote - sign * clamp, costs.digits)
    if sign * (quote - stop) <= 0:
        return False
    if clamp > 0 and sign * (stop - limit) > 0:
        if sign * (limit - layer.sl) < 0 or (sign * (stop - layer.entry) >= 0 > sign * (limit - layer.entry)):
            return False
        stop = limit
    layer.sl = stop
    return True


def _breakeven(signal: Signal, quote: float, when: float, settings, costs: Costs) -> None:
    """The all-layer breakeven sweep; a layer the price has not cleared yet is tried again later."""
    sign = 1.0 if signal.side == "BUY" else -1.0
    wanted = {str(x).upper() for x in settings.BE_LAYERS}
    for layer in _open_layers(signal):
        if layer.be_done or layer.name not in wanted:
            continue
        for offset in (float(settings.BE_OFFSET_PIPS) * signal.pip, 0.0):
            stop = round(layer.entry + sign * offset, costs.digits)
            if sign * (layer.sl - stop) >= -1e-6:
                layer.be_done = True
                break
            if _move_stop(signal, layer, stop, quote, costs, settings):
                layer.stop_source, layer.be_done = "BE_LOCK", True
                signal.events.append((when, f"{layer.name} stop to {layer.sl:.10g} (breakeven)"))
                break


def _evaluate(signal: Signal, quote: float, favourable: Dict[str, float], when: float, read_atr, policy,
              lifecycle, settings, costs: Costs) -> None:
    """One pass of the engine's ATR management: target lifting, profit floors and trailing."""
    import dynamic_risk
    import risk_lifecycle

    atr = read_atr() if policy.trail_enabled else 0.0  # asked for only when the engine would
    if atr <= 0:
        return
    sign = 1.0 if signal.side == "BUY" else -1.0
    _assign_roles(signal, settings)
    max_stage = _max_stage(signal, settings)
    buffer, clamp = _margins(costs, settings)
    runners = set(signal.runners)
    sweep = False
    opened = _open_layers(signal)
    for layer in opened:
        seen = favourable[layer.name]
        layer.peak = seen if layer.peak is None else (max if sign > 0 else min)(layer.peak, seen)
        lift_all = settings.DYNAMIC_ATR_TP_LIFT_ALL_LAYERS
        may_lift = (not settings.BANK_ALL_AT_TP1
                    and not (settings.BANK_SINGLE_LAYER_AT_TP1 and len(opened) == 1)
                    and (lift_all or layer.role not in ("BANK_TP1", "LATE_RECOVERY")))
        if may_lift and signal.levels:
            limit = max_stage if lift_all or layer.role != "STAGE2_BANKER" else min(2, max_stage)
            current = max(1, min(limit, layer.stage))
            step = dynamic_risk.compute_dynamic_tp_step(
                signal.side, layer.entry, quote, layer.peak, atr, signal.levels, current, limit, signal.cleared,
                policy, costs.digits, buffer, layer.be_locked or signal.be_armed)
            signal.cleared += [m for m in step["cleared_milestones"] if m not in signal.cleared]
            if "TP1" in signal.cleared:
                signal.tp1_reached = signal.roles_locked = True
                if runners or layer.role in ("CORE_RUNNER", "SOLO_RUNNER"):
                    signal.running = True
            target = step.get("target_tp")
            if step["should_lift"] and target and sign * (target - quote) >= buffer - 1e-9:
                layer.tp, layer.stage = round(float(target), costs.digits), step["target_stage_idx"]
                signal.stage = max(signal.stage, layer.stage)
                signal.events.append((when, f"{layer.name} target to {layer.tp:.10g} (TP{layer.stage})"))
        r_floor = initial_r = None
        if lifecycle.r_lock_enabled:
            initial_r = risk_lifecycle.compute_initial_r(layer.entry, layer.initial_sl)
            r_floor = risk_lifecycle.compute_r_lock_floor(
                signal.side, layer.entry, layer.initial_sl, layer.mfe, quote, lifecycle, costs.digits)
        be_pip = policy.auto_be_pip_size_dollars or signal.pip
        result = dynamic_risk.compute_dynamic_atr_trail_stop(
            signal.side, layer.entry, seen, layer.peak, layer.sl, atr, policy, costs.digits, buffer, clamp_buffer=clamp,
            cleared_milestones=signal.cleared, tp_levels=signal.levels,
            apply_milestone_floor=layer.role not in ("BANK_TP1", "LATE_RECOVERY"),
            apply_tp1_be_milestone=settings.BE_AFTER_TP1, r_lock_floor=r_floor, initial_r=initial_r,
            mfe_lock_prev_pct=layer.mfe_pct, mfe_lock_prev_profit=layer.mfe_profit, prev_zone=layer.zone,
            auto_be_threshold=policy.auto_be_pips * be_pip if policy.auto_be_enabled else None,
            auto_be_offset=policy.auto_be_offset_pips * be_pip if policy.auto_be_enabled else 0.0)
        layer.peak = result.get("peak_price")
        layer.zone = result.get("trail_zone") or layer.zone
        layer.mfe_pct = max(layer.mfe_pct or 0.0, result.get("mfe_lock_fraction") or 0.0)
        layer.mfe_profit = max(layer.mfe_profit or 0.0, result.get("mfe_lock_profit") or 0.0)
        sweep = sweep or bool(result.get("should_sweep_pending")) or "TP1" in signal.cleared
        candidate = result.get("candidate_sl")
        if (result.get("should_update") and candidate and sign * (quote - candidate) >= buffer - 1e-9
                and sign * (candidate - layer.sl) > 0
                and _move_stop(signal, layer, candidate, quote, costs, settings)):
            layer.stop_source = str(result.get("stop_source") or "ATR_TRAIL")
            layer.trailed = layer.stop_source in ("ATR_TRAIL", "MILESTONE_FLOOR", "R_LOCK")
            if result.get("be_armed"):
                layer.be_locked = signal.be_armed = signal.roles_locked = True
            signal.events.append((when, f"{layer.name} stop to {layer.sl:.10g} ({layer.stop_source})"))
    if sweep and settings.CANCEL_PENDING_ON_PROFIT_LOCK:
        _cancel_pending(signal, when, "profit locked")


def _bank_tp1(signal: Signal, quote: float, when: float, atr, policy, lifecycle, settings,
              costs: Costs) -> None:
    """The engine's TP1 handoff: bank the early layers, keep a runner going to TP2 with its stop at breakeven."""
    sign = 1.0 if signal.side == "BUY" else -1.0
    if settings.CANCEL_PENDING_ON_TP1:
        _cancel_pending(signal, when, "TP1 reached")
    _assign_roles(signal, settings)
    opened = _open_layers(signal)
    keep = 1 if len(opened) < 4 else max(1, min(2, int(settings.RUNNER_DEEPEST_COUNT_FULL)))
    runners, early = opened[-keep:] if opened else [], opened[:-keep]
    max_stage = _max_stage(signal, settings)
    bank_all = settings.BANK_ALL_AT_TP1 or max_stage <= 1
    bank_single = settings.BANK_SINGLE_LAYER_AT_TP1
    if bank_all or (bank_single and len(opened) == 1):
        runners, early = [], opened
    second = []
    if settings.TIERED_STAGE_BANKING_ENABLED and not bank_all and max_stage >= 2:
        second = [x for x in early if x.role == "STAGE2_BANKER"]
        early = [x for x in early if x not in second]
    price = quote - sign * costs.slippage
    if len(runners) == 1 and not early and not bank_all and not bank_single and max_stage >= 2:
        layer = runners[0]
        if layer.role == "SOLO_RUNNER" and layer.lot + 1e-9 >= 2 * costs.volume_min:
            part = Layer(**vars(layer))
            part.lot = max(costs.volume_min, round(layer.lot / 2, 2))
            layer.lot = round(layer.lot - part.lot, 4)
            _close(part, signal, price, when, "TP1_BANK", costs)
            signal.layers.append(part)
    for layer in early:
        _close(layer, signal, price, when, "TP1_BANK", costs)
    tp2 = signal.levels.get("TP2") if max_stage >= 2 else None
    for layer in runners + second:
        stop = round(layer.entry + sign * max(0.0, float(policy.be_lock_offset_dollars)), costs.digits)
        buffer = _margins(costs, settings)[0]
        if (settings.BE_AFTER_TP1 and sign * (stop - layer.sl) > 1e-9 and sign * (quote - stop) >= buffer - 1e-9
                and _move_stop(signal, layer, stop, quote, costs, settings)):
            layer.stop_source, layer.be_locked = "BE_LOCK", True
            signal.events.append((when, f"{layer.name} stop to {layer.sl:.10g} (breakeven after TP1)"))
        if tp2 and sign * (tp2 - quote) >= buffer and abs((layer.tp or 0.0) - tp2) > 1e-6:
            layer.tp, layer.stage = round(tp2, costs.digits), 2
            signal.events.append((when, f"{layer.name} target to {layer.tp:.10g} (TP2)"))
    signal.tp1_reached = signal.roles_locked = True
    signal.cleared += [] if "TP1" in signal.cleared else ["TP1"]
    signal.runners = [x.name for x in runners]
    signal.running = bool(runners)
    if runners:
        signal.stage = max(signal.stage, 2 if tp2 else 1)
    if runners or second:
        _evaluate(signal, quote, {x.name: quote for x in _open_layers(signal)}, when, atr, policy, lifecycle,
                  settings, costs)


def _follow_up(signal: Signal, action: str, cancel_side: str, step: Step, costs: Costs, settings) -> None:
    """A later channel message applied to this signal."""
    sign = 1.0 if signal.side == "BUY" else -1.0
    quote = step.open + (0.0 if signal.side == "BUY" else step.spread)
    opened = _open_layers(signal)
    if action == "FULL_CLOSE":
        signal.events.append((step.time, "Channel message: close"))
        for layer in opened:
            # A stop or target the price has already crossed filled first.
            if sign * (quote - layer.sl) > 0 and (layer.tp is None or sign * (quote - layer.tp) < 0):
                _close(layer, signal, quote - sign * costs.slippage, step.time, "CHANNEL_CLOSE", costs)
        for layer in signal.layers:
            if layer.state in ("waiting", "pending"):
                layer.state = "cancelled"
    elif action == "BREAKEVEN" and opened:
        signal.events.append((step.time, "Channel message: breakeven"))
        signal.be_armed = True
        _breakeven(signal, quote, step.time, settings, costs)
    elif action == "CANCEL_PENDING" and cancel_side in ("", signal.side):
        _cancel_pending(signal, step.time, "channel message")
    elif action == "TP1_HIT_REPLY" and not opened:
        _cancel_pending(signal, step.time, "channel said TP1 hit before entry")


def advance(signal: Signal, step: Step, atr, policy, lifecycle, settings, costs: Costs,
            manage: bool = True, paused: bool = False) -> None:
    """One price step. Exits use the stop that existed before this step; new stops apply from the next.

    `atr` is a function returning the current value, so it is refreshed only when the engine would.
    """
    buy = signal.side == "BUY"
    sign = 1.0 if buy else -1.0
    spread = step.spread
    # A position is closed on the opposite side of the book: bid for a buy, ask for a sell.
    shift = 0.0 if buy else spread
    exit_open, exit_close = step.open + shift, step.close + shift
    worst = (step.low if buy else step.high) + shift
    best = (step.high if buy else step.low) + shift
    fill_shift = spread if buy else 0.0
    just_filled = set()

    for layer in signal.layers:
        if layer.state == "waiting":
            if layer.kind == "market":
                layer.entry = round(step.open + fill_shift + sign * costs.slippage, costs.digits)
                layer.state, layer.opened = "open", step.time
                signal.events.append((step.time, f"{layer.name} opened at {layer.entry:.10g} ({layer.lot:g} lot)"))
            else:
                layer.state = "pending"
                signal.events.append((step.time, f"{layer.name} {layer.kind} order at {layer.price:.10g}"))
        if layer.state == "pending":
            low, high, opened = step.low + fill_shift, step.high + fill_shift, step.open + fill_shift
            falls = (layer.kind == "limit") == buy
            if (low <= layer.price) if falls else (high >= layer.price):
                if layer.kind == "limit":
                    fill = min(layer.price, opened) if buy else max(layer.price, opened)
                else:
                    fill = (max(layer.price, opened) if buy else min(layer.price, opened)) + sign * costs.slippage
                layer.entry, layer.state, layer.opened = round(fill, costs.digits), "open", step.time
                just_filled.add(layer.name)
                signal.events.append((step.time, f"{layer.name} filled at {layer.entry:.10g}"))

    closed_now, target_hit = False, False
    for layer in _open_layers(signal):
        layer.mae = max(layer.mae, sign * (layer.entry - worst))
        if sign * (worst - layer.sl) <= 0:
            gap = sign * (exit_open - layer.sl) <= 0 and layer.name not in just_filled
            price = (exit_open if gap else layer.sl) - sign * costs.slippage
            reason = layer.stop_source or "STOP_LOSS"
            _close(layer, signal, price, step.time, reason, costs)
            closed_now = True
        elif layer.tp is not None and sign * (best - layer.tp) >= 0 and layer.name not in just_filled:
            # Within the fill candle the order of prices is unknown, so no target is credited there.
            _close(layer, signal, layer.tp, step.time, "TP", costs)
            closed_now = target_hit = True

    pending = any(x.state == "pending" for x in signal.layers)
    filled = any(x.state in ("open", "closed") for x in signal.layers)
    if pending and not filled and signal.stop_entry:
        opposite = step.low if buy else step.high + spread
        if sign * (opposite - signal.layers[0].initial_sl) <= 0:
            _cancel_pending(signal, step.time, "stop loss reached before entry")
    reach = (step.high + spread if buy else step.low) if not filled else best
    if signal.tp1 and settings.CANCEL_PENDING_ON_TP1 and (filled or signal.armed) and sign * (reach - signal.tp1) >= 0:
        _cancel_pending(signal, step.time, "TP1 reached")

    favourable = {}
    for layer in _open_layers(signal):
        favourable[layer.name] = exit_close if layer.name in just_filled else best
        layer.mfe = max(layer.mfe, sign * (favourable[layer.name] - layer.entry))
    if not manage:
        return

    opened = _open_layers(signal)
    if target_hit and opened and not signal.tp1_reached:
        _bank_tp1(signal, exit_close, step.time, atr, policy, lifecycle, settings, costs)
        return
    if closed_now and not opened:
        _cancel_pending(signal, step.time, "the filled layers closed")
    if filled and ((signal.be_armed and settings.CANCEL_PENDING_ON_BE)
                   or (any(x.be_locked or x.trailed for x in signal.layers) and settings.CANCEL_PENDING_ON_PROFIT_LOCK)):
        _cancel_pending(signal, step.time, "profit locked")
    if not opened:
        return
    if signal.be_armed:
        _breakeven(signal, exit_close, step.time, settings, costs)
    if signal.running:
        if paused or not any(x.name in signal.runners for x in opened):
            return
    elif signal.tp1_reached:
        for name, key in (("L2", "TP2"), ("L3", "TP3")):  # the engine's backstop once the runner is gone
            for layer in opened:
                target = signal.levels.get(key)
                if layer.name == name and target and sign * (exit_close - target) >= 0:
                    _close(layer, signal, exit_close, step.time, "TP", costs)
        return
    elif (signal.tp1 and (settings.BANK_ALL_AT_TP1 or settings.BANK_SINGLE_LAYER_AT_TP1)
          and sign * (step.close - signal.tp1) >= 0):
        _bank_tp1(signal, exit_close, step.time, atr, policy, lifecycle, settings, costs)
        return
    if not paused:
        _evaluate(signal, exit_close, favourable, step.time, atr, policy, lifecycle, settings, costs)


class SpreadGuard:
    """The engine pauses management while the spread is far wider than usual."""

    def __init__(self, settings):
        self.settings, self.history = settings, {}

    def paused(self, symbol: str, spread: float) -> bool:
        s = self.settings
        scale = PIP.get(symbol, 0.10) / 0.10
        ceiling = float(s.ADAPTIVE_SPREAD_CEILING_DOLLARS) * scale
        hard = float(s.HARD_MAX_SPREAD_DOLLARS) * scale
        seen = self.history.setdefault(symbol, deque(maxlen=30))
        limit = min(hard, ceiling)
        if seen:
            limit = min(hard, max(ceiling, float(s.ADAPTIVE_SPREAD_MULTIPLIER) * sorted(seen)[len(seen) // 2]))
        if spread > limit + 1e-6:
            return True
        seen.append(spread)
        return False


def _blackout(when: float, settings) -> bool:
    if not settings.ENTRY_BLACKOUT_ENABLED:
        return False
    start, end = int(settings.ENTRY_BLACKOUT_UTC_START_HOUR), int(settings.ENTRY_BLACKOUT_UTC_END_HOUR)
    hour = int(when % 86400 // 3600)
    return start <= hour < end if start <= end else hour >= start or hour < end


def not_modelled(settings) -> List[str]:
    """What this test leaves out, with anything the current settings actually switch on first."""
    active = [f"{label} is set in your settings and is NOT applied by this test." for label, name in (
        ("A daily loss limit", "DAILY_LOSS_LIMIT_GBP"), ("A drawdown pause", "DAILY_LOSS_PAUSE_PCT"),
        ("A floating-loss cut-off", "FLOAT_LOSS_FORCE_CLOSE_PCT"), ("An emergency cut-off", "EMERGENCY_CUTOFF_LOSS_PCT"),
        ("The high-risk lot cap", "ENFORCE_HIGH_RISK_LOT_CAP"), ("Capping trades to the lot cap", "CAP_TRADES_TO_LOT_CAP"), ("Balance-based lot sizing", "AUTO_ADJUST_LOTS_TO_BALANCE"),
        ("A delayed 'now' timer", "SELL_NOW_DELAY_SECONDS")) if getattr(settings, name, 0)]
    return active + list(NOT_MODELLED)


def _done(signal: Signal) -> bool:
    return all(x.state in ("closed", "cancelled") for x in signal.layers)


def _policies(settings, symbol: str):
    import dynamic_risk
    import risk_lifecycle

    scale = PIP.get(symbol, 0.10) / 0.10
    return (dynamic_risk.scale_dynamic_risk_policy(dynamic_risk.read_dynamic_risk_policy(settings), scale),
            risk_lifecycle.scale_lifecycle_policy(risk_lifecycle.read_lifecycle_policy(settings), scale))


def _costs_for(symbol: str, costs: Costs) -> Costs:
    """Costs entered in gold price units, restated in the same number of pips for BTCXAU."""
    if symbol != "BTCXAU":
        return costs
    scale = gold_dollar_scale(symbol)
    return replace(costs, slippage=costs.slippage * scale, stops_distance=costs.stops_distance * scale, digits=5)


def replay(steps: Sequence[Step], signals: Sequence[dict], settings, costs: Costs, manage: bool = True):
    """(executed signals, notes). Steps are processed once, in order: nothing later is consulted."""
    import parser
    import tcfx_channel

    notes: List[str] = []
    queue = sorted(signals, key=lambda s: s["time"])
    active: List[Signal] = []
    finished: List[Signal] = []
    parsed_policies: Dict[str, tuple] = {}
    atrs: Dict[tuple, Atr] = {}
    policy = _policies(settings, "XAUUSD")[0]
    key = (TIMEFRAMES.get(policy.atr_timeframe, 300), policy.atr_period)
    atrs[key] = Atr(*key)
    position = 0
    skipped = 0
    guard = SpreadGuard(settings)
    for step in steps:
        commands: Dict[int, List[tuple]] = {}
        atrs[key].roll(step.time)
        while position < len(queue) and queue[position]["time"] + costs.latency <= step.time:
            raw = queue[position]
            position += 1
            if step.time - (raw["time"] + costs.latency) > 3600:
                skipped += 1  # no price within an hour of the message
                continue
            # As the copier does: a message that names no instrument belongs to BTCXAU when only BTCXAU trades
            # are open from that channel, and to nothing when BTCXAU and another instrument both are.
            kinds = {s.symbol == "BTCXAU" for s in active
                     if s.provider == (raw.get("provider") or "") and not _done(s)}
            unnamed = could_be_btcxau_follow_up(raw["text"])
            options = dict(message_id=position, log_output=False, validate_sanity=False)
            own_format = tcfx_channel.is_provider(raw.get("provider"))
            context = unnamed and kinds == {True}
            if own_format:
                parsed = tcfx_channel.parse(raw["text"], remember=False, btcxau_context=context, **options)
                if parsed and parsed.get("tcfx"):
                    parsed["tcfx_lot_multiplier"] = tcfx_channel.lot_multiplier.get()
            else:
                parsed = parser.parse_message(raw["text"], btcxau_context=context, **options)
            if parsed and parsed.get("event_type") == "NEW_SIGNAL" and not own_format:
                parsed = parser.finalize_signal_sanity(parsed, live_price=step.open, log_output=False)
            parsed = parser.collapse_narrow_zone(parsed)
            if parsed and parsed.get("event_type") == "TRADE_MANAGEMENT":
                action = str(parsed.get("management_action") or "").replace("ACTION_", "")
                if action not in ("FULL_CLOSE", "BREAKEVEN", "CANCEL_PENDING", "TP1_HIT_REPLY"):
                    notes.append(f"Message {position} is a follow-up this test does not apply ({action}).")
                    continue
                if action == "BREAKEVEN" and not getattr(settings, "CHANNEL_BREAKEVEN_ENABLED", False):
                    notes.append(f"Message {position}: channel breakeven is ignored, as the copier ignores it.")
                    continue
                if unnamed and kinds == {True, False}:
                    notes.append(f"Message {position}: BTCXAU and another trade are open; not applied.")
                    continue
                if not manage:
                    continue
                # Like the copier: the newest trade in the same symbol from the same channel.
                about = str(parsed.get("symbol") or "").split(".")[0].upper()
                mine = [s for s in active if s.provider == (raw.get("provider") or "") and not _done(s)
                        and about in ("", s.symbol)]
                if action == "BREAKEVEN":
                    mine = [s for s in mine if _open_layers(s)] or mine
                if mine:
                    commands.setdefault(mine[-1].number, []).append(
                        (action, str(parsed.get("cancel_direction") or "").upper()))
                continue
            if not parsed or parsed.get("event_type") != "NEW_SIGNAL":
                notes.append(f"Message {position} is not a new signal; ignored.")
                continue
            symbol = str(parsed.get("symbol") or "XAUUSD").split(".")[0].upper()
            if is_btcxau(parsed.get("symbol")):
                symbol = "BTCXAU"
                parsed["symbol"] = symbol
            if (symbol == "BTCXAU") != (step.open < BTCXAU_MAX):
                notes.append(f"Message {position}: the price file is not {symbol} prices; ignored.")
                continue
            if symbol not in PIP:
                notes.append(f"Message {position}: {symbol} replay is not supported; ignored.")
                continue
            parsed_policies.setdefault(symbol, _policies(settings, symbol))
            if _blackout(step.time, settings):
                notes.append(f"Message {position}: the copier would not enter during the blackout hours.")
                continue
            atr = atrs[key].read(step.time)
            signal, refusal = plan_signal(position, raw, step.open, step.spread, atr, settings,
                                          _costs_for(symbol, costs),
                                          parsed_policies[symbol][0], parsed)
            if signal is None:
                notes.append(f"Message {position}: the copier would refuse it, {refusal}.")
                continue
            signal.events.insert(0, (step.time, f"Signal: {signal.side} {signal.symbol}, ATR {price_text(atr)}"))
            active.append(signal)
        for signal in active:
            dynamic, lifecycle = parsed_policies[signal.symbol]
            own = _costs_for(signal.symbol, costs)
            for command in commands.get(signal.number, ()):
                _follow_up(signal, *command, step, own, settings)
            paused = manage and bool(_open_layers(signal)) and guard.paused(signal.symbol, step.spread)
            advance(signal, step, lambda: atrs[key].read(step.time), dynamic, lifecycle, settings, own, manage, paused)
        finished += [s for s in active if _done(s)]
        active = [s for s in active if not _done(s)]
        atrs[key].add(step)  # after use: decisions only ever see completed bars
    last = steps[-1]
    for signal in active:
        for layer in signal.layers:
            if layer.state == "open":
                price = last.close + (0.0 if signal.side == "BUY" else last.spread)
                _close(layer, signal, price, last.time, "END_OF_DATA", _costs_for(signal.symbol, costs))
            else:
                layer.state = "cancelled"
        finished.append(signal)
    skipped += len(queue) - position
    if skipped:
        notes.append(f"{skipped} signal(s) had no price data at their time and were not simulated.")
    return sorted(finished, key=lambda s: s.at), notes


def rows_from(signals: Sequence[Signal], managed_off: Sequence[Signal] = ()) -> List[dict]:
    """One result row per signal, combining its layers."""
    original = {s.number: round(sum(x.pnl for x in s.layers if x.state == "closed"), 2) for s in managed_off}
    rows = []
    for s in signals:
        closed = [x for x in s.layers if x.state == "closed"]
        if not closed:
            continue
        lots = sum(x.lot for x in closed)
        weighted = lambda name: sum(getattr(x, name) * x.lot for x in closed) / lots
        sign = 1.0 if s.side == "BUY" else -1.0
        move = sign * (weighted("exit") - weighted("entry"))
        risk = abs(weighted("entry") - weighted("initial_sl"))
        rows.append({
            "signal": s.number, "provider": s.provider, "symbol": s.symbol, "side": s.side,
            "opened": min(x.opened for x in closed), "closed": max(x.closed for x in closed), "lots": round(lots, 4),
            "entry": round(weighted("entry"), 5), "exit": round(weighted("exit"), 5),
            "pnl": round(sum(x.pnl for x in closed), 2), "mfe": round(weighted("mfe"), 5),
            "mae": round(weighted("mae"), 5), "r": round(move / risk, 3) if risk else None,
            "reason": closed[-1].reason if len({x.reason for x in closed}) == 1 else "MIXED",
            "atr": round(s.atr_at_entry, 4), "original_tp": s.original_tp, "move": round(move, 5),
            "unmanaged_pnl": original.get(s.number),
            "layers": [{"layer": x.name, "entry": x.entry, "exit": x.exit, "lot": x.lot, "pnl": x.pnl,
                        "reason": x.reason, "initial_sl": x.initial_sl, "sl": x.sl, "tp": x.tp} for x in closed]})
    return rows


def diagnostics(rows: Sequence[dict], steps: Sequence[Step]) -> List[Tuple[str, str]]:
    """What the management did, measured after the fact. Nothing is optimised or applied."""
    if not rows:
        return []
    managed = ("ATR_TRAIL", "BE_LOCK", "MFE_LOCK", "R_LOCK", "AUTO_BE", "INTERIM_FLOOR", "MILESTONE_FLOOR")
    near = protected = early = 0
    given = []
    for row in rows:
        sign = 1.0 if row["side"] == "BUY" else -1.0
        target = sign * (row["original_tp"] - row["entry"]) if row["original_tp"] else None
        layers = row["layers"]
        by_stop = [x for x in layers if x["reason"] in managed]
        if target and target > 0 and row["reason"] != "TP" and 0.8 * target <= row["mfe"] < target:
            near += 1
        if by_stop and row["pnl"] > 0:
            protected += 1
        if by_stop and row["original_tp"]:
            stop = by_stop[0]["initial_sl"]
            for step in steps:
                if step.time <= row["closed"]:
                    continue
                if sign * ((step.low if sign > 0 else step.high) - stop) <= 0:
                    break
                if sign * ((step.high if sign > 0 else step.low) - row["original_tp"]) >= 0:
                    early += 1
                    break
        if row["mfe"] > 0:
            given.append(max(0.0, row["mfe"] - row["move"]))
    result = [("Closed after reaching 80% of the target, but not the target", str(near)),
              ("Managed stop closed the trade in profit", str(protected)),
              ("Managed stop closed, then the original target was reached first", str(early)),
              ("Average price given back from the best point", price_text(sum(given) / len(given)) if given else "—")]
    pairs = [(r["pnl"], r["unmanaged_pnl"]) for r in rows if r["unmanaged_pnl"] is not None]
    if pairs:
        result.append(("Managed result minus original SL/TP result", f"{sum(a - b for a, b in pairs):+.2f}"))
    names = sorted({x["layer"] for r in rows for x in r["layers"]})
    for name in names:
        values = [x["pnl"] for r in rows for x in r["layers"] if x["layer"] == name]
        result.append((f"Layer {name}: trades / net", f"{len(values)} / {sum(values):+.2f}"))
    atrs = sorted(r["atr"] for r in rows if r["atr"] > 0)
    if len(atrs) >= 4:
        middle = atrs[len(atrs) // 2]
        for label, group in (("Calmer half (ATR below median) net", [r for r in rows if 0 < r["atr"] < middle]),
                             ("Volatile half net", [r for r in rows if r["atr"] >= middle])):
            result.append((label, f"{sum(r['pnl'] for r in group):+.2f} ({len(group)} trades)"))
    return result


def sample_data(seed: int = 11) -> Tuple[List[Step], List[dict]]:
    """Made-up gold prices and messages for trying the Lab. Labelled as such by the screen."""
    rng = random.Random(seed)
    start = datetime(2026, 12, 14, 7, tzinfo=timezone.utc).timestamp()
    price, steps, signals = 2650.0, [], []
    for i in range(2880):
        drift = 0.12 * math.sin(i / 140)
        o = price
        c = round(o + drift + rng.gauss(0, 0.9), 2)
        steps.append(Step(start + i * 60, o, round(max(o, c) + abs(rng.gauss(0, 0.5)), 2),
                          round(min(o, c) - abs(rng.gauss(0, 0.5)), 2), c, 0.2))
        price = c
        if i % 190 == 100:
            side = "Buy" if drift >= 0 else "Sell"
            sign = 1 if side == "Buy" else -1
            text = (f"{side} XAUUSD {c:.0f}-{c - sign * 6:.0f}\nTP1 {c + sign * 6:.0f}\nTP2 {c + sign * 12:.0f}\n"
                    f"SL {c - sign * 11:.0f}")
            signals.append({"time": start + i * 60, "text": text, "provider": "Sample provider"})
    return steps, signals


def run_job(job: dict) -> dict:
    costs = Costs(**job.get("costs", {}))
    settings = test_settings(job.get("overrides", {}))
    if job.get("sample"):
        steps, signals = sample_data()
        ticks = False
    else:
        steps, ticks = read_prices(job["prices"], costs.spread)
        signals = job["signals"] if isinstance(job.get("signals"), list) else read_signals(job["signals"])
    if not signals:
        raise ValueError("there are no signals to replay")
    managed, notes = replay(steps, signals, settings, costs)
    unmanaged, _ = replay(steps, signals, settings, costs, manage=False)
    rows = rows_from(managed, unmanaged)
    notes.insert(0, "Tick data: prices were replayed one by one." if ticks else
                 "Candle data: the order of prices inside a candle is unknown. A stop is assumed to be hit "
                 "before a target, and new stops apply from the next candle.")
    if any(r["reason"] == "END_OF_DATA" for r in rows):
        notes.append("Some positions were still open when the data ended and were closed at the last price.")
    every = max(1, len(steps) // 1500)
    chart = []
    for i in range(0, len(steps), every):
        group = steps[i:i + every]
        chart.append([group[0].time, group[0].open, max(s.high for s in group), min(s.low for s in group),
                      group[-1].close])
    events = sorted([(at, s.number, text) for s in managed for at, text in s.events], key=lambda e: e[0])
    return {"rows": rows, "events": events, "chart": chart, "notes": notes, "ticks": ticks,
            "diagnostics": diagnostics(rows, steps), "balance": costs.balance,
            "not_modelled": not_modelled(settings),
            "overrides": job.get("overrides", {}), "sample": bool(job.get("sample")),
            "signals": len(signals), "period": [steps[0].time, steps[-1].time]}


def main(argv: Optional[Sequence[str]] = None) -> int:
    import logging
    import os

    os.environ["DRY_RUN"] = "true"
    source, target = (argv if argv is not None else sys.argv[1:])[:2]
    logging.disable(logging.CRITICAL)
    try:
        with open(source, encoding="utf-8") as handle:
            job = json.load(handle)
        result = current_values() if job.get("defaults") else run_job(job)
        payload = {"ok": True, "result": result}
    except Exception as exc:
        payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}" if not isinstance(exc, ValueError)
                   else str(exc)}
    with open(target, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
