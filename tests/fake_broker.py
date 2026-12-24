"""A stateful stand-in for the MetaTrader5 module: orders, positions, fills and margin. Connects to nothing."""

import time
from types import SimpleNamespace

BUY_TYPES = (0, 2, 4)
PIP = {"XAUUSD.s": 0.1, "DJ30.r": 1.0, "BTCUSD": 10.0, "BTCXAU": 0.0001}
DIGITS = {"XAUUSD.s": 2, "DJ30.r": 1, "BTCUSD": 2, "BTCXAU": 5}


class FakeBroker:
    TRADE_ACTION_DEAL, TRADE_ACTION_PENDING, TRADE_ACTION_SLTP = 1, 5, 6
    TRADE_ACTION_MODIFY, TRADE_ACTION_REMOVE = 7, 8
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TYPE_BUY_LIMIT = 0, 1, 2
    ORDER_TYPE_SELL_LIMIT, ORDER_TYPE_BUY_STOP, ORDER_TYPE_SELL_STOP = 3, 4, 5
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1
    TRADE_RETCODE_DONE, TRADE_RETCODE_PLACED, TRADE_RETCODE_INVALID_FILL = 10009, 10008, 10030
    TIMEFRAME_M1, TIMEFRAME_M5 = 1, 5

    def __init__(self, balance=1_000_000.0):
        self.balance, self.margin_free, self.margin_per_lot = balance, balance, 1000.0
        self.positions, self.orders, self.requests = {}, {}, []
        self.quotes = {}
        self._ticket = 1000

    # -- market ------------------------------------------------------------
    def price(self, symbol, bid):
        pip = PIP[symbol]
        self.quotes[symbol] = SimpleNamespace(
            bid=round(bid, DIGITS[symbol]), ask=round(bid + 2 * pip, DIGITS[symbol]), time=int(time.time()),
            time_msc=int(time.time() * 1000), last=bid, volume=1)
        for p in self.positions.values():
            if p.symbol == symbol:
                p.price_current = bid

    def symbol_info_tick(self, symbol):
        return self.quotes.get(symbol)

    def symbol_info(self, symbol):
        if symbol not in PIP:
            return None
        return SimpleNamespace(
            name=symbol, digits=DIGITS[symbol], point=10 ** -DIGITS[symbol], spread=2, trade_stops_level=0,
            trade_freeze_level=0, volume_min=0.01, volume_max=100.0, volume_step=0.01, trade_mode=4,
            filling_mode=3, visible=True, select=True, trade_contract_size=1.0, trade_tick_value=1.0,
            trade_tick_size=10 ** -DIGITS[symbol])

    def symbol_select(self, *_):
        return True

    def symbols_get(self, *_, **__):
        return [self.symbol_info(s) for s in PIP]

    # -- account -----------------------------------------------------------
    def initialize(self, **_):
        return True

    def login(self, *_, **__):
        return True

    def shutdown(self):
        return True

    def last_error(self):
        return (0, "ok")

    def terminal_info(self):
        return SimpleNamespace(connected=True, trade_allowed=True)

    def account_info(self):
        return SimpleNamespace(login=1, server="Fake", balance=self.balance, credit=0.0, equity=self.balance,
                               profit=0.0, margin=0.0, margin_free=self.margin_free, currency="GBP",
                               trade_allowed=True, trade_mode=0)

    def order_calc_margin(self, _side, _symbol, volume, _price):
        return volume * self.margin_per_lot

    # -- orders ------------------------------------------------------------
    def positions_get(self, symbol=None, ticket=None, **_):
        return tuple(p for p in self.positions.values()
                     if (symbol is None or p.symbol == symbol) and (ticket is None or p.ticket == ticket))

    def orders_get(self, symbol=None, ticket=None, **_):
        return tuple(o for o in self.orders.values()
                     if (symbol is None or o.symbol == symbol) and (ticket is None or o.ticket == ticket))

    def history_deals_get(self, *_, **__):
        return ()

    def history_orders_get(self, *_, **__):
        return ()

    def copy_rates_from_pos(self, *_):
        return None

    def order_send(self, request):
        self.requests.append(dict(request))
        action, ticket = request.get("action"), None
        if action == self.TRADE_ACTION_DEAL and not request.get("position"):
            ticket = self._open(request, request["type"], request["price"])
        elif action == self.TRADE_ACTION_DEAL:
            self.positions.pop(request["position"], None)
            ticket = request["position"]
        elif action == self.TRADE_ACTION_PENDING:
            self._ticket += 1
            ticket = self._ticket
            self.orders[ticket] = SimpleNamespace(
                ticket=ticket, symbol=request["symbol"], type=request["type"], price_open=request["price"],
                volume_current=request["volume"], volume_initial=request["volume"], sl=request.get("sl", 0.0),
                tp=request.get("tp", 0.0), magic=request.get("magic"), comment=request.get("comment", ""),
                time_setup=int(time.time()))
        elif action in (self.TRADE_ACTION_SLTP, self.TRADE_ACTION_MODIFY):
            ticket = request.get("position") or request.get("order")
            item = self.positions.get(ticket) or self.orders.get(ticket)
            if item is None:
                return SimpleNamespace(retcode=10013, order=0, deal=0, comment="unknown ticket")
            item.sl, item.tp = request.get("sl", item.sl), request.get("tp", item.tp)
            if action == self.TRADE_ACTION_MODIFY:
                item.price_open = request.get("price", item.price_open)
        elif action == self.TRADE_ACTION_REMOVE:
            ticket = request["order"]
            self.orders.pop(ticket, None)
        return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=ticket, deal=ticket, comment="done",
                               price=request.get("price", 0.0), volume=request.get("volume", 0.0))

    def _open(self, request, order_type, price, ticket=None):
        if ticket is None:
            self._ticket += 1
            ticket = self._ticket
        self.positions[ticket] = SimpleNamespace(
            ticket=ticket, identifier=ticket, symbol=request["symbol"], type=0 if order_type in BUY_TYPES else 1,
            price_open=price, price_current=price, volume=request["volume"], sl=request.get("sl", 0.0),
            tp=request.get("tp", 0.0), magic=request.get("magic"), comment=request.get("comment", ""),
            profit=0.0, swap=0.0, time=int(time.time()))
        return ticket

    def fill(self, ticket):
        o = self.orders.pop(ticket)
        self._open({"symbol": o.symbol, "volume": o.volume_current, "sl": o.sl, "tp": o.tp, "magic": o.magic,
                    "comment": o.comment}, o.type, o.price_open, ticket)

    def entries(self):
        """Requests that added exposure."""
        return [r for r in self.requests if r["action"] in (1, 5) and not r.get("position")]
