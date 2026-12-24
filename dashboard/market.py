"""Read-only market data for Market Watch.

`Mt5Source` shares the copier's MT5 terminal link and executor lock, and can reach MetaTrader5
only through `ReadOnlyMT5`, which has no way to send, change or cancel an order.
`SimSource` is made-up data and imports nothing from the engine.
"""

from __future__ import annotations

import json
import logging
import math
import queue
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
import mt5_link
from instruments import may_auto_select
from dashboard.providers import us30_trades
from typing import Any, Callable, Deque, Dict, List, NamedTuple, Optional, Tuple

log = logging.getLogger("copier.dashboard")

DISCONNECTED, CONNECTING, CONNECTED = "MT5 DISCONNECTED", "MT5 CONNECTING", "MT5 CONNECTED"
FEED_LOST, ERROR, SIMULATED = "MT5 FEED LOST", "MT5 ERROR", "SIMULATED"
LIVE_TICK, WAITING, STALE = "LIVE", "WAITING FOR TICK", "STALE"
UNAVAILABLE, OFFLINE, CLOSED = "SYMBOL UNAVAILABLE", "NOT CONNECTED", "TRADING DISABLED"

TIMEFRAMES: Dict[str, int] = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
_MT5_TIMEFRAMES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 16385, "H4": 16388, "D1": 16408}
REFRESH_CHOICES = (250, 500, 1000)
STALE_AFTER = 30.0
HISTORY_BARS = 600


@dataclass(frozen=True)
class Instrument:
    key: str
    name: str
    setting: str
    aliases: Tuple[str, ...]


INSTRUMENTS: Tuple[Instrument, ...] = (
    Instrument("DJ30", "Dow Jones", "US30_SYMBOL", ("DJ30.r", "DJ30ft.r", "DJ30.s", "DJ30", "US30", "US30.r", "US30.s", "DJI30", "WS30", "US30Cash", "DJ30Cash")),
    Instrument("BTCUSD", "Bitcoin / USD", "BTC_SYMBOL", ("BTCUSD", "BTCUSD.r", "BTCUSD.s", "XBTUSD")),
    Instrument("BTCXAU", "Bitcoin / Gold", "BTCXAU_SYMBOL", ("BTCXAU", "BTCXAU.r", "XBTXAU")),
    Instrument("XAUUSD", "Gold / USD", "DEFAULT_SYMBOL", ("XAUUSD", "XAUUSD.r", "XAUUSD.s", "XAUUSD247", "GOLD")),
)
_SUFFIXES = (".r", ".s", ".m", ".pro", ".ecn", ".raw", ".c", "_i", "m", "c", ".cash", "+")


class Candle(NamedTuple):
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Quote:
    key: str
    name: str
    symbol: str = ""
    status: str = OFFLINE
    bid: Optional[float] = None
    ask: Optional[float] = None
    digits: int = 2
    spread: Optional[float] = None
    change_pct: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    updated: Optional[float] = None
    direction: int = 0
    spark: Tuple[float, ...] = ()
    volume_min: Optional[float] = None
    volume_max: Optional[float] = None
    volume_step: Optional[float] = None
    contract_size: Optional[float] = None
    trade_mode: Optional[str] = None
    previous_close: Optional[float] = None
    day_volume: Optional[float] = None
    volatility: Optional[float] = None  # average range of the last 14 M5 bars


@dataclass(frozen=True)
class Position:
    ticket: int
    key: str
    symbol: str
    side: str
    volume: float
    entry: float
    sl: Optional[float]
    tp: Optional[float]
    profit: float
    bot: bool = True
    layer: str = ""
    targets: Tuple[float, ...] = ()
    breakeven: Optional[float] = None
    initial_sl: Optional[float] = None
    peak: Optional[float] = None
    trail_stop: Optional[float] = None
    opened: Optional[float] = None  # broker server time, like the chart bars


@dataclass(frozen=True)
class Account:
    currency: str
    balance: float
    equity: float
    credit: float
    floating: float
    realised_today: Optional[float] = None
    transfers_today: Optional[float] = None
    login: str = ""
    free_margin: Optional[float] = None
    used_margin: Optional[float] = None
    margin_level: Optional[float] = None
    pending: Optional[int] = None
    kind: str = ""  # Demo, Contest or Real
    server: str = ""


@dataclass(frozen=True)
class MarketSnapshot:
    link: str = DISCONNECTED
    detail: str = ""
    quotes: Tuple[Quote, ...] = tuple(Quote(i.key, i.name) for i in INSTRUMENTS)
    positions: Optional[Tuple[Position, ...]] = None
    account: Optional[Account] = None
    chart_key: str = "XAUUSD"
    timeframe: str = "M5"
    candles: Tuple[Candle, ...] = ()
    equity_history: Tuple[Tuple[float, float, float], ...] = ()  # time, balance, equity
    created: float = 0.0
    refresh_ms: int = 500
    simulated: bool = False
    server_offset: int = 0  # broker server clock minus UTC, seconds
    latency_ms: Optional[float] = None  # one MT5 status request
    poll_ms: Optional[float] = None     # one full market data refresh

    def quote(self, key: str) -> Quote:
        return next(q for q in self.quotes if q.key == key)


def merge_candles(cache: List[Candle], latest: List[Candle], limit: int = HISTORY_BARS) -> List[Candle]:
    """Update the forming bar and append new ones without reloading history."""
    for bar in latest:
        if cache and bar.time == cache[-1].time:
            cache[-1] = bar
        elif not cache or bar.time > cache[-1].time:
            cache.append(bar)
    del cache[:-limit]
    return cache


class ReadOnlyMT5:
    """Whitelist proxy. `symbol_select` only shows a symbol in the terminal's Market Watch."""

    _ALLOWED = frozenset({
        "initialize", "shutdown", "last_error", "terminal_info", "account_info", "symbol_info",
        "symbol_info_tick", "symbol_select", "symbols_get", "copy_rates_from_pos", "positions_get",
        "history_deals_get", "orders_get", "copy_rates_range",
    })

    def __init__(self, module: Any):
        self._module = module

    def __getattr__(self, name: str) -> Any:
        if name not in self._ALLOWED:
            raise PermissionError(f"Market data may not call MetaTrader5.{name}")
        return getattr(self._module, name)


def block_real_orders(module: Any) -> None:
    """Dry-run process: refuse order requests from any code path, for the life of the process."""
    if getattr(module, "_copier_orders_blocked", False):
        return

    def refused(*_args: Any, **_kwargs: Any) -> None:
        log.error("DRY RUN: a real MT5 order request was blocked.")
        return None

    module.order_send = refused
    module._copier_orders_blocked = True


class Gateway(NamedTuple):
    module: Any  # MetaTrader5
    executor: Any  # the copier's single MT5Executor
    config: Any
    signals: Callable[[], Dict[str, Any]]


def engine_gateway() -> Gateway:
    import importlib

    engine = importlib.import_module("main")
    executor_module = importlib.import_module("mt5_executor")
    return Gateway(executor_module.mt5, engine.executor, engine.config, engine.state_mgr.get_all_signals)


class _Busy(Exception):
    """A trading call holds the MT5 lock; market data waits for the next cycle."""


class Mt5Source:
    reconnect_first, reconnect_max = 5.0, 60.0  # seconds; the wait doubles after each failed attempt

    def __init__(self, gateway: Callable[[], Gateway] = engine_gateway, data_dir: Optional[Path] = None,
                 on_attach: Callable[[], None] = lambda: None, clock: Callable[[], float] = time.monotonic):
        self._factory = gateway
        self._data_dir = data_dir
        self._on_attach = on_attach
        self._clock = clock
        self._gateway: Optional[Gateway] = None
        self._mt5: Any = None
        self.connected = False
        self.error = ""
        self._reset()

    def _reset(self) -> None:
        self._resolved: Dict[str, Tuple[str, float]] = {}
        self._quotes: Dict[str, Quote] = {i.key: Quote(i.key, i.name) for i in INSTRUMENTS}
        self._tick_id: Dict[str, tuple] = {}
        self._changed: Dict[str, float] = {}
        self._day: Dict[str, Tuple[float, tuple]] = {}
        self._extra: Dict[str, tuple] = {}
        self._spark: Dict[str, Deque[float]] = {}
        self._spark_at: Dict[str, float] = {}
        self._candles: Dict[Tuple[str, str], List[Candle]] = {}
        self._positions: Optional[Tuple[Position, ...]] = None
        self._account: Optional[Account] = None
        self._positions_at = self._deals_at = self._saved_at = self._reconnect_at = -1e9
        self._reconnect_wait = self.reconnect_first
        self._deals: Tuple[Optional[float], Optional[float]] = (None, None)
        self._broker_time = 0
        self._history: Deque[Tuple[float, float, float]] = deque(maxlen=500)
        self._history_login = ""

    # -- connection ---------------------------------------------------------
    @property
    def dry_run(self) -> bool:
        return bool(self._gateway and self._gateway.executor.dry_run)

    def connect(self) -> None:
        """Attach to the terminal's current account. Never logs in or switches account."""
        if self.connected:
            return
        self._gateway = self._factory()
        self._on_attach()
        if self.dry_run:
            block_real_orders(self._gateway.module)
        self._mt5 = ReadOnlyMT5(self._gateway.module)
        if not self._initialize():
            raise RuntimeError(self.error)
        self._gateway.executor.keep_terminal_open = True
        self.connected = True
        log.info("Market data connected to MT5 (read-only).")

    def _initialize(self) -> bool:
        path = getattr(self._gateway.config, "MT5_PATH", "") or ""
        # Serialised with the engine's own connect, without holding the trading lock while it waits.
        ok, self.error = mt5_link.initialize(self._mt5, path)
        return ok

    def disconnect(self, engine_alive: bool = False) -> None:
        if not self.connected:
            return
        executor = self._gateway.executor
        if engine_alive and not executor.dry_run:
            raise RuntimeError("Stop the engine first: disconnecting MT5 would stop it managing open positions.")
        with executor._mt5_lock:
            executor.keep_terminal_open = False
            self._mt5.shutdown()
        self.connected = False
        self.error = ""
        self._reset()
        log.info("Market data disconnected from MT5.")

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """One short call under the trading lock, taken only if trading is not using it."""
        lock = self._gateway.executor._mt5_lock
        if mt5_link.busy() or not lock.acquire(blocking=False):
            raise _Busy()
        try:
            return getattr(self._mt5, name)(*args, **kwargs)
        finally:
            lock.release()

    # -- symbols -------------------------------------------------------------
    def _setting(self, instrument: Instrument) -> str:
        return str(getattr(self._gateway.config, instrument.setting, "") or "").strip()

    def resolve(self, instrument: Instrument) -> str:
        """Configured name, then known aliases with broker suffixes. Empty when not offered."""
        cached = self._resolved.get(instrument.key)
        if cached and (cached[0] or self._clock() - cached[1] < 30):
            return cached[0]
        configured = self._setting(instrument)
        names = [n for n in dict.fromkeys((configured, *instrument.aliases)) if n]
        found = ""
        for candidate in [configured] if configured else []:
            if may_auto_select(self._call("symbol_info", candidate)):
                found = candidate
        if not found:
            available = {str(s.name).lower(): str(s.name) for s in (self._call("symbols_get") or ())
                         if may_auto_select(s)}
            for name in names:
                for suffix in ("", *_SUFFIXES):
                    match = available.get((name + suffix).lower())
                    if match:
                        found = match
                        break
                if found:
                    break
        self._resolved[instrument.key] = (found, self._clock())
        return found

    def preflight(self) -> str:
        """The engine's own read-only session check; nothing is bypassed or changed."""
        if self.dry_run:
            return "Terminal reachable. DRY RUN: the live account preflight does not run."
        from startup_checks import validate_mt5_session

        ok, problems = validate_mt5_session(self._gateway.executor, self._gateway.config)
        return "Passed: the engine's account preflight succeeded." if ok else "Failed: " + " ".join(problems)

    def deal_costs(self, tickets) -> Optional[Tuple[float, float]]:
        """(commission including fees, swap) of these positions' deals, or None if unknown."""
        if not self.connected or not tickets:
            return None
        deals = []
        for ticket in tickets:
            deals += list(self._call_waiting("history_deals_get", position=int(ticket)) or ())
        if not deals:
            return None
        return (round(sum(getattr(d, "commission", 0.0) + getattr(d, "fee", 0.0) for d in deals), 2),
                round(sum(getattr(d, "swap", 0.0) for d in deals), 2))

    def policies(self, symbol: str) -> Optional[tuple]:
        """The engine's own effective (dynamic risk, lifecycle) settings for a symbol."""
        executor = self._gateway.executor if self.connected and self._gateway else None
        if executor is None or not hasattr(executor, "_get_dynamic_risk_policy"):
            return None
        return executor._get_dynamic_risk_policy(symbol), executor._get_lifecycle_policy(symbol)

    def history(self, key: str, start: float, end: float) -> Optional[list]:
        """One-minute candles [utc time, open, high, low, close] for the Strategy Lab."""
        instrument = next(i for i in INSTRUMENTS if i.key == key)
        symbol = self.resolve(instrument) if self.connected else None
        if not symbol:
            return None
        offset = self._server_offset()
        moment = lambda stamp: datetime.fromtimestamp(stamp + offset, timezone.utc)
        rows = self._call_waiting("copy_rates_range", symbol, _MT5_TIMEFRAMES["M1"], moment(start), moment(end))
        if rows is None or not len(rows):
            return None
        return [[int(r["time"]) - offset, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])]
                for r in rows]

    def us30_history(self, days: int = 90) -> Optional[list]:
        """Closed trades of the US30 channel, which the engine does not write to its ledger."""
        if not self.connected or self._gateway is None:
            return None
        config = self._gateway.config
        ids = list(getattr(config, "US30_CHANNEL_IDS", ()) or ())
        if not ids:
            return []
        now = datetime.now(timezone.utc)
        deals = self._call_waiting("history_deals_get", now - timedelta(days=days), now + timedelta(days=1))
        if deals is None:
            return None
        return us30_trades(deals, getattr(config, "MAGIC_NUMBER", None), str(ids[-1]),
                           self._account.currency if self._account else "",
                           login=self._account.login if self._account else "", offset=self._server_offset())

    def discover(self, key: str) -> List[str]:
        """Broker symbol names that look like this instrument."""
        if not self.connected:
            raise RuntimeError("Connect MT5 first to search the broker's symbols.")
        instrument = next(i for i in INSTRUMENTS if i.key == key)
        return matching_symbols(instrument, [str(s.name) for s in (self._call_waiting("symbols_get") or ())])

    def check_symbol(self, name: str) -> Optional[str]:
        """None when the broker offers it for full trading, otherwise why not."""
        if not self.connected:
            raise RuntimeError("Connect MT5 first to validate against the broker.")
        info = self._call_waiting("symbol_info", name)
        if info is None:
            return f"{name} is not offered by this broker."
        mode = _specs(info)[4]
        return None if mode in (None, "Full trading") else f"{name} exists, but trading is: {mode}."

    def _call_waiting(self, name: str, *args: Any, **kwargs: Any) -> Any:
        for _ in range(20):
            try:
                return self._call(name, *args, **kwargs)
            except _Busy:
                time.sleep(0.05)
        raise RuntimeError("MT5 is busy with trading; try again.")

    # -- polling --------------------------------------------------------------
    def poll(self, chart_key: str, timeframe: str) -> MarketSnapshot:
        if not self.connected:
            return MarketSnapshot(link=ERROR if self.error else DISCONNECTED, detail=self.error,
                                  chart_key=chart_key, timeframe=timeframe, created=time.time())
        feed_ok, detail = True, ""
        started, latency = time.perf_counter(), None
        try:
            terminal = self._call("terminal_info")
            latency = 1000 * (time.perf_counter() - started)
            feed_ok = terminal is not None and bool(getattr(terminal, "connected", False))
            if terminal is not None:
                self._reconnect_wait = self.reconnect_first
            elif self._clock() - self._reconnect_at > self._reconnect_wait:
                self._reconnect_at = self._clock()
                if not self._initialize():
                    self._reconnect_wait = min(self.reconnect_max, self._reconnect_wait * 2)
        except _Busy:
            detail = "MT5 is busy with trading; prices are waiting."
        except Exception as exc:
            feed_ok, detail = False, f"MT5 error: {exc}"
        if not feed_ok:
            # Require a fresh tick change after any outage before calling a price live again.
            self._changed.clear()
            self._tick_id.clear()
        else:
            for step in (self._poll_quotes, self._poll_account, self._poll_candles):
                try:
                    step(chart_key, timeframe)
                except _Busy:
                    break
                except Exception as exc:
                    detail = f"Market data error: {exc}"
                    log.debug(detail)
        quotes = tuple(self._aged(self._quotes[i.key], feed_ok) for i in INSTRUMENTS)
        expected = str(getattr(self._gateway.config, "MT5_LOGIN", "") or "")
        if not detail and feed_ok and expected and self._account and self._account.login != expected:
            detail = "Warning: the terminal's account is not the MT5_LOGIN account."
        return MarketSnapshot(
            link=CONNECTED if feed_ok else FEED_LOST,
            detail=detail or ("" if feed_ok else "The terminal has lost its connection to the broker."),
            quotes=quotes, positions=self._positions if feed_ok else None,
            account=self._account if feed_ok else None,
            chart_key=chart_key, timeframe=timeframe,
            candles=tuple(self._candles.get((chart_key, timeframe), ())),
            equity_history=tuple(self._history), created=time.time(), server_offset=self._server_offset(),
            latency_ms=latency, poll_ms=1000 * (time.perf_counter() - started),
        )

    def _server_offset(self) -> int:
        try:
            return int(self._gateway.executor.get_server_time_offset_seconds())
        except Exception:  # not available: markers are then placed on UTC
            return 0

    def _aged(self, quote: Quote, feed_ok: bool) -> Quote:
        if quote.status in (UNAVAILABLE, OFFLINE, CLOSED):
            return quote
        if not feed_ok:
            return replace(quote, status=STALE)
        changed = self._changed.get(quote.key)
        if changed is None:
            return replace(quote, status=WAITING)
        return replace(quote, status=LIVE_TICK if self._clock() - changed <= STALE_AFTER else STALE)

    def _poll_quotes(self, _key: str, _tf: str) -> None:
        now = self._clock()
        for instrument in INSTRUMENTS:
            key = instrument.key
            symbol = self.resolve(instrument)
            if not symbol:
                self._quotes[key] = Quote(key, instrument.name, self._setting(instrument), UNAVAILABLE)
                continue
            info = self._call("symbol_info", symbol)
            if info is None:
                self._resolved.pop(key, None)
                continue
            if not getattr(info, "visible", True):
                self._call("symbol_select", symbol, True)
            tick = self._call("symbol_info_tick", symbol)
            if tick is None or not getattr(tick, "bid", 0):
                self._quotes[key] = replace(self._quotes[key], symbol=symbol, status=WAITING)
                continue
            bid, ask = float(tick.bid), float(tick.ask)
            stamp = int(getattr(tick, "time", 0) or 0)
            self._broker_time = max(self._broker_time, stamp)
            identity = (getattr(tick, "time_msc", stamp), bid, ask)
            previous = self._quotes[key]
            updated = previous.updated
            # The first tick seen may be hours old (weekend), so only a change proves the feed is live.
            if key in self._tick_id and self._tick_id[key] != identity:
                self._changed[key] = now
                updated = time.time()
            self._tick_id[key] = identity
            cached_at, day = self._day.get(key, (-1e9, (None, None, None)))
            if now - cached_at >= 5:
                bars = self._call("copy_rates_from_pos", symbol, _MT5_TIMEFRAMES["D1"], 0, 2)
                if bars is not None and len(bars) == 2:
                    day = (float(bars[-1]["high"]), float(bars[-1]["low"]), float(bars[-2]["close"]))
                    self._day[key] = (now, day)
                    self._extra[key] = self._day_extra(symbol, bars[-1])
            spark = self._spark.get(key)
            if spark is None:
                bars = self._call("copy_rates_from_pos", symbol, _MT5_TIMEFRAMES["M1"], 0, 60)
                spark = self._spark[key] = deque((float(b["close"]) for b in (bars if bars is not None else ())),
                                                 maxlen=90)
            if now - self._spark_at.get(key, -1e9) >= 5:
                spark.append(bid)
                self._spark_at[key] = now
            elif spark:
                spark[-1] = bid
            high, low, previous_close = day
            direction = previous.direction if previous.bid in (None, bid) else (1 if bid > previous.bid else -1)
            self._quotes[key] = Quote(
                key, instrument.name, symbol,
                CLOSED if getattr(info, "trade_mode", 4) == 0 else LIVE_TICK,
                bid, ask, int(getattr(info, "digits", 2)), ask - bid,
                100.0 * (bid - previous_close) / previous_close if previous_close else None,
                max(high, bid) if high else None, min(low, bid) if low else None,
                updated, direction, tuple(spark), *_specs(info), previous_close, *self._extra.get(key, (None, None)),
            )

    def _day_extra(self, symbol: str, today: Any) -> tuple:
        """(today's tick volume, average M5 range); None where unavailable."""
        def read(bar: Any, name: str) -> Optional[float]:
            try:
                return float(bar[name])
            except (KeyError, IndexError, ValueError, TypeError):
                return None

        recent = self._call("copy_rates_from_pos", symbol, _MT5_TIMEFRAMES["M5"], 0, 14)
        ranges = [high - low for high, low in ((read(b, "high"), read(b, "low")) for b in
                                               (recent if recent is not None else ()))
                  if high is not None and low is not None]
        return read(today, "tick_volume"), sum(ranges) / len(ranges) if ranges else None

    def _poll_candles(self, key: str, timeframe: str) -> None:
        quote = self._quotes.get(key)
        if quote is None or not quote.symbol or quote.status == UNAVAILABLE:
            return
        cache = self._candles.get((key, timeframe))
        count = 3 if cache else HISTORY_BARS
        rows = self._call("copy_rates_from_pos", quote.symbol, _MT5_TIMEFRAMES[timeframe], 0, count)
        if rows is None or not len(rows):
            return
        bars = [Candle(int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                       float(r["tick_volume"])) for r in rows]
        if cache and bars[0].time > cache[-1].time:
            self._candles.pop((key, timeframe))  # gap after an outage: reload next cycle
            return
        self._candles[(key, timeframe)] = merge_candles(cache or [], bars)

    def _poll_account(self, _key: str, _tf: str) -> None:
        now = self._clock()
        if now - self._positions_at < 1.0:
            return
        info = self._call("account_info")
        raw = self._call("positions_get")
        self._positions_at = now
        self._positions = None if raw is None else self._positions_from(raw)
        if info is None:
            self._account = None
            return
        login = str(getattr(info, "login", ""))
        if now - self._deals_at >= 10 and self._broker_time:
            day_start = self._broker_time - self._broker_time % 86400
            deals = self._call("history_deals_get", day_start - 86400, self._broker_time + 86400)
            if deals is not None:
                today = [d for d in deals if d.time >= day_start]
                money = lambda d: d.profit + getattr(d, "commission", 0) + getattr(d, "swap", 0) + getattr(d, "fee", 0)
                # Deal types: 0 buy, 1 sell, 2 balance (deposit/withdrawal), 3 credit (never profit).
                self._deals = (sum(money(d) for d in today if d.type in (0, 1)),
                               sum(d.profit for d in today if d.type == 2))
                self._deals_at = now
        try:
            orders = self._call("orders_get")
        except AttributeError:
            orders = None

        def number(name: str) -> Optional[float]:
            value = getattr(info, name, None)
            return None if value is None else float(value)

        used = number("margin")
        self._account = Account(
            str(info.currency), float(info.balance), float(info.equity), float(getattr(info, "credit", 0.0)),
            float(info.profit), self._deals[0], self._deals[1], login, number("margin_free"), used,
            number("margin_level") if used else None, None if orders is None else len(orders),
            {0: "Demo", 1: "Contest", 2: "Real"}.get(getattr(info, "trade_mode", None), ""),
            str(getattr(info, "server", "") or ""),
        )
        self._record_history(now, self._account)

    def _positions_from(self, raw: Any) -> Tuple[Position, ...]:
        magic = getattr(self._gateway.config, "MAGIC_NUMBER", None)
        layers: Dict[int, tuple] = {}
        for record in self._gateway.signals().values():
            targets = tuple(float(v) for v in (record.get("tp_levels") or {}).values() if v)
            for name, layer in (record.get("layers") or {}).items():
                if isinstance(layer, dict) and layer.get("ticket"):
                    layers[int(layer["ticket"])] = (name, targets, layer.get("be_sl"), layer)
        keys = {q.symbol: q.key for q in self._quotes.values() if q.symbol}
        result = []
        for p in raw:
            name, targets, breakeven, saved = layers.get(int(p.ticket), ("", (), None, {}))
            result.append(Position(
                int(p.ticket), keys.get(p.symbol, ""), str(p.symbol), "BUY" if p.type == 0 else "SELL",
                float(p.volume), float(p.price_open), float(p.sl) or None, float(p.tp) or None,
                float(p.profit) + float(getattr(p, "swap", 0.0)), p.magic == magic, name, targets,
                float(breakeven) if breakeven else None,
                *(float(saved[k]) if saved.get(k) else None
                  for k in ("initial_sl", "mfe_peak_price", "dynamic_atr_trail_sl")),
                float(getattr(p, "time", 0)) or None,
            ))
        return tuple(result)

    def _record_history(self, now: float, account: Account) -> None:
        path = self._data_dir / "equity_history.jsonl" if self._data_dir else None
        if account.login != self._history_login:
            self._history.clear()
            self._history_login = account.login
            if path and path.exists():
                for line in path.read_text(encoding="utf-8").splitlines()[-2000:]:
                    try:
                        row = json.loads(line)
                        if str(row["login"]) == account.login:
                            self._history.append((float(row["t"]), float(row["balance"]), float(row["equity"])))
                    except (ValueError, KeyError, TypeError):
                        continue
        if now - self._saved_at < 60:
            return
        self._saved_at = now
        self._history.append((time.time(), account.balance, account.equity))
        if path:
            try:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"t": time.time(), "login": account.login,
                                             "balance": account.balance, "equity": account.equity}) + "\n")
            except OSError as exc:
                log.debug(f"Equity history not saved: {exc}")


def matching_symbols(instrument: Instrument, names: List[str]) -> List[str]:
    roots = [a.lower() for a in instrument.aliases]
    return sorted((n for n in names if any(n.lower().startswith(r) for r in roots)), key=lambda n: (len(n), n))[:30]


def _specs(info: Any) -> tuple:
    """(volume min, max, step, contract size, trade mode); None where the broker does not say."""
    def number(name: str) -> Optional[float]:
        value = getattr(info, name, None)
        return None if value is None else float(value)

    mode = {0: "Disabled", 1: "Buy only", 2: "Sell only", 3: "Close only", 4: "Full trading"}.get(
        getattr(info, "trade_mode", None))
    return number("volume_min"), number("volume_max"), number("volume_step"), number("trade_contract_size"), mode


class SimSource:
    """Made-up prices and demo positions. Touches no file, broker or network."""

    _BASE = {"DJ30": (43500.0, 6.0, 1, 2.0), "BTCUSD": (98000.0, 40.0, 2, 16.0),
             "BTCXAU": (13.095, 0.004, 5, 0.0002), "XAUUSD": (2668.0, 0.35, 2, 0.26)}

    def __init__(self, seed: Optional[int] = None):
        self._random = random.Random(seed)
        self.connected = True
        self._price = {k: v[0] for k, v in self._BASE.items()}
        self._previous = {k: v[0] * (1 - self._random.uniform(-0.008, 0.012)) for k, v in self._BASE.items()}
        self._spark = {k: deque(self._walk(v[0], v[1] * 3, 90), maxlen=90) for k, v in self._BASE.items()}
        self._candles: Dict[Tuple[str, str], List[Candle]] = {}
        xau = self._price["XAUUSD"]
        self._demo = tuple(
            (900001 + i, round(xau - offset, 2), layer)
            for i, (offset, layer) in enumerate(((3.9, "L1"), (4.6, "L2"), (3.2, "L3")))
        )
        self._demo_opened = int(time.time()) - 5400

    def connect(self) -> None:
        pass

    def disconnect(self, engine_alive: bool = False) -> None:
        pass

    def discover(self, key: str) -> List[str]:
        return [key, f"{key}.s"]

    def check_symbol(self, name: str) -> Optional[str]:
        return None

    def deal_costs(self, tickets) -> Optional[Tuple[float, float]]:
        return (0.0, 0.0)

    def policies(self, symbol: str) -> Optional[tuple]:
        return None

    def history(self, key: str, start: float, end: float) -> Optional[list]:
        return None

    def us30_history(self, days: int = 90) -> Optional[list]:
        return None

    def _walk(self, end: float, step: float, count: int) -> List[float]:
        values = [end]
        for _ in range(count - 1):
            values.append(values[-1] - self._random.gauss(0, step))
        return values[::-1]

    def _history(self, key: str, timeframe: str) -> List[Candle]:
        seconds = TIMEFRAMES[timeframe]
        step = self._BASE[key][1] * math.sqrt(seconds / 60) * 1.6
        closes = self._walk(self._price[key], step, 301)
        start = int(time.time()) // seconds * seconds - seconds * 299
        bars = []
        for i in range(300):
            o, c = closes[i], closes[i + 1]
            bars.append(Candle(start + i * seconds, o, max(o, c) + abs(self._random.gauss(0, step / 2)),
                               min(o, c) - abs(self._random.gauss(0, step / 2)), c,
                               float(self._random.randint(40, 400))))
        return bars

    def poll(self, chart_key: str, timeframe: str) -> MarketSnapshot:
        quotes = []
        now = time.time()
        for instrument in INSTRUMENTS:
            key = instrument.key
            base, step, digits, spread = self._BASE[key]
            last = self._price[key]
            price = round(last + self._random.gauss((base - last) / step / 200, 1) * step * 0.4, digits)
            self._price[key] = price
            self._spark[key][-1] = price
            if self._random.random() < 0.15:
                self._spark[key].append(price)
            day = [*self._spark[key], price]
            quotes.append(Quote(
                key, instrument.name, key, LIVE_TICK, price, round(price + spread, digits), digits, spread,
                100.0 * (price - self._previous[key]) / self._previous[key], max(day), min(day), now,
                1 if price >= last else -1, tuple(self._spark[key]), 0.01, 50.0, 0.01,
                100.0 if key == "XAUUSD" else 1.0, "Full trading", self._previous[key],
                float(1000 + len(self._spark[key]) * 37), step * 3,
            ))
        cache = self._candles.get((chart_key, timeframe))
        if cache is None:
            cache = self._candles[(chart_key, timeframe)] = self._history(chart_key, timeframe)
        price = self._price[chart_key]
        bucket = int(now) // TIMEFRAMES[timeframe] * TIMEFRAMES[timeframe]
        bar = cache[-1]
        if bucket > bar.time:
            merge_candles(cache, [Candle(bucket, bar.close, max(bar.close, price), min(bar.close, price), price, 1.0)])
        else:
            merge_candles(cache, [bar._replace(high=max(bar.high, price), low=min(bar.low, price), close=price,
                                               volume=bar.volume + 1)])
        xau = self._price["XAUUSD"]
        positions = tuple(
            Position(ticket, "XAUUSD", "XAUUSD", "BUY", 0.01, entry, round(self._demo[0][1] - 3.5, 2),
                     round(self._demo[0][1] + 7.5, 2), round(xau - entry, 2), True, layer,
                     (round(self._demo[0][1] + 7.5, 2), round(self._demo[0][1] + 11.5, 2)),
                     round(entry + 0.5, 2), round(self._demo[0][1] - 5.0, 2), round(self._demo[0][1] + 5.0, 2),
                     round(self._demo[0][1] - 1.5, 2), self._demo_opened + index * 600)
            for index, (ticket, entry, layer) in enumerate(self._demo)
        )
        return MarketSnapshot(
            link=SIMULATED, detail="Simulated prices. Not broker data.", quotes=tuple(quotes),
            positions=positions, chart_key=chart_key, timeframe=timeframe, candles=tuple(cache),
            created=now, simulated=True,
        )


class MarketWorker:
    """One thread owns the data source, so MT5 data requests can never overlap or block the window."""

    def __init__(self, source: Any, refresh_ms: int = 500, engine_alive: Callable[[], bool] = lambda: False,
                 on_error: Callable[[str], None] = lambda text: None):
        self.source = source
        self.refresh_ms = refresh_ms if refresh_ms in REFRESH_CHOICES else 500
        self._engine_alive = engine_alive
        self._on_error = on_error
        self.chart_key, self.timeframe = "XAUUSD", "M5"
        self.snapshot = MarketSnapshot()
        self._commands: "queue.Queue[Optional[Callable[[], None]]]" = queue.Queue()
        self._thread = threading.Thread(target=self._work, name="market-data", daemon=True)
        self._thread.start()

    def submit(self, command: Callable[[], None]) -> None:
        self._commands.put(command)

    def connect(self) -> None:
        def run() -> None:
            if not self.source.connected:
                self.snapshot = replace(self.snapshot, link=CONNECTING, detail="", created=time.time())
            self.source.connect()

        self.submit(run)

    def disconnect(self) -> None:
        self.submit(lambda: self.source.disconnect(self._engine_alive()))

    def use(self, source: Any) -> None:
        def run() -> None:
            if source is not self.source:
                self.source.disconnect(self._engine_alive())
                self.source = source
                self.snapshot = MarketSnapshot()

        self.submit(run)

    def ask(self, work: Callable[[Any], Any], done: Callable[[Any, Optional[str]], None]) -> None:
        """Run a read-only question on the data thread; done(result, error) is called from it."""
        def run() -> None:
            try:
                done(work(self.source), None)
            except Exception as exc:
                done(None, str(exc))

        self.submit(run)

    def select(self, key: str, timeframe: str) -> None:
        # Set at once so a second click builds on the first; the worker is only woken.
        self.chart_key, self.timeframe = key, timeframe
        self.submit(lambda: None)

    def wait_idle(self, timeout: float = 5.0) -> bool:
        done = threading.Event()

        def run() -> None:
            self._poll()
            done.set()

        self.submit(run)
        return done.wait(timeout)

    def shutdown(self, timeout: float = 5.0) -> None:
        self.submit(lambda: self.source.disconnect(self._engine_alive()))
        self._commands.put(None)
        self._thread.join(timeout)

    def _poll(self) -> None:
        self.snapshot = replace(self.source.poll(self.chart_key, self.timeframe), refresh_ms=self.refresh_ms)

    def _work(self) -> None:
        due = 0.0
        while True:
            try:
                command = self._commands.get(timeout=max(0.01, due - time.monotonic()))
            except queue.Empty:
                command = False
            if command is None:
                return
            try:
                if command:
                    command()
                self._poll()
            except BaseException as exc:  # a failed engine import must not kill this thread
                log.error(f"Market data: {exc}")
                if command:
                    self._on_error(str(exc))
            due = time.monotonic() + self.refresh_ms / 1000
