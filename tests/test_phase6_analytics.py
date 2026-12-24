"""Performance figures, journal export and session labelling. Hand-checked values, no broker."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timezone

import pytest

from dashboard import analytics as an
from dashboard.sessions import SESSIONS, sessions_open, status


def row(i, pnl, day=1, hour=12, **extra):
    closed = datetime(2026, 12, day, hour, tzinfo=timezone.utc)
    return {"signal_key": f"-100:{i}", "message_id": i, "chat_id": -100, "symbol": "XAUUSD.s", "direction": "BUY",
            "filled_lots": 0.01, "realized_pnl": pnl, "currency": "USD", "dry_run": False,
            "closed_at": closed.isoformat(), "exit_age_seconds": 600, "exit_reason": "TP1",
            "tickets": [1000 + i], "initial_r_per_oz": 5.0,
            "layer_exits": [{"layer": "L1", "lot": 0.01, "entry_price": 2600.0, "exit_price": 2605.0,
                             "initial_sl": 2595.0}], **extra}


def ledger(tmp_path, *rows):
    path = tmp_path / "trades_ledger.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n{broken\n")
    return path


def test_metrics_match_hand_calculation(tmp_path):
    trades = an.load_trades(ledger(tmp_path, row(1, 10.0, 1), row(2, -5.0, 2), row(3, -10.0, 3), row(4, 0.0, 4),
                                   row(5, 20.0, 5)))
    m = an.metrics(trades)
    assert (m.trades, m.wins, m.losses, m.breakeven) == (5, 2, 2, 1)
    assert (m.net, m.gross_profit, m.gross_loss) == (15.0, 30.0, -15.0)
    assert m.win_rate == pytest.approx(0.4) and m.profit_factor == pytest.approx(2.0)
    assert (m.average_win, m.average_loss, m.largest_win, m.largest_loss) == (15.0, -7.5, 20.0, -10.0)
    assert m.max_drawdown == 15.0 and m.recovery_factor == pytest.approx(1.0)
    assert m.expectancy == 3.0 and (m.win_streak, m.loss_streak) == (1, 2)
    assert m.average_duration == 600
    assert trades[0].r == pytest.approx(2.0)  # 10 USD on 5.00 x 1 oz of risk
    assert set(an.DEFINITIONS) >= {"Net P/L", "Average R", "Recovery factor"}


def test_nothing_to_measure_is_unavailable_not_zero(tmp_path):
    assert an.load_trades(tmp_path / "absent.jsonl") is None
    m = an.metrics([])
    assert m.net is None and m.win_rate is None and m.profit_factor is None
    only_wins = an.metrics(an.load_trades(ledger(tmp_path, row(1, 4.0))))
    assert only_wins.profit_factor is None and only_wins.recovery_factor is None


def test_a_signal_recorded_twice_counts_once_and_layers_do_not_add_trades(tmp_path):
    two_layers = row(1, 7.0)
    two_layers["layer_exits"] = two_layers["layer_exits"] * 2
    trades = an.load_trades(ledger(tmp_path, row(1, 3.0), two_layers))
    assert [t.pnl for t in trades] == [7.0]


def test_dry_run_currencies_and_other_symbols_are_kept_apart(tmp_path):
    rows = [row(1, 1.0), row(2, 2.0, dry_run=True), row(3, 3.0, symbol="BTCUSD"), row(4, 4.0, account="55")]
    trades = an.load_trades(ledger(tmp_path, *rows))
    assert [t.pnl for t in an.select(trades, dry_run=False)] == [1.0, 3.0, 4.0]
    assert [t.pnl for t in an.select(trades, dry_run=True)] == [2.0]
    assert [t.pnl for t in an.select(trades, dry_run=False, account="55")] == [4.0]
    assert next(t for t in trades if t.symbol == "BTCUSD").r is None  # contract size not known


def test_date_ranges():
    today = date(2026, 3, 1)
    assert an.date_range("Last month", today) == (date(2026, 2, 1), date(2026, 2, 28))
    assert an.date_range("Last 7 days", today) == (date(2026, 2, 23), today)
    assert an.date_range("All time", today) == (None, None)
    assert an.date_range("Custom", today, "2026-01-05", "") == (date(2026, 1, 5), None)
    with pytest.raises(ValueError):
        an.date_range("Custom", today, "2026-02-02", "2026-01-01")


def test_periods_and_groups(tmp_path):
    trades = an.load_trades(ledger(tmp_path, row(1, 5.0, 7), row(2, -2.0, 7, 13), row(3, 4.0, 14)))
    assert [v for _, v in an.by_period(trades, "day")] == [3.0, 4.0]
    assert [v for _, v in an.by_period(trades, "week")] == [3.0, 4.0]
    assert [v for _, v in an.by_period(trades, "month")] == [7.0]
    assert an.by_group(trades, lambda t: t.symbol) == [("XAUUSD.s", 7.0, 3)]
    assert sum(n for _, n in an.histogram([t.pnl for t in trades])) == 3


def test_journal_export_neutralises_formulae(tmp_path):
    trades = an.load_trades(ledger(tmp_path, row(1, -3.5, exit_reason="=cmd()")))
    path = tmp_path / "journal.csv"
    an.write_journal(str(path), [an.journal_row(trades[0], "+Provider")])
    with open(path, encoding="utf-8-sig", newline="") as handle:
        header, data = list(csv.reader(handle))
    cells = dict(zip(header, data))
    assert cells["Provider"] == "'+Provider" and cells["Exit reason"] == "'=cmd()"
    assert cells["Net P/L"] == "-3.5" and cells["MAE"] == "not recorded" and cells["Commission"] == ""


def test_sample_history_is_labelled_simulated():
    assert all(t.account == "SIMULATED" and t.currency == "SIM" for t in an.sample_trades())


@pytest.mark.parametrize("when,expected", [
    ("2026-01-15T08:30:00+00:00", "London"),   # winter: London opens 08:00 UTC
    ("2026-07-15T07:30:00+00:00", "London"),   # summer: London opens 07:00 UTC
])
def test_sessions_follow_daylight_saving(when, expected):
    assert expected in sessions_open(datetime.fromisoformat(when))


def test_session_countdown_skips_the_weekend():
    london = SESSIONS[2]
    friday_evening = datetime(2026, 12, 25, 20, tzinfo=timezone.utc)
    s = status(london, friday_evening)
    assert not s.is_open and s.changes_at == datetime(2026, 12, 28, 8, tzinfo=timezone.utc)
    assert status(london, datetime(2026, 12, 24, 10, tzinfo=timezone.utc)).is_open
