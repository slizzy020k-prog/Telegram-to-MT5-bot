"""Trading Central FX | Elite VIP: its own signal formats through the real handlers and a fake broker."""

import pytest

import config
import entry_gate
import main
import mt5_executor
import tcfx_channel
from tests.test_instrument_matrix import rig  # noqa: F401  (fixture)

CHAT = -1002439412709
BTC_BUY = "Buy Limit BTCUSD @ 46400\n\nTP #1: 50000\n\n—\n\nSL: 45400"
GOLD_SELL = ("I have 1 low lotsize zone.\n\nSell Limit XAUUSD @ 3700 (3699.75)\n\nTP #1: 3600\n\n—\n\n"
             "SL: 3710 (3710.25)")
GOLD_SELL_2 = ("USE LOW LOTSIZE\n\nSell Limit XAUUSD @ 3695 (3694.75)\n\nTP #1: 3600\n\n—\n\n"
               "SL: 3705 (3705.25)")
GOLD_BUY = "Buy Limit XAUUSD @ 3626 (3626.25)\n\nTP #1: 3636\n\nTP #2: 3800\n\n—\n\nSL: 3616 (3615.75)"
BTC_SELL = "Sell Limit BTCUSD @ 48250\n\nTP #1: 39000\n\n—\n\nSL: 49000"
FIVE = [(BTC_BUY, "BTCUSD", "BUY", 46400, 45400, [50000], 47000),
        (GOLD_SELL, "XAUUSD.s", "SELL", 3700, 3710, [3600], 3680),
        (GOLD_SELL_2, "XAUUSD.s", "SELL", 3695, 3705, [3600], 3680),
        (GOLD_BUY, "XAUUSD.s", "BUY", 3626, 3616, [3636, 3800], 3630),
        (BTC_SELL, "BTCUSD", "SELL", 48250, 49000, [39000], 47000)]
RANGES = [("BUY LIMIT XAUUSD @ 3620-3626\n\nTP #1: 3636\nTP #2: 3800\n\nSL: 3610", "XAUUSD.s", 3630),
          ("SELL LIMIT XAUUSD @ 3695-3700\n\nTP #1: 3600\n\nSL: 3710", "XAUUSD.s", 3680),
          ("BTCUSD BUY LIMIT\n\nENTRY ZONE: 46000-46400\n\nTP #1: 50000\n\nSL: 45400", "BTCUSD", 47000)]


@pytest.fixture(autouse=True)
def shipped_policy(monkeypatch, tmp_path):
    real = tcfx_channel.status_path
    monkeypatch.setattr(tcfx_channel, "status_path",
                        lambda folder=None: real(folder) if folder else tmp_path / tcfx_channel.STATUS_FILE)
    # Older tests switch channel breakeven on for the whole run; the shipped setting is off.
    monkeypatch.setattr(config, "CHANNEL_BREAKEVEN_ENABLED", False)
    # The shipped mode for other channels; this channel must keep its own levels anyway.
    monkeypatch.setattr(config, "DYNAMIC_SLTP_MODE", "ADAPTIVE")
    # Some older tests switch these off for the rest of the run; the shipped setting is on.
    for module in (config, mt5_executor, main):
        for name in ("STAGED_MARKET_ENTRY", "SINGLE_PRICE_CONSOLIDATE_ORDERS"):
            monkeypatch.setattr(module, name, True, raising=False)


def orders(rig, symbol):
    return sorted(rig.broker.orders_get(symbol=symbol), key=lambda o: o.price_open)


@pytest.mark.parametrize("text, symbol, side, entry, sl, targets, market", FIVE)
def test_reading_the_five_signals(text, symbol, side, entry, sl, targets, market):
    signal = tcfx_channel.read_signal(text)
    assert (signal["side"], signal["use_entry"], signal["use_sl"], signal["targets"]) == (side, entry, sl, targets)
    assert signal["zone"] is None and not signal["error"] and signal["used"] == "PRIMARY"
    assert signal["low_lot"] == ("LOTSIZE" in text.upper())


@pytest.mark.asyncio
@pytest.mark.parametrize("text, symbol, side, entry, sl, targets, market", FIVE)
async def test_one_price_is_one_limit_order_at_that_price(rig, text, symbol, side, entry, sl, targets, market):
    rig.broker.price(symbol, market)
    await rig.send(500, text, chat=CHAT)
    (order,) = orders(rig, symbol)
    assert order.price_open == entry and order.sl == sl and not rig.positions(symbol)
    assert order.type == (2 if side == "BUY" else 3)
    assert abs(order.tp - targets[0]) <= (50 if symbol == "BTCUSD" else 0.5)  # the usual TP front-run
    stored = main.state_mgr.get_signal(500, chat_id=CHAT)
    assert stored["tp_levels"]["TP1"] == targets[0]
    status = tcfx_channel.read_status()
    assert status["decision"] == "Order placed" and status["layers"] == 1 and status["permitted"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("text, symbol, market", RANGES)
async def test_a_stated_range_uses_limit_layers_inside_the_cap(rig, text, symbol, market):
    rig.broker.price(symbol, market)
    await rig.send(500, text, chat=CHAT)
    placed = orders(rig, symbol)
    assert 1 < len(placed) <= 4 and not rig.positions(symbol)
    assert sum(o.volume_current for o in placed) <= tcfx_channel.read_status()["permitted"] + 1e-9


@pytest.mark.asyncio
async def test_the_alternative_price_is_used_only_when_chosen(rig, monkeypatch):
    monkeypatch.setattr(config, "TCFX_PRICE_SELECTION", "ALTERNATIVE")
    rig.broker.price("XAUUSD.s", 3680)
    await rig.send(500, GOLD_SELL, chat=CHAT)
    (order,) = orders(rig, "XAUUSD.s")
    assert (order.price_open, order.sl) == (3699.75, 3710.25)


@pytest.mark.asyncio
async def test_missed_entry_places_nothing(rig):
    rig.broker.price("XAUUSD.s", 3610)  # already below the buy limit
    await rig.send(500, GOLD_BUY, chat=CHAT)
    assert not rig.broker.entries() and main.state_mgr.get_signal(500, chat_id=CHAT) is None
    assert tcfx_channel.read_status()["decision"] != "Order placed"


@pytest.mark.asyncio
async def test_the_cap_applies_even_when_switched_off_and_without_a_balance(rig, monkeypatch):
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", False)
    monkeypatch.setattr(config, "BASE_LAYER_LOTS", [5.0, 5.0, 5.0, 5.0])
    rig.broker.price("XAUUSD.s", 3680)
    await rig.send(500, GOLD_SELL, chat=CHAT)
    assert sum(o.volume_current for o in orders(rig, "XAUUSD.s")) < 5.0
    rig.broker.balance = 0.0
    rig.broker.price("BTCUSD", 47000)
    await rig.send(501, BTC_BUY, chat=CHAT)
    assert not orders(rig, "BTCUSD")


@pytest.mark.asyncio
async def test_low_lot_reduces_only_when_configured_and_never_below_the_minimum(rig, monkeypatch):
    monkeypatch.setattr(config, "BASE_LAYER_LOTS", [0.04, 0.04, 0.04, 0.04])
    monkeypatch.setattr(config, "AUTO_ADJUST_LOTS_TO_BALANCE", False)
    monkeypatch.setattr(config, "TCFX_LOW_LOT_MULTIPLIER", 0.5)
    rig.broker.price("XAUUSD.s", 3680)
    await rig.send(500, GOLD_SELL, chat=CHAT)
    assert [o.volume_current for o in orders(rig, "XAUUSD.s")] == [0.02]
    monkeypatch.setattr(config, "TCFX_LOW_LOT_MULTIPLIER", 0.1)
    await rig.send(501, GOLD_SELL_2, chat=CHAT)
    assert len(orders(rig, "XAUUSD.s")) == 1


@pytest.mark.asyncio
async def test_edits_do_not_duplicate_and_follow_the_range_rules(rig):
    single = "BUY LIMIT XAUUSD @ 3626\nTP #1: 3636\nTP #2: 3800\nSL: 3616"
    zone = single.replace("@ 3626", "@ 3620-3626")
    rig.broker.price("XAUUSD.s", 3630)
    await rig.send(500, single, chat=CHAT)
    first = orders(rig, "XAUUSD.s")[0].ticket
    await rig.send(500, single + "\n", chat=CHAT, edited=True)
    assert len(orders(rig, "XAUUSD.s")) == 1
    await rig.send(500, zone, chat=CHAT, edited=True)
    placed = orders(rig, "XAUUSD.s")
    assert 1 < len(placed) <= 4 and first in {o.ticket for o in placed} and not rig.positions("XAUUSD.s")
    await rig.send(500, single.replace("@ 3626", "@ 3624"), chat=CHAT, edited=True)
    (order,) = orders(rig, "XAUUSD.s")
    assert order.price_open == 3624
    await rig.send(500, "SELL LIMIT XAUUSD @ 3700\nTP #1: 3600\nSL: 3710", chat=CHAT, edited=True)
    assert [(o.type, o.price_open) for o in orders(rig, "XAUUSD.s")] == [(2, 3624)]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Gold buy now!", "I have 1 low lotsize zone.", "BUY XAUUSD 3626",
                                  "Buy Limit XAUUSD @ 3626\nTP #1: 3600\nSL: 3616",
                                  "Buy Limit US30 @ 45000\nTP #1: 46000\nSL: 44000"])
async def test_anything_else_never_opens_a_trade(rig, text):
    await rig.send(500, text, chat=CHAT)
    assert not rig.broker.entries()


@pytest.mark.asyncio
async def test_filled_order_is_managed_and_channel_breakeven_is_ignored(rig):
    rig.broker.price("XAUUSD.s", 3630)
    await rig.send(500, GOLD_BUY, chat=CHAT)
    (order,) = orders(rig, "XAUUSD.s")
    rig.broker.price("XAUUSD.s", 3625.8)
    rig.broker.fill(order.ticket)
    await rig.tick()
    rig.broker.price("XAUUSD.s", 3628)
    await rig.send(501, "Move to breakeven", chat=CHAT)
    (position,) = rig.positions("XAUUSD.s")
    assert position.sl == 3616
    rig.broker.price("XAUUSD.s", 3635)  # +90 strategy pips (past +80p swing BE)
    await rig.tick()
    (position,) = rig.positions("XAUUSD.s")
    assert position.sl >= 3626


def test_dashboard_shows_the_channel_rules_and_last_decision(tmp_path):
    from types import SimpleNamespace

    from dashboard.pages import PagesMixin
    from dashboard.settings_store import SettingsStore

    (tmp_path / ".env").write_text("CHANNEL_IDS=-2439412709\n", encoding="utf-8")
    store = SettingsStore(tmp_path)
    assert store.channel_ids() == [str(CHAT)]
    (tmp_path / tcfx_channel.STATUS_FILE).write_text('{"decision": "Order placed", "layers": 1}', encoding="utf-8")
    screen = SimpleNamespace(controller=SimpleNamespace(store=store, channel_ids=store.channel_ids,
                                                        channel_enabled=lambda _: True))
    lines = PagesMixin.tcfx_lines(screen)
    assert tcfx_channel.NAME in lines[0] and "limit orders only" in lines[0]
    assert "Order placed" in lines[3] and "layers 1" in lines[3]


@pytest.mark.asyncio
async def test_other_channels_keep_the_configured_stop_mode(rig):
    rig.broker.price("XAUUSD.s", 3680)
    text = "Sell Limit XAUUSD @ 3700\nTP1 3600\nSL 3710"
    await rig.send(500, text)  # the ordinary test channel
    await rig.send(501, text.replace("3700", "3701").replace("3710", "3711"), chat=CHAT)
    stops = {o.price_open > 3700.9: o.sl for o in orders(rig, "XAUUSD.s")}
    assert stops[True] == 3711  # this channel: exactly as stated
    assert stops[False] != 3710  # ADAPTIVE still scales the other channel


@pytest.mark.parametrize("chat", [-2439412709, -1002439412709, "-2439412709", "-1002439412709"])
def test_both_forms_of_the_channel_id_are_recognised(chat):
    assert tcfx_channel.is_channel(chat)


USER_CAP_SETTINGS = ("ENFORCE_HIGH_RISK_LOT_CAP", "AUTO_ADJUST_LOTS_TO_BALANCE", "LOT_CAP_INCLUDE_PENDING",
                     "CAP_TRADES_TO_LOT_CAP", "STAGED_MARKET_ENTRY", "SINGLE_PRICE_CONSOLIDATE_ORDERS")


@pytest.mark.asyncio
@pytest.mark.parametrize("multiplier", [None, 0.5])
@pytest.mark.parametrize("text", [GOLD_SELL, RANGES[1][0], "USE LOW LOTSIZE\n" + RANGES[1][0]])
async def test_automatic_lot_sizing_and_the_cap_decide_every_size(rig, monkeypatch, text, multiplier):
    for name in USER_CAP_SETTINGS:
        monkeypatch.setattr(config, name, True)
    monkeypatch.setattr(config, "BASE_LAYER_LOTS", [5.0, 5.0, 5.0, 5.0])  # ignored by automatic sizing
    monkeypatch.setattr(config, "TCFX_LOW_LOT_MULTIPLIER", multiplier)
    rig.broker.balance = 1000.0
    rig.broker.price("XAUUSD.s", 3680)
    cap = rig.ex.get_risk_exposure_status()["high_risk_lots"]
    total = lambda: round(sum(o.volume_current for o in orders(rig, "XAUUSD.s")), 2)
    for msg_id in range(500, 540):  # keep signalling until nothing more fits
        await rig.send(msg_id, text.replace("3700", str(3700 + msg_id - 500)).replace("3710", "3790"), chat=CHAT)
        assert total() <= cap + 1e-9
    assert 0 < total() and max(o.volume_current for o in orders(rig, "XAUUSD.s")) < 5.0


async def cancel_then_reactivate(rig, text, chat):
    await rig.send(500, text, chat=chat)
    await rig.send(501, "cancel pending", chat=chat, reply_to=500)
    assert not orders(rig, "XAUUSD.s")


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [CHAT, -1001234567890])
async def test_reactivating_a_single_price_signal_places_one_order(rig, chat):
    rig.broker.price("XAUUSD.s", 3680)
    await cancel_then_reactivate(rig, "Sell Limit XAUUSD @ 3700\nTP1 3600\nSL 3710", chat)
    await rig.send(502, "Active", chat=chat, reply_to=500)
    assert len(orders(rig, "XAUUSD.s")) == 1 and not rig.positions("XAUUSD.s")
    await rig.send(503, "Active", chat=chat, reply_to=500)  # already live: nothing is added
    assert len(orders(rig, "XAUUSD.s")) == 1


@pytest.mark.asyncio
async def test_reactivating_a_market_signal_opens_one_position(rig, monkeypatch):
    monkeypatch.setattr(main, "STAGED_MARKET_ENTRY", True)
    rig.broker.price("XAUUSD.s", 3600)
    await rig.send(500, "BUY XAUUSD NOW\nSL 3590\nTP1 3620")
    assert len(rig.positions("XAUUSD.s")) == 1
    main.state_mgr.update_signal(500, {"status": "CANCELLED", "market_tickets": [], "pending_tickets": [],
                                       "layers": {}}, chat_id=-1001234567890)
    before = len(rig.broker.entries())
    await rig.send(502, "Active", reply_to=500)
    assert len(rig.broker.entries()) == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["paused", "disabled"])
async def test_reactivation_respects_pause_and_channel_switch(rig, switch):
    rig.broker.price("XAUUSD.s", 3680)
    await cancel_then_reactivate(rig, GOLD_SELL, CHAT)
    if switch == "paused":
        entry_gate.set_paused(True)
    else:
        entry_gate.set_disabled_chats([CHAT])
    try:
        await rig.send(502, "Active", chat=CHAT, reply_to=500)
    finally:
        entry_gate.set_disabled_chats([])
        entry_gate.set_paused(False)
    assert not orders(rig, "XAUUSD.s") and not rig.positions("XAUUSD.s")


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [CHAT, -1001234567890])
@pytest.mark.parametrize("done", [{"status": "CLOSED"}, {"status": "FULL_CLOSED"}, {"status": "INVALIDATED_TP1"},
                                  {"status": "ABORTED_PRICE_GUARD"}, {"status": "CANCELLED", "tp1_reached": True}])
async def test_a_completed_signal_is_never_reopened(rig, chat, done):
    rig.broker.price("XAUUSD.s", 3680)
    await cancel_then_reactivate(rig, "Sell Limit XAUUSD @ 3700\nTP1 3600\nSL 3710", chat)
    main.state_mgr.update_signal(500, done, chat_id=chat)
    await rig.send(502, "Active", chat=chat, reply_to=500)
    assert not orders(rig, "XAUUSD.s") and not rig.positions("XAUUSD.s")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Sell Limit XAUUSD @ 3700\nTP1 3600\nSL 3710",
                                  "SELL XAUUSD 3695-3700\nTP1 3600\nSL 3710"])
async def test_adaptive_reactivation_reuses_the_stored_stop(rig, text):
    rig.broker.price("XAUUSD.s", 3680)
    await rig.send(500, text)
    first = {(o.sl, o.tp) for o in orders(rig, "XAUUSD.s")}
    count = len(orders(rig, "XAUUSD.s"))
    for n in (1, 2):  # repeatedly: no drift
        await rig.send(500 + 10 * n, "cancel pending", reply_to=500)
        await rig.send(501 + 10 * n, "Active", reply_to=500)
        again = orders(rig, "XAUUSD.s")
        assert len(again) == count and {o.sl for o in again} == {sl for sl, _ in first}


@pytest.mark.asyncio
@pytest.mark.parametrize("tightened, placed", [(3705.0, 1), (3699.0, 0)])
async def test_a_tightened_stop_is_never_loosened(rig, tightened, placed):
    chat = -1001234567890
    rig.broker.price("XAUUSD.s", 3680)
    await cancel_then_reactivate(rig, "Sell Limit XAUUSD @ 3700\nTP1 3600\nSL 3710", chat)
    main.state_mgr.update_signal(500, {"runner_sl_floor": tightened}, chat_id=chat)
    await rig.send(502, "Active", reply_to=500)
    assert [o.sl for o in orders(rig, "XAUUSD.s")] == [tightened] * placed


@pytest.mark.parametrize("text, symbol, side, entry, sl, targets, market", FIVE)
def test_strategy_lab_reads_and_places_this_channels_signals(text, symbol, side, entry, sl, targets, market):
    from dashboard import strategy as lab

    steps = [lab.Step(t, market, market, market, market, 0.2) for t in (1000.0, 1010.0, 1020.0)]
    rows = [{"time": 1000.0, "text": text, "provider": tcfx_channel.NAME}]
    (signal,), notes = lab.replay(steps, rows, lab.test_settings({"DYNAMIC_SLTP_MODE": "ADAPTIVE"}), lab.Costs())
    (layer,) = signal.layers
    assert (signal.side, layer.kind, layer.price, layer.initial_sl) == (side, "limit", entry, sl)
    assert abs(layer.tp - targets[0]) <= (50 if symbol == "BTCUSD" else 0.5)


def test_strategy_lab_skips_a_missed_entry():
    from dashboard import strategy as lab

    steps = [lab.Step(t, 3610.0, 3610.0, 3610.0, 3610.0, 0.2) for t in (1000.0, 1010.0)]
    rows = [{"time": 1000.0, "text": GOLD_BUY, "provider": "Trading Central FX"}]
    signals, notes = lab.replay(steps, rows, lab.test_settings({}), lab.Costs())
    assert not signals and any("already past" in n for n in notes)


def test_tcfx_uses_isolated_h1_swing_atr_and_tp_lift(rig):
    """Trading Central FX uses H1 swing ATR (80p BE, 140p->50p trail, TP lift) without affecting other channels."""
    import dynamic_risk

    tcfx_pol = rig.ex._get_dynamic_risk_policy("XAUUSD.s", chat_id=CHAT)
    other_pol = rig.ex._get_dynamic_risk_policy("XAUUSD.s", chat_id=-1001234567890)

    assert tcfx_pol.trail_timeframe == "H1"
    assert tcfx_pol.auto_be_enabled is True
    assert tcfx_pol.auto_be_pips == pytest.approx(80.0)
    assert tcfx_pol.auto_be_offset_pips == pytest.approx(15.0)
    assert tcfx_pol.trail_min_activation_dollars == pytest.approx(8.0)
    assert tcfx_pol.tp_trail_enabled is True
    assert tcfx_pol.tp_lift_atr_mult == pytest.approx(1.0)
    assert tcfx_pol.tp_lift_progress_pct == pytest.approx(0.15)

    # Verify swing trail curve 140p -> 120p -> 100p -> 80p -> 65p -> 50p
    for mfe, exp_dist in [(8.0, 14.0), (20.0, 12.0), (35.0, 10.0), (50.0, 8.0), (75.0, 6.5), (100.0, 5.0)]:
        step = dynamic_risk.compute_dynamic_atr_trail_stop(
            "BUY", 3600.0, 3600.0 + mfe, 3600.0 + mfe, 3580.0, 12.0, tcfx_pol, 2,
            auto_be_threshold=8.0, auto_be_offset=1.5,
        )
        assert step["trail_dist"] == pytest.approx(exp_dist, abs=0.02)

    # Other channels remain untouched on config defaults
    assert other_pol.trail_timeframe != "H1"
    assert other_pol.trail_min_activation_dollars != pytest.approx(8.0)
