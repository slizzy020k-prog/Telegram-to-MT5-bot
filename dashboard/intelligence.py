"""What the engine is doing with each position, read from its own state and policy. Read-only.

Stored telemetry is shown as the engine wrote it. Activation thresholds come from the engine's own
trail function and tier parsers; nothing here decides or submits anything. None means not recorded.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import dynamic_risk
import risk_lifecycle
from dashboard import market as md

CLOSED = ("CLOSED", "CANCELLED", "EXPIRED", "INVALIDATED")


class Policies(tuple):
    __slots__ = ()

    def __new__(cls, dynamic, lifecycle):
        return super().__new__(cls, (dynamic, lifecycle))

    dynamic = property(lambda self: self[0])
    lifecycle = property(lambda self: self[1])


def default_policies() -> Policies:
    return Policies(dynamic_risk.DynamicRiskPolicy(), risk_lifecycle.LifecyclePolicy())


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value)


def _positive(*values: Any) -> Optional[float]:
    return next((v for v in map(_number, values) if v and v > 0), None)


def timestamp(value: Any) -> Optional[float]:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()


@dataclass(frozen=True)
class Layer:
    name: str
    ticket: Optional[int]
    status: str
    role: str
    lot: float
    entry: Optional[float]
    price: Optional[float]
    initial_sl: Optional[float]
    sl: Optional[float]
    tp: Optional[float]
    floating: Optional[float]
    be_locked: bool
    be_sl: Optional[float]
    peak: Optional[float]
    mfe: Optional[float]
    atr: Optional[float]
    trail_distance: Optional[float]
    trail_multiplier: Optional[float]
    trail_zone: str
    trail_candidate: Optional[float]
    locked_fraction: float
    locked_profit: float
    live: bool  # an open position at the broker


@dataclass(frozen=True)
class SignalView:
    key: str
    signal: str
    chat_id: str
    symbol: str
    side: str
    status: str
    created: Optional[float]
    layers: Tuple[Layer, ...]
    stop_source: str

    @property
    def open_layers(self) -> Tuple[Layer, ...]:
        return tuple(x for x in self.layers if x.live)

    @property
    def lots(self) -> float:
        return round(sum(x.lot for x in self.open_layers), 4)

    @property
    def floating(self) -> Optional[float]:
        values = [x.floating for x in self.open_layers if x.floating is not None]
        return round(sum(values), 2) if values else None

    @property
    def entry(self) -> Optional[float]:
        rows = [(x.entry, x.lot) for x in self.open_layers if x.entry]
        total = sum(lot for _, lot in rows)
        return round(sum(e * lot for e, lot in rows) / total, 5) if total else None

    @property
    def price(self) -> Optional[float]:
        return next((x.price for x in self.open_layers if x.price), None)


def build(records: Dict[str, Any], positions: Sequence[md.Position] = (),
          quotes: Sequence[md.Quote] = ()) -> List[SignalView]:
    """Signals that still have something open or pending, newest first. Each ticket appears once."""
    by_ticket = {p.ticket: p for p in positions or ()}
    seen: set = set()
    views = []
    for key, record in records.items():
        if str(key).startswith("_") or not isinstance(record, dict):
            continue
        if str(record.get("status") or "").upper() in CLOSED:
            continue
        side = str(record.get("direction") or "BUY").upper()
        meta = record.get("dynamic_atr_trail") or {}
        layers = []
        for name, raw in sorted((record.get("layers") or {}).items()):
            if not isinstance(raw, dict):
                continue
            ticket = int(raw["ticket"]) if str(raw.get("ticket") or "").isdigit() else None
            if ticket is not None and ticket in seen:
                continue
            if ticket is not None:
                seen.add(ticket)
            position = by_ticket.get(ticket)
            status = str(raw.get("status") or "").upper() or "UNKNOWN"
            price = None
            if position:
                quote = next((q for q in quotes if q.key == position.key), None)
                if quote:
                    price = quote.bid if side == "BUY" else quote.ask
            layers.append(Layer(
                name=name, ticket=ticket, status=status, role=str(raw.get("role") or ""),
                lot=position.volume if position else (_number(raw.get("lot")) or 0.0),
                entry=position.entry if position else _positive(raw.get("entry_price"), raw.get("target_price")),
                price=price, initial_sl=_positive(raw.get("initial_sl")),
                sl=position.sl if position else _positive(raw.get("broker_sl"), raw.get("sl")),
                tp=position.tp if position else _positive(raw.get("tp")),
                floating=position.profit if position else None,
                be_locked=bool(raw.get("be_locked")), be_sl=_positive(raw.get("be_sl")),
                peak=_positive(raw.get("mfe_peak_price"), raw.get("dynamic_atr_trail_peak")),
                mfe=_number(raw.get("mfe_dollars")),
                atr=_positive(raw.get("dynamic_atr_trail_atr"), meta.get("atr")),
                trail_distance=_positive(raw.get("dynamic_atr_trail_dist"), meta.get("trail_dist")),
                trail_multiplier=_positive(raw.get("dynamic_atr_trail_mult"), meta.get("trail_mult")),
                trail_zone=str(raw.get("dynamic_atr_trail_zone") or meta.get("trail_zone") or ""),
                trail_candidate=_positive(raw.get("dynamic_atr_trail_sl")),
                locked_fraction=_number(raw.get("mfe_lock_pct_reached")) or 0.0,
                locked_profit=_number(raw.get("mfe_lock_profit_reached")) or 0.0,
                live=position is not None))
        message = record.get("message_id")
        views.append(SignalView(
            key=str(key), signal=str(message if message is not None else str(key).rsplit(":", 1)[-1]),
            chat_id=str(record.get("chat_id") or ""), symbol=str(record.get("symbol") or ""), side=side,
            status=str(record.get("status") or "UNKNOWN").upper(), created=timestamp(record.get("created_at")),
            layers=tuple(layers), stop_source=str(record.get("active_stop_source") or meta.get("stop_source") or "")))
    return sorted(views, key=lambda v: -(v.created or 0))


def records_from_positions(positions: Sequence[md.Position], created: float) -> Dict[str, Any]:
    """Simulation mode only: present the simulated positions as one signal."""
    layers = {}
    for p in positions:
        sign = 1 if p.side == "BUY" else -1
        layers[p.layer] = {"ticket": p.ticket, "status": "OPEN", "lot": p.volume, "entry_price": p.entry,
                           "initial_sl": p.sl, "tp": p.tp, "be_sl": p.breakeven, "mfe_dollars": 4.2,
                           "mfe_peak_price": round(p.entry + sign * 4.2, 2), "dynamic_atr_trail_atr": 3.6,
                           "dynamic_atr_trail_dist": 5.04, "dynamic_atr_trail_mult": 1.4,
                           "dynamic_atr_trail_zone": "STANDARD"}
    return {"SIM:1001": {"message_id": 1001, "chat_id": "SIM-1", "symbol": "XAUUSD", "direction": "BUY",
                         "status": "ACTIVE", "created_at": datetime.fromtimestamp(created, timezone.utc).isoformat(),
                         "layers": layers}} if layers else {}


def price_risk(layer: Layer, side: str, stop: Optional[float]) -> Optional[float]:
    """Price distance that can still be lost to `stop` (0 when the stop is at or beyond entry)."""
    if stop is None or layer.entry is None:
        return None
    return round(max(0.0, (layer.entry - stop) if side == "BUY" else (stop - layer.entry)), 5)


def thresholds(layer: Layer, side: str, policies: Policies) -> Dict[str, Optional[float]]:
    """Breakeven and trail activation distances as the engine computes them for this layer."""
    if layer.entry is None or layer.atr is None:
        return {"be": None, "trail": None}
    initial_r = (risk_lifecycle.compute_initial_r(layer.entry, layer.initial_sl)
                 if policies.lifecycle.r_lock_enabled and layer.initial_sl else None)
    peak = layer.peak or layer.entry
    result = dynamic_risk.compute_dynamic_atr_trail_stop(
        side, layer.entry, peak, peak, None, layer.atr, policies.dynamic, initial_r=initial_r)
    return {"be": result.get("be_threshold"), "trail": result.get("trail_activation_threshold")}


def excursion(layer: Layer, side: str) -> Dict[str, Optional[float]]:
    sign = 1.0 if side == "BUY" else -1.0
    current = None if layer.price is None or layer.entry is None else sign * (layer.price - layer.entry)
    mfe = layer.mfe
    given = None if mfe is None or current is None else max(0.0, mfe - current)
    capture = None if not mfe or current is None else max(0.0, current) / mfe
    stop = None if layer.sl is None or layer.entry is None else max(0.0, sign * (layer.sl - layer.entry))
    return {"mfe": mfe, "current": current, "given_back": given, "capture": capture, "stop_protects": stop}


def mfe_lock(layer: Layer, policies: Policies) -> Dict[str, Any]:
    policy = policies.dynamic
    result: Dict[str, Any] = {"enabled": bool(policy.mfe_lock_enabled), "next": None, "stage": layer.locked_fraction}
    if not policy.mfe_lock_enabled or not layer.atr:
        return result
    low = max(0.01, policy.mfe_lock_atr_min_dollars)
    bounded = min(max(layer.atr, low), max(low, policy.mfe_lock_atr_max_dollars))
    ratio = max(0.0, layer.mfe or 0.0) / bounded
    for threshold, fraction in dynamic_risk._parse_mfe_lock_tiers(policy.mfe_lock_tiers):
        if ratio < threshold and fraction > layer.locked_fraction:
            result["next"] = (threshold * bounded, fraction)
            break
    return result


def r_lock(layer: Layer, side: str, policies: Policies) -> Dict[str, Any]:
    policy = policies.lifecycle
    risk = (risk_lifecycle.compute_initial_r(layer.entry, layer.initial_sl)
            if layer.entry and layer.initial_sl else None)
    result: Dict[str, Any] = {"enabled": bool(policy.r_lock_enabled), "risk": risk, "current": None,
                              "highest": None, "stage": None, "protected": None, "next": None, "held": None}
    if not risk:
        return result
    sign = 1.0 if side == "BUY" else -1.0
    if layer.price is not None:
        result["current"] = sign * (layer.price - layer.entry) / risk
    if layer.mfe is None:
        return result
    result["highest"] = layer.mfe / risk
    if not policy.r_lock_enabled or risk < policy.r_lock_min_r_dollars:
        return result
    tiers = sorted(policy.r_lock_tiers)
    reached = [(threshold, fraction) for threshold, fraction in tiers if layer.mfe + 1e-9 >= threshold * risk]
    if reached:
        result["stage"] = reached[-1][0]
        result["protected"] = max(fraction for _, fraction in reached)
        floor = layer.entry + sign * result["protected"] * risk
        result["held"] = layer.sl is not None and sign * (layer.sl - floor) >= -1e-6
    result["next"] = next((t for t, _ in tiers if layer.mfe + 1e-9 < t * risk), None)
    return result


@dataclass(frozen=True)
class Event:
    at: float
    kind: str
    title: str
    detail: str


_TITLES = {
    "signal_received": "Signal received", "signal_rejected": "Signal not executed", "signal": "Signal checked",
    "risk_check": "Risk check", "order_request": "Order requested", "broker_response": "Broker response",
    "position": "Position", "stop_change": "Stop modified", "breakeven": "Breakeven", "atr_trail": "ATR trailing",
    "mfe": "MFE protection", "r_lock": "R-Lock", "take_profit": "Take profit", "position_closed": "Position closed",
    "connection": "Connection", "recovery": "Recovery", "warning": "Warning", "error": "Error", "engine": "Engine",
}


def timeline(events: Sequence[dict], signal: str, chat_id: str, tickets: Sequence[int],
             created: Optional[float] = None, closed: Optional[Tuple[float, str]] = None) -> List[Event]:
    """Recorded events for one signal, oldest first. Reasons are only the recorded ones."""
    wanted = {int(t) for t in tickets}
    result = []
    for e in events:
        by_signal = e.get("signal") == signal and e.get("chat") in (None, "", chat_id)
        if not (by_signal or (e.get("ticket") in wanted)):
            continue
        data = e.get("data") or {}
        detail = str(e.get("reason") or "")
        values = "  ".join(f"{k}={data[k]}" for k in ("volume", "price", "sl", "tp", "retcode", "pnl")
                           if data.get(k) not in (None, "", 0, 0.0))
        if e.get("ticket"):
            values = f"#{e['ticket']}  {values}".strip()
        result.append(Event(float(e["at"]), str(e["kind"]), _TITLES.get(e["kind"], str(e["kind"])),
                            "  ·  ".join(x for x in (detail, values) if x)))
    kinds = {e.kind for e in result}
    if created and "signal_received" not in kinds:
        result.append(Event(created, "signal_received", "Signal recorded", "From the saved signal state"))
    if closed and "position_closed" not in kinds:
        result.append(Event(closed[0], "position_closed", "Position closed", f"{closed[1]} (trade ledger)"))
    return sorted(result, key=lambda e: e.at)


def stop_history(events: Sequence[dict]) -> Dict[int, List[Tuple[float, float]]]:
    """Stops the broker was asked to set, per ticket, keeping only accepted requests."""
    pending: Dict[int, Tuple[float, float]] = {}
    history: Dict[int, List[Tuple[float, float]]] = {}
    for e in events:
        ticket = e.get("ticket")
        if ticket is None:
            continue
        if e.get("kind") == "order_request":
            pending.pop(ticket, None)
            sl = _positive((e.get("data") or {}).get("sl"))
            if sl:
                pending[ticket] = (float(e["at"]), sl)
        elif e.get("kind") == "broker_response" and ticket in pending:
            request = pending.pop(ticket)
            if (e.get("data") or {}).get("retcode") in (10008, 10009):
                history.setdefault(ticket, []).append(request)
    return history
