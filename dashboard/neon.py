"""Neon drawing kit on one Tk canvas. Coordinates are logical pixels; `k` applies Windows scaling.

Glass, glow and shadow are pre-rendered with Pillow and cached, because Tk has no real blur.
"""

from __future__ import annotations

import math
import os
import tkinter as tk
from functools import lru_cache
from typing import Callable, Optional

import customtkinter as ctk
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageTk

from dashboard import theme as t

_FONT_DIR = os.path.join(os.path.dirname(ctk.__file__), "assets", "fonts", "Roboto")


def rgb(color: str, alpha: int = 255) -> tuple:
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5)) + (alpha,)


def mix(a: str, b: str, amount: float) -> str:
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * amount) for x, y in zip(rgb(a)[:3], rgb(b)[:3]))


def _layer(size, draw: Callable, blur: float = 0) -> Image.Image:
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    draw(ImageDraw.Draw(image))
    return image.filter(ImageFilter.GaussianBlur(blur)) if blur else image


def _ramp(w: int, h: int, *stops: str, alpha: int = 255, horizontal: bool = False) -> Image.Image:
    """Smooth gradient through evenly spaced colour stops."""
    strip = Image.new("RGBA", (len(stops), 1) if horizontal else (1, len(stops)))
    for i, color in enumerate(stops):
        strip.putpixel((i, 0) if horizontal else (0, i), rgb(color, alpha))
    n = len(stops)
    box = (0.5, 0, n - 0.5, 1) if horizontal else (0, 0.5, 1, n - 0.5)
    return strip.resize((max(1, w), max(1, h)), Image.BILINEAR, box=box)


def _mask(w: int, h: int, r: int) -> Image.Image:
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), r, fill=255)
    return mask


def _clip(image: Image.Image, mask: Image.Image) -> Image.Image:
    image.putalpha(ImageChops.multiply(image.getchannel("A"), mask))
    return image


@lru_cache(maxsize=200)
def panel_image(w: int, h: int, accent: str, radius: int, glow: int, top: str, bottom: str, k: float):
    """Raised glass slab: soft shadow, thickness, metal bevel, reflection and lit corners."""
    pad = int(16 * k)
    size = (w + 2 * pad, h + 2 * pad)
    box = (pad, pad, pad + w - 1, pad + h - 1)
    r = int(radius * k)
    depth = max(3, int(5 * k))

    def shifted(dy, shrink=0):
        return (box[0] + shrink, box[1] + dy, box[2] - shrink, box[3] + dy)

    out = _layer(size, lambda d: d.rounded_rectangle(shifted(depth + 5 * k, 3), r, fill=(0, 0, 0, 200)), 7 * k)
    if glow:
        out.alpha_composite(_layer(size, lambda d: d.rounded_rectangle(
            box, r, outline=rgb(accent, glow), width=max(2, int(4 * k))), 7 * k))
    # The slab's visible thickness.
    out.alpha_composite(_layer(size, lambda d: d.rounded_rectangle(
        shifted(depth), r, fill=rgb(mix("#02030A", accent, .16)), outline=rgb(mix("#02030A", accent, .42)),
        width=max(1, int(k)))))

    face = _ramp(w, h, mix(top, "#FFFFFF", .05), top, bottom, mix(bottom, accent, .09))
    # Accent light pooling under the top edge, and a diagonal reflection.
    face.alpha_composite(_layer((w, h), lambda d: d.ellipse(
        (w * .08, -h * .45, w * .72, h * .34), fill=rgb(accent, 30)), max(4, min(w, h) * .09)))
    lean = h * .55
    face.alpha_composite(_layer((w, h), lambda d: d.polygon(
        [(w * .50, 0), (w * .64, 0), (w * .64 - lean, h), (w * .50 - lean, h)], fill=(190, 220, 255, 11)), k))
    face.alpha_composite(_layer((w, h), lambda d: d.polygon(
        [(w * .67, 0), (w * .70, 0), (w * .70 - lean, h), (w * .67 - lean, h)], fill=(190, 220, 255, 9)), k))
    # Inner shadow: darkness hugging the lower and right edges, inside the bevel.
    face.alpha_composite(_layer((w, h), lambda d: d.rounded_rectangle(
        (-8 * k, -14 * k, w - 1, h - 1), r, outline=(0, 0, 0, 150), width=max(2, int(5 * k))), 4 * k))
    out.paste(face, (pad, pad), _mask(w, h, r))

    # Metal rim, lit from the upper left.
    rim_w = max(2, int(2 * k))
    ring = _mask(w, h, r)
    ImageDraw.Draw(ring).rounded_rectangle((rim_w, rim_w, w - 1 - rim_w, h - 1 - rim_w), max(1, r - rim_w), fill=0)
    metal = _ramp(w, h, mix("#AFC4F5", accent, .45), mix("#33406A", accent, .35), "#1A2140",
                  mix("#2A3358", accent, .55))
    out.paste(metal, (pad, pad), ring)
    inset = rim_w + max(1, int(2 * k))
    out.alpha_composite(_layer(size, lambda d: d.rounded_rectangle(
        (box[0] + inset, box[1] + inset, box[2] - inset, box[3] - inset), max(1, r - inset),
        outline=rgb(accent, 34), width=max(1, int(k)))))

    # Lit top edge and bright corner brackets.
    arm = min(22 * k, w / 4, h / 3)
    line = max(2, int(2 * k))

    def lights(d):
        d.line((box[0] + r, box[1], box[0] + w * .46, box[1]), fill=rgb(mix(accent, "#FFFFFF", .35)), width=line)
        for x, y, sx, sy, start in ((box[0], box[1], 1, 1, 180), (box[2], box[1], -1, 1, 270),
                                    (box[0], box[3], 1, -1, 90), (box[2], box[3], -1, -1, 0)):
            arc = (min(x, x + 2 * r * sx), min(y, y + 2 * r * sy), max(x, x + 2 * r * sx), max(y, y + 2 * r * sy))
            d.arc(arc, start, start + 90, fill=rgb(accent), width=line)
            d.line((x + r * sx, y, x + (r + arm) * sx, y), fill=rgb(accent), width=line)
            d.line((x, y + r * sy, x, y + (r + arm * .6) * sy), fill=rgb(accent), width=line)

    if glow:
        out.alpha_composite(_layer(size, lights, 3 * k))
    out.alpha_composite(_layer(size, lights))
    return out, pad


@lru_cache(maxsize=256)
def well_image(w: int, h: int, accent: str, radius: int, k: float):
    """Recessed compartment: shadow under the top lip, light catching the bottom one."""
    r = min(int(radius * k), h // 2, w // 2)
    face = _ramp(w, h, "#02040C", "#070C1D", mix("#0B1228", accent, .07))
    face.alpha_composite(_layer((w, h), lambda d: d.rounded_rectangle(
        (-4 * k, 0, w + 4 * k, h + 9 * k), r, outline=(0, 0, 0, 220), width=max(2, int(3 * k))), 2 * k))
    face.alpha_composite(_layer((w, h), lambda d: d.line(
        (r, h - 1, w - r, h - 1), fill=rgb(mix("#8FA6DD", accent, .4), 150), width=max(1, int(k)))))
    face.alpha_composite(_layer((w, h), lambda d: d.rounded_rectangle(
        (0, 0, w - 1, h - 1), r, outline=rgb(accent, 45), width=max(1, int(k)))))
    return _clip(face, _mask(w, h, r))


@lru_cache(maxsize=256)
def key_image(w: int, h: int, accent: str, radius: int, lit: bool, solid: bool, k: float):
    """A raised keycap with a lip underneath."""
    pad = int(9 * k)
    size = (w + 2 * pad, h + 2 * pad)
    r = min(int(radius * k), h // 2)
    lip = max(2, int(3 * k))
    box = (pad, pad, pad + w - 1, pad + h - 1)
    under = (box[0], box[1] + lip, box[2], box[3] + lip)
    out = _layer(size, lambda d: d.rounded_rectangle(
        (under[0] + 1, under[1] + 2 * k, under[2] - 1, under[3] + 2 * k), r, fill=(0, 0, 0, 190)), 3 * k)
    if lit or solid:
        out.alpha_composite(_layer(size, lambda d: d.rounded_rectangle(
            box, r, outline=rgb(accent, 190 if lit else 110), width=max(2, int(3 * k))), 4 * k))
    out.alpha_composite(_layer(size, lambda d: d.rounded_rectangle(under, r, fill=rgb(mix("#02030A", accent, .3)))))
    if solid:
        face = _ramp(w, h, mix(accent, "#FFFFFF", .35), accent, mix(accent, t.BG, .28))
    else:
        amount = .34 if lit else .14
        face = _ramp(w, h, mix("#26345F", accent, amount + .08), mix("#141D3A", accent, amount),
                     mix("#0A1024", accent, amount * .6))
    face.alpha_composite(_layer((w, h), lambda d: d.rounded_rectangle(
        (3 * k, 2 * k, w - 3 * k, h * .46), r, fill=(255, 255, 255, 34 if solid else 13))))
    out.paste(face, (pad, pad), _mask(w, h, r))
    out.alpha_composite(_layer(size, lambda d: d.rounded_rectangle(
        box, r, outline=rgb(mix(accent, "#FFFFFF", .25 if lit else 0), 235 if lit else 140),
        width=max(1, int(1.4 * k)))))
    out.alpha_composite(_layer(size, lambda d: d.line(
        (box[0] + r, box[1] + 1, box[2] - r, box[1] + 1), fill=(225, 240, 255, 110), width=max(1, int(k)))))
    return out, pad


@lru_cache(maxsize=16)
def switch_image(w: int, h: int, accent: str, lit: bool, k: float):
    """Engine control: a metal housing with an illuminated round push switch."""
    body, pad = key_image(w, h, accent, 14, lit, False, k)
    out = body.copy()
    cx, cy, r = pad + h * .5, pad + h / 2, h * .34
    s = 4
    big = (int(2.8 * r) * s, int(2.8 * r) * s)
    c = big[0] / 2

    def ring(d, radius, **kw):
        d.ellipse((c - radius * s, c - radius * s, c + radius * s, c + radius * s), **kw)

    knob = _layer(big, lambda d: ring(d, r * 1.1, outline=rgb(accent, 230), width=int(3 * k * s)), 4 * k * s)
    knob.alpha_composite(_layer(big, lambda d: ring(d, r * 1.08, fill=rgb("#03050C"), outline=rgb("#8FA0CC"),
                                                    width=max(1, int(1.6 * k * s)))))
    knob.alpha_composite(_layer(big, lambda d: ring(d, r * .86, outline=rgb(accent), width=int(2.6 * k * s))))
    knob.alpha_composite(_layer(big, lambda d: ring(d, r * .66, fill=rgb(mix("#0A0F20", accent, .28)))))

    def symbol(d):
        half = r * .36 * s
        d.arc((c - half, c - half, c + half, c + half), -55, 235, fill=rgb(mix(accent, "#FFFFFF", .5)),
              width=int(2.2 * k * s))
        d.line((c, c - half * 1.25, c, c - half * .2), fill=rgb(mix(accent, "#FFFFFF", .5)), width=int(2.2 * k * s))

    knob.alpha_composite(_layer(big, symbol))
    knob = knob.resize((big[0] // s, big[1] // s), Image.LANCZOS)
    out.alpha_composite(knob, (int(cx - knob.width / 2), int(cy - knob.height / 2)))
    return out, pad


@lru_cache(maxsize=128)
def gauge_image(radius: int, percent: Optional[int], color: str, k: float):
    """Instrument dial: metal bezel, tick ring, 36 lit segments and a domed centre."""
    s = 3
    size = int((radius + 9) * 2 * k)
    big, c, unit = size * s, size * s / 2, k * s
    canvas = (big, big)

    def circle(r):
        return (c - r * unit, c - r * unit, c + r * unit, c + r * unit)

    out = _layer(canvas, lambda d: d.ellipse(
        (circle(radius)[0], circle(radius)[1] + 5 * unit, circle(radius)[2], circle(radius)[3] + 5 * unit),
        fill=(0, 0, 0, 190)), 4 * unit)
    bezel = _ramp(big, big, "#9DB0E0", "#2A3561", "#0B1024", "#54639A")
    mask = Image.new("L", canvas, 0)
    ImageDraw.Draw(mask).ellipse(circle(radius), fill=255)
    out.paste(bezel, (0, 0), mask)
    out.alpha_composite(_layer(canvas, lambda d: d.ellipse(circle(radius - 3), fill=rgb("#040716"))))
    segments, lit = 36, round(36 * (percent or 0) / 100)

    def arcs(d, only_lit=False):
        for i in range(segments):
            start = -90 + i * 360 / segments
            if i < lit:
                d.arc(circle(radius - 5), start, start + 7, fill=rgb(mix(t.CYAN, color, i / segments)),
                      width=int(6 * unit))
            elif not only_lit:
                d.arc(circle(radius - 5), start, start + 7, fill=rgb("#1B2649"), width=int(6 * unit))

    if lit:
        out.alpha_composite(_layer(canvas, lambda d: arcs(d, True), 3.5 * unit))
    out.alpha_composite(_layer(canvas, arcs))

    def ticks(d):
        for i in range(60):
            a = math.radians(i * 6)
            r0, r1 = radius - 15, radius - (13 if i % 5 else 12)
            d.line((c + math.cos(a) * r0 * unit, c + math.sin(a) * r0 * unit, c + math.cos(a) * r1 * unit,
                    c + math.sin(a) * r1 * unit), fill=rgb("#5C6FA8", 190), width=max(1, int(unit * .7)))

    out.alpha_composite(_layer(canvas, ticks))
    inner = radius - 17
    dome = _ramp(big, big, "#202C57", "#0C1330", "#050819")
    mask = Image.new("L", canvas, 0)
    ImageDraw.Draw(mask).ellipse(circle(inner), fill=255)
    out.paste(dome, (0, 0), mask)
    out.alpha_composite(_layer(canvas, lambda d: d.ellipse(circle(inner), outline=rgb(color, 120),
                                                            width=max(1, int(unit)))))
    out.alpha_composite(_layer(canvas, lambda d: d.arc(circle(inner - 2), 200, 320, fill=(255, 255, 255, 90),
                                                        width=max(1, int(1.5 * unit))), unit * .6))
    return out.resize((size, size), Image.LANCZOS)


def area_chart_image(w: int, h: int, values, color: str, k: float):
    """Gradient-filled glowing line with a lit endpoint. Returns (image, margin)."""
    s = 2
    pad = int(8 * k)
    size = ((w + 2 * pad) * s, (h + 2 * pad) * s)
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    points = [((pad + w * i / (len(values) - 1)) * s, (pad + h - h * (v - lo) / span) * s)
              for i, v in enumerate(values)]
    floor = (pad + h + 4 * k) * s
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).polygon([*points, (points[-1][0], floor), (points[0][0], floor)], fill=255)
    fill = Image.new("RGBA", size, rgb(color, 0))
    ramp = Image.new("L", (1, 2))
    ramp.putpixel((0, 0), 150)
    ramp.putpixel((0, 1), 6)
    shade = Image.new("L", size, 0)
    shade.paste(ramp.resize((size[0], int(floor) - pad * s), Image.BILINEAR), (0, pad * s))
    fill.putalpha(ImageChops.multiply(mask, shade))
    out = fill
    out.alpha_composite(_layer(size, lambda d: d.line(points, fill=rgb(color, 230), width=int(4 * k * s),
                                                      joint="curve"), 3 * k * s))
    out.alpha_composite(_layer(size, lambda d: d.line(points, fill=rgb(mix(color, "#FFFFFF", .15)),
                                                      width=max(2, int(1.7 * k * s)), joint="curve")))
    x, y = points[-1]

    def end(radius):
        return lambda d: d.ellipse((x - radius, y - radius, x + radius, y + radius), fill=rgb(color))

    out.alpha_composite(_layer(size, end(6 * k * s), 3 * k * s))
    out.alpha_composite(_layer(size, end(2.8 * k * s)))
    out.alpha_composite(_layer(size, lambda d: d.ellipse((x - k * s, y - k * s, x + k * s, y + k * s),
                                                         fill=(255, 255, 255, 255))))
    return out.resize((w + 2 * pad, h + 2 * pad), Image.LANCZOS), pad


@lru_cache(maxsize=4)
def brand_image(k: float):
    """Logo, title and subtitle as one picture, so fonts and scaling cannot clip or separate them."""
    s = 2
    u = k * s
    medium = os.path.join(_FONT_DIR, "Roboto-Medium.ttf")
    title, sub = ImageFont.truetype(medium, int(18 * u)), ImageFont.truetype(medium, int(9 * u))
    first, last = title.getlength("TELEGRAM"), title.getlength("MT5")
    x0, arrow = 62 * u, 30 * u
    spaced = "C O P I E R   T E R M I N A L"
    width = int(max(x0 + first + arrow + last, x0 + sub.getlength(spaced)) + 12 * u)
    size = (width, int(58 * u))

    def hexagon(r):
        return [(31 * u + r * u * math.cos(math.radians(60 * i)), 29 * u + r * u * math.sin(math.radians(60 * i)))
                for i in range(6)]

    out = _layer(size, lambda d: d.polygon(hexagon(21), fill=rgb(t.CYAN, 150)), 6 * u)
    out.alpha_composite(_layer(size, lambda d: d.polygon(hexagon(19), fill=rgb("#8FA6DD"))))
    out.alpha_composite(_layer(size, lambda d: d.polygon(hexagon(17), fill=rgb("#08102A"), outline=rgb(t.CYAN))))
    path = [(22 * u, 35 * u), (28 * u, 26 * u), (33 * u, 31 * u), (41 * u, 21 * u)]
    out.alpha_composite(_layer(size, lambda d: d.line(path, fill=rgb(t.GREEN), width=int(5 * u)), 2 * u))
    out.alpha_composite(_layer(size, lambda d: d.line(path, fill=rgb(t.GREEN), width=int(2.4 * u), joint="curve")))

    def words(d, color):
        d.text((x0, 9 * u), "TELEGRAM", font=title, fill=color)
        d.text((x0 + first + arrow, 9 * u), "MT5", font=title, fill=color)
        a, b, mid = x0 + first + 7 * u, x0 + first + arrow - 7 * u, 19.5 * u
        d.line((a, mid, b, mid), fill=color, width=int(2 * u))
        d.line((b - 5 * u, mid - 5 * u, b, mid, b - 5 * u, mid + 5 * u), fill=color, width=int(2 * u))

    out.alpha_composite(_layer(size, lambda d: words(d, rgb(t.CYAN, 220)), 4 * u))
    out.alpha_composite(_layer(size, lambda d: words(d, rgb("#FFFFFF"))))
    out.alpha_composite(_layer(size, lambda d: d.text((x0, 35 * u), spaced, font=sub, fill=rgb(t.CYAN))))
    return out.resize((width // s, size[1] // s), Image.LANCZOS)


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
    stencil = Image.new("L", canvas, 0)
    ImageDraw.Draw(stencil).text((pad - left, pad), text, font=font, fill=255)
    face = Image.new("RGBA", canvas, rgb(color))
    face.paste(_ramp(canvas[0], ascent, mix(color, "#FFFFFF", .7), color, mix(color, glow, .45)), (0, pad))
    face.putalpha(stencil)
    drop = Image.new("RGBA", canvas, (0, 0, 0, 0))
    drop.paste((0, 0, 0, 210), (0, max(1, int(2 * k))), stencil)
    halo.alpha_composite(drop)
    halo.alpha_composite(face)
    return halo, pad


@lru_cache(maxsize=6)
def backdrop(w: int, h: int):
    """Midnight-to-obsidian room with cyan and violet light, a faint grid and brushed metal."""
    image = _ramp(w, h, "#0B1230", "#070B18", "#03040A")
    small = (max(1, w // 8), max(1, h // 8))
    glows = Image.new("RGBA", small, (0, 0, 0, 0))
    for fx, fy, fr, color, alpha in ((.14, 0, .42, t.CYAN, 62), (.96, .12, .48, t.VIOLET, 92),
                                     (.55, 1.05, .55, t.MAGENTA, 40), (.5, .42, .7, "#2147B8", 55),
                                     (.02, .9, .3, t.CYAN, 36)):
        r, x, y = fr * small[0] / 2, fx * small[0], fy * small[1]
        glows.alpha_composite(_layer(small, lambda d: d.ellipse((x - r, y - r, x + r, y + r),
                                                                 fill=rgb(color, alpha)), small[0] / 13))
    image.alpha_composite(glows.resize((w, h), Image.BILINEAR))

    def grid(d):
        horizon = h * .56
        for x in range(0, w, 44):
            d.line((x, 0, x, horizon), fill=(120, 160, 255, 13))
        for y in range(0, int(horizon), 44):
            d.line((0, y, w, y), fill=(120, 160, 255, 13))
        for i in range(-14, 15):  # floor in perspective
            d.line((w / 2 + i * 34, horizon, w / 2 + i * 190, h), fill=(0, 229, 255, 22))
        step, y = 9.0, horizon
        while y < h:
            d.line((0, y, w, y), fill=(0, 229, 255, 20))
            step *= 1.32
            y += step

    image.alpha_composite(_layer((w, h), grid))
    grain = Image.effect_noise((max(1, w // 3), h), 26).resize((w, h), Image.BILINEAR)
    brushed = Image.new("RGBA", (w, h), (170, 195, 255, 0))
    brushed.putalpha(grain.point(lambda v: max(0, v - 128) // 9))
    image.alpha_composite(brushed)
    return image


@lru_cache(maxsize=8)
def bar_image(w: int, h: int, vertical: bool):
    """Brushed glass strip for the header and sidebar."""
    out = _ramp(w, h, "#1B2650", "#101833", "#090E22", horizontal=vertical)
    grain = Image.effect_noise((w, max(1, h // 2)) if not vertical else (max(1, w // 2), h), 30).resize((w, h))
    brushed = Image.new("RGBA", (w, h), (190, 210, 255, 0))
    brushed.putalpha(grain.point(lambda v: max(0, v - 128) // 7))
    out.alpha_composite(brushed)
    return out


class Surface(tk.Canvas):
    def __init__(self, master, k: float):
        super().__init__(master, bg=t.BG, highlightthickness=0, bd=0)
        self.k = k
        self._photos: dict = {}
        self._live: dict = {}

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

    def well(self, box, accent=t.CYAN, radius=8, tags=()):
        x0, y0, x1, y1 = (round(v * self.k) for v in box)
        args = (max(2, x1 - x0), max(2, y1 - y0), accent, radius, self.k)
        return self.create_image(x0, y0, image=self.photo(("well", *args), well_image(*args)), anchor="nw",
                                 tags=tags)

    def key(self, box, accent=t.CYAN, radius=10, lit=False, solid=False, tags=()):
        x0, y0, x1, y1 = (round(v * self.k) for v in box)
        args = (max(4, x1 - x0), max(4, y1 - y0), accent, radius, lit, solid, self.k)
        image, pad = key_image(*args)
        return self.create_image(x0 - pad, y0 - pad, image=self.photo(("key", *args), image), anchor="nw",
                                 tags=tags)

    def chart(self, box, values, color, slot, tags=()):
        """Data charts change constantly, so one picture is kept per slot instead of cached."""
        x0, y0, x1, y1 = (round(v * self.k) for v in box)
        image, pad = area_chart_image(max(4, x1 - x0), max(4, y1 - y0), values, color, self.k)
        self._live[slot] = ImageTk.PhotoImage(image, master=self)
        return self.create_image(x0 - pad, y0 - pad, image=self._live[slot], anchor="nw", tags=tags)

    def picture(self, x, y, key, image, anchor="nw", tags=()):
        return self.create_image(x * self.k, y * self.k, image=self.photo(key, image), anchor=anchor, tags=tags)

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
        elif kind == 5:
            box(0, 1, 16, 15)
            line((3, 5), (6, 8), (3, 11))
            line((8, 11), (13, 11))
        elif kind == 6:  # plug
            line((5, 0), (5, 5))
            line((11, 0), (11, 5))
            line((2, 5), (14, 5), (14, 9), (11, 12), (5, 12), (2, 9), (2, 5))
            line((8, 12), (8, 16))
        elif kind == 7:  # bars
            line((0, 0), (0, 16), (16, 16))
            for a, top in ((4, 10), (8, 5), (12, 8)):
                line((a, 16), (a, top))
        elif kind == 8:  # target
            circle(8, 8, 7)
            circle(8, 8, 2)
            line((8, 0), (8, 4))
            line((8, 12), (8, 16))
        elif kind == 9:  # flask
            line((5, 0), (11, 0))
            line((6, 0), (6, 6), (1, 15), (15, 15), (10, 6), (10, 0))
        elif kind == 10:  # globe
            circle(8, 8, 8)
            line((0, 8), (16, 8))
            line((8, 0), (4, 8), (8, 16), (12, 8), (8, 0))
        else:  # profile
            circle(8, 5, 4)
            line((1, 16), (3, 11), (13, 11), (15, 16))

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
            s.key(self.box, t.CYAN if active else "#2D3B6B", radius, lit=active or lit, tags=(self.tag,))
            if active:
                s.round_rect((x0 + 3, y0 + 7, x0 + 7, y1 - 7), 2, t.CYAN, tags=(self.tag,))
            color = t.CYAN if active or lit else mix(t.MUTED, t.CYAN, .35)
            s.icon(x0 + 16, (y0 + y1) / 2 - 8, self.icon, color, (self.tag,))
            s.text(x0 + 42, (y0 + y1) / 2, self.text, self.size, t.TEXT if active or lit else mix(t.MUTED, t.TEXT, .3),
                   active, anchor="w", tags=(self.tag,))
            return
        if self.subtitle:
            px0, py0, px1, py1 = (round(v * s.k) for v in self.box)
            args = (px1 - px0, py1 - py0, accent, True, s.k)
            image, pad = switch_image(*args)
            s.create_image(px0 - pad, py0 - pad, image=s.photo(("switch", *args), image), anchor="nw",
                           tags=(self.tag,))
            if lit:
                s.round_rect((x0 - 2, y0 - 2, x1 + 2, y1 + 2), 16, outline=accent, width=1.5, tags=(self.tag,))
            left, cy = x0 + (y1 - y0) + 2, (y0 + y1) / 2
            title = self.text.replace("ENGINE ", "") if self.text.startswith("ENGINE ") else self.text
            if self.text.startswith("ENGINE "):
                s.text(left, cy - 17, "ENGINE", 8.5, t.MUTED, True, anchor="w", tags=(self.tag,))
            s.text(left, cy - 2, title, 12.5 if len(title) < 11 else 9.5, accent, True, anchor="w",
                   tags=(self.tag,))
            s.text(left, cy + 15, self.subtitle, 8.5, t.MUTED, anchor="w", tags=(self.tag,))
        else:
            s.key(self.box, accent, radius, lit=lit, solid=self.solid and not disabled, tags=(self.tag,))
            color = t.DIM if disabled else t.BG if self.solid else t.TEXT
            if self.decorate:
                self.decorate()
                return
            s.text((x0 + x1) / 2, (y0 + y1) / 2, self.text, self.size, color, True, anchor="center",
                   tags=(self.tag,))
