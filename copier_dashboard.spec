# PyInstaller build for the dashboard. One-folder by default; ONEFILE=1 for a single .exe.
# No .env, session, state or ledger file is ever bundled.
import os

from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []
for package in ("customtkinter", "MetaTrader5", "numpy", "tzdata"):
    d, b, h = collect_all(package)
    datas += d
    binaries += b
    hiddenimports += h
# The engine is imported only when Start is pressed, so name it explicitly.
hiddenimports += ["dashboard.strategy", "main", "sqlite3", "PIL.ImageTk", "PIL._tkinter_finder", "telethon", "dotenv"]

a = Analysis(["dashboard_app.py"], pathex=["."], datas=datas, binaries=binaries,
             hiddenimports=hiddenimports, excludes=["pytest"])
pyz = PYZ(a.pure)
NAME = "TelegramMT5Copier"
if os.environ.get("ONEFILE") == "1":
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, name=NAME, console=False, upx=False)
else:
    exe = EXE(pyz, a.scripts, exclude_binaries=True, name=NAME, console=False, upx=False)
    coll = COLLECT(exe, a.binaries, a.datas, name=NAME, upx=False)
