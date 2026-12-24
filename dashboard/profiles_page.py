"""Profiles & Preferences screen, plus the tray and notification wiring. Never places an order."""

from __future__ import annotations

import threading
import time
import webbrowser
from tkinter import filedialog

import customtkinter as ctk

from dashboard import __version__, backup, notifications as nt, profiles, theme as t, updates, widgets as w
from dashboard.tray import Tray, app_image

TABS = ("Broker accounts", "Strategy profiles", "Preferences", "Backup & updates")


class ProfilesPage:
    def _build_profiles(self):
        store = self.controller.store
        self.pr_tab = TABS[0]
        self.broker_profiles = profiles.BrokerProfiles(store)
        self.strategy_profiles = profiles.StrategyProfiles(store)
        self.pr_name, self.pr_login, self.pr_server, self.pr_terminal = (ctk.StringVar() for _ in range(4))
        self.pr_broker = ctk.StringVar(value=profiles.BROKERS[0])
        self.pr_include_state = ctk.BooleanVar(value=False)
        self.pr_selected = ""
        self.pr_status = ""
        self.pr_compare: list = []
        self._pr_version = 0
        self._release = None
        self.pr_entries = {n: self._entry(v) for n, v in (("name", self.pr_name), ("login", self.pr_login),
                                                          ("server", self.pr_server), ("terminal", self.pr_terminal))}
        self.pr_broker_menu = self._menu(list(profiles.BROKERS), lambda _v: None, self.pr_broker)
        button = self._page_button
        self.pr_tabs = {n: button(n, lambda n=n: self.profiles_tab(n)) for n in TABS}
        act = self.profile_action
        self.pr_buttons = {
            TABS[0]: [button("Save current as profile", lambda: act("save_current"), t.GREEN),
                      button("Add new account", lambda: act("new_account"), t.CYAN),
                      button("Switch to selected", lambda: act("switch"), t.AMBER),
                      button("Remove selected", lambda: act("remove_account"), t.RED)],
            TABS[1]: [button("Create from current", lambda: act("create"), t.GREEN),
                      button("Duplicate", lambda: act("duplicate")), button("Rename", lambda: act("rename")),
                      button("Delete", lambda: act("delete"), t.RED), button("Compare", lambda: act("compare")),
                      button("Apply", lambda: act("apply"), t.AMBER),
                      button("Restore previous", lambda: act("previous"), t.AMBER),
                      button("Export", lambda: act("export"), t.VIOLET),
                      button("Import", lambda: act("import"), t.VIOLET)],
            TABS[3]: [button("Create backup", lambda: act("backup"), t.GREEN),
                      button("Restore from file…", lambda: act("restore"), t.AMBER),
                      button("Check for updates", self.check_updates),
                      button("Open download page", self.open_release, t.VIOLET)],
        }
        self.pr_toggles = {key: button("", lambda k=key: self.toggle_preference(k))
                           for key in ("notifications", "tray", "updates_at_start",
                                       *(f"cat:{c}" for c in nt.CATEGORIES))}
        self.pr_state_button = button("", lambda: (self.pr_include_state.set(not self.pr_include_state.get()),
                                                   self._pr_refresh()))
        self.pr_severity = ctk.StringVar(value=nt.SEVERITIES[0])
        self.pr_severity_menu = self._menu(list(nt.SEVERITIES), lambda _v: self.save_preferences(), self.pr_severity)

        # notifications and tray
        self.preferences = store.preferences()
        self.pr_severity.set(nt.SEVERITIES[min(2, max(0, int(self.preferences.get("severity", 0))))])
        self._tray_lines = ["Engine: stopped", "Telegram: —", "MT5: —"]
        self.tray = Tray(lambda: self._tray_lines, app_image)
        self.notifier = nt.Notifier(self.tray.notify)
        self._seen_event_at = time.time()
        self._notify_at = 0.0
        self.apply_preferences()
        self.bind("<Unmap>", self._minimised, add="+")
        if self.preferences.get("updates_at_start"):
            self.after(3000, self.check_updates)

    # -- tray and notifications --------------------------------------------------
    def apply_preferences(self):
        p = self.preferences
        self.notifier.enabled = bool(p.get("notifications"))
        self.notifier.minimum = int(p.get("severity", 0))
        self.notifier.muted = set(p.get("muted", []))
        if p.get("notifications") or p.get("tray"):
            self.tray.start()
        else:
            self.tray.stop()

    def save_preferences(self):
        self.preferences["severity"] = nt.SEVERITIES.index(self.pr_severity.get())
        self.controller.store.save_preferences(self.preferences)
        self.apply_preferences()
        self._pr_refresh()

    def toggle_preference(self, key: str):
        if key.startswith("cat:"):
            muted = set(self.preferences.get("muted", [])) ^ {key[4:]}
            self.preferences["muted"] = sorted(muted)
        else:
            self.preferences[key] = not self.preferences.get(key)
        self.save_preferences()

    def _minimised(self, event):
        if event.widget is self and self.preferences.get("tray") and self.tray.running:
            self.after(50, lambda: self.state() == "iconic" and self.withdraw())

    def service_tray(self):
        """Called from the window's poll loop."""
        while not self.tray.actions.empty():
            action = self.tray.actions.get_nowait()
            if action == "pause":
                self.controller.toggle_pause()
                continue
            self.deiconify()
            self.lift()
            if action == "exit":
                self.close()
        now = time.monotonic()
        if now - self._notify_at < 3:
            return
        self._notify_at = now
        snap, market = self.snap, self.market
        self._tray_lines = [f"Engine: {snap.engine.replace('ENGINE ', '').lower()}",
                            f"Telegram: {snap.telegram.replace('TG ', '').lower()}",
                            f"MT5: {market.link.replace('MT5 ', '').lower()}"]
        self.tray.refresh()
        if not self.notifier.enabled:
            self._seen_event_at = time.time()
            return
        for event in self.controller.audit_events():
            if event["at"] <= self._seen_event_at:
                continue
            self._seen_event_at = event["at"]
            found = nt.classify(event)
            if found:
                self.notifier.notify(*found)

    # -- updates --------------------------------------------------------------------
    def check_updates(self):
        self.pr_status = "Asking GitHub for the latest release…"
        result: list = []
        threading.Thread(target=lambda: result.append(updates.check(__version__)), daemon=True).start()

        def wait():
            if not result:
                self.after(200, wait)
                return
            self._release = result[0]
            self.pr_status = result[0].message
            if result[0].newer:
                self.show_toast(result[0].message + " See Profiles & Preferences.")
            self._pr_refresh()

        self.after(200, wait)
        self._pr_refresh()

    def open_release(self):
        webbrowser.open(self._release.link if self._release else updates.PAGE)

    # -- actions -----------------------------------------------------------------
    def _pr_refresh(self):
        self._pr_version += 1
        if self.current_page == "Profiles & Preferences":
            self.paint()

    def _require_stopped(self, what: str):
        if self.controller.simulation:
            raise ValueError(f"{what} is not available in Simulation mode.")
        if self.controller.engine_alive or self.controller.engine_running_elsewhere():
            raise ValueError(f"Stop the engine before you {what.lower()}.")

    def profile_action(self, action: str):
        try:
            message = self._do_profile_action(action)
        except (ValueError, OSError, KeyError) as exc:
            message = str(exc.args[0]) if isinstance(exc, ValueError) else f"Could not do that: {type(exc).__name__}"
        if message:
            self.pr_status = message
        self._pr_refresh()

    def _do_profile_action(self, action: str) -> str:
        brokers, strategies = self.broker_profiles, self.strategy_profiles
        name, selected = self.pr_name.get(), self.pr_selected
        csv_type, json_type = [("Zip backup", "*.zip")], [("Strategy profile", "*.json")]
        if action in ("switch", "remove_account", "duplicate", "rename", "delete", "compare", "apply",
                      "export") and not selected:
            return "Select a profile in the list first."
        if action == "save_current":
            made = brokers.create_from_current(name, self.pr_broker.get())
            return f"Saved the current account as {made}."
        if action == "new_account":
            made = brokers.create(name, self.pr_broker.get(), self.pr_login.get(), self.pr_server.get(),
                                  self.pr_terminal.get())
            return f"Added {made}. It has its own trade state and history."
        if action == "switch":
            self._require_stopped("Switch account")
            if not self.confirm("Switch account", f"Switch to {selected}? Positions on the current account stay "
                                "open and are NOT managed until you switch back. A saved MT5 password is cleared."):
                return ""
            brokers.switch(selected)
            self.controller.restart_required = True
            return "Switched. Close and reopen the app, then check the account on Connection & Setup."
        if action == "remove_account":
            if self.confirm("Remove profile", f"Remove {selected}? Its trade files stay on disk."):
                brokers.delete(selected)
                self.pr_selected = ""
            return ""
        if action == "create":
            return f"Saved {strategies.create(name)} from the current settings."
        if action == "duplicate":
            self.pr_selected = strategies.duplicate(selected)
            return f"Created {self.pr_selected}."
        if action == "rename":
            self.pr_selected = strategies.rename(selected, name)
            return "Renamed."
        if action == "delete":
            if self.confirm("Delete profile", f"Delete {selected}?"):
                strategies.delete(selected)
                self.pr_selected, self.pr_compare = "", []
            return ""
        if action == "compare":
            current = self.controller.store.values()
            self.pr_compare = profiles.differences(strategies.all()[selected], current)
            return "No differences from the current settings." if not self.pr_compare else ""
        if action in ("apply", "previous"):
            self._require_stopped("Apply settings")
            values = strategies.all()[selected] if action == "apply" else strategies.previous()
            if not values:
                return "There are no earlier settings to restore."
            if not self.confirm("Apply settings", "Write these risk and symbol settings? They take effect after "
                                "you reopen the app."):
                return ""
            saved = strategies.apply(values)
            if saved:
                self.controller.restart_required = True
            return f"{len(saved)} setting(s) changed. Close and reopen the app." if saved else "Already in use."
        if action == "export":
            path = filedialog.asksaveasfilename(parent=self, defaultextension=".json", filetypes=json_type,
                                                initialfile=f"{selected}.json")
            if not path:
                return ""
            strategies.export(selected, path)
            return "Exported. It contains no passwords or keys."
        if action == "import":
            path = filedialog.askopenfilename(parent=self, filetypes=json_type)
            return f"Imported {strategies.import_file(path)}. It is saved, not applied." if path else ""
        if action == "backup":
            path = backup.create(self.controller.store)
            return f"Backup created: {path.name} (no passwords, keys or Telegram session)."
        if action == "restore":
            return self._restore(csv_type)
        return ""

    def _restore(self, types) -> str:
        store = self.controller.store
        path = filedialog.askopenfilename(parent=self, initialdir=str(store.data_dir / "backups"), filetypes=types)
        if not path:
            return ""
        manifest, _ = backup.verify(path)
        if self.controller.engine_alive or self.controller.engine_running_elsewhere():
            raise ValueError("Stop the engine (also any copier started from the command line) before you restore.")
        include = self.pr_include_state.get()
        if include:
            market = self.market
            if market.simulated or market.positions is None:
                raise ValueError("Connect MT5 (Live) first, so restored trade state can be checked against the "
                                 "broker. Or turn off 'Include trade state'.")
        made = time.strftime("%d %b %Y %H:%M", time.localtime(manifest["created"]))
        warning = (f"Restore the backup from {made}? A backup of the current files is made first."
                   + (f"\n\nTrade state will be REPLACED. The broker shows {len(market.positions)} open position(s); "
                      "check the warnings on Connection & Setup before starting." if include else ""))
        if not self.confirm("Restore backup", warning):
            return ""
        restored, safety = backup.restore(store, path, include)
        self.controller.restart_required = True
        return f"Restored {len(restored)} file(s); previous files saved in {safety.name}. Reopen the app."

    def select_profile(self, index: int):
        names = list(self._pr_names())
        if index < len(names):
            self.pr_selected = names[index]
            self.pr_name.set(names[index])
            self.pr_compare = []
            self._pr_refresh()

    def _pr_names(self):
        return self.broker_profiles.all() if self.pr_tab == TABS[0] else self.strategy_profiles.all()

    def profiles_tab(self, name: str):
        self.pr_tab, self.pr_selected, self.pr_status, self.pr_compare = name, "", "", []
        self.layout()

    # -- layout and paint -------------------------------------------------------
    def _layout_profiles(self, x0, y0, x1, y1):
        c = self.canvas
        for i, (name, button) in enumerate(self.pr_tabs.items()):
            button.accent = t.CYAN if name == self.pr_tab else t.DIM
            button.draw((x0 + i * 130, y0, x0 + i * 130 + 124, y0 + 26))
        self._pr_box = (x0, y0 + 36, x1, y1 - 20)
        self._pr_foot = (x0, y1 - 8, x1)
        buttons = self.pr_buttons.get(self.pr_tab, [])
        if self.pr_tab == TABS[0]:
            fields = (("Profile name", "name"), ("Broker", None), ("MT5 account", "login"),
                      ("Broker server", "server"), ("Terminal path", "terminal"))
            left = x1 - 320
            for i, (label, key) in enumerate(fields):
                y = y0 + 70 + i * 32
                c.text(left + 12, y + 12, label, 10, t.MUTED, anchor="w")
                widget = self.pr_entries[key] if key else self.pr_broker_menu
                self._place_page(widget, left + 108, y, 200)
            for i, button in enumerate(buttons):
                y = y0 + 236 + i * 34
                button.draw((left + 12, y, x1 - 12, y + 28))
        elif self.pr_tab == TABS[1]:
            c.text(x1 - 308, y0 + 82, "Name", 10, t.MUTED, anchor="w")
            self._place_page(self.pr_entries["name"], x1 - 254, y0 + 70, 242)
            for i, button in enumerate(buttons):
                x, y = x1 - 308 + (i % 2) * 150, y0 + 104 + (i // 2) * 32
                button.draw((x, y, x + 144, y + 26))
        elif self.pr_tab == TABS[2]:
            self._place_page(self.pr_severity_menu, x0 + 230, y0 + 118, 180)
        else:
            mid = x0 + (x1 - x0) / 2
            buttons[0].draw((x0 + 12, y0 + 70, x0 + 180, y0 + 100))
            buttons[1].draw((x0 + 188, y0 + 70, x0 + 356, y0 + 100))
            buttons[2].draw((mid + 16, y0 + 70, mid + 180, y0 + 100))
            buttons[3].draw((mid + 188, y0 + 70, mid + 356, y0 + 100))

    def _paint_profiles(self):
        key = (self.pr_tab, self._pr_version, self.pr_status, self.pr_selected, self.tray.running,
               self.controller.simulation, self.W, self.H)

        def draw(tag):
            {TABS[0]: self._pr_brokers, TABS[1]: self._pr_strategies, TABS[2]: self._pr_preferences,
             TABS[3]: self._pr_backup}[self.pr_tab](tag)
            x, y, right = self._pr_foot
            self.canvas.text(x, y, w.fit(self.pr_status or "Saved profiles change nothing until you switch or apply "
                             "them.", right - x, 10), 10, t.AMBER if self.pr_status else t.MUTED, anchor="w", tags=tag)

        self._region("profiles", key, draw)

    def _pr_brokers(self, tag):
        c = self.canvas
        x0, y0, x1, y1 = self._pr_box
        left = x1 - 320
        c.panel((x0, y0, left - 8, y1), t.CYAN, 12, 45, tags=tag)
        c.panel((left, y0, x1, y1), t.VIOLET, 12, 55, tags=tag)
        c.text(left + 12, y0 + 10, "ACCOUNT DETAILS", 10, t.VIOLET, True, tags=tag)
        data, active = self.broker_profiles.all(), self.broker_profiles.active
        market = self.market
        if market.account and not market.simulated:
            self.broker_profiles.note_currency(market.account.login, market.account.currency)
        rows = [(name, p.get("broker", ""), p.get("MT5_LOGIN", ""), p.get("MT5_SERVER", ""),
                 p.get("currency", "—"), "● ACTIVE" if name == active else "") for name, p in data.items()]
        names = list(data)
        w.table(c, (x0 + 8, y0 + 8, left - 16, y1 - 56),
                (("PROFILE", .24), ("BROKER", .16), ("ACCOUNT", .16), ("SERVER", .22), ("CURRENCY", .1),
                 ("", .12)), rows, tag, self.select_profile,
                selected=names.index(self.pr_selected) if self.pr_selected in names else -1)
        if not rows:
            w.empty(c, (x0, y0, left - 8, y1), "Start by saving the current account as a profile", tag)
        self._wrap(x0 + 14, y1 - 48, left - x0 - 36, "One account is active at a time. Switching needs the engine "
                   "stopped and the app reopened. The account is checked again before live trading starts.", 9.5,
                   t.MUTED, tags=tag)

    def _pr_strategies(self, tag):
        c = self.canvas
        x0, y0, x1, y1 = self._pr_box
        left = x1 - 320
        c.panel((x0, y0, left - 8, y1), t.CYAN, 12, 45, tags=tag)
        c.panel((left, y0, x1, y1), t.VIOLET, 12, 55, tags=tag)
        c.text(left + 12, y0 + 10, "STRATEGY PROFILE", 10, t.VIOLET, True, tags=tag)
        data = self.strategy_profiles.all()
        names, current = list(data), self.controller.store.values()
        rows = [(name, str(len(profiles.differences(values, current)) or "Same as current")) for name, values
                in data.items()]
        split = y0 + max(120, (y1 - y0) * (.45 if self.pr_compare else 1.0))
        w.table(c, (x0 + 8, y0 + 8, left - 16, split - 8), (("SAVED PROFILE", .6), ("SETTINGS THAT DIFFER", .4)),
                rows, tag, self.select_profile,
                selected=names.index(self.pr_selected) if self.pr_selected in names else -1)
        if not rows:
            w.empty(c, (x0, y0, left - 8, y1), "No saved profiles yet", tag)
        if self.pr_compare:
            w.table(c, (x0 + 8, split, left - 16, y1 - 8),
                    (("SETTING", .5), (self.pr_selected.upper()[:18], .25), ("CURRENT", .25)), self.pr_compare, tag)

    def _pr_preferences(self, tag):
        c = self.canvas
        x0, y0, x1, y1 = self._pr_box
        c.panel(self._pr_box, t.CYAN, 12, 45, tags=tag)
        note = "" if self.tray.available and not self.tray.error else self.tray.error
        c.text(x0 + 14, y0 + 10, "DESKTOP NOTIFICATIONS AND SYSTEM TRAY", 10.5, t.CYAN, True, tags=tag)
        if note:
            c.text(x1 - 14, y0 + 11, w.fit(note, x1 - x0 - 360, 10), 10, t.AMBER, anchor="ne", tags=tag)

        def toggle(key, on, x, y, label):
            button = self.pr_toggles[key]
            button.text, button.accent = "On" if on else "Off", t.GREEN if on else t.DIM
            button.draw((x, y, x + 46, y + 24))
            c.text(x + 56, y + 12, label, 10.5, t.TEXT, anchor="w", tags=tag)

        p = self.preferences
        toggle("notifications", p.get("notifications"), x0 + 14, y0 + 36, "Desktop notifications")
        toggle("tray", p.get("tray"), x0 + 300, y0 + 36, "Minimise to the system tray")
        toggle("updates_at_start", p.get("updates_at_start"), x0 + 600, y0 + 36, "Check for updates at start")
        c.text(x0 + 14, y0 + 94, "Show", 10.5, t.MUTED, anchor="w", tags=tag)
        c.text(x0 + 60, y0 + 94, "which severity:", 10.5, t.MUTED, anchor="w", tags=tag)
        muted = set(p.get("muted", []))
        width = (x1 - x0 - 28) / 3
        for i, (category, (label, _)) in enumerate(nt.CATEGORIES.items()):
            toggle(f"cat:{category}", category not in muted, x0 + 14 + (i % 3) * width, y0 + 124 + (i // 3) * 32,
                   label)
        self._wrap(x0 + 14, y0 + 124 + 4 * 32 + 8, x1 - x0 - 28,
                   "Closing the window exits the application and stops the engine; minimising does not. Exiting "
                   "never closes positions. High-impact event alerts are chosen on Market Intelligence.", 10,
                   t.MUTED, tags=tag)

    def _pr_backup(self, tag):
        c = self.canvas
        x0, y0, x1, y1 = self._pr_box
        mid = x0 + (x1 - x0) / 2
        c.panel((x0, y0, mid - 4, y1), t.CYAN, 12, 45, tags=tag)
        c.panel((mid + 4, y0, x1, y1), t.VIOLET, 12, 55, tags=tag)
        c.text(x0 + 12, y0 + 10, "BACKUP AND RESTORE", 10.5, t.CYAN, True, tags=tag)
        c.text(mid + 16, y0 + 10, "APPLICATION UPDATES", 10.5, t.VIOLET, True, tags=tag)
        include = self.pr_include_state.get()
        self.pr_state_button.text = "On" if include else "Off"
        self.pr_state_button.accent = t.AMBER if include else t.DIM
        self.pr_state_button.draw((x0 + 12, y0 + 76, x0 + 58, y0 + 100))
        c.text(x0 + 68, y0 + 88, "Include trade state when restoring", 10.5, t.TEXT, anchor="w", tags=tag)
        y = y0 + 112
        y += self._wrap(x0 + 12, y, mid - x0 - 30, "Backups hold settings, profiles, the journal and trade state. "
                        "They never hold passwords, API keys, phone numbers or your Telegram session.", 9.5, t.MUTED,
                        tags=tag) + 10
        folder = self.controller.store.data_dir / "backups"
        for path in sorted(folder.glob("copier-backup-*.zip"), reverse=True)[:12]:
            if y > y1 - 20:
                break
            c.text(x0 + 12, y, f"{path.name}   {path.stat().st_size / 1024:,.0f} KB", 9.5, t.TEXT, mono=True,
                   tags=tag)
            y += 17
        release = self._release
        w.pairs(c, (mid + 16, y0 + 76, x1 - 12, y0 + 130),
                [("Installed version", __version__), ("Latest release", release.version or "—" if release else
                                                      "Not checked")], tag, 26)
        y = y0 + 138
        if release:
            y += self._wrap(mid + 16, y, x1 - mid - 32, release.message, 10.5, t.TEXT, tags=tag) + 8
            self._wrap(mid + 16, y, x1 - mid - 32, release.notes[:900], 9.5, t.MUTED, tags=tag)
        c.text(mid + 16, y1 - 16, "Nothing is downloaded or installed automatically.", 9.5, t.DIM, anchor="w",
               tags=tag)
