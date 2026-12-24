"""Strategy Lab isolation and replay rules; provider attribution. No broker, no network."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from dashboard import analytics as an, providers as pv, strategy as lab

ROOT = Path(__file__).resolve().parent.parent
NO_MANAGEMENT = {"DYNAMIC_ATR_TRAIL_ENABLED": "false", "DYNAMIC_ATR_BE_LOCK_ENABLED": "false",
                 "DYNAMIC_SLTP_MODE": "FALLBACK_ONLY", "MAX_ORDERS_PER_SIGNAL": "1"}
BUY = {"time": 0.0, "text": "Buy XAUUSD now\nTP1 2610\nSL 2590", "provider": "p"}


def bars(*rows):
    return [lab.Step(60.0 * (i + 1), o, h, l, c, 0.2) for i, (o, h, l, c) in enumerate(rows)]


def run(steps, overrides=NO_MANAGEMENT, **costs):
    settings = lab.test_settings(overrides)
    costs = lab.Costs(**{"spread": 0.2, "latency": 0.0, "stops_distance": 0.0, **costs})
    signals, notes = lab.replay(steps, [BUY], settings, costs)
    return lab.rows_from(signals), notes


def test_market_entry_pays_the_spread_and_exits_at_the_front_run_target():
    rows, _ = run(bars((2600, 2601, 2599, 2600), (2600, 2611, 2600, 2610)), commission=7.0, slippage=0.1)
    (row,) = rows
    assert row["entry"] == pytest.approx(2600.3)
    assert row["exit"] == pytest.approx(2610 - config.TP_FRONT_RUN_OFFSET) and row["reason"] == "TP"
    lots = row["lots"]
    assert row["pnl"] == pytest.approx((2609.5 - 2600.3) * lots * 100 - 7 * lots, abs=0.01)


def test_a_candle_touching_stop_and_target_counts_as_the_stop():
    rows, _ = run(bars((2600, 2601, 2599, 2600), (2600, 2615, 2585, 2600)))
    assert rows[0]["reason"] == "STOP_LOSS" and rows[0]["pnl"] < 0


def test_a_gap_through_the_stop_fills_at_the_open():
    rows, _ = run(bars((2600, 2601, 2599, 2600), (2580, 2582, 2579, 2581)))
    assert rows[0]["exit"] == 2580


def test_later_prices_cannot_change_earlier_decisions():
    steps, signals = lab.sample_data()
    settings = lab.test_settings({})
    full, _ = lab.replay(steps, signals, settings, lab.Costs())
    cut = steps[len(steps) // 2].time
    part, _ = lab.replay([s for s in steps if s.time <= cut], signals, settings, lab.Costs())
    early = lambda result: [(s.number, at, text) for s in result for at, text in s.events
                            if at < cut and "END_OF_DATA" not in text]
    assert early(part) == early(full) and early(part)


def test_test_settings_never_touch_the_live_configuration():
    before = config.DYNAMIC_ATR_TRAIL_MULT
    assert lab.test_settings({"DYNAMIC_ATR_TRAIL_MULT": "9"}).DYNAMIC_ATR_TRAIL_MULT == 9.0
    assert config.DYNAMIC_ATR_TRAIL_MULT == before
    with pytest.raises(ValueError):
        lab.test_settings({"MT5_PASSWORD": "x"})
    with pytest.raises(ValueError):
        lab.test_settings({"BASE_LAYER_LOTS": "1,2"})


def test_bad_files_are_refused_with_the_row(tmp_path):
    prices = tmp_path / "p.csv"
    prices.write_text("time,open,high,low,close\n2026-01-01T00:00:00Z,1,2,0.5,1\n2026-01-01T00:01:00Z,1,0,3,1\n")
    with pytest.raises(ValueError, match="row 3"):
        lab.read_prices(str(prices), 0.2)


def test_child_process_has_no_route_to_the_broker(tmp_path):
    (tmp_path / "job.json").write_text(json.dumps({"sample": True}))
    code = ("import sys; from dashboard import strategy; "
            f"status = strategy.main([r'{tmp_path / 'job.json'}', r'{tmp_path / 'out.json'}']); "
            "bad = {'MetaTrader5', 'mt5_executor', 'main', 'telethon'} & set(sys.modules); "
            "print(sorted(bad)); sys.exit(status or len(bad))")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads((tmp_path / "out.json").read_text())["result"]["rows"]


def deal(position, entry, price, profit=0.0, comment="US30 BUY STOP", magic=5, kind=0, at=100):
    return SimpleNamespace(position_id=position, entry=entry, price=price, profit=profit, commission=-0.5, swap=0.0,
                           fee=0.0, volume=0.1, comment=comment, magic=magic, type=kind, time=at, symbol="DJ30.s")


def test_us30_results_need_the_channels_own_comment_and_a_full_close():
    deals = [deal(1, 0, 43000), deal(1, 1, 43020, 2.0, comment="[tp]", at=400),
             deal(2, 0, 43000, comment="manual"), deal(2, 1, 43020, 9.0),
             deal(3, 0, 43000, magic=99), deal(3, 1, 43020, 9.0),
             deal(4, 0, 43000)]
    (trade,) = pv.us30_trades(deals, 5, "-1001209897023", "GBP", offset=60)
    assert (trade.pnl, trade.side, trade.duration, trade.closed) == (1.0, "BUY", 300, 340.0)


def test_provider_figures_only_use_attributed_records():
    trade = an.sample_trades()[0]
    events = [{"at": 10.0, "kind": "signal_received", "chat": "-100555", "signal": "1", "data": {}},
              {"at": 11.0, "kind": "signal_rejected", "chat": "-100555", "signal": "2", "data": {}}]
    p = pv.provider("-100555", [trade], events, {})
    assert (p.metrics.trades, p.received, p.rejected, p.executed) == (0, 2, 1, 0)
    assert p.delay is None and p.slippage is None and dict(pv.figures(p))["Win rate"] == "—"
    assert p.sample_warning == "No closed trades yet"
