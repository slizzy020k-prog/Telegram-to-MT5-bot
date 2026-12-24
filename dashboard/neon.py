"""Neon drawing kit on one Tk canvas. Coordinates are logical pixels; `k` applies Windows scaling.

Glass, glow and shadow are pre-rendered with Pillow and cached, because Tk has no real blur.
"""

from __future__ import annotations

import os
import tkinter as tk
from functools import lru_cache
from typing import Callable, Optional

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageTk

from dashboard import theme as t

_FONT_DIR = os.path.join(os.path.dirname(ctk.__file__), "assets", "fonts", "Roboto")


def rgb(color: str, alpha: int = 255) -> tuple:
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5)) + (alpha,)


def mix(a: str, b: str, amount: float) -> str:
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * amount) for x, y in zip(rgb(a)[:3], rgb(b)[:3]))


@lru_cache(maxsize=160)
def panel_image(w: int, h: int, accent: str, radius: int, glow: int, top: str, bottom: str, k: float):
    """Glass panel with drop shadow, outer glow and lit top edge. Returns (image, margin)."""
    pad = int(12 * k)
    size = (w + 2 * pad, h + 2 * pad)
    box = (pad, pad, pad + w - 1, pad + h - 1)
    r = int(radius * k)

    def layer(draw: Callable, blur: float = 0) -> Image.Image:
        image = Image.new("RGBA", size, (0, 0, 0, 0))
        draw(ImageDraw.Draw(image))
        return image.filter(ImageFilter.GaussianBlur(blur * k)) if blur else image

    out = layer(lambda d: d.rounded_rectangle((box[0] + 2, box[1] + 6 * k, box[2] - 2, box[3] + 5 * k), r,
                                              fill=(0, 0, 0, 160)), 6)
    if glow:
        out = Image.alpha_composite(out, layer(
            lambda d: d.rounded_rectangle(box, r, outline=rgb(accent, glow), width=max(2, int(3 * k))), 5))
    gradient = Image.new("RGBA", (1, 2))
    gradient.putpixel((0, 0), rgb(top))
    gradient.putpixel((0, 1), rgb(bottom))
    body = gradient.resize((w, h), Image.BILINEAR)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), r, fill=255)
    out.paste(body, (pad, pad), mask)
    out = Image.alpha_composite(out, layer(
        lambda d: d.rounded_rectangle(box, r, outline=rgb(accent, 95), width=max(1, int(k)))))
    out = Image.alpha_composite(out, layer(
        lambda d: d.line((box[0] + r, box[1], box[0] + w * .55, box[1]), fill=rgb(accent, 235),
                         width=max(1, int(1.6 * k)))))
    return out, pad


@lru_cache(maxsize=256)
def glow_text_image(text: str, size: int, color: str, glow: str, k: float):
    font = ImageFont.truetype(os.path.join(_FONT_DIR, "Roboto-Medium.ttf"), max(8, int(size * k)))
    pad = int(9 * k)
    left, _, right, _ = font.getbbox(text)
    ascent, descent = font.getmetrics()
    canvas = (right - left + 2 * pad, ascent + descent + 2 * pad)
    halo = Image.new("RGBA", canvas, rgb(glow, 0))
    ImageDraw.Draw(halo).text((pad - left, pad), text, font=font, fill=rgb(glow, 200))
    halo = halo.filter(ImageFilter.GaussianBlur(4 * k))
    face = Image.new("RGBA", canvas, rgb(color, 0))
    ImageDraw.Draw(face).text((pad - left, pad), text, font=font, fill=rgb(color))
    return Image.alpha_composite(halo, face), pad


@lru_cache(maxsize=8)
def backdrop(w: int, h: int):
    """Page background with soft cyan, violet and magenta light. Built small and upscaled."""
    small = (max(1, w // 8), max(1, h // 8))
    image = Image.new("RGBA", small, rgb(t.BG))
    for fx, fy, fr, color, alpha in ((.14, 0, .34, t.CYAN, 38), (.93, .15, .36, t.VIOLET, 60),
                                     (.6, 1.02, .4, t.MAGENTA, 30)):
        spot = Image.new("RGBA", small, (0, 0, 0, 0))
        r, x, y = fr * small[0] / 2, fx * small[0], fy * small[1]
        ImageDraw.Draw(spot).ellipse((x - r, y - r, x + r, y + r), fill=rgb(color, alpha))
        image = Image.alpha_composite(image, spot.filter(ImageFilter.GaussianBlur(small[0] / 14)))
    return image.resize((w, h), Image.BILINEAR)


class Surface(tk.Canvas):
    def __init__(self, master, k: float):
        super().__init__(master, bg=t.BG, highlightthickness=0, bd=0)
        self.k = k
        self._photos: dict = {}

    def photo(self, key, image):
        found = self._photos.get(key)
        if found is None:
            if len(self._photos) > 400:
                self._photos.clear()
            found = self._photos[key] = ImageTk.PhotoImage(image, master=self)
        return found

    def font(self, size: float, bold: bool = False, mono: bool = False):
        return ("Consolas" if mono else "Roboto", -max(8, round(size * self.k)), "bold" if bold else "normal")

    def text(self, x, y, text, size=12, color=t.TEXT, bold=False, mono=False, anchor="nw", tags=()):
        k = self.k
        return self.create_text(x * k, y * k, text=text, fill=color, font=self.font(size, bold, mono),
                                anchor=anchor, tags=tags)

    def glow_text(self, x, y, text, size, color, glow, anchor="nw", tags=()):
        image, pad = glow_text_image(text, int(size), color, glow, self.k)
        key = ("text", text, int(size), color, glow)
        dx = {"w": -pad, "e": pad}.get(anchor[-1], 0)
        dy = {"n": -pad, "s": pad}.get(anchor[0], 0)
        return self.create_image(x * self.k + dx, y * self.k + dy, image=self.photo(key, image), anchor=anchor,
                                 tags=tags)

    def panel(self, box, accent=t.CYAN, radius=12, glow=90, top=t.PANEL_TOP, bottom=t.PANEL_BOTTOM, tags=()):
        x0, y0, x1, y1 = (round(v * self.k) for v in box)
        args = (max(4, x1 - x0), max(4, y1 - y0), accent, radius, glow, top, bottom, self.k)
        image, pad = panel_image(*args)
        return self.create_image(x0 - pad, y0 - pad, image=self.photo(("panel", *args), image), anchor="nw",
                                 tags=tags)

    def round_rect(self, box, radius=8, fill="", outline="", width=1, tags=()):
        x0, y0, x1, y1 = (v * self.k for v in box)
        r = min(radius * self.k, (x1 - x0) / 2, (y1 - y0) / 2)
        points = (x0 + r, y0, x0 + r, y0, x1 - r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y0 + r, x1, y1 - r,
                  x1, y1 - r, x1, y1, x1 - r, y1, x1 - r, y1, x0 + r, y1, x0 + r, y1, x0, y1, x0, y1 - r,
                  x0, y1 - r, x0, y0 + r, x0, y0 + r, x0, y0)
        return self.create_polygon(points, smooth=True, fill=fill, outline=outline, width=width * self.k,
                                   tags=tags)

    def seg(self, points, color, width=1.0, dash=None, tags=()):
        flat = [v * self.k for point in points for v in point]
        extra = {"dash": dash} if dash else {}
        return self.create_line(*flat, fill=color, width=max(1, width * self.k), tags=tags, **extra)

    def neon_line(self, points, color, width=1.6, fill_to=None, tags=()):
        if len(points) < 2:
            return
        if fill_to is not None:
            area = [*points, (points[-1][0], fill_to), (points[0][0], fill_to)]
            self.create_polygon(*[v * self.k for p in area for v in p], fill=mix(t.PANEL_BOTTOM, color, .13),
                                outline="", tags=tags)
        self.seg(points, mix(t.PANEL_BOTTOM, color, .35), width * 3.2, tags=tags)
        self.seg(points, color, width, tags=tags)

    def icon(self, x, y, kind: int, color: str, tags=()):
        """16px line icons for the six pages."""
        def line(*points):
            self.seg([(x + a, y + b) for a, b in points], color, 1.5, tags=tags)

        def box(a, b, c, d):
            line((a, b), (c, b), (c, d), (a, d), (a, b))

        def circle(a, b, r=3):
            k = self.k
            self.create_oval((x + a - r) * k, (y + b - r) * k, (x + a + r) * k, (y + b + r) * k, outline=color,
                             width=1.5 * k, tags=tags)

        if kind == 0:
            for a, b in ((0, 0), (9, 0), (0, 9), (9, 9)):
                box(a, b, a + 6, b + 6)
        elif kind == 1:
            line((0, 13), (4, 7), (8, 10), (15, 1))
            line((0, 16), (15, 16))
        elif kind == 2:
            circle(4, 4)
            circle(12, 4)
            circle(8, 12)
        elif kind == 3:
            line((0, 4), (14, 4), (10, 0))
            line((15, 11), (1, 11), (5, 15))
        elif kind == 4:
            line((8, 0), (15, 3), (14, 11), (8, 16), (2, 11), (1, 3), (8, 0))
        else:
            box(0, 1, 16, 15)
            line((3, 5), (6, 8), (3, 11))
            line((8, 11), (13, 11))

    def dot(self, x, y, color, r=3.5, tags=()):
        k = self.k
        self.create_oval((x - r * 2) * k, (y - r * 2) * k, (x + r * 2) * k, (y + r * 2) * k,
                         fill=mix(t.BG_2, color, .25), outline="", tags=(*tags, "halo"))
        self.create_oval((x - r) * k, (y - r) * k, (x + r) * k, (y + r) * k, fill=color, outline="", tags=tags)

    def badge(self, box, text, color, size=10.5, solid=False, tags=()):
        self.round_rect(box, (box[3] - box[1]) / 2, mix(t.PANEL_BOTTOM, color, .92 if solid else .16),
                        mix(t.PANEL_BOTTOM, color, .7), tags=tags)
        self.text((box[0] + box[2]) / 2, (box[1] + box[3]) / 2, text, size, t.BG if solid else color, True,
                  anchor="center", tags=tags)


class TextHandle:
    """A value shown somewhere on the canvas; keeps the familiar configure/cget pair."""

    def __init__(self, text: str = "", color: str = t.TEXT):
        self.text, self.color = text, color

    def configure(self, text: Optional[str] = None, text_color: Optional[str] = None) -> None:
        self.text = self.text if text is None else text
        self.color = text_color or self.color

    def cget(self, key: str):
        return self.text if key == "text" else self.color

    @property
    def state_key(self):
        return self.text, self.color


class NeonButton:
    """Canvas button with a hover glow. Exists even while its page is not drawn."""

    _serial = 0

    def __init__(self, surface: Surface, text: str, command: Callable[[], None], accent: str = t.CYAN,
                 size: float = 11, solid: bool = False, icon: Optional[int] = None):
        NeonButton._serial += 1
        self.tag = f"button{NeonButton._serial}"
        self.surface, self.text, self.command, self.accent = surface, text, command, accent
        self.size, self.solid, self.state, self.subtitle = size, solid, "normal", ""
        self.icon = icon
        self.decorate: Optional[Callable[[], None]] = None
        self.box = None
        self.hover = False
        surface.tag_bind(self.tag, "<Enter>", lambda _e: self._hover(True))
        surface.tag_bind(self.tag, "<Leave>", lambda _e: self._hover(False))
        surface.tag_bind(self.tag, "<ButtonRelease-1>", lambda _e: self.invoke())

    def invoke(self) -> None:
        if self.state != "disabled":
            self.command()

    def cget(self, key: str):
        if key == "text":
            return f"{self.text}\n{self.subtitle}" if self.subtitle else self.text
        return getattr(self, key)

    def configure(self, **changes) -> None:
        if any(getattr(self, k) != v for k, v in changes.items()):
            for key, value in changes.items():
                setattr(self, key, value)
            self.redraw()

    def draw(self, box) -> None:
        self.box = box
        self.redraw()

    def hide(self) -> None:
        self.box = None
        self.surface.delete(self.tag)

    def _hover(self, on: bool) -> None:
        if on != self.hover:
            self.hover = on
            self.surface.configure(cursor="hand2" if on and self.state != "disabled" else "")
            self.redraw()

    def redraw(self) -> None:
        s = self.surface
        s.delete(self.tag)
        if not self.box:
            return
        x0, y0, x1, y1 = self.box
        disabled = self.state == "disabled"
        accent = t.DIM if disabled else self.accent
        lit = self.hover and not disabled
        radius = min(10, (y1 - y0) / 2)
        if self.icon is not None:
            active = self.accent != t.DIM
            fill = mix(t.BG_2, t.CYAN, .14 if active else .07) if active or lit else t.BG_2
            s.round_rect(self.box, radius, fill, mix(t.BG_2, t.CYAN, .5) if active else "", tags=(self.tag,))
            color = t.CYAN if active else t.MUTED
            s.icon(x0 + 13, (y0 + y1) / 2 - 8, self.icon, color, (self.tag,))
            s.text(x0 + 39, (y0 + y1) / 2, self.text, self.size, t.TEXT if active or lit else t.MUTED, active,
                   anchor="w", tags=(self.tag,))
            return
        if lit:
            s.round_rect((x0 - 2, y0 - 2, x1 + 2, y1 + 2), radius + 2, outline=mix(t.BG, accent, .45), width=2,
                         tags=(self.tag,))
        fill = mix(t.PANEL_BOTTOM, accent, (.95 if lit else .82) if self.solid else (.34 if lit else .14))
        s.round_rect(self.box, radius, fill, mix(t.PANEL_BOTTOM, accent, .9 if lit else .65), tags=(self.tag,))
        if self.decorate:
            self.decorate()
            return
        color = t.DIM if disabled else t.BG if self.solid else t.TEXT
        if self.subtitle:
            cy = (y0 + y1) / 2
            s.dot(x0 + 18, cy - 8, accent, 4, tags=(self.tag,))
            s.text(x0 + 33, cy - 8, self.text, self.size, accent, True, anchor="w", tags=(self.tag,))
            s.text(x0 + 33, cy + 10, self.subtitle, 9.5, t.MUTED, anchor="w", tags=(self.tag,))
        else:
            s.text((x0 + x1) / 2, (y0 + y1) / 2, self.text, self.size, color, True, anchor="center",
                   tags=(self.tag,))
