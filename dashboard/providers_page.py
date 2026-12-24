"""Provider performance and comparison tabs on Channels & Groups. Display only."""

from __future__ import annotations

import customtkinter as ctk

from dashboard import analytics as an, providers as pv, theme as t, widgets as w

TABS = ("Channels", "Performance", "Compare")
PERIODS = {"All time": None, "Last 90 days": 90, "Last 30 days": 30, "Last 7 days": 7}
_HEADLINE = ("Signals received", "Executed", "Rejected", "Closed trades", "Win rate", "Net result",
             "Profit factor", "Max drawdown", "Avg duration", "Avg execution delay", "Avg slippage",
             "Avg MFE (price)", "Avg MAE", "Profit captured")


class ProvidersPage:
    def _build_providers(self):
        self.pv_tab = "Channels"
        self.pv_name = ctk.StringVar(value="")
        self.pv_period = ctk.StringVar(value="All time")
        self.pv_menu = self._menu(["—"], lambda _v: self.paint(), self.pv_name)
        self.pv_period_menu = self._menu(list(PERIODS), lambda _v: self.paint(), self.pv_period)
        self.pv_tabs = {n: self._page_button(n, lambda n=n: self.providers_tab(n)) for n in TABS}
        self._pv_cache: tuple = (None, {})

    def providers_tab(self, name: str):
        self.pv_tab = name
        self.layout()

    def _layout_providers(self, x0, y0, x1, y1):
        for name, button in self.pv_tabs.items():
            button.accent = t.CYAN if name == self.pv_tab else t.DIM
        right = x1
        for name in reversed(TABS):
            self.pv_tabs[name].draw((right - 100, y0, right - 6, y0 + 24))
            right -= 100
        if self.pv_tab == "Channels":
            self._layout_channels(x0, y0, x1, y1)
            return
        self._title(x0, y0, "Signal Providers", "Figures from your own closed trades. A high win rate alone does "
                    "not make a provider reliable.", x1 - x0)
        self._place_page(self.pv_period_menu, x0, y0 + 46, 140, 26)
        if self.pv_tab == "Performance":
            self._place_page(self.pv_menu, x0 + 150, y0 + 46, 260, 26)
        self._pv_box = (x0, y0 + 80, x1, y1)

    def provider_figures(self) -> dict:
        """{menu name: Provider} for configured channels and any channel with recorded trades."""
        controller = self.controller
        days = PERIODS[self.pv_period.get()]
        trades = [x for x in controller.all_provider_trades()
                  if x.dry_run == (not controller.simulation and controller.store.is_dry_run())]
        events = controller.audit_events()
        records = controller.signal_records()
        ids = dict.fromkeys([*controller.channel_ids(), *(x.chat_id for x in trades if x.chat_id)])
        stamp = (tuple(ids), len(trades), controller.trades_version, len(events), days, self.pv_period.get(),
                 events[-1]["at"] if events else 0, len(records))
        if stamp != self._pv_cache[0]:
            import time

            since = None if days is None else time.time() - days * 86400
            found = {}
            for chat_id in ids:
                figures = pv.provider(chat_id, trades, events, records, since)
                found.setdefault(self.provider_name(chat_id), figures)
            self._pv_cache = (stamp, found)
        return self._pv_cache[1]

    def _paint_providers(self):
        if self.pv_tab == "Channels":
            self._paint_channels()
            return
        found = self.provider_figures()
        names = list(found) or ["No providers yet"]
        if self._seen.get("pv:names") != names:
            self._seen["pv:names"] = names
            self.pv_menu.configure(values=names)
        if self.pv_name.get() not in names:
            self.pv_name.set(max(found, key=lambda n: found[n].metrics.trades) if found else names[0])
        key = (self.pv_tab, self.pv_name.get(), self._pv_cache[0], self.W, self.H)

        def draw(tag):
            if not found:
                w.frame(self.canvas, self._pv_box, "PROVIDERS", t.CYAN, tag)
                w.empty(self.canvas, self._pv_box, "Add a channel or group first", tag)
            elif self.pv_tab == "Performance":
                self._pv_detail(tag, found[self.pv_name.get()])
            else:
                self._pv_compare(tag, found)

        self._region("providers", key, draw)

    def _pv_detail(self, tag, p):
        c = self.canvas
        x0, y0, x1, y1 = self._pv_box
        if p.sample_warning:
            c.text(x0 + 4, y0, p.sample_warning, 10, t.AMBER, True, tags=tag)
        figures = dict(pv.figures(p))
        width = (x1 - x0 - 36) / 7
        for i, label in enumerate(_HEADLINE):
            x, y = x0 + (i % 7) * (width + 6), y0 + 18 + (i // 7) * 56
            value = figures[label]
            color = w.tone(p.metrics.net) if label == "Net result" else t.TEXT
            w.card(c, (x, y, x + width, y + 50), label, value, color, t.VIOLET, tag)
        top = y0 + 134
        third, half = (x1 - x0 - 10) / 3, top + (y1 - top) * .5
        line = [0.0, *an.cumulative(p.trades)] if p.trades else []
        w.line_chart(c, (x0, top, x1, half - 3), "PERFORMANCE OVER TIME", line, t.CYAN, "pv-line", tag,
                     figures["Date range"])
        w.rank_chart(c, (x0, half + 3, x0 + third, y1), "BY INSTRUMENT",
                     an.by_group(p.trades, lambda x: x.symbol or "Unknown"), tag)
        w.rank_chart(c, (x0 + third + 5, half + 3, x0 + 2 * third + 5, y1), "BY SESSION AT ENTRY",
                     an.by_group(p.trades, an.trade_sessions), tag)
        w.bar_chart(c, (x0 + 2 * third + 10, half + 3, x1, y1), "MONTHLY NET", an.by_period(p.trades, "month"), tag,
                    limit=12)

    def _pv_compare(self, tag, found):
        c = self.canvas
        x0, y0, x1, y1 = self._pv_box
        shown = sorted(found.items(), key=lambda item: item[0].lower())[:4]  # by name: this is not a ranking
        columns = [("MEASURE", .24), *((name.upper(), .19) for name, _ in shown)]
        data = [dict(pv.figures(p)) for _, p in shown]
        rows = [(label, *(d[label] for d in data)) for label in data[0]]
        c.panel(self._pv_box, t.CYAN, 12, 45, tags=tag)
        height = max(17, min(22, (y1 - y0 - 90) / len(rows)))
        w.table(c, (x0 + 8, y0 + 8, x1 - 8, y1 - 46), columns, rows, tag, row_height=height)
        warnings = [f"{name}: {p.sample_warning}" for name, p in shown if p.sample_warning]
        currencies = {x.currency for _, p in shown for x in p.trades}
        if len(currencies) > 1:
            warnings.insert(0, "Results are in different currencies and cannot be compared directly")
        if len(found) > 4:
            warnings.append(f"Showing 4 of {len(found)} providers, in name order")
        c.text(x0 + 12, y1 - 30, w.fit("  ·  ".join(warnings) or "Shown in name order, not ranked.", x1 - x0 - 24, 9.5),
               9.5, t.AMBER if warnings else t.MUTED, anchor="w", tags=tag)
        c.text(x0 + 12, y1 - 14, "US30 results come from MT5 order history when connected. Compare date ranges "
               "and sample sizes first.", 9, t.DIM, anchor="w", tags=tag)
