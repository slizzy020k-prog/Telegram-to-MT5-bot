"""Desktop dashboard launcher. `python dashboard_app.py [--simulate]`.

Opening the window connects to nothing and never starts trading. `python main.py` is unchanged.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys


def selftest() -> int:
    """Check that everything needed is importable (e.g. packed into the .exe). Connects to nothing."""
    from dashboard.settings_store import resolve_data_dir

    lines, ok = [], True
    for name in (*(("pystray",) if sys.platform == "win32" else ()), "customtkinter", "PIL.ImageTk", "PIL._tkinter_finder", "dotenv", "telethon", "MetaTrader5", "startup_checks", "sqlite3", "tzdata", "xml.etree.ElementTree", "audit", "dashboard.strategy", "main", "dashboard.app"):
        try:
            importlib.import_module(name)
            lines.append(f"OK    {name}")
        except BaseException as exc:
            ok = False
            lines.append(f"FAIL  {name}: {type(exc).__name__}: {exc}")
    data_dir = resolve_data_dir()
    lines.append(f"Data folder: {data_dir}")
    lines.append("SELFTEST PASSED" if ok else "SELFTEST FAILED")
    report = "\n".join(lines)
    (data_dir / "selftest.txt").write_text(report + "\n", encoding="utf-8")
    print(report)
    return 0 if ok else 1


def main() -> None:
    # A --windowed exe has no console streams; the engine prints to them.
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))

    if "--strategy-run" in sys.argv[1:]:  # the Strategy Lab's isolated child process
        from dashboard import strategy

        sys.exit(strategy.main(sys.argv[sys.argv.index("--strategy-run") + 1:]))

    if "--selftest" in sys.argv[1:]:
        sys.exit(selftest())

    from dashboard.app import DashboardApp
    from dashboard.controller import CopierController

    simulate = "--simulate" in sys.argv[1:] or importlib.util.find_spec("MetaTrader5") is None
    DashboardApp(CopierController(simulation=simulate)).mainloop()


if __name__ == "__main__":
    main()
