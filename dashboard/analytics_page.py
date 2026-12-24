"""Performance Analytics screen with the trading journal. Display only."""

from __future__ import annotations

import calendar
import time
from datetime import date
from tkinter import filedialog

import customtkinter as ctk

from dashboard import analytics as an, theme as t, widgets as w
from dashboard.neon import mix

TABS = ("Overview", "Charts", "Periods", "Breakdown", "Journal")
OUTCOMES = ("All results", "Win", "Loss", "Breakeven")
_COLUMNS = (("CLOSED", .16), ("INSTRUMENT", .14), ("PROVIDER", .23), ("SIDE", .08), ("LOTS", .08),
            ("NET P/L", .12), ("R", .07), ("EXIT", .12))
_SORT = (lambda x: x.closed, lambda x: x.symbol, lambda x: x.chat_id, lambda x: x.side, lambda x: x.lots,
         lambda x: x.pnl, lambda x: x.r if x.r is not None else -1e9, lambda x: x.reason)


class AnalyticsPage:
    def _build_analytics(self):
        self.an_tab = "Overview"
        self.an_vars = {name: ctk.StringVar(value=value) for name, value in (
            ("range", "All time"), ("mode", ""), ("symbol", "All instruments"), ("provider", "All providers"),
            ("account", "All accounts"), ("outcome", "All results"), ("from", ""), ("to", ""), ("search", ""))}
        self.an_menus = {name: self._menu(["—"], lambda _v: self._analytics_changed(), self.an_vars[name])
                         for name in ("range", "mode", "symbol", "provider", "account", "outcome")}
        self.an_entries = {name: self._entry(self.an_vars[name]) for name in ("from", "to", "search")}
        for name in ("from", "to", "search"):
            self.an_vars[name].trace_add("write", lambda *_: self._analytics_changed())
        self.an_tabs = {name: self._page_button(name, lambda n=name: self.analytics_tab(n)) for name in TABS}
        self.an_export = self._page_button("Export CSV", self.export_journal, t.VIOLET)
        self.an_prev = self._page_button("◀", lambda: self._an_step(-1), size=11)
        self.an_next = self._page_button("▶", lambda: self._an_step(1), size=11)
        self._an_sort, self._an_reverse, self._an_page, self._an_month = 0, True, 0, 0
        self._an_selected = None
        self._an_rows: list = []
        self._an_version = 0

    # -- data ------------------------------------------------------------------
    def provider_name(self, chat_id: str) -> str:
        return self.controller.channel_info(chat_id).name or chat_id or "Unknown"

    def analytics_selection(self):
        """(filtered trades, all trades or None, chosen span, note)."""
        everything = self.controller.trades()
        v = self.an_vars
        note = ""
        try:
            span = an.date_range(v["range"].get(), date.today(), v["from"].get(), v["to"].get())
        except ValueError:
            span, note = (date.max, date.min), "Enter dates as YYYY-MM-DD, start before end."
        dry = v["mode"].get() == "Dry run"
        pool = [x for x in everything or () if x.dry_run == dry]
        account = v["account"].get()
        chosen = an.select(
            pool, dry_run=dry, span=span,
            symbol="" if v["symbol"].get() == "All instruments" else v["symbol"].get(),
            account=None if account == "All accounts" else "" if account == "Unknown" else account)
        if v["provider"].get() != "All providers":
            chosen = [x for x in chosen if self.provider_name(x.chat_id) == v["provider"].get()]
        currencies = [x.currency for x in chosen]
        if len(set(currencies)) > 1:  # money in different currencies is never added up
            latest = currencies[-1]
            chosen = [x for x in chosen if x.currency == latest]
            note = f"Mixed currencies: showing {latest} trades only. Filter by account to see the others."
        return chosen, everything, span, note

    def _analytics_menus(self, everything):
        v = self.an_vars
        if not v["mode"].get():
            dry = not self.controller.simulation and self.controller.store.is_dry_run()
            v["mode"].set("Dry run" if dry else "Live")
        pool = everything or []
        options = {
            "range": list(an.RANGES), "mode": ["Live", "Dry run"], "outcome": list(OUTCOMES),
            "symbol": ["All instruments", *sorted({x.symbol for x in pool if x.symbol})],
            "provider": ["All providers", *sorted({self.provider_name(x.chat_id) for x in pool})],
            "account": ["All accounts", *sorted({x.account or "Unknown" for x in pool})],
        }
        for name, values in options.items():
            if self._seen.get(f"an:{name}") != values:
                self._seen[f"an:{name}"] = values
                self.an_menus[name].configure(values=values)

    def _analytics_changed(self):
        self._an_page, self._an_version = 0, self._an_version + 1
        if self.current_page == "Performance Analytics":
            if self.an_vars["range"].get() == "Custom" and not self.an_entries["from"].winfo_manager():
                self.layout()
            elif self.an_vars["range"].get() != "Custom" and self.an_entries["from"].winfo_manager():
                self.layout()
            else:
                self.paint()

    def analytics_tab(self, name: str):
        self.an_tab, self._an_page = name, 0
        self.layout()

    def _an_step(self, direction: int):
        if self.an_tab == "Journal":
            self._an_page = max(0, self._an_page + direction)
        else:
            self._an_month += direction
        self.paint()

    # -- layout ------------------------------------------------------------------
    def _layout_analytics(self, x0, y0, x1, y1):
        custom = self.an_vars["range"].get() == "Custom"
        names = ("range", "mode", "symbol", "provider", "account")
        width = (x1 - x0 - 6 * (len(names) - 1)) / len(names)
        for i, name in enumerate(names):
            self._place_page(self.an_menus[name], x0 + i * (width + 6), y0, width, 26)
        row = y0 + 32
        for name, button in self.an_tabs.items():
            button.accent = t.CYAN if name == self.an_tab else t.DIM
        for i, button in enumerate(self.an_tabs.values()):
            button.draw((x0 + i * 92, row, x0 + i * 92 + 86, row + 24))
        self.an_export.draw((x1 - 100, row, x1, row + 24))
        if custom:
            self.canvas.text(x0 + 470, row + 12, "From", 9.5, t.MUTED, anchor="w")
            self._place_page(self.an_entries["from"], x0 + 502, row, 86)
            self.canvas.text(x0 + 596, row + 12, "To", 9.5, t.MUTED, anchor="w")
            self._place_page(self.an_entries["to"], x0 + 614, row, 86)
        self._an_box = (x0, row + 32, x1, y1 - 18)
        self._an_foot = (x0, y1 - 8, x1)
        if self.an_tab == "Journal":
            left, top = x0, row + 32
            self.canvas.text(left + 2, top + 12, "Search", 9.5, t.MUTED, anchor="w")
            self._place_page(self.an_entries["search"], left + 46, top, 150)
            self._place_page(self.an_menus["outcome"], left + 204, top, 110)

    def _paint_analytics(self):
        chosen, everything, span, note = self.analytics_selection()
        self._analytics_menus(everything)
        key = (self.an_tab, self._an_version, self.controller.trades_version, len(chosen), self._an_sort,
               self._an_reverse, self._an_page, self._an_month, self._an_selected, note, self.W, self.H,
               tuple(self.an_vars[n].get() for n in ("range", "mode", "symbol", "provider", "account")))

        def draw(tag):
            {"Overview": self._an_overview, "Charts": self._an_charts, "Periods": self._an_periods,
             "Breakdown": self._an_breakdown, "Journal": self._an_journal}[self.an_tab](tag, chosen, span)
            currency = chosen[-1].currency if chosen else ""
            source = ("SIMULATED history — made up for testing" if self.controller.simulation else
                      "No trade ledger yet: trades appear after the engine closes them" if everything is None else
                      f"Source: trade ledger  ·  {len(chosen)} closed signals {currency}  ·  local time")
            x, y, right = self._an_foot
            self.canvas.text(x, y, w.fit(note or source, right - x, 9.5), 9.5,
                             t.AMBER if note or self.controller.simulation else t.MUTED, anchor="w",
                             tags=(tag, "anfoot"))

        self._region("analytics", key, draw)

    def _an_hint(self, name: str):
        self.canvas.delete("anfoot")
        x, y, right = self._an_foot
        self.canvas.text(x, y, w.fit(f"{name}: {an.DEFINITIONS[name]}", right - x, 9.5), 9.5, t.CYAN, anchor="w",
                         tags=("analytics", "anfoot"))

    # -- tabs ----------------------------------------------------------------------
    def _an_overview(self, tag, trades, _span):
        c = self.canvas
        x0, y0, x1, y1 = self._an_box
        m = an.metrics(trades)
        pct = "—" if m.win_rate is None else f"{m.win_rate:.0%}"
        ratio = lambda v: "—" if v is None else f"{v:.2f}"
        duration = "—" if m.average_duration is None else _span_text(m.average_duration)
        cards = (
            ("Net P/L", w.money(m.net), w.tone(m.net)), ("Gross profit", w.money(m.gross_profit), t.GREEN),
            ("Gross loss", w.money(m.gross_loss), t.RED), ("Win rate", pct, t.TEXT),
            ("Profit factor", ratio(m.profit_factor), t.TEXT), ("Trades", str(m.trades), t.TEXT),
            ("Expectancy", w.money(m.expectancy), w.tone(m.expectancy)),
            ("Winning", str(m.wins), t.GREEN), ("Losing", str(m.losses), t.RED),
            ("Breakeven", str(m.breakeven), t.TEXT), ("Average win", w.money(m.average_win), t.GREEN),
            ("Average loss", w.money(m.average_loss), t.RED), ("Largest win", w.money(m.largest_win), t.GREEN),
            ("Largest loss", w.money(m.largest_loss), t.RED),
            ("Max drawdown", w.money(m.max_drawdown, False), t.RED if m.max_drawdown else t.TEXT),
            ("Recovery factor", ratio(m.recovery_factor), t.TEXT),
            ("Average R", "—" if m.average_r is None else f"{m.average_r:+.2f}R", w.tone(m.average_r)),
            ("Win streak", str(m.win_streak), t.GREEN), ("Loss streak", str(m.loss_streak), t.RED),
            ("Avg duration", duration, t.TEXT))
        columns = 7 if x1 - x0 < 1000 else 10
        rows = -(-len(cards) // columns)
        width = (x1 - x0 - 7 * (columns - 1)) / columns
        for i, (name, value, color) in enumerate(cards):
            x, y = x0 + (i % columns) * (width + 7), y0 + (i // columns) * 63
            note = f"{m.r_count} of {m.trades} trades" if name == "Average R" else ""
            item = f"ancard{i}"
            w.card(c, (x, y, x + width, y + 56), name, value, color, t.GREEN if color == t.GREEN else
                   t.RED if color == t.RED else t.CYAN, tag=(tag, item), note=note)
            c.tag_bind(item, "<Enter>", lambda _e, n=name: self._an_hint(n))
        top = y0 + rows * 63 + 2
        w.line_chart(c, (x0, top, x1, y1), "CUMULATIVE REALISED P/L", [0.0, *an.cumulative(trades)] if trades else [],
                     t.GREEN if (m.net or 0) >= 0 else t.RED, "an-cum", tag, "hover a figure for its definition")

    def _an_charts(self, tag, trades, span):
        c = self.canvas
        x0, y0, x1, y1 = self._an_box
        mx, my = (x0 + x1) / 2, (y0 + y1) / 2
        line = [0.0, *an.cumulative(trades)] if trades else []
        w.line_chart(c, (x0, y0, mx - 5, my - 4), "CUMULATIVE REALISED P/L", line, t.CYAN, "an-c1", tag,
                     "closed trades")
        w.line_chart(c, (mx + 5, y0, x1, my - 4), "P/L DRAWDOWN", an.drawdown(line), t.RED, "an-c2", tag,
                     "below the running peak")
        account = self.an_vars["account"].get()
        samples = self.controller.equity_samples(
            None if account in ("All accounts", "Unknown") else account, span)
        stamp = lambda s: time.strftime("%d %b", time.localtime(s))
        first, last = (stamp(samples[0][0]), stamp(samples[-1][0])) if samples else ("", "")
        w.line_chart(c, (x0, my + 4, mx - 5, y1), "BALANCE HISTORY", [s[1] for s in samples], t.VIOLET, "an-c3", tag,
                     "includes deposits/withdrawals", first, last)
        w.line_chart(c, (mx + 5, my + 4, x1, y1), "OBSERVED EQUITY", [s[2] for s in samples], t.GREEN, "an-c4", tag,
                     "sampled while the app ran", first, last)

    def _an_periods(self, tag, trades, _span):
        c = self.canvas
        x0, y0, x1, y1 = self._an_box
        split = x0 + (x1 - x0) * .62
        third = (y1 - y0 - 10) / 3
        for i, (title, period, limit) in enumerate((("DAILY P/L", "day", 30), ("WEEKLY P/L", "week", 16),
                                                    ("MONTHLY P/L", "month", 12))):
            top = y0 + i * (third + 5)
            w.bar_chart(c, (x0, top, split - 5, top + third), title, an.by_period(trades, period), tag, limit=limit)
        self._calendar(tag, (split + 5, y0, x1, y1), trades)

    def _calendar(self, tag, box, trades):
        c = self.canvas
        totals = an.daily_totals(trades)
        latest = max(totals) if totals else date.today()
        index = latest.year * 12 + latest.month - 1 + self._an_month
        year, month = divmod(index, 12)
        month += 1
        x0, y0, x1, y1 = w.frame(c, box, "PROFIT CALENDAR", t.VIOLET, tag)
        c.text((x0 + x1) / 2, y0 + 8, f"{calendar.month_name[month]} {year}", 11, t.TEXT, True, anchor="center",
               tags=tag)
        self.an_prev.draw((x0, y0, x0 + 24, y0 + 18))
        self.an_next.draw((x1 - 24, y0, x1, y0 + 18))
        cell_w = (x1 - x0) / 7
        for i, name in enumerate(("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")):
            c.text(x0 + (i + .5) * cell_w, y0 + 30, name, 9, t.MUTED, True, anchor="center", tags=tag)
        weeks = calendar.Calendar().monthdatescalendar(year, month)
        cell_h = min(46, (y1 - y0 - 44) / len(weeks))
        bound = max((abs(v) for d, v in totals.items() if d.month == month and d.year == year), default=0) or 1
        for row, week in enumerate(weeks):
            for i, day in enumerate(week):
                if day.month != month:
                    continue
                x, y = x0 + i * cell_w, y0 + 40 + row * cell_h
                value = totals.get(day)
                fill = "#0D1430" if value is None else mix("#0D1430", t.GREEN if value >= 0 else t.RED,
                                                           .2 + .55 * abs(value) / bound)
                c.round_rect((x + 1, y + 1, x + cell_w - 2, y + cell_h - 2), 5, fill, "#26335F", tags=tag)
                c.text(x + 5, y + 4, str(day.day), 8.5, t.MUTED, tags=tag)
                if value is not None:
                    c.text(x + cell_w / 2, y + cell_h - 10, f"{value:+.0f}" if abs(value) >= 10 else f"{value:+.1f}",
                           9, t.TEXT, True, anchor="center", tags=tag)

    def _an_breakdown(self, tag, trades, _span):
        c = self.canvas
        x0, y0, x1, y1 = self._an_box
        third, half = (x1 - x0 - 10) / 3, (y0 + y1) / 2
        boxes = [(x0 + i * (third + 5), y0, x0 + i * (third + 5) + third, half - 3) for i in range(3)]
        w.rank_chart(c, boxes[0], "BY INSTRUMENT", an.by_group(trades, lambda x: x.symbol or "Unknown"), tag)
        w.rank_chart(c, boxes[1], "BY SIGNAL PROVIDER", an.by_group(trades, lambda x: self.provider_name(x.chat_id)),
                     tag)
        w.rank_chart(c, boxes[2], "BY SESSION AT ENTRY", an.by_group(trades, an.trade_sessions), tag,
                     "overlaps count twice")
        mx = (x0 + x1) / 2
        w.bar_chart(c, (x0, half + 3, mx - 3, y1), "RESULT DISTRIBUTION (trades per P/L band)",
                    an.histogram([x.pnl for x in trades]), tag, color=t.CYAN)
        w.bar_chart(c, (mx + 3, half + 3, x1, y1), "TRADE DURATION", an.duration_histogram(trades), tag,
                    color=t.VIOLET)

    def journal(self, trades):
        v = self.an_vars
        needle, outcome = v["search"].get().strip().lower(), v["outcome"].get()
        rows = [x for x in trades
                if (outcome == "All results" or x.outcome == outcome)
                and (not needle or needle in " ".join((x.symbol, self.provider_name(x.chat_id), x.signal, x.side,
                                                       x.reason, *map(str, x.tickets))).lower())]
        return sorted(rows, key=_SORT[self._an_sort], reverse=self._an_reverse)

    def _an_journal(self, tag, trades, _span):
        c = self.canvas
        x0, y0, x1, y1 = self._an_box
        rows = self.journal(trades)
        side = 232
        box = (x0, y0 + 32, x1 - side - 8, y1)
        c.panel(box, t.CYAN, 12, 45, tags=tag)
        fits = max(1, int((box[3] - box[1] - 62) // 22))
        pages = max(1, -(-len(rows) // fits))
        self._an_page = min(self._an_page, pages - 1)
        shown = self._an_rows = rows[self._an_page * fits:][:fits]
        cells = [(time.strftime("%d %b %H:%M", time.localtime(x.closed)), x.symbol, self.provider_name(x.chat_id),
                  x.side, f"{x.lots:g}", f"{x.pnl:+,.2f}", "—" if x.r is None else f"{x.r:+.2f}", x.reason)
                 for x in shown]
        colors = [[None, None, None, t.GREEN if x.side == "BUY" else t.MAGENTA, None, w.tone(x.pnl), None, t.MUTED]
                  for x in shown]
        selected = next((i for i, x in enumerate(shown) if x.key == self._an_selected), -1)
        w.table(c, (box[0] + 8, box[1] + 8, box[2] - 8, box[3] - 30), _COLUMNS, cells, tag, self.select_trade,
                self.sort_journal, selected, 22, colors)
        if not rows:
            w.empty(c, box, tag=tag)
        c.text((box[0] + box[2]) / 2, box[3] - 16, f"{len(rows)} trades  ·  page {self._an_page + 1} of {pages}", 9.5,
               t.MUTED, anchor="center", tags=tag)
        self.an_prev.draw((box[0] + 10, box[3] - 27, box[0] + 40, box[3] - 6))
        self.an_next.draw((box[2] - 40, box[3] - 27, box[2] - 10, box[3] - 6))
        self._an_inspector(tag, (x1 - side, y0, x1, y1), next((x for x in rows if x.key == self._an_selected), None))

    def _an_inspector(self, tag, box, trade):
        c = self.canvas
        x0, y0, x1, y1 = box
        c.panel(box, t.VIOLET, 12, 55, tags=tag)
        c.text(x0 + 12, y0 + 9, "TRADE DETAIL", 10, t.VIOLET, True, tags=tag)
        if trade is None:
            w.empty(c, box, "Select a trade", tag)
            return
        clock = lambda v: "—" if v is None else time.strftime("%d %b %H:%M:%S", time.localtime(v))
        num = lambda v: "—" if v is None else f"{v:,.5g}" if abs(v) < 100 else f"{v:,.2f}"
        costs = self.controller.results.get(f"costs:{trade.key}")
        rows = [("Instrument", f"{trade.symbol} {trade.side}"), ("Provider", self.provider_name(trade.chat_id)),
                ("Signal", trade.signal or "—"), ("Ticket", ", ".join(map(str, trade.tickets)) or "—"),
                ("Entered", clock(trade.opened)), ("Closed", clock(trade.closed)), ("Entry", num(trade.entry)),
                ("Exit", num(trade.exit)), ("Lots", f"{trade.lots:g}"), ("Initial SL", num(trade.initial_sl)),
                ("Final SL", num(trade.final_sl)), ("Take profit", num(trade.tp)),
                ("Net P/L", f"{trade.pnl:+,.2f} {trade.currency}", w.tone(trade.pnl)),
                ("Commission", "—" if not costs or costs[1] is None else f"{costs[1][0]:+.2f}"),
                ("Swap", "—" if not costs or costs[1] is None else f"{costs[1][1]:+.2f}"),
                ("Duration", "—" if trade.duration is None else _span_text(trade.duration)),
                ("Exit reason", trade.reason or "—"),
                ("Layers", ", ".join(str(x.get("layer")) for x in trade.layers) or "—"),
                ("MFE (price)", num(trade.mfe)), ("MAE", "Not recorded"),
                ("Realised R", "—" if trade.r is None else f"{trade.r:+.2f}R")]
        step = max(15.5, min(22, (y1 - y0 - 34) / len(rows)))
        w.pairs(c, (x0 + 8, y0 + 28, x1 - 8, y1 - 6), rows, tag, step)

    def select_trade(self, index: int):
        if index < len(self._an_rows):
            trade = self._an_rows[index]
            self._an_selected = trade.key
            self.controller.trade_costs(trade.key, trade.tickets)
            self.paint()

    def sort_journal(self, column: int):
        self._an_reverse = not self._an_reverse if column == self._an_sort else True
        self._an_sort, self._an_page = column, 0
        self.paint()

    def export_journal(self):
        chosen = self.journal(self.analytics_selection()[0])
        if not chosen:
            self.controller.events.put(("info", "There are no trades to export for this selection."))
            return
        path = filedialog.asksaveasfilename(
            parent=self, initialdir=str(self.controller.store.data_dir), defaultextension=".csv",
            initialfile=f"trading-journal-{time.strftime('%Y%m%d-%H%M%S')}.csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        rows = []
        for x in chosen:
            costs = self.controller.results.get(f"costs:{x.key}")
            rows.append(an.journal_row(x, self.provider_name(x.chat_id), costs[1] if costs else None))
        try:
            an.write_journal(path, rows)
        except OSError as exc:
            self.controller.events.put(("error", f"Could not export: {exc}"))


def _span_text(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {seconds % 3600 // 60}m"
    return f"{seconds // 86400}d {seconds % 86400 // 3600}h"
