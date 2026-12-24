"""Drive the real engine over a tick path against an in-memory broker, for comparison with the Strategy Lab.

The real message handler, watcher loop and MT5Executor run unchanged; only the MT5 module, the clock and the
watcher's sleep are replaced. No terminal, no Telegram, no network.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import main
import mt5_executor
import state_manager
from state_manager import StateManager
from trade_ledger import TradeLedger

SYMBOL = "XAUUSD"
CHAT_ID = -1001234567890
CONTRACT = 100.0


class Broker:
    """The part of the MetaTrader5 module the engine uses, filled from one tick at a time."""

    TRADE_ACTION_DEAL, TRADE_ACTION_PENDING, TRADE_ACTION_SLTP = 1, 5, 6
    TRADE_ACTION_MODIFY, TRADE_ACTION_REMOVE = 7, 8
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TYPE_BUY_LIMIT, ORDER_TYPE_SELL_LIMIT = 0, 1, 2, 3
    ORDER_TYPE_BUY_STOP, ORDER_TYPE_SELL_STOP = 4, 5
    TRADE_RETCODE_PLACED, TRADE_RETCODE_DONE, TRADE_RETCODE_INVALID_STOPS = 10008, 10009, 10016
    DEAL_ENTRY_IN, DEAL_ENTRY_OUT, DEAL_TYPE_BUY, DEAL_TYPE_SELL = 0, 1, 0, 1
    DEAL_REASON_EXPERT, DEAL_REASON_SL, DEAL_REASON_TP = 3, 4, 5
    SYMBOL_TRADE_MODE_FULL = 4
    TIMEFRAME_M1, TIMEFRAME_M5, TIMEFRAME_M15, TIMEFRAME_H1 = 1, 5, 15, 16385

    def __init__(self, stops_level: int = 0):
        self.now = self.bid = self.ask = 0.0
        self.stops_level = stops_level
        self.positions, self.orders, self.deals, self.ticks = {}, {}, [], []
        self.ticket = 1000
        self.realized = 0.0
        self.closed = []  # one row per closed position

    # -- prices ---------------------------------------------------------------
    def tick(self, when: float, bid: float, ask: float) -> None:
        self.now, self.bid, self.ask = when, bid, ask
        self.ticks.append((when, bid))
        for order in list(self.orders.values()):
            buy = order.type in (self.ORDER_TYPE_BUY_LIMIT, self.ORDER_TYPE_BUY_STOP)
            limit = order.type in (self.ORDER_TYPE_BUY_LIMIT, self.ORDER_TYPE_SELL_LIMIT)
            quote, price = ask if buy else bid, order.price_open
            if quote <= price if limit == buy else quote >= price:
                del self.orders[order.ticket]
                fill = (min if buy == limit else max)(price, quote)
                self._open(order.ticket, buy, order.volume_current, fill, order.sl, order.tp, order.comment)
        for pos in list(self.positions.values()):
            buy = pos.type == 0
            quote, sign = (bid, 1) if buy else (ask, -1)
            if pos.sl and sign * (quote - pos.sl) <= 0:
                self._close(pos, pos.volume, quote, self.DEAL_REASON_SL)
            elif pos.tp and sign * (quote - pos.tp) >= 0:
                self._close(pos, pos.volume, pos.tp, self.DEAL_REASON_TP)

    def copy_rates_from_pos(self, symbol, timeframe, start, count):
        seconds = {1: 60, 5: 300, 15: 900, 16385: 3600}[timeframe]
        bars = []
        for when, price in self.ticks:
            bucket = int(when // seconds)
            if not bars or bars[-1]["time"] != bucket * seconds:
                bars.append({"time": bucket * seconds, "open": price, "high": price, "low": price, "close": price})
            bar = bars[-1]
            bar["high"], bar["low"], bar["close"] = max(bar["high"], price), min(bar["low"], price), price
        end = len(bars) - start
        return bars[max(0, end - count):end]

    # -- account and symbol ---------------------------------------------------
    def initialize(self, **_):
        return True

    def shutdown(self):
        return True

    def last_error(self):
        return (1, "ok")

    def terminal_info(self):
        return SimpleNamespace(connected=True, trade_allowed=True)

    def account_info(self):
        floating = sum(p.profit for p in self.positions.values())
        balance = 100_000.0 + self.realized
        return SimpleNamespace(login=1, server="test", currency="USD", balance=balance, credit=0.0,
                               equity=balance + floating, profit=floating, margin=0.0, margin_free=balance,
                               trade_allowed=True, trade_expert=True)

    def symbol_select(self, *_):
        return True

    def symbol_info(self, symbol):
        if not symbol.startswith(SYMBOL):
            return None
        return SimpleNamespace(name=SYMBOL, digits=2, point=0.01, trade_stops_level=self.stops_level,
                               trade_freeze_level=0, volume_min=0.01, volume_step=0.01, volume_max=100.0,
                               trade_contract_size=CONTRACT, currency_profit="USD", trade_mode=4, visible=True,
                               filling_mode=1, spread=20, bid=self.bid, ask=self.ask)

    def symbol_info_tick(self, symbol):
        return SimpleNamespace(bid=self.bid, ask=self.ask, time=int(self.now), time_msc=int(self.now * 1000))

    # -- positions, orders, history --------------------------------------------
    def positions_get(self, symbol=None, ticket=None):
        for p in self.positions.values():
            sign = 1 if p.type == 0 else -1
            p.price_current = self.bid if p.type == 0 else self.ask
            p.profit = round(sign * (p.price_current - p.price_open) * p.volume * CONTRACT, 2)
        return self._matching(self.positions, symbol, ticket)

    @staticmethod
    def _matching(book, symbol, ticket):
        return tuple(x for t, x in book.items() if (ticket is None or t == ticket)
                     and (symbol is None or symbol.startswith(x.symbol)))

    def orders_get(self, symbol=None, ticket=None):
        return self._matching(self.orders, symbol, ticket)

    def history_deals_get(self, *args, position=None, **_):
        return tuple(d for d in self.deals if position is None or d.position_id == position)

    def _deal(self, ticket, entry, kind, volume, price, profit, reason, comment):
        self.deals.append(SimpleNamespace(
            ticket=len(self.deals) + 1, position_id=ticket, order=ticket, entry=entry, type=kind, volume=volume,
            price=price, profit=profit, commission=0.0, swap=0.0, fee=0.0, reason=reason, comment=comment,
            time=int(self.now), magic=main.config.MAGIC_NUMBER, symbol=SYMBOL))

    def _open(self, ticket, buy, volume, price, sl, tp, comment):
        magic = main.config.MAGIC_NUMBER
        self.positions[ticket] = SimpleNamespace(
            ticket=ticket, identifier=ticket, symbol=SYMBOL, type=0 if buy else 1, volume=volume,
            price_open=price, price_current=price, sl=sl, tp=tp, profit=0.0, swap=0.0, magic=magic,
            comment=comment, time=int(self.now), opened=self.now, layer=comment.split()[1])
        self._deal(ticket, self.DEAL_ENTRY_IN, 0 if buy else 1, volume, price, 0.0, self.DEAL_REASON_EXPERT, comment)

    def _close(self, pos, volume, price, reason):
        sign = 1 if pos.type == 0 else -1
        profit = round(sign * (price - pos.price_open) * volume * CONTRACT, 2)
        self.realized += profit
        self._deal(pos.ticket, self.DEAL_ENTRY_OUT, 1 - pos.type, volume, price, profit, reason, pos.comment)
        self.closed.append({"layer": pos.layer, "lot": volume, "entry": pos.price_open, "exit": price,
                            "opened": pos.opened, "closed": self.now, "pnl": profit,
                            "reason": {3: "COPIER", 4: "STOP", 5: "TP"}[reason]})
        pos.volume = round(pos.volume - volume, 2)
        if pos.volume <= 0:
            del self.positions[pos.ticket]

    def order_send(self, request):
        action, ticket = request["action"], request.get("position") or request.get("order")
        if action == self.TRADE_ACTION_DEAL and request.get("position"):
            pos = self.positions.get(ticket)
            if pos is None:
                return self._result(10013)
            self._close(pos, request["volume"], self.bid if pos.type == 0 else self.ask, self.DEAL_REASON_EXPERT)
        elif action == self.TRADE_ACTION_DEAL:
            self.ticket += 1
            ticket, buy = self.ticket, request["type"] == self.ORDER_TYPE_BUY
            price = self.ask if buy else self.bid
            self._open(ticket, buy, request["volume"], price, request.get("sl", 0.0), request.get("tp", 0.0),
                       request["comment"])
            return self._result(10009, ticket, price)
        elif action == self.TRADE_ACTION_PENDING:
            self.ticket += 1
            ticket = self.ticket
            self.orders[ticket] = SimpleNamespace(
                ticket=ticket, symbol=SYMBOL, type=request["type"], price_open=request["price"],
                volume_current=request["volume"], volume_initial=request["volume"], sl=request.get("sl", 0.0),
                tp=request.get("tp", 0.0), magic=request["magic"], comment=request["comment"],
                time_setup=int(self.now))
        elif action == self.TRADE_ACTION_REMOVE:
            if self.orders.pop(ticket, None) is None:
                return self._result(10013)
        else:  # SL/TP of a position, or a pending order
            target = self.positions.get(ticket) if action == self.TRADE_ACTION_SLTP else self.orders.get(ticket)
            if target is None:
                return self._result(10013)
            if action == self.TRADE_ACTION_SLTP:  # like a broker, refuse levels on the wrong side of the price
                sign, quote = (1, self.bid) if target.type == 0 else (-1, self.ask)
                sl, tp = request.get("sl"), request.get("tp")
                if (sl and sl != target.sl and sign * (quote - sl) <= 0) or (
                        tp and tp != target.tp and sign * (tp - quote) <= 0):
                    return self._result(self.TRADE_RETCODE_INVALID_STOPS)
            target.sl, target.tp = request.get("sl", target.sl), request.get("tp", target.tp)
            if action == self.TRADE_ACTION_MODIFY:
                target.price_open = request.get("price", target.price_open)
        return self._result(10009, ticket, self.bid)

    @staticmethod
    def _result(retcode, order=0, price=0.0):
        return SimpleNamespace(retcode=retcode, order=order, deal=order, price=price, comment="")


def _event(number: int, text: str, when: float):
    message = MagicMock()
    message.id, message.message, message.reply_to_msg_id, message.forward = number, text, None, None
    message.fwd_from, message.reply_to, message.out = None, None, False
    message.date = datetime.fromtimestamp(when, tz=timezone.utc)
    return SimpleNamespace(chat_id=CHAT_ID, message=message, is_reply=False)


def engine_replay(ticks, messages, monkeypatch, folder, stops_level: int = 0):
    """ticks: (time, bid, ask); messages: (time, text). Returns closed-layer rows, oldest signal first."""
    broker = Broker(stops_level)
    clock = lambda: broker.now

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(broker.now, tz=tz or timezone.utc)

    fake_time = SimpleNamespace(time=clock, monotonic=clock, perf_counter=clock, sleep=lambda _s: None)
    for module in (main, mt5_executor):
        monkeypatch.setattr(module, "time", fake_time)
    for module in (main, mt5_executor, state_manager):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(mt5_executor, "mt5", broker)
    monkeypatch.setattr(mt5_executor.audit, "order_request", lambda *a, **k: None)
    monkeypatch.setattr(mt5_executor.audit, "broker_response", lambda *a, **k: None)
    monkeypatch.setattr(main, "state_mgr", StateManager(folder / "state.json"))
    monkeypatch.setattr(main, "trade_ledger", TradeLedger(folder / "ledger.jsonl"))
    monkeypatch.setattr(main, "executor", mt5_executor.MT5Executor(dry_run=False))
    monkeypatch.setattr(main, "CHANNEL_IDS", [CHAT_ID])
    monkeypatch.setattr(main.entry_gate, "block_reason", lambda *a, **k: None)
    monkeypatch.setattr(main, "_recent_messages", {})
    monkeypatch.setattr(main, "_recent_message_texts", {})

    async def drive():
        watcher = asyncio.current_task()
        remaining = iter(ticks)
        queue = sorted(messages)
        sent = 0

        async def advance():
            nonlocal sent
            step = next(remaining, None)
            if step is None:
                raise asyncio.CancelledError
            broker.tick(*step)
            while queue and queue[0][0] <= broker.now:
                when, text = queue.pop(0)
                sent += 1
                await main.handle_new_message(_event(sent, text, when))

        async def sleep(delay, *args):
            if asyncio.current_task() is watcher:
                await advance()
            else:
                await asyncio.sleep(delay, *args)

        proxy = SimpleNamespace(**{k: getattr(asyncio, k) for k in dir(asyncio) if not k.startswith("_")})
        proxy.sleep = sleep
        monkeypatch.setattr(main, "asyncio", proxy)
        assert main.executor.connect()
        await advance()
        try:
            await main.tp1_proximity_watcher_task()
        except asyncio.CancelledError:  # raised by the watcher's sleep when the ticks run out
            pass

    errors = []
    monkeypatch.setattr(main.logger, "error", lambda message, *a, **k: errors.append(str(message)))
    asyncio.run(drive())
    assert not errors, errors[:3]
    last = broker.ticks[-1][0]
    for pos in list(broker.positions.values()):  # as the Lab does: what is still open ends at the last price
        broker.now = last
        broker._close(pos, pos.volume, broker.bid if pos.type == 0 else broker.ask, broker.DEAL_REASON_EXPERT)
        broker.closed[-1]["reason"] = "END_OF_DATA"
    return sorted(broker.closed, key=lambda r: (r["opened"], r["layer"]))
