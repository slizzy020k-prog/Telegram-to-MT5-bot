"""Market Intelligence screen: calendar, news, sessions, market overview and alert choices."""

from __future__ import annotations

import time
import webbrowser
from datetime import datetime, timezone
from tkinter import filedialog

import customtkinter as ctk

from dashboard import market as md, market_intel as mi, theme as t, widgets as w
from dashboard.sessions import SESSIONS, status

TABS = ("Calendar", "News", "Sessions", "Market", "Alerts")
_IMPACT = {"High": t.RED, "Medium": t.AMBER, "Low": t.MUTED}


def countdown(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    return f"{days}d {hours:02d}h" if days else f"{hours}h {rest // 60:02d}m" if hours else \
        f"{rest // 60}m {rest % 60:02d}s"


class MarketIntelPage:
    def _build_market_intel(self):
        self.mi_tab = "Calendar"
        self.mi_when = ctk.StringVar(value="This week")
        self.mi_impact = ctk.StringVar(value="High + Medium")
        self.mi_currency = ctk.StringVar(value="All")
        self.mi_category = ctk.StringVar(value="All categories")
        self.mi_search = ctk.StringVar(value="")
        change = lambda *_: self._mi_changed()
        self.mi_menus = {
            "when": self._menu(["Today", "Tomorrow", "This week", "Next 60 days"], change, self.mi_when),
            "impact": self._menu(["All impacts", "High", "Medium", "Low", "High + Medium"], change, self.mi_impact),
            "currency": self._menu(["All", "USD", "GBP", "EUR"], change, self.mi_currency),
            "category": self._menu(["All categories", *mi.NEWS_CATEGORIES], change, self.mi_category),
        }
        self.mi_search_entry = self._entry(self.mi_search)
        self.mi_search.trace_add("write", change)
        self.mi_tabs = {name: self._page_button(name, lambda n=name: self.intel_tab(n)) for name in TABS}
        self.mi_refresh = self._page_button("Refresh", lambda: self.controller.intel.refresh(force=True), t.GREEN)
        self.mi_import = self._page_button("Import CSV", self.import_calendar, t.VIOLET)
        self.mi_prev = self._page_button("◀", lambda: self._mi_step(-1), size=11)
        self.mi_next = self._page_button("▶", lambda: self._mi_step(1), size=11)
        self._mi_page = 0
        self._mi_rows: list = []
        self._mi_selected = None
        self._mi_alert_buttons = {
            name: self._page_button("", lambda n=name: self.toggle_alert(n)) for name in mi.ALERTS}
        self._mi_source_buttons = {
            s.name: self._page_button("", lambda n=s.name: self.toggle_source(n)) for s in (*mi.CALENDARS, *mi.FEEDS)}

    def intel_tab(self, name: str):
        self.mi_tab, self._mi_page, self._mi_selected = name, 0, None
        self.layout()

    def _mi_changed(self):
        self._mi_page = 0
        if self.current_page == "Market Intelligence":
            self.paint()

    def _mi_step(self, direction: int):
        self._mi_page = max(0, self._mi_page + direction)
        self.paint()

    def toggle_alert(self, name: str):
        intel = self.controller.intel
        intel.alerts[name] = not intel.alerts[name]
        intel.save_settings()
        self.paint()

    def toggle_source(self, name: str):
        intel = self.controller.intel
        intel.disabled ^= {name}
        intel.version += 1
        intel.save_settings()
        self.paint()

    def import_calendar(self):
        path = filedialog.askopenfilename(parent=self, filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            count = self.controller.intel.import_calendar(path)
            self.controller.events.put(("info", f"Imported {count} calendar events."))
        except (OSError, ValueError, UnicodeError) as exc:
            self.controller.events.put(("error", f"Calendar not imported: {exc}"))
        self.paint()

    def open_article(self, index: int):
        if index < len(self._mi_rows):
            item = self._mi_rows[index]
            self._mi_selected = item.id
            self.paint()

    def open_link(self):
        item = next((x for x in self._mi_rows if x.id == self._mi_selected), None)
        if item and mi.safe_link(item.link):
            webbrowser.open(item.link)

    # -- layout --------------------------------------------------------------------
    def _layout_market_intel(self, x0, y0, x1, y1):
        for i, (name, button) in enumerate(self.mi_tabs.items()):
            button.accent = t.CYAN if name == self.mi_tab else t.DIM
            button.draw((x0 + i * 88, y0, x0 + i * 88 + 82, y0 + 26))
        if self.mi_tab in ("Calendar", "News"):
            self.mi_refresh.draw((x1 - 82, y0, x1, y0 + 26))
        row = y0 + 32
        if self.mi_tab == "Calendar":
            for i, name in enumerate(("when", "impact", "currency")):
                self._place_page(self.mi_menus[name], x0 + i * 136, row, 128, 26)
            self.mi_import.draw((x1 - 100, row, x1, row + 26))
            row += 32
        elif self.mi_tab == "News":
            self._place_page(self.mi_menus["category"], x0, row, 160, 26)
            self.canvas.text(x0 + 172, row + 13, "Search", 9.5, t.MUTED, anchor="w")
            self._place_page(self.mi_search_entry, x0 + 216, row, 200, 26)
            row += 32
        self._mi_box = (x0, row, x1, y1 - 16)
        self._mi_foot = (x0, y1 - 6, x1)
        if self.controller.intel.refresh():
            self.paint()

    # -- painting --------------------------------------------------------------------
    def _paint_market_intel(self):
        intel = self.controller.intel
        intel.refresh()
        now = time.time()
        live = self.mi_tab in ("Calendar", "Sessions")
        market = self.market if self.mi_tab in ("Sessions", "Market") else None
        key = (self.mi_tab, intel.version, intel.busy, int(now) if live else 0,
               None if market is None else (market.quotes, market.link), self.mi_when.get(), self.mi_impact.get(),
               self.mi_currency.get(), self.mi_category.get(), self.mi_search.get(), self._mi_page,
               self._mi_selected, tuple(intel.alerts.values()), frozenset(intel.disabled), self.W, self.H)

        def draw(tag):
            getattr(self, f"_mi_{self.mi_tab.lower()}")(tag, now)
            x, y, right = self._mi_foot
            note, color = self._mi_note(intel)
            self.canvas.text(x, y, w.fit(note, right - x, 9.5), 9.5, color, anchor="w", tags=tag)

        self._region("intel", key, draw)

    def _mi_note(self, intel):
        if self.mi_tab == "Sessions":
            return "General forex hours; public holidays are not included. Your broker's hours per instrument can differ.", t.MUTED
        if self.mi_tab == "Market":
            return ("SIMULATED prices — made up for testing" if self.market.simulated else
                    "Live values from your MT5 connection. BTCXAU trading is off unless enabled in .env."), \
                t.AMBER if self.market.simulated else t.MUTED
        if intel.offline:
            return "Online feeds are switched off (COPIER_OFFLINE).", t.AMBER
        if intel.busy:
            return "Fetching from official sources and publishers…", t.CYAN
        if intel.errors:
            name, error = next(iter(intel.errors.items()))
            return f"{len(intel.errors)} source(s) failed; showing the last good copy. {name}: {error}", t.AMBER
        if not intel.fetched:
            return "Nothing fetched yet.", t.MUTED
        when = time.strftime("%d %b %H:%M", time.localtime(max(intel.fetched.values())))
        return f"Last fetched {when}. Alerts and news never change trading.", t.MUTED

    def _mi_pager(self, tag, box, total: int, fits: int):
        pages = max(1, -(-total // max(1, fits)))
        self._mi_page = min(self._mi_page, pages - 1)
        x0, _, x1, y1 = box
        self.canvas.text((x0 + x1) / 2, y1 - 14, f"{total} items  ·  page {self._mi_page + 1} of {pages}", 9.5,
                         t.MUTED, anchor="center", tags=tag)
        self.mi_prev.draw((x0 + 8, y1 - 25, x0 + 38, y1 - 4))
        self.mi_next.draw((x1 - 38, y1 - 25, x1 - 8, y1 - 4))

    def _mi_calendar(self, tag, now):
        c = self.canvas
        x0, y0, x1, y1 = self._mi_box
        impacts = {"All impacts": ("High", "Medium", "Low"), "High + Medium": ("High", "Medium")}.get(
            self.mi_impact.get(), (self.mi_impact.get(),))
        everything = self.controller.intel.all_events()
        events = mi.filter_events(everything, now, self.mi_when.get(), impacts, self.mi_currency.get())
        coming = next((e for e in everything if e.at > now and e.impact == "High"), None)
        head = (x0, y0, x1, y0 + 52)
        c.panel(head, t.RED if coming and coming.at - now < 3600 else t.VIOLET, 12, 60, tags=tag)
        c.text(x0 + 12, y0 + 8, "NEXT HIGH-IMPACT RELEASE", 9, t.MUTED, True, tags=tag)
        if coming:
            when = time.strftime("%a %d %b %H:%M", time.localtime(coming.at))
            c.text(x0 + 12, y0 + 25, w.fit(f"{coming.currency}  {coming.name}  ·  {when}", x1 - x0 - 190, 13), 13,
                   t.TEXT, True, tags=tag)
            c.glow_text(x1 - 150, y0 + 14, countdown(coming.at - now), 19, t.CYAN, t.CYAN, tags=tag)
        else:
            c.text(x0 + 12, y0 + 25, "None known from the enabled sources", 12, t.MUTED, tags=tag)
        box = (x0, y0 + 60, x1, y1)
        c.panel(box, t.CYAN, 12, 45, tags=tag)
        fits = max(1, int((box[3] - box[1] - 68) // 22))
        self._mi_page = min(self._mi_page, max(0, (len(events) - 1) // fits))
        shown = events[self._mi_page * fits:][:fits]
        columns = (("WHEN", .12), ("CUR", .045), ("IMPACT*", .07), ("EVENT", .34), ("PREVIOUS", .07),
                   ("FORECAST", .07), ("ACTUAL", .07), ("STATUS", .095), ("SOURCE", .12))
        rows, colors = [], []
        for e in shown:
            when = time.strftime("%a %d %b" if e.all_day else "%a %d %H:%M", time.localtime(e.at))
            state = "Time passed" if e.released(now) else f"in {countdown(e.at - now)}"
            rows.append((when, e.currency, e.impact, e.name, e.previous or "—", e.forecast or "—", e.actual or "—",
                         "Released" if e.actual else state, e.source))
            colors.append((None, None, _IMPACT[e.impact], None, None, None, t.GREEN if e.actual else None,
                           t.MUTED if e.released(now) else t.CYAN, t.MUTED))
        w.table(c, (box[0] + 8, box[1] + 8, box[2] - 8, box[3] - 44), columns, rows, tag, colors=colors)
        if not events:
            w.empty(c, box, "No events match these filters" if everything else "No calendar data yet", tag)
        c.text(box[0] + 12, box[3] - 42, w.fit(
            "*Impact is this app's rating by release name. Official calendars give no forecast/actual values; "
            "import a CSV from a licensed source to fill them.", box[2] - box[0] - 24, 8.5), 8.5, t.DIM, tags=tag)
        self._mi_pager(tag, box, len(events), fits)

    def _mi_news(self, tag, now):
        c = self.canvas
        x0, y0, x1, y1 = self._mi_box
        category, needle = self.mi_category.get(), self.mi_search.get().strip().lower()
        items = [a for a in self.controller.intel.all_articles()
                 if (category == "All categories" or a.category == category)
                 and (not needle or needle in f"{a.title} {a.summary} {a.source}".lower())]
        side = max(250, (x1 - x0) * .32)
        box = (x0, y0, x1 - side - 8, y1)
        c.panel(box, t.CYAN, 12, 45, tags=tag)
        fits = max(1, int((box[3] - box[1] - 62) // 22))
        self._mi_page = min(self._mi_page, max(0, (len(items) - 1) // fits))
        shown = self._mi_rows = items[self._mi_page * fits:][:fits]
        rows = [("—" if a.at is None else time.strftime("%d %b %H:%M", time.localtime(a.at)), a.source, a.category,
                 a.title) for a in shown]
        selected = next((i for i, a in enumerate(shown) if a.id == self._mi_selected), -1)
        w.table(c, (box[0] + 8, box[1] + 8, box[2] - 8, box[3] - 30),
                (("PUBLISHED", .13), ("SOURCE", .15), ("CATEGORY", .14), ("HEADLINE", .58)), rows, tag,
                self.open_article, selected=selected)
        if not items:
            w.empty(c, box, "No articles match" if self.controller.intel.all_articles() else "No news fetched yet",
                    tag)
        self._mi_pager(tag, box, len(items), fits)
        side_box = (x1 - side, y0, x1, y1)
        c.panel(side_box, t.VIOLET, 12, 55, tags=tag)
        c.text(x1 - side + 12, y0 + 10, "ARTICLE", 10, t.VIOLET, True, tags=tag)
        item = next((a for a in items if a.id == self._mi_selected), None)
        if item is None:
            w.empty(c, side_box, "Select a headline", tag)
            return
        y = y0 + 34
        y += self._wrap(x1 - side + 12, y, side - 24, item.title, 12.5, t.TEXT, tags=tag) + 10
        stamp = "time not given" if item.at is None else time.strftime("%d %b %Y %H:%M", time.localtime(item.at))
        y += self._wrap(x1 - side + 12, y, side - 24, f"{item.source}  ·  {stamp}", 9.5, t.MUTED, tags=tag) + 10
        self._wrap(x1 - side + 12, y, side - 24, item.summary or "No description provided.", 10.5, t.TEXT, tags=tag)
        if item.link:
            button = (x1 - side + 12, y1 - 36, x1 - 12, y1 - 10)
            c.round_rect(button, 8, "#173A63", t.CYAN, tags=(tag, "milink"))
            c.text((button[0] + button[2]) / 2, (button[1] + button[3]) / 2, "Open original article ↗", 10.5,
                   t.TEXT, True, anchor="center", tags=(tag, "milink"))
            c.tag_bind("milink", "<ButtonRelease-1>", lambda _e: self.open_link())

    def _mi_sessions(self, tag, now):
        c = self.canvas
        x0, y0, x1, y1 = self._mi_box
        utc = datetime.fromtimestamp(now, timezone.utc)
        market = self.market
        broker = ("Connect MT5" if market.link not in (md.CONNECTED, md.SIMULATED) else
                  time.strftime("%H:%M:%S", time.gmtime(now + market.server_offset)))
        clocks = (("Your time", time.strftime("%H:%M:%S", time.localtime(now))),
                  ("Broker server time", broker), ("UTC", utc.strftime("%H:%M:%S")))
        width = (x1 - x0 - 12) / 3
        for i, (label, value) in enumerate(clocks):
            x = x0 + i * (width + 6)
            w.card(c, (x, y0, x + width, y0 + 54), label, value, t.CYAN, t.VIOLET, tag)
        states = [status(s, utc) for s in SESSIONS]
        width = (x1 - x0 - 18) / 4
        bottom = y0 + 62 + max(150, (y1 - y0 - 62) * .55)
        for i, (session, state) in enumerate(zip(SESSIONS, states)):
            box = (x0 + i * (width + 6), y0 + 62, x0 + i * (width + 6) + width, bottom)
            accent = t.GREEN if state.is_open else t.DIM
            c.panel(box, accent, 14, 80 if state.is_open else 35, tags=tag)
            cx, top = (box[0] + box[2]) / 2, box[1]
            c.text(cx, top + 16, session.name.upper(), 13, t.TEXT, True, anchor="center", tags=tag)
            c.text(cx, top + 38, "OPEN" if state.is_open else "CLOSED", 11, accent, True, anchor="center", tags=tag)
            c.glow_text(cx - 48, top + 52, state.local.strftime("%H:%M"), 26, t.TEXT, accent, tags=tag)
            c.text(cx, top + 100, f"{'Closes' if state.is_open else 'Opens'} in "
                   f"{countdown((state.changes_at - utc).total_seconds())}", 10.5, t.MUTED, anchor="center", tags=tag)
            c.text(cx, top + 118, f"{session.opens:%H:%M}–{session.closes:%H:%M} local", 9, t.DIM, anchor="center",
                   tags=tag)
        plot = w.frame(c, (x0, bottom + 8, x1, y1), "24-HOUR VIEW (UTC)  ·  overlaps are where bars stack",
                       t.CYAN, tag)
        px0, py0, px1, py1 = plot
        left = px0 + 66
        step = (py1 - py0 - 14) / len(SESSIONS)
        midnight = utc.replace(hour=0, minute=0, second=0, microsecond=0)
        hour_x = lambda h: left + (px1 - left) * h / 24
        for hour in range(0, 25, 3):
            c.seg([(hour_x(hour), py0), (hour_x(hour), py1 - 12)], t.GRID, tags=tag)
            c.text(hour_x(hour), py1 - 4, f"{hour:02d}", 8.5, t.DIM, anchor="center", tags=tag)
        for i, session in enumerate(SESSIONS):
            y = py0 + i * step
            c.text(px0, y + step / 2, session.name, 9.5, t.TEXT, anchor="w", tags=tag)
            for start, end in _spans(session, midnight):
                c.round_rect((hour_x(start), y + 2, hour_x(end), y + step - 3), 4,
                             "#1C7A55" if states[i].is_open else "#2A3A78", tags=tag)
        x = hour_x(utc.hour + utc.minute / 60)
        c.seg([(x, py0), (x, py1 - 12)], t.AMBER, 2, tags=tag)

    def _mi_market(self, tag, _now):
        c = self.canvas
        x0, y0, x1, y1 = self._mi_box
        width = (x1 - x0 - 18) / 4
        for i, quote in enumerate(self.market.quotes):
            box = (x0 + i * (width + 6), y0, x0 + i * (width + 6) + width, y1)
            live = quote.status == md.LIVE_TICK
            accent = t.CYAN if live else t.DIM
            c.panel(box, accent, 14, 70, tags=tag)
            c.text(box[0] + 12, y0 + 10, quote.key, 14, t.TEXT, True, tags=tag)
            c.text(box[0] + 12, y0 + 30, w.fit(quote.name, width - 24, 9.5), 9.5, t.MUTED, tags=tag)
            price = lambda v: "—" if v is None else f"{v:,.{quote.digits}f}"
            c.glow_text(box[0] + 12, y0 + 46, price(quote.bid), 22, t.TEXT, accent, tags=tag)
            age = "—" if quote.updated is None else f"{max(0, int(time.time() - quote.updated))}s ago"
            rows = (("Status", quote.status, t.GREEN if live else t.AMBER), ("Bid", price(quote.bid)),
                    ("Ask", price(quote.ask)), ("Spread", price(quote.spread)),
                    ("Day change", "—" if quote.change_pct is None else f"{quote.change_pct:+.2f}%",
                     w.tone(quote.change_pct)),
                    ("Day high", price(quote.high)), ("Day low", price(quote.low)),
                    ("Previous close", price(quote.previous_close)),
                    ("Tick volume today", "—" if quote.day_volume is None else f"{quote.day_volume:,.0f}"),
                    ("Avg M5 range", price(quote.volatility)), ("Last tick", age),
                    ("Broker trading", quote.trade_mode or "—"),
                    ("Copier", "Trading off" if quote.key == "BTCXAU" and not self.btcxau_on() else "Signals accepted"))
            step = max(17, min(26, (y1 - y0 - 96) / len(rows)))
            w.pairs(c, (box[0] + 7, y0 + 88, box[2] - 7, y1 - 6), rows, tag, step)

    def _mi_alerts(self, tag, _now):
        c = self.canvas
        x0, y0, x1, y1 = self._mi_box
        intel = self.controller.intel
        mid = x0 + (x1 - x0) / 2
        for box, title, accent in (((x0, y0, mid - 4, y1), "NOTIFY ME ABOUT", t.CYAN),
                                   ((mid + 4, y0, x1, y1), "SOURCES", t.VIOLET)):
            c.panel(box, accent, 12, 55, tags=tag)
            c.text(box[0] + 12, box[1] + 10, title, 10.5, accent, True, tags=tag)
        for i, (name, label) in enumerate(mi.ALERTS.items()):
            y = y0 + 38 + i * 34
            button = self._mi_alert_buttons[name]
            on = intel.alerts[name]
            button.text, button.accent = "On" if on else "Off", t.GREEN if on else t.DIM
            button.draw((x0 + 12, y, x0 + 62, y + 26))
            c.text(x0 + 72, y + 13, w.fit(label, mid - x0 - 90, 10.5), 10.5, t.TEXT, anchor="w", tags=tag)
        self._wrap(x0 + 12, y0 + 38 + len(mi.ALERTS) * 34 + 8, mid - x0 - 30,
                   "Alerts are information only. They never pause trading, close positions, move stops or change "
                   "risk settings.", 9.5, t.MUTED, tags=tag)
        sources = (*mi.CALENDARS, *mi.FEEDS)
        step = max(24, min(34, (y1 - y0 - 40) / len(sources)))
        for i, source in enumerate(sources):
            y = y0 + 34 + i * step
            button = self._mi_source_buttons[source.name]
            on = source.name not in intel.disabled
            button.text, button.accent = "On" if on else "Off", t.GREEN if on else t.DIM
            button.draw((mid + 16, y, mid + 64, y + step - 4))
            state = ("failed" if source.name in intel.errors else
                     time.strftime("%H:%M", time.localtime(intel.fetched[source.name]))
                     if source.name in intel.fetched else "not fetched")
            c.text(mid + 74, y + step / 2 - 2, w.fit(source.name, x1 - mid - 170, 10), 10, t.TEXT, anchor="w",
                   tags=tag)
            c.text(x1 - 16, y + step / 2 - 2, state, 9.5, t.RED if state == "failed" else t.MUTED, anchor="e",
                   tags=tag)


def _spans(session, midnight):
    """The session's hours within one UTC day, as (start, end) hour pairs."""
    spans = []
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(session.zone)
    for offset in (-1, 0, 1):
        day = (midnight + timedelta(days=offset)).date()
        if day.weekday() >= 5:
            continue
        opens = datetime.combine(day, session.opens, zone)
        closes = datetime.combine(day, session.closes, zone)
        start = max(0.0, (opens - midnight).total_seconds() / 3600)
        end = min(24.0, (closes - midnight).total_seconds() / 3600)
        if end > start:
            spans.append((start, end))
    return spans
