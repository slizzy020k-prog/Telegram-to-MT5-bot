"""CustomTkinter window. Talks only to CopierController."""

from __future__ import annotations

import queue
import time
from tkinter import messagebox
from typing import Callable, Optional

import customtkinter as ctk
from PIL import Image, ImageDraw

from dashboard import __version__, models as m, theme as t
from dashboard.controller import CopierController
from dashboard.settings_store import RISK_FIELDS, SYMBOL_FIELDS

PAGES = ("Dashboard", "Channels & Groups", "Symbol Mapping", "Risk Settings", "System Logs")
COLUMNS = (("TIME", 70), ("CHANNEL", 170), ("SYMBOL", 90), ("TYPE", 60), ("LOT", 55), ("SL / TP", 150), ("STATUS", 90))


def _money(value: Optional[float], currency: str, signed: bool = False) -> str:
    if value is None:
        return "Unavailable"
    return f"{value:{'+' if signed else ''},.2f} {currency}".strip()


def _ring(rate: Optional[float], size: int = 64) -> ctk.CTkImage:
    scale = 4
    image = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    box = [6 * scale, 6 * scale, (size - 6) * scale, (size - 6) * scale]
    draw.ellipse(box, outline=t.BORDER, width=8 * scale)
    if rate:
        draw.arc(box, -90, -90 + 3.6 * rate, fill=t.GREEN, width=8 * scale)
    return ctk.CTkImage(image.resize((size * 2, size * 2), Image.LANCZOS), size=(size, size))


def _label(master, text="", size=13, color=t.TEXT, bold=False, **kwargs):
    font = ctk.CTkFont(size=size, weight="bold" if bold else "normal")
    return ctk.CTkLabel(master, text=text, font=font, text_color=color, **kwargs)


def _panel(master, **kwargs):
    return ctk.CTkFrame(master, fg_color=t.PANEL, border_color=t.BORDER, border_width=1, corner_radius=10, **kwargs)


def _button(master, text, command, color=t.BG_2, **kwargs):
    return ctk.CTkButton(master, text=text, command=command, fg_color=color, hover_color=t.BORDER,
                         border_color=t.BORDER, border_width=1, text_color=t.TEXT, **kwargs)


class LogConsole(ctk.CTkFrame):
    def __init__(self, master, height: int, searchable: bool = False):
        super().__init__(master, fg_color=t.PANEL, border_color=t.BORDER, border_width=1, corner_radius=10)
        self.entries: list = []
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=10, pady=(6, 2))
        _label(bar, "SYSTEM LOG" if searchable else "LIVE TERMINAL", 12, t.MUTED, True).pack(side="left")
        _button(bar, "Clear display", self.clear, width=100, height=24).pack(side="right")
        self.autoscroll = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(bar, text="Auto-scroll", variable=self.autoscroll, fg_color=t.GREEN,
                        text_color=t.MUTED, checkbox_width=16, checkbox_height=16).pack(side="right", padx=10)
        self.level = ctk.StringVar(value="ALL")
        self.search = ctk.StringVar()
        if searchable:
            ctk.CTkOptionMenu(bar, values=["ALL", *t.LEVEL_COLORS], variable=self.level, width=110, height=24,
                              fg_color=t.BG_2, button_color=t.BORDER,
                              command=lambda _=None: self.redraw()).pack(side="right", padx=6)
            ctk.CTkEntry(bar, textvariable=self.search, width=200, height=24, fg_color=t.BG_2,
                         border_color=t.BORDER).pack(side="right")
            _label(bar, "Search", 12, t.MUTED).pack(side="right", padx=6)
            self.search.trace_add("write", lambda *_: self.redraw())
        self.text = ctk.CTkTextbox(self, fg_color=t.CONSOLE, height=height, wrap="word",
                                   font=ctk.CTkFont(family="Consolas", size=12))
        self.text.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        for level, color in t.LEVEL_COLORS.items():
            self.text.tag_config(level, foreground=color)
        self.text.configure(state="disabled")

    def _visible(self, entry) -> bool:
        level, needle = self.level.get(), self.search.get().lower()
        return (level == "ALL" or entry[2] == level) and needle in entry[3].lower()

    def add(self, entries) -> None:
        if not entries:
            return
        self.entries = (self.entries + list(entries))[-1000:]
        self._write([e for e in entries if self._visible(e)])

    def _write(self, entries) -> None:
        self.text.configure(state="normal")
        for _, created, level, message in entries:
            stamp = time.strftime("%H:%M:%S", time.localtime(created))
            self.text.insert("end", f"{stamp}  {level:<7}  {message}\n", level)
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


class DashboardApp(ctk.CTk):
    def __init__(self, controller: CopierController, confirm: Optional[Callable[[str, str], bool]] = None,
                 poll_ms: int = 400):
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=t.BG)
        self.controller = controller
        self.confirm = confirm or (lambda title, body: messagebox.askyesno(title, body, parent=self))
        self.poll_ms = poll_ms
        self.title("Telegram → MT5 Copier")
        self.geometry("1200x800")
        self.minsize(1000, 680)
        self._log_seq = 0
        self._seen: dict = {}
        self._closing = False
        self.current_page = ""
        self.pages: dict = {}
        self.nav: dict = {}
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self._build_header()
        self._build_sidebar()
        body = ctk.CTkFrame(self, fg_color=t.BG)
        body.grid(row=1, column=1, sticky="nsew", padx=12, pady=10)
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)
        for name, build in zip(PAGES, (self._build_dashboard, self._build_channels, self._build_symbols,
                                       self._build_risk, self._build_logs)):
            page = ctk.CTkFrame(body, fg_color=t.BG)
            page.grid(row=0, column=0, sticky="nsew")
            self.pages[name] = page
            build(page)
        self.show_page("Dashboard")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self._poll()

    # -- layout -----------------------------------------------------------
    def _build_header(self):
        header = ctk.CTkFrame(self, fg_color=t.BG_2, corner_radius=0, height=56)
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        _label(header, "◆", 22, t.GREEN, True).pack(side="left", padx=(16, 8), pady=12)
        _label(header, "TELEGRAM → MT5 COPIER", 17, bold=True).pack(side="left")
        _label(header, f"v{__version__}", 11, t.MUTED).pack(side="right", padx=14)
        self.mt5_badge = _label(header, "", 11, bold=True, fg_color=t.PANEL, corner_radius=8, padx=8)
        self.mt5_badge.pack(side="right", padx=4)
        self.tg_badge = _label(header, "", 11, bold=True, fg_color=t.PANEL, corner_radius=8, padx=8)
        self.tg_badge.pack(side="right", padx=4)
        self.simulate_button = _button(header, "SIMULATE SIGNAL", self.controller.simulate_signal, width=140)
        self.simulate_button.pack(side="right", padx=10)
        self.mode_switch = ctk.CTkSegmentedButton(
            header, values=["Simulation", "Copier"], selected_color=t.GREEN, selected_hover_color=t.GREEN,
            command=lambda v: self.controller.set_simulation(v == "Simulation"))
        self.mode_switch.pack(side="right", padx=6)
        self.mode_switch.set("Simulation" if self.controller.simulation else "Copier")

    def _build_sidebar(self):
        side = ctk.CTkFrame(self, fg_color=t.BG_2, corner_radius=0, width=220)
        side.grid(row=1, column=0, sticky="ns")
        side.pack_propagate(False)
        for name in PAGES:
            row = ctk.CTkFrame(side, fg_color="transparent")
            row.pack(fill="x", pady=1)
            bar = ctk.CTkFrame(row, width=4, height=34, fg_color=t.BG_2, corner_radius=0)
            bar.pack(side="left")
            button = ctk.CTkButton(row, text=name, anchor="w", fg_color="transparent", hover_color=t.PANEL,
                                   text_color=t.MUTED, height=34, command=lambda n=name: self.show_page(n))
            button.pack(side="left", fill="x", expand=True, padx=(4, 8))
            self.nav[name] = (bar, button)
        self.status_button = ctk.CTkButton(side, text="", height=44, command=self.toggle_engine,
                                           font=ctk.CTkFont(size=13, weight="bold"))
        self.status_button.pack(side="bottom", fill="x", padx=10, pady=12)
        card = _panel(side)
        card.pack(side="bottom", fill="x", padx=10)
        _label(card, "QUICK CONTROLS", 11, t.MUTED, True).pack(anchor="w", padx=10, pady=(8, 2))
        self.quick = {}
        for key, name in (("BASE_LAYER_LOTS", "Lot size"), ("ENFORCE_HIGH_RISK_LOT_CAP", "Lot cap"),
                          ("EMERGENCY_CUTOFF_LOSS_PCT", "Max drawdown %"), ("MAGIC_NUMBER", "Magic number")):
            _label(card, name, 11, t.MUTED).pack(anchor="w", padx=10)
            self.quick[key] = _label(card, "—", 12)
            self.quick[key].pack(anchor="w", padx=10)
        _button(card, "Edit risk settings", lambda: self.show_page("Risk Settings"), height=26).pack(
            fill="x", padx=10, pady=8)
        self._refresh_quick()

    def _build_dashboard(self, page):
        page.grid_columnconfigure((0, 1, 2), weight=1, uniform="kpi")
        page.grid_rowconfigure(2, weight=1)
        self.kpi = {}
        for column, (key, title) in enumerate((("balance", "ACCOUNT BALANCE"), ("pl", "OPEN P/L"),
                                               ("signals", "SIGNALS TODAY"))):
            card = _panel(page, height=112)
            card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 8, 0))
            if key == "signals":
                self.ring = _label(card, "")
                self.ring.pack(side="right", padx=12)
            _label(card, title, 11, t.MUTED, True).pack(anchor="w", padx=14, pady=(12, 0))
            value = _label(card, "—", 24, bold=True)
            value.pack(anchor="w", padx=14)
            sub = _label(card, "", 11, t.MUTED)
            sub.pack(anchor="w", padx=14, pady=(0, 10))
            self.kpi[key] = (value, sub)
        self.detail = _label(page, "", 12, t.AMBER, anchor="w", wraplength=900, justify="left")
        self.detail.grid(row=1, column=0, columnspan=3, sticky="ew", pady=2)

        table = _panel(page)
        table.grid(row=2, column=0, columnspan=3, sticky="nsew")
        bar = ctk.CTkFrame(table, fg_color="transparent")
        bar.pack(fill="x", padx=10, pady=8)
        _label(bar, "LIVE SIGNAL EXECUTIONS", 13, bold=True).pack(side="left")
        self.pause_button = _button(bar, "PAUSE PARSING", self.controller.toggle_pause, width=150)
        self.pause_button.pack(side="right")
        self.stop_button = _button(bar, "STOP ENGINE", self.stop_engine, width=120)
        self.stop_button.pack(side="right", padx=8)
        head = ctk.CTkFrame(table, fg_color=t.BG_2)
        head.pack(fill="x", padx=8)
        for name, width in COLUMNS:
            _label(head, name, 11, t.MUTED, True, width=width, anchor="w").pack(side="left", padx=4)
        self.rows_frame = ctk.CTkScrollableFrame(table, fg_color="transparent", height=140)
        self.rows_frame.pack(fill="both", expand=True, padx=2, pady=(2, 6))
        self.console = LogConsole(page, height=130)
        self.console.grid(row=3, column=0, columnspan=3, sticky="nsew", pady=(8, 0))

    def _build_channels(self, page):
        _label(page, "Channels & Groups", 18, bold=True).pack(anchor="w")
        _label(page, "Switching a channel off blocks NEW orders from it. Its open trades are still managed. "
                     "The command-line copier ignores these switches. Per-channel risk multipliers are not "
                     "supported by the copier.", 12, t.MUTED, wraplength=860, justify="left").pack(anchor="w", pady=6)
        self.channel_frame = ctk.CTkScrollableFrame(page, fg_color=t.PANEL)
        self.channel_frame.pack(fill="both", expand=True)

    def _form(self, page, fields):
        """A form over `.env` values. Returns {key: StringVar}."""
        frame = ctk.CTkScrollableFrame(page, fg_color=t.PANEL)
        frame.pack(fill="both", expand=True, pady=6)
        variables, running = {}, {}
        values = self.controller.store.values()
        for row, field in enumerate(fields):
            _label(frame, field.label, 12).grid(row=row, column=0, sticky="w", padx=12, pady=5)
            var = ctk.StringVar(value=values[field.key])
            if field.kind == "bool":
                ctk.CTkSwitch(frame, text="", variable=var, onvalue="true", offvalue="false",
                              progress_color=t.GREEN).grid(row=row, column=1, sticky="w")
            else:
                ctk.CTkEntry(frame, textvariable=var, width=230, fg_color=t.BG_2,
                             border_color=t.BORDER).grid(row=row, column=1, sticky="w")
            running[field.key] = _label(frame, "", 11, t.MUTED)
            running[field.key].grid(row=row, column=2, sticky="w", padx=12)
            variables[field.key] = var
        return variables, running

    def _form_buttons(self, page, save, reload):
        bar = ctk.CTkFrame(page, fg_color="transparent")
        bar.pack(fill="x")
        _button(bar, "Save changes", save, t.GREEN, width=140).pack(side="left")
        _button(bar, "Reload saved values", reload, width=160).pack(side="left", padx=8)

    def _build_symbols(self, page):
        _label(page, "Symbol Mapping", 18, bold=True).pack(anchor="w")
        _label(page, "Telegram instrument → your broker's MT5 symbol. The copier supports exactly these three "
                     "mappings, so rows cannot be added or removed.", 12, t.MUTED).pack(anchor="w", pady=4)
        self.symbol_vars, self.symbol_running = self._form(page, SYMBOL_FIELDS)
        self._form_buttons(page, lambda: self.save(self.symbol_vars), lambda: self.reload(self.symbol_vars))

    def _build_risk(self, page):
        _label(page, "Risk Settings", 18, bold=True).pack(anchor="w")
        _label(page, "Saved to .env after a backup; applied the next time the app starts. Telegram commands can "
                     "change running values without changing .env. Magic number and DRY_RUN are read-only here.",
               12, t.MUTED, wraplength=860, justify="left").pack(anchor="w", pady=4)
        self.risk_vars, self.risk_running = self._form(page, RISK_FIELDS)
        self._form_buttons(page, lambda: self.save(self.risk_vars), lambda: self.reload(self.risk_vars))

    def _build_logs(self, page):
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(0, weight=1)
        self.log_view = LogConsole(page, height=500, searchable=True)
        self.log_view.grid(row=0, column=0, sticky="nsew")

    # -- actions ----------------------------------------------------------
    def show_page(self, name: str) -> None:
        self.current_page = name
        self.pages[name].tkraise()
        for page, (bar, button) in self.nav.items():
            on = page == name
            bar.configure(fg_color=t.GREEN if on else t.BG_2)
            button.configure(fg_color=t.ACTIVE_NAV if on else "transparent", text_color=t.TEXT if on else t.MUTED)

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
        self.controller.start_engine()

    def stop_engine(self) -> None:
        if self.controller.simulation or self.confirm(
                "Stop engine", "Stop the copier? Open positions and pending orders stay at the broker, but "
                               "trailing stops and channel commands stop being managed."):
            self.controller.stop_engine()

    def save(self, variables) -> None:
        values = {key: var.get() for key, var in variables.items()}
        if self.confirm("Save settings", "These settings change how real orders are sized and protected. Save?"):
            self.controller.save_settings(values)

    def reload(self, variables) -> None:
        values = self.controller.store.values()
        for key, var in variables.items():
            var.set(values[key])

    def close(self) -> None:
        if self._closing:
            return
        if self.controller.engine_alive and not self.confirm(
                "Close dashboard", "The copier is running. Closing stops it. Positions and pending orders are "
                                   "NOT closed, but they will no longer be managed. Close?"):
            return
        self._closing = True
        self.controller.shutdown()
        self._finish_close(time.monotonic() + 30)

    def _finish_close(self, deadline: float) -> None:
        if self.controller.engine_alive and time.monotonic() < deadline:
            self.after(100, self._finish_close, deadline)
            return
        self.destroy()

    # -- refresh ----------------------------------------------------------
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
            self._refresh_quick()
            (messagebox.showerror if kind == "error" else messagebox.showinfo)("Copier", text, parent=self)
        self.render(self.controller.get_dashboard_snapshot())

    def render(self, snap: m.Snapshot) -> None:
        if not self._changed("snapshot", snap):
            return
        sim = snap.mode == m.SIMULATION
        good = lambda text: t.GREEN if text.endswith(" CONNECTED") else t.RED if "DISCONNECTED" in text else t.AMBER
        self.tg_badge.configure(text=snap.telegram, text_color=good(snap.telegram))
        self.mt5_badge.configure(text=snap.mt5, text_color=good(snap.mt5))
        self.simulate_button.configure(state="normal" if sim else "disabled")
        self.mode_switch.set("Simulation" if sim else "Copier")

        short = "SIMULATION" if sim else snap.mode
        action = "click to start" if snap.engine in (m.STOPPED, m.ERROR) else "click to stop"
        color = {m.RUNNING: t.GREEN, m.PAUSED: t.AMBER, m.STARTING: t.AMBER, m.STOPPING: t.AMBER}.get(snap.engine, t.RED)
        self.status_button.configure(text=f"{snap.engine}\n{short} · {action}", fg_color=color, hover_color=color,
                                     text_color=t.BG if color != t.RED else t.TEXT)
        self.pause_button.configure(text="RESUME PARSING" if snap.paused else "PAUSE PARSING")
        self.stop_button.configure(state="disabled" if snap.engine in (m.STOPPED, m.ERROR) else "normal")

        banner = f"SIMULATION — {snap.detail}" if sim else snap.detail
        if snap.mode == m.LIVE and not banner:
            banner = "LIVE: signals place real orders while the engine is running."
        self.detail.configure(text=banner, text_color=t.RED if snap.engine in (m.ERROR, m.HALTED) else t.AMBER)

        value, sub = self.kpi["balance"]
        value.configure(text=_money(snap.balance, snap.currency))
        sub.configure(text="Today's realised change unavailable" if snap.day_pct is None
                      else f"{snap.day_pct:+.2f}% realised today" + (" (simulated)" if sim else ""))
        value, sub = self.kpi["pl"]
        value.configure(text=_money(snap.open_pl, snap.currency, signed=True),
                        text_color=t.TEXT if not snap.open_pl else t.GREEN if snap.open_pl > 0 else t.RED)
        sub.configure(text="Active trades unavailable" if snap.active_trades is None
                      else f"{snap.active_trades} active trade(s)")
        value, sub = self.kpi["signals"]
        value.configure(text="—" if snap.received is None else str(snap.received))
        rate = snap.success_rate
        sub.configure(text="Engine not running" if snap.executed is None else
                      f"{snap.executed} executed · {snap.failed} failed\n"
                      f"{'no rate yet' if rate is None else f'{rate:.0f}% success'}")
        if self._changed("ring", rate):
            self.ring.configure(image=_ring(rate))

        if self._changed("rows", snap.signals):
            self._render_rows(snap.signals)
        if self._changed("channels", (snap.channels, sim)):
            self._render_channels(snap.channels)
        if self._changed("running", snap.running_values):
            running = dict(snap.running_values)
            for labels in (self.risk_running, self.symbol_running):
                for key, widget in labels.items():
                    widget.configure(text=f"running: {running[key]}" if key in running else "")

    def _render_rows(self, rows) -> None:
        for child in self.rows_frame.winfo_children():
            child.destroy()
        if not rows:
            _label(self.rows_frame, "No signals to show yet.", 12, t.MUTED).pack(pady=20)
        for row in rows[:30]:
            line = ctk.CTkFrame(self.rows_frame, fg_color="transparent")
            line.pack(fill="x")
            number = lambda v: "—" if v is None else f"{v:g}"
            cells = (time.strftime("%H:%M:%S", time.localtime(row.time)), row.channel[:24], row.symbol, row.side,
                     number(row.lot), f"{number(row.sl)} / {number(row.tp)}", row.status)
            for index, (text, (_, width)) in enumerate(zip(cells, COLUMNS)):
                if index == 3:
                    _label(line, text, 11, t.BG, True, width=width, corner_radius=6,
                           fg_color=t.GREEN if text == "BUY" else t.RED).pack(side="left", padx=4, pady=2)
                else:
                    color = t.STATUS_COLORS.get(text, t.TEXT) if index == 6 else t.TEXT
                    _label(line, text, 12, color, index == 6, width=width, anchor="w").pack(side="left", padx=4)

    def _render_channels(self, channels) -> None:
        for child in self.channel_frame.winfo_children():
            child.destroy()
        self.channel_switches = {}
        if not channels:
            _label(self.channel_frame, "No channels configured (CHANNEL_IDS in .env).", 12, t.MUTED).pack(pady=20)
        for channel in channels:
            line = ctk.CTkFrame(self.channel_frame, fg_color=t.BG_2)
            line.pack(fill="x", pady=3, padx=4)
            _label(line, channel.name, 13, bold=True, width=260, anchor="w").pack(side="left", padx=10, pady=8)
            _label(line, channel.chat_id, 12, t.MUTED).pack(side="left")
            var = ctk.BooleanVar(value=channel.enabled)
            switch = ctk.CTkSwitch(
                line, text="Enabled" if channel.enabled else "Disabled", variable=var, progress_color=t.GREEN,
                command=lambda c=channel.chat_id, v=var: self.controller.toggle_channel(c, v.get()))
            switch.pack(side="right", padx=10)
            self.channel_switches[channel.chat_id] = switch

    def _refresh_quick(self) -> None:
        values = self.controller.store.values()
        values["MAGIC_NUMBER"] = self.controller.store.get("MAGIC_NUMBER", "777001")
        for key, widget in self.quick.items():
            widget.configure(text={"true": "ON", "false": "OFF"}.get(values[key].lower(), values[key]))
