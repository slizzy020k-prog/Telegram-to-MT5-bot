"""Trading Central FX | Elite VIP: its message format and the rules that apply only to it.

Entries are limit orders. A single price is one order; only a stated price range uses layers. The
balance-based lot cap always applies. Orders still go through the normal engine, so breakeven, ATR
trailing and TP lifting are the same as for any other trade. No broker access here.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

import config
import entry_gate

log = logging.getLogger("copier.tcfx")

NAME = "Trading Central FX | Elite VIP"
CHANNEL_ID = -1002439412709  # published as -2439412709; Telegram reports supergroups with the -100 prefix
STATUS_FILE = "tcfx_status.json"

# Volume multiplier for the message being handled (1.0 unless it asks for a low lot size).
lot_multiplier: contextvars.ContextVar = contextvars.ContextVar("tcfx_lot_multiplier", default=1.0)

_NUM = r"\d+(?:\.\d+)?"
_ALT = rf"(?:\s*\(\s*({_NUM})\s*\))?"
_SYMBOL = r"(XAU\s*/?\s*USD(?:\.\w+)?|GOLD|BTC\s*/?\s*USD(?:\.\w+)?|BITCOIN)"
_RANGE = rf"({_NUM})\s*(?:-|TO)\s*({_NUM})"
_HEADERS = (
    re.compile(rf"\b(BUY|SELL)\s+LIMIT\s+{_SYMBOL}(?![A-Z])"),
    re.compile(rf"{_SYMBOL}\s+(BUY|SELL)\s+LIMIT\b"),
)
_ZONES = (re.compile(rf"@\s*{_RANGE}"), re.compile(rf"\bENTRY(?:\s+(?:ZONE|RANGE|PRICE))?\s*[:@]?\s*{_RANGE}"))
_ENTRY = re.compile(rf"(?:@|\bENTRY(?:\s+PRICE)?\s*[:@]?)\s*({_NUM}){_ALT}")
_TP = re.compile(rf"\bTP\s*(?:#\s*(\d)|(\d)(?=\s*[:@=]|\s+\d))?\s*[:@=]?\s*({_NUM})")
_SL = re.compile(rf"\bSL\s*[:@=]?\s*({_NUM}){_ALT}")
_LOW_LOT = re.compile(r"\bLOW\s*LOT\s*(?:SIZE)?\b")


def is_channel(chat_id: Any) -> bool:
    ids = getattr(config, "TCFX_CHANNEL_IDS", ())
    return chat_id is not None and entry_gate.chat_key(chat_id) in {entry_gate.chat_key(c) for c in ids}


def active() -> bool:
    """True while the engine is handling a message from this channel (worker threads inherit it)."""
    return is_channel(entry_gate.source_chat())


def is_provider(name: str) -> bool:
    """Strategy Lab signal files name their provider: this channel's name or ID."""
    text = str(name or "").strip()
    return "TRADING CENTRAL" in text.upper() or (bool(text) and is_channel(text))


def use_low_lot(text: str) -> None:
    """Apply the configured low-lot reduction, if any, for a message being acted on."""
    multiplier = getattr(config, "TCFX_LOW_LOT_MULTIPLIER", None)
    lot_multiplier.set(float(multiplier) if multiplier and _LOW_LOT.search(_normalise(text)) else 1.0)


def _normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").upper()
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    return re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)


def read_signal(text: str) -> Optional[Dict[str, Any]]:
    """The fields of an entry message. None when the message is not an entry at all.

    A message that is an entry but cannot be traded safely comes back with `error` set.
    """
    body = _normalise(text)
    header = _HEADERS[0].search(body)
    if header:
        side, symbol = header.group(1), header.group(2)
    else:
        header = _HEADERS[1].search(body)
        if not header:
            return None
        symbol, side = header.group(1), header.group(2)
    symbol = "BTCUSD" if symbol.startswith(("BTC", "BITCOIN")) else "XAUUSD"
    signal: Dict[str, Any] = {"symbol": symbol, "side": side, "low_lot": bool(_LOW_LOT.search(body)), "error": ""}

    zone = next((m for m in (p.search(body) for p in _ZONES) if m), None)
    if zone:
        low, high = sorted((float(zone.group(1)), float(zone.group(2))))
        signal.update(zone=(low, high), entry=None, alt_entry=None)
    else:
        entry = _ENTRY.search(body)
        if not entry:
            signal["error"] = "no entry price"
            return signal
        signal.update(zone=None, entry=float(entry.group(1)),
                      alt_entry=float(entry.group(2)) if entry.group(2) else None)
    targets: Dict[int, float] = {}
    for position, match in enumerate(_TP.finditer(body), start=1):
        targets[int(match.group(1) or match.group(2) or position)] = float(match.group(3))
    signal["targets"] = [targets[k] for k in sorted(targets)][:5]
    stop = _SL.search(body)
    signal["sl"] = float(stop.group(1)) if stop else None
    signal["alt_sl"] = float(stop.group(2)) if stop and stop.group(2) else None

    wanted = str(getattr(config, "TCFX_PRICE_SELECTION", "PRIMARY")).upper()
    # Entry and stop always come from the same set: the alternative is used only when both exist.
    use_alt = (wanted == "ALTERNATIVE" and signal["alt_sl"] is not None
               and (signal["zone"] is not None or signal["alt_entry"] is not None))
    signal["used"] = "ALTERNATIVE" if use_alt else "PRIMARY"
    signal["use_entry"] = signal["alt_entry"] if use_alt else signal["entry"]
    signal["use_sl"] = signal["alt_sl"] if use_alt else signal["sl"]

    if signal["use_sl"] is None:
        signal["error"] = "no stop loss"
    elif not signal["targets"]:
        signal["error"] = "no take-profit"
    else:
        sign = 1.0 if side == "BUY" else -1.0
        prices = signal["zone"] or (signal["use_entry"],)
        if any(sign * (p - signal["use_sl"]) <= 0 for p in prices):
            signal["error"] = "stop loss is on the wrong side of the entry"
        elif any(sign * (t - p) <= 0 for t in signal["targets"] for p in prices):
            signal["error"] = "a take-profit is on the wrong side of the entry"
    return signal


def parse(text: str, remember: bool = True, **options: Any) -> Any:
    """This channel's replacement for `parser.parse_message`.

    Entry messages are rebuilt in the parser's plain form; anything else keeps its usual meaning,
    except that it can never open a trade. `remember=False` leaves the dashboard status untouched.
    """
    import parser

    note = record if remember else (lambda **_: None)

    lot_multiplier.set(1.0)
    signal = read_signal(text)
    if signal is None:
        parsed = parser.parse_message(text, **options)
        if parsed is not None and (parsed.event_type == "NEW_SIGNAL" or parsed.is_entry):
            return None
        return parsed
    if signal["error"]:
        log.warning(f"[{NAME}] Signal not used: {signal['error']}.")
        note(parsed=_summary(signal), decision="Rejected", reason=signal["error"])
        return None

    side, symbol, targets = signal["side"], signal["symbol"], signal["targets"]
    reference = signal["use_entry"] if signal["zone"] is None else sum(signal["zone"]) / 2
    # The range is set below: the parser's own range reading is sized for gold and rejects wide BTC ranges.
    price = signal["use_entry"] if signal["zone"] is None else signal["zone"][1 if side == "BUY" else 0]
    lines = [f"{side} LIMIT {symbol} @ {price:.10g}"]
    lines += [f"TP{i} {t:.10g}" for i, t in enumerate(targets, start=1)]
    lines.append(f"SL {signal['use_sl']:.10g}")
    plain = {**options, "live_price": None, "validate_sanity": False, "log_output": False}
    parsed = parser.parse_message("\n".join(lines), **plain)
    if parsed is None:
        note(parsed=_summary(signal), decision="Rejected", reason="the parser could not read the prices")
        return None
    parsed = parser.finalize_signal_sanity(parsed, live_price=reference, log_output=False)

    # The provider's own levels, checked above against the entry; never replaced or added to.
    levels = {f"TP{i}": t for i, t in enumerate(targets, start=1)}
    offset = float(config.TP_FRONT_RUN_OFFSET) * (10.0 if symbol == "BTCUSD" else 0.10) / 0.10
    first = round(targets[0] - offset if side == "BUY" else targets[0] + offset, 2)
    parsed.update(sl=signal["use_sl"], sl_valid=True, tp_levels=levels, final_tp=first,
                  order_intent="LIMIT", is_limit_order=True, is_stop_order=False)
    for i in range(1, 6):
        parsed[f"raw_tp{i}"] = levels.get(f"TP{i}")
    parsed["tcfx"] = signal
    if signal["zone"]:
        low, high = signal["zone"]
        parsed.update(is_zone=True, single_price=None,
                      entry_tiers={"top": high, "mid": round((low + high) / 2, 2), "bottom": low},
                      zone_tiers=parser.compute_zone_4tiers(high, low, side))
    else:
        parsed.update(is_zone=False, single_price=signal["use_entry"], entry_tiers=None, zone_tiers=None)

    if signal["low_lot"]:
        use_low_lot(text)
        if not getattr(config, "TCFX_LOW_LOT_MULTIPLIER", None):
            log.info(f"[{NAME}] Low lot size requested; automatic lot sizing and the lot cap decide the size.")
    note(parsed=_summary(signal), low_lot=signal["low_lot"], decision="Parsed", reason="")
    return parsed


def _summary(signal: Dict[str, Any]) -> str:
    def both(main: Any, alt: Any) -> str:
        return f"{main:.10g}" + (f" (alt {alt:.10g})" if alt is not None else "")

    text = f"{signal['side']} LIMIT {signal['symbol']}"
    if signal.get("zone"):
        text += " {:.10g}-{:.10g}".format(*signal["zone"])
    elif signal.get("entry") is not None:
        text += " @ " + both(signal["entry"], signal.get("alt_entry"))
    if signal.get("sl") is not None:
        text += " | SL " + both(signal["sl"], signal.get("alt_sl"))
    if signal.get("targets"):
        text += " | TP " + ", ".join(f"{t:.10g}" for t in signal["targets"])
    return text + f" | using {signal.get('used', 'PRIMARY')} prices"


def status_path(folder: Optional[Path] = None) -> Path:
    return Path(folder or config.BASE_DIR) / STATUS_FILE


def read_status(folder: Optional[Path] = None) -> Dict[str, Any]:
    try:
        data = json.loads(status_path(folder).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record(**fields: Any) -> None:
    """What the engine last did with this channel, for the dashboard. Failure is never fatal."""
    try:
        data = read_status()
        if "parsed" in fields:  # a new message: drop the figures of the one before
            data = {}
        data.update(fields, at=time.time())
        target = status_path()
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, target)
    except (OSError, TypeError, ValueError):
        pass
