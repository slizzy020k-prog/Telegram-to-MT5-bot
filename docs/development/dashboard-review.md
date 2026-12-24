# Desktop dashboard: pre-push review (24 December 2026)

Branch `desktop-dashboard`, compared with GitHub `main`. Nothing pushed or merged when written.
No real Telegram account, MT5 terminal or broker account was used. All tests ran on Linux with a
stand-in `MetaTrader5` module kept outside the project.

## 1. Test results (current branch files, 955 tests)

| Run | Passed | Failed |
|---|---|---|
| Original stand-in | 948 | 7 |
| Corrected stand-in (real `DEAL_TYPE_*` / `DEAL_ENTRY_*` values) | 950 | 5 |

The earlier figure of 944 passing is superseded: 4 tests were added during this review.

The same 7 names also fail on an unmodified copy of GitHub `main` with only the `Sequence` import
added (902 passed, 7 failed). Without that import, `import main` fails on Python 3.12 with
`NameError: name 'Sequence' is not defined`.

### The seven failures

1. `tests/test_config_propagation.py::test_dynamic_knob_whitelist_drift_guard`
   `AssertionError: config vs proxy drift: only-config=['DYNAMIC_ATR_TP_LIFT_ALL_LAYERS'] only-proxy=[]`
2. `tests/test_production_edge_cases.py::test_mt5_get_realized_today_pnl_excludes_balance_and_credit_deals`
   `assert -15.2 == -20.0`
3. `tests/test_production_edge_cases.py::test_phase1_bug_regressions_and_bat_launchers`
   `assert b'\r\n' in b'@echo off\ntitle [XAUUSD] Telegram-to-MT5 Copier Pro v3.9.0 (T3 + R-Lock)\ncolor 0E\n...'`
4. `tests/test_shipped_defaults.py::test_policy_default_table_covers_every_dataclass_field`
   `AssertionError: assert {'atr_baselin...dollars', ...} == {'atr_baselin...be_pips', ...}`
   (extra: `be_lock_enabled`, `trail_min_activation_dollars`, `auto_be_offset_pips`)
5. `tests/test_shipped_defaults.py::test_shipped_config_dynamic_knob_set_is_complete`
   `AssertionError: assert {'DYNAMIC_ATR...DOLLARS', ...} == {'DYNAMIC_ATR...ON_MULT', ...}`
   (extra: `DYNAMIC_ATR_BE_LOCK_ENABLED`, `DYNAMIC_ATR_TP_LIFT_ALL_LAYERS`,
   `DYNAMIC_ATR_TRAIL_MIN_ACTIVATION_DOLLARS`, `DYNAMIC_ATR_AUTO_BE_OFFSET_PIPS`)
6. `tests/test_v33_back_to_front_prompts_and_trailing.py::test_1_end_to_end_trade_reading_execution_and_exact_broker_sl_tp_placement`
   `assert False` at line 202: `all(r["sl"] == pytest.approx(3910.0) for r in sent_requests)`
7. `tests/test_v3_concurrency_and_ops.py::test_executor_single_deal_query_and_pnl_cache_ttl`
   `assert 0.0 == 20.0`

### Why

* **2 and 7: my test stand-in.** It gave `DEAL_TYPE_SELL` a made-up value and lacked other deal
  constants. Both pass once corrected.
* **1:** the setting is read directly by `mt5_executor.py` (`_cfg(...)`), not through the list the test
  compares. The setting is used; the guard test is out of step.
* **4 and 5:** newer settings exist in the code but not in the tests' pinned lists.
* **3:** `start_copier.bat` is stored with Unix line endings; the test requires Windows endings.
  A Windows checkout with `core.autocrlf=true` would convert them (not verified). The test also checks
  a launcher path on one particular PC.
* **6:** for an unpriced "Sell now" at 3895 the code sent stop 3905 (volatility-based, enabled) while
  the test expects the fixed 150-pip stop 3910. The README says the fixed stop applies when volatility
  data is unavailable, so the test looks out of date. **This affects real stop distance: confirm 3905
  is what you want.**

## 2. Existing files modified

| File | Change |
|---|---|
| `main.py` | `Sequence` import; pause/channel checks; stop request; optional no-prompt login; per-account lock; loads skipped-signal file. The account lock and skip file also apply to `python main.py`. |
| `mt5_executor.py` | 10 lines: refuses new orders (requests without `position`) while paused or channel disabled. |
| `config.py` | Data folder can be `COPIER_DATA_DIR`, or `%LOCALAPPDATA%\TelegramMT5Copier` for the `.exe`. |
| `us30_channel.py` | While blocked, does not cancel a pending order it could not replace. |
| `startup_checks.py` | **Not modified.** |
| `README.md`, `requirements.txt`, `.gitignore` | Dashboard documentation, two packages, ignored files. |

No existing test was changed. `dynamic_risk.py`, `parser.py`, `state_manager.py`, `trade_ledger.py`,
`risk_controls.py` and `risk_lifecycle.py` are unchanged.

New: `dashboard/`, `dashboard_app.py`, `entry_gate.py`, `build_exe.bat`, `copier_dashboard.spec`,
two dashboard test files, this report, and two Replit-only files (`.replit`, `run_dashboard_linux.sh`).

## 3. Duplicate-instance protection

Two locks, taken before connecting to MT5:

1. Existing lock: tied to the lock file in the data folder, so it only catches copies sharing a folder.
2. New lock: named `XAUUSD_Copier_Account_{MT5_LOGIN or "terminal"}_{live|dry}`. A Windows named mutex
   plus a lock file in the user's temp folder.

The account comes from the `MT5_LOGIN` **setting**, not by asking the terminal; the mode from `DRY_RUN`.
A refused copy exits with code 90.

Checked with two real processes using different data folders (Linux file lock): same account and mode
refused; other mode, other account, and unset login allowed.

**It does not protect against:**
* an older `main.py` without this change, **including your current `main` branch**;
* one copy with `MT5_LOGIN` set and another without, both using the same terminal;
* copies under different Windows sign-ins (or different temp folders), or on different PCs.

## 4. Pause and channel switches

Trade management continues. Tests show, while paused and with the channel disabled:
provider "close all" and "BE" messages still act (dry run), and a position close and stop change still
reach a mocked live `order_send`. Trailing and breakeven use that same stop-change path or direct MT5
modify calls, which the block does not touch. The trailing loop itself was not run against a market.

Behaviour to know:
* All new orders are blocked, including later layers of an existing signal and Telegram `/trade` and
  `/testorder`.
* A provider edit can still move a waiting order's price in place. If it would need cancel-and-replace,
  the old order is kept unchanged.
* Pause itself resets when the app closes. Skipped signals are now saved and stay skipped.
* US30: on start or reconnect it re-reads today's messages and can place still-valid orders refused
  earlier. Disable that channel to prevent it.

## 5. Simulation mode

Cannot submit real orders: `dashboard/sim_backend.py` imports nothing from the engine. A test runs it in
a fresh process and confirms `main`, `config`, `mt5_executor`, `MetaTrader5` and `telethon` are never
loaded. The same window can be switched to **Copier** mode and started (with a confirmation); switching
is refused while the engine runs.

## 6. Private files stay outside the `.exe`

The build file bundles code and library files only. In a **Linux** trial build from a folder containing
dummy `.env`, session, state and ledger files, none of them or their contents were in the output, and
the packaged app wrote its files under `LOCALAPPDATA`. Still to confirm on Windows. Settings such as
`STATE_FILE_PATH` or `COPIER_DATA_DIR` can point elsewhere; do not point them inside the app folder.

The trial build found a crash on opening (a missing image component). It is fixed, the self-test now
checks for it, and the rebuilt Linux package opens in Simulation mode.

## 7. Original command-line start

`python main.py` was run end to end in `DRY_RUN` with a fake Telegram client and the MT5 stand-in:
it started, listened, shut down and exited 0. `start_copier.bat` is unchanged. Not run on Windows.

## 8. Windows build

1. Get the `desktop-dashboard` branch onto a Windows 11 PC (into a new folder, not your live one).
2. Install 64-bit Python 3.12 from python.org, with the `py` launcher.
3. Double-click `build_exe.bat`. It creates `.venv-build`, installs requirements and PyInstaller,
   builds, then runs a self-test. Expect `SELFTEST PASSED` and `BUILD OK`.
4. Run `dist\TelegramMT5Copier\TelegramMT5Copier.exe --simulate` first, and check the window opens.
5. Close every other copier. Copy `.env`, `*.session`, `signals_state.json`, `trades_ledger.jsonl`,
   `us30_channel_state.json` (and, if present, `skipped_signals.json`, `dashboard_config.json`) into
   `%LOCALAPPDATA%\TelegramMT5Copier`.
6. For the first engine start set `DRY_RUN=true` in that `.env`.
7. Optional single file, after the folder build works: `build_exe.bat onefile`.

If `py -3.12` is missing the script falls back to whatever `python` is, which may not support MetaTrader5.

## 9. Other limitations

* The `.exe` has never been built or run on Windows.
* The dashboard cannot log in to Telegram; run `python auth.py` first.
* Symbol mapping edits only gold, BTC and US30. No per-channel risk multiplier.
* "Signals today" resets when the app closes and excludes US30.
* Balance and P/L show "Unavailable" in dry run or when MT5 is disconnected.
* No reference image was supplied, so the look follows the written colours and layout.
