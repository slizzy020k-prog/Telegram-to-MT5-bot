# PyInstaller build for the dashboard. One-folder by default; ONEFILE=1 for a single .exe.
# No .env, session, state or ledger file is ever bundled.
import os
import sys

from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []
for package in ("customtkinter", "MetaTrader5", "numpy", "tzdata") + (("pystray",) if os.name == "nt" else ()):
    d, b, h = collect_all(package)
    datas += d
    binaries += b
    hiddenimports += h
# The engine is imported only when Start is pressed, so name it explicitly.
hiddenimports += ["tcfx_channel", "mt5_link", "instruments", "price_report", "engine_telemetry", "policy_settings", "dashboard.strategy", "main", "sqlite3", "PIL.ImageTk", "PIL._tkinter_finder", "telethon", "dotenv"]

# Icon and Windows version details, generated here so they always match dashboard.__version__.
sys.path.insert(0, SPECPATH)
from dashboard import __version__
from dashboard.tray import app_image

generated = os.path.join(SPECPATH, "build", "meta")
os.makedirs(generated, exist_ok=True)
ICON = os.path.join(generated, "copier.ico")
app_image(256).save(ICON, sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])
numbers = tuple(int(n) for n in (__version__ + ".0.0.0").split(".")[:4])
VERSION = os.path.join(generated, "version.txt")
strings = {"ProductName": "Telegram to MT5 Copier", "FileDescription": "Telegram to MT5 Copier dashboard",
           "ProductVersion": __version__, "FileVersion": __version__, "OriginalFilename": "TelegramMT5Copier.exe"}
with open(VERSION, "w", encoding="utf-8") as handle:
    handle.write(
        f"VSVersionInfo(ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}), kids=[StringFileInfo("
        "[StringTable('040904B0', ["
        + ", ".join(f"StringStruct('{k}', '{v}')" for k, v in strings.items())
        + "])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])])")
META = {"icon": ICON, "version": VERSION} if os.name == "nt" else {}

a = Analysis(["dashboard_app.py"], pathex=["."], datas=datas, binaries=binaries,
             hiddenimports=hiddenimports, excludes=["pytest"])
pyz = PYZ(a.pure)
NAME = "TelegramMT5Copier"
if os.environ.get("ONEFILE") == "1":
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, name=NAME, console=False, upx=False, **META)
else:
    exe = EXE(pyz, a.scripts, exclude_binaries=True, name=NAME, console=False, upx=False, **META)
    coll = COLLECT(exe, a.binaries, a.datas, name=NAME, upx=False)
