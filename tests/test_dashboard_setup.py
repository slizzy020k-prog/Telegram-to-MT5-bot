"""Connection setup, Telegram sign-in (mocked), channel figures and redaction. No network, no orders."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

import entry_gate
from dashboard import market as md
from dashboard.channels import channel_stats
from dashboard.controller import CopierController
from dashboard.diagnostics import account_check, config_issues
from dashboard.log_bridge import LogBridge
from dashboard.redact import redact
from dashboard.settings_store import SettingsStore, validate_setup
from dashboard.telegram_service import CODE_SENT, PASSWORD_NEEDED, SIGNED_IN, TelegramService

HASH = "a1b2c3d4" * 4
ENV = f"TELEGRAM_API_ID=55555\nTELEGRAM_API_HASH={HASH}\nCHANNEL_IDS=[-1001111111111,-1002222222222]\n"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for key in ("CHANNEL_IDS", "TELEGRAM_API_ID", "TELEGRAM_API_HASH", "MT5_LOGIN", "MT5_SERVER",
                "STATE_FILE_PATH", "TRADES_LEDGER_PATH"):
        monkeypatch.delenv(key, raising=False)
    entry_gate.reset()
    yield
    entry_gate.reset()


def make_store(tmp_path, text=ENV):
    (tmp_path / ".env").write_text(text)
    return SettingsStore(tmp_path)


@pytest.mark.parametrize("key,value", [
    ("TELEGRAM_API_HASH", "short"), ("TELEGRAM_API_ID", "abc"), ("CHANNEL_IDS", "[]"), ("CHANNEL_IDS", ""),
    ("MT5_LOGIN", "12a"), ("MT5_SERVER", "x\nDRY_RUN=false"), ("DRY_RUN", "false"), ("MT5_PASSWORD", "p"),
])
def test_bad_or_protected_connection_values_are_refused(key, value):
    with pytest.raises(ValueError):
        validate_setup(key, value)


def test_setup_save_backs_up_and_a_blank_hash_keeps_the_saved_one(tmp_path):
    store = make_store(tmp_path)
    assert store.save_setup({"TELEGRAM_API_HASH": "", "MT5_LOGIN": "424242"}) == (["MT5_LOGIN"], [])
    text = (tmp_path / ".env").read_text()
    assert HASH in text and "MT5_LOGIN=424242" in text
    assert next(tmp_path.glob(".env.bak-*")).read_text() == ENV


def test_values_loaded_into_the_process_later_do_not_block_saving(tmp_path, monkeypatch):
    monkeypatch.delenv("BE_OFFSET_PIPS", raising=False)
    store = make_store(tmp_path)
    monkeypatch.setenv("BE_OFFSET_PIPS", "12.0")  # what load_dotenv does when the engine is imported
    assert store.save({"BE_OFFSET_PIPS": "10"}) == (["BE_OFFSET_PIPS"], [])


def test_channel_add_remove_keeps_at_least_one_and_protects_open_trades(tmp_path):
    store = make_store(tmp_path)
    (tmp_path / "signals_state.json").write_text(json.dumps(
        {"-1001111111111:5": {"chat_id": -1001111111111, "status": "ACTIVE", "market_tickets": [1, 2]}}))
    controller = CopierController(store, market_source=md.SimSource())
    try:
        controller.remove_channel("-1001111111111")
        controller.add_channel("-1003333333333")
        controller.remove_channel("-1002222222222")
        assert controller.wait_idle()
        assert store.channel_ids() == ["-1001111111111", "-1003333333333"]
        errors = [controller.events.get_nowait()[1] for _ in range(controller.events.qsize())]
        assert any("open trades" in e for e in errors)
    finally:
        controller.shutdown()
        controller.close_market()


def test_channel_figures_come_from_state_and_ledger_and_unknown_is_not_zero(tmp_path):
    store = make_store(tmp_path)
    empty = channel_stats(store, ["-1001111111111"])["-1001111111111"]
    assert (empty.received, empty.executed, empty.open_positions, empty.realised) == (None, None, None, None)
    from datetime import datetime

    now = datetime.now().isoformat()
    (tmp_path / "signals_state.json").write_text(json.dumps({
        "-1001111111111:1": {"chat_id": -1001111111111, "status": "ACTIVE", "market_tickets": [1], "timestamp": now},
        "-1001111111111:2": {"chat_id": -1001111111111, "status": "CLOSED", "timestamp": now}}))
    rows = [{"chat_id": -1001111111111, "realized_pnl": 4.5, "currency": "GBP"},
            {"chat_id": -1001111111111, "realized_pnl": -1.0, "currency": "GBP"},
            {"chat_id": -1001111111111, "realized_pnl": 99, "currency": "GBP", "dry_run": True}]
    (tmp_path / "trades_ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    s = channel_stats(store, ["-1001111111111"])["-1001111111111"]
    assert (s.received, s.executed, s.rejected, s.open_positions, s.realised) == (2, 1, 1, 1, 3.5)


def test_command_line_start_applies_the_saved_channel_switches(tmp_path):
    path = tmp_path / "dashboard_config.json"
    entry_gate.load_disabled_file(path)
    assert entry_gate.is_chat_enabled(-1001111111111)
    path.write_text(json.dumps({"disabled_channels": ["-1001111111111"]}))
    entry_gate.load_disabled_file(path)
    assert not entry_gate.is_chat_enabled(-1001111111111)
    path.write_text("not json")
    with pytest.raises(RuntimeError):
        entry_gate.load_disabled_file(path)
    source = (__import__("pathlib").Path(__file__).parent.parent / "main.py").read_text(encoding="utf-8")
    assert 'entry_gate.load_disabled_file(BASE_DIR / "dashboard_config.json")' in source


class SessionPasswordNeededError(Exception):
    pass


class FakeClient:
    made: list = []

    def __init__(self, *args):
        self.authorised, self.closed, self.calls = False, False, []
        FakeClient.made.append(self)

    async def connect(self):
        pass

    async def disconnect(self):
        self.closed = True

    async def is_user_authorized(self):
        return self.authorised

    async def send_code_request(self, phone):
        return SimpleNamespace(phone_code_hash="h")

    async def sign_in(self, **kwargs):
        self.calls.append(kwargs)
        if "password" not in kwargs:
            raise SessionPasswordNeededError()

    async def get_me(self):
        return SimpleNamespace(first_name="Test", last_name=None)


def test_sign_in_with_two_step_password_stores_and_logs_neither(tmp_path, caplog):
    FakeClient.made = []
    service = TelegramService(make_store(tmp_path), client_factory=FakeClient)
    service.send_code("+447700900123").result(5)
    assert service.state.status == CODE_SENT and service.busy
    service.submit_code("13579").result(5)
    assert service.state.status == PASSWORD_NEEDED
    service.submit_password("hunter2-secret").result(5)
    assert service.state.status == SIGNED_IN and not service.busy and FakeClient.made[0].closed
    for text in (caplog.text, (tmp_path / ".env").read_text(), str(service.state)):
        assert "13579" not in text and "hunter2" not in text


def test_placeholder_credentials_and_a_running_engine_never_open_a_session(tmp_path):
    FakeClient.made = []
    service = TelegramService(make_store(tmp_path, "TELEGRAM_API_ID=12345678\n"), client_factory=FakeClient)
    service.check().result(5)
    busy = TelegramService(make_store(tmp_path), engine_alive=lambda: True, client_factory=FakeClient)
    busy.send_code("+447700900123").result(5)
    assert not FakeClient.made
    assert "API ID" in service.state.detail and "Stop the engine" in busy.state.detail


def test_channel_refresh_reuses_the_running_engines_connection(tmp_path):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()

    class Shared:
        async def get_entity(self, target):
            return SimpleNamespace(title="Gold room")

        async def download_profile_photo(self, entity, file):
            return None

    FakeClient.made = []
    service = TelegramService(make_store(tmp_path), engine_client=lambda: (Shared(), loop),
                              engine_alive=lambda: True, client_factory=FakeClient)
    service.refresh_channels(["-1001111111111"]).result(5)
    loop.call_soon_threadsafe(loop.stop)
    assert service.channels["-1001111111111"].name == "Gold room" and not FakeClient.made


def test_secrets_are_hidden_in_logs():
    bridge = LogBridge()
    bridge.add("INFO", f"api_hash={HASH} password: hunter2 phone +447700900123 code {HASH}", 0.0)
    text = bridge.since(0)[0][3]
    assert HASH not in text and "hunter2" not in text and "7700900123" not in text
    assert redact("Opened Market BUY Order #10029 chat -1001111111111") == \
        "Opened Market BUY Order #10029 chat -1001111111111"


def test_diagnostics_report_missing_example_and_mismatched_values(tmp_path):
    store = make_store(tmp_path, "TELEGRAM_API_ID=12345678\nCHANNEL_IDS=[-1001234567890]\nMT5_LOGIN=111\n")
    account = md.Account("GBP", 1, 1, 0, 0, login="222")
    titles = " | ".join(i.title for i in config_issues(store, False, md.MarketSnapshot(account=account)))
    for part in ("API ID is still the example", "API Hash is missing", "example value", "No Telegram session",
                 "does not match"):
        assert part in titles
    assert account_check(store, md.Account("GBP", 1, 1, 0, 0, login="111")).level == "ok"


def test_account_snapshot_carries_margin_without_extra_permissions():
    assert "order_send" not in md.ReadOnlyMT5._ALLOWED and "orders_get" in md.ReadOnlyMT5._ALLOWED
    assert md.matching_symbols(md.INSTRUMENTS[1], ["EURUSD", "BTCUSD.s", "BTCUSD", "BTCXAU"]) == ["BTCUSD", "BTCUSD.s"]
