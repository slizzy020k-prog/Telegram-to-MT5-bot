"""Channels, Symbol Mapping, Risk Settings, System Logs and Connection & Setup screens.

A mixin for DashboardApp: glass panels are drawn on the canvas, and real input widgets sit on top.
Widgets are created once and placed by each layout pass.
"""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import time
from tkinter import filedialog

import customtkinter as ctk
from PIL import Image, ImageDraw

import audit
from policy_settings import env_block
import entry_gate
import tcfx_channel
from dashboard import diagnostics as diag, health, market as md, models as m, sysmon, theme as t
from dashboard.chart import price_text
from dashboard.neon import NeonButton, mix
from dashboard.settings_store import FIELDS, RISK_FIELDS, SYMBOL_FIELDS
from dashboard import risk_views
from dashboard.telegram_service import CODE_SENT, PASSWORD_NEEDED

SYMBOL_KEYS = {"XAUUSD": "DEFAULT_SYMBOL", "DJ30": "US30_SYMBOL", "BTCUSD": "BTC_SYMBOL",
               "BTCXAU": "BTCXAU_SYMBOL"}
SUPPORT = {"XAUUSD": "AUTOMATED", "DJ30": "AUTOMATED · US30 CHANNEL", "BTCUSD": "AUTOMATED",
           "BTCXAU": "TRADING OFF"}
SIZING = ("RISK_LOT_MULTIPLIER", "MAX_ORDERS_PER_SIGNAL", "ENFORCE_HIGH_RISK_LOT_CAP", "CAP_TRADES_TO_LOT_CAP",
          "AUTO_ADJUST_LOTS_TO_BALANCE")
ACCOUNT = ("DAILY_LOSS_PAUSE_PCT", "EMERGENCY_CUTOFF_LOSS_PCT", "FLOAT_LOSS_FORCE_CLOSE_PCT",
           "DAILY_LOSS_LIMIT_GBP", "DAILY_LOSS_CLOSE_OPEN_TRADES")
TRADE = ("BE_AFTER_TP1", "BE_OFFSET_PIPS", "DYNAMIC_ATR_TRAIL_ENABLED", "DYNAMIC_ATR_BE_LOCK_ENABLED",
         "DYNAMIC_ATR_AUTO_BE_ENABLED", "R_LOCK_ENABLED", "DYNAMIC_ATR_MFE_LOCK_ENABLED",
         "MANAGE_MANUAL_TRADES_ATR", "SWING_TRADE_MODE")
PROTECTIONS = (("DAILY_LOSS_PAUSE_PCT", "Daily loss pause"), ("EMERGENCY_CUTOFF_LOSS_PCT", "Drawdown cut-off"),
               ("FLOAT_LOSS_FORCE_CLOSE_PCT", "Floating loss close"), ("DAILY_LOSS_LIMIT_GBP", "Daily money limit"),
               ("ENFORCE_HIGH_RISK_LOT_CAP", "Lot cap"), ("BE_AFTER_TP1", "Breakeven"),
               ("DYNAMIC_ATR_TRAIL_ENABLED", "ATR trail"), ("DYNAMIC_ATR_BE_LOCK_ENABLED", "ATR BE lock"),
               ("R_LOCK_ENABLED", "R-Lock"), ("DYNAMIC_ATR_MFE_LOCK_ENABLED", "MFE lock"),
               ("SWING_TRADE_MODE", "Swing mode"))
HINTS = {
    "lots": "Lots for each of the four entry layers, before the multiplier.",
    "RISK_LOT_MULTIPLIER": "Every layer's lot size is multiplied by this.",
    "MAX_ORDERS_PER_SIGNAL": "The most orders one signal may open.",
    "ENFORCE_HIGH_RISK_LOT_CAP": "Limit total lots using the built-in balance-based risk guide.",
    "CAP_TRADES_TO_LOT_CAP": "Open fewer layers so the total stays inside the lot cap.",
    "AUTO_ADJUST_LOTS_TO_BALANCE": "Let the copier size lots from the live balance.",
    "DAILY_LOSS_PAUSE_PCT": "Stop taking new signals after this percentage loss in a day. 0 = off.",
    "EMERGENCY_CUTOFF_LOSS_PCT": "End the trading day after this percentage loss. 0 = off.",
    "FLOAT_LOSS_FORCE_CLOSE_PCT": "Force-close when open loss reaches this percentage. 0 = off.",
    "DAILY_LOSS_LIMIT_GBP": "Money loss that ends the day, in your account currency. 0 = off.",
    "DAILY_LOSS_CLOSE_OPEN_TRADES": "Also close open trades when the daily loss limit is hit.",
    "BE_AFTER_TP1": "Move stops to breakeven once the first target is reached.",
    "BE_OFFSET_PIPS": "How far past entry the breakeven stop is placed.",
    "DYNAMIC_ATR_TRAIL_ENABLED": "Trail stops using recent volatility (ATR).",
    "SWING_TRADE_MODE": "Use slow H1 swing ATR (100p BE, 160p->55p trail up to 1000p).",
    "DYNAMIC_ATR_BE_LOCK_ENABLED": "Lock breakeven early based on volatility.",
    "DYNAMIC_ATR_AUTO_BE_ENABLED": "The engine's automatic breakeven rule.",
    "R_LOCK_ENABLED": "Raise a profit floor as trades gain multiples of their risk.",
    "DYNAMIC_ATR_MFE_LOCK_ENABLED": "Keep a share of the best profit a trade has reached.",
    "MANAGE_MANUAL_TRADES_ATR": "Also manage stops on trades you opened by hand.",
}
CHANNEL_SLOTS = 9


class PagesMixin:
    # -- widgets ---------------------------------------------------------------
    def _entry(self, variable=None, show="", placeholder=""):
        entry = ctk.CTkEntry(self, textvariable=variable, show=show, height=24, width=120, fg_color=t.WELL,
                             bg_color=t.PANEL, border_width=1, border_color=mix(t.PANEL, t.CYAN, .4),
                             text_color=t.TEXT, placeholder_text=placeholder if variable is None else None)
        self._page_widgets.append(entry)
        return entry

    def _menu(self, values, command, variable=None):
        menu = ctk.CTkOptionMenu(self, values=values, command=command, variable=variable, height=24,
                                 fg_color=t.WELL, bg_color=t.PANEL, button_color=t.BORDER, dynamic_resizing=False)
        self._page_widgets.append(menu)
        return menu

    def _page_button(self, text, command, accent=t.CYAN, size=10.5):
        button = NeonButton(self.canvas, text, command, accent, size)
        self._buttons.append(button)
        return button

    def _build_pages(self):
        self._page_widgets: list = []
        self.started = time.time()
        values = self.controller.store.values()

        # Risk and symbol forms. The variables are the single source for what gets saved.
        self.risk_vars = {f.key: ctk.StringVar(value=values[f.key]) for f in RISK_FIELDS}
        self.symbol_vars = {f.key: ctk.StringVar(value=values[f.key]) for f in SYMBOL_FIELDS}
        self.lot_vars = [ctk.StringVar() for _ in range(4)]
        self._split_lots()
        for var in self.lot_vars:
            var.trace_add("write", lambda *_: self.risk_vars["BASE_LAYER_LOTS"].set(
                "[" + ", ".join(v.get().strip() for v in self.lot_vars) + "]"))
        self.lot_entries = [self._entry(v) for v in self.lot_vars]
        self.risk_controls = {}
        for key in (*SIZING, *ACCOUNT, *TRADE):
            if FIELDS[key].kind == "bool":
                control = ctk.CTkSwitch(self, text="", variable=self.risk_vars[key], onvalue="true",
                                        offvalue="false", progress_color=t.GREEN, width=44, height=20,
                                        switch_width=38, switch_height=18, bg_color=t.PANEL)
                self._page_widgets.append(control)
            else:
                control = self._entry(self.risk_vars[key])
            control.bind("<Enter>", lambda _e, k=key: self._hint(k), add="+")
            control.bind("<FocusIn>", lambda _e, k=key: self._hint(k), add="+")
            self.risk_controls[key] = control
        for entry in self.lot_entries:
            entry.bind("<Enter>", lambda _e: self._hint("lots"), add="+")
        for var in self.risk_vars.values():
            var.trace_add("write", lambda *_: self._regions.pop("overview", None))
        self.hint = HINTS["lots"]
        self.save_button = self._page_button("Save changes", self._save_current, t.GREEN, 12)
        self.reload_button = self._page_button("Reload saved values", self._reload_current, t.CYAN, 11)
        self.audit_button = self._page_button("Export audit", self.export_audit, t.VIOLET)
        self.health_button = self._page_button("Health", self.toggle_health, t.GREEN)
        self.health_view, self._cpu = False, sysmon.CpuMeter()

        self.symbol_entries = {k: self._entry(self.symbol_vars[s]) for k, s in SYMBOL_KEYS.items()}
        self.validate_buttons = {k: self._page_button("Validate Mapping", lambda k=k: self.validate_mapping(k))
                                 for k in SYMBOL_KEYS}
        self.discover_buttons = {k: self._page_button("Discover symbols", lambda k=k: self.controller.discover_symbols(k),
                                                      t.VIOLET) for k in SYMBOL_KEYS}
        self.discover_menus = {k: self._menu(["—"], lambda v, k=k: v != "Choose a match" and self.symbol_vars[
            SYMBOL_KEYS[k]].set(v)) for k in SYMBOL_KEYS}

        # Channels
        self.channel_search = ctk.StringVar()
        self.channel_filter = ctk.StringVar(value="All")
        self.channel_new = ctk.StringVar()
        self.search_entry = self._entry(self.channel_search)
        self.filter_menu = self._menu(["All", "Enabled", "Disabled", "Problems"], lambda _v: self._channel_view(0),
                                      self.channel_filter)
        self.add_entry = self._entry(self.channel_new)
        self.channel_search.trace_add("write", lambda *_: self._channel_view(0))
        self.add_button = self._page_button("+ Add channel", self.add_channel, t.GREEN)
        self.refresh_channels_button = self._page_button("Refresh info", self.controller.refresh_channels)
        self.prev_button = self._page_button("◀", lambda: self._channel_view(self._channel_page - 1), size=11)
        self.next_button = self._page_button("▶", lambda: self._channel_view(self._channel_page + 1), size=11)
        self._channel_page = 0
        self.channel_switches: dict = {}
        self._slot_ids = [""] * CHANNEL_SLOTS
        self.slot_toggle = [self._page_button("Disable", lambda i=i: self._toggle_slot(i), t.AMBER, 10)
                            for i in range(CHANNEL_SLOTS)]
        self.slot_check = [self._page_button("Diagnose", lambda i=i: self.diagnose_channel(self._slot_ids[i]),
                                             t.CYAN, 10) for i in range(CHANNEL_SLOTS)]
        self.slot_remove = [self._page_button("Remove", lambda i=i: self.remove_channel(self._slot_ids[i]),
                                              t.RED, 10) for i in range(CHANNEL_SLOTS)]

        self.risk_view = "Settings"
        self.risk_tabs = {name: self._page_button(name, lambda n=name: self._show_risk_view(n), size=11)
                          for name in ("Settings", "Lot cap", "Positions", "Policy")}
        self.copy_policy_button = self._page_button("Copy settings block", self.copy_policy, t.GREEN)

        # Connection & Setup
        store = self.controller.store
        self.setup_vars = {k: ctk.StringVar(value="" if k == "TELEGRAM_API_HASH" else store.get(k)) for k in (
            "TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_PHONE", "MT5_LOGIN", "MT5_SERVER", "MT5_PATH")}
        self.setup_entries = {k: self._entry(v, show="•" if k == "TELEGRAM_API_HASH" else "")
                              for k, v in self.setup_vars.items()}
        self.code_entry = self._entry(placeholder="Code from Telegram")
        self.password_entry = self._entry(show="•", placeholder="Two-step password")
        button = self._page_button
        telegram = self.controller.telegram
        self.tg_save = button("Save Telegram settings", lambda: self.save_setup("TELEGRAM"), t.GREEN)
        self.tg_connect = button("Connect Telegram", self.connect_telegram, t.CYAN)
        self.tg_test = button("Test connection", lambda: self._telegram(telegram.check), t.VIOLET)
        self.tg_submit = button("Submit", self.submit_login, t.GREEN)
        self.tg_cancel = button("Cancel sign-in", lambda: self._telegram(telegram.cancel), t.AMBER)
        self.tg_signout = button("End session", self.sign_out, t.RED)
        self.channels_link = button("Manage channels", lambda: self.show_page("Channels & Groups"), t.VIOLET)
        self.mt5_save = button("Save MT5 settings", lambda: self.save_setup("MT5"), t.GREEN)
        self.mt5_connect = button("Connect", self.controller.connect_mt5, t.CYAN)
        self.mt5_disconnect = button("Disconnect", self.controller.disconnect_mt5, t.MAGENTA)
        self.mt5_test = button("Test connection", self.controller.test_mt5, t.VIOLET)

    def copy_policy(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(env_block())
        self.show_toast("Settings block copied. Paste it into your .env, then reopen the copier.")

    def _split_lots(self):
        parts = [p.strip() for p in self.risk_vars["BASE_LAYER_LOTS"].get().strip("[]").split(",")]
        for var, value in zip(self.lot_vars, (parts + [""] * 4)[:4]):
            var.set(value)

    def _place_page(self, widget, x, y, w, h=24):
        self._place(widget, x, y, w, h)
        widget.lift()

    def _title(self, x0, y0, title, note, width):
        c = self.canvas
        c.glow_text(x0 + 2, y0 - 4, title, 19, t.TEXT, t.CYAN)
        c.text(x0 + 4, y0 + 24, note[: int(width / 5.4)], 10, t.MUTED)

    def _box(self, box, title, accent=t.CYAN):
        self.canvas.panel(box, accent, 12, 70, t.PANEL, t.PANEL)
        self.canvas.text(box[0] + 14, box[1] + 9, title, 10.5, accent, True)

    def _field(self, x, y, w, label, value, color=t.TEXT, tag=(), h=22):
        c = self.canvas
        c.well((x, y, x + w, y + h), t.VIOLET, 6, tags=tag)
        c.text(x + 8, y + h / 2, label, 9.5, t.MUTED, anchor="w", tags=tag)
        room = max(4, int((w - 24 - len(label) * 5.4) / 5.8))
        text = value if len(value) <= room else value[: room - 1] + "…"
        c.text(x + w - 8, y + h / 2, text, 10, color, True, anchor="e", tags=tag)

    def _wrap(self, x, y, width, text, size, color, tags=()):
        c = self.canvas
        item = c.create_text(x * c.k, y * c.k, anchor="nw", text=text, fill=color, font=c.font(size),
                             width=width * c.k, tags=tags)
        return (c.bbox(item)[3] / c.k) - y

    # -- channels --------------------------------------------------------------
    def _layout_channels(self, x0, y0, x1, y1):
        c = self.canvas
        self._title(x0, y0, "Channels & Groups",
                    "Disabling blocks NEW orders only; open trades stay managed. Applies to every way of starting.",
                    x1 - x0)
        top = y0 + 46
        c.text(x0 + 4, top + 12, "Search", 10, t.MUTED, anchor="w")
        span = x1 - x0
        self._place_page(self.search_entry, x0 + 50, top, span * .2)
        self._place_page(self.filter_menu, x0 + 58 + span * .2, top, 100)
        self._place_page(self.add_entry, x1 - 320 - span * .12, top, span * .12 + 90)
        self.add_button.draw((x1 - 222, top - 1, x1 - 114, top + 25))
        self.refresh_channels_button.draw((x1 - 106, top - 1, x1, top + 25))
        self._channel_area = (x0, top + 36, x1, y1)

    def _channel_view(self, page):
        self._channel_page = max(0, page)
        self._regions.pop("channels", None)
        if self.current_page == "Channels & Groups":
            self.paint()

    def _channel_rows(self):
        needle, mode = self.channel_search.get().strip().lower(), self.channel_filter.get()
        stats = self.controller.channel_stats()
        rows = []
        for chat_id in self.controller.channel_ids():
            info, enabled = self.controller.channel_info(chat_id), self.controller.channel_enabled(chat_id)
            if needle and needle not in f"{chat_id} {info.name}".lower():
                continue
            if (mode == "Enabled" and not enabled) or (mode == "Disabled" and enabled) or (
                    mode == "Problems" and info.reachable is not False):
                continue
            rows.append((chat_id, info, enabled, stats.get(chat_id)))
        return rows

    def _paint_channels(self):
        rows = self._channel_rows()
        service = self.controller.telegram.state
        key = (tuple((r[0], r[1].name, r[1].reachable, r[1].detail, r[2], r[3]) for r in rows), self._channel_page,
               service.detail, service.busy, self.tcfx_lines())
        self._region("channels", key, lambda tag: self._draw_channels(tag, rows, service))

    def _draw_channels(self, tag, rows, service):
        c = self.canvas
        x0, y0, x1, y1 = self._channel_area
        policy = self.tcfx_lines()
        if policy:
            y1 -= 92
            c.panel((x0, y1 + 4, x1, y1 + 90), t.VIOLET, 12, 60, tags=tag)
            for n, text in enumerate(policy):
                c.text(x0 + 12, y1 + 17 + n * 20, text[: int((x1 - x0 - 24) / 5.2)], 9.5,
                       t.TEXT if n == 0 else t.MUTED, anchor="w", tags=tag)
        columns = 3 if x1 - x0 > 1000 else 2
        lines = max(1, int((y1 - 30 - y0 + 10) // 196))
        per_page = min(CHANNEL_SLOTS, columns * lines)
        pages = max(1, -(-len(rows) // per_page))
        self._channel_page = min(self._channel_page, pages - 1)
        shown = rows[self._channel_page * per_page:][:per_page]
        width = (x1 - x0 - 12 * (columns - 1)) / columns
        height = min(230, (y1 - 30 - y0 - 10 * (lines - 1)) / lines)
        self.channel_switches = {}
        for i in range(CHANNEL_SLOTS):
            if i >= len(shown):
                self._slot_ids[i] = ""
                for button in (self.slot_toggle[i], self.slot_check[i], self.slot_remove[i]):
                    button.hide()
                continue
            chat_id, info, enabled, stats = shown[i]
            self._slot_ids[i] = chat_id
            x = x0 + (i % columns) * (width + 12)
            y = y0 + (i // columns) * (height + 10)
            accent = t.GREEN if enabled else t.DIM
            c.panel((x, y, x + width, y + height), accent, 14, 90 if enabled else 30, tags=tag)
            self._avatar(x + 32, y + 30, chat_id, info, tag)
            name = info.name or "Name not loaded"
            c.text(x + 58, y + 14, name[: int((width - 150) / 6.6)], 12.5, t.TEXT, True, tags=tag)
            c.text(x + 58, y + 33, chat_id, 9.5, t.MUTED, mono=True, tags=tag)
            c.badge((x + width - 82, y + 12, x + width - 12, y + 30), "ENABLED" if enabled else "DISABLED",
                    accent, 9, tags=tag)
            tint = t.GREEN if info.reachable else t.RED if info.reachable is False else t.AMBER
            c.dot(x + 18, y + 58, tint, 3, tags=(tag,))
            c.text(x + 28, y + 58, info.detail[: int((width - 40) / 5.3)], 9.5, tint, anchor="w", tags=tag)
            number = lambda v: "—" if v is None else str(v)
            last = "—" if stats is None or stats.last_signal is None else time.strftime(
                "%d %b %H:%M", time.localtime(stats.last_signal))
            money = "—" if stats is None or stats.realised is None else f"{stats.realised:+,.2f} {stats.currency}"
            get = lambda name: None if stats is None else getattr(stats, name)
            cells = (("Last signal", last), ("Today", number(get("received"))),
                     ("Executed", number(get("executed"))), ("Rejected", number(get("rejected"))),
                     ("Open", number(get("open_positions"))), ("Realised", money))
            half = (width - 30) / 2
            step = max(20, min(26, (height - 104) / 3))
            for n, (label, value) in enumerate(cells):
                self._field(x + 10 + (n % 2) * (half + 10), y + 70 + (n // 2) * step, half, label, value,
                            tag=tag, h=step - 3)
            third = (width - 36) / 3
            toggle = self.slot_toggle[i]
            toggle.text, toggle.accent = ("Disable", t.AMBER) if enabled else ("Enable", t.GREEN)
            for n, button in enumerate((toggle, self.slot_check[i], self.slot_remove[i])):
                left = x + 10 + n * (third + 8)
                button.draw((left, y + height - 30, left + third, y + height - 8))
            self.channel_switches[chat_id] = toggle
        if not rows:
            c.text((x0 + x1) / 2, (y0 + y1) / 2, "No channels match. Add one above, or change the search.", 12,
                   t.MUTED, anchor="center", tags=tag)
        status = "Working…" if service.busy else service.detail
        c.text(x0 + 4, y1 - 10, f"{len(rows)} channel(s)  ·  realised figures come from the trade ledger"
               + (f"  ·  {status}" if status else ""), 9.5, t.MUTED, anchor="w", tags=tag)
        if pages > 1:
            c.text(x1 - 70, y1 - 10, f"{self._channel_page + 1} / {pages}", 10, t.TEXT, anchor="center", tags=tag)
            self.prev_button.draw((x1 - 130, y1 - 22, x1 - 100, y1 + 1))
            self.next_button.draw((x1 - 40, y1 - 22, x1 - 10, y1 + 1))
        else:
            self.prev_button.hide()
            self.next_button.hide()

    def tcfx_lines(self) -> tuple:
        """The Trading Central FX channel's rules and what the engine last did; empty if it is not listed."""
        store = self.controller.store
        wanted = entry_gate.chat_key(tcfx_channel.CHANNEL_ID)
        chat_id = next((c for c in self.controller.channel_ids() if entry_gate.chat_key(c) == wanted), None)
        if chat_id is None:
            return ()
        setting = lambda name, default: (store.get(name) or default).strip()
        prices = setting("TCFX_PRICE_SELECTION", "PRIMARY").upper()
        reduce = setting("TCFX_LOW_LOT_MULTIPLIER", "")
        last = tcfx_channel.read_status(store.data_dir)
        on = "Enabled" if self.controller.channel_enabled(chat_id) else "Disabled"
        value = lambda name: "—" if last.get(name) in (None, "") else str(last[name])
        return (
            f"{tcfx_channel.NAME} · {chat_id} · {on} · XAUUSD, BTCUSD · limit orders only",
            f"One order per price; up to {setting('MAX_ORDERS_PER_SIGNAL', '4')} layers for a stated range · "
            f"{prices} prices · provider SL/TP · lot cap always on · low lot: {'×' + reduce if reduce else 'flagged'}",
            f"Last signal: {value('parsed')}",
            f"Decision: {value('decision')} · requested {value('requested')} · permitted {value('permitted')} · "
            f"layers {value('layers')} · low lot {'yes' if last.get('low_lot') else 'no'} · {value('reason')}",
        )

    def _avatar(self, cx, cy, chat_id, info, tag):
        c, size = self.canvas, int(40 * self.k)
        if info.avatar:
            key = ("avatar", chat_id, len(info.avatar), size)
            try:
                picture = Image.open(io.BytesIO(info.avatar)).convert("RGBA").resize((size, size), Image.LANCZOS)
                mask = Image.new("L", (size, size), 0)
                ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
                picture.putalpha(mask)
                c.picture(cx, cy, key, picture, anchor="center", tags=tag)
                return
            except (OSError, ValueError):
                pass
        c.create_oval((cx - 20) * c.k, (cy - 20) * c.k, (cx + 20) * c.k, (cy + 20) * c.k, fill=t.WELL,
                      outline=t.CYAN, width=1.5 * c.k, tags=tag)
        c.text(cx, cy, (info.name or "#")[0].upper(), 15, t.CYAN, True, anchor="center", tags=tag)

    def _toggle_slot(self, index):
        chat_id = self._slot_ids[index]
        if chat_id:
            self.controller.toggle_channel(chat_id, not self.controller.channel_enabled(chat_id))

    def add_channel(self):
        text = self.channel_new.get().strip()
        if text:
            self.controller.add_channel(text)
            self.channel_new.set("")

    def remove_channel(self, chat_id):
        if chat_id and self.confirm("Remove channel", f"Remove channel {chat_id} from the saved list? The copier "
                                                      "stops listening to it after the app is reopened."):
            self.controller.remove_channel(chat_id)

    def diagnose_channel(self, chat_id):
        if not chat_id:
            return
        if not self.controller.simulation:
            self.controller.telegram.refresh_channels([chat_id])
        else:
            self.controller.events.put(("info", f"{chat_id}: simulated channel, nothing to connect to."))

    # -- symbol mapping --------------------------------------------------------
    def _layout_symbols(self, x0, y0, x1, y1):
        self._title(x0, y0, "Symbol Mapping",
                    "Your broker's name for each instrument. " + (
                        "BTCXAU trading is switched on in .env." if self.btcxau_on() else
                        "BTCXAU is not traded unless BTCXAU_TRADING_ENABLED=true is set in .env."), x1 - x0)
        width = (x1 - x0 - 36) / 4
        top, bottom = y0 + 46, y1 - 38
        self._symbol_cards = {}
        for i, (key, setting) in enumerate(SYMBOL_KEYS.items()):
            x = x0 + i * (width + 12)
            self._symbol_cards[key] = (x, top, x + width, bottom)
            accent = t.VIOLET if key == "BTCXAU" else t.CYAN
            self.canvas.panel((x, top, x + width, bottom), accent, 14, 70, t.PANEL, t.PANEL)
            self.canvas.glow_text(x + 12, top + 6, key, 16, t.CYAN, accent)
            off = key == "BTCXAU" and not self.btcxau_on()
            self.canvas.badge((x + 12, top + 34, x + width - 12, top + 52),
                              SUPPORT[key] if off or key != "BTCXAU" else "AUTOMATED",
                              t.AMBER if off else t.GREEN, 8.5)
            self._place_page(self.symbol_entries[key], x + 12, top + 60, width - 24)
            half = (width - 30) / 2
            self.validate_buttons[key].draw((x + 10, bottom - 56, x + width - 10, bottom - 33))
            self.discover_buttons[key].draw((x + 10, bottom - 28, x + 16 + half, bottom - 6))
            self._place_page(self.discover_menus[key], x + 22 + half, bottom - 29, half - 12)
        self._save_row(x0, y1)

    def _save_row(self, x0, y1):
        self.save_button.draw((x0, y1 - 30, x0 + 150, y1 - 2))
        self.reload_button.draw((x0 + 160, y1 - 30, x0 + 330, y1 - 2))

    def _paint_symbols(self):
        for key, box in self._symbol_cards.items():
            quote = self.market.quote(key)
            result = self.controller.results.get(f"symbol:{key}")
            found = self.controller.results.get(f"discover:{key}")
            if found and self._seen.get(f"found:{key}") != found[0]:
                self._seen[f"found:{key}"] = found[0]
                self.discover_menus[key].configure(values=list(found[1]) or ["—"])
                self.discover_menus[key].set("Choose a match" if found[1] else "No match")
            running = dict(self.snap.running_values).get(SYMBOL_KEYS[key])
            state = (quote.status, quote.bid, quote.ask, quote.volume_min, quote.volume_max, quote.trade_mode, result,
                     found and found[2], running, self.market.link)
            self._region(f"symbol{key}", state,
                         lambda tag, k=key, b=box, q=quote, r=result, f=found, n=running:
                         self._draw_symbol(tag, k, b, q, r, f, n))

    def _draw_symbol(self, tag, key, box, q, result, found, running):
        c = self.canvas
        x0, y0, x1, y1 = box
        width = x1 - x0
        connected = q.bid is not None
        live = q.status == md.LIVE_TICK
        c.glow_text(x0 + 12, y0 + 88, price_text(q.bid, q.digits), 21 if width > 195 else 17,
                    t.TEXT if live else t.MUTED, (t.GREEN if q.direction >= 0 else t.RED) if live else t.PANEL,
                    tags=tag)
        source = "simulated" if self.market.simulated else q.status.lower()
        c.text(x0 + 13, y0 + 118, source, 9, t.AMBER if self.market.simulated or not live else t.GREEN, True,
               tags=tag)
        num = lambda v: "—" if v is None else f"{v:g}"
        available = ("Not offered" if q.status == md.UNAVAILABLE else "Yes" if connected else "Connect MT5")
        rows = (("Bid", price_text(q.bid, q.digits)), ("Ask", price_text(q.ask, q.digits)),
                ("Spread", price_text(q.spread, q.digits)), ("Available", available),
                ("Trading", q.trade_mode or "—"), ("Min lot", num(q.volume_min)), ("Max lot", num(q.volume_max)),
                ("Lot step", num(q.volume_step)), ("Contract", num(q.contract_size)),
                ("Decimals", str(q.digits) if connected else "—"))
        step = min(27, (y1 - 96 - (y0 + 134)) / len(rows))
        for i, (label, value) in enumerate(rows):
            self._field(x0 + 10, y0 + 134 + i * step, width - 20, label, value, tag=tag, h=max(15, step - 3))
        if found and found[2]:
            note, color = found[2], t.AMBER
        elif result:
            note, color = result[1], t.GREEN if result[2] else t.AMBER
        elif running and running != self.symbol_vars[SYMBOL_KEYS[key]].get():
            note, color = f"Engine is using {running}", t.AMBER
        else:
            note, color = "Not validated yet", t.MUTED
        self._wrap(x0 + 12, y1 - 90, width - 24, note[:90], 9, color, tags=tag)

    def validate_mapping(self, key):
        name = self.symbol_vars[SYMBOL_KEYS[key]].get().strip()
        if name:
            self.controller.validate_symbol(key, name)

    # -- risk settings ---------------------------------------------------------
    def _show_risk_view(self, name: str) -> None:
        self.risk_view = name
        self.layout()

    def _layout_risk(self, x0, y0, x1, y1):
        c = self.canvas
        self._title(x0, y0, "Risk Settings",
                    "Saved to .env after a backup, applied after reopening. Nothing changes until you press Save."
                    if self.risk_view == "Settings" else "Read-only. Values come from the running engine.",
                    x1 - x0 - 460)
        for i, (name, button) in enumerate(self.risk_tabs.items()):
            button.configure(solid=name == self.risk_view)
            button.draw((x1 - (4 - i) * 112, y0 + 2, x1 - (4 - i) * 112 + 106, y0 + 28))
        if self.risk_view != "Settings":
            self._risk_area = (x0, y0 + 44, x1, y1)
            if self.risk_view == "Policy":
                self.copy_policy_button.draw((x0, y1 - 28, x0 + 220, y1 - 2))
            return
        top, bottom = y0 + 44, y1 - 38
        half_w, half_h = (x1 - x0 - 12) / 2, (bottom - top - 8) / 2
        boxes = [(x0 + (i % 2) * (half_w + 12), top + (i // 2) * (half_h + 8),
                  x0 + (i % 2) * (half_w + 12) + half_w, top + (i // 2) * (half_h + 8) + half_h) for i in range(4)]
        self._box(boxes[0], "POSITION SIZING", t.CYAN)
        self._box(boxes[1], "ACCOUNT PROTECTION", t.MAGENTA)
        self._box(boxes[2], "TRADE PROTECTION", t.VIOLET)
        self._box(boxes[3], "RISK OVERVIEW", t.GREEN)
        self._overview_box = boxes[3]
        self._risk_marks = {}
        max_rows = max(len(SIZING) + 1, len(ACCOUNT), len(TRADE))
        step = min(34, (half_h - 32) / max_rows)
        bx0, by0, bx1, _ = boxes[0]
        c.text(bx0 + 14, by0 + 28 + step / 2, "Lots  L1 · L2 · L3 · L4", 10, t.TEXT, anchor="w")
        cell = min(56, (bx1 - bx0 - 170) / 4)
        for i, entry in enumerate(self.lot_entries):
            self._place_page(entry, bx1 - 10 - (4 - i) * (cell + 3), by0 + 29, cell, max(20, step - 3))
        for box, keys, offset in ((boxes[0], SIZING, 1), (boxes[1], ACCOUNT, 0), (boxes[2], TRADE, 0)):
            for n, key in enumerate(keys):
                y = box[1] + 28 + (n + offset) * step
                c.text(box[0] + 14, y + step / 2, FIELDS[key].label.split(" (")[0], 10, t.TEXT, anchor="w")
                control = self.risk_controls[key]
                if FIELDS[key].kind == "bool":
                    self._place_page(control, box[2] - 54, y + (step - 20) / 2, 44, 20)
                else:
                    self._place_page(control, box[2] - 80, y + 1, 70, max(20, step - 3))
                self._risk_marks[key] = (box[2] - 90, y + step / 2)
        self._hint_at = (x0 + 345, y1 - 16, x1)
        self._save_row(x0, y1)

    def _hint(self, key):
        self.hint = HINTS.get(key, "")

    def _paint_risk(self):
        if self.risk_view != "Settings":
            risk_views.paint(self)
            return
        x, y, right = self._hint_at
        self._region("hint", self.hint, lambda tag: self.canvas.text(x, y, self.hint[: int((right - x) / 5.3)], 10,
                                                                     t.CYAN, anchor="w", tags=tag))
        running = dict(self.snap.running_values)
        saved = self.controller.store.values()
        differ = tuple(k for k in (*SIZING, *ACCOUNT, *TRADE) if k in running and not _same(running[k], saved[k]))
        unsaved = tuple(k for k, v in self.risk_vars.items() if not _same(v.get(), saved[k]))

        def marks(tag):
            for key in differ:
                mx, my = self._risk_marks[key]
                self.canvas.text(mx, my, f"running {running[key]}"[:18], 9, t.AMBER, True, anchor="e", tags=tag)

        self._region("marks", tuple((k, running[k]) for k in differ), marks)
        _, balance, floating, equity, *_ = self._account_view()
        self._region("overview", (balance, floating, equity, differ, unsaved, bool(running), self.lot_cap_line()),
                     lambda tag: self._draw_overview(tag, balance, floating, equity, differ, unsaved, bool(running)))

    def _draw_overview(self, tag, balance, floating, equity, differ, unsaved, running):
        c = self.canvas
        x0, y0, x1, y1 = self._overview_box
        half = (x1 - x0 - 30) / 2
        try:
            lots = sum(float(v.get()) for v in self.lot_vars) * float(self.risk_vars["RISK_LOT_MULTIPLIER"].get())
            exposure = f"{lots:.2f} lots"
        except ValueError:
            exposure = "Check lots"
        drawdown = "Unavailable" if not balance or floating is None else f"{max(0.0, -floating) / balance:.1%}"
        number = lambda v: "Unavailable" if v is None else f"{v:,.2f}"
        cells = (("Lots per signal", exposure), ("Equity", number(equity)), ("Floating", number(floating)),
                 ("Open drawdown", drawdown))
        for i, (label, value) in enumerate(cells):
            self._field(x0 + 10 + (i % 2) * (half + 10), y0 + 28 + (i // 2) * 24, half, label, value, tag=tag, h=21)
        on, off = [], []
        for key, name in PROTECTIONS:
            value = self.risk_vars[key].get().strip().lower()
            try:
                active = value == "true" if FIELDS[key].kind == "bool" else float(value) > 0
            except ValueError:
                active = False
            (on if active else off).append(name)
        # Segmented bar: one block per protection, lit when on.
        width = (x1 - x0 - 20) / len(PROTECTIONS)
        for i in range(len(PROTECTIONS)):
            c.key((x0 + 10 + i * width, y0 + 79, x0 + 10 + (i + 1) * width - 3, y0 + 86), t.GREEN if i < len(on)
                  else "#2D3B6B", 2, lit=i < len(on), tags=tag)
        y = y0 + 92
        account_off = not any(n in on for _, n in PROTECTIONS[:4])
        lines = [(self.lot_cap_line(), t.CYAN)]
        if account_off:
            lines.append(("⚠ No account loss protection is switched on.", t.RED))
        lines.append((f"On ({len(on)}): {', '.join(on) or 'none'}", t.GREEN))
        lines.append((f"Off ({len(off)}): {', '.join(off) or 'none'}", t.AMBER))
        if unsaved:
            lines.append((f"{len(unsaved)} unsaved change(s), shown values are not in effect.", t.CYAN))
        lines.append((f"{len(differ)} saved value(s) differ from the running engine." if differ else
                      "Running engine matches saved values." if running else
                      "Engine not running: these are saved values.", t.AMBER if differ else t.MUTED))
        for text, color in lines:
            if y > y1 - 16:
                break
            y += self._wrap(x0 + 12, y, x1 - x0 - 24, text, 9, color, tags=tag) + 2

    def btcxau_on(self) -> bool:
        return self.controller.store.get("BTCXAU_TRADING_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")

    def lot_cap_line(self) -> str:
        """Only what the engine says it enforced; the saved setting alone is not reported as active."""
        setting = self.risk_vars["ENFORCE_HIGH_RISK_LOT_CAP"].get().strip().lower() == "true"
        try:
            last = json.loads((self.controller.store.data_dir / "lot_cap_status.json").read_text(encoding="utf-8"))
            when = time.strftime("%d %b %H:%M", time.localtime(float(last["at"])))
            money = lambda v: "—" if v is None else f"{float(v):,.2f}"
            used = "unknown" if last.get("used") is None else f"{last['used']:.2f}"
            text = (f"Lot cap last enforced {when}: {last['allowed']:.2f} of {last['requested']:.2f} lots allowed, "
                    f"{used}/{last['limit']:.2f} committed before "
                    f"({'with' if last.get('includes_pending') else 'without'} pending). Balance "
                    f"{money(last.get('balance'))} {last.get('currency') or ''}, credit {money(last.get('credit'))} "
                    "(not counted).")
            return f"{text} {last.get('reason') or ''}".strip()
        except (OSError, ValueError, KeyError, TypeError):
            return ("Lot cap is switched on; the engine has not checked an order yet." if setting else
                    "Lot cap is off.")

    def _save_current(self):
        self.save(self.symbol_vars if self.current_page == "Symbol Mapping" else self.risk_vars)

    def _reload_current(self):
        self.reload(self.symbol_vars if self.current_page == "Symbol Mapping" else self.risk_vars)

    def save(self, variables) -> None:
        values = {key: var.get() for key, var in variables.items()}
        saved = self.controller.store.values()
        turned_off = [name for key, name in PROTECTIONS if key in values
                      and _active(saved[key]) and not _active(values[key])]
        body = "These settings change how real orders are sized and protected. Save?"
        if turned_off:
            body = f"You are switching OFF: {', '.join(turned_off)}.\n\n{body}"
        if self.confirm("Save settings", body):
            self.controller.save_settings(values)

    def reload(self, variables) -> None:
        values = self.controller.store.values()
        for key, var in variables.items():
            var.set(values[key])
        if variables is self.risk_vars:
            self._split_lots()

    # -- system logs -------------------------------------------------------------
    def _layout_logs(self, x0, y0, x1, y1):
        c = self.canvas
        width = (x1 - x0 - 30) / 4
        self._counter_boxes = []
        for i, (level, color) in enumerate((("INFO", t.CYAN), ("SUCCESS", t.GREEN), ("WARNING", t.AMBER),
                                            ("ERROR", t.RED))):
            box = (x0 + i * (width + 10), y0, x0 + i * (width + 10) + width, y0 + 54)
            c.panel(box, color, 12, 80)
            c.text(box[0] + 14, box[1] + 9, f"{level} EVENTS", 9.5, color, True)
            self._counter_boxes.append((box, level, color))
        side = 232 if self.W < 1180 else 290
        c.panel((x0, y0 + 64, x1 - side - 10, y1), t.VIOLET)
        self._place(self.log_view, x0 + 8, y0 + 72, x1 - side - 26 - x0, y1 - y0 - 80)
        self._diag_box = (x1 - side, y0 + 64, x1, y1)
        self._box(self._diag_box, "HEALTH" if self.health_view else "DIAGNOSTICS", t.CYAN)
        half = x1 - side / 2
        self.health_button.text = "Diagnostics" if self.health_view else "Health"
        self.health_button.draw((x1 - side + 10, y1 - 32, half - 3, y1 - 8))
        self.audit_button.draw((half + 3, y1 - 32, x1 - 10, y1 - 8))

    def _paint_logs(self):
        entries = self.log_view.entries
        counts = {level: sum(1 for e in entries if e[2] == level) for _, level, _ in self._counter_boxes}

        def counters(tag):
            for box, level, color in self._counter_boxes:
                self.canvas.glow_text(box[2] - 16, box[1] + 26, str(counts[level]), 20, t.TEXT, color, anchor="e",
                                      tags=tag) if False else self.canvas.glow_text(
                    box[0] + 14, box[1] + 22, str(counts[level]), 20, t.TEXT, color, tags=tag)

        self._region("counters", tuple(counts.values()), counters)
        snap, market = self.snap, self.market
        updated = [q.updated for q in market.quotes if q.updated]
        problems = [i for i in self.config_issues() if i.level != diag.OK]
        errors = [e for e in entries if e[2] == "ERROR"][-3:]
        rows = (("Telegram", snap.telegram.replace("TG ", "").title()), ("MT5", market.link.replace("MT5 ", "").title()),
                ("Engine", snap.engine.replace("ENGINE ", "").title()),
                ("Market feed", "Simulated" if market.simulated else
                 f"{sum(q.status == md.LIVE_TICK for q in market.quotes)} of {len(market.quotes)} live"),
                ("Last update", time.strftime("%H:%M:%S", time.localtime(max(updated))) if updated else "—"),
                ("Uptime", diag.uptime(self.started)),
                ("Heartbeat", time.strftime("%H:%M:%S", time.localtime(max(self.controller.monitor.last_ok.values())))
                 if self.controller.monitor.last_ok else "—"),
                ("Link failures", str(len(self.controller.monitor.failures))),
                ("Configuration", "Valid" if not problems else f"{len(problems)} issue(s)"))

        if self.health_view:
            self._paint_health()
            return

        def draw(tag):
            x0, y0, x1, y1 = self._diag_box
            for i, (label, value) in enumerate(rows):
                self._field(x0 + 10, y0 + 30 + i * 24, x1 - x0 - 20, label, value, tag=tag, h=21)
            y = y0 + 34 + len(rows) * 24
            self.canvas.text(x0 + 14, y, "RECENT ERRORS", 9.5, t.RED, True, tags=tag)
            y += 18
            for entry in errors or [(0, 0, "", "None recorded.")]:
                if y > y1 - 66:
                    break
                y += self._wrap(x0 + 14, y, x1 - x0 - 28, entry[3][:80], 9, t.MUTED, tags=tag) + 6

        self._region("diagnostics", (rows, tuple(errors)), draw)

    def toggle_health(self):
        self.health_view = not self.health_view
        self.layout()

    def health_rows(self) -> list:
        cpu = self._cpu.sample()
        own, used, total = sysmon.memory()
        market, monitor = self.market, self.controller.monitor
        processing, execution = sysmon.durations(self.controller.audit_events())
        number = lambda v, fmt: "Not measured" if v is None else fmt.format(v)
        clock = lambda v: "—" if not v else time.strftime("%H:%M:%S", time.localtime(v))
        failures = monitor.failures
        return [("App CPU", number(cpu, "{:.1f}%")), ("App memory", number(own, "{:,.0f} MB")),
                ("System memory", "Not measured" if used is None else f"{used:.1f} / {total:.1f} GB"),
                ("Uptime", diag.uptime(self.started)), ("Telegram latency", "Not measured"),
                ("MT5 request", number(market.latency_ms, "{:.1f} ms")),
                ("Data refresh", number(market.poll_ms, "{:.1f} ms")),
                ("Signal processing", number(processing, "{:.2f} s")),
                ("Order execution", number(execution, "{:.2f} s")),
                ("UI queue", str(self.controller.events.qsize())),
                ("Audit queue", f"{audit.pending()} ({audit.dropped} lost)"),
                ("Heartbeat", clock(max(monitor.last_ok.values(), default=None))),
                ("Market update", clock(market.created)),
                ("Last failure", f"{failures[-1][1]} {clock(failures[-1][0])}" if failures else "None")]

    def _paint_health(self):
        rows = self.health_rows()

        def draw(tag):
            x0, y0, x1, y1 = self._diag_box
            step = max(19, min(25, (y1 - y0 - 72) / len(rows)))
            for i, (label, value) in enumerate(rows):
                self._field(x0 + 10, y0 + 30 + i * step, x1 - x0 - 20, label, value, tag=tag, h=step - 3)

        self._region("diagnostics", ("health", tuple(rows)), draw)

    def export_logs(self, lines):
        folder = self.controller.store.data_dir
        path = filedialog.asksaveasfilename(
            parent=self, initialdir=str(folder), defaultextension=".txt",
            initialfile=f"copier-log-{time.strftime('%Y%m%d-%H%M%S')}.txt", filetypes=[("Text", "*.txt")])
        if path:
            try:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("\n".join(lines) + "\n")
            except OSError as exc:
                self.controller.events.put(("error", f"Could not export: {exc}"))

    def export_audit(self):
        folder = self.controller.store.data_dir
        events = audit.query(folder / "audit.db", limit=20000)
        if not events:
            self.controller.events.put(("info", "No audit events yet. They are recorded when the engine runs."))
            return
        path = filedialog.asksaveasfilename(
            parent=self, initialdir=str(folder), defaultextension=".csv",
            initialfile=f"copier-audit-{time.strftime('%Y%m%d-%H%M%S')}.csv", filetypes=[("CSV", "*.csv")])
        if path:
            try:
                write_csv(path, events)
            except OSError as exc:
                self.controller.events.put(("error", f"Could not export: {exc}"))

    def open_log_folder(self):
        folder = self.controller.store.data_dir
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except OSError:
            self.controller.events.put(("info", f"Log folder: {folder}"))

    # -- connection & setup ------------------------------------------------------
    def config_issues(self):
        if time.monotonic() - getattr(self, "_issues_at", -10) > 2:
            self._issues_at = time.monotonic()
            self._issues = diag.config_issues(self.controller.store, self.controller.telegram.session_exists(),
                                              self.market)
            if not self.controller.simulation:
                self._issues = health.state_issues(self.controller.store, self.market) + self._issues
        return self._issues

    def _layout_setup(self, x0, y0, x1, y1):
        c = self.canvas
        self._title(x0, y0, "Connection & Setup",
                    "Codes and two-step passwords are never saved. Nothing here starts trading.", x1 - x0)
        top = y0 + 44
        width = (x1 - x0 - 20) / 3
        boxes = [(x0 + i * (width + 10), top, x0 + i * (width + 10) + width, y1) for i in range(3)]
        self._setup_boxes = boxes
        self._box(boxes[0], "TELEGRAM", t.CYAN)
        self._box(boxes[1], "METATRADER 5", t.VIOLET)
        self._box(boxes[2], "CONFIGURATION CHECKS", t.MAGENTA)
        for box, fields, save in ((boxes[0], (("TELEGRAM_API_ID", "API ID"), ("TELEGRAM_API_HASH", "API Hash"),
                                              ("TELEGRAM_PHONE", "Phone number")), self.tg_save),
                                  (boxes[1], (("MT5_LOGIN", "Account login"), ("MT5_SERVER", "Broker server"),
                                              ("MT5_PATH", "Terminal path (optional)")), self.mt5_save)):
            y = box[1] + 28
            for key, label in fields:
                if key == "TELEGRAM_API_HASH" and self.controller.store.get(key):
                    label = "API Hash (saved; blank keeps it)"
                c.text(box[0] + 14, y, label, 9.5, t.MUTED)
                self._place_page(self.setup_entries[key], box[0] + 12, y + 14, box[2] - box[0] - 24)
                y += 42
            save.draw((box[0] + 10, y + 1, box[2] - 10, y + 25))
        half = (width - 26) / 2
        x, y = boxes[0][0] + 10, boxes[0][1] + 186
        self.tg_connect.draw((x, y, x + half, y + 24))
        self.tg_test.draw((x + half + 6, y, x + width - 20, y + 24))
        x = boxes[1][0] + 10
        third = (width - 32) / 3
        self.mt5_connect.draw((x, y, x + third, y + 24))
        self.mt5_disconnect.draw((x + third + 6, y, x + 2 * third + 6, y + 24))
        self.mt5_test.draw((x + 2 * third + 12, y, x + width - 20, y + 24))

    def _paint_setup(self):
        auth = self.controller.telegram.state
        store = self.controller.store
        result = self.controller.results.get("mt5")
        account = None if self.market.simulated else self.market.account
        session = self.controller.telegram.session_exists()
        channels = store.channel_ids()
        self._region("tg", (auth, session, tuple(channels), self.controller.simulation),
                     lambda tag: self._draw_telegram(tag, auth, session, channels))
        self._region("mt5panel", (self.market.link, account, result),
                     lambda tag: self._draw_mt5(tag, account, result))
        issues = self.config_issues()
        self._region("checks", tuple(issues), lambda tag: self._draw_checks(tag, issues))

    def _draw_telegram(self, tag, auth, session, channels):
        c = self.canvas
        x0, y0, x1, y1 = self._setup_boxes[0]
        width = x1 - x0
        half = (width - 26) / 2
        y = y0 + 216
        status = "Simulation mode" if self.controller.simulation else "Working…" if auth.busy else auth.status
        self._field(x0 + 10, y, width - 20, "Sign-in", status, t.GREEN if status == "Signed in" else t.AMBER, tag)
        self._field(x0 + 10, y + 25, width - 20, "Session file", "Present" if session else "Missing", tag=tag)
        self._field(x0 + 10, y + 50, width - 20, "Channel IDs", ", ".join(channels) or "None", tag=tag)
        y += 78
        for widget in (self.code_entry, self.password_entry):
            widget.place_forget()
        step = self.controller.telegram.state.status
        if step in (CODE_SENT, PASSWORD_NEEDED):
            entry = self.code_entry if step == CODE_SENT else self.password_entry
            self._place_page(entry, x0 + 12, y, width - 116)
            self.tg_submit.draw((x1 - 96, y - 1, x1 - 10, y + 25))
            self.tg_cancel.draw((x0 + 10, y + 30, x1 - 10, y + 52))
            y += 58
        else:
            self.tg_submit.hide()
            self.tg_cancel.hide()
        self.channels_link.draw((x0 + 10, y, x0 + 10 + half, y + 22))
        self.tg_signout.draw((x0 + 16 + half, y, x1 - 10, y + 22))
        y += 28
        note = auth.detail or "Save your API ID and Hash, then press Connect Telegram."
        if y < y1 - 16:
            self._wrap(x0 + 14, y, width - 28, note[:int((y1 - y) / 13 * (width - 28) / 6)], 9.5, t.MUTED, tags=tag)

    def _draw_mt5(self, tag, account, result):
        x0, y0, x1, y1 = self._setup_boxes[1]
        width = x1 - x0 - 20
        money = lambda v: "Unavailable" if account is None else f"{v:,.2f}"
        check = diag.account_check(self.controller.store, account)
        verified = {diag.OK: "Matches", diag.WARN: "Unverified", diag.FAIL: "MISMATCH"}[check.level]
        rows = (("Status", "Simulated" if self.market.simulated else self.market.link.replace("MT5 ", "").title()),
                ("Account", verified), ("Currency", account.currency if account else "Unavailable"),
                ("Type", (account.kind or "Unknown") if account else "Unavailable"),
                ("Balance", money(account and account.balance)), ("Equity", money(account and account.equity)),
                ("Broker credit", money(account and account.credit)))
        y = y0 + 216
        for label, value in rows:
            color = t.RED if value == "MISMATCH" else t.TEXT
            self._field(x0 + 10, y, width, label, value, color, tag)
            y += 25
        if y < y1 - 20:
            text = result[1] if result else check.title
            color = (t.GREEN if result[2] else t.AMBER) if result else t.MUTED
            self._wrap(x0 + 14, y + 4, width - 8, text[:int(max(1, (y1 - y) / 13) * (width - 8) / 6)], 9.5, color,
                       tags=tag)

    def _draw_checks(self, tag, issues):
        c = self.canvas
        x0, y0, x1, y1 = self._setup_boxes[2]
        y = y0 + 30
        shown = 0
        problems = [i for i in issues if i.level != diag.OK]
        for issue in problems:
            if y > y1 - 52:
                break
            color = t.RED if issue.level == diag.FAIL else t.AMBER
            c.dot(x0 + 16, y + 7, color, 3, tags=(tag,))
            y += self._wrap(x0 + 28, y, x1 - x0 - 40, issue.title, 10, color, tags=tag) + 2
            y += self._wrap(x0 + 28, y, x1 - x0 - 40, issue.fix, 9, t.MUTED, tags=tag) + 8
            shown += 1
        if shown < len(problems):
            c.text(x0 + 28, y1 - 16, f"+ {len(problems) - shown} more", 9.5, t.MUTED, tags=tag)
        if not problems:
            c.text(x0 + 16, y, "All configuration checks pass.", 10.5, t.GREEN, True, tags=tag)

    def _telegram(self, action, *args):
        if self.controller.simulation:
            self.controller.events.put(("error", "Telegram is not contacted in Simulation mode."))
            return
        action(*args)

    def connect_telegram(self):
        self._telegram(self.controller.telegram.send_code, self.setup_vars["TELEGRAM_PHONE"].get())

    def submit_login(self):
        service = self.controller.telegram
        if service.state.status == CODE_SENT:
            code = self.code_entry.get()
            self.code_entry.delete(0, "end")
            self._telegram(service.submit_code, code)
        elif service.state.status == PASSWORD_NEEDED:
            password = self.password_entry.get()
            self.password_entry.delete(0, "end")
            self._telegram(service.submit_password, password)

    def sign_out(self):
        if self.confirm("End Telegram session", "Sign this app out of Telegram? You will need a new code to sign "
                                                "in again, and the command-line copier shares this session."):
            self._telegram(self.controller.telegram.sign_out)

    def save_setup(self, group):
        values = {k: v.get() for k, v in self.setup_vars.items() if k.startswith(group)}
        if self.confirm("Save connection settings", "Save these settings to .env? A backup is made first."):
            self.controller.save_setup(values)
            self.setup_vars["TELEGRAM_API_HASH"].set("")


def write_csv(path, events) -> None:
    names = ("time", "mode", "kind", "signal", "chat", "ticket", "symbol", "reason", "data")
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(names)
        for e in events:
            row = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e["at"])),
                   *[e[n] for n in names[1:-1]], json.dumps(e["data"]) if e["data"] else ""]
            writer.writerow(csv_safe(v) for v in row)


def csv_safe(value):
    """Spreadsheets run cells that start with a formula character; Telegram text must not."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _active(value: str) -> bool:
    text = str(value).strip().lower()
    try:
        return float(text) > 0
    except ValueError:
        return text == "true"


def _same(a: str, b: str) -> bool:
    a, b = str(a).strip().lower(), str(b).strip().lower()
    try:
        return [float(x) for x in a.strip("[]").split(",")] == [float(x) for x in b.strip("[]").split(",")]
    except ValueError:
        return a == b
