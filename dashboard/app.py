"""CustomTkinter window with a neon canvas. Talks only to CopierController."""

from __future__ import annotations

import queue
import sys
import time
from collections import deque
from dataclasses import replace
from tkinter import TclError, messagebox
from typing import Callable, Optional

import customtkinter as ctk

import mt5_link
from dashboard import __version__, market as md, models as m, theme as t
from dashboard.chart import OVERLAYS, Chart, price_text
from dashboard.controller import CopierController
from dashboard.diagnostics import classify
from dashboard.neon import (NeonButton, Surface, TextHandle, backdrop, bar_image, brand_image, gauge_image,
                            mix)
from dashboard.analytics_page import AnalyticsPage
from dashboard.intelligence_page import IntelligencePage
from dashboard.market_intel_page import MarketIntelPage
from dashboard.strategy_page import StrategyPage
from dashboard.providers_page import ProvidersPage
from dashboard.profiles_page import ProfilesPage
from dashboard.pages import PagesMixin

NAV = (("TRADING", ("Dashboard", "Market Watch")),
       ("ANALYTICS", ("Performance Analytics", "Strategy Lab")),
       ("INTELLIGENCE", ("Trade Intelligence", "Market Intelligence", "Channels & Groups")),
       ("CONFIGURATION", ("Symbol Mapping", "Risk Settings", "Connection & Setup", "Profiles & Preferences")),
       ("SYSTEM", ("System Logs",)))
PAGES = tuple(name for _, names in NAV for name in names)
ICONS = {"Dashboard": 0, "Market Watch": 1, "Channels & Groups": 2, "Symbol Mapping": 3, "Risk Settings": 4,
         "System Logs": 5, "Connection & Setup": 6, "Performance Analytics": 7, "Trade Intelligence": 8,
         "Strategy Lab": 9, "Market Intelligence": 10, "Profiles & Preferences": 11}
COLUMNS = (("TIME", .10), ("CHANNEL", .24), ("SYMBOL", .13), ("TYPE", .09), ("LOT", .08), ("SL / TP", .23),
           ("STATUS", .13))
QUICK = (("BASE_LAYER_LOTS", "Lot size"), ("ENFORCE_HIGH_RISK_LOT_CAP", "Lot cap"),
         ("EMERGENCY_CUTOFF_LOSS_PCT", "Max drawdown %"), ("MAGIC_NUMBER", "Magic number"))
_STATUS_TINT = {md.LIVE_TICK: t.GREEN, md.WAITING: t.AMBER, md.STALE: t.AMBER, md.CLOSED: t.AMBER,
                md.UNAVAILABLE: t.AMBER, md.OFFLINE: t.DIM}


def _money(value: Optional[float], currency: str, signed: bool = False) -> str:
    if value is None:
        return "Unavailable"
    return f"{value:{'+' if signed else ''},.2f} {currency}".strip()


def _button(master, text, command, color=t.BG_2, **kwargs):
    return ctk.CTkButton(master, text=text, command=command, fg_color=color, hover_color=mix(color, t.CYAN, .25),
                         border_color=t.BORDER, border_width=1, text_color=t.TEXT, **kwargs)


def _label(master, text="", size=13, color=t.TEXT, bold=False, **kwargs):
    font = ctk.CTkFont(size=size, weight="bold" if bold else "normal")
    return ctk.CTkLabel(master, text=text, font=font, text_color=color, **kwargs)


class LogConsole(ctk.CTkFrame):
    def __init__(self, master, searchable: bool = False, actions: Optional[tuple] = None):
        super().__init__(master, fg_color=t.CONSOLE, border_width=0, corner_radius=8, bg_color=t.CONSOLE)
        self.pack_propagate(False)
        self.entries: list = []
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=10, pady=(5, 0))
        _label(bar, "SYSTEM LOG" if searchable else "LIVE TERMINAL", 12, t.VIOLET, True).pack(side="left")
        _button(bar, "Clear display", self.clear, width=100, height=22).pack(side="right")
        self.autoscroll = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(bar, text="Auto-scroll", variable=self.autoscroll, fg_color=t.VIOLET,
                        text_color=t.MUTED, checkbox_width=16, checkbox_height=16).pack(side="right", padx=10)
        self.level = ctk.StringVar(value="ALL")
        self.connection = ctk.StringVar(value="All sources")
        self.search = ctk.StringVar()
        if searchable:
            tools = ctk.CTkFrame(self, fg_color="transparent")
            tools.pack(fill="x", padx=10, pady=(4, 0))
            export, folder = actions
            for text, command in (("Export", lambda: export(self.lines())), ("Copy selected", self.copy_selected),
                                  ("Open log folder", folder)):
                _button(tools, text, command, width=92, height=22).pack(side="right", padx=(4, 0))
            filters = ctk.CTkFrame(self, fg_color="transparent")
            filters.pack(fill="x", padx=10, pady=(4, 0))
            for values, variable, width in ((["ALL", *t.LEVEL_COLORS], self.level, 100),
                                            (["All sources", "Telegram", "MT5", "Engine", "Market data"],
                                             self.connection, 124)):
                ctk.CTkOptionMenu(filters, values=values, variable=variable, width=width, height=22,
                                  fg_color=t.BG_2, button_color=t.BORDER, dynamic_resizing=False,
                                  command=lambda _=None: self.redraw()).pack(side="left", padx=(0, 6))
            _label(filters, "Search", 12, t.MUTED).pack(side="left", padx=(4, 6))
            ctk.CTkEntry(filters, textvariable=self.search, width=80, height=22, fg_color=t.BG_2,
                         border_color=t.BORDER).pack(side="left", fill="x", expand=True)
            self.search.trace_add("write", lambda *_: self.redraw())
        self.text = ctk.CTkTextbox(self, fg_color=t.CONSOLE, height=40, wrap="word",
                                   font=ctk.CTkFont(family="Consolas", size=12))
        self.text.pack(fill="both", expand=True, padx=6, pady=(2, 6))
        for level, color in t.LEVEL_COLORS.items():
            self.text.tag_config(level, foreground=color)
        self.text.tag_config("stamp", foreground=t.DIM)
        self.text.configure(state="disabled")

    def _visible(self, entry) -> bool:
        level, needle = self.level.get(), self.search.get().lower()
        source = self.connection.get()
        return ((level == "ALL" or entry[2] == level) and needle in entry[3].lower()
                and (source == "All sources" or classify(entry[3]) == source))

    def lines(self) -> list:
        """The filtered entries as text (already redacted when they were recorded)."""
        return [f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(c))}  {level:<7}  {message}"
                for _, c, level, message in self.entries if self._visible((0, c, level, message))]

    def copy_selected(self) -> None:
        try:
            text = self.text.get("sel.first", "sel.last")
        except TclError:  # nothing selected
            return
        self.clipboard_clear()
        self.clipboard_append(text)

    def add(self, entries) -> None:
        if not entries:
            return
        self.entries = (self.entries + list(entries))[-1000:]
        self._write([e for e in entries if self._visible(e)])

    def _write(self, entries) -> None:
        self.text.configure(state="normal")
        for _, created, level, message in entries:
            stamp = time.strftime("%H:%M:%S", time.localtime(created))
            self.text.insert("end", f"{stamp}  ", "stamp")
            self.text.insert("end", f"{level:<7}  {message}\n", level)
        lines = int(self.text.index("end-1c").split(".")[0])
        if lines > 1200:
            self.text.delete("1.0", f"{lines - 1000}.0")
        if self.autoscroll.get():
            self.text.see("end")
        self.text.configure(state="disabled")

    def redraw(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self._write([e for e in self.entries if self._visible(e)])

    def clear(self) -> None:
        self.entries = []
        self.redraw()


class DashboardApp(ProfilesPage, ProvidersPage, StrategyPage, MarketIntelPage, IntelligencePage, AnalyticsPage, PagesMixin, ctk.CTk):
    def __init__(self, controller: CopierController, confirm: Optional[Callable[[str, str], bool]] = None,
                 poll_ms: int = 250):
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=t.BG)
        self.controller = controller
        self.confirm = confirm or (lambda title, body: messagebox.askyesno(title, body, parent=self))
        self.poll_ms = poll_ms
        self.title("Telegram → MT5 Copier")
        self.k = ctk.ScalingTracker.get_window_scaling(self)
        screen_w, screen_h = self.winfo_screenwidth() / self.k, self.winfo_screenheight() / self.k
        self._initial = (int(min(1280, screen_w)), int(min(800, screen_h - 72)))
        self.geometry("%dx%d" % self._initial)
        self.minsize(1000, 620)
        if sys.platform == "win32" and screen_w <= 1400:
            self.after(250, lambda: self.state("zoomed"))
        self._log_seq = 0
        self._seen: dict = {}
        self._regions: dict = {}
        self._size = None
        self._closing = False
        self._scroll = {"signals": 0, "positions": 0}
        self._flash: dict = {}
        self._gauge = 0.0
        self._history = deque(maxlen=240)
        self.current_page = "Dashboard"
        self.snap = controller.get_dashboard_snapshot()
        self.market = controller.get_market_snapshot()

        self.canvas = Surface(self, self.k)
        self.canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self.chart = Chart(self.canvas)
        self._build_widgets()
        self._hover_boxes: list = []
        self.canvas.bind("<Motion>", self._hover_cards, add="+")
        self.canvas.bind("<Configure>", self._configured, add="+")
        self.canvas.bind_all("<MouseWheel>", lambda e: self._table_wheel(e, -1 if e.delta > 0 else 1), add="+")
        self.canvas.bind_all("<Button-4>", lambda e: self._table_wheel(e, -1), add="+")
        self.canvas.bind_all("<Button-5>", lambda e: self._table_wheel(e, 1), add="+")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.layout()
        self._poll()
        self._pulse(False)

    # -- widgets (created once, positioned by layout) -------------------------
    def _build_widgets(self):
        c = self.canvas
        self.kpi = {key: (TextHandle("—"), TextHandle()) for key in ("balance", "pl", "signals")}
        self.detail = TextHandle(color=t.AMBER)
        self.nav = {name: NeonButton(c, name, lambda n=name: self.show_page(n), size=11, icon=ICONS[name])
                    for name in PAGES}
        self.collapsed: set = set()
        self.status_button = NeonButton(c, "ENGINE STOPPED", self.toggle_engine, t.RED, 12)
        self.mt5_button = NeonButton(c, "CONNECT MT5", self.toggle_mt5, t.CYAN)
        self.quick_button = NeonButton(c, "Edit risk settings", lambda: self.show_page("Risk Settings"), t.VIOLET)
        self.simulate_button = NeonButton(c, "SIMULATE SIGNAL", self.controller.simulate_signal, t.VIOLET, 10)
        self.stop_button = NeonButton(c, "■ STOP ENGINE", self.stop_engine, t.RED, 10)
        self.pause_button = NeonButton(c, "PAUSE PARSING", self.controller.toggle_pause, t.AMBER, 10)
        self.instrument_buttons = {
            i.key: NeonButton(c, i.key, lambda k=i.key: self.select_chart(key=k), size=13) for i in md.INSTRUMENTS}
        self.timeframe_buttons = {
            tf: NeonButton(c, tf, lambda v=tf: self.select_chart(timeframe=v), size=10) for tf in md.TIMEFRAMES}
        self.chart_mode_button = NeonButton(c, "Candles", self.toggle_chart_mode, t.VIOLET, 10)
        self.zoom_in_button = NeonButton(c, "+", lambda: self.chart.zoom(-1), size=13)
        self.zoom_out_button = NeonButton(c, "−", lambda: self.chart.zoom(1), size=13)
        self.latest_button = NeonButton(c, "Latest", self.chart.latest, size=10)
        self.refresh_button = NeonButton(c, "500 ms", self.cycle_refresh, size=10)
        self.reset_button = NeonButton(c, "Reset", self.chart.reset, size=10)
        self.auto_button = NeonButton(c, "Auto", self.chart.toggle_auto, size=10)
        self.full_button = NeonButton(c, "Full screen", self.toggle_fullscreen, t.VIOLET, 10)
        self.fullscreen = False
        self.toast = ctk.CTkButton(self, text="", command=self.dismiss_toast, fg_color="#173A63",
                                   hover_color="#1F4E8C", text_color=t.TEXT, border_width=1, border_color=t.CYAN,
                                   height=38, corner_radius=10)
        self.overlay_var = ctk.StringVar(value="Overlays")
        self.overlay_menu = ctk.CTkOptionMenu(self, values=["—"], command=self.toggle_overlay,
                                              variable=self.overlay_var, fg_color=t.WELL, bg_color=t.PANEL,
                                              button_color=t.BORDER, dynamic_resizing=False, width=104, height=24)
        self._overlay_values()
        self.bind("<Escape>", lambda _e: self.fullscreen and self.toggle_fullscreen())
        self._buttons = [*self.nav.values(), self.status_button, self.mt5_button, self.quick_button,
                         self.simulate_button, self.stop_button, self.pause_button,
                         *self.instrument_buttons.values(), *self.timeframe_buttons.values(),
                         self.chart_mode_button, self.zoom_in_button, self.zoom_out_button, self.latest_button,
                         self.refresh_button, self.reset_button, self.auto_button, self.full_button]
        live = "Dry run" if self.controller.store.is_dry_run() else "Live"
        self.live_label = live
        self.mode_switch = ctk.CTkSegmentedButton(
            self, values=["Simulation", live], selected_color=t.VIOLET, selected_hover_color=t.VIOLET,
            fg_color=t.WELL, unselected_color=t.WELL, bg_color=t.BG_2, width=190, height=30, corner_radius=14,
            dynamic_resizing=False,
            command=lambda v: self.controller.set_simulation(v == "Simulation"))
        self.mode_switch.set("Simulation" if self.controller.simulation else live)

        self.console = LogConsole(self)
        self.log_view = LogConsole(self, searchable=True, actions=(self.export_logs, self.open_log_folder))
        self._build_pages()
        self._build_analytics()
        self._build_intelligence()
        self._build_market_intel()
        self._build_strategy()
        self._build_providers()
        self._build_profiles()
        self._toast_until, self._toast_text = 0.0, ""
        self._alerts_at = 0.0

    def _place(self, widget, x, y, w, h):
        widget.configure(width=max(20, int(w)), height=max(20, int(h)))
        widget.place(x=int(x), y=int(y))

    # -- layout ---------------------------------------------------------------
    def _configured(self, event):
        size = (event.width, event.height)
        if size != self._size and event.width > 200:
            self._size = size
            if getattr(self, "_relayout", None):
                self.after_cancel(self._relayout)
            self._relayout = self.after(60, self.layout)

    def _dimensions(self):
        if self._size:
            return self._size[0] / self.k, self._size[1] / self.k
        return self._initial

    def layout(self):
        """Rebuild the static layer for the current page and window size."""
        self._relayout = None
        c = self.canvas
        W, H = self.W, self.H = self._dimensions()
        for button in self._buttons:
            button.box = None
        c.delete("all")
        self._hover_boxes = []
        self.chart.box = None
        self.chart.reset_view()
        self._regions.clear()
        for widget in (self.console, self.log_view, self.overlay_menu, *self._page_widgets):
            widget.place_forget()
        pixels = (max(1, int(W * self.k)), max(1, int(H * self.k)))
        c.create_image(0, 0, image=c.photo(("backdrop", pixels), backdrop(*pixels)), anchor="nw")
        self._draw_chrome(W, H)
        {"Dashboard": self._layout_dashboard, "Market Watch": self._layout_market,
         "Channels & Groups": self._layout_providers, "Symbol Mapping": self._layout_symbols,
         "Risk Settings": self._layout_risk, "System Logs": self._layout_logs,
         "Connection & Setup": self._layout_setup,
         "Performance Analytics": self._layout_analytics,
         "Trade Intelligence": self._layout_intelligence,
         "Market Intelligence": self._layout_market_intel,
         "Strategy Lab": self._layout_strategy,
         "Profiles & Preferences": self._layout_profiles}[self.current_page](202, 70, W - 12, H - 12)
        self.paint()

    def _draw_chrome(self, W, H):
        c, k = self.canvas, self.k
        header = (int(W * k), int(58 * k))
        c.picture(0, 0, ("header", header), bar_image(*header, False))
        for x0, x1, color in ((0, W / 3, t.CYAN), (W / 3, W * 2 / 3, t.VIOLET), (W * 2 / 3, W, t.MAGENTA)):
            c.neon_line([(x0, 58), (x1, 58)], color, 1.6)
        c.seg([(0, 61), (W, 61)], "#02030A", 3)
        brand = brand_image(k)
        c.picture(0, 0, ("brand", k), brand, tags=("brand",))
        self._brand_width = brand.width / k
        side = (int(190 * k), int((H - 62) * k))
        c.picture(0, 62, ("sidebar", side), bar_image(*side, True))
        c.seg([(190, 62), (190, H)], mix("#8FA6DD", t.VIOLET, .5), 1.4)
        c.seg([(193, 62), (193, H)], "#02030A", 3)
        limit = H - 120  # the MT5 and engine buttons live below this
        shown = sum(len(names) for group, names in NAV if group not in self.collapsed)
        step = max(22, min(31, (limit - 66 - 16 * len(NAV)) / max(1, shown)))
        y = 66
        for number, (group, names) in enumerate(NAV):
            closed = group in self.collapsed
            tag = f"group{number}"
            c.text(16, y + 8, f"{'▸' if closed else '▾'}  {group}", 8.5, t.MUTED, True, anchor="w", tags=tag)
            c.tag_bind(tag, "<ButtonRelease-1>", lambda _e, g=group: self.toggle_group(g))
            y += 16
            for name in names:
                if closed:
                    continue
                button = self.nav[name]
                button.accent = t.CYAN if name == self.current_page else t.DIM
                button.draw((12, y, 178, y + step - 3))
                y += step
        self._quick_at = None
        if limit - y >= 150:  # quick controls only when there is room under the menu
            top = y + 6
            bottom = min(limit, top + 28 + 4 * 31 + 42)
            c.panel((10, top, 180, bottom), t.VIOLET, glow=80)
            c.text(22, top + 9, "QUICK CONTROLS", 9.5, t.VIOLET, True)
            self._quick_at = (top + 27, min(31, (bottom - top - 60) / 4))
            self.quick_button.draw((20, bottom - 31, 170, bottom - 9))
        self.mt5_button.draw((12, H - 114, 178, H - 86))
        self.status_button.draw((10, H - 74, 180, H - 12))

    def _layout_dashboard(self, x0, y0, x1, y1):
        c = self.canvas
        compact = self.H < 730
        width = (x1 - x0 - 28) / 3
        self._kpi_boxes = [(x0 + i * (width + 14), y0 + 2, x0 + i * (width + 14) + width, y0 + 106) for i in range(3)]
        for i, (box, accent) in enumerate(zip(self._kpi_boxes, (t.CYAN, t.GREEN, t.VIOLET))):
            c.panel(box, accent, 14, 130)
            c.text(box[0] + 16, box[1] + 11, ("ACCOUNT BALANCE", "FLOATING P/L", "SIGNALS TODAY")[i], 9.5,
                   t.MUTED, True)
            outline = c.round_rect((box[0] - 2, box[1] - 2, box[2] + 2, box[3] + 2), 16, outline="", width=2)
            self._hover_boxes.append((box, outline, accent))
        c.text(x0 + 2, y0 + 156, "MARKET WATCH", 11, t.TEXT, True)
        self._metric_top = y0 + 112
        card_top, card_h = y0 + 176, 128 if compact else 172
        card_w = (x1 - x0 - 36) / 4
        self._card_boxes = [(x0 + i * (card_w + 12), card_top, x0 + i * (card_w + 12) + card_w, card_top + card_h)
                            for i in range(4)]
        terminal_h = 100 if compact else max(108, min(170, self.H * .19))
        table = self._table_box = (x0, card_top + card_h + 16, x1, y1 - terminal_h - 14)
        c.panel(table, t.CYAN)
        c.text(x0 + 16, table[1] + 12, "LIVE SIGNAL EXECUTIONS", 11.5, t.TEXT, True)
        self.pause_button.draw((x1 - 134, table[1] + 7, x1 - 10, table[1] + 33))
        self.stop_button.draw((x1 - 254, table[1] + 7, x1 - 142, table[1] + 33))
        self.simulate_button.draw((x1 - 396, table[1] + 7, x1 - 262, table[1] + 33))
        c.well((x0 + 10, table[1] + 44, x1 - 10, table[3] - 10), t.CYAN, 10)
        c.key((x0 + 14, table[1] + 47, x1 - 14, table[1] + 66), "#1F4E8C", 6, lit=False)
        c.neon_line([(x0 + 22, table[1] + 67), (x1 - 22, table[1] + 67)], t.CYAN, 1)
        x = x0 + 18
        for name, share in COLUMNS:
            c.text(x, table[1] + 56.5, name, 9.5, t.CYAN, True, anchor="w")
            x += share * (x1 - x0 - 30)
        c.panel((x0, y1 - terminal_h, x1, y1), t.VIOLET, top="#141A38", bottom="#0A0E22")
        self._place(self.console, x0 + 8, y1 - terminal_h + 8, x1 - x0 - 16, terminal_h - 16)

    def _hover_cards(self, event):
        x, y = event.x / self.k, event.y / self.k
        for box, item, accent in self._hover_boxes:
            inside = box[0] <= x <= box[2] and box[1] <= y <= box[3]
            self.canvas.itemconfigure(item, outline=mix(t.BG, accent, .7) if inside else "")

    def _layout_market(self, x0, y0, x1, y1):
        c = self.canvas
        width = (x1 - x0 - 30) / 4
        self._tab_boxes = {i.key: (x0 + n * (width + 10), y0, x0 + n * (width + 10) + width, y0 + 50)
                           for n, i in enumerate(md.INSTRUMENTS)}
        table_h = max(118, min(176, self.H * .2))
        side = 236 if self.W < 1150 else 264
        chart = self._chart_panel = ((x0, y0 + 60, x1, y1) if self.fullscreen else
                                     (x0, y0 + 60, x1 - side - 12, y1 - table_h - 10))
        self._stats_box = (x1 - side, y0 + 60, x1, y1 - table_h - 10)
        self._positions_box = (x0, y1 - table_h, x1, y1)
        c.panel(chart, t.CYAN, top="#0E1730", bottom="#060A17")
        if not self.fullscreen:
            c.panel(self._stats_box, t.VIOLET)
            c.panel(self._positions_box, t.CYAN)
        x, y = chart[0] + 10, chart[1] + 9
        narrow = chart[2] - chart[0] < 620
        step = 32 if narrow else 40
        for button in self.timeframe_buttons.values():
            button.draw((x, y, x + step - 4, y + 24))
            x += step
        x += 8
        for button, w in ((self.chart_mode_button, 62 if narrow else 74), (self.zoom_out_button, 26),
                          (self.zoom_in_button, 26), (self.latest_button, 46 if narrow else 58),
                          (self.refresh_button, 52 if narrow else 66), (self.reset_button, 46),
                          (self.auto_button, 42), (self.full_button, 76)):
            if x + w > chart[2] - 8:
                x, y = chart[0] + 10, y + 30
            button.draw((x, y, x + w, y + 24))
            x += w + 4
        if x + 104 > chart[2] - 8:
            x, y = chart[0] + 10, y + 30
        self._place(self.overlay_menu, x, y, 104, 24)
        # A flat, dark plot area keeps reflections from competing with the candles.
        c.well((chart[0] + 7, y + 30, chart[2] - 6, chart[3] - 6), t.CYAN, 8)
        self._chart_box = (chart[0] + 14, y + 36, chart[2] - 10, chart[3] - 10)

    # -- actions --------------------------------------------------------------
    def _overlay_values(self) -> None:
        self.overlay_menu.configure(values=[f"{'✓' if n in self.chart.overlays else '   '} {n}" for n in OVERLAYS])

    def toggle_overlay(self, choice: str) -> None:
        self.chart.overlays ^= {choice.lstrip("✓ ")}
        self.overlay_var.set("Overlays")
        self._overlay_values()
        self.update_chart_history()
        self.chart.redraw()

    def update_chart_history(self) -> None:
        """Markers and accepted stop moves for the charted instrument, in broker server time."""
        self.chart.markers, self.chart.stop_lines = self.controller.chart_history(self.chart.overlays)

    def _show_alerts(self) -> None:
        """Informational pop-up in the corner; click to dismiss. Nothing else happens."""
        now = time.monotonic()
        if now - self._alerts_at >= 5:
            self._alerts_at = now
            messages = self.controller.poll_market_alerts()
            for message in messages:
                self.notifier.notify("market", message)
            if messages:
                self.show_toast("  ·  ".join(messages[:2]) + (f"  (+{len(messages) - 2} more in System Logs)"
                                                             if len(messages) > 2 else ""))
        if self._toast_text and now > self._toast_until:
            self._toast_text = ""
            self.toast.place_forget()

    def show_toast(self, text: str) -> None:
        self._toast_text, self._toast_until = text, time.monotonic() + 12
        self.toast.configure(text="ⓘ  " + text[:220])
        self.toast.place(relx=1.0, rely=1.0, x=-18, y=-18, anchor="se")
        self.toast.lift()

    def dismiss_toast(self) -> None:
        self._toast_until = 0.0

    def toggle_group(self, group: str) -> None:
        self.collapsed ^= {group}
        self.layout()

    def show_page(self, name: str) -> None:
        if name != self.current_page:
            self.current_page = name
            if self.fullscreen:
                self.fullscreen, self.full_button.text = False, "Full screen"
            self.layout()

    def select_chart(self, key: Optional[str] = None, timeframe: Optional[str] = None) -> None:
        key = key or self.controller.market.chart_key
        timeframe = timeframe or self.controller.market.timeframe
        self.chart.reset_view()
        self._scroll["positions"] = 0
        self.controller.select_chart(key, timeframe)

    def toggle_fullscreen(self) -> None:
        self.fullscreen = not self.fullscreen
        self.full_button.text = "Exit full" if self.fullscreen else "Full screen"
        self.layout()

    def toggle_chart_mode(self) -> None:
        self.chart.mode = "line" if self.chart.mode == "candles" else "candles"
        self.chart_mode_button.configure(text=self.chart.mode.title())
        self.chart.redraw()

    def cycle_refresh(self) -> None:
        choices = md.REFRESH_CHOICES
        current = self.controller.market.refresh_ms
        self.controller.set_refresh_ms(choices[(choices.index(current) + 1) % len(choices)])

    def toggle_mt5(self) -> None:
        if self.market.link in (md.DISCONNECTED, md.ERROR):
            self.controller.connect_mt5()
        else:
            self.controller.disconnect_mt5()

    def toggle_engine(self) -> None:
        if self.controller.engine_alive or (self.controller.simulation
                                            and self.controller.get_dashboard_snapshot().engine != m.STOPPED):
            self.stop_engine()
            return
        if not self.controller.simulation:
            if self.controller.store.is_dry_run():
                title, body = "Start in DRY RUN", "Start the copier in DRY RUN? No orders are sent to MT5."
            else:
                title, body = "Start LIVE trading", ("Start the copier LIVE? It will place REAL orders on your "
                                                     "MT5 account from incoming signals.")
            if not self.confirm(title, body):
                return
            self.controller.connect_mt5()
        self.controller.start_engine()

    def stop_engine(self) -> None:
        if self.controller.simulation or self.confirm(
                "Stop engine", "Stop the copier? Open positions and pending orders stay at the broker, but "
                               "trailing stops, breakeven and channel commands STOP being managed.\n\nTo block only "
                               "new trades, choose No and use Pause parsing."):
            self.controller.stop_engine()

    def close(self) -> None:
        if self._closing:
            return
        market = self.controller.get_market_snapshot()
        managed = 0 if self.controller.simulation else sum(p.bot for p in market.positions or ())
        if (self.controller.engine_alive or managed) and not self.confirm(
                "Close dashboard",
                ("The copier is running. Closing stops it. " if self.controller.engine_alive else "")
                + (f"{managed} copier position(s) are open. " if managed else "")
                + "Positions and pending orders are NOT closed, but they will no longer be managed. Close?"):
            return
        self._closing = True
        self.tray.stop()
        self.controller.shutdown()
        self._finish_close(time.monotonic() + 30)

    def _finish_close(self, deadline: float) -> None:
        if self.controller.engine_alive and time.monotonic() < deadline:
            self.after(100, self._finish_close, deadline)
            return
        self.controller.close_market()
        for pending in self.tk.splitlist(self.tk.call("after", "info")):
            self.tk.call("after", "cancel", pending)
        self.destroy()

    def _table_wheel(self, event, direction):
        if event.widget is not self.canvas:
            return
        name = {"Dashboard": "signals", "Market Watch": "positions"}.get(self.current_page)
        box = {"signals": "_table_box", "positions": "_positions_box"}.get(name)
        if box:
            x0, y0, x1, y1 = getattr(self, box)
            if x0 <= event.x / self.k <= x1 and y0 <= event.y / self.k <= y1:
                self._scroll[name] = max(0, self._scroll[name] + direction)
                self.paint()

    # -- refresh --------------------------------------------------------------
    def _poll(self) -> None:
        if self._closing:
            return
        self.refresh()
        self.after(self.poll_ms, self._poll)

    def _changed(self, name: str, value) -> bool:
        if name in self._seen and self._seen[name] == value:
            return False
        self._seen[name] = value
        return True

    def refresh(self) -> None:
        entries = self.controller.logs.since(self._log_seq)
        if entries:
            self._log_seq = entries[-1][0]
            self.console.add(entries)
            self.log_view.add(entries)
        while True:
            try:
                kind, text = self.controller.events.get_nowait()
            except queue.Empty:
                break
            self._regions.pop("quick", None)
            (messagebox.showerror if kind == "error" else messagebox.showinfo)("Copier", text, parent=self)
        snap, market = self.controller.get_dashboard_snapshot(), self.controller.get_market_snapshot()
        self.controller.check_links(snap, market)
        self._show_alerts()
        self.service_tray()
        self.render(snap, market)

    def render(self, snap: m.Snapshot, market: Optional[md.MarketSnapshot] = None) -> None:
        market = market or self.controller.get_market_snapshot()
        if not market.simulated and market.created and time.time() - market.created > 8:
            stale = tuple(replace(q, status=md.STALE) if q.status == md.LIVE_TICK else q for q in market.quotes)
            market = replace(market, quotes=stale, detail="Market data is delayed.")
        if market.link == md.CONNECTING and market.created and time.time() - market.created > 25:
            market = replace(market, link=md.ERROR, detail=f"MetaTrader 5 is not answering. {mt5_link.HELP}")
        self.snap, self.market = snap, market
        self._update_values()
        self.paint()

    def _account_view(self):
        """(currency, balance, floating, equity, credit, realised, transfers, open count) or Nones."""
        snap, market = self.snap, self.market
        if snap.mode == m.SIMULATION:
            floating = round(sum(p.profit for p in market.positions or ()), 2) if market.simulated else snap.open_pl
            balance = snap.balance
            equity = None if balance is None else balance + (floating or 0)
            return ("SIM", balance, floating, equity, 0.0, None, None,
                    len(market.positions or ()) if market.simulated else snap.active_trades)
        account = None if market.simulated else market.account
        if account and market.link == md.CONNECTED:
            return (account.currency, account.balance, account.floating, account.equity, account.credit,
                    account.realised_today, account.transfers_today, len(market.positions or ()))
        return (snap.currency, snap.balance, snap.open_pl, None, None, None, None, snap.active_trades)

    def _update_values(self) -> None:
        snap = self.snap
        currency, balance, floating, equity, credit, realised, transfers, count = self._account_view()
        sim = snap.mode == m.SIMULATION
        value, sub = self.kpi["balance"]
        value.configure(text=_money(balance, currency))
        if equity is None:
            sub.configure(text="Connect MT5 to see the broker account")
        else:
            sub.configure(text=f"Equity {equity:,.2f}  ·  Credit {credit:,.2f}" + ("  · simulated" if sim else ""))
        value, sub = self.kpi["pl"]
        value.configure(text=_money(floating, currency, signed=True),
                        text_color=t.TEXT if not floating else t.GREEN if floating > 0 else t.RED)
        parts = [] if count is None else [f"{count} open"]
        if sim and snap.day_pct is not None:
            parts.append(f"{snap.day_pct:+.2f}% realised today")
        if realised is not None:
            parts.append(f"realised today {realised:+,.2f}")
        if transfers:
            parts.append(f"deposits/withdrawals {transfers:+,.2f}")
        sub.configure(text="  ·  ".join(parts) or "Positions unavailable")
        value, sub = self.kpi["signals"]
        value.configure(text="—" if snap.received is None else str(snap.received))
        sub.configure(text="Engine not running" if snap.executed is None else
                      f"{snap.executed} executed · {snap.failed} failed")

        banner = self._state_banner()
        if snap.detail:
            banner = f"SIMULATION — {snap.detail}" if sim else f"{banner}  ·  {snap.detail}"
        elif snap.mode == m.LIVE:
            banner += "  ·  LIVE: signals place real orders"
        down = self.controller.monitor.down
        if down:
            banner = f"⚠ {' and '.join(down)} connection lost, waiting to recover  ·  {banner}"
        self.detail.configure(text=banner,
                              text_color=t.RED if down or snap.engine in (m.ERROR, m.HALTED) else t.AMBER)

        if balance is not None and floating is not None:
            point = (balance, floating)
            if not self._history or self._history[-1] != point:
                self._history.append(point)

    def _state_banner(self) -> str:
        snap, link = self.snap, self.market.link
        if snap.mode == m.SIMULATION:
            return "SIMULATION MODE"
        trading = {m.STOPPED: "Trading stopped", m.RUNNING: "Trading running", m.PAUSED: "Trading paused",
                   }.get(snap.engine, snap.engine.title())
        if link == md.CONNECTED:
            return f"{trading} — market monitoring active"
        return f"{trading} — {link}"

    # -- painting -------------------------------------------------------------
    def _region(self, name: str, key, draw: Callable[[str], None]) -> None:
        if self._regions.get(name, self) != key:
            self._regions[name] = key
            self.canvas.delete(name)
            draw(name)

    def paint(self) -> None:
        """Redraw only the parts whose data changed."""
        if not hasattr(self, "W"):
            return
        self._sync_controls()
        self._region("badges", (self.snap.telegram, self.market.link, self.snap.mode), self._paint_badges)
        values = self.controller.store.values() if "quick" not in self._regions else None
        if values is not None:
            values["MAGIC_NUMBER"] = self.controller.store.get("MAGIC_NUMBER", "777001")
            self._region("quick", True, lambda tag: self._paint_quick(tag, values))
        if self.current_page == "Dashboard":
            self._paint_dashboard()
        elif self.current_page == "Market Watch":
            self._paint_market()
        painter = {"Channels & Groups": self._paint_providers, "Symbol Mapping": self._paint_symbols,
                   "Risk Settings": self._paint_risk, "System Logs": self._paint_logs,
                   "Connection & Setup": self._paint_setup,
                   "Performance Analytics": self._paint_analytics,
                   "Trade Intelligence": self._paint_intelligence,
                   "Market Intelligence": self._paint_market_intel,
                   "Strategy Lab": self._paint_strategy,
                   "Profiles & Preferences": self._paint_profiles}.get(self.current_page)
        if painter:
            painter()

    def _sync_controls(self) -> None:
        snap, market = self.snap, self.market
        sim = snap.mode == m.SIMULATION
        wanted = "Simulation" if sim else self.live_label
        if self.mode_switch.get() != wanted:
            self.mode_switch.set(wanted)
        self.simulate_button.configure(state="normal" if sim else "disabled")
        stopped = snap.engine in (m.STOPPED, m.ERROR)
        color = {m.RUNNING: t.GREEN, m.PAUSED: t.AMBER, m.STARTING: t.AMBER, m.STOPPING: t.AMBER}.get(
            snap.engine, t.RED)
        short = "Simulated" if sim else snap.mode.title()
        self.status_button.configure(text=snap.engine, accent=color,
                                     subtitle=f"{short} · click to {'start' if stopped else 'stop'}")
        self.pause_button.configure(text="RESUME PARSING" if snap.paused else "PAUSE PARSING")
        self.stop_button.configure(state="disabled" if stopped else "normal")
        if sim:
            self.mt5_button.configure(text="SIMULATED FEED", state="disabled")
        else:
            off = market.link in (md.DISCONNECTED, md.ERROR)
            self.mt5_button.configure(text="CONNECT MT5" if off else "DISCONNECT MT5", state="normal",
                                      accent=t.CYAN if off else t.MAGENTA)
        self.refresh_button.configure(text=f"{self.controller.market.refresh_ms} ms")

    def _paint_badges(self, tag):
        c, snap, link = self.canvas, self.snap, self.market.link
        sim = snap.mode == m.SIMULATION
        tone = lambda text: t.GREEN if text.endswith(" CONNECTED") else t.RED if (
            "DISCONNECTED" in text or "ERROR" in text or "LOST" in text) else t.AMBER
        mode_color = t.MAGENTA if sim else t.AMBER if snap.mode == m.DRY_RUN else t.RED
        items = [(snap.telegram, tone(snap.telegram)),
                 ("MT5 SIMULATED" if link == md.SIMULATED else link, tone(link)), (snap.mode, mode_color)]
        x = self.W - 66
        if self.W < 1180:
            items = [(text.replace("TELEGRAM", "TG").replace("SIMULATION MODE", "SIMULATION"), color)
                     for text, color in items]
        for text, color in reversed(items):
            width = 30 + len(text) * 6.6
            x -= width + 10
            c.key((x, 15, x + width, 42), color, 13, tags=tag)
            c.dot(x + 14, 29, color, 3, tags=(tag, "pulse") if color == t.GREEN else (tag,))
            c.text(x + 24, 29, text, 10, t.TEXT, True, anchor="w", tags=tag)
        c.badge((self.W - 62, 19, self.W - 10, 39), f"v{__version__}", t.CYAN, 9.5, tags=tag)
        # Centre the mode control in the gap between the brand and the badges; never over the title.
        left = self._brand_width + 8
        width = max(140, min(190, x - left - 24))
        at = left + max(8, min((x - left - width) / 2, 220))
        c.well((at - 5, 11, at + width + 5, 47), t.VIOLET, 17, tags=tag)
        self.mode_switch.configure(width=int(width))
        self.mode_switch.place(x=int(at), y=14)

    def _paint_quick(self, tag, values):
        c = self.canvas
        if not self._quick_at:
            return
        top, step = self._quick_at
        for i, (key, name) in enumerate(QUICK):
            y = top + i * step
            text = {"true": "ON", "false": "OFF"}.get(values.get(key, "").lower(), values.get(key, "—"))
            if key == "BASE_LAYER_LOTS":
                lots = [v.strip() for v in text.strip("[]").split(",")]
                text = f"{lots[0]} × {len(lots)}" if len(set(lots)) == 1 else " ".join(lots)
            c.well((20, y, 170, y + step - 4), t.VIOLET, 7, tags=tag)
            c.text(28, y + (step - 4) / 2, name, 10, t.MUTED, anchor="w", tags=tag)
            c.text(162, y + (step - 4) / 2, text[-18:].strip("[]"), 9.5 if len(text) > 8 else 10.5, t.TEXT, True,
                   anchor="e", tags=tag)

    def _paint_dashboard(self):
        self._region("detail", self.detail.state_key, lambda tag: self.canvas.text(
            self._table_box[2], self._kpi_boxes[0][3] + 52, self.detail.text[: int((self.W - 320) / 6)], 10,
            self.detail.color, True, anchor="ne", tags=tag))
        history = tuple(self._history)
        if not self.market.simulated and self.market.equity_history:
            history = tuple((b, e - b) for _, b, e in self.market.equity_history)
        for i, key in enumerate(("balance", "pl")):
            value, sub = self.kpi[key]
            series = tuple(point[i] for point in history)
            self._region(f"kpi{i}", (value.state_key, sub.text, series[-60:]),
                         lambda tag, i=i, v=value, s=sub, d=series[-60:]: self._paint_kpi(tag, i, v, s, d))
        value, sub = self.kpi["signals"]
        rate = self.snap.success_rate
        self._region("kpi2", (value.state_key, sub.text, rate), lambda tag: self._paint_kpi(tag, 2, value, sub, ()))
        self._region("gauge", rate, lambda tag: self._animate_gauge(rate or 0.0, 8))
        for i, quote in enumerate(self.market.quotes):
            self._region(f"card{i}", (quote, self.market.simulated),
                         lambda tag, i=i, q=quote: self._paint_card(tag, i, q))
        self._region("feed", self.market.link, lambda tag: self.canvas.text(
            self._kpi_boxes[0][0] + 110, self._kpi_boxes[0][3] + 52,
            "SIMULATED PRICES — not broker data" if self.market.simulated else
            "Broker prices" if self.market.link == md.CONNECTED else "", 9.5, t.AMBER if self.market.simulated
            else t.GREEN, True, tags=tag))
        metrics = self._metrics()
        self._region("metrics", metrics, lambda tag: self._paint_metrics(tag, metrics))
        ready = self._readiness()
        self._region("rows", (self.snap.signals, self._scroll["signals"], ready), self._paint_rows)

    def _metrics(self):
        currency, balance, floating, equity, credit, realised, _, count = self._account_view()
        sim = self.snap.mode == m.SIMULATION
        account = None if sim or self.market.simulated or self.market.link != md.CONNECTED else self.market.account
        if sim:
            realised = None if self.snap.day_pct is None else self.snap.balance - 10_000.0
        money = lambda v, sign="": "—" if v is None else f"{v:{sign},.2f}"
        get = lambda name: None if account is None else getattr(account, name)
        level = get("margin_level")
        return (("Equity", money(equity)), ("Broker credit", money(credit)), ("Free margin", money(get("free_margin"))),
                ("Used margin", money(get("used_margin"))),
                ("Margin level", "—" if level is None else f"{level:,.0f}%"),
                ("Realised today", money(realised, "+")), ("Positions", "—" if count is None else str(count)),
                ("Pending orders", "—" if get("pending") is None else str(get("pending"))))

    def _paint_metrics(self, tag, metrics):
        c = self.canvas
        x0, x1 = self._kpi_boxes[0][0], self._kpi_boxes[2][2]
        width = (x1 - x0 + 6) / len(metrics)
        y = self._metric_top
        for i, (label, value) in enumerate(metrics):
            x = x0 + i * width
            c.well((x, y, x + width - 6, y + 36), t.CYAN if i < 5 else t.VIOLET, 8, tags=tag)
            c.text(x + 9, y + 5, label, 8.5, t.MUTED, True, tags=tag)
            c.text(x + width - 14, y + 26, value, 11.5 if len(value) < 13 else 9.5, t.TEXT, True, anchor="e",
                   tags=tag)

    def _readiness(self):
        """Real states only, shown while there is nothing to list."""
        snap = self.snap
        channels = snap.channels
        return (("Telegram", snap.telegram.replace("TG ", "").title()),
                ("MT5", self.market.link.replace("MT5 ", "").title()),
                ("Engine", snap.engine.replace("ENGINE ", "").title()),
                ("Channels on", f"{sum(ch.enabled for ch in channels)} of {len(channels)}"))

    def _paint_kpi(self, tag, index, value, sub, series):
        c = self.canvas
        x0, y0, x1, y1 = self._kpi_boxes[index]
        accent = (t.CYAN, value.color if value.color != t.TEXT else t.GREEN, t.VIOLET)[index]
        chart = len(series) > 2 and x1 - x0 > 270
        room = x1 - x0 - (110 if index == 2 else 140 if chart else 30)
        size = 33 if len(value.text) * 19 < room else max(17, int(room / max(1, len(value.text)) * 1.75))
        c.glow_text(x0 + 16, y0 + 27, value.text, size, value.color, accent, tags=tag)
        c.well((x0 + 10, y1 - 27, x1 - (108 if index == 2 else 10), y1 - 8), accent, 8, tags=tag)
        c.text(x0 + 17, y1 - 17.5, sub.text[: int((x1 - x0 - (124 if index == 2 else 32)) / 5.3)], 9.5, t.MUTED,
               anchor="w", tags=tag)
        if chart:
            c.chart((x1 - 118, y0 + 30, x1 - 18, y0 + 66), series, accent, f"kpi{index}", tags=tag)
            c.text(x1 - 14, y0 + 10, "recorded by app", 8.5, t.DIM, anchor="ne", tags=tag)

    def _animate_gauge(self, target: float, frames: int):
        if self.current_page != "Dashboard":
            return
        self._gauge += (target - self._gauge) / frames
        c, k = self.canvas, self.k
        c.delete("gauge")
        x0, y0, x1, y1 = self._kpi_boxes[2]
        cx, cy, r = x1 - 55, (y0 + y1) / 2, 44
        rate = self.snap.success_rate
        percent = None if rate is None else int(round(self._gauge))
        c.picture(cx, cy, ("gauge", percent, k), gauge_image(r, percent, t.GREEN, k), anchor="center", tags="gauge")
        c.text(cx, cy - 4, "—" if percent is None else f"{percent}%", 14, t.TEXT, True, anchor="center",
               tags="gauge")
        c.text(cx, cy + 11, "success", 8, t.MUTED, anchor="center", tags="gauge")
        if frames > 1:
            self.after(35, self._animate_gauge, target, frames - 1)

    def _paint_card(self, tag, index, q):
        c = self.canvas
        x0, y0, x1, y1 = self._card_boxes[index]
        tall = y1 - y0 > 140
        unavailable = q.status in (md.UNAVAILABLE, md.OFFLINE)
        live = q.status == md.LIVE_TICK
        change = q.change_pct
        color = "#3A4670" if not live else t.GREEN if (change or 0) >= 0 else t.RED
        c.panel((x0, y0, x1, y1), color, 14, 170 if live else 40, tags=tag)
        if unavailable:
            c.text(x0 + 14, y0 + 9, q.key, 15, t.MUTED, True, tags=tag)
        else:
            c.glow_text(x0 + 14, y0 + 7, q.key, 15, t.CYAN, t.CYAN, tags=tag)
        name = q.symbol if q.symbol and q.symbol != q.key else q.name
        c.text(x0 + 14, y0 + 28, name, 9.5, t.MUTED, tags=tag)
        if unavailable or q.bid is None:
            text = q.status if q.status != md.LIVE_TICK else md.WAITING
            c.well((x0 + 10, y0 + 46, x1 - 10, y1 - 10), _STATUS_TINT.get(text, t.AMBER), 10, tags=tag)
            mid = (y0 + 46 + y1 - 10) / 2
            c.text((x0 + x1) / 2, mid - 9, text, 12, _STATUS_TINT.get(text, t.AMBER), True, anchor="center",
                   tags=tag)
            hint = ("Not offered by this broker" if text == md.UNAVAILABLE else
                    "Press CONNECT MT5" if text == md.OFFLINE else "No price received yet")
            c.text((x0 + x1) / 2, mid + 12, hint, 9.5, t.MUTED, anchor="center", tags=tag)
            return
        if change is not None:
            tint = t.GREEN if change >= 0 else t.RED
            c.key((x1 - 76, y0 + 9, x1 - 11, y0 + 28), tint, 9, lit=live, tags=tag)
            c.text(x1 - 43.5, y0 + 18.5, f"{'▲' if change >= 0 else '▼'} {abs(change):.2f}%", 9.5, t.TEXT, True,
                   anchor="center", tags=tag)
        # Feed indicator beside the symbol.
        feed = t.AMBER if self.market.simulated or not live else t.GREEN
        word = "SIM" if self.market.simulated else "LIVE" if live else (
            "STALE" if q.status == md.STALE else "WAIT" if q.status == md.WAITING else "CLOSED")
        if x1 - x0 > 180:
            c.dot(x1 - 49, y0 + 39, feed, 2.6, tags=(tag, "pulse") if live else (tag,))
            c.text(x1 - 41, y0 + 39, word, 8.5, feed, True, anchor="w", tags=tag)
        flash = t.GREEN if q.direction > 0 else t.RED if q.direction < 0 else t.CYAN
        c.glow_text(x0 + 14, y0 + 40, price_text(q.bid, q.digits), 26 if x1 - x0 > 195 else 21,
                    t.TEXT if live else t.MUTED, flash if live else t.PANEL, tags=tag)
        top, bottom = y0 + 76, y0 + (111 if tall else 92)
        if len(q.spark) > 1:
            line = t.DIM if not live else t.GREEN if q.spark[-1] >= q.spark[0] else t.RED
            c.chart((x0 + 14, top, x1 - 16, bottom), q.spark, line, f"card{index}", tags=tag)
        previous = self._flash.get(q.key)
        self._flash[q.key] = q.bid
        if live and previous is not None and previous != q.bid:
            glow = f"flash{index}"
            c.round_rect((x0 + 2, y0 + 2, x1 - 2, y1 - 2), 13, outline=flash, width=1.6, tags=(tag, glow))
            self.after(260, c.delete, glow)
        stamp = time.strftime("%H:%M:%S", time.localtime(q.updated)) if q.updated else "no update yet"
        spread = price_text(q.spread, q.digits)
        day = f"H {price_text(q.high, q.digits)}  L {price_text(q.low, q.digits)}"
        if tall:
            cell = (x1 - x0 - 16) / 3
            for i, (label, text) in enumerate((("BID", f"{q.bid:.{q.digits}f}"), ("ASK", f"{q.ask:.{q.digits}f}"),
                                               ("SPREAD", spread))):
                x = x0 + 8 + i * cell
                c.well((x + 1, y0 + 118, x + cell - 2, y0 + 151), color, 7, tags=tag)
                c.text(x + cell / 2, y0 + 127, label, 8, t.MUTED, True, anchor="center", tags=tag)
                c.text(x + cell / 2, y0 + 141, text, 9.5, t.TEXT, True, True, anchor="center", tags=tag)
            c.text(x0 + 12, y1 - 10, day, 8.5, t.MUTED, anchor="w", tags=tag)
            if x1 - x0 > 205:
                c.text(x1 - 12, y1 - 10, stamp, 8.5, _STATUS_TINT.get(q.status, t.MUTED), anchor="e", tags=tag)
        else:
            c.well((x0 + 9, y0 + 97, x1 - 9, y1 - 7), color, 6, tags=tag)
            c.text(x0 + 15, y0 + 105, f"Ask {price_text(q.ask, q.digits)}  ·  Spr {spread}", 9, t.TEXT,
                   anchor="w", tags=tag)
            c.text(x0 + 15, y0 + 117, day if x1 - x0 < 215 else f"{day}   {stamp}", 8.5, t.MUTED, anchor="w",
                   tags=tag)

    def _paint_rows(self, tag):
        c = self.canvas
        x0, y0, x1, y1 = self._table_box
        rows = self.snap.signals
        visible = max(1, int((y1 - y0 - 84) / 30))
        start = self._scroll["signals"] = min(self._scroll["signals"], max(0, len(rows) - visible))
        if not rows:
            self._paint_empty(tag, (x0 + 10, y0 + 70, x1 - 10, y1 - 10))
        number = lambda v: "—" if v is None else f"{v:g}"
        for n, row in enumerate(rows[start:start + visible]):
            y = y0 + 72 + n * 30
            base = "#101A36" if n % 2 == 0 else "#0A1126"
            item = c.round_rect((x0 + 14, y, x1 - 14, y + 27), 6, base, tags=(tag, f"row{n}"))
            c.tag_bind(f"row{n}", "<Enter>", lambda _e, i=item: c.itemconfigure(i, fill=mix(t.PANEL, t.VIOLET, .35)))
            c.tag_bind(f"row{n}", "<Leave>", lambda _e, i=item, f=base: c.itemconfigure(i, fill=f))
            x = x0 + 18
            cells = (time.strftime("%H:%M:%S", time.localtime(row.time)), row.channel, row.symbol, row.side,
                     number(row.lot), f"{number(row.sl)} / {number(row.tp)}", row.status)
            for index, (text, (_, share)) in enumerate(zip(cells, COLUMNS)):
                width = share * (x1 - x0 - 30)
                tags = (tag, f"row{n}")
                if index == 3:
                    tint = t.GREEN if text == "BUY" else t.MAGENTA
                    c.key((x - 2, y + 4, x + 48, y + 22), tint, 7, lit=True, tags=tags)
                    c.text(x + 23, y + 13, text, 9.5, t.TEXT, True, anchor="center", tags=tags)
                elif index == 6:
                    color = t.STATUS_COLORS.get(text, t.TEXT)
                    c.key((x - 4, y + 4, x + min(width - 8, 94), y + 22), color, 9, lit=True, tags=tags)
                    c.dot(x + 6, y + 13, color, 2.8, tags=tags)
                    c.text(x + 16, y + 13, text, 10, t.TEXT, True, anchor="w", tags=tags)
                else:
                    c.text(x, y + 13.5, text[: int(width / 7)], 11, t.TEXT if index in (1, 2) else t.MUTED,
                           index == 2, index in (0, 4, 5), anchor="w", tags=tags)
                x += width

    def _paint_empty(self, tag, box):
        """Radar-style placeholder. It shows no sample trades."""
        c, k = self.canvas, self.k
        x0, y0, x1, y1 = box
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if y1 - y0 < 124:  # short windows: words only
            c.text(cx, cy - 9, "AWAITING SIGNALS", 12, t.TEXT, True, anchor="center", tags=tag)
            c.text(cx, cy + 11, "Trades appear here when a signal is received.", 10, t.MUTED, anchor="center",
                   tags=tag)
            if y1 - y0 >= 86:
                self._paint_chips(tag, cx, cy + 22, x1 - x0)
            return
        r = max(16, min(44, (y1 - y0) / 2 - 30))
        for n, share in enumerate((1.0, .68, .36)):
            c.create_oval((cx - r * share) * k, (cy - 18 - r * share) * k, (cx + r * share) * k,
                          (cy - 18 + r * share) * k, outline=mix(t.WELL, t.CYAN, .25 + n * .18), width=k, tags=tag)
        c.neon_line([(cx, cy - 18), (cx + r * .7, cy - 18 - r * .7)], t.CYAN, 1.6, tags=tag)
        c.dot(cx - r * .35, cy - 18 + r * .25, t.GREEN, 2.5, tags=(tag, "pulse"))
        c.text(cx, cy - 18 + r + 18, "AWAITING SIGNALS", 12, t.TEXT, True, anchor="center", tags=tag)
        c.text(cx, cy - 18 + r + 36, "Trades appear here when a signal is received.", 10, t.MUTED, anchor="center",
               tags=tag)
        if y1 - cy - r > 62:
            self._paint_chips(tag, cx, cy - 18 + r + 52, x1 - x0)

    def _paint_chips(self, tag, cx, top, room):
        chips = self._readiness()
        width = min(170, (room - 30) / len(chips))
        left = cx - width * len(chips) / 2
        for i, (label, value) in enumerate(chips):
            x = left + i * width
            self.canvas.well((x + 3, top, x + width - 3, top + 22), t.CYAN, 8, tags=tag)
            self.canvas.text(x + width / 2, top + 11, f"{label}: {value}", 9.5, t.TEXT, anchor="center", tags=tag)

    def _paint_market(self):
        c, market = self.canvas, self.market
        key, timeframe = self.controller.market.chart_key, self.controller.market.timeframe
        for name, button in self.instrument_buttons.items():
            accent = t.CYAN if name == key else t.DIM
            if button.box is None or button.accent != accent:
                button.text, button.accent = "", accent
                button.decorate = lambda n=name: self._paint_tab(f"tab{n}", self.market.quote(n))
                button.draw(self._tab_boxes[name])
        for tf, button in self.timeframe_buttons.items():
            button.configure(solid=tf == timeframe, accent=t.CYAN if tf == timeframe else t.DIM)
        for quote in market.quotes:
            self._region(f"tab{quote.key}", (quote.key == key, quote.status, quote.bid, quote.change_pct),
                         lambda _tag, q=quote: self.instrument_buttons[q.key].redraw())
        quote = market.quote(key)
        self.auto_button.configure(accent=t.CYAN if self.chart.auto else t.DIM)
        if not self.fullscreen:
            self._region("stats", (quote, key, market.link, market.detail),
                         lambda tag: self._paint_stats(tag, quote))
        if market.chart_key == key and market.timeframe == timeframe:
            self.update_chart_history()
            self.chart.show(self._chart_box, market)
        if self.fullscreen:
            return
        positions = None if market.positions is None else tuple(p for p in market.positions if p.key == key)
        self._region("positions", (positions, key, self._scroll["positions"], market.link),
                     lambda tag: self._paint_positions(tag, key, positions, quote.digits))

    def _paint_tab(self, tag, q):
        c = self.canvas
        x0, y0, x1, y1 = self._tab_boxes[q.key]
        button = self.instrument_buttons[q.key]
        items = (tag, button.tag)
        mid = (y0 + y1) / 2
        c.text(x0 + 14, mid, q.key, 13, t.CYAN if button.accent == t.CYAN else t.TEXT, True, anchor="w",
               tags=items)
        if q.bid is None:
            c.text(x1 - 12, mid, q.status.replace("SYMBOL ", ""), 10, t.AMBER, True, anchor="e", tags=items)
            return
        live = q.status == md.LIVE_TICK
        c.text(x1 - 12, mid - 8, price_text(q.bid, q.digits), 13, t.TEXT if live else t.MUTED, True, anchor="e",
               tags=items)
        change = "" if q.change_pct is None else f"{'▲' if q.change_pct >= 0 else '▼'} {abs(q.change_pct):.2f}%"
        c.text(x1 - 12, mid + 10, change if live else q.status, 9.5,
               (t.GREEN if (q.change_pct or 0) >= 0 else t.RED) if live else t.AMBER, True, anchor="e", tags=items)

    def _paint_stats(self, tag, q):
        c = self.canvas
        x0, y0, x1, y1 = self._stats_box
        c.text(x0 + 14, y0 + 12, f"{q.key}  ·  {q.symbol if q.symbol not in ('', q.key) else q.name}", 11.5, t.CYAN, True, tags=tag)
        live = q.status == md.LIVE_TICK
        c.glow_text(x0 + 14, y0 + 30, price_text(q.bid, q.digits), 27, t.TEXT if live else t.MUTED,
                    (t.GREEN if q.direction > 0 else t.RED) if live else t.PANEL, tags=tag)
        stamp = time.strftime("%H:%M:%S", time.localtime(q.updated)) if q.updated else "—"
        feed = "SIMULATED FEED" if self.market.simulated else q.status
        tint = t.AMBER if self.market.simulated else _STATUS_TINT.get(q.status, t.AMBER)
        c.dot(x0 + 18, y0 + 74, tint, 3, tags=(tag, "pulse") if live else (tag,))
        c.text(x0 + 28, y0 + 74, f"{feed}  ·  {stamp}", 9.5, tint, True, anchor="w", tags=tag)
        rows = (("Bid", price_text(q.bid, q.digits), t.TEXT), ("Ask", price_text(q.ask, q.digits), t.TEXT),
                ("Spread", price_text(q.spread, q.digits), t.CYAN),
                ("Day high", price_text(q.high, q.digits), t.GREEN),
                ("Day low", price_text(q.low, q.digits), t.RED),
                ("Day change", "—" if q.change_pct is None else f"{q.change_pct:+.2f} %",
                 t.GREEN if (q.change_pct or 0) >= 0 else t.RED),
                ("Connection", self.market.link.replace("MT5 ", "").title(), t.TEXT))
        step = min(29, (y1 - y0 - 96) / len(rows))
        for i, (label, text, color) in enumerate(rows):
            y = y0 + 88 + i * step
            c.well((x0 + 10, y, x1 - 10, y + step - 4), t.VIOLET, 7, tags=tag)
            c.text(x0 + 20, y + (step - 4) / 2, label, 10, t.MUTED, anchor="w", tags=tag)
            c.text(x1 - 20, y + (step - 4) / 2, text, 10.5, color, True, anchor="e", tags=tag)
        y = y0 + 100 + len(rows) * step
        legend = ((t.VIOLET, "Entry price"), (t.AMBER, "Current stop (incl. trailing)"), (t.WHITE, "Breakeven"),
                  (t.GREEN, "Take-profit targets"), (t.CYAN, "Live price"))
        for color, label in legend:
            if y > y1 - 46:
                break
            c.neon_line([(x0 + 14, y), (x0 + 36, y)], color, 2, tags=tag)
            c.text(x0 + 46, y, label, 9.5, t.MUTED, anchor="w", tags=tag)
            y += 18
        if y < y1 - 26:
            c.badge((x0 + 10, y1 - 32, x1 - 10, y1 - 10), "READ-ONLY · no trading here", t.CYAN, 9.5, tags=tag)

    def _paint_positions(self, tag, key, positions, digits):
        c = self.canvas
        x0, y0, x1, y1 = self._positions_box
        c.text(x0 + 16, y0 + 10, f"OPEN POSITIONS — {key}" + ("  (simulated)" if self.market.simulated else ""),
               11, t.TEXT, True, tags=tag)
        headers = ("SIDE", "LOTS", "ENTRY", "STOP", "TARGET", "BREAKEVEN", "FLOATING P/L", "LAYER")
        width = (x1 - x0 - 36) / len(headers)
        c.well((x0 + 10, y0 + 30, x1 - 10, y0 + 50), t.CYAN, 7, tags=tag)
        for i, name in enumerate(headers):
            c.text(x0 + 20 + i * width, y0 + 40, name, 9.5, t.CYAN, True, anchor="w", tags=tag)
        if not positions:
            c.text((x0 + x1) / 2, (y0 + 50 + y1) / 2,
                   "Unavailable until MT5 is connected." if positions is None else "No open positions.", 11,
                   t.MUTED, anchor="center", tags=tag)
            return
        total = sum(p.profit for p in positions)
        c.text(x1 - 16, y0 + 10, f"Total floating P/L  {total:+,.2f}", 11, t.GREEN if total >= 0 else t.RED, True,
               anchor="ne", tags=tag)
        visible = max(1, int((y1 - y0 - 56) / 24))
        start = self._scroll["positions"] = min(self._scroll["positions"], max(0, len(positions) - visible))
        for n, p in enumerate(positions[start:start + visible]):
            y = y0 + 64 + n * 24
            c.badge((x0 + 16, y - 9, x0 + 62, y + 9), p.side, t.GREEN if p.side == "BUY" else t.MAGENTA, 9.5,
                    tags=tag)
            cells = (f"{p.volume:g}", price_text(p.entry, digits), price_text(p.sl, digits),
                     price_text(p.tp, digits), price_text(p.breakeven, digits), f"{p.profit:+,.2f}",
                     p.layer or ("manual" if not p.bot else "—"))
            for i, text in enumerate(cells, start=1):
                color = (t.GREEN if p.profit >= 0 else t.RED) if i == 6 else t.TEXT
                c.text(x0 + 20 + i * width, y, text, 10.5, color, mono=True, anchor="w", tags=tag)

    def _pulse(self, on: bool) -> None:
        """Slow blink of the halo behind live connection dots."""
        if self._closing:
            return
        for item in self.canvas.find_withtag("pulse"):
            if "halo" in self.canvas.gettags(item):
                self.canvas.itemconfigure(item, state="hidden" if on else "normal")
        self.after(700, self._pulse, not on)
