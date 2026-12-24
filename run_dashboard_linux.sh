#!/usr/bin/env bash
# Replit/Linux preview only: opens the dashboard in Simulation mode (no Telegram, no MT5).
# Windows users run `python dashboard_app.py` instead.
set -e
cd "$(dirname "$0")"
tk_path=$(ls -d /nix/store/*python3.12-tkinter-*/lib/python3.12/site-packages 2>/dev/null | head -1)
export PYTHONPATH="${tk_path}${PYTHONPATH:+:$PYTHONPATH}"
exec python3 dashboard_app.py --simulate
