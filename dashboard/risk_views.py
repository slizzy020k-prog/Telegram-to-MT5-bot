"""Read-only Risk Settings views of what the engine reports: lot cap, open positions, active policy.

Everything shown comes from `engine_telemetry.json`, written by the running engine. Nothing is
recalculated here, and nothing here can change a setting or an order.
"""

from __future__ import annotations

import json
import time

from dashboard import theme as t
from engine_telemetry import FILE_NAME, STALE_AFTER
from policy_settings import POLICY, same


def read(app) -> dict:
    try:
        data = json.loads((app.controller.store.data_dir / FILE_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def paint(app) -> None:
    data = read(app)
    fresh = time.time() - float(data.get("at") or 0) < STALE_AFTER
    draw = {"Lot cap": _lot_cap, "Positions": _positions, "Policy": _policy}[app.risk_view]
    key = (app.risk_view, data.get("at"), fresh, app.controller.store.env_path.exists())
    app._region("overview", key, lambda tag: draw(app, tag, data, fresh))


def _money(value) -> str:
    return "Unknown" if value is None else f"{float(value):,.2f}"


def _lots(value) -> str:
    return "Unknown" if value is None else f"{float(value):.2f} lots"


def _source(data, fresh) -> tuple:
    if not data:
        return "Nothing received from the engine yet. Start it to see live values.", t.AMBER
    when = time.strftime("%d %b %H:%M:%S", time.localtime(float(data.get("at") or 0)))
    mode = " (dry run: simulated account)" if data.get("dry_run") else ""
    if fresh:
        return f"Live from the engine{mode}, updated {when}.", t.GREEN
    return f"The engine is not reporting. These are its last values{mode}, from {when}.", t.AMBER


def _panel(app, tag, box, title, accent):
    app.canvas.panel(box, accent, 12, 70, t.PANEL, t.PANEL, tags=tag)
    app.canvas.text(box[0] + 14, box[1] + 9, title, 10.5, accent, True, tags=tag)


def _status(app, tag, data, fresh):
    x0, y0, x1, y1 = app._risk_area
    text, colour = _source(data, fresh)
    app.canvas.text(x0 + 4, y0 + 4, text, 10, colour, anchor="w", tags=tag)
    return x0, y0 + 16, x1, y1 - 36


def _lot_cap(app, tag, data, fresh):
    x0, y0, x1, y1 = _status(app, tag, data, fresh)
    half = (x1 - x0 - 12) / 2
    left, right = (x0, y0, x0 + half, y1), (x0 + half + 12, y0, x1, y1)
    _panel(app, tag, left, "LOT CAP NOW", t.CYAN)
    _panel(app, tag, right, "LAYERS PERMITTED BY EQUITY", t.GREEN)
    account, cap = data.get("account") or {}, data.get("cap") or {}
    last, rejected, tier = cap.get("last") or {}, cap.get("rejection") or {}, data.get("tier") or {}
    decision = "No order checked yet"
    if last:
        decision = f"{last.get('symbol', '')} {last.get('allowed', 0):.2f} of {last.get('requested', 0):.2f} allowed"
    eq_val = account.get("equity") if account.get("equity") is not None else account.get("balance")
    rows = (
        ("Total equity (lot cap)", _money(eq_val)),
        ("Actual balance", _money(account.get("balance"))),
        ("Broker credit (in equity)", _money(account.get("credit"))),
        ("Account currency", account.get("currency") or "Unknown"),
        ("Equity tier", f"cap {tier['cap']:.2f}, {tier['layers']} layer(s)" if tier else "Unknown"),
        ("Cap switched on", ("Yes" if cap.get("enforced") else "No") if cap else "Unknown"),
        ("Requested volume", _lots(last.get("requested")) if last else "—"),
        ("Maximum permitted", _lots(cap.get("limit"))),
        ("Open exposure", _lots(cap.get("open"))),
        ("Pending exposure", _lots(cap.get("pending"))),
        ("Reserved, not yet sent", _lots(cap.get("reserved"))),
        ("Remaining permitted", _lots(cap.get("remaining"))),
        ("Last decision", decision),
    )
    step = min(24, (y1 - y0 - 100) / len(rows))
    for i, (label, value) in enumerate(rows):
        app._field(left[0] + 10, y0 + 28 + i * step, half - 20, label, str(value), tag=tag, h=step - 3)
    y = y0 + 34 + len(rows) * step
    reasons = [r for r in (last.get("reason"), rejected and
               f"Rejected {rejected.get('symbol')} {rejected.get('volume')} lots: {rejected.get('reason')}") if r]
    app._wrap(left[0] + 12, y, half - 24, " ".join(reasons) or "No order has been reduced or rejected.", 9,
              t.AMBER if reasons else t.MUTED, tags=tag)

    c = app.canvas
    columns = (right[0] + 14, right[0] + half * 0.40, right[0] + half * 0.72)
    for x, heading in zip(columns, ("Equity", "Lot cap", "Layers")):
        c.text(x, y0 + 36, heading, 10, t.MUTED, True, anchor="w", tags=tag)
    bands = data.get("tiers") or []
    for i, band in enumerate(bands):
        row = y0 + 62 + i * 24
        upper = "and above" if i == len(bands) - 1 else f"to {band['to']:,}.99"
        cap_text = f"{band['cap_from']:.2f}" if band["cap_from"] == band["cap_to"] else \
            f"{band['cap_from']:.2f} – {band['cap_to']:.2f}{'+' if i == len(bands) - 1 else ''}"
        here = tier and band["from"] <= int(tier["balance"]) and (i == len(bands) - 1 or
                                                                 int(tier["balance"]) <= band["to"])
        for x, value in zip(columns, (f"{band['from']:,} {upper}", cap_text, str(band["layers"]))):
            c.text(x, row, value, 10.5, t.CYAN if here else t.TEXT, bool(here), anchor="w", tags=tag)
    note = ("Layers one new signal gets with nothing else open or pending, using your current lot settings. "
            "Built-in guide: 50 → 0.01 lots, 100 → 0.02, 200 → 0.04, 500 → 0.09, 1000 → 0.19.")
    if cap and not cap.get("enforced"):
        note = "The cap is switched OFF, so these limits are not being applied. " + note
    app._wrap(right[0] + 14, y0 + 70 + len(bands) * 24, half - 28, note, 9, t.MUTED, tags=tag)


def _positions(app, tag, data, fresh):
    x0, y0, x1, y1 = _status(app, tag, data, fresh)
    _panel(app, tag, (x0, y0, x1, y1), "OPEN POSITIONS UNDER ENGINE MANAGEMENT", t.VIOLET)
    c = app.canvas
    positions = data.get("positions") or []
    if not positions:
        c.text(x0 + 16, y0 + 44, "No managed positions reported.", 11, t.MUTED, anchor="w", tags=tag)
        return
    headings = ("Position", "Profit", "ATR", "ATR", "Trail gap", "Stop", "Trailing")
    xs = [x0 + 14 + f * (x1 - x0 - 28) for f in (0, 0.27, 0.37, 0.47, 0.55, 0.67, 0.80)]
    for x, heading in zip(xs, ("Position", "Profit", "ATR", "ATR pips", "Trail gap", "Stop loss", "ATR trailing")):
        c.text(x, y0 + 32, heading, 9.5, t.MUTED, True, anchor="w", tags=tag)
    room = max(1, int((y1 - y0 - 66) // 36))
    for i, p in enumerate(positions[:room]):
        y = y0 + 50 + i * 36
        number = lambda key, suffix="": "—" if p.get(key) is None else f"{p[key]:g}{suffix}"
        values = (f"#{p.get('ticket')} {p.get('symbol')} {p.get('direction', '')} {p.get('layer', '')}",
                  number("profit_pips", "p"), "—" if p.get("atr") is None else f"{p['atr']:.5g}",
                  number("atr_pips", "p"), number("trail_pips", "p"), number("stop"), p.get("trailing") or "—")
        for x, value in zip(xs, values):
            c.text(x, y, value, 10, t.TEXT, anchor="w", tags=tag)
        changed = "no stop change by this engine run"
        if p.get("modified_at"):
            changed = (f"last stop change {time.strftime('%H:%M:%S', time.localtime(p['modified_at']))} "
                       f"({p.get('modified_by')})")
        detail = f"Breakeven: {p.get('breakeven', '—')}  ·  {changed}"
        if p.get("reason"):
            detail += f"  ·  {p['reason']}"
        c.text(xs[0], y + 16, detail[: int((x1 - x0) / 5.2)], 9, t.AMBER if p.get("reason") else t.MUTED,
               anchor="w", tags=tag)
    if len(positions) > room:
        c.text(x0 + 16, y1 - 12, f"+ {len(positions) - room} more not shown", 9, t.AMBER, anchor="w", tags=tag)


def _policy(app, tag, data, fresh):
    x0, y0, x1, y1 = _status(app, tag, data, fresh)
    _panel(app, tag, (x0, y0, x1, y1), "YOUR TRADING POLICY", t.MAGENTA)
    c, store = app.canvas, app.controller.store
    running = data.get("settings") or {}
    xs = [x0 + 14 + f * (x1 - x0 - 28) for f in (0, 0.45, 0.55, 0.73, 0.87)]
    for x, heading in zip(xs, ("Setting", "Shipped", "You asked for", "Saved in .env",
                               "Engine running" if fresh else "Engine last ran")):
        c.text(x, y0 + 30, heading, 9.5, t.MUTED, True, anchor="w", tags=tag)
    step = min(20, (y1 - y0 - 52) / len(POLICY))
    for i, (key, shipped, wanted) in enumerate(POLICY):
        y = y0 + 48 + i * step
        saved = store.get(key, "")
        actual = running.get(key)
        ok = actual is not None and same(actual, wanted)
        short = lambda v: (v if len(v) <= 17 else v[:16] + "…") or "(empty)"
        values = (key, short(shipped), short(wanted), short(saved) if saved else "not set",
                  "—" if actual is None else short(actual) + (" ✓" if ok else " ✗"))
        for n, (x, value) in enumerate(zip(xs, values)):
            colour = t.TEXT
            if n == 4 and actual is not None:
                colour = t.GREEN if ok else t.RED
            c.text(x, y, value, 9.5, colour, anchor="w", tags=tag)
