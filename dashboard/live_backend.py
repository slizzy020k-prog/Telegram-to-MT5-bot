"""Adapter around the existing engine (`main`). One engine thread, one asyncio loop.

The engine is imported lazily on Start, so opening the dashboard never connects to anything.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import entry_gate
import mt5_link
from dashboard import models as m
from dashboard.log_bridge import LogBridge
from dashboard.settings_store import SettingsStore

log = logging.getLogger("copier.dashboard")
_FINAL_EXIT_CODES = (88, 89)  # daily win / daily loss: do not restart the engine
_FAILURE_GRACE_SECONDS = 30.0


class LiveBackend:
    def __init__(self, store: SettingsStore, logs: LogBridge,
                 import_engine: Callable[[], Any] = lambda: importlib.import_module("main")):
        self.store = store
        self.logs = logs
        self._import_engine = import_engine
        self._engine: Any = None
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stopping = False
        self._blocked_restart = ""
        self._error = ""
        self._names: Dict[str, str] = {}
        self._name_task: Optional[asyncio.Task] = None
        self._last: Optional[m.Snapshot] = None
        entry_gate.set_disabled_chats(store.disabled_channels())

    def telegram_client(self):
        """(client, loop) of the running, connected engine, else None."""
        engine, loop = self._engine, self._loop
        client = getattr(engine, "telethon_client", None)
        if self.alive and loop is not None and client is not None and client.is_connected() \
                and getattr(engine, "_listening", False):
            return client, loop
        return None

    # -- commands ---------------------------------------------------------
    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def mode(self) -> str:
        if self._engine is not None:
            return m.DRY_RUN if self._engine.executor.dry_run else m.LIVE
        return m.DRY_RUN if self.store.is_dry_run() else m.LIVE

    def start(self) -> None:
        if self.alive:
            return
        if self._blocked_restart:
            raise RuntimeError(self._blocked_restart)
        self._stopping = False
        self._error = ""
        self._last = None
        self._thread = threading.Thread(target=self._run, name="copier-engine", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        code: Any = None
        try:
            engine = self._import_engine()
            self._engine = engine
            executor = getattr(engine, "executor", None)
            if executor is not None:
                executor.require_current_account = not executor.dry_run
            self.logs.attach()

            async def runner() -> None:
                self._loop = asyncio.get_running_loop()
                if not self._stopping:
                    await engine.main(interactive_login=False)

            asyncio.run(runner())
        except asyncio.CancelledError:
            pass
        except SystemExit as exc:
            code = exc.code
        except BaseException as exc:  # the dashboard must survive any engine failure
            self._error = f"{type(exc).__name__}: {exc}"
            log.error(f"Engine failed: {self._error}")
        finally:
            self._loop = None
            self._after_exit(code)

    def _after_exit(self, code: Any) -> None:
        engine = self._engine
        daily = code in _FINAL_EXIT_CODES or any(
            getattr(engine, flag, False) is True
            for flag in ("_daily_win_terminate_requested", "_daily_loss_terminate_requested")
        )
        if daily:
            self._blocked_restart = "A daily win/loss limit ended the session. Close and reopen the app to trade again."
        if not self._stopping and not self._error:
            errors = [e[3] for e in self.logs.since(0) if e[2] == "ERROR"]
            if code not in (None, 0):
                self._error = errors[-1] if errors else f"Engine exited with code {code}."
            elif daily:
                self._error = self._blocked_restart
        self._stopping = False

    def stop(self) -> None:
        if not self.alive:
            return
        self._stopping = True
        loop, engine = self._loop, self._engine
        if loop is not None and engine is not None:
            asyncio.run_coroutine_threadsafe(engine.request_stop(), loop)

    def set_paused(self, paused: bool) -> None:
        entry_gate.set_paused(paused)
        log.warning("Parsing paused: no new orders. Open trades are still managed."
                    if paused else "Parsing resumed.")

    def set_channel(self, chat_id: str, enabled: bool) -> None:
        disabled = {entry_gate.chat_key(c): c for c in self.store.disabled_channels()}
        if enabled:
            disabled.pop(entry_gate.chat_key(chat_id), None)
        else:
            disabled[entry_gate.chat_key(chat_id)] = str(chat_id)
        self.store.save_disabled_channels(list(disabled.values()))
        entry_gate.set_disabled_chats(disabled.values())
        log.info(f"Channel {chat_id} {'enabled' if enabled else 'disabled'} for new orders.")

    def simulate_signal(self) -> None:
        raise RuntimeError("Simulation is only available in Simulation mode.")

    # -- snapshot ---------------------------------------------------------
    def snapshot(self) -> m.Snapshot:
        paused = entry_gate.is_paused()
        loop = self._loop
        if self.alive and loop is not None and not self._stopping:
            future = None
            try:
                future = asyncio.run_coroutine_threadsafe(self._collect(), loop)
                self._last = future.result(timeout=3.0)
                return self._last
            except Exception as exc:
                if future is not None:
                    future.cancel()
                log.debug(f"Snapshot unavailable: {exc}")
                if self._last is not None:
                    return m.replace_detail(self._last, "Engine is busy; figures may be out of date.")
        if self.alive:
            engine_state = m.STOPPING if self._stopping else m.STARTING
        else:
            engine_state = m.ERROR if self._error else m.STOPPED
        return m.Snapshot(
            mode=self.mode, engine=engine_state, paused=paused,
            telegram="TG NOT STARTED" if not self.alive else "TG CONNECTING",
            mt5="MT5 NOT STARTED" if not self.alive else "MT5 CONNECTING",
            channels=self._channels(), detail=self._error or self._blocked_restart,
        )

    def _channel_ids(self) -> List[str]:
        if self._engine is not None:
            return [str(c) for c in self._engine.CHANNEL_IDS]
        raw = self.store.get("CHANNEL_IDS", "")
        return [c.strip().strip("\"'") for c in raw.strip("[] ").split(",") if c.strip()]

    def _channels(self) -> tuple:
        return tuple(
            m.Channel(c, self._names.get(c, "Name unavailable"), entry_gate.is_chat_enabled(c))
            for c in self._channel_ids()
        )

    def _look_up_names(self, client: Any) -> None:
        """Fetch missing channel names together, in the background; the snapshot never waits for them."""
        missing = [c for c in self._channel_ids() if c not in self._names]
        if not missing or (self._name_task is not None and not self._name_task.done()):
            return

        async def one(chat_id: str) -> None:
            try:
                target = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
                entity = await asyncio.wait_for(client.get_entity(target), 2.0)
                self._names[chat_id] = getattr(entity, "title", None) or "Name unavailable"
            except Exception:
                self._names[chat_id] = "Name unavailable"

        async def everyone() -> None:
            await asyncio.gather(*(one(c) for c in missing))

        self._name_task = asyncio.get_running_loop().create_task(everyone())

    async def _collect(self) -> m.Snapshot:
        """Runs on the engine loop. Read-only: never calls anything that trades or reconciles."""
        engine = self._engine
        executor = engine.executor
        client = engine.telethon_client
        tg_ok = bool(client is not None and client.is_connected())
        if tg_ok:
            self._look_up_names(client)

        dry = bool(executor.dry_run)
        # While MT5 is still connecting, ask it nothing: the window must keep updating.
        connecting = not dry and mt5_link.busy()
        connected = not dry and not connecting and bool(await asyncio.to_thread(executor.is_connected))
        balance = open_pl = day_pct = None
        currency = ""
        if connected:
            fin = await asyncio.to_thread(executor.get_account_financials)
            if "unavailable" not in str(fin.get("formatted", "")):
                balance, open_pl, currency = fin["balance"], fin["profit"], fin["currency"]
                realized = await asyncio.to_thread(executor.get_realized_today_pnl)
                if balance - realized > 0:
                    day_pct = round(100.0 * realized / (balance - realized), 2)

        rows, active, received, executed, failed = self._signal_rows()
        halted = engine.session_trading_blocked()
        paused = entry_gate.is_paused()
        if halted:
            state = m.HALTED
        elif not engine._listening:
            state = m.STARTING
        elif connecting:
            state = m.STARTING
        elif not tg_ok or (not dry and not connected):
            state = m.ERROR
        else:
            state = m.PAUSED if paused else m.RUNNING
        cfg = engine.config
        return m.Snapshot(
            mode=self.mode, engine=state, paused=paused,
            telegram="TG CONNECTED" if tg_ok else "TG DISCONNECTED",
            mt5="MT5 NOT USED (DRY RUN)" if dry else "MT5 CONNECTING" if connecting else (
                "MT5 CONNECTED" if connected else "MT5 DISCONNECTED"),
            balance=balance, currency=currency, day_pct=day_pct, open_pl=open_pl,
            active_trades=active, received=received, executed=executed, failed=failed,
            signals=rows, channels=self._channels(),
            running_values=tuple(
                (k, str(getattr(cfg, k))) for k in _running_keys() if hasattr(cfg, k)
            ),
            detail="DRY RUN: no orders reach MT5." if dry else "" if connected or connecting else
            getattr(executor, "account_refusal", "") or f"MT5 is not connected. {mt5_link.HELP}",
        )

    def _signal_rows(self):
        engine = self._engine
        today = datetime.now().date()
        records = {}
        for key, record in engine.state_mgr.get_all_signals().items():
            msg_id = str(key).rsplit(":", 1)[-1]
            records[(entry_gate.chat_key(record.get("chat_id")), msg_id)] = record
        events = {}
        for event in entry_gate.recent_signals():
            if datetime.fromtimestamp(event["at"]).date() == today:
                events.setdefault((entry_gate.chat_key(event["chat_id"]), str(event["msg_id"])), event)

        rows, active = [], 0
        executed = failed = 0
        for key, record in records.items():
            open_now = record.get("status") in _OPEN_STATUSES
            if open_now:
                active += len(record.get("market_tickets") or [])
            when = _parse_time(record.get("timestamp"))
            if open_now or datetime.fromtimestamp(when).date() == today:
                rows.append(self._row(record, when))
        for key, event in events.items():
            record = records.get(key)
            has_order = bool(record and _has_tickets(record))
            if event["skipped"]:
                status = "SKIPPED"
            elif has_order:
                executed += 1
                continue
            elif time.time() - event["at"] < _FAILURE_GRACE_SECONDS:
                status = "PENDING"
            else:
                failed += 1
                status = "FAILED"
            if record is None:
                rows.append(m.SignalRow(event["at"], self._channel_name(event["chat_id"]),
                                        event["symbol"], event["direction"], None, None, None, status))
        rows.sort(key=lambda r: r.time, reverse=True)
        return tuple(rows[:50]), active, len(events), executed, failed

    def _channel_name(self, chat_id: Any) -> str:
        wanted = entry_gate.chat_key(chat_id)
        for known, name in self._names.items():
            if entry_gate.chat_key(known) == wanted and name != "Name unavailable":
                return name
        return str(chat_id)

    def _row(self, record: Dict[str, Any], when: float) -> m.SignalRow:
        layers = [v for v in (record.get("layers") or {}).values() if isinstance(v, dict) and v.get("ticket")]
        lot = round(sum(float(v.get("lot") or 0) for v in layers), 2) if layers else None
        tp = (record.get("tp_levels") or {}).get("TP1") or record.get("final_tp")
        return m.SignalRow(when, self._channel_name(record.get("chat_id")), str(record.get("symbol", "")),
                           str(record.get("direction", "")).upper(), lot, record.get("sl"), tp,
                           status_label(record))


_OPEN_STATUSES = ("ACTIVE", "BE_APPLIED", "PARTIAL_CLOSED", "RUNNER_ACTIVE", "PENDING", "PENDING_DELAY")


def _has_tickets(record: Dict[str, Any]) -> bool:
    return bool(record.get("market_tickets") or record.get("pending_tickets") or record.get("mt5_order_tickets")
                or record.get("accounted_tickets"))


def status_label(record: Dict[str, Any]) -> str:
    status = str(record.get("status") or "").upper()
    if status in ("CLOSED", "FULL_CLOSED"):
        return "CLOSED" if _has_tickets(record) else "REJECTED"
    if status in ("INVALIDATED_TP1", "ABORTED_PRICE_GUARD"):
        return "REJECTED"
    if status == "BE_APPLIED":
        return "SL → BE"
    if record.get("tp1_reached"):
        return "TP1 HIT"
    if status.startswith("PENDING") or (not record.get("market_tickets") and record.get("pending_tickets")):
        return "PENDING"
    return "FILLED" if _has_tickets(record) else "FAILED"


def _parse_time(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return 0.0


def _running_keys():
    from dashboard.settings_store import FIELDS

    return tuple(FIELDS) + ("MAGIC_NUMBER", "CHANNEL_IDS")
