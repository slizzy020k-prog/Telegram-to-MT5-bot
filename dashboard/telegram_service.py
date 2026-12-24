"""Telegram sign-in and channel details for the dashboard.

One connection at a time: while the engine runs, its client is reused; only when it is stopped is a
short-lived client opened on the same session, and closed again. Codes and two-step passwords are
passed straight to Telegram and are never stored or logged.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

from dashboard.settings_store import PLACEHOLDERS, SettingsStore

log = logging.getLogger("copier.dashboard")

UNKNOWN, SIGNED_OUT, CODE_SENT = "Not checked", "Signed out", "Code sent"
PASSWORD_NEEDED, SIGNED_IN = "Two-step password needed", "Signed in"


@dataclass(frozen=True)
class AuthState:
    status: str = UNKNOWN
    detail: str = ""
    busy: bool = False


@dataclass(frozen=True)
class ChannelInfo:
    name: str = ""
    reachable: Optional[bool] = None
    detail: str = "Not checked yet"
    avatar: Optional[bytes] = None


OPERATION_TIMEOUT = 30.0  # seconds; then the screen says Telegram did not answer


def _default_client(session: str, api_id: int, api_hash: str) -> Any:
    from telethon import TelegramClient

    return TelegramClient(session, api_id, api_hash, connection_retries=2, retry_delay=1)


def friendly(exc: BaseException) -> str:
    """A fixed message per error type, so nothing typed by the user is ever echoed."""
    name = type(exc).__name__
    known = {"PhoneCodeInvalidError": "That code is not correct.",
             "PhoneCodeExpiredError": "That code has expired. Send a new one.",
             "PasswordHashInvalidError": "That password is not correct.",
             "PhoneNumberInvalidError": "Telegram does not recognise that phone number.",
             "ApiIdInvalidError": "Telegram rejected the API ID / API Hash pair.",
             "TimeoutError": "Telegram did not answer in time. Check your connection and try again."}
    if name == "FloodWaitError":
        return f"Telegram asks you to wait {getattr(exc, 'seconds', '?')} seconds before trying again."
    if name == "OperationalError":
        return "The session file is in use by another program. Close the other copier first."
    return known.get(name, f"Telegram error: {name}")


class SetupError(RuntimeError):
    """An explanation written by this module, safe to show."""


class TelegramService:
    def __init__(self, store: SettingsStore,
                 engine_client: Callable[[], Any] = lambda: None,
                 engine_alive: Callable[[], bool] = lambda: False,
                 client_factory: Callable[[str, int, str], Any] = _default_client):
        self.store = store
        self._engine_client = engine_client  # (client, loop) while the engine is connected, else None
        self._engine_alive = engine_alive
        self._factory = client_factory
        self.state = AuthState()
        self.channels: Dict[str, ChannelInfo] = {}
        self._pending: Any = None  # client kept open between "send code" and sign-in
        self._phone = self._code_hash = ""
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock: Optional[asyncio.Lock] = None
        self._active = 0

    # -- plumbing -------------------------------------------------------------
    @property
    def busy(self) -> bool:
        """True while this service holds the session, so the engine must not start."""
        return self._active > 0 or self._pending is not None

    def session_exists(self) -> bool:
        path = self.session_path()
        return Path(path if path.endswith(".session") else path + ".session").exists()

    def session_path(self) -> str:
        return str(self.store.data_dir / (self.store.get("TELEGRAM_SESSION_NAME") or "copier_session"))

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def run() -> None:
                asyncio.set_event_loop(loop)
                self._lock = asyncio.Lock()
                ready.set()
                loop.run_forever()

            threading.Thread(target=run, name="telegram-setup", daemon=True).start()
            ready.wait(5)
            self._loop = loop
        return self._loop

    def _submit(self, work: Callable[[], Any]) -> "Future":
        loop = self._ensure_loop()
        self._active += 1
        self.state = replace(self.state, busy=True)

        async def guarded() -> None:
            try:
                async with self._lock:
                    await asyncio.wait_for(work(), OPERATION_TIMEOUT)
            except Exception as exc:
                message = str(exc) if isinstance(exc, SetupError) else friendly(exc)
                self.state = replace(self.state, detail=message)
                log.warning(f"Telegram: {message}")
            finally:
                self._active -= 1
                self.state = replace(self.state, busy=self._active > 0)

        return asyncio.run_coroutine_threadsafe(guarded(), loop)

    def _new_client(self) -> Any:
        if self._engine_alive():
            raise SetupError("Stop the engine first: it is using the Telegram session.")
        api_id, api_hash = self.store.get("TELEGRAM_API_ID"), self.store.get("TELEGRAM_API_HASH")
        if (not api_id.isdigit() or not api_hash or api_id in PLACEHOLDERS["TELEGRAM_API_ID"]
                or api_hash in PLACEHOLDERS["TELEGRAM_API_HASH"]):
            raise SetupError("Save your API ID and API Hash first.")
        self.store.data_dir.mkdir(parents=True, exist_ok=True)
        return self._factory(self.session_path(), int(api_id), api_hash)

    async def _close(self, client: Any) -> None:
        result = client.disconnect()
        if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
            await result

    async def _drop_pending(self) -> None:
        client, self._pending = self._pending, None
        self._phone = self._code_hash = ""
        if client is not None:
            await self._close(client)

    async def _signed_in(self, client: Any) -> None:
        me = await client.get_me()
        name = " ".join(filter(None, (getattr(me, "first_name", ""), getattr(me, "last_name", ""))))
        self.state = replace(self.state, status=SIGNED_IN, detail=f"Signed in as {name or 'your account'}.")

    # -- sign-in ----------------------------------------------------------------
    def check(self) -> "Future":
        """Test the connection and whether the saved session is still authorised."""
        async def work() -> None:
            if self._engine_client() is not None:
                self.state = replace(self.state, status=SIGNED_IN, detail="The running engine is connected.")
                return
            await self._drop_pending()
            client = self._new_client()
            try:
                await client.connect()
                if await client.is_user_authorized():
                    await self._signed_in(client)
                else:
                    self.state = replace(self.state, status=SIGNED_OUT,
                                         detail="Connection works. Press Connect Telegram to sign in.")
            finally:
                await self._close(client)

        return self._submit(work)

    def send_code(self, phone: str) -> "Future":
        async def work() -> None:
            number = phone.replace(" ", "")
            if not number.lstrip("+").isdigit() or len(number) < 7:
                raise SetupError("Enter the phone number with country code, e.g. +44…")
            await self._drop_pending()
            client = self._new_client()
            keep = False
            try:
                await client.connect()
                if await client.is_user_authorized():
                    await self._signed_in(client)
                    return
                sent = await client.send_code_request(number)
                keep = True
            finally:
                if not keep:
                    await self._close(client)
            self._pending, self._phone, self._code_hash = client, number, sent.phone_code_hash
            self.state = replace(self.state, status=CODE_SENT,
                                 detail="Enter the code Telegram just sent to your app or phone.")

        return self._submit(work)

    def submit_code(self, code: str) -> "Future":
        async def work() -> None:
            if self._pending is None:
                raise SetupError("Press Connect Telegram to get a code first.")
            try:
                await self._pending.sign_in(phone=self._phone, code=code.strip(), phone_code_hash=self._code_hash)
            except Exception as exc:
                if type(exc).__name__ != "SessionPasswordNeededError":
                    raise
                self.state = replace(self.state, status=PASSWORD_NEEDED,
                                     detail="This account has two-step verification. Enter its password.")
                return
            await self._signed_in(self._pending)
            await self._drop_pending()

        return self._submit(work)

    def submit_password(self, password: str) -> "Future":
        async def work() -> None:
            if self._pending is None:
                raise SetupError("Press Connect Telegram to get a code first.")
            await self._pending.sign_in(password=password)
            await self._signed_in(self._pending)
            await self._drop_pending()

        return self._submit(work)

    def cancel(self) -> "Future":
        async def work() -> None:
            await self._drop_pending()
            self.state = replace(self.state, status=SIGNED_OUT, detail="Sign-in cancelled.")

        return self._submit(work)

    def sign_out(self) -> "Future":
        """End this session at Telegram; Telethon then removes the session file."""
        async def work() -> None:
            await self._drop_pending()
            client = self._new_client()
            try:
                await client.connect()
                if await client.is_user_authorized():
                    await client.log_out()
                self.state = replace(self.state, status=SIGNED_OUT, detail="Signed out. The session was ended.")
            finally:
                await self._close(client)

        return self._submit(work)

    # -- channels ---------------------------------------------------------------
    def refresh_channels(self, chat_ids: Iterable[str]) -> "Future":
        wanted = [str(c) for c in chat_ids]

        async def work() -> None:
            shared = self._engine_client()
            if shared is not None:
                client, loop = shared
                # Run on the engine's own loop: a second connection is never opened.
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._lookup(client, wanted), loop))
                return
            await self._drop_pending()
            client = self._new_client()
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    raise SetupError("Sign in to Telegram first (Connection & Setup).")
                await client.get_dialogs(limit=100)
                await self._lookup(client, wanted)
            finally:
                await self._close(client)

        return self._submit(work)

    async def _lookup(self, client: Any, chat_ids) -> None:
        for chat_id in chat_ids:
            target = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
            try:
                entity = await asyncio.wait_for(client.get_entity(target), 5)
            except Exception as exc:
                self.channels[chat_id] = ChannelInfo(
                    self.channels.get(chat_id, ChannelInfo()).name, False,
                    f"Cannot open it ({type(exc).__name__}). Check the ID and membership.")
                continue
            try:
                avatar = await asyncio.wait_for(client.download_profile_photo(entity, file=bytes), 5)
            except Exception:
                avatar = None
            self.channels[chat_id] = ChannelInfo(getattr(entity, "title", None) or "Name unavailable", True,
                                                 "Reachable by this account", avatar)
