"""Strategy Lab replay. Runs in its own process and has no way to reach a broker.

It imports the signal parser and the engine's pure risk functions, never MetaTrader5, the executor
or the engine. Test settings are applied to a throwaway namespace: `.env` is only read.

Modelled: entries by layer, initial SL/TP with ATR scaling, breakeven, ATR trail, MFE lock,
auto breakeven, interim floor, R-Lock, pending cancel at TP1. Not modelled: runner stages and TP
lifting, later channel messages, staged entry, spread pauses, daily limits.
"""

from __future__ import annotations

import csv
import json
import math
import random
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

PIP = {"XAUUSD": 0.10, "GOLD": 0.10, "BTCUSD": 10.0, "DJ30": 1.0, "US30": 1.0}
CONTRACT = {"XAUUSD": 100.0, "GOLD": 100.0, "BTCUSD": 1.0, "DJ30": 1.0, "US30": 1.0}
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
        for number, row in enumerate(reader, start=2):
            if len(steps) >= MAX_STEPS:
                raise ValueError(f"price file has more than {MAX_STEPS:,} rows; use a shorter period")
            try:
                when = parse_time(row[names["time"]])
                if ticks:
                    bid = float(row[names["bid"]])
                    ask = float(row[names["ask"]]) if "ask" in names and row[names["ask"]] else bid + spread
                    steps.append(Step(when, bid, bid, bid, bid, max(0.0, ask - bid)))
                else:
                    o, h, l, c = (float(row[names[k]]) for k in ("open", "high", "low", "close"))
                    if not (l <= min(o, c) <= max(o, c) <= h) or l <= 0:
                        raise ValueError
                    steps.append(Step(when, o, h, l, c, spread))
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

    def add(self, step: Step) -> None:
        bucket = int(step.time // self.seconds)
        if self.bar and bucket != self.bar[0]:
            _, high, low, close = self.bar
            previous = self.previous
            if previous is not None:
                self.ranges.append(max(high - low, abs(high - previous), abs(low - previous)))
                del self.ranges[:-self.period]
            self.previous, self.bar = close, None
        if self.bar:
            self.bar[1:] = [max(self.bar[1], step.high), min(self.bar[2], step.low), step.close]
        else:
            self.bar = [bucket, step.high, step.low, step.close]

    @property
    def value(self) -> float:
        return sum(self.ranges) / len(self.ranges) if self.ranges else 0.0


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


def lots_for(settings: SimpleNamespace, costs: Costs, count: int) -> List[float]:
    step = costs.volume_step or 0.01
    lots = []
    for lot in list(settings.BASE_LAYER_LOTS)[:count]:
        sized = math.floor(lot * settings.RISK_LOT_MULTIPLIER / step + 1e-9) * step
        lots.append(round(max(costs.volume_min, sized), 4))
    return lots


def plan_signal(number: int, raw: dict, price: float, atr: float, settings: SimpleNamespace, costs: Costs,
                policy, parsed) -> Signal:
    """Turn a parsed message into layer orders, using only what is known at that moment."""
    import state_manager
    from dynamic_risk import scale_sl_tp_by_atr

    symbol = str(parsed.get("symbol") or "XAUUSD").split(".")[0].upper()
    side = parsed["direction"].upper()
    sign = 1.0 if side == "BUY" else -1.0
    pip = PIP.get(symbol, 0.10)
    count = max(1, min(4, int(settings.MAX_ORDERS_PER_SIGNAL)))
    ask = price + costs.spread
    market = ask if side == "BUY" else price
    single = parsed.get("single_price")
    tiers = parsed.get("zone_tiers")
    if parsed.get("is_instant_now"):
        orders = [("market", market)] * count
    elif tiers:
        targets = (list(tiers.values()) if isinstance(tiers, dict) else
                   list(state_manager._compute_default_zone_targets(parsed.get("entry_tiers"), side).values()))
        orders = [("market", market)] + [("limit", float(p)) for p in targets[1:count]]
    elif single:
        single = float(single)
        if parsed.get("is_stop_order"):
            kind = "stop"
        elif parsed.get("is_limit_order") or sign * (market - single) > 0:
            kind = "limit"
        else:
            kind = "market" if abs(market - single) <= 5 * pip else "stop"
        orders = [(kind, market if kind == "market" else single)] * count
    else:
        orders = [("market", market)] * count

    anchor = orders[0][1]
    sl = parsed.get("sl") if parsed.get("sl_valid", True) else None
    levels = dict(parsed.get("tp_levels") or {})
    final_tp = parsed.get("final_tp")
    front_run = float(settings.TP_FRONT_RUN_OFFSET) * (pip / 0.10)
    if sl is None and not levels and parsed.get("is_instant_now"):  # the engine's market stub: SL 10, TP 5
        sl, final_tp = round(anchor - sign * 10.0, costs.digits), round(anchor + sign * 5.0, costs.digits)
        levels = {"TP1": final_tp}
    else:
        scaled = scale_sl_tp_by_atr(side, anchor, anchor, atr, policy, costs.digits, sl, parsed.get("raw_tp1"),
                                    levels or None, final_tp, front_run)
        if scaled["applied"]:
            sl, final_tp, levels = scaled["sl"], scaled["final_tp"], scaled["tp_levels"]
    if sl is None:
        sl = round(anchor - sign * float(settings.FALLBACK_SL_PIPS) * pip, costs.digits)
    if final_tp is None:
        tp1 = levels.get("TP1") or anchor + sign * float(settings.FALLBACK_TP1_PIPS) * pip
        final_tp = round(tp1 - sign * front_run, costs.digits)
    lots = lots_for(settings, costs, len(orders))
    layers = [Layer(f"L{i + 1}", kind, level, lots[i], sl=float(sl), initial_sl=float(sl), tp=float(final_tp))
              for i, (kind, level) in enumerate(orders)]
    return Signal(number, raw["time"], side, symbol, raw.get("provider", ""), layers,
                  levels.get("TP1"), levels.get("TP1") or final_tp, pip, atr)


def _close(layer: Layer, signal: Signal, price: float, when: float, reason: str, costs: Costs) -> None:
    sign = 1.0 if signal.side == "BUY" else -1.0
    contract = costs.contract or CONTRACT.get(signal.symbol, 100.0)
    nights = int(when // 86400 - layer.opened // 86400)
    layer.state, layer.exit, layer.closed, layer.reason = "closed", round(price, costs.digits), when, reason
    layer.pnl = round(sign * (layer.exit - layer.entry) * layer.lot * contract * costs.rate
                      - costs.commission * layer.lot - costs.swap * layer.lot * nights, 2)
    signal.events.append((when, f"{layer.name} closed at {layer.exit:g} ({reason}), {layer.pnl:+.2f}"))


def advance(signal: Signal, step: Step, atr: float, policy, lifecycle, settings, costs: Costs,
            manage: bool = True) -> None:
    """One price step. Exits use the stop that existed before this step; new stops apply from the next."""
    import dynamic_risk
    import risk_lifecycle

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
                signal.events.append((step.time, f"{layer.name} opened at {layer.entry:g} ({layer.lot:g} lot)"))
            else:
                layer.state = "pending"
                signal.events.append((step.time, f"{layer.name} {layer.kind} order at {layer.price:g}"))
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
                signal.events.append((step.time, f"{layer.name} filled at {layer.entry:g}"))

    for layer in signal.layers:
        if layer.state != "open":
            continue
        layer.mae = max(layer.mae, sign * (layer.entry - worst))
        if sign * (worst - layer.sl) <= 0:
            gap = sign * (exit_open - layer.sl) <= 0 and layer.name not in just_filled
            price = (exit_open if gap else layer.sl) - sign * costs.slippage
            reason = layer.stop_source or "STOP_LOSS"
            _close(layer, signal, price, step.time, reason, costs)
        elif layer.tp is not None and sign * (best - layer.tp) >= 0 and layer.name not in just_filled:
            # Within the fill candle the order of prices is unknown, so no target is credited there.
            _close(layer, signal, layer.tp, step.time, "TP", costs)

    if signal.tp1 and settings.CANCEL_PENDING_ON_TP1 and sign * (best - signal.tp1) >= 0:
        for layer in signal.layers:
            if layer.state == "pending":
                layer.state = "cancelled"
                signal.events.append((step.time, f"{layer.name} pending order cancelled: TP1 reached"))

    for layer in signal.layers:
        if layer.state != "open":
            continue
        favourable = exit_close if layer.name in just_filled else best
        layer.mfe = max(layer.mfe, sign * (favourable - layer.entry))
        if not manage or atr <= 0:
            continue
        initial_r = (risk_lifecycle.compute_initial_r(layer.entry, layer.initial_sl)
                     if lifecycle.r_lock_enabled else None)
        r_floor = risk_lifecycle.compute_r_lock_floor(
            signal.side, layer.entry, layer.initial_sl, layer.mfe, exit_close, lifecycle,
            costs.digits) if lifecycle.r_lock_enabled else None
        result = dynamic_risk.compute_dynamic_atr_trail_stop(
            signal.side, layer.entry, favourable, layer.peak, layer.sl, atr, policy, costs.digits,
            costs.stops_distance, apply_milestone_floor=False, r_lock_floor=r_floor, initial_r=initial_r,
            mfe_lock_prev_pct=layer.mfe_pct, mfe_lock_prev_profit=layer.mfe_profit, prev_zone=layer.zone,
            auto_be_threshold=policy.auto_be_pips * signal.pip if policy.auto_be_enabled else None,
            auto_be_offset=policy.auto_be_offset_pips * signal.pip)
        layer.peak = result.get("peak_price")
        layer.zone = result.get("trail_zone") or layer.zone
        layer.mfe_pct = max(layer.mfe_pct or 0.0, result.get("mfe_lock_fraction") or 0.0)
        layer.mfe_profit = max(layer.mfe_profit or 0.0, result.get("mfe_lock_profit") or 0.0)
        candidate = result.get("candidate_sl")
        # The broker refuses a stop on the wrong side of, or too close to, the closing price.
        if result.get("should_update") and candidate and sign * (exit_close - candidate) >= costs.stops_distance:
            if sign * (candidate - layer.sl) > 0:
                layer.sl, layer.stop_source = candidate, str(result.get("stop_source") or "ATR_TRAIL")
                signal.events.append((step.time, f"{layer.name} stop to {candidate:g} ({layer.stop_source})"))


def _done(signal: Signal) -> bool:
    return all(x.state in ("closed", "cancelled") for x in signal.layers)


def _policies(settings, symbol: str):
    import dynamic_risk
    import risk_lifecycle

    scale = PIP.get(symbol, 0.10) / 0.10
    return (dynamic_risk.scale_dynamic_risk_policy(dynamic_risk.read_dynamic_risk_policy(settings), scale),
            risk_lifecycle.scale_lifecycle_policy(risk_lifecycle.read_lifecycle_policy(settings), scale))


def replay(steps: Sequence[Step], signals: Sequence[dict], settings, costs: Costs, manage: bool = True):
    """(executed signals, notes). Steps are processed once, in order: nothing later is consulted."""
    import parser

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
    for step in steps:
        while position < len(queue) and queue[position]["time"] + costs.latency <= step.time:
            raw = queue[position]
            position += 1
            if step.time - (raw["time"] + costs.latency) > 3600:
                skipped += 1  # no price within an hour of the message
                continue
            parsed = parser.parse_message(raw["text"], message_id=position, log_output=False)
            if not parsed or parsed.get("event_type") != "NEW_SIGNAL":
                notes.append(f"Message {position} is not a new signal; ignored.")
                continue
            symbol = str(parsed.get("symbol") or "XAUUSD").split(".")[0].upper()
            if symbol not in PIP:
                notes.append(f"Message {position}: {symbol} replay is not supported; ignored.")
                continue
            parsed_policies.setdefault(symbol, _policies(settings, symbol))
            atr = atrs[key].value
            signal = plan_signal(position, raw, step.open, atr, settings, costs, parsed_policies[symbol][0], parsed)
            signal.events.insert(0, (step.time, f"Signal: {signal.side} {signal.symbol}, ATR {atr:.2f}"))
            active.append(signal)
        for signal in active:
            dynamic, lifecycle = parsed_policies[signal.symbol]
            advance(signal, step, atrs[key].value, dynamic, lifecycle, settings, costs, manage)
        finished += [s for s in active if _done(s)]
        active = [s for s in active if not _done(s)]
        atrs[key].add(step)  # after use: decisions only ever see completed bars
    last = steps[-1]
    for signal in active:
        for layer in signal.layers:
            if layer.state == "open":
                price = last.close + (0.0 if signal.side == "BUY" else last.spread)
                _close(layer, signal, price, last.time, "END_OF_DATA", costs)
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
              ("Average price given back from the best point", f"{sum(given) / len(given):.2f}" if given else "—")]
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
