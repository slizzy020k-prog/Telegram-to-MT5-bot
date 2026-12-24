"""Exclusive US30 OCO Stop/Limit-Order channel engine (-1209897023 / -1001209897023).

Completely isolated from XAUUSD / legacy channel parsing, state, and dynamic ATR
trailing rules so existing channels keep their exact behavior untouched.
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import entry_gate

_ORDER_TYPE_BUY_LIMIT = 2
_ORDER_TYPE_SELL_LIMIT = 3
_ORDER_TYPE_BUY_STOP = 4
_ORDER_TYPE_SELL_STOP = 5
_POS_TYPE_BUY = 0
_POS_TYPE_SELL = 1

_US30_INSTRUMENT_RE = re.compile(r"\b(?:US\s*30|DJ\s*30|DOW(?:\s*JONES)?|WS\s*30|USA\s*30)\b", re.IGNORECASE)
_INSTRUMENT_LINE_RE = re.compile(r"^\s*instrument\s*[:=\-]\s*(.+)$", re.IGNORECASE)
_BROKER_HEADER_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9 ._-]{1,60}?)\s+data\s*:\s*$", re.IGNORECASE)
_ORDER_TOKEN_RE = re.compile(r"\b(BUY|SELL)\s+(STOP|LIMIT)\b", re.IGNORECASE)
_TRIGGERED_AFTER_RE = re.compile(
    r"^\s*(?:order\s+)?(?:is|was|has\s+been\s+)?(?:triggered|filled|hit|activated|cancelled|canceled|deleted|closed)\b",
    re.IGNORECASE,
)
_FIELD_VALUE_RE = re.compile(
    r"^\s*(ENTRY|SL|TP)\s*[:=\-]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
    re.IGNORECASE,
)

_DELETE_VERB = r"(?:delete|delet|del|cancel|cancle|remove|remvoe|rm|drop|kill|clear|close|colse)"
_DELETE_STOP_BOTH_RE = re.compile(
    rf"\b{_DELETE_VERB}\b.*\b(?:both|all)\b.*\b(?:stop|stops|limit|limits|order|orders|pending)\b"
    rf"|\b(?:delete|delet|cancel|cancle|remove|remvoe|clear)\s+(?:pending|both)\b",
    re.IGNORECASE,
)
_DELETE_SELL_STOP_RE = re.compile(
    rf"\b{_DELETE_VERB}\b(?:\s+(?:the|my|our|pending|open))*\s+sell\s*(?:stop|limit|order)?\b"
    rf"|\bsell\s+(?:stop|limit)\b.*\b(?:delete|delet|cancel|cancle|remove|remvoe|deleted|cancelled)\b",
    re.IGNORECASE,
)
_DELETE_BUY_STOP_RE = re.compile(
    rf"\b{_DELETE_VERB}\b(?:\s+(?:the|my|our|pending|open))*\s+buy\s*(?:stop|limit|order)?\b"
    rf"|\bbuy\s+(?:stop|limit)\b.*\b(?:delete|delet|cancel|cancle|remove|remvoe|deleted|cancelled)\b",
    re.IGNORECASE,
)

_CLOSE_ALL_RE = re.compile(
    r"\b(?:close|colse|cls|exit)\b(?:\s+(?:all|every|the|my|our|open|trades?|positions?|everything))*\s*"
    r"(?:manually|manual|for\s+(?:for\s+)?today|all\s+trades?|trades?|positions?|everything|now)\b"
    r"|\b(?:close|colse)\b.*\b(?:manually|manual)\b"
    r"|\b(?:close|colse)\b.*\b(?:for\s+(?:for\s+)?today|end\s+of\s+day)\b",
    re.IGNORECASE,
)


def _expand_chat_id_variants(raw_id: Any) -> Set[int]:
    """Return all integer Telegram chat ID representations (-123 and -100123)."""
    variants: Set[int] = set()
    try:
        cid = int(str(raw_id).strip())
    except (TypeError, ValueError):
        return variants
    if cid == 0:
        return variants
    variants.add(cid)
    s = str(cid)
    if s.startswith("-100") and len(s) > 4:
        variants.add(int("-" + s[4:]))
    elif cid < 0:
        variants.add(int("-100" + str(abs(cid))))
    return variants


def parse_channel_id_set(raw: Any) -> List[int]:
    """Parse env/list channel IDs into a sorted deduplicated list including -100 variants."""
    tokens: List[Any] = []
    if isinstance(raw, (list, tuple, set)):
        tokens = list(raw)
    elif isinstance(raw, str):
        txt = raw.strip()
        if txt.startswith("["):
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, list):
                    tokens = parsed
            except Exception:
                tokens = [t.strip() for t in txt.strip("[]").split(",") if t.strip()]
        else:
            tokens = [t.strip() for t in txt.split(",") if t.strip()]
    elif raw is not None:
        tokens = [raw]

    out: Set[int] = set()
    for tok in tokens:
        out.update(_expand_chat_id_variants(tok))
    return sorted(out)


def is_us30_channel(chat_id: Any, us30_channel_ids: Iterable[Any]) -> bool:
    """Return True iff chat_id matches any configured US30 channel ID (with -100 normalization)."""
    if chat_id is None:
        return False
    target_variants = _expand_chat_id_variants(chat_id)
    if not target_variants:
        return False
    configured: Set[int] = set()
    for cid in us30_channel_ids or ():
        configured.update(_expand_chat_id_variants(cid))
    return bool(target_variants & configured)


def _parse_float_token(raw: str) -> Optional[float]:
    try:
        return float(raw.replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _is_valid_pending_order(direction: str, entry: float, sl: Optional[float], tp: Optional[float]) -> bool:
    if entry <= 0.0:
        return False
    if direction == "SELL":
        if sl is not None and sl <= entry:
            return False
        if tp is not None and tp >= entry:
            return False
        return True
    if direction == "BUY":
        if sl is not None and sl >= entry:
            return False
        if tp is not None and tp <= entry:
            return False
        return True
    return False


def _extract_order_header(line: str) -> Optional[Tuple[str, str]]:
    """Extract (direction, kind) from standalone or announcement header lines."""
    if _DELETE_STOP_BOTH_RE.search(line) or _DELETE_SELL_STOP_RE.search(line) or _DELETE_BUY_STOP_RE.search(line):
        return None
    matches = list(_ORDER_TOKEN_RE.finditer(line))
    if not matches:
        return None
    candidates: List[Tuple[str, str]] = []
    for m in matches:
        trailing = line[m.end():]
        if len(matches) > 1 and _TRIGGERED_AFTER_RE.match(trailing):
            continue
        candidates.append((m.group(1).upper(), m.group(2).upper()))
    if not candidates:
        return None
    return candidates[-1]


def parse_us30_message(text: str, preferred_broker: str = "Cronos Markets") -> Dict[str, Any]:
    """Parse a message from the exclusive US30 OCO channel.

    Returns one of:
      - {"action": "PLACE_STOP_ORDERS", "instrument": "US30", "orders": [...]}
      - {"action": "DELETE_STOP", "directions": ["SELL"] | ["BUY"] | ["SELL", "BUY"]}
      - {"action": "CLOSE_ALL"}
      - {"action": "IGNORE", "reason": str}
    """
    raw = str(text or "").strip()
    if not raw:
        return {"action": "IGNORE", "reason": "empty"}

    lines = raw.splitlines()
    for line in lines:
        m_inst = _INSTRUMENT_LINE_RE.match(line)
        if m_inst:
            inst_val = m_inst.group(1).strip()
            if inst_val and not _US30_INSTRUMENT_RE.search(inst_val):
                return {"action": "IGNORE", "reason": f"non_us30_instrument:{inst_val}"}

    # 1. Try parsing BUY/SELL STOP or LIMIT order blocks first
    blocks: List[Dict[str, Any]] = []
    current_broker: Optional[str] = None
    current_block: Optional[Dict[str, Any]] = None

    def _flush_block() -> None:
        nonlocal current_block
        if current_block and current_block.get("entry") is not None:
            blocks.append(current_block)
        current_block = None

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        m_broker = _BROKER_HEADER_RE.match(stripped)
        if m_broker:
            _flush_block()
            current_broker = m_broker.group(1).strip()
            continue
        hdr = _extract_order_header(stripped)
        if hdr is not None:
            _flush_block()
            direction, kind = hdr
            current_block = {
                "direction": direction,
                "order_kind": kind,
                "order_type": f"{direction}_{kind}",
                "entry": None,
                "sl": None,
                "tp": None,
                "broker": current_broker or "",
            }
            continue
        if current_block is not None:
            m_field = _FIELD_VALUE_RE.match(stripped)
            if m_field:
                key = m_field.group(1).upper()
                val = _parse_float_token(m_field.group(2))
                if val is not None:
                    if key == "ENTRY":
                        current_block["entry"] = val
                    elif key == "SL":
                        current_block["sl"] = val
                    elif key == "TP":
                        current_block["tp"] = val

    _flush_block()

    if blocks:
        pref_norm = (preferred_broker or "").strip().lower()
        selected: Dict[str, Dict[str, Any]] = {}
        for direction in ("SELL", "BUY"):
            valid_for_dir = [
                b for b in blocks
                if b["direction"] == direction and _is_valid_pending_order(direction, b["entry"], b["sl"], b["tp"])
            ]
            if not valid_for_dir:
                continue
            chosen = None
            if pref_norm:
                for b in valid_for_dir:
                    if pref_norm in b["broker"].lower():
                        chosen = b
                        break
            if chosen is None:
                chosen = valid_for_dir[0]
            selected[direction] = {
                "direction": chosen["direction"],
                "order_kind": chosen["order_kind"],
                "order_type": chosen["order_type"],
                "entry": float(chosen["entry"]),
                "sl": float(chosen["sl"]) if chosen["sl"] is not None else None,
                "tp": float(chosen["tp"]) if chosen["tp"] is not None else None,
            }
        if selected:
            orders = [selected[d] for d in ("SELL", "BUY") if d in selected]
            return {"action": "PLACE_STOP_ORDERS", "instrument": "US30", "orders": orders}
        return {"action": "IGNORE", "reason": "invalid_stop_levels"}

    # 2. Specific pending order deletion ("delete sell stop", "delete buy limit", etc.)
    del_sell = bool(_DELETE_SELL_STOP_RE.search(raw))
    del_buy = bool(_DELETE_BUY_STOP_RE.search(raw))
    del_both = bool(_DELETE_STOP_BOTH_RE.search(raw))
    if del_both or (del_sell and del_buy):
        return {"action": "DELETE_STOP", "directions": ["SELL", "BUY"]}
    if del_sell:
        return {"action": "DELETE_STOP", "directions": ["SELL"]}
    if del_buy:
        return {"action": "DELETE_STOP", "directions": ["BUY"]}

    # 3. Manual full close ("close manually", "colse manually for for today", etc.)
    if _CLOSE_ALL_RE.search(raw):
        return {"action": "CLOSE_ALL"}

    return {"action": "IGNORE", "reason": "no_us30_action"}


class US30ChannelState:
    """Atomic JSON persistence for US30 OCO pending orders & open positions."""

    def __init__(self, state_path: str | Path) -> None:
        self.path = Path(state_path)
        self.data: Dict[str, Any] = self._default_data()
        self.load()

    @staticmethod
    def _default_data() -> Dict[str, Any]:
        return {
            "pending_orders": {},   # {"SELL": {...}, "BUY": {...}}
            "open_positions": {},   # {"12345": {"ticket": 12345, "direction": "SELL", "entry": ...}}
            "processed_msg_ids": [],
        }

    def load(self) -> None:
        if not self.path.exists():
            self.data = self._default_data()
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data = {
                    "pending_orders": dict(loaded.get("pending_orders") or {}),
                    "open_positions": dict(loaded.get("open_positions") or {}),
                    "processed_msg_ids": list(loaded.get("processed_msg_ids") or [])[-200:],
                }
            else:
                self.data = self._default_data()
        except Exception:
            self.data = self._default_data()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def has_processed_msg(self, msg_id: Optional[int]) -> bool:
        if msg_id is None:
            return False
        return int(msg_id) in self.data.get("processed_msg_ids", [])

    def mark_processed_msg(self, msg_id: Optional[int]) -> None:
        if msg_id is None:
            return
        mid = int(msg_id)
        lst = list(self.data.get("processed_msg_ids") or [])
        if mid not in lst:
            lst.append(mid)
            self.data["processed_msg_ids"] = lst[-200:]


def _pos_direction(pos: Any) -> str:
    return "BUY" if int(getattr(pos, "type", 0) or 0) == _POS_TYPE_BUY else "SELL"


def _pending_direction(order: Any) -> Optional[str]:
    otype = int(getattr(order, "type", -1) or -1)
    if otype in (_ORDER_TYPE_BUY_LIMIT, _ORDER_TYPE_BUY_STOP):
        return "BUY"
    if otype in (_ORDER_TYPE_SELL_LIMIT, _ORDER_TYPE_SELL_STOP):
        return "SELL"
    return None


def _pending_order_type_name(order: Any) -> Optional[str]:
    otype = int(getattr(order, "type", -1) or -1)
    return {
        _ORDER_TYPE_BUY_LIMIT: "BUY_LIMIT",
        _ORDER_TYPE_SELL_LIMIT: "SELL_LIMIT",
        _ORDER_TYPE_BUY_STOP: "BUY_STOP",
        _ORDER_TYPE_SELL_STOP: "SELL_STOP",
    }.get(otype)


def _approx_eq(a: Any, b: Any, tol: float = 1e-4) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def execute_us30_action(
    action_obj: Dict[str, Any],
    executor: Any,
    state: US30ChannelState,
    *,
    symbol: str,
    lot: float,
    msg_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Execute a parsed US30 action on MT5 and update US30ChannelState."""
    action = str((action_obj or {}).get("action") or "IGNORE").upper()
    resolved_sym = executor.resolve_symbol(symbol) if hasattr(executor, "resolve_symbol") else symbol
    result: Dict[str, Any] = {
        "action": action,
        "symbol": resolved_sym,
        "placed": [],
        "skipped": [],
        "failed": [],
        "cancelled": [],
        "closed": [],
    }

    if action == "IGNORE":
        return result

    live_pending = list(executor.get_bot_pending_orders(resolved_sym) or [])
    live_pending_by_ticket: Dict[int, Any] = {
        int(getattr(o, "ticket", 0) or 0): o for o in live_pending if getattr(o, "ticket", None)
    }

    if action == "PLACE_STOP_ORDERS":
        pending_map = state.data.setdefault("pending_orders", {})
        for order_spec in action_obj.get("orders") or []:
            direction = str(order_spec["direction"]).upper()
            order_type = str(order_spec.get("order_type") or f"{direction}_STOP").upper()
            order_kind = "LIMIT" if order_type.endswith("_LIMIT") else "STOP"
            entry = float(order_spec["entry"])
            sl = order_spec.get("sl")
            tp = order_spec.get("tp")

            # Check before cancelling: a replacement would be refused.
            blocked = entry_gate.block_reason()
            if blocked:
                result["failed"].append({"direction": direction, "error": f"New order not sent: {blocked}"})
                continue

            # Check existing live pending orders of the same direction
            same_dir_live = [
                o for o in live_pending if _pending_direction(o) == direction
            ]
            already_matching = False
            for o in same_dir_live:
                ot = int(getattr(o, "ticket", 0) or 0)
                opx = float(getattr(o, "price_open", 0.0) or 0.0)
                osl = float(getattr(o, "sl", 0.0) or 0.0) or None
                otp = float(getattr(o, "tp", 0.0) or 0.0) or None
                same_kind = (_pending_order_type_name(o) or order_type) == order_type
                if same_kind and _approx_eq(opx, entry) and _approx_eq(osl, sl) and _approx_eq(otp, tp):
                    already_matching = True
                    pending_map[direction] = {
                        "ticket": ot,
                        "direction": direction,
                        "order_type": order_type,
                        "entry": entry,
                        "sl": sl,
                        "tp": tp,
                        "msg_id": msg_id,
                    }
                    result["skipped"].append({
                        "direction": direction,
                        "order_type": order_type,
                        "ticket": ot,
                        "reason": "already_live",
                    })
                else:
                    if executor.cancel_pending_order(ot):
                        result["cancelled"].append({"direction": direction, "ticket": ot, "reason": "replaced"})
                        live_pending_by_ticket.pop(ot, None)

            if already_matching:
                continue

            tracked = pending_map.get(direction)
            if tracked and tracked.get("ticket"):
                tr_t = int(tracked["ticket"])
                if tr_t in live_pending_by_ticket:
                    if executor.cancel_pending_order(tr_t):
                        result["cancelled"].append({"direction": direction, "ticket": tr_t, "reason": "replaced"})
                pending_map.pop(direction, None)

            if order_kind == "LIMIT":
                ticket = executor.place_limit_order(
                    symbol=resolved_sym,
                    direction=direction,
                    price=entry,
                    lot=float(lot),
                    sl=sl,
                    tp=tp,
                    comment=f"US30 {direction} LIMIT",
                    allow_duplicate_price=True,
                )
            else:
                ticket = executor.place_stop_order(
                    symbol=resolved_sym,
                    direction=direction,
                    price=entry,
                    lot=float(lot),
                    sl=sl,
                    tp=tp,
                    comment=f"US30 {direction} STOP",
                    allow_duplicate_price=True,
                )
            if ticket:
                pending_map[direction] = {
                    "ticket": int(ticket),
                    "direction": direction,
                    "order_type": order_type,
                    "entry": entry,
                    "sl": sl,
                    "tp": tp,
                    "msg_id": msg_id,
                }
                result["placed"].append({
                    "direction": direction,
                    "order_type": order_type,
                    "ticket": int(ticket),
                    "entry": entry,
                    "sl": sl,
                    "tp": tp,
                    "lot": float(lot),
                })
            else:
                result["failed"].append({
                    "direction": direction,
                    "order_type": order_type,
                    "entry": entry,
                    "error": getattr(executor, "last_error", None) or f"place_{order_kind.lower()}_order failed",
                })

        state.mark_processed_msg(msg_id)
        state.save()
        return result

    if action == "DELETE_STOP":
        pending_map = state.data.setdefault("pending_orders", {})
        directions = [str(d).upper() for d in (action_obj.get("directions") or [])]
        for direction in directions:
            tickets_to_cancel: Set[int] = set()
            tracked = pending_map.get(direction)
            if tracked and tracked.get("ticket"):
                tr_t = int(tracked["ticket"])
                if tr_t in live_pending_by_ticket or not live_pending:
                    tickets_to_cancel.add(tr_t)
            for o in live_pending:
                if _pending_direction(o) == direction:
                    tickets_to_cancel.add(int(getattr(o, "ticket", 0) or 0))
            for ot in sorted(t for t in tickets_to_cancel if t > 0):
                if ot in live_pending_by_ticket and executor.cancel_pending_order(ot):
                    result["cancelled"].append({"direction": direction, "ticket": ot, "reason": "delete_command"})
            pending_map.pop(direction, None)

        state.mark_processed_msg(msg_id)
        state.save()
        return result

    if action == "CLOSE_ALL":
        live_positions = list(executor.get_bot_positions(resolved_sym) or [])
        pos_tickets: Set[int] = {
            int(getattr(p, "ticket", 0) or 0) for p in live_positions if getattr(p, "ticket", None)
        }
        for pt in sorted(t for t in pos_tickets if t > 0):
            if executor.close_market_position(pt):
                result["closed"].append(pt)
            else:
                result["failed"].append({
                    "ticket": pt,
                    "error": getattr(executor, "last_error", None) or "close_market_position failed",
                })

        for ot, o in sorted(live_pending_by_ticket.items()):
            o_dir = _pending_direction(o) or "PENDING"
            if executor.cancel_pending_order(ot):
                result["cancelled"].append({"direction": o_dir, "ticket": ot, "reason": "close_all"})

        live_after_pos = {
            str(int(getattr(p, "ticket", 0) or 0))
            for p in (executor.get_bot_positions(resolved_sym) or [])
            if getattr(p, "ticket", None)
        }
        open_map = state.data.setdefault("open_positions", {})
        for k in list(open_map.keys()):
            if k not in live_after_pos:
                open_map.pop(k, None)
        state.data["pending_orders"] = {}
        state.mark_processed_msg(msg_id)
        state.save()
        return result

    return result


def reconcile_us30_oco(
    executor: Any,
    state: US30ChannelState,
    *,
    symbol: str,
) -> Dict[str, Any]:
    """Reconcile US30 pending orders and open positions for OCO opposite-order cancel.

    When a tracked SELL pending order fills into an open SELL position, all pending BUY
    orders on `symbol` are cancelled immediately (and vice versa).
    """
    resolved_sym = executor.resolve_symbol(symbol) if hasattr(executor, "resolve_symbol") else symbol
    pending_map = state.data.setdefault("pending_orders", {})
    open_map = state.data.setdefault("open_positions", {})

    if not pending_map and not open_map:
        return {"filled": [], "oco_cancelled": [], "closed": []}

    live_positions = list(executor.get_bot_positions(resolved_sym) or [])
    live_pending = list(executor.get_bot_pending_orders(resolved_sym) or [])
    live_pos_by_ticket: Dict[int, Any] = {
        int(getattr(p, "ticket", 0) or 0): p for p in live_positions if getattr(p, "ticket", None)
    }
    live_pend_by_ticket: Dict[int, Any] = {
        int(getattr(o, "ticket", 0) or 0): o for o in live_pending if getattr(o, "ticket", None)
    }

    mutated = False
    events: Dict[str, Any] = {"filled": [], "oco_cancelled": [], "closed": []}
    newly_filled_dirs: List[str] = []

    # 1. Remove positions that have closed on broker
    for t_str in list(open_map.keys()):
        if int(t_str) not in live_pos_by_ticket:
            open_map.pop(t_str, None)
            events["closed"].append(int(t_str))
            mutated = True

    # 2. Check tracked pending orders for fills (same ticket moved to positions, or missing pending + new position)
    for direction in ("SELL", "BUY"):
        tracked = pending_map.get(direction)
        if not tracked:
            continue
        tr_ticket = int(tracked.get("ticket") or 0)
        if tr_ticket in live_pend_by_ticket:
            continue

        matched_pos = None
        if tr_ticket in live_pos_by_ticket and _pos_direction(live_pos_by_ticket[tr_ticket]) == direction:
            matched_pos = live_pos_by_ticket[tr_ticket]
        else:
            for pt, p in live_pos_by_ticket.items():
                if str(pt) not in open_map and _pos_direction(p) == direction:
                    matched_pos = p
                    break

        if matched_pos is not None:
            pos_t = int(getattr(matched_pos, "ticket", 0) or 0)
            open_map[str(pos_t)] = {
                "ticket": pos_t,
                "direction": direction,
                "entry": float(getattr(matched_pos, "price_open", tracked.get("entry") or 0.0) or 0.0),
            }
            pending_map.pop(direction, None)
            newly_filled_dirs.append(direction)
            events["filled"].append({"direction": direction, "ticket": pos_t})
            mutated = True
        else:
            pending_map.pop(direction, None)
            mutated = True

    # 3. Record any untracked live positions so future detection knows they're already seen
    for pt, p in live_pos_by_ticket.items():
        if str(pt) not in open_map:
            p_dir = _pos_direction(p)
            open_map[str(pt)] = {
                "ticket": pt,
                "direction": p_dir,
                "entry": float(getattr(p, "price_open", 0.0) or 0.0),
            }
            mutated = True

    # 4. OCO: for each direction that just filled, cancel opposite pending orders!
    for filled_dir in newly_filled_dirs:
        opp_dir = "BUY" if filled_dir == "SELL" else "SELL"
        tickets_to_cancel: Set[int] = set()
        opp_tracked = pending_map.get(opp_dir)
        if opp_tracked and opp_tracked.get("ticket"):
            tickets_to_cancel.add(int(opp_tracked["ticket"]))
        for ot, o in live_pend_by_ticket.items():
            if _pending_direction(o) == opp_dir:
                tickets_to_cancel.add(ot)

        for ot in sorted(t for t in tickets_to_cancel if t > 0):
            if ot in live_pend_by_ticket and executor.cancel_pending_order(ot):
                live_pend_by_ticket.pop(ot, None)
                events["oco_cancelled"].append({"direction": opp_dir, "ticket": ot, "filled_direction": filled_dir})
                mutated = True
        if opp_dir in pending_map:
            pending_map.pop(opp_dir, None)
            mutated = True

    if mutated:
        state.save()
    return events


def is_pending_price_valid_for_tick(
    order_type: str, entry: float, bid: float, ask: float
) -> bool:
    """Return True if a pending STOP/LIMIT entry price has not yet crossed live bid/ask."""
    ot = str(order_type or "").upper()
    if entry <= 0.0:
        return False
    if ot == "SELL_STOP":
        return bid > 0.0 and entry < bid
    if ot == "BUY_STOP":
        return ask > 0.0 and entry > ask
    if ot == "BUY_LIMIT":
        return ask > 0.0 and entry < ask
    if ot == "SELL_LIMIT":
        return bid > 0.0 and entry > bid
    return False


def compute_us30_pending_from_history(
    messages: Sequence[Tuple[int, str]],
    *,
    preferred_broker: str = "Cronos Markets",
    bid: float = 0.0,
    ask: float = 0.0,
) -> Dict[str, Any]:
    """Replay today's US30 channel messages chronologically to reconstruct active pending orders."""
    ordered = sorted(
        [(int(mid), str(txt or "")) for mid, txt in messages if mid is not None],
        key=lambda item: item[0],
    )
    desired: Dict[str, Dict[str, Any]] = {}
    last_msg_id: Optional[int] = None

    for mid, text in ordered:
        last_msg_id = mid
        act = parse_us30_message(text, preferred_broker=preferred_broker)
        action = act.get("action")
        if action == "PLACE_STOP_ORDERS":
            for order in act.get("orders") or []:
                d = str(order["direction"]).upper()
                desired[d] = {**order, "msg_id": mid}
        elif action == "DELETE_STOP":
            for d in act.get("directions") or []:
                desired.pop(str(d).upper(), None)
        elif action == "CLOSE_ALL":
            desired.clear()

    valid_orders: List[Dict[str, Any]] = []
    skipped_crossed: List[Dict[str, Any]] = []
    has_tick = bid > 0.0 and ask > 0.0

    for d in ("SELL", "BUY"):
        if d not in desired:
            continue
        spec = desired[d]
        if not has_tick or is_pending_price_valid_for_tick(
            str(spec.get("order_type") or f"{d}_STOP"),
            float(spec["entry"]),
            float(bid),
            float(ask),
        ):
            valid_orders.append(spec)
        else:
            skipped_crossed.append(spec)

    return {
        "orders": valid_orders,
        "skipped_crossed": skipped_crossed,
        "last_msg_id": last_msg_id,
    }


def compute_us30_auto_lot(
    capital: float,
    *,
    vol_min: float = 0.1,
    vol_step: float = 0.1,
    vol_max: float = 500.0,
) -> float:
    """Scale US30/DJ30.r lot size linearly from account balance using the Gold Risk Guide ladder.

    Gold ladder: £50->0.01, £100->0.02, £200->0.04, £500->0.09, £1000->0.19 (uncapped).
    Multiplied by (vol_min / 0.01) so DJ30.r (vol_min=0.1) scales 10x: £100->0.2, £200->0.4, etc.
    """
    from mt5_executor import calculate_risk_guide_thresholds

    v_min = max(0.01, float(vol_min or 0.1))
    v_step = max(0.001, float(vol_step or v_min))
    v_max = max(v_min, float(vol_max or 500.0))

    gold_high = float(calculate_risk_guide_thresholds(capital)["high_risk_lots"])
    unit_mult = max(1.0, v_min / 0.01)
    raw_lot = gold_high * unit_mult

    steps = math.floor((raw_lot + 1e-9) / v_step)
    quantized = max(v_min, min(v_max, steps * v_step))

    step_str = f"{v_step:.8f}".rstrip("0").rstrip(".")
    dec = len(step_str.split(".")[1]) if "." in step_str else 0
    return round(quantized, dec)


def resolve_us30_order_lot(
    executor: Any,
    symbol: str,
    *,
    fallback_lot: float = 0.1,
    auto_scale: bool = True,
) -> float:
    """Resolve US30 order lot size dynamically from live MT5 account balance (balance-only)."""
    if not auto_scale:
        return float(fallback_lot or 0.1)

    if getattr(executor, "dry_run", False) or not getattr(executor, "_connected", True):
        dry_cap = getattr(executor, "_dry_run_capital", None)
        capital = float(dry_cap) if dry_cap is not None else 200.0
    else:
        fin = executor.get_account_financials()
        capital = float(fin.get("balance", 0.0) or 0.0)  # broker credit is not counted
        if capital <= 0.0:
            return 0.0  # unknown balance: the order is then refused

    resolved_sym = executor.resolve_symbol(symbol) if hasattr(executor, "resolve_symbol") else symbol
    sym_info = executor.get_symbol_info(resolved_sym) if hasattr(executor, "get_symbol_info") else None
    v_min = float(getattr(sym_info, "volume_min", 0.1) or 0.1) if sym_info else 0.1
    v_step = float(getattr(sym_info, "volume_step", 0.1) or 0.1) if sym_info else 0.1
    v_max = float(getattr(sym_info, "volume_max", 500.0) or 500.0) if sym_info else 500.0

    return compute_us30_auto_lot(capital, vol_min=v_min, vol_step=v_step, vol_max=v_max)
