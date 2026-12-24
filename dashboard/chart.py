"""Read-only price chart drawn on the neon canvas.

Two layers: history (grid and closed bars) is rebuilt only when the view changes; the forming
bar, price line and position levels are redrawn as ticks arrive.
"""

from __future__ import annotations

import bisect
import math
import time
from typing import List, Optional, Sequence, Tuple

from dashboard import market as md, theme as t
from dashboard.neon import Surface, mix

AXIS = 96
MIN_BARS, MAX_BARS = 20, 250


def price_text(value: Optional[float], digits: int) -> str:
    return "—" if value is None else f"{value:,.{digits}f}"


OVERLAYS = ("Entries", "Original SL", "Current SL", "Breakeven", "Targets", "MFE peak", "ATR stop",
            "Stop history", "Open/close markers")
DEFAULT_OVERLAYS = frozenset({"Entries", "Current SL", "Breakeven", "Targets"})


def overlay_levels(positions: Sequence[md.Position], shown=DEFAULT_OVERLAYS) -> List[Tuple[float, str, str]]:
    """(price, colour, label) for each distinct level. Missing levels are simply absent."""
    levels: dict = {}

    def add(price, color, name):
        if price:
            levels[(round(price, 5), color, name)] = None

    for p in positions:
        if "Entries" in shown:
            add(p.entry, t.VIOLET, f"{p.side} {p.layer}".strip())
        if "Original SL" in shown:
            add(p.initial_sl, t.RED, "SL0")
        if "Current SL" in shown:
            add(p.sl, t.AMBER, "SL")
        if "Breakeven" in shown:
            add(p.breakeven, t.WHITE, "BE")
        if "MFE peak" in shown:
            add(p.peak, t.MAGENTA, "MFE")
        if "ATR stop" in shown:
            add(p.trail_stop, t.BLUE, "ATR")
        if "Targets" in shown:
            add(p.tp, t.GREEN, "TP")
            for target in p.targets:
                if not p.tp or abs(target - p.tp) > 1e-9:
                    add(target, t.GREEN, "TGT")
    return [(price, color, name) for price, color, name in sorted(levels, reverse=True)]


def price_ticks(low: float, high: float, wanted: int = 6) -> List[float]:
    """Round price levels (1, 2, 2.5 or 5 times a power of ten) inside the range."""
    if not high > low:
        return []
    rough = (high - low) / wanted
    power = 10 ** math.floor(math.log10(rough))
    step = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= rough)
    first = math.ceil(low / step)
    return [n * step for n in range(first, int(high / step) + 1)]


class Chart:
    def __init__(self, surface: Surface):
        self.s = surface
        self.box: Optional[tuple] = None
        self.mode = "candles"
        self.bars = 80
        self.shift = 0
        self.auto = True  # price scale follows the visible bars
        self.cursor: Optional[tuple] = None
        self._drag: Optional[tuple] = None
        self._snap: Optional[md.MarketSnapshot] = None
        self._static_key = self._live_key = None
        self._range: Optional[tuple] = None
        self._view: List[md.Candle] = []
        self.overlays = set(DEFAULT_OVERLAYS)
        self.markers: List[tuple] = []  # (server time, price, "open" or "close", buy)
        self.stop_lines: List[List[tuple]] = []  # per position: (server time, stop)
        s = surface
        s.bind("<Motion>", self._motion, add="+")
        s.bind("<ButtonPress-1>", self._press, add="+")
        s.bind("<B1-Motion>", self._pan, add="+")
        s.bind("<ButtonRelease-1>", lambda _e: setattr(self, "_drag", None), add="+")
        s.bind_all("<MouseWheel>", lambda e: self._wheel(e, -1 if e.delta > 0 else 1), add="+")
        s.bind_all("<Button-4>", lambda e: self._wheel(e, -1), add="+")
        s.bind_all("<Button-5>", lambda e: self._wheel(e, 1), add="+")

    # -- interaction ----------------------------------------------------------
    def _inside(self, event) -> Optional[tuple]:
        if not self.box or event.widget is not self.s:
            return None
        x, y = event.x / self.s.k, event.y / self.s.k
        x0, y0, x1, y1 = self.box
        return (x, y) if x0 <= x <= x1 and y0 <= y <= y1 else None

    def zoom(self, direction: int) -> None:
        """-1 zooms in (fewer bars), +1 zooms out."""
        self.bars = max(MIN_BARS, min(MAX_BARS, int(round(self.bars * (1.2 if direction > 0 else 1 / 1.2)))))
        self.redraw()

    def pan(self, bars: int) -> None:
        total = len(self._snap.candles) if self._snap else 0
        self.shift = max(0, min(max(0, total - self.bars), self.shift + bars))
        self.redraw()

    def latest(self) -> None:
        self.shift = 0
        self.redraw()

    def reset_view(self) -> None:
        self.shift, self._range = 0, None
        self._static_key = self._live_key = None

    def reset(self) -> None:
        """Latest bars, default zoom and automatic price scale."""
        self.bars, self.auto = 80, True
        self.reset_view()
        self.redraw()

    def toggle_auto(self) -> None:
        self.auto = not self.auto
        self.redraw()

    def scale(self, direction: int) -> None:
        """Stretch or squeeze the price scale by hand (wheel over the price axis)."""
        if not self._range:
            return
        lo, hi = self._range
        middle, half = (lo + hi) / 2, (hi - lo) / 2 * (1.15 if direction > 0 else 1 / 1.15)
        self._range, self.auto = (middle - half, middle + half), False
        self.redraw()

    def _wheel(self, event, direction: int) -> None:
        inside = self._inside(event)
        if inside and inside[0] > self.box[2] - AXIS:
            self.scale(direction)
        elif inside:
            self.zoom(direction)

    def _press(self, event) -> None:
        if self._inside(event):
            self._drag = (event.x, self.shift)

    def _pan(self, event) -> None:
        if self._drag and self.box:
            start_x, start_shift = self._drag
            width = (self.box[2] - self.box[0] - AXIS) * self.s.k
            moved = int((event.x - start_x) / max(1.0, width / self.bars))
            if start_shift + moved != self.shift:
                self.pan(start_shift + moved - self.shift)
        self._motion(event)

    def _motion(self, event) -> None:
        self.cursor = self._inside(event)
        self._crosshair()

    # -- drawing -----------------------------------------------------------------
    def hide(self) -> None:
        self.box = None
        self._static_key = self._live_key = None
        for tag in ("chart_static", "chart_live", "chart_cross"):
            self.s.delete(tag)

    def show(self, box: tuple, snap: md.MarketSnapshot) -> None:
        if box != self.box:
            self.box = box
            self._static_key = self._live_key = None
        self._snap = snap
        self.redraw()

    def _y(self, value: float) -> float:
        lo, hi = self._range
        _, y0, _, y1 = self.box
        top, bottom = y0 + 20, y1 - (y1 - y0) * .17
        return bottom - (bottom - top) * (value - lo) / (hi - lo)

    def _x(self, index: int) -> float:
        x0, _, x1, _ = self.box
        return x0 + (index + .5) * (x1 - x0 - AXIS) / self.bars

    def redraw(self) -> None:
        if not self.box or not self._snap:
            return
        snap, s = self._snap, self.s
        quote = snap.quote(snap.chart_key)
        candles = snap.candles
        self.shift = max(0, min(self.shift, max(0, len(candles) - self.bars)))
        end = len(candles) - self.shift
        view = list(candles[max(0, end - self.bars):end])
        self._view = view
        x0, y0, x1, y1 = self.box
        if not view:
            for tag in ("chart_static", "chart_live", "chart_cross"):
                s.delete(tag)
            self._static_key = self._live_key = None
            reason = (md.UNAVAILABLE if quote.status == md.UNAVAILABLE else
                      "Connect MT5 to load candles" if snap.link in (md.DISCONNECTED, md.ERROR) else
                      "Loading candles…")
            s.text((x0 + x1) / 2, (y0 + y1) / 2, reason, 15, t.AMBER, True, anchor="center", tags="chart_static")
            self._static_key = None
            return

        positions = [p for p in (snap.positions or ()) if p.key == snap.chart_key]
        levels = overlay_levels(positions, self.overlays)
        low, high = min(c.low for c in view), max(c.high for c in view)
        span = (high - low) or max(abs(high) * .001, .01)
        for price, _, _ in levels:  # keep nearby levels on screen; far ones pin to the edge
            if low - span < price < high + span:
                low, high = min(low, price), max(high, price)
        span = (high - low) or span
        current = self._range
        if current is None or (self.auto and (low < current[0] or high > current[1]
                                              or (current[1] - current[0]) > span * 1.6)):
            self._range = (low - span * .08, high + span * .08)

        closed = view[:-1]
        static_key = (snap.chart_key, snap.timeframe, self.box, self.bars, self._range, self.mode,
                      len(view), closed[0] if closed else None, closed[-1] if closed else None, snap.simulated)
        max_volume = max(c.volume for c in view) or 1
        if static_key != self._static_key:
            self._static_key, self._live_key = static_key, None
            s.delete("chart_static")
            lo, hi = self._range
            for value in price_ticks(lo, hi):
                y = self._y(value)
                if not y0 + 14 <= y <= y1 - (y1 - y0) * .16:
                    continue
                s.seg([(x0, y), (x1 - AXIS, y)], t.GRID, tags="chart_static")
                s.text(x1 - AXIS + 8, y, price_text(value, quote.digits), 10.5, t.MUTED, mono=True, anchor="w",
                       tags="chart_static")
            s.seg([(x1 - AXIS, y0 + 14), (x1 - AXIS, y1 - 14)], t.BORDER, tags="chart_static")
            stamp = "%d %b" if snap.timeframe == "D1" else "%H:%M"
            step = max(1, len(view) // 6)
            for i in range(step // 2, len(view), step):
                s.seg([(self._x(i), y0 + 16), (self._x(i), y1 - 15)], t.GRID, tags="chart_static")
                # MT5 bar times are broker server time, so they are shown without conversion.
                s.text(self._x(i), y1 - 1, time.strftime(stamp, time.gmtime(view[i].time)), 10.5, t.MUTED,
                       anchor="s", tags="chart_static")
            s.text(x0 + 2, y1 - (y1 - y0) * .15, "TICK VOLUME", 8.5, t.MUTED, True, tags="chart_static")
            for i, bar in enumerate(closed):
                self._bar(i, bar, max_volume, "chart_static")
            if self.mode == "line" and len(closed) > 1:
                s.neon_line([(self._x(i), self._y(c.close)) for i, c in enumerate(closed)], t.CYAN,
                            tags="chart_static")

        live_key = (view[-1], quote.bid, quote.status, tuple(levels), self.shift, tuple(sorted(self.overlays)),
                    tuple(self.markers), tuple(map(tuple, self.stop_lines)))
        if live_key != self._live_key:
            self._live_key = live_key
            s.delete("chart_live")
            last = len(view) - 1
            self._bar(last, view[-1], max_volume, "chart_live")
            if self.mode == "line" and last:
                s.neon_line([(self._x(last - 1), self._y(view[-2].close)), (self._x(last), self._y(view[-1].close))],
                            t.CYAN, tags="chart_live")
            fresh = quote.status == md.LIVE_TICK
            tags = list(levels)
            if quote.bid is not None:
                label = price_text(quote.bid, quote.digits) if fresh else "STALE " + price_text(quote.bid, quote.digits)
                tags.append((quote.bid, t.CYAN if fresh else t.DIM, label))
            self._levels(tags, x0, x1, quote.digits)
            self._history_overlays()
            for p in positions if "Entries" in self.overlays else ():
                y = self._y(p.entry)
                if y0 + 22 <= y <= y1 - (y1 - y0) * .17:
                    s.badge((x0 + 2, y - 8, x0 + 60, y + 8), f"{p.profit:+.2f}",
                            t.GREEN if p.profit >= 0 else t.RED, 9, tags="chart_live")
            if not fresh:
                s.text((x0 + x1 - AXIS) / 2, y0 + 12, f"{quote.status} — not a live price", 12, t.AMBER, True,
                       anchor="center", tags="chart_live")
        self._crosshair()

    def _index_at(self, stamp: float) -> Optional[int]:
        """Index of the visible bar containing this time, or None when it is off screen."""
        times = [bar.time for bar in self._view]
        if not times or stamp < times[0]:
            return None
        i = bisect.bisect_right(times, stamp) - 1
        width = times[-1] - times[-2] if len(times) > 1 else 60
        return None if i == len(times) - 1 and stamp >= times[-1] + width else i

    def _history_overlays(self) -> None:
        s = self.s
        _, y0, _, y1 = self.box
        top, bottom = y0 + 20, y1 - (y1 - y0) * .17
        inside = lambda price: top <= self._y(price) <= bottom
        if "Stop history" in self.overlays:
            for moves in self.stop_lines:
                points: List[tuple] = []
                for stamp, price in moves:
                    index = self._index_at(stamp)
                    if index is None or not inside(price):
                        continue
                    if points:
                        points.append((self._x(index), points[-1][1]))  # steps, not slopes
                    points.append((self._x(index), self._y(price)))
                if points:
                    points.append((self._x(len(self._view) - 1), points[-1][1]))
                    s.seg(points, t.AMBER, 1.6, tags="chart_live")
        if "Open/close markers" in self.overlays:
            for stamp, price, kind, buy in self.markers:
                index = self._index_at(stamp)
                if index is None or not inside(price):
                    continue
                x, y = self._x(index), self._y(price)
                if kind == "open":
                    s.text(x, y, "▲" if buy else "▼", 12, t.GREEN if buy else t.MAGENTA, True, anchor="center",
                           tags="chart_live")
                else:
                    s.text(x, y, "✕", 12, t.WHITE, True, anchor="center", tags="chart_live")

    def _bar(self, index: int, bar: md.Candle, max_volume: float, tag: str) -> None:
        s, x = self.s, self._x(index)
        color = t.GREEN if bar.close >= bar.open else t.RED
        half = max(1.0, (self._x(1) - self._x(0)) * .34)
        _, y0, _, y1 = self.box
        base = y1 - 15
        height = (y1 - y0) * .11 * bar.volume / max_volume
        s.round_rect((x - half, base - height, x + half, base), 1, mix(t.PANEL_BOTTOM, color, .45), tags=tag)
        if self.mode == "line":
            return
        s.seg([(x, self._y(bar.high)), (x, self._y(bar.low))], color, 1, tags=tag)
        top, bottom = self._y(max(bar.open, bar.close)), self._y(min(bar.open, bar.close))
        s.create_rectangle((x - half) * s.k, top * s.k, (x + half) * s.k, max(bottom, top + 1) * s.k, fill=color,
                           outline=mix(t.PANEL_BOTTOM, color, .45), width=max(1, s.k), tags=tag)

    def _levels(self, levels, x0: float, x1: float, digits: int) -> None:
        s = self.s
        _, y0, _, y1 = self.box
        floor = y1 - (y1 - y0) * .17
        placed: List[float] = []
        for price, color, label in sorted(levels, key=lambda item: -item[0]):
            y = min(max(self._y(price), y0 + 10), floor)
            off = abs(y - self._y(price)) > .5
            if not off:
                s.seg([(x0, y), (x1 - AXIS, y)], color, 1.2, None if color in (t.CYAN, t.DIM) else (6, 4),
                      tags="chart_live")
            tag_y = max(y, placed[-1] + 15) if placed else y
            placed.append(tag_y)
            s.round_rect((x1 - AXIS + 3, tag_y - 7, x1, tag_y + 7), 4, color, tags="chart_live")
            text = label if color in (t.CYAN, t.DIM) else f"{label} {price:.{digits}f}"
            if off:
                text = f"↕ {text}"
            s.text(x1 - AXIS / 2 + 1, tag_y, text, 8.5, t.BG, True, anchor="center", tags="chart_live")

    def _crosshair(self) -> None:
        s = self.s
        s.delete("chart_cross")
        if not self.box or not self._view or not self._snap:
            return
        x0, y0, x1, y1 = self.box
        quote = self._snap.quote(self._snap.chart_key)
        bar = self._view[-1]
        if self.cursor:
            x, y = self.cursor
            index = int((x - x0) / ((x1 - x0 - AXIS) / self.bars))
            if 0 <= index < len(self._view):
                bar = self._view[index]
                cx = self._x(index)
                s.seg([(cx, y0 + 14), (cx, y1 - 14)], t.TEXT, 1, (4, 3), tags="chart_cross")
                s.seg([(x0, y), (x1 - AXIS, y)], t.TEXT, 1, (4, 3), tags="chart_cross")
                s.dot(cx, self._y(bar.close), t.CYAN, 2.5, tags=("chart_cross",))
                lo, hi = self._range
                top, bottom = y0 + 20, y1 - (y1 - y0) * .17
                value = lo + (bottom - y) / (bottom - top) * (hi - lo)
                if top <= y <= bottom:
                    s.badge((x1 - AXIS + 3, y - 8, x1, y + 8), price_text(value, quote.digits), t.TEXT, 8.5,
                            tags="chart_cross")
                stamp = "%d %b %Y" if self._snap.timeframe == "D1" else "%d %b %H:%M"
                s.badge((cx - 44, y1 - 15, cx + 44, y1), time.strftime(stamp, time.gmtime(bar.time)), t.VIOLET, 9,
                        True, tags="chart_cross")
        d = quote.digits
        change = "" if not bar.open else f"  {100 * (bar.close - bar.open) / bar.open:+.2f}%"
        x = x0 + 2
        for label, value, color in (("O", price_text(bar.open, d), t.TEXT), ("H", price_text(bar.high, d), t.GREEN),
                                    ("L", price_text(bar.low, d), t.RED),
                                    ("C", price_text(bar.close, d) + change,
                                     t.GREEN if bar.close >= bar.open else t.RED),
                                    ("Vol", f"{bar.volume:g}", t.TEXT)):
            s.text(x, y0, label, 10.5, t.MUTED, True, tags="chart_cross")
            x += 12 + 4 * (len(label) - 1)
            s.text(x, y0, value, 10.5, color, mono=True, tags="chart_cross")
            x += len(value) * 6.2 + 10
        if quote.updated and x < x1 - AXIS - 80:
            age = max(0, int(time.time() - quote.updated))
            fresh = quote.status == md.LIVE_TICK
            s.text(x1 - AXIS - 4, y0, f"tick {age}s ago", 10, t.GREEN if fresh and age < 10 else t.AMBER, True,
                   anchor="ne", tags="chart_cross")
