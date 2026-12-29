"""BTCXAU parsing and simulated lifecycle, aggregate lot cap, and the four-instrument BE/ATR matrix."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

import config
import dynamic_risk
import main
import price_report
import parser
from mt5_executor import MT5Executor
from parser import ZoneInfo
from trade_ledger import TradeLedger

PIPS = {"XAUUSD.s": 0.10, "DJ30.s": 1.0, "BTCUSD": 10.0, "BTCXAU": 0.0001}
ENTRY = {"XAUUSD.s": 3600.0, "DJ30.s": 50000.0, "BTCUSD": 98000.0, "BTCXAU": 13.0}


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(config, "BTCXAU_TRADING_ENABLED", True)
    monkeypatch.setattr(config, "BTCXAU_SYMBOL", "BTCXAU")


def executor(capital=None):
    ex = MT5Executor(dry_run=True)
    ex.connect()
    ex._dry_run_capital = capital
    return ex


@pytest.mark.parametrize("text", ["BTCXAU BUY NOW", "BTC/XAU BUY NOW", "BTC XAU SELL NOW",
                                  "btcxau sell limit 13.05000\nSL 13.08000\nTP1 13.03000"])
def test_btcxau_is_never_read_as_gold_or_bitcoin_while_disabled(monkeypatch, text):
    monkeypatch.setattr(config, "BTCXAU_TRADING_ENABLED", False)
    assert parser.parse_message(text, log_output=False) is None


def test_btcxau_signals_keep_five_decimals(enabled):
    now = parser.parse_message("BTCXAU BUY NOW\nSL 12.98000\nTP1 13.02000\nTP2 13.04000\nTP3 13.06000")
    assert (now["symbol"], now["direction"], now["sl"], now["is_instant_now"]) == ("BTCXAU", "BUY", 12.98, True)
    assert [now["tp_levels"][k] for k in ("TP1", "TP2", "TP3")] == [13.02, 13.04, 13.06]
    assert now["final_tp"] == 13.0195  # 5-pip front run, the same pips as gold
    zone = parser.parse_message("BTC/XAU SELL LIMIT 13.05000-13.06000\nSL 13.08000\nTP1 13.03000\nTP2 13.01000")
    assert zone["zone_tiers"] == {"L1": 13.05, "L2": 13.05333, "L3": 13.05667, "L4": 13.06}
    assert zone["is_limit_order"] and zone["sl"] == 13.08 and zone["raw_text"].startswith("BTC/XAU")


@pytest.mark.parametrize("text", ["BTCXAU BUY NOW\nSL 3600\nTP1 3700", "BTCXAU BUY NOW\nSL 0.50000\nTP1 13.02000",
                                  "BTCXAU BUY NOW\nTP1 1000.5"])
def test_btcxau_prices_outside_the_accepted_range_are_refused(enabled, text):
    assert parser.parse_message(text, log_output=False) is None


def test_pip_sizes(enabled):
    ex = executor()
    for symbol, pip in PIPS.items():
        assert ex.get_pip_size(symbol) == pip
        if symbol != "DJ30.s":  # US30 has its own parser
            assert parser._symbol_pip_size(symbol) == pip
    assert ex.get_symbol_info("BTCXAU").digits == 5


def test_disabled_btcxau_cannot_be_ordered(monkeypatch):
    monkeypatch.setattr(config, "BTCXAU_TRADING_ENABLED", False)
    ex = executor()
    assert ex.execute_market_order("BTCXAU", "BUY", 0.01) is None
    assert ex.place_limit_order("BTCXAU", "BUY", 12.99, 0.01) is None
    assert "disabled" in ex.last_error


def test_btcxau_simulated_zone_and_market(enabled):
    ex = executor()
    market, pending, layers = ex.execute_4layer_zone(
        symbol="BTCXAU", direction="SELL", zone=ZoneInfo(13.06, 13.055, 13.05, "SELL"), sl=13.08, final_tp=13.0305,
        raw_tp1=13.03)
    assert len(market) + len(pending) == 4 and set(layers) == {"L1", "L2", "L3", "L4"}
    assert ex.execute_market_order("BTCXAU", "BUY", 0.01)  # fallback stop, no explicit SL
    assert 12.9 < ex._compute_fallback_sl(True, 13.0, None, 0.0001, 5, "BUY", "BTCXAU", "Market") < 13.0


@pytest.mark.parametrize("symbol", list(PIPS))
@pytest.mark.parametrize("direction", ["BUY", "SELL"])
def test_breakeven_at_40_pips_and_atr_trail_only_tightens(monkeypatch, enabled, symbol, direction):
    for name, value in {"DYNAMIC_ATR_AUTO_BE_ENABLED": True, "DYNAMIC_ATR_AUTO_BE_PIPS": 40.0,
                        "DYNAMIC_ATR_AUTO_BE_OFFSET_PIPS": 0.0, "DYNAMIC_ATR_TRAIL_ENABLED": True,
                        "DYNAMIC_ATR_BE_LOCK_ENABLED": False}.items():
        monkeypatch.setattr(config, name, value)
    pip, entry, sign = PIPS[symbol], ENTRY[symbol], 1 if direction == "BUY" else -1
    policy = dynamic_risk.scale_dynamic_risk_policy(dynamic_risk.read_dynamic_risk_policy(config), pip / 0.10)
    digits = 5 if symbol == "BTCXAU" else 2
    at = lambda pips: round(entry + sign * pips * pip, digits)
    stop, peak, start = at(-150), None, at(-150)
    for progress in (30, 40, 100, 160, 240, 320, 400, 200):
        step = dynamic_risk.compute_dynamic_atr_trail_stop(
            direction, entry, at(progress), peak, stop, 44 * pip, policy, digits, 0.0,
            auto_be_threshold=policy.auto_be_pips * pip, auto_be_offset=0.0, apply_milestone_floor=False)
        peak = step.get("peak_price")
        if step["should_update"]:
            assert sign * (step["candidate_sl"] - stop) > 0  # never loosens, even on the retracement
            stop = step["candidate_sl"]
        if progress == 30:
            assert stop == start
        if progress == 40:
            assert stop == entry
    assert sign * (stop - at(300)) > 0  # by +400 pips the stop has followed well up


def test_aggregate_cap_counts_pending_layers_and_later_signals(monkeypatch, enabled):
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", True)
    ex = executor(capital=200.0)  # cap 0.04 lots
    zone = ZoneInfo(3590.0, 3586.0, 3582.0, "BUY")
    ex.execute_4layer_zone(symbol="XAUUSD.s", direction="BUY", zone=zone, sl=3570.0, final_tp=3604.5, raw_tp1=3605.0)
    assert ex.get_total_active_lots()["total_lots"] == 0.04
    for symbol in ("XAUUSD.s", "BTCUSD", "BTCXAU"):
        assert ex.execute_market_order(symbol, "BUY", 0.01) is None
        assert ex.place_limit_order(symbol, "BUY", ENTRY[symbol] * 0.99, 0.01) is None
    assert ex.get_total_active_lots()["total_lots"] == 0.04


def test_cap_reduces_layers_and_follows_the_balance(monkeypatch):
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", True)
    ex = executor(capital=100.0)  # cap 0.02
    lots, warn = ex.allocate_4layer_lots("XAUUSD.s", base_lots=[0.01, 0.01, 0.01, 0.01])
    assert lots == [0.01, 0.01, 0.0, 0.0] and "reduced" in warn
    ex._dry_run_capital = 500.0
    assert sum(ex.allocate_4layer_lots("XAUUSD.s", base_lots=[0.01] * 4)[0]) == pytest.approx(0.04)


def test_us30_has_its_own_cap_and_an_oco_pair_counts_once(monkeypatch):
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", True)
    ex = executor(capital=100.0)  # US30 cap = ten times the gold 0.02
    assert ex.place_stop_order("DJ30.s", "SELL", 49802.0, 0.2)
    assert ex.place_stop_order("DJ30.s", "BUY", 49978.0, 0.2)
    assert ex.place_stop_order("DJ30.s", "BUY", 49990.0, 0.2) is None
    assert ex.execute_market_order("XAUUSD.s", "BUY", 0.02)  # gold pool untouched


def test_broker_credit_and_missing_balance_block_new_exposure(monkeypatch):
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", True)
    ex = executor(capital=100.0)
    ex.dry_run, ex._connected = False, True
    money = {"balance": 0.0, "credit": 5000.0, "equity": 5000.0, "currency": "GBP"}
    monkeypatch.setattr(ex, "get_account_financials", lambda: dict(money))
    monkeypatch.setattr(ex, "_cap_exposure", lambda *_: 0.0)
    assert ex._balance_required_but_missing()
    assert ex.allocate_4layer_lots("XAUUSD.s", base_lots=[0.01] * 4)[0] == [0.0] * 4
    money["balance"] = 50.0
    money["credit"] = 100.0
    money["equity"] = 150.0
    assert ex.get_risk_exposure_status()["capital"] == 50.0  # ignores credit & equity

    import us30_channel

    money["balance"] = 0.0
    money["equity"] = 0.0
    assert us30_channel.resolve_us30_order_lot(ex, "DJ30.s") == 0.0


def test_unreadable_exposure_blocks_orders(monkeypatch):
    monkeypatch.setattr(config, "ENFORCE_HIGH_RISK_LOT_CAP", True)
    ex = executor(capital=1000.0)
    monkeypatch.setattr(ex, "_cap_exposure", lambda *_: None)
    assert ex.execute_market_order("XAUUSD.s", "BUY", 0.01) is None and "could not be read" in ex.last_error


def test_binding_stop_line_is_logged_once_per_state(caplog):
    ex = executor()
    step = {"stop_source": "ATR_TRAIL", "candidate_sl": 3601.0}
    with caplog.at_level("INFO", logger="copier.mt5"):
        for _ in range(30):
            ex._log_t3_binding_sl("L1", 7, dict(step))
        ex._log_t3_binding_sl("L1", 7, {**step, "candidate_sl": 3602.0})
        ex._log_t3_binding_sl("L1", 8, step)
    assert sum("T3 BINDING-SL" in r.getMessage() for r in caplog.records) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/prices", "prices", "/price", "PRICE"])
async def test_prices_command_reports_all_four_and_is_read_only(monkeypatch, command):
    live = SimpleNamespace(
        dry_run=False, _connected=True, resolve_symbol=lambda s: s,
        get_tick=lambda s: SimpleNamespace(bid=13.0, ask=13.0002, time=time.time()) if s == "BTCXAU"
        else SimpleNamespace(bid=3600.0, ask=3600.5, time=time.time() - 7200),
        get_symbol_info=lambda s: None if s == "BTCUSD" else SimpleNamespace(digits=5 if s == "BTCXAU" else 2),
        get_pip_size=lambda s: 0.0001 if s == "BTCXAU" else 0.1, get_atr=lambda *a: 0.0,
        get_server_time_offset_seconds=lambda: 0)  # no order methods: calling one would fail
    monkeypatch.setattr(main, "executor", live)
    replies = []

    async def reply(text):
        replies.append(text)

    await main.handle_saved_messages_command(
        SimpleNamespace(message=SimpleNamespace(message=command, out=True, id=1), reply=reply))
    (text,) = replies
    assert text.startswith("📊") and all(n in text for n in ("XAUUSD", "DJ30", "BTCUSD", "BTCXAU"))
    assert "Bid: 13.00000 | Ask: 13.00020 | Spread: 2.0p" in text
    assert "STALE" in text and "no quote" in text and "not enough history" in text
    # its own reply is not processed again
    await main.handle_saved_messages_command(
        SimpleNamespace(message=SimpleNamespace(message=text, out=True, id=2), reply=reply))
    assert len(replies) == 1


def test_prices_in_dry_run_are_marked_unavailable():
    assert price_report.build_price_report(executor(), [("XAUUSD", "XAUUSD.s")]).count("DRY_RUN") == 1


@pytest.mark.asyncio
async def test_btcxau_immediate_entry_then_edit_adds_no_duplicate(monkeypatch, tmp_path, enabled):
    monkeypatch.setattr(main, "state_mgr", main.StateManager(tmp_path / "state.json"))
    monkeypatch.setattr(main, "trade_ledger", TradeLedger(tmp_path / "ledger.jsonl"))
    ex = executor()
    monkeypatch.setattr(main, "executor", ex)

    async def quiet(*_):
        pass

    monkeypatch.setattr(main, "notify_saved_messages", quiet)

    def event(text):
        return SimpleNamespace(chat_id=-1001234567890, is_reply=False, replies=[], reply=quiet, message=SimpleNamespace(
            id=9001, message=text, date=None, reply_to=None, reply_to_msg_id=None, forward=None, out=False))

    await main.handle_new_message(event("BTCXAU BUY NOW"))
    record = main.state_mgr.get_signal(9001, chat_id=-1001234567890)
    assert record and record["symbol"] == "BTCXAU"
    first = dict(ex._dry_run_ticket_lots)
    assert first and ex._dry_run_ticket_symbols[next(iter(first))] == "BTCXAU"

    edit = "BTCXAU BUY 13.00000-12.99000\nSL 12.97000\nTP1 13.02000\nTP2 13.04000"
    for _ in range(2):
        await main.handle_message_edited(event(edit))
    record = main.state_mgr.get_signal(9001, chat_id=-1001234567890)
    assert len(record["layers"]) <= 4 and len(ex._dry_run_ticket_lots) + len(ex._dry_run_pending_ticket_lots) <= 4
    assert record["sl"] == 12.97
    levels = [record.get("sl"), record.get("final_tp"), record.get("raw_tp1")]
    levels += [x.get(k) for x in record["layers"].values() for k in ("sl", "tp", "target_price", "entry_price")]
    assert all(12.9 < v < 13.1 for v in levels if v)  # nothing was rounded to two decimals or read as gold


US30_MESSAGE = """Instrument: US30

Cronos Markets data:
SELL STOP
Entry: 49802
SL: 49981 (-1790 pips)
TP: 49721 (+810 pips)

BUY STOP
Entry: 49978
SL: 49799 (-1790 pips)
TP: 50059 (+810 pips)

Funding Dynasty data:
SELL STOP
Entry: 49802
SL: 49981 (-1790 pips)
TP: 49721 (+810 pips)
"""


def test_us30_samples():
    import us30_channel

    action = us30_channel.parse_us30_message(US30_MESSAGE, preferred_broker="Cronos Markets")
    assert [(o["direction"], o["entry"]) for o in action["orders"]] == [("SELL", 49802.0), ("BUY", 49978.0)]
    swap = us30_channel.parse_us30_message(
        "The buy stop order was triggered.\nDelete the sell stop order.\n\nI've placed a new sell stop:\n\n"
        "SELL STOP Order\nEntry: 49799\nSL: 49978\nTP: 49764")
    assert swap["action"] != "IGNORE" and "49799" in str(swap)


@pytest.mark.parametrize("symbol", list(PIPS))
def test_live_management_engine_moves_every_layer_to_entry_at_40_pips(monkeypatch, enabled, symbol):
    for name, value in {"DYNAMIC_ATR_AUTO_BE_ENABLED": True, "DYNAMIC_ATR_AUTO_BE_PIPS": 40.0,
                        "DYNAMIC_ATR_AUTO_BE_OFFSET_PIPS": 0.0, "DYNAMIC_ATR_TRAIL_ENABLED": True,
                        "DYNAMIC_ATR_BE_LOCK_ENABLED": False}.items():
        monkeypatch.setattr(config, name, value)
    pip, entry = PIPS[symbol], ENTRY[symbol]
    ex = executor()
    ex._dry_run_atr = 44 * pip
    digits = 5 if symbol == "BTCXAU" else 2
    stop = round(entry - 150 * pip, digits)
    layers = {f"L{i}": {"ticket": 100 + i, "status": "OPEN", "order_type": "MARKET", "lot": 0.01,
                        "entry_price": entry, "entry": entry, "sl": stop, "initial_sl": stop,
                        "tp": round(entry + 900 * pip, digits)} for i in range(1, 5)}
    signal = {"symbol": symbol, "direction": "BUY", "layers": layers, "sl": stop, "status": "ACTIVE",
              "market_tickets": [101, 102, 103, 104], "pending_tickets": [], "recorded_entry_price": entry}

    def tick(pips):
        bid = round(entry + pips * pip, digits)
        return SimpleNamespace(bid=bid, ask=round(bid + 2 * pip, digits), time=time.time())

    ex.evaluate_dynamic_atr_engine(signal, tick(30))
    assert all(x["sl"] == stop for x in layers.values())
    ex.evaluate_dynamic_atr_engine(signal, tick(41))
    assert [x["sl"] for x in layers.values()] == [entry] * 4
    ex.evaluate_dynamic_atr_engine(signal, tick(400))
    high = [x["sl"] for x in layers.values()]
    assert all(value > entry for value in high)
    ex.evaluate_dynamic_atr_engine(signal, tick(60))
    assert [x["sl"] for x in layers.values()] == high  # a retracement never loosens a stop


@pytest.mark.parametrize("base", [1.5, 13.0, 99.99, 100.5, 640.0, 999.0])
def test_btcxau_accepts_its_whole_range_with_five_decimals(enabled, base):
    top, low, sl, tp = base + 0.00033, base, base - 0.00150, base + 0.00733
    action = parser.parse_message(f"BTCXAU BUY {top:.5f}-{low:.5f}\nSL {sl:.5f}\nTP1 {tp:.5f}")
    checked = parser.finalize_signal_sanity(
        parser.parse_message(action["raw_text"], validate_sanity=False), live_price=top)
    for result in (action, checked):
        assert result["zone_tiers"]["L1"] == pytest.approx(top, abs=1e-6)
        assert result["zone_tiers"]["L2"] == pytest.approx(top - 0.00011, abs=1e-6)
        assert result["tp_levels"]["TP1"] == pytest.approx(tp, abs=1e-6)
    assert parser.parse_message("BTCXAU BUY NOW\nTP1 1000.00000") is None
