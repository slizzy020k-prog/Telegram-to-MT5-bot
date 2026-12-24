"""Every instrument through the real handlers, reconciler and ATR engine against a fake broker."""

from types import SimpleNamespace

import pytest

import config
import entry_gate
import main
import mt5_executor
import us30_channel
from state_manager import StateManager
from tests.fake_broker import DIGITS, PIP, FakeBroker
from trade_ledger import TradeLedger

CHAT, US30_CHAT = -1001234567890, -1001209897023
ENTRY = {"XAUUSD.s": 3600.0, "BTCUSD": 98000.0, "BTCXAU": 13.0, "DJ30.r": 45000.0}
NAME = {"XAUUSD.s": "XAUUSD", "BTCUSD": "BTCUSD", "BTCXAU": "BTCXAU"}
ZONED = [("XAUUSD.s", "BUY"), ("XAUUSD.s", "SELL"), ("BTCUSD", "BUY"), ("BTCUSD", "SELL"),
         ("BTCXAU", "BUY"), ("BTCXAU", "SELL")]
# The requested trading policy.
SETTINGS = {
    "BTCXAU_TRADING_ENABLED": True, "DYNAMIC_ATR_AUTO_BE_ENABLED": True, "DYNAMIC_ATR_AUTO_BE_PIPS": 40.0,
    "DYNAMIC_ATR_AUTO_BE_OFFSET_PIPS": 0.0, "BE_AFTER_TP1": False, "DYNAMIC_ATR_BE_LOCK_ENABLED": False,
    "DYNAMIC_ATR_TP_LIFT_ALL_LAYERS": True, "DYNAMIC_ATR_TP_LIFT_PROGRESS_PCT": 0.35,
    "DYNAMIC_ATR_TP1_LIFT_MIN_PROGRESS_PCT": 0.25, "ENFORCE_HIGH_RISK_LOT_CAP": True,
    "BANK_ALL_AT_TP1": False, "BANK_SINGLE_LAYER_AT_TP1": False,
}


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.path, self.monkeypatch = tmp_path, monkeypatch
        self.broker = FakeBroker(balance=10_000.0)
        monkeypatch.setattr(mt5_executor, "mt5", self.broker)
        for name, value in SETTINGS.items():
            monkeypatch.setattr(config, name, value)
        monkeypatch.setattr(main, "trade_ledger", TradeLedger(tmp_path / "ledger.jsonl"))
        monkeypatch.setattr(main, "_us30_state", us30_channel.US30ChannelState(tmp_path / "us30.json"))
        monkeypatch.setattr(main, "_us30_atr_states", {})

        async def quiet(*_, **__):
            pass

        monkeypatch.setattr(main, "notify_saved_messages", quiet)
        for symbol, price in ENTRY.items():
            self.broker.price(symbol, price)
        self.restart()

    def restart(self):
        """A new process: state is read back from disk, the broker keeps its orders."""
        self.ex = mt5_executor.MT5Executor(dry_run=False)
        assert self.ex.connect()
        self.ex.get_atr = lambda symbol, *a, **k: 44 * PIP[self.ex.resolve_symbol(symbol)]  # as the real one does
        self.monkeypatch.setattr(main, "executor", self.ex)
        self.monkeypatch.setattr(main, "state_mgr", StateManager(self.path / "state.json"))
        self.monkeypatch.setattr(main, "_us30_state", us30_channel.US30ChannelState(self.path / "us30.json"))
        self.monkeypatch.setattr(main, "_us30_atr_states", {})

    async def send(self, msg_id, text, chat=CHAT, edited=False, reply_to=None):
        main._recent_messages.clear()
        main._recent_message_texts.clear()

        async def reply(*_):
            pass

        message = SimpleNamespace(id=msg_id, message=text, date=None, reply_to=None, reply_to_msg_id=reply_to,
                                  forward=None, out=False)
        event = SimpleNamespace(chat_id=chat, is_reply=reply_to is not None, message=message, reply=reply)
        await (main.handle_message_edited if edited else main.handle_new_message)(event)

    async def tick(self):
        """One pass of the watcher loop."""
        signals = main.state_mgr.get_active_signals()
        if signals:
            await main._reconcile_live_mt5_signals(signals)
        for msg_id, signal in main.state_mgr.get_active_signals():
            if signal.get("status") == "RUNNER_ACTIVE":
                await main._process_runner_active_tick(msg_id, signal)
            else:
                await main._process_pre_tp1_or_backstop_tick(msg_id, signal)
        await main._process_us30_oco_tick()

    def positions(self, symbol):
        return list(self.broker.positions_get(symbol=symbol))

    def move(self, symbol, direction, pips):
        sign = 1 if direction == "BUY" else -1
        bid = ENTRY[symbol] + sign * pips * PIP[symbol]
        if direction == "SELL":
            bid -= 2 * PIP[symbol]  # the ask is what closes a sell
        self.broker.price(symbol, bid)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    entry_gate.set_paused(False)
    entry_gate.set_disabled_chats([])
    yield Rig(tmp_path, monkeypatch)
    entry_gate.set_paused(False)


def level(symbol, direction, pips):
    value = ENTRY[symbol] + (1 if direction == "BUY" else -1) * pips * PIP[symbol]
    return f"{value:.{5 if symbol == 'BTCXAU' else 2}f}"


def zone_signal(symbol, direction, sl=-150, named=True):
    lines = [f"{NAME[symbol] + ' ' if named else ''}{direction} {level(symbol, direction, 0)}-"
             f"{level(symbol, direction, -20)}", f"SL {level(symbol, direction, sl)}"]
    lines += [f"TP{i} {level(symbol, direction, 100 * i)}" for i in (1, 2, 3)]
    return "\n".join(lines)


def better(direction, new, old):
    return new >= old - 1e-9 if direction == "BUY" else new <= old + 1e-9


async def open_all_layers(rig, symbol, direction, msg_id=100):
    await rig.send(msg_id, zone_signal(symbol, direction))
    pending = [o.ticket for o in rig.broker.orders_get(symbol=symbol)]
    assert pending and rig.positions(symbol), "expected an immediate layer and pending layers"
    rig.move(symbol, direction, -21)
    for ticket in pending:
        rig.broker.fill(ticket)
    rig.move(symbol, direction, 0)
    await rig.tick()
    return rig.positions(symbol)


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol,direction", ZONED)
async def test_entry_fill_breakeven_trailing_and_tp_lift(rig, symbol, direction):
    held = await open_all_layers(rig, symbol, direction)
    assert len(held) == 4 and {p.type for p in held} == {0 if direction == "BUY" else 1}
    lots = sum(p.volume for p in held)
    assert lots <= rig.ex.get_risk_exposure_status()["high_risk_lots"] + 1e-9
    original = {p.ticket: (p.sl, p.tp) for p in held}

    rig.move(symbol, direction, 25)
    await rig.tick()
    sign = 1 if direction == "BUY" else -1
    close = rig.broker.quotes[symbol].bid if direction == "BUY" else rig.broker.quotes[symbol].ask
    below = [p for p in rig.positions(symbol) if sign * (close - p.price_open) / PIP[symbol] < 39.9]
    assert below and all(p.sl == original[p.ticket][0] for p in below)

    rig.move(symbol, direction, 72)  # every layer, including the deepest, is at least +40
    await rig.tick()
    for p in rig.positions(symbol):
        assert better(direction, p.sl, p.price_open), (p.ticket, p.sl, p.price_open)

    lifted = {p.ticket: p.tp for p in rig.positions(symbol)}
    assert any(lifted[t] != original[t][1] and better(direction, lifted[t], original[t][1]) for t in lifted)

    best = {p.ticket: p.sl for p in rig.positions(symbol)}
    for pips in (90, 45, 80, 30):
        rig.move(symbol, direction, pips)
        await rig.tick()
        for p in rig.positions(symbol):
            assert better(direction, p.sl, best[p.ticket]), "a stop moved backwards"
            best[p.ticket] = p.sl


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol,direction", ZONED)
async def test_restart_duplicates_and_edits(rig, symbol, direction):
    await rig.send(100, zone_signal(symbol, direction))
    orders, held = len(rig.broker.orders), len(rig.broker.positions)
    sent = len(rig.broker.entries())
    await rig.send(100, zone_signal(symbol, direction))
    assert len(rig.broker.entries()) == sent, "the same message opened twice"

    rig.restart()
    await rig.tick()
    await rig.send(100, zone_signal(symbol, direction))
    assert (len(rig.broker.orders), len(rig.broker.positions)) == (orders, held)
    assert len(rig.broker.entries()) == sent

    await rig.send(100, zone_signal(symbol, direction, sl=-140), edited=True)
    assert len(rig.broker.entries()) == sent, "an edit added orders"
    expected = float(level(symbol, direction, -140))
    stops = [p.sl for p in rig.broker.positions.values()] + [o.sl for o in rig.broker.orders.values()]
    assert stops == pytest.approx([expected] * len(stops), abs=PIP[symbol] / 10)

    rig.move(symbol, direction, 72)
    await rig.tick()
    assert all(better(direction, p.sl, p.price_open) for p in rig.positions(symbol))


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol,direction", ZONED)
async def test_pause_blocks_entries_only_and_skipped_signals_stay_skipped(rig, symbol, direction):
    await open_all_layers(rig, symbol, direction)
    sent = len(rig.broker.entries())
    entry_gate.set_paused(True)
    await rig.send(101, zone_signal(symbol, direction, sl=-160))
    assert len(rig.broker.entries()) == sent
    rig.move(symbol, direction, 72)
    await rig.tick()
    assert all(better(direction, p.sl, p.price_open) for p in rig.positions(symbol)), "management stopped"
    entry_gate.set_paused(False)
    rig.restart()
    await rig.send(101, zone_signal(symbol, direction, sl=-160), edited=True)
    await rig.send(101, zone_signal(symbol, direction, sl=-160))
    assert len(rig.broker.entries()) == sent


def us30_signal(direction, msg_entry=45050):
    """The channel always sends both stops; the price then picks which one fills."""
    return ("Cronos Markets data:\nSELL STOP\nEntry: 44950\nSL: 45130\nTP: 44850\n\n"
            "BUY STOP\nEntry: 45050\nSL: 44870\nTP: 45150\n")


async def open_us30(rig, direction):
    rig.broker.price("DJ30.r", 45000)
    await rig.send(500, us30_signal(direction), chat=US30_CHAT)
    orders = {o.type: o.ticket for o in rig.broker.orders_get(symbol="DJ30.r")}
    assert len(orders) == 2
    entry = 45050 if direction == "BUY" else 44950
    ENTRY["DJ30.r"] = entry
    rig.move("DJ30.r", direction, 0)
    rig.broker.fill(orders[4 if direction == "BUY" else 5])
    await rig.tick()
    return rig.positions("DJ30.r")


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["BUY", "SELL"])
async def test_us30_fill_oco_breakeven_trailing_restart_and_pause(rig, direction):
    (position,) = await open_us30(rig, direction)
    assert not rig.broker.orders, "the opposite stop was not cancelled"
    first_sl, first_tp, sent = position.sl, position.tp, len(rig.broker.entries())
    rig.move("DJ30.r", direction, 25)
    await rig.tick()
    assert position.sl == first_sl
    entry_gate.set_paused(True)
    rig.move("DJ30.r", direction, 72)
    await rig.tick()
    assert better(direction, position.sl, position.price_open)
    assert position.tp != first_tp and better(direction, position.tp, first_tp)
    entry_gate.set_paused(False)

    best = position.sl
    rig.restart()
    for pips in (90, 45, 80):
        rig.move("DJ30.r", direction, pips)
        await rig.tick()
        assert better(direction, position.sl, best)
        best = position.sl
    await rig.send(500, us30_signal(direction), chat=US30_CHAT)
    await rig.send(500, us30_signal(direction), chat=US30_CHAT, edited=True)
    assert len(rig.broker.entries()) == sent


@pytest.mark.asyncio
async def test_us30_paused_signal_places_nothing_and_stays_skipped(rig):
    entry_gate.set_paused(True)
    await rig.send(600, us30_signal("BUY"), chat=US30_CHAT)
    entry_gate.set_paused(False)
    rig.restart()
    await rig.send(600, us30_signal("BUY"), chat=US30_CHAT, edited=True)
    assert not rig.broker.entries()


@pytest.mark.asyncio
async def test_all_four_instruments_are_managed_independently(rig):
    for n, symbol in enumerate(("XAUUSD.s", "BTCUSD", "BTCXAU")):
        await open_all_layers(rig, symbol, "BUY", msg_id=200 + n)
    await open_us30(rig, "BUY")
    stops = {p.ticket: p.sl for p in rig.broker.positions.values()}
    moved = []
    for symbol in ("XAUUSD.s", "BTCUSD", "BTCXAU", "DJ30.r"):
        rig.move(symbol, "BUY", 72)
        await rig.tick()
        moved.append(symbol)
        for p in rig.broker.positions.values():
            if p.symbol in moved:
                assert p.sl >= p.price_open, (symbol, p.symbol, p.sl)
            else:
                assert p.sl == stops[p.ticket], f"{symbol} moved {p.symbol}'s stop"
    notes = rig.ex.position_telemetry
    assert set(notes) == set(rig.broker.positions)
    assert all(n["breakeven"] == "Stop at or beyond entry" and n["modified_at"] for n in notes.values())


# -- BTCXAU follow-ups -------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["reply", "channel"])
async def test_nameless_btcxau_follow_up_moves_only_btcxau(rig, how):
    await open_all_layers(rig, "BTCXAU", "BUY")
    await rig.send(101, "SL 12.98800", reply_to=100 if how == "reply" else None)
    assert [p.sl for p in rig.positions("BTCXAU")] == pytest.approx([12.988] * 4)
    assert all(r.get("symbol") != "XAUUSD.s" for r in rig.broker.requests)


@pytest.mark.asyncio
async def test_edit_without_the_name_stays_btcxau(rig):
    await rig.send(100, zone_signal("BTCXAU", "BUY"))
    sent = len(rig.broker.entries())
    await rig.send(100, zone_signal("BTCXAU", "BUY", sl=-140, named=False), edited=True)
    assert len(rig.broker.entries()) == sent
    assert [p.sl for p in rig.positions("BTCXAU")] == pytest.approx([12.986] * len(rig.positions("BTCXAU")))


@pytest.mark.asyncio
async def test_unclear_commands_are_not_given_to_gold(rig):
    await open_all_layers(rig, "XAUUSD.s", "BUY", msg_id=100)
    await open_all_layers(rig, "BTCXAU", "BUY", msg_id=200)
    before = len(rig.broker.requests)
    for text in ("close now", "SL 12.98800"):
        await rig.send(300, text)
    assert len(rig.broker.requests) == before
    await rig.send(301, "XAUUSD close now")
    assert not rig.positions("XAUUSD.s") and len(rig.positions("BTCXAU")) == 4
    await rig.send(302, "close now", reply_to=200)
    assert not rig.positions("BTCXAU")


@pytest.mark.asyncio
async def test_channel_context_never_opens_a_trade(rig, monkeypatch):
    await open_all_layers(rig, "BTCXAU", "BUY")
    sent = len(rig.broker.entries())
    await rig.send(101, "BUY 13.00000-12.99000\nSL 12.97000\nTP1 13.02000")
    assert len(rig.broker.entries()) == sent
    before = [p.sl for p in rig.positions("BTCXAU")]
    await rig.send(102, "SL 12.99000", chat=-100999)  # another channel
    monkeypatch.setattr(config, "BTCXAU_TRADING_ENABLED", False)
    await rig.send(103, "SL 12.98800", reply_to=100)
    assert [p.sl for p in rig.positions("BTCXAU")] == before


# -- margin -----------------------------------------------------------------

@pytest.mark.real_margin
@pytest.mark.parametrize("symbol", list(PIP))
def test_orders_that_do_not_fit_free_margin_are_rejected_unchanged(rig, symbol):
    entry, pip = ENTRY[symbol], PIP[symbol]
    low = round(entry - 100 * pip, DIGITS[symbol])
    rig.broker.margin_free = 35.0  # 1000 per lot: 0.03 lots in all
    assert rig.ex.place_limit_order(symbol, "BUY", low, lot=0.02)
    assert rig.ex.place_limit_order(symbol, "BUY", round(low - 50 * pip, DIGITS[symbol]), lot=0.02) is None
    assert "insufficient free margin" in rig.ex.last_error and "pending orders need 20.00" in rig.ex.last_error
    assert rig.ex.last_rejection["volume"] == 0.02
    assert rig.ex.execute_market_order(symbol, "BUY", lot=0.01)
    rig.broker.margin_free = 0.0
    assert rig.ex.execute_market_order(symbol, "SELL", lot=0.01) is None


@pytest.mark.real_margin
def test_missing_broker_figures_block_and_us30_stops_count_once(rig, monkeypatch):
    rig.broker.margin_free = 110.0
    assert rig.ex.place_stop_order("DJ30.r", "SELL", 44950, lot=0.1)
    assert rig.ex.place_stop_order("DJ30.r", "BUY", 45050, lot=0.1), "one-cancels-other counted twice"
    monkeypatch.setattr(rig.broker, "order_calc_margin", lambda *a: None)
    assert rig.ex.execute_market_order("XAUUSD.s", "BUY", lot=0.01) is None
    assert "could not calculate" in rig.ex.last_error


def test_shipped_us30_symbol_is_dj30_r(rig):
    from dynamic_risk import read_dynamic_risk_policy

    assert config.US30_SYMBOL == "DJ30.r" and rig.ex.resolve_symbol("DJ30.r") == "DJ30.r"
    assert rig.ex.get_pip_size("DJ30.r") == 1.0
    scaled, base = rig.ex._get_dynamic_risk_policy("DJ30.r"), read_dynamic_risk_policy(config)
    assert scaled.trail_min_dollars == pytest.approx(10 * base.trail_min_dollars)
