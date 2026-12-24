# Running the tests on Replit (Linux)
- MetaTrader5 is Windows-only. Tests need a fake MetaTrader5 module copied into site-packages for the run, then removed: replay tests start subprocesses that do not see a PYTHONPATH stub and fail misleadingly.
- UI tests need the nix tkinter on PYTHONPATH and an Xvfb display started in the same shell command.
- A real messagebox blocks UI tests forever; patch it when a test triggers an error event.
- Five tests already failed before the dashboard work (config drift guard, .bat line endings, two shipped-default lists, one v33 stop-distance case). Compare against these.
