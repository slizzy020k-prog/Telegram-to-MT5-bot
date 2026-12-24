"""Per-provider figures from the ledger, the audit trail and, for US30, broker history. Read-only.

A trade belongs to a provider only when a saved chat ID, or the US30 order comment, says so.
Anything that cannot be measured is None, never zero.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

import entry_gate
from dashboard import analytics as an

LOW_SAMPLE = 20
US30_COMMENT = "US30 "


def us30_trades(deals: Sequence[Any], magic: int, chat_id: str, currency: str, dry_run: bool = False,
                login: str = "", offset: int = 0) -> List[an.Trade]:
    """Closed US30 positions, identified by the comment only the US30 channel handler writes."""
    positions: Dict[int, list] = {}
    for deal in deals or ():
        positions.setdefault(int(getattr(deal, "position_id", 0) or 0), []).append(deal)
    trades = []
    for position, group in positions.items():
        opens = [d for d in group if getattr(d, "entry", None) == 0]
        closes = [d for d in group if getattr(d, "entry", None) in (1, 2, 3)]
        if not position or not opens or not closes:
            continue
        first = opens[0]
        if not str(getattr(first, "comment", "")).startswith(US30_COMMENT) or getattr(first, "magic", None) != magic:
            continue
        opened_lots = sum(d.volume for d in opens)
        closed_lots = sum(d.volume for d in closes)
        if closed_lots + 1e-9 < opened_lots:
            continue  # still partly open
        pnl = sum(getattr(d, name, 0.0) for d in group for name in ("profit", "commission", "swap", "fee"))
        entry = sum(d.price * d.volume for d in opens) / opened_lots
        exit_price = sum(d.price * d.volume for d in closes) / closed_lots
        opened, closed = float(first.time) - offset, float(max(d.time for d in closes)) - offset  # server -> UTC
        trades.append(an.Trade(f"US30:{position}", closed, opened, str(first.symbol), str(chat_id), str(position),
                               "BUY" if first.type == 0 else "SELL", round(opened_lots, 4), round(pnl, 2), currency,
                               dry_run, account=login, tickets=(position,), entry=round(entry, 2), exit=round(exit_price, 2),
                               duration=int(closed - opened), reason="From broker history"))
    return sorted(trades, key=lambda t: t.closed)


@dataclass(frozen=True)
class Provider:
    chat_id: str
    metrics: an.Metrics
    trades: tuple
    received: Optional[int]
    executed: Optional[int]
    rejected: Optional[int]
    delay: Optional[float]      # seconds from message to the broker's first accepted order
    slippage: Optional[float]   # price units against us, one instrument only
    mfe: Optional[float]        # price units, one instrument only
    capture: Optional[float]    # realised move / best move
    first: Optional[float]
    last: Optional[float]

    @property
    def sample_warning(self) -> str:
        if self.metrics.trades == 0:
            return "No closed trades yet"
        if self.metrics.trades < LOW_SAMPLE:
            return f"Only {self.metrics.trades} trades: too few to compare meaningfully"
        return ""

    @property
    def per_week(self) -> Optional[float]:
        if not self.received or self.first is None or self.last is None:
            return None
        return self.received / max(1.0, (self.last - self.first) / (7 * 86400))


def _mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def provider(chat_id: str, trades: Sequence[an.Trade], events: Sequence[dict], records: Dict[str, Any],
             since: Optional[float] = None) -> Provider:
    chat = entry_gate.chat_key(chat_id)
    mine = tuple(t for t in trades if entry_gate.chat_key(t.chat_id) == chat and (since is None or t.closed >= since))
    received: Dict[str, float] = {}
    rejected: set = set()
    tickets: Dict[int, str] = {}
    executed: set = set()
    for e in events:
        if e.get("kind") not in ("signal_received", "signal_rejected") or e.get("chat") is None:
            continue
        if entry_gate.chat_key(e["chat"]) != chat or (since is not None and e["at"] < since):
            continue
        received.setdefault(str(e.get("signal")), e["at"])
        if e["kind"] == "signal_rejected":
            rejected.add(str(e.get("signal")))
    for key, record in (records or {}).items():
        if str(key).startswith("_") or not isinstance(record, dict) or \
                entry_gate.chat_key(record.get("chat_id")) != chat:
            continue
        signal = str(record.get("message_id", str(key).rsplit(":", 1)[-1]))
        held = [t for t in list(record.get("market_tickets") or []) + list(record.get("pending_tickets") or [])
                + [x.get("ticket") for x in (record.get("layers") or {}).values() if isinstance(x, dict)] if t]
        for ticket in held:
            tickets[int(ticket)] = signal
        if held:
            executed.add(signal)
    for trade in mine:
        executed.add(trade.signal)
        for ticket in trade.tickets:
            tickets[ticket] = trade.signal

    requests: Dict[int, dict] = {}
    delays: Dict[str, float] = {}
    slips: Dict[str, List[float]] = {}
    for e in events:
        ticket, data = e.get("ticket"), e.get("data") or {}
        if e.get("kind") == "order_request" and e.get("reason") in ("open", "place_pending"):
            requests[ticket or 0] = e
        elif e.get("kind") == "broker_response" and data.get("retcode") in (10008, 10009):
            order = data.get("order") or ticket
            signal = tickets.get(order)
            if signal is None:
                continue
            if signal in received and e["at"] >= received[signal]:
                delays.setdefault(signal, e["at"] - received[signal])
            request = requests.pop(0, None)
            if request and request["reason"] == "open":
                wanted, got = (request.get("data") or {}).get("price"), data.get("price")
                if wanted and got:
                    against = 1 if (request.get("data") or {}).get("type") == 0 else -1
                    slips.setdefault(str(e.get("symbol")), []).append(against * (got - wanted))

    one_symbol = len({t.symbol for t in mine}) == 1
    captures = [min(1.0, max(0.0, (t.exit - t.entry) * (1 if t.side == "BUY" else -1)) / t.mfe)
                for t in mine if t.mfe and t.entry and t.exit]
    stamps = [t.closed for t in mine] + list(received.values())
    known = bool(events or records or mine)
    return Provider(
        str(chat_id), an.metrics(mine), mine,
        len(set(received) | executed | rejected) if known else None,
        len(executed) if known else None,
        len(rejected - executed) if events else None,
        _mean(list(delays.values())),
        _mean(next(iter(slips.values()))) if len(slips) == 1 else None,
        _mean([t.mfe for t in mine if t.mfe]) if one_symbol else None,
        _mean(captures), min(stamps) if stamps else None, max(stamps) if stamps else None)


def figures(p: Provider) -> List[tuple]:
    """(label, text) pairs used by both the detail and the comparison views."""
    m = p.metrics
    number = lambda v, fmt="{:.2f}": "—" if v is None else fmt.format(v)
    money = lambda v: "—" if v is None else f"{v:+,.2f}"
    count = lambda v: "—" if v is None else str(v)
    return [("Signals received", count(p.received)), ("Executed", count(p.executed)),
            ("Rejected", count(p.rejected)), ("Signals per week", number(p.per_week, "{:.1f}")),
            ("Closed trades", str(m.trades)), ("Winning", str(m.wins)), ("Losing", str(m.losses)),
            ("Win rate", number(m.win_rate, "{:.0%}")), ("Net result", money(m.net)),
            ("Profit factor", number(m.profit_factor)),
            ("Max drawdown", "—" if m.max_drawdown is None else f"{m.max_drawdown:,.2f}"),
            ("Largest loss", money(m.largest_loss)),
            ("Avg duration", "—" if m.average_duration is None else f"{m.average_duration / 60:.0f} min"),
            ("Avg execution delay", number(p.delay, "{:.1f} s")), ("Avg slippage", number(p.slippage, "{:+.3f}")),
            ("Avg MFE (price)", number(p.mfe)), ("Avg MAE", "Not recorded"),
            ("Profit captured", number(p.capture, "{:.0%}")),
            ("Date range", "—" if p.first is None else
             f"{an.local_day(p.first):%d %b} – {an.local_day(p.last):%d %b %Y}")]
