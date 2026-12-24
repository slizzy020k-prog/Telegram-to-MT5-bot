"""Strategy Lab screen. Starts replays in a separate process; it cannot place or change an order."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from tkinter import filedialog
from typing import Callable

import customtkinter as ctk

from instruments import mentions_btcxau
from dashboard import analytics as an, strategy as lab, theme as t, widgets as w

VIEWS = ("Replay", "Results", "Compare", "Diagnostics")
SIDES = ("Data & costs", "Test settings")
SPEEDS = {"1×": 1, "5×": 5, "20×": 20, "100×": 100}
_COSTS = (("spread", "Spread"), ("slippage", "Slippage"), ("commission", "Commission / lot"), ("swap", "Swap / lot / night"),
          ("latency", "Delay (seconds)"), ("stops_distance", "Min stop distance"), ("contract", "Contract (0=auto)"),
          ("rate", "Account FX rate"), ("balance", "Start balance"), ("split", "Test period from"))


def run_process(job: dict, env_values: dict, done: Callable[[object, str], None]) -> None:
    """Run one job in a child process with real orders impossible; `done(result, error)` from a thread."""
    def work() -> None:
        try:
            with tempfile.TemporaryDirectory() as folder:
                source, target = Path(folder) / "job.json", Path(folder) / "result.json"
                source.write_text(json.dumps(job), encoding="utf-8")
                command = ([sys.executable, "--strategy-run"] if getattr(sys, "frozen", False) else
                           [sys.executable, "-m", "dashboard.strategy"])
                env = {**os.environ, **{k: v for k, v in env_values.items() if v}, "DRY_RUN": "true"}
                subprocess.run([*command, str(source), str(target)], env=env, timeout=600, capture_output=True,
                               cwd=None if getattr(sys, "frozen", False) else str(Path(__file__).parents[1]),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                payload = json.loads(target.read_text(encoding="utf-8"))
            done(payload.get("result"), payload.get("error", ""))
        except Exception as exc:
            done(None, f"The replay process failed: {type(exc).__name__}")

    threading.Thread(target=work, name="strategy-lab", daemon=True).start()


def result_trades(result: dict) -> list:
    return [an.Trade(str(r["signal"]), r["closed"], r["opened"], r["symbol"], r["provider"], str(r["signal"]),
                     r["side"], r["lots"], r["pnl"], "TEST", False, entry=r["entry"], exit=r["exit"],
                     duration=int(r["closed"] - r["opened"]), reason=r["reason"], mfe=r["mfe"], r=r["r"])
            for r in result["rows"]]


def summary(result: dict, trades=None) -> list:
    """(label, value) pairs; unavailable figures are dashes."""
    trades = result_trades(result) if trades is None else trades
    m = an.metrics(trades)
    keys = {str(x.signal) for x in trades}
    rows = [r for r in result["rows"] if str(r["signal"]) in keys]
    mean = lambda values: sum(values) / len(values) if values else None
    number = lambda v, fmt="{:.2f}": "—" if v is None else fmt.format(v)
    capture = mean([max(0.0, r["move"]) / r["mfe"] for r in rows if r["mfe"] > 0])
    return [("Start balance", f"{result['balance']:,.2f}"),
            ("End balance", number(None if m.net is None else result["balance"] + m.net, "{:,.2f}")),
            ("Net profit", w.money(m.net)), ("Gross profit", w.money(m.gross_profit)),
            ("Gross loss", w.money(m.gross_loss)), ("Profit factor", number(m.profit_factor)),
            ("Win rate", number(m.win_rate, "{:.0%}")), ("Max drawdown", w.money(m.max_drawdown, False)),
            ("Average R", number(m.average_r, "{:+.2f}R")), ("Average MFE", number(mean([r["mfe"] for r in rows]))),
            ("Average MAE", number(mean([r["mae"] for r in rows]))), ("Profit captured", number(capture, "{:.0%}")),
            ("Total trades", str(m.trades)),
            ("Avg duration", "—" if m.average_duration is None else f"{m.average_duration / 60:.0f} min")]


class StrategyPage:
    def _build_strategy(self):
        self.lab_view, self.lab_side = "Replay", "Data & costs"
        self.lab_source = ctk.StringVar(value="Sample data (made up)")
        self.lab_speed = ctk.StringVar(value="5×")
        defaults = lab.Costs()
        self.lab_costs = {name: ctk.StringVar(value="" if name == "split" else f"{getattr(defaults, name):g}")
                          for name, _ in _COSTS}
        self.lab_knobs = {name: ctk.StringVar(value="") for name, _ in lab.KNOBS}
        self.lab_prices = self.lab_signals = None
        self.lab_runs: list = []
        self.lab_current: dict = {}
        self.lab_status = "Choose data, adjust test settings, then press Run."
        self.lab_busy = False
        self.lab_cursor, self.lab_playing = 0, False
        self._lab_current_asked = False
        self.lab_source_menu = self._menu(["Sample data (made up)", "My CSV files"], lambda _v: self.layout(),
                                          self.lab_source)
        self.lab_speed_menu = self._menu(list(SPEEDS), lambda _v: None, self.lab_speed)
        self.lab_cost_entries = {name: self._entry(var) for name, var in self.lab_costs.items()}
        self.lab_knob_entries = {name: self._entry(var) for name, var in self.lab_knobs.items()}
        button = self._page_button
        self.lab_view_tabs = {n: button(n, lambda n=n: self.lab_select(view=n)) for n in VIEWS}
        self.lab_side_tabs = {n: button(n, lambda n=n: self.lab_select(side=n)) for n in SIDES}
        self.lab_run_button = button("▶ Run test", self.lab_run, t.GREEN, 11)
        self.lab_price_button = button("Price file…", lambda: self.lab_pick("prices"))
        self.lab_signal_button = button("Signal file…", lambda: self.lab_pick("signals"))
        self.lab_saved_button = button("Use saved signals", self.lab_saved_signals, t.VIOLET)
        self.lab_history_button = button("Get MT5 history", self.lab_history, t.VIOLET)
        self.lab_export_button = button("Export results", self.lab_export, t.VIOLET)
        self.lab_play_button = button("▶ Play", self.lab_toggle_play)
        self.lab_step_button = button("Step", lambda: self.lab_move(1))
        self.lab_back_button = button("Back", lambda: self.lab_move(-1))
        self.lab_restart_button = button("Restart", lambda: self.lab_move(-10**9))

    def lab_select(self, view=None, side=None):
        self.lab_view, self.lab_side = view or self.lab_view, side or self.lab_side
        self.layout()

    # -- actions -------------------------------------------------------------------
    def lab_pick(self, which: str):
        path = filedialog.askopenfilename(parent=self, filetypes=[("CSV", "*.csv")])
        if path:
            setattr(self, f"lab_{which}", path)
            self.lab_source.set("My CSV files")
            self.layout()

    def lab_saved_signals(self):
        """Messages the engine has saved, with the time it received them."""
        signals = []
        for key, record in self.controller.signal_records().items():
            if str(key).startswith("_") or not isinstance(record, dict) or not record.get("raw_text"):
                continue
            stamp = lab_time(record.get("created_at") or record.get("timestamp"))
            if stamp:
                signals.append({"time": stamp, "text": record["raw_text"],
                                "provider": self.provider_name(str(record.get("chat_id") or ""))})
        if not signals:
            self.lab_status = "There are no saved messages to replay."
        else:
            self.lab_signals = signals
            self.lab_source.set("My CSV files")
            self.lab_status = f"{len(signals)} saved message(s) ready. Now add price data."
        self.layout()

    def lab_history(self):
        """One-minute candles from MT5 around the chosen signals, saved as a CSV in the data folder."""
        signals = self.lab_signals
        try:
            if isinstance(signals, str):
                signals = lab.read_signals(signals)
        except (OSError, ValueError, UnicodeError) as exc:
            signals, self.lab_status = None, str(exc)
        if not signals:
            self.lab_status = "Choose the signals first, so the right period can be fetched."
            self.paint()
            return
        start, end = min(s["time"] for s in signals) - 7200, max(s["time"] for s in signals) + 2 * 86400
        if all(mentions_btcxau(s["text"]) for s in signals):
            symbol = "BTCXAU"
        else:
            symbol = "BTCUSD" if all("BTC" in s["text"].upper() for s in signals) else "XAUUSD"
        path = self.controller.store.data_dir / f"lab_history_{symbol}.csv"

        def done(result, error) -> None:
            if error or not result:
                self.lab_status = f"MT5 history not available: {error or 'connect MT5 first'}"
                return
            with open(path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(("time", "open", "high", "low", "close"))
                writer.writerows(result)
            self.lab_prices = str(path)
            self.lab_source.set("My CSV files")
            self.lab_status = f"{len(result):,} one-minute {symbol} candles fetched from MT5."

        self.lab_status = "Asking MT5 for history…"
        self.controller.market.ask(lambda source: source.history(symbol, start, end), done)
        self.paint()

    def lab_job(self) -> dict:
        costs = {}
        for name, label in _COSTS:
            if name == "split":
                continue
            try:
                value = float(self.lab_costs[name].get())
                if not 0 <= value < 1e9:
                    raise ValueError
            except ValueError:
                raise ValueError(f"{label}: enter a number of 0 or more") from None
            costs[name] = value
        split = self.lab_costs["split"].get().strip()
        if split:
            lab.parse_time(split)
        job = {"costs": costs, "overrides": {n: v.get().strip() for n, v in self.lab_knobs.items() if v.get().strip()}}
        if self.lab_source.get().startswith("Sample"):
            job["sample"] = True
        elif not self.lab_prices or not self.lab_signals:
            raise ValueError("Choose both a price file and signals.")
        else:
            job.update(prices=self.lab_prices, signals=self.lab_signals)
        return job

    def lab_run(self):
        if self.lab_busy:
            return
        try:
            job = self.lab_job()
        except ValueError as exc:
            self.lab_status = str(exc)
            self.paint()
            return
        split = self.lab_costs["split"].get().strip()
        self.lab_busy, self.lab_status = True, "Replaying in a separate process…"

        def done(result, error) -> None:
            self._lab_done = (result, error, split)

        self._lab_done = None
        run_process(job, self.controller.store.values(), done)
        self.after(200, self._lab_wait)
        self.paint()

    def _lab_wait(self):
        if self._lab_done is None:
            self.after(200, self._lab_wait)
            return
        result, error, split = self._lab_done
        self.lab_busy = False
        if error or not result:
            self.lab_status = f"Not run: {error}"
        else:
            result["split"] = lab.parse_time(split) if split else None
            result["name"] = f"Run {len(self.lab_runs) + 1}"
            self.lab_runs.append(result)
            self.lab_cursor, self.lab_playing = 0, False
            self.lab_status = f"{result['name']} finished: {len(result['rows'])} trades."
        if self.current_page == "Strategy Lab":
            self.layout()

    def lab_load_current(self):
        """Show the live values as hints (read in the child process, never changed)."""
        if self._lab_current_asked:
            return
        self._lab_current_asked = True

        def done(result, _error) -> None:
            self.lab_current = result or {}

        run_process({"defaults": True}, self.controller.store.values(), done)

    def lab_export(self):
        if not self.lab_runs:
            self.lab_status = "Run a test first."
            self.paint()
            return
        run = self.lab_runs[-1]
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv",
                                            initialfile=f"strategy-{run['name'].replace(' ', '-').lower()}.csv",
                                            filetypes=[("CSV", "*.csv")])
        if path:
            try:
                export_run(path, run)
                self.lab_status = f"Exported {run['name']}."
            except OSError as exc:
                self.lab_status = f"Could not export: {exc}"
            self.paint()

    # -- replay controls ------------------------------------------------------------
    def lab_toggle_play(self):
        if not self.lab_runs:
            return
        self.lab_playing = not self.lab_playing
        if self.lab_playing and self.lab_cursor >= len(self.lab_runs[-1]["chart"]) - 1:
            self.lab_cursor = 0
        self._lab_tick()
        self.layout()

    def _lab_tick(self):
        if not self.lab_playing or self.current_page != "Strategy Lab":
            self.lab_playing = False
            return
        self.lab_move(SPEEDS[self.lab_speed.get()])
        if self.lab_cursor >= len(self.lab_runs[-1]["chart"]) - 1:
            self.lab_playing = False
            self.layout()
        else:
            self.after(200, self._lab_tick)

    def lab_move(self, steps: int):
        if self.lab_runs:
            self.lab_cursor = max(0, min(len(self.lab_runs[-1]["chart"]) - 1, self.lab_cursor + steps))
            self.paint()

    # -- layout -------------------------------------------------------------------
    def _layout_strategy(self, x0, y0, x1, y1):
        c = self.canvas
        self.lab_load_current()
        side = 292
        c.panel((x0, y0, x0 + side, y1), t.VIOLET, 12, 55)
        for i, (name, button) in enumerate(self.lab_side_tabs.items()):
            button.accent = t.CYAN if name == self.lab_side else t.DIM
            button.draw((x0 + 8 + i * 140, y0 + 8, x0 + 144 + i * 140, y0 + 32))
        top = y0 + 40
        if self.lab_side == "Data & costs":
            self._place_page(self.lab_source_menu, x0 + 8, top, side - 16)
            self.lab_price_button.draw((x0 + 8, top + 30, x0 + side / 2 - 3, top + 54))
            self.lab_signal_button.draw((x0 + side / 2 + 3, top + 30, x0 + side - 8, top + 54))
            self.lab_saved_button.draw((x0 + 8, top + 58, x0 + side / 2 - 3, top + 82))
            self.lab_history_button.draw((x0 + side / 2 + 3, top + 58, x0 + side - 8, top + 82))
            self._lab_files_at = (x0 + 12, top + 88, side - 24)
            row = top + 122
            step = max(24, min(30, (y1 - 44 - row) / len(_COSTS)))
            for name, label in _COSTS:
                c.text(x0 + 12, row + 12, label, 9.5, t.MUTED, anchor="w")
                self._place_page(self.lab_cost_entries[name], x0 + side - 112, row, 104, min(24, step - 2))
                row += step
        else:
            self._lab_files_at = None
            c.text(x0 + 12, top, "Blank = current value (shown in grey)", 9, t.DIM)
            row = top + 16
            step = max(20, min(28, (y1 - 44 - row) / len(lab.KNOBS)))
            self._lab_knob_rows = []
            for name, label in lab.KNOBS:
                c.text(x0 + 12, row + step / 2 - 1, label, 9.5, t.MUTED, anchor="w")
                self._lab_knob_rows.append((name, x0 + 132, row + step / 2 - 1))
                self._place_page(self.lab_knob_entries[name], x0 + side - 92, row, 84, min(24, step - 2))
                row += step
        self.lab_run_button.draw((x0 + 8, y1 - 34, x0 + side / 2 - 3, y1 - 8))
        self.lab_export_button.draw((x0 + side / 2 + 3, y1 - 34, x0 + side - 8, y1 - 8))
        left = x0 + side + 8
        for i, (name, button) in enumerate(self.lab_view_tabs.items()):
            button.accent = t.CYAN if name == self.lab_view else t.DIM
            button.draw((left + i * 96, y0, left + i * 96 + 90, y0 + 26))
        self._lab_status_at = (left, y0 + 36, x1)
        self._lab_box = (left, y0 + 50, x1, y1)
        if self.lab_view == "Replay":
            y = y0 + 54
            self.lab_play_button.text = "❚❚ Pause" if self.lab_playing else "▶ Play"
            for i, button in enumerate((self.lab_play_button, self.lab_back_button, self.lab_step_button,
                                        self.lab_restart_button)):
                button.draw((left + i * 82, y, left + i * 82 + 76, y + 24))
            self._place_page(self.lab_speed_menu, left + 332, y, 80)

    # -- painting ------------------------------------------------------------------
    def _paint_strategy(self):
        run = self.lab_runs[-1] if self.lab_runs else None
        key = (self.lab_view, self.lab_side, len(self.lab_runs), self.lab_status, self.lab_cursor, self.lab_busy,
               str(self.lab_prices), self.lab_source.get(), len(self.lab_current), self.W, self.H)

        def draw(tag):
            c = self.canvas
            x, y, right = self._lab_status_at
            c.text(x, y, w.fit(self.lab_status + "  Historical results never guarantee future results.",
                               right - x, 9.5), 9.5, t.CYAN if self.lab_busy else t.MUTED, anchor="w", tags=tag)
            if self._lab_files_at:
                fx, fy, width = self._lab_files_at
                if self.lab_source.get().startswith("Sample"):
                    lines = ("Sample prices and messages are invented,", "for trying the Lab only.")
                else:
                    signals = self.lab_signals
                    lines = (f"Prices: {Path(self.lab_prices).name if self.lab_prices else 'not chosen'}",
                             "Signals: " + ("not chosen" if not signals else Path(signals).name
                                            if isinstance(signals, str) else f"{len(signals)} saved"))
                for i, line in enumerate(lines):
                    c.text(fx, fy + i * 14, w.fit(line, width, 9), 9, t.MUTED, tags=tag)
            else:
                for name, kx, ky in self._lab_knob_rows:
                    c.text(kx, ky, w.fit(self.lab_current.get(name, "…"), 64, 8.5), 8.5, t.DIM, anchor="w", tags=tag)
            if run is None:
                w.frame(c, self._lab_box, "STRATEGY LAB", t.CYAN, tag)
                w.empty(c, self._lab_box, "Isolated replay: nothing here can reach your broker. Press Run test.", tag)
            else:
                getattr(self, f"_lab_{self.lab_view.lower()}")(tag, run)

        self._region("strategy", key, draw)

    def _lab_replay(self, tag, run):
        c = self.canvas
        x0, y0, x1, y1 = self._lab_box
        bars = run["chart"]
        cursor = max(0, min(self.lab_cursor, len(bars) - 1))
        top, split = y0 + 34, y0 + 34 + (y1 - y0 - 34) * .62
        progress = (cursor + 1) / len(bars)
        w.segments(c, (x0 + 430, y0 + 9, x1, y0 + 23), progress, t.CYAN, tag, 30)
        now = bars[cursor][0]
        later = bars[cursor + 1][0] if cursor + 1 < len(bars) else float("inf")
        visible = bars[max(0, cursor - 119):cursor + 1]  # only what had happened by the cursor
        note = ("SAMPLE DATA · " if run["sample"] else "") + time.strftime("%d %b %H:%M UTC", time.gmtime(now))
        px0, py0, px1, py1 = w.frame(c, (x0, top, x1, split), f"REPLAY · {run['name']}", t.CYAN, tag, note)
        events = [e for e in run["events"] if e[0] < later]
        low, high = min(b[3] for b in visible), max(b[2] for b in visible)
        span = (high - low) or 1.0
        width = (px1 - px0 - 50) / 120
        y_of = lambda v: py1 - (v - low) / span * (py1 - py0)
        for i, (_, o, h, l, close) in enumerate(visible):
            x = px0 + (i + .5) * width
            color = t.GREEN if close >= o else t.RED
            c.seg([(x, y_of(h)), (x, y_of(l))], color, 1, tags=tag)
            c.seg([(x, y_of(o)), (x, y_of(close) + (0 if y_of(o) != y_of(close) else 1))], color,
                  max(2, width * .6), tags=tag)
        c.text(px1, py0, f"{high:,.2f}", 9, t.MUTED, anchor="ne", mono=True, tags=tag)
        c.text(px1, py1, f"{low:,.2f}", 9, t.MUTED, anchor="se", mono=True, tags=tag)
        first = visible[0][0]
        for row in run["rows"]:
            for at, price, mark, color in ((row["opened"], row["entry"], "▲" if row["side"] == "BUY" else "▼",
                                            t.CYAN), (row["closed"], row["exit"], "✕", t.WHITE)):
                if first <= at < later and low <= price <= high:
                    index = max(i for i, b in enumerate(visible) if b[0] <= at)
                    c.text(px0 + (index + .5) * width, y_of(price), mark, 12, color, True, anchor="center", tags=tag)
        ex0, ey0, ex1, ey1 = w.frame(c, (x0, split + 6, x1, y1), "EVENTS", t.VIOLET, tag,
                                     f"{len(events)} of {len(run['events'])}")
        fits = max(1, int((ey1 - ey0) // 17))
        for i, (at, number, text) in enumerate(events[-fits:]):
            c.text(ex0, ey0 + i * 17, f"{time.strftime('%d %b %H:%M', time.gmtime(at))}  #{number}  {text}", 9.5,
                   t.TEXT, mono=True, tags=tag)

    def _lab_results(self, tag, run):
        c = self.canvas
        x0, y0, x1, y1 = self._lab_box
        items = summary(run)
        width = (x1 - x0 - 36) / 7
        for i, (label, value) in enumerate(items):
            x, y = x0 + (i % 7) * (width + 6), y0 + (i // 7) * 56
            w.card(c, (x, y, x + width, y + 50), label, value, t.TEXT, t.CYAN, tag)
        top = y0 + 116
        trades = sorted(result_trades(run), key=lambda x: x.closed)
        line = [0.0, *an.cumulative(trades)] if trades else []
        mid = (x0 + x1) / 2
        chart_bottom = top + max(100, (y1 - top) * .32)
        w.line_chart(c, (x0, top, mid - 4, chart_bottom), "EQUITY (test)", [run["balance"] + v for v in line],
                     t.GREEN, "lab-eq", tag)
        w.line_chart(c, (mid + 4, top, x1, chart_bottom), "DRAWDOWN", an.drawdown(line), t.RED, "lab-dd", tag)
        table_top = chart_bottom + 6
        left_out = "May differ from the live copier: " + " ".join(run["not_modelled"])
        table_top += self._wrap(x0 + 4, table_top, x1 - x0 - 8, left_out, 9, t.AMBER, tags=tag) + 4
        if run.get("split"):
            parts = (("Development", [x for x in trades if x.opened < run["split"]]),
                     ("Out-of-sample", [x for x in trades if x.opened >= run["split"]]))
            text = "   |   ".join(
                f"{name}: {len(group)} trades, net {w.money(an.metrics(group).net)}, win rate "
                f"{'—' if not group else format(an.metrics(group).win_rate, '.0%')}" for name, group in parts)
            c.text(x0 + 4, table_top, w.fit(text, x1 - x0, 10), 10, t.AMBER, tags=tag)
            table_top += 18
        rows = [(time.strftime("%d %b %H:%M", time.gmtime(r["opened"])), r["symbol"], r["side"], f"{r['lots']:g}",
                 f"{r['entry']:,.2f}", f"{r['exit']:,.2f}", w.money(r["pnl"]),
                 "—" if r["r"] is None else f"{r['r']:+.2f}", r["reason"]) for r in run["rows"]]
        c.panel((x0, table_top, x1, y1), t.CYAN, 12, 45, tags=tag)
        w.table(c, (x0 + 8, table_top + 8, x1 - 8, y1 - 8),
                (("OPENED (UTC)", .15), ("SYMBOL", .11), ("SIDE", .07), ("LOTS", .08), ("ENTRY", .12),
                 ("EXIT", .12), ("RESULT", .11), ("R", .08), ("EXIT BY", .16)), rows, tag)

    def _lab_compare(self, tag, run):
        c = self.canvas
        x0, y0, x1, y1 = self._lab_box
        runs = self.lab_runs[-4:]
        summaries = [dict(summary(r)) for r in runs]
        rows = [(label, *(s[label] for s in summaries)) for label in summaries[0]]
        changed = sorted({k for r in runs for k in r["overrides"]})
        labels = dict(lab.KNOBS)
        rows += [(f"Setting: {labels[k]}", *(r["overrides"].get(k, "current") for r in runs)) for k in changed]
        c.panel(self._lab_box, t.CYAN, 12, 45, tags=tag)
        columns = [("MEASURE", .28), *((f"{r['name']}{' (sample)' if r['sample'] else ''}", .72 / 4) for r in runs)]
        w.table(c, (x0 + 8, y0 + 8, x1 - 8, y1 - 24), columns, rows, tag)
        periods = {(tuple(r["period"]), r["signals"]) for r in runs}
        note = ("These runs used different data, so differences are not only due to settings." if len(periods) > 1
                else "Same data in every run. Few trades make differences unreliable.")
        c.text(x0 + 12, y1 - 14, note, 9.5, t.AMBER if len(periods) > 1 else t.MUTED, anchor="w", tags=tag)

    def _lab_diagnostics(self, tag, run):
        c = self.canvas
        x0, y0, x1, y1 = self._lab_box
        half = y0 + (y1 - y0) * .68
        w.frame(c, (x0, y0, x1, half), "STRATEGY DIAGNOSTICS", t.GREEN, tag, "measured after the run")
        w.pairs(c, (x0 + 14, y0 + 34, x1 - 14, half - 10), run["diagnostics"] or [("Not enough data", "—")], tag, 22)
        w.frame(c, (x0, half + 6, x1, y1), "WHAT THIS RUN ASSUMED", t.AMBER, tag)
        y = half + 36
        for note in [*run["notes"], *(f"Not included: {x}" for x in run["not_modelled"])]:
            if y > y1 - 20:
                break
            y += self._wrap(x0 + 14, y, x1 - x0 - 28, note, 10, t.TEXT, tags=tag) + 4


def lab_time(value):
    try:
        return lab.parse_time(value)
    except (ValueError, TypeError):
        return None


def export_run(path: str, run: dict) -> None:
    fields = ("signal", "provider", "symbol", "side", "opened", "closed", "lots", "entry", "exit", "pnl", "r", "mfe",
              "mae", "reason", "atr", "unmanaged_pnl")
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(("SIMULATED STRATEGY TEST - not real trades",))
        for name, value in run["overrides"].items():
            writer.writerow(("setting", name, an.csv_safe(value)))
        for note in run["notes"]:
            writer.writerow(("note", an.csv_safe(note)))
        for item in run.get("not_modelled", ()):
            writer.writerow(("not included", an.csv_safe(item)))
        writer.writerow(fields)
        for row in run["rows"]:
            writer.writerow([an.csv_safe(time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(row[n]))
                             if n in ("opened", "closed") else row[n]) for n in fields])
