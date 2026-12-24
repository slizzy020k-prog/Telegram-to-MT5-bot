"""Small canvas building blocks shared by the analytics, intelligence and tool screens."""

from __future__ import annotations

from typing import Callable, List, Optional, Sequence, Tuple

from dashboard import theme as t
from dashboard.neon import Surface, mix


def money(value: Optional[float], signed: bool = True) -> str:
    return "—" if value is None else f"{value:{'+' if signed else ''},.2f}"


def tone(value: Optional[float]) -> str:
    return t.TEXT if not value else t.GREEN if value > 0 else t.RED


def fit(text: str, width: float, size: float = 10) -> str:
    room = max(2, int(width / (size * .55)))
    return text if len(text) <= room else text[: room - 1] + "…"


def card(c: Surface, box, label: str, value: str, color: str = t.TEXT, accent: str = t.CYAN, tag="", note: str = ""):
    x0, y0, x1, y1 = box
    c.panel(box, accent, 10, 45, tags=tag)
    c.text(x0 + 10, y0 + 7, fit(label.upper(), x1 - x0 - 14, 8.5), 8.5, t.MUTED, True, tags=tag)
    size = 17 if len(value) * 10.5 < x1 - x0 - 18 else 12.5
    c.glow_text(x0 + 10, y0 + 19, fit(value, x1 - x0 - 16, size), size, color, accent, tags=tag)
    if note:
        c.text(x0 + 10, y1 - 14, fit(note, x1 - x0 - 16, 8.5), 8.5, t.DIM, tags=tag)


def frame(c: Surface, box, title: str, accent: str = t.CYAN, tag="", note: str = ""):
    """A glass panel with a title; returns the plot area inside it."""
    x0, y0, x1, y1 = box
    c.panel(box, accent, 12, 55, tags=tag)
    c.text(x0 + 12, y0 + 8, title, 10, accent, True, tags=tag)
    if note:
        c.text(x1 - 12, y0 + 9, fit(note, (x1 - x0) * .5, 8.5), 8.5, t.DIM, anchor="ne", tags=tag)
    c.well((x0 + 8, y0 + 27, x1 - 8, y1 - 8), accent, 8, tags=tag)
    return x0 + 14, y0 + 33, x1 - 14, y1 - 14


def empty(c: Surface, box, text: str = "No data for this selection", tag=""):
    c.text((box[0] + box[2]) / 2, (box[1] + box[3]) / 2, fit(text, box[2] - box[0], 10.5), 10.5, t.MUTED,
           anchor="center", tags=tag)


def line_chart(c: Surface, box, title: str, values: Sequence[float], color: str, slot: str, tag="",
               note: str = "", first: str = "", last: str = ""):
    x0, y0, x1, y1 = frame(c, box, title, color, tag, note)
    if len(values) < 2:
        empty(c, (x0, y0, x1, y1), "Not enough data yet" if values else "No data for this selection", tag)
        return
    low, high = min(values), max(values)
    c.chart((x0 + 2, y0 + 12, x1 - 6, y1 - 12), values, color, slot, tags=tag)
    c.text(x0, y0 - 2, f"{high:,.2f}", 9, t.MUTED, mono=True, tags=tag)
    c.text(x0, y1 - 9, f"{low:,.2f}", 9, t.MUTED, mono=True, tags=tag)
    c.text(x1, y0 - 2, f"now {values[-1]:,.2f}", 9, color, True, anchor="ne", tags=tag)
    if first or last:
        c.text((x0 + x1) / 2, y1 - 9, f"{first}  →  {last}", 8.5, t.DIM, anchor="n", tags=tag)


def bar_chart(c: Surface, box, title: str, items: Sequence[Tuple[str, float]], tag="", note: str = "",
              color: Optional[str] = None, limit: int = 30):
    """Vertical bars about a zero line; green above, red below unless one colour is given."""
    x0, y0, x1, y1 = frame(c, box, title, color or t.CYAN, tag, note)
    items = list(items)[-limit:]
    if not items:
        empty(c, (x0, y0, x1, y1), tag=tag)
        return
    top = max(0.0, max(v for _, v in items))
    bottom = min(0.0, min(v for _, v in items))
    span = (top - bottom) or 1.0
    plot_top, plot_bottom = y0 + 12, y1 - 14
    y_of = lambda v: plot_bottom - (v - bottom) / span * (plot_bottom - plot_top)
    zero = y_of(0)
    c.seg([(x0, zero), (x1, zero)], t.BORDER, tags=tag)
    width = (x1 - x0) / len(items)
    every = max(1, int(46 / width) + 1)
    for i, (label, value) in enumerate(items):
        x = x0 + i * width
        tint = color or (t.GREEN if value >= 0 else t.RED)
        y = y_of(value)
        if abs(y - zero) >= .5:
            left, right = x + width * .18, x + width * .82
            c.round_rect((left, min(y, zero), right, max(y, zero)), 2, mix(t.PANEL_BOTTOM, tint, .75), tint,
                         tags=tag)
        if i % every == 0:
            c.text(x + width / 2, y1 - 5, label, 8, t.DIM, anchor="center", tags=tag)
        if len(items) <= 12 and value:
            c.text(x + width / 2, min(y, zero) - 2, f"{value:g}", 8.5, t.TEXT, anchor="s", tags=tag)


def rank_chart(c: Surface, box, title: str, items: Sequence[Tuple[str, float, int]], tag="", note: str = ""):
    """Horizontal bars: (name, net, trades)."""
    x0, y0, x1, y1 = frame(c, box, title, t.VIOLET, tag, note)
    if not items:
        empty(c, (x0, y0, x1, y1), tag=tag)
        return
    rows = items[: max(1, int((y1 - y0) // 22))]
    bound = max(abs(v) for _, v, _ in rows) or 1.0
    name_w = min(120, (x1 - x0) * .36)
    for i, (name, value, count) in enumerate(rows):
        y = y0 + 4 + i * 22
        c.text(x0, y + 7, fit(name, name_w, 9.5), 9.5, t.TEXT, anchor="w", tags=tag)
        room = x1 - x0 - name_w - 100
        width = max(2.0, room * abs(value) / bound)
        tint = t.GREEN if value >= 0 else t.RED
        c.round_rect((x0 + name_w, y + 1, x0 + name_w + width, y + 13), 3, mix(t.PANEL_BOTTOM, tint, .75), tint,
                     tags=tag)
        c.text(x1, y + 7, f"{value:+,.2f}  ({count})", 9.5, tint, True, anchor="e", tags=tag)


def table(c: Surface, box, columns: Sequence[Tuple[str, float]], rows: Sequence[Sequence], tag: str,
          on_row: Optional[Callable[[int], None]] = None, on_header: Optional[Callable[[int], None]] = None,
          selected: int = -1, row_height: float = 22, colors: Optional[Sequence[Sequence[Optional[str]]]] = None):
    """Draw as many rows as fit; returns that number. `columns` are (title, share of the width)."""
    x0, y0, x1, y1 = box
    width = x1 - x0
    c.key((x0, y0, x1, y0 + 20), "#1F4E8C", 6, tags=tag)
    x = x0 + 8
    for i, (name, share) in enumerate(columns):
        item = (tag, f"{tag}h{i}")
        c.text(x, y0 + 10, fit(name, share * width, 9), 9, t.CYAN, True, anchor="w", tags=item)
        if on_header:
            c.tag_bind(f"{tag}h{i}", "<ButtonRelease-1>", lambda _e, i=i: on_header(i))
        x += share * width
    fits = max(0, int((y1 - y0 - 24) // row_height))
    for n, row in enumerate(rows[:fits]):
        y = y0 + 24 + n * row_height
        name = f"{tag}r{n}"
        base = "#24376E" if n == selected else "#101A36" if n % 2 == 0 else "#0A1126"
        c.round_rect((x0, y, x1, y + row_height - 2), 5, base, tags=(tag, name))
        x = x0 + 8
        for i, (value, (_, share)) in enumerate(zip(row, columns)):
            color = (colors[n][i] if colors else None) or t.TEXT
            c.text(x, y + row_height / 2 - 1, fit(str(value), share * width - 4, 9.5), 9.5, color, anchor="w",
                   tags=(tag, name))
            x += share * width
        if on_row:
            c.tag_bind(name, "<ButtonRelease-1>", lambda _e, n=n: on_row(n))
    return fits


def segments(c: Surface, box, fraction: Optional[float], color: str, tag="", count: int = 20):
    """A segmented progress bar; unlit when the value is unavailable."""
    x0, y0, x1, y1 = box
    width = (x1 - x0) / count
    lit = 0 if fraction is None else round(max(0.0, min(1.0, fraction)) * count)
    for i in range(count):
        c.round_rect((x0 + i * width, y0, x0 + (i + 1) * width - 2, y1), 1.5,
                     color if i < lit else "#1B2649", tags=tag)


def pairs(c: Surface, box, rows: Sequence[Tuple], tag="", row_height: float = 21) -> float:
    """Label/value wells; a row is (label, value) or (label, value, colour). Returns the bottom used."""
    x0, y0, x1, y1 = box
    y = y0
    for row in rows:
        if y + row_height - 3 > y1:
            break
        label, value = row[0], str(row[1])
        c.well((x0, y, x1, y + row_height - 3), t.VIOLET, 6, tags=tag)
        c.text(x0 + 8, y + (row_height - 3) / 2, label, 9, t.MUTED, anchor="w", tags=tag)
        c.text(x1 - 8, y + (row_height - 3) / 2, fit(value, x1 - x0 - len(label) * 5.2 - 26, 9.5), 9.5,
               row[2] if len(row) > 2 else t.TEXT, True, anchor="e", tags=tag)
        y += row_height
    return y
