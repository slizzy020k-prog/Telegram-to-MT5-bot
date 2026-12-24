"""Trade Intelligence screen: positions, protection rules and the recorded timeline. Display only."""

from __future__ import annotations

import time

import customtkinter as ctk

import audit
from dashboard import intelligence as ti, theme as t, widgets as w

TABS = ("Positions", "Protection", "Timeline")
_EVENT_COLORS = {"error": t.RED, "signal_rejected": t.RED, "warning": t.AMBER, "connection": t.AMBER,
                 "position_closed": t.MAGENTA, "take_profit": t.GREEN, "breakeven": t.WHITE, "r_lock": t.VIOLET,
                 "mfe": t.VIOLET, "atr_trail": t.CYAN, "stop_change": t.CYAN}


def _price(value) -> str:
    return "—" if value is None else f"{value:,.2f}"


def _on(flag: bool) -> str:
    return "Enabled" if flag else "Disabled"


class IntelligencePage:
    def _build_intelligence(self):
        self.ti_tab = "Positions"
        self.ti_signal = ctk.StringVar(value="")
        self.ti_layer = ctk.StringVar(value="")
        self.ti_signal_menu = self._menu(["—"], lambda _v: self._ti_reset(), self.ti_signal)
        self.ti_layer_menu = self._menu(["—"], lambda _v: self.paint(), self.ti_layer)
        self.ti_tabs = {name: self._page_button(name, lambda n=name: self.intelligence_tab(n)) for name in TABS}
        self.ti_prev = self._page_button("◀ Earlier", lambda: self._ti_step(1))
        self.ti_next = self._page_button("Later ▶", lambda: self._ti_step(-1))
        self._ti_page = 0
        self._ti_choices: dict = {}

    def intelligence_tab(self, name: str):
        self.ti_tab, self._ti_page = name, 0
        self.layout()

    def _ti_reset(self):
        self._ti_page = 0
        self.paint()

    def _ti_step(self, direction: int):
        self._ti_page = max(0, self._ti_page + direction)
        self.paint()

    def _layout_intelligence(self, x0, y0, x1, y1):
        for i, (name, button) in enumerate(self.ti_tabs.items()):
            button.accent = t.CYAN if name == self.ti_tab else t.DIM
            button.draw((x0 + i * 96, y0, x0 + i * 96 + 90, y0 + 26))
        self._place_page(self.ti_signal_menu, x0 + 300, y0, min(360, x1 - x0 - 300), 26)
        if self.ti_tab == "Protection":
            self.canvas.text(x1 - 110, y0 + 13, "Layer", 9.5, t.MUTED, anchor="e")
            self._place_page(self.ti_layer_menu, x1 - 100, y0, 100, 26)
            self._place_page(self.ti_signal_menu, x0 + 300, y0, min(360, x1 - x0 - 450), 26)
        self._ti_box = (x0, y0 + 34, x1, y1 - 16)
        self._ti_foot = (x0, y1 - 6, x1)

    # -- data ------------------------------------------------------------------
    def _ti_options(self, views):
        """Menu labels for open signals, then recently closed ones (timeline only)."""
        choices = {}
        for v in views:
            label = f"{v.side} {v.symbol}  ·  #{v.signal}  ·  {self.provider_name(v.chat_id)[:22]}"
            choices[label] = ("open", v)
        if self.ti_tab == "Timeline":
            for trade in reversed((self.controller.trades() or [])[-30:]):
                when = time.strftime("%d %b %H:%M", time.localtime(trade.closed))
                choices[f"Closed {when}  ·  {trade.side} {trade.symbol}  ·  #{trade.signal}"] = ("closed", trade)
        return choices

    def _paint_intelligence(self):
        views = self.controller.signal_views()
        self._ti_choices = self._ti_options(views)
        labels = list(self._ti_choices) or ["No open trades"]
        if self._seen.get("ti:signals") != labels:
            self._seen["ti:signals"] = labels
            self.ti_signal_menu.configure(values=labels)
        if self.ti_signal.get() not in labels:
            self.ti_signal.set(labels[0])
        kind, chosen = self._ti_choices.get(self.ti_signal.get(), (None, None))
        layer_names = [x.name for x in chosen.layers] if kind == "open" else []
        if self._seen.get("ti:layers") != layer_names:
            self._seen["ti:layers"] = layer_names
            self.ti_layer_menu.configure(values=layer_names or ["—"])
        if self.ti_layer.get() not in layer_names:
            self.ti_layer.set(next((x.name for x in chosen.layers if x.live), layer_names[0]) if layer_names else "—")
        policies = self.controller.policies(chosen.symbol) if chosen is not None else None
        events = self.controller.audit_events() if chosen is not None else []
        key = (self.ti_tab, self.ti_signal.get(), self.ti_layer.get(), chosen, policies, len(events),
               events[-1]["at"] if events else 0, self._ti_page, self.W, self.H)

        def draw(tag):
            x, y, right = self._ti_foot
            note = ("SIMULATED positions and telemetry — made up for testing" if self.controller.simulation else
                    "Read-only view of the engine's saved state. Estimates are not guaranteed results.")
            self.canvas.text(x, y, w.fit(note, right - x, 9.5), 9.5,
                             t.AMBER if self.controller.simulation else t.MUTED, anchor="w", tags=tag)
            if chosen is None:
                w.frame(self.canvas, self._ti_box, "TRADE INTELLIGENCE", t.CYAN, tag)
                w.empty(self.canvas, self._ti_box, "No open trades. They appear here when the engine opens them.", tag)
            elif self.ti_tab == "Timeline":
                self._ti_timeline(tag, kind, chosen, events)
            elif kind == "open" and self.ti_tab == "Positions":
                self._ti_positions(tag, chosen, policies)
            elif kind == "open":
                self._ti_protection(tag, chosen, policies, events)

        self._region("intelligence", key, draw)

    # -- positions ----------------------------------------------------------------
    def _ti_positions(self, tag, view, policies):
        c = self.canvas
        x0, y0, x1, y1 = self._ti_box
        live = view.open_layers
        original = [ti.price_risk(x, view.side, x.initial_sl) for x in live]
        current = [ti.price_risk(x, view.side, x.sl) for x in live]
        worst = lambda values: "—" if not values or None in values else f"{max(values):,.2f} price"
        same = lambda values: "—" if not values else _price(values[0]) if len(set(values)) == 1 else "Per layer"
        held = "—" if view.created is None else _duration(time.time() - view.created)
        items = (
            ("Instrument", view.symbol, t.TEXT), ("Direction", view.side, t.GREEN if view.side == "BUY" else t.MAGENTA),
            ("Provider", self.provider_name(view.chat_id), t.TEXT), ("Avg entry", _price(view.entry), t.TEXT),
            ("Current price", _price(view.price), t.CYAN), ("Open lots", f"{view.lots:g}", t.TEXT),
            ("Floating P/L", w.money(view.floating), w.tone(view.floating)),
            ("Original risk", worst(original), t.TEXT), ("Current risk", worst(current), t.AMBER),
            ("Current stop", same([x.sl for x in live]), t.AMBER),
            ("Original stop", same([x.initial_sl for x in live]), t.TEXT),
            ("Take profit", same([x.tp for x in live]), t.GREEN), ("Signal age", held, t.TEXT),
            ("State", view.status, t.CYAN))
        width = (x1 - x0 - 6 * 6) / 7
        for i, (label, value, color) in enumerate(items):
            x, y = x0 + (i % 7) * (width + 6), y0 + (i // 7) * 56
            w.card(c, (x, y, x + width, y + 50), label, value, color, t.VIOLET, tag)
        top = y0 + 118
        names = ("L1", "L2", "L3", "L4")
        by_name = {x.name: x for x in view.layers}
        extra = [x for x in view.layers if x.name not in names]
        slots = [by_name.get(n) or (extra.pop(0) if extra else n) for n in names]
        width = (x1 - x0 - 18) / 4
        for i, layer in enumerate(slots):
            box = (x0 + i * (width + 6), top, x0 + i * (width + 6) + width, y1)
            self._ti_layer_card(tag, box, view.side, layer)

    def _ti_layer_card(self, tag, box, side, layer):
        c = self.canvas
        x0, y0, x1, y1 = box
        if isinstance(layer, str):
            c.panel(box, t.DIM, 12, 25, tags=tag)
            c.text(x0 + 12, y0 + 10, layer, 13, t.DIM, True, tags=tag)
            w.empty(c, box, "Not used by this signal", tag)
            return
        accent = t.DIM if not layer.live else t.GREEN if (layer.floating or 0) >= 0 else t.RED
        c.panel(box, accent, 12, 70, tags=tag)
        c.glow_text(x0 + 10, y0 + 7, layer.name, 15, t.TEXT, accent, tags=tag)
        c.text(x1 - 10, y0 + 11, w.fit(f"{layer.status}{' · ' + layer.role if layer.role else ''}",
                                       x1 - x0 - 48, 9), 9, accent, True, anchor="ne", tags=tag)
        stop = ti.price_risk(layer, side, layer.sl)
        protection = ("No stop" if layer.sl is None else "Entry protected (stop)" if stop == 0 else
                      "At risk to stop") if layer.live else "—"
        trailing = f"{layer.trail_zone or 'On'}" if layer.trail_candidate else "Not yet moved"
        rows = [("Entry", _price(layer.entry)), ("Current", _price(layer.price), t.CYAN),
                ("Lot size", f"{layer.lot:g}"), ("Initial SL", _price(layer.initial_sl)),
                ("Current SL", _price(layer.sl), t.AMBER), ("Target", _price(layer.tp), t.GREEN),
                ("Floating P/L", w.money(layer.floating), w.tone(layer.floating)),
                ("Breakeven", "Locked" if layer.be_locked else "Not locked", t.GREEN if layer.be_locked else t.MUTED),
                ("Trailing", trailing), ("Protection", protection, t.GREEN if stop == 0 else t.TEXT),
                ("Ticket", str(layer.ticket or "—"))]
        step = max(17, min(25, (y1 - y0 - 36) / len(rows)))
        w.pairs(c, (x0 + 7, y0 + 30, x1 - 7, y1 - 5), rows, tag, step)

    # -- protection ---------------------------------------------------------------
    def _ti_protection(self, tag, view, policies, events):
        c = self.canvas
        x0, y0, x1, y1 = self._ti_box
        layer = next((x for x in view.layers if x.name == self.ti_layer.get()), None)
        if layer is None or policies is None:
            w.frame(c, self._ti_box, "PROTECTION", t.CYAN, tag)
            w.empty(c, self._ti_box, "Connect MT5 to read the engine's active settings" if layer else
                    "This signal has no layers", tag)
            return
        width = (x1 - x0 - 18) / 4
        boxes = [(x0 + i * (width + 6), y0, x0 + i * (width + 6) + width, y1) for i in range(4)]
        policy = policies.dynamic
        sign = 1 if view.side == "BUY" else -1
        limits = ti.thresholds(layer, view.side, policies)
        moves = ti.excursion(layer, view.side)
        mine = [e for e in events if e.get("ticket") == layer.ticket] if layer.ticket else []
        clock = lambda e: time.strftime("%d %b %H:%M:%S", time.localtime(e["at"]))

        def panel(box, title, accent, rows, progress=None, note=""):
            bx0, by0, bx1, by1 = box
            c.panel(box, accent, 12, 60, tags=tag)
            c.text(bx0 + 10, by0 + 9, title, 10.5, accent, True, tags=tag)
            top = by0 + 30
            if progress is not None:
                label, fraction = progress
                c.text(bx0 + 10, top, label, 9, t.MUTED, tags=tag)
                c.text(bx1 - 10, top, "—" if fraction is None else f"{min(1, max(0, fraction)):.0%}", 9, accent,
                       True, anchor="ne", tags=tag)
                w.segments(c, (bx0 + 10, top + 15, bx1 - 10, top + 25), fraction, accent, tag)
                top += 32
            step = max(16, min(23, (by1 - top - 6) / max(1, len(rows))))
            bottom = w.pairs(c, (bx0 + 7, top, bx1 - 7, by1 - (44 if note else 6)), rows, tag, step)
            if note:
                self._wrap(bx0 + 10, max(bottom + 4, by1 - 42), bx1 - bx0 - 20, note[:120], 8.5, t.MUTED, tags=tag)

        be_enabled = policy.trail_enabled and policy.be_lock_enabled
        locked = next((e for e in mine if e["kind"] == "breakeven"), None)
        progress = (1.0 if layer.be_locked else
                    None if not be_enabled or not limits["be"] or layer.mfe is None else layer.mfe / limits["be"])
        panel(boxes[0], "BREAKEVEN", t.WHITE, [
            ("State", "Locked" if layer.be_locked else
             "Threshold reached, not locked" if progress is not None and progress >= 1 else _on(be_enabled)),
            ("Activates at", "—" if limits["be"] is None else f"+{limits['be']:.2f} price"),
            ("Best so far", "—" if layer.mfe is None else f"+{layer.mfe:.2f}"),
            ("Offset", f"{policy.be_lock_offset_dollars:.2f}"),
            ("BE price", _price(layer.be_sl if layer.be_sl else
                                None if layer.entry is None else layer.entry + sign * policy.be_lock_offset_dollars)),
            ("Activated", clock(locked) if locked else "Not recorded" if layer.be_locked else "—"),
            ("Auto-BE", f"{policy.auto_be_pips:g} pips" if policy.auto_be_enabled else "Disabled"),
        ], ("Progress to activation", progress), locked["reason"] if locked else "")

        accepted = [e for e in mine if e["kind"] == "broker_response"
                    and (e.get("data") or {}).get("retcode") in (10008, 10009)]
        rejected = [e for e in mine if e["kind"] == "broker_response"
                    and (e.get("data") or {}).get("retcode") not in (10008, 10009)]
        bx0, by0, bx1, by1 = boxes[1]
        chart_h = max(90, (by1 - by0) * .26)
        panel((bx0, by0, bx1, by1 - chart_h - 6), "ATR TRAILING", t.CYAN, [
            ("State", _on(policy.trail_enabled)), ("ATR", _price(layer.atr)),
            ("Timeframe / period", f"{policy.trail_timeframe} / {policy.atr_period}"),
            ("Set / used ×", f"{policy.trail_atr_mult:g} / "
                             f"{'—' if layer.trail_multiplier is None else format(layer.trail_multiplier, 'g')}"),
            ("Distance", _price(layer.trail_distance)),
            ("Activates at", "—" if limits["trail"] is None else f"+{limits['trail']:.2f}"),
            ("Engine's last stop", _price(layer.trail_candidate)), ("Broker stop", _price(layer.sl), t.AMBER),
            ("Profile", layer.trail_zone or "—"),
            ("Last change", clock(accepted[-1]) if accepted else "Not recorded"),
            ("Last rejection", rejected[-1]["reason"] if rejected else "None recorded"),
        ])
        history = self.controller.atr_history(layer.ticket)
        stops = [sl for _, sl in ti.stop_history(events).get(layer.ticket, [])] or [s for _, _, s in history if s]
        split = by1 - chart_h / 2
        w.line_chart(c, (bx0, by1 - chart_h, bx1, split - 2), "STOP MOVES", stops, t.AMBER, "ti-sl", tag)
        w.line_chart(c, (bx0, split + 2, bx1, by1), "ATR SEEN", [a for _, a, _ in history if a], t.CYAN,
                     "ti-atr", tag)

        lock = ti.mfe_lock(layer, policies)
        capture = moves["capture"]
        panel(boxes[2], "MFE & PROFIT PROTECTION", t.GREEN, [
            ("Best price", _price(layer.peak)),
            ("Best move", "—" if moves["mfe"] is None else f"+{moves['mfe']:.2f}"),
            ("Current move", "—" if moves["current"] is None else f"{moves['current']:+.2f}"),
            ("Open P/L now", w.money(layer.floating), w.tone(layer.floating)),
            ("Given back", _price(moves["given_back"])),
            ("MFE lock", _on(lock["enabled"])),
            ("Lock stage", f"{layer.locked_fraction:.0%} of best" if layer.locked_fraction else "—"),
            ("Lock target (est.)", _price(layer.locked_profit) if layer.locked_profit else "—"),
            ("Stop protects (est.)", _price(moves["stop_protects"]), t.GREEN),
            ("Next stage", "—" if not lock["next"] else f"+{lock['next'][0]:.2f} → {lock['next'][1]:.0%}"),
        ], ("Profit captured vs best", capture),
            "Protected figures are price estimates. Slippage and gaps can reduce them; nothing is realised until "
            "the position closes.")

        r = ti.r_lock(layer, view.side, policies)
        times = lambda v: "—" if v is None else f"{v:+.2f}R"
        status = ("Disabled" if not r["enabled"] else "Initial risk not recorded" if not r["risk"] else
                  "Waiting for first stage" if r["stage"] is None else
                  "Held by broker stop" if r["held"] else "Not yet on broker stop")
        ahead = None
        if r["enabled"] and r["next"] and r["highest"] is not None:
            ahead = r["highest"] / r["next"]
        panel(boxes[3], "R-LOCK", t.VIOLET, [
            ("State", _on(r["enabled"])), ("Original risk", "—" if not r["risk"] else f"{r['risk']:.2f} price"),
            ("Current", times(r["current"])), ("Highest", times(r["highest"])),
            ("Active stage", "—" if r["stage"] is None else f"{r['stage']:g}R"),
            ("Protected", "—" if r["protected"] is None else f"{r['protected']:+.2f}R"),
            ("Next threshold", "—" if r["next"] is None or not r["enabled"] else f"{r['next']:g}R"),
            ("Status", status),
        ], ("Progress to next stage", ahead),
            f"Active stop source recorded by the engine: {view.stop_source or 'none yet'}.")

    # -- timeline -----------------------------------------------------------------
    def _ti_timeline(self, tag, kind, chosen, events):
        c = self.canvas
        x0, y0, x1, y1 = w.frame(c, self._ti_box, "TRADE DECISION TIMELINE", t.CYAN, tag,
                                 "only what was recorded")
        if kind == "open":
            rows = ti.timeline(events, chosen.signal, chosen.chat_id,
                               [x.ticket for x in chosen.layers if x.ticket], chosen.created)
        else:
            rows = ti.timeline(events, chosen.signal, chosen.chat_id, chosen.tickets, chosen.opened,
                               (chosen.closed, chosen.reason))
        if not rows:
            w.empty(c, (x0, y0, x1, y1), "Nothing recorded for this trade yet", tag)
            return
        fits = max(1, int((y1 - y0 - 34) // 34))
        pages = max(1, -(-len(rows) // fits))
        self._ti_page = min(self._ti_page, pages - 1)
        end = len(rows) - self._ti_page * fits
        shown = rows[max(0, end - fits):end]
        line = x0 + 128
        c.seg([(line, y0 + 10), (line, y0 + 10 + 34 * (len(shown) - 1))], t.BORDER, 2, tags=tag)
        for i, event in enumerate(shown):
            y = y0 + 10 + i * 34
            color = _EVENT_COLORS.get(event.kind, t.CYAN)
            c.text(x0, y, time.strftime("%d %b %H:%M:%S", time.localtime(event.at)), 9.5, t.MUTED, mono=True,
                   anchor="w", tags=tag)
            c.dot(line, y, color, 4.5, tags=(tag,))
            c.text(line + 16, y - 7, event.title, 10.5, color, True, anchor="w", tags=tag)
            c.text(line + 16, y + 8, w.fit(event.detail or "—", x1 - line - 16, 9.5), 9.5, t.TEXT, anchor="w",
                   tags=tag)
        c.text((x0 + x1) / 2, y1 - 8, f"{len(rows)} events  ·  page {pages - self._ti_page} of {pages}", 9.5,
               t.MUTED, anchor="center", tags=tag)
        self.ti_prev.draw((x0, y1 - 18, x0 + 90, y1 + 4))
        self.ti_next.draw((x1 - 90, y1 - 18, x1, y1 + 4))


def _duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {seconds % 3600 // 60}m"
    return f"{seconds // 86400}d {seconds % 86400 // 3600}h"
