"""Performance figures from the copier's trade ledger. Read-only; None means unavailable, never zero.

A "trade" is one closed signal (one ledger record, however many layers or partial closes it had), so
nothing is counted twice. P/L is the ledger's realised figure from the broker's closing deals. It
never includes deposits, withdrawals or credit, because those are not trades.
"""

from __future__ import annotations

import csv
import json
import random
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from dashboard.sessions import SESSIONS, sessions_open

EPSILON = 0.005
RANGES = ("Today", "Yesterday", "Last 7 days", "Last 30 days", "This month", "Last month", "Year to date",
          "All time", "Custom")


@dataclass(frozen=True)
class Trade:
    key: str
    closed: float
    opened: Optional[float]
    symbol: str
    chat_id: str
    signal: str
    side: str
    lots: float
    pnl: float
    currency: str
    dry_run: bool
    account: str = ""
    tickets: Tuple[int, ...] = ()
    entry: Optional[float] = None
    exit: Optional[float] = None
    initial_sl: Optional[float] = None
    final_sl: Optional[float] = None
    tp: Optional[float] = None
    duration: Optional[int] = None
    reason: str = ""
    layers: Tuple[Dict[str, Any], ...] = ()
    mfe: Optional[float] = None
    r: Optional[float] = None

    @property
    def outcome(self) -> str:
        return "Win" if self.pnl > EPSILON else "Loss" if self.pnl < -EPSILON else "Breakeven"


def _time(value: Any) -> Optional[float]:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value)


def _weighted(layers: Sequence[dict], key: str) -> Optional[float]:
    pairs = [(_number(x.get(key)), _number(x.get("lot")) or 0.0) for x in layers]
    pairs = [(v, w) for v, w in pairs if v]
    total = sum(w for _, w in pairs)
    return round(sum(v * w for v, w in pairs) / total, 5) if total else None


def _realised_r(row: dict, pnl: float, lots: float) -> Optional[float]:
    """Net result divided by the initial risk. Only for gold, where the contract size (100 oz) is known."""
    risk = _number(row.get("initial_r_per_oz"))
    if not risk or lots <= 0 or not str(row.get("symbol", "")).upper().startswith("XAUUSD"):
        return None
    rate = _number(row.get("fx_rate_to_account")) or (1.0 if str(row.get("currency")) == "USD" else None)
    if not rate:
        return None
    return round(pnl / (risk * lots * 100.0 * rate), 3)


def parse_trade(row: dict) -> Optional[Trade]:
    closed, pnl = _time(row.get("closed_at")), _number(row.get("realized_pnl"))
    if closed is None or pnl is None:
        return None
    layers = tuple(x for x in row.get("layer_exits") or [] if isinstance(x, dict))
    lots = _number(row.get("filled_lots")) or _number(row.get("total_lots")) or 0.0
    duration = _number(row.get("exit_age_seconds"))
    opened = _time(row.get("opened_at"))
    if opened is None and duration is not None:
        opened = closed - duration
    if duration is None and opened is not None:
        duration = closed - opened
    mfe = row.get("max_favorable_excursion") or {}
    return Trade(
        key=str(row.get("signal_key") or row.get("message_id")), closed=closed, opened=opened,
        symbol=str(row.get("symbol") or ""), chat_id=str(row.get("chat_id") or ""),
        signal=str(row.get("message_id") or ""), side=str(row.get("direction") or ""), lots=lots, pnl=pnl,
        currency=str(row.get("currency") or ""), dry_run=bool(row.get("dry_run")),
        account=str(row.get("account") or ""),
        tickets=tuple(int(t) for t in row.get("tickets") or [] if str(t).isdigit()),
        entry=_weighted(layers, "entry_price"),
        exit=_number(row.get("exit_price")) or _weighted(layers, "exit_price"),
        initial_sl=_weighted(layers, "initial_sl"), final_sl=_weighted(layers, "sl"), tp=_weighted(layers, "tp"),
        duration=None if duration is None else int(duration), reason=str(row.get("exit_reason") or ""),
        layers=layers, mfe=_number(mfe.get("peak_profit_per_oz")) if isinstance(mfe, dict) else None,
        r=_realised_r(row, pnl, lots))


def load_trades(path: Path) -> Optional[List[Trade]]:
    """None when there is no ledger. A signal recorded twice keeps only its last record."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    found: Dict[str, Trade] = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
            trade = parse_trade(row) if isinstance(row, dict) else None
        except (ValueError, TypeError):
            continue
        if trade:
            found[f"{trade.dry_run}:{trade.key}"] = trade
    return sorted(found.values(), key=lambda t: t.closed)


def date_range(name: str, today: date, start: str = "", end: str = "") -> Tuple[Optional[date], Optional[date]]:
    """Inclusive local dates; None is unbounded. Raises ValueError for a bad custom date."""
    first = today.replace(day=1)
    if name == "Today":
        return today, today
    if name == "Yesterday":
        return today - timedelta(days=1), today - timedelta(days=1)
    if name == "Last 7 days":
        return today - timedelta(days=6), today
    if name == "Last 30 days":
        return today - timedelta(days=29), today
    if name == "This month":
        return first, today
    if name == "Last month":
        last = first - timedelta(days=1)
        return last.replace(day=1), last
    if name == "Year to date":
        return today.replace(month=1, day=1), today
    if name == "Custom":
        low = date.fromisoformat(start.strip()) if start.strip() else None
        high = date.fromisoformat(end.strip()) if end.strip() else None
        if low and high and low > high:
            raise ValueError("The start date is after the end date.")
        return low, high
    return None, None


def local_day(stamp: float) -> date:
    return datetime.fromtimestamp(stamp).date()


def select(trades: Iterable[Trade], *, dry_run: bool, span=(None, None), symbol: str = "", chat_id: str = "",
           account: Optional[str] = None, currency: str = "") -> List[Trade]:
    low, high = span
    return [t for t in trades
            if t.dry_run == dry_run
            and (not symbol or t.symbol == symbol) and (not chat_id or t.chat_id == chat_id)
            and (account is None or t.account == account) and (not currency or t.currency == currency)
            and (low is None or local_day(t.closed) >= low) and (high is None or local_day(t.closed) <= high)]


@dataclass(frozen=True)
class Metrics:
    trades: int = 0
    net: Optional[float] = None
    gross_profit: Optional[float] = None
    gross_loss: Optional[float] = None
    wins: int = 0
    losses: int = 0
    breakeven: int = 0
    win_rate: Optional[float] = None
    profit_factor: Optional[float] = None
    average_win: Optional[float] = None
    average_loss: Optional[float] = None
    largest_win: Optional[float] = None
    largest_loss: Optional[float] = None
    max_drawdown: Optional[float] = None
    average_r: Optional[float] = None
    r_count: int = 0
    expectancy: Optional[float] = None
    win_streak: int = 0
    loss_streak: int = 0
    average_duration: Optional[float] = None
    recovery_factor: Optional[float] = None


DEFINITIONS = {
    "Net P/L": "Sum of realised results. Includes commission and swap where the broker reports them on the deals.",
    "Gross profit": "Sum of the winning trades.",
    "Gross loss": "Sum of the losing trades.",
    "Win rate": "Winning trades divided by all trades, breakeven included.",
    "Profit factor": "Gross profit divided by the size of gross loss. Unavailable with no losses.",
    "Trades": "Closed signals. Layers and partial closes of one signal count once.",
    "Winning": "Trades above zero.", "Losing": "Trades below zero.", "Breakeven": "Trades within 0.005 of zero.",
    "Average win": "Gross profit divided by winning trades.",
    "Average loss": "Gross loss divided by losing trades.",
    "Largest win": "Best single trade.", "Largest loss": "Worst single trade.",
    "Max drawdown": "Largest fall from a peak of the cumulative realised P/L line (money, not equity).",
    "Average R": "Mean of result divided by initial risk. Gold trades with a known risk and FX rate only.",
    "Expectancy": "Average net result per trade.",
    "Win streak": "Most winners in a row.", "Loss streak": "Most losers in a row.",
    "Avg duration": "Mean time from first fill to close.",
    "Recovery factor": "Net P/L divided by max drawdown.",
}


def drawdown(values: Sequence[float], start: float = 0.0) -> List[float]:
    """Distance below the highest point so far (zero or negative)."""
    peak, result = start, []
    for value in values:
        peak = max(peak, value)
        result.append(round(value - peak, 2))
    return result


def cumulative(trades: Sequence[Trade]) -> List[float]:
    total, result = 0.0, []
    for t in trades:
        total += t.pnl
        result.append(round(total, 2))
    return result


def metrics(trades: Sequence[Trade]) -> Metrics:
    if not trades:
        return Metrics()
    trades = sorted(trades, key=lambda t: t.closed)
    wins = [t.pnl for t in trades if t.outcome == "Win"]
    losses = [t.pnl for t in trades if t.outcome == "Loss"]
    net = round(sum(t.pnl for t in trades), 2)
    gross_profit, gross_loss = round(sum(wins), 2), round(sum(losses), 2)
    worst = -min(drawdown(cumulative(trades)))
    streaks = {"Win": 0, "Loss": 0, "Breakeven": 0}
    best = dict(streaks)
    previous, run = "", 0
    for t in trades:
        run = run + 1 if t.outcome == previous else 1
        previous = t.outcome
        best[previous] = max(best[previous], run)
    rs = [t.r for t in trades if t.r is not None]
    durations = [t.duration for t in trades if t.duration is not None]
    mean = lambda values: round(sum(values) / len(values), 3) if values else None
    return Metrics(
        len(trades), net, gross_profit, gross_loss, len(wins), len(losses), len(trades) - len(wins) - len(losses),
        len(wins) / len(trades), gross_profit / -gross_loss if gross_loss else None,
        mean(wins), mean(losses), max(wins) if wins else None, min(losses) if losses else None,
        round(worst, 2), mean(rs), len(rs), mean([t.pnl for t in trades]), best["Win"], best["Loss"],
        mean(durations), net / worst if worst else None)


def by_period(trades: Sequence[Trade], period: str) -> List[Tuple[str, float]]:
    def label(t: Trade) -> Tuple[Any, str]:
        day = local_day(t.closed)
        if period == "day":
            return day, day.strftime("%d %b")
        if period == "week":
            monday = day - timedelta(days=day.weekday())
            return monday, monday.strftime("%d %b")
        return day.replace(day=1), day.strftime("%b %y")

    totals: Dict[Any, list] = {}
    for t in trades:
        order, name = label(t)
        totals.setdefault(order, [name, 0.0])[1] += t.pnl
    return [(name, round(value, 2)) for _, (name, value) in sorted(totals.items())]


def daily_totals(trades: Sequence[Trade]) -> Dict[date, float]:
    totals: Dict[date, float] = {}
    for t in trades:
        totals[local_day(t.closed)] = round(totals.get(local_day(t.closed), 0.0) + t.pnl, 2)
    return totals


def by_group(trades: Sequence[Trade], name) -> List[Tuple[str, float, int]]:
    """(group, net P/L, trades), best first. `name` returns one group or several."""
    totals: Dict[str, list] = {}
    for t in trades:
        groups = name(t)
        for group in (groups,) if isinstance(groups, str) else groups:
            entry = totals.setdefault(group, [0.0, 0])
            entry[0] += t.pnl
            entry[1] += 1
    return sorted(((g, round(v, 2), n) for g, (v, n) in totals.items()), key=lambda x: -x[1])


def trade_sessions(t: Trade) -> Tuple[str, ...]:
    """Sessions open when the trade was entered; overlaps count in each."""
    if t.opened is None:
        return ("Unknown",)
    return sessions_open(datetime.fromtimestamp(t.opened, timezone.utc)) or ("Off-session",)


def histogram(values: Sequence[float], bins: int = 9) -> List[Tuple[str, int]]:
    if not values:
        return []
    bound = max(abs(v) for v in values) or 1.0
    width = 2 * bound / bins
    counts = [0] * bins
    for v in values:
        counts[min(bins - 1, int((v + bound) / width))] += 1
    return [(f"{-bound + (i + .5) * width:+.0f}" if bound >= 5 else f"{-bound + (i + .5) * width:+.1f}", n)
            for i, n in enumerate(counts)]


def duration_histogram(trades: Sequence[Trade]) -> List[Tuple[str, int]]:
    edges = (("<5m", 300), ("5–15m", 900), ("15–60m", 3600), ("1–4h", 14400), ("4–24h", 86400), (">1d", 1e12))
    counts = [0] * len(edges)
    for t in trades:
        if t.duration is not None:
            counts[next(i for i, (_, top) in enumerate(edges) if t.duration < top)] += 1
    return [(name, n) for (name, _), n in zip(edges, counts)] if any(counts) else []


def equity_observations(path: Path, account: Optional[str], span) -> List[Tuple[float, float, float]]:
    """(time, balance, equity) samples the app recorded itself."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
            stamp = float(row["t"])
            login = str(row["login"])
            sample = (stamp, float(row["balance"]), float(row["equity"]))
        except (ValueError, KeyError, TypeError):
            continue
        low, high = span
        if (account is None or login == account) and (low is None or local_day(stamp) >= low) \
                and (high is None or local_day(stamp) <= high):
            rows.append((login, sample))
    if account is None and rows:  # never splice two accounts into one line
        latest = rows[-1][0]
        rows = [r for r in rows if r[0] == latest]
    return [sample for _, sample in rows]


JOURNAL_FIELDS = ("Closed", "Opened", "Mode", "Instrument", "Provider", "Signal", "Tickets", "Side", "Lots",
                  "Entry", "Exit", "Initial SL", "Final SL", "Take profit", "Net P/L", "Currency", "Commission",
                  "Swap", "Duration (s)", "Exit reason", "Layers", "MFE per unit", "MAE", "Realised R")


def journal_row(t: Trade, provider: str, costs: Optional[Tuple[float, float]] = None) -> List[Any]:
    stamp = lambda v: "" if v is None else time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v))
    blank = lambda v: "" if v is None else v
    return [stamp(t.closed), stamp(t.opened), "Dry run" if t.dry_run else "Live", t.symbol, provider, t.signal,
            " ".join(map(str, t.tickets)), t.side, t.lots, blank(t.entry), blank(t.exit), blank(t.initial_sl),
            blank(t.final_sl), blank(t.tp), t.pnl, t.currency, "" if costs is None else costs[0],
            "" if costs is None else costs[1], blank(t.duration), t.reason,
            " ".join(str(x.get("layer")) for x in t.layers), blank(t.mfe), "not recorded", blank(t.r)]


def csv_safe(value: Any) -> Any:
    """Spreadsheets run cells that start with a formula character; Telegram text must not."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def write_journal(path: str, rows: Iterable[Sequence[Any]]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(JOURNAL_FIELDS)
        for row in rows:
            writer.writerow([csv_safe(v) for v in row])


def sample_trades(now: Optional[float] = None, count: int = 90) -> List[Trade]:
    """Made-up history for Simulation mode only. Never written to disk."""
    rng = random.Random(7)
    now = now or time.time()
    trades = []
    for i in range(count):
        symbol, price, unit = rng.choice((("XAUUSD", 2660.0, 1.0), ("BTCUSD", 97000.0, 60.0),
                                          ("DJ30", 43400.0, 12.0)))
        closed = now - (count - i) * 86400 * 0.75 + rng.uniform(-20000, 20000)
        duration = int(rng.choice((180, 600, 1800, 5400, 20000)) * rng.uniform(.5, 1.6))
        pnl = round(rng.gauss(1.4, 7.0), 2) if rng.random() > .06 else 0.0
        side = rng.choice(("BUY", "SELL"))
        entry = round(price * rng.uniform(.99, 1.01), 2)
        sign = 1 if side == "BUY" else -1
        tickets = (700000 + i,)
        layer = {"layer": "L1", "ticket": tickets[0], "lot": .01, "entry_price": entry,
                 "initial_sl": round(entry - sign * 5 * unit, 2), "sl": round(entry - sign * 2 * unit, 2),
                 "tp": round(entry + sign * 7 * unit, 2), "realized_pnl": pnl}
        chat = ("SIM-1", "SIM-2")[i % 3 == 0]
        trades.append(Trade(
            f"SIM:{i}", closed, closed - duration, symbol, chat, str(1000 + i), side, .01, pnl, "SIM", False,
            "SIMULATED", tickets, entry, round(entry + sign * pnl * unit, 2), layer["initial_sl"], layer["sl"],
            layer["tp"], duration,
            "BREAKEVEN" if pnl == 0 else rng.choice(("TP1", "TRAIL_STOP") if pnl > 0 else ("STOP_LOSS",)), (layer,),
            round((max(0.0, pnl) + abs(rng.gauss(4, 3))) * unit, 2), round(pnl / 5, 2) if symbol == "XAUUSD" else None))
    return sorted(trades, key=lambda t: t.closed)
