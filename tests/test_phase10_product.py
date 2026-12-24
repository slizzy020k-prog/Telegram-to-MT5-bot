"""Profiles, account separation, backups, notifications, updates and shutdown. No broker, no network."""

from __future__ import annotations

import json
import urllib.error
import zipfile

import pytest
from dotenv import dotenv_values

from dashboard import backup, notifications as nt, profiles, sysmon, updates
from dashboard.settings_store import SettingsStore

SECRETS = {"TELEGRAM_API_HASH": "a" * 32, "TELEGRAM_PHONE": "+447700900123", "MT5_PASSWORD": "hunter2-secret",
           "BOT_TOKEN": "123:abc"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    for key in (*SECRETS, "MT5_LOGIN", "MT5_SERVER", "MT5_PATH", "CHANNEL_IDS", "STATE_FILE_PATH",
                "TRADES_LEDGER_PATH", "DEFAULT_SYMBOL", "RISK_LOT_MULTIPLIER", "BASE_LAYER_LOTS", "DRY_RUN"):
        monkeypatch.delenv(key, raising=False)
    env = {"MT5_LOGIN": "1111111", "MT5_SERVER": "PUPrime-Demo", "CHANNEL_IDS": "[-1001111111111]",
           "DEFAULT_SYMBOL": "XAUUSD.s", **SECRETS}
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    return SettingsStore(tmp_path)


def env(store):
    return dotenv_values(store.env_path)


def test_switching_accounts_keeps_state_and_records_apart(store):
    brokers = profiles.BrokerProfiles(store)
    brokers.create_from_current("First", "PU Prime")
    state = store.data_dir / "signals_state.json"
    state.write_text(json.dumps({"-1001111111111:5": {"status": "ACTIVE", "market_tickets": [9]},
                                 "_meta": {"catchup_watermarks": {"-1001111111111": {"last_msg_id": 40}}}}))
    (store.data_dir / "us30_channel_state.json").write_text(json.dumps(
        {"pending_orders": {"BUY": {"ticket": 7}}, "open_positions": {}, "processed_msg_ids": [3]}))
    brokers.create("Second", "StarTrader", "2222222", "StarTrader-Demo")
    brokers.switch("Second")
    now = env(store)
    assert (now["MT5_LOGIN"], now["MT5_SERVER"]) == ("2222222", "StarTrader-Demo")
    assert now["MT5_PASSWORD"] == ""  # the first account's password is not offered to the second
    other = json.loads(open(now["STATE_FILE_PATH"]).read())
    assert list(other) == ["_meta"]  # no trades cross over, but old messages are not replayed
    assert other["_meta"]["catchup_watermarks"]["-1001111111111"]["last_msg_id"] == 40
    us30 = json.loads((store.data_dir / "us30_channel_state.json").read_text())
    assert us30["pending_orders"] == {} and us30["processed_msg_ids"] == [3]
    assert now["TRADES_LEDGER_PATH"] != str(store.data_dir / "trades_ledger.jsonl")
    brokers.switch("First")
    assert env(store)["MT5_LOGIN"] == "1111111" and env(store)["STATE_FILE_PATH"] == ""
    assert "-1001111111111:5" in json.loads(state.read_text())
    assert json.loads((store.data_dir / "us30_channel_state.json").read_text())["pending_orders"]
    assert "hunter2" not in brokers.path.read_text()


def test_broker_profile_rules(store):
    brokers = profiles.BrokerProfiles(store)
    with pytest.raises(ValueError):
        brokers.create("Early", "x", "2222222", "srv")
    brokers.create_from_current("Main")
    with pytest.raises(ValueError):
        brokers.create("main", "x", "2222222", "srv")
    with pytest.raises(ValueError):
        brokers.delete("Main")


def test_strategy_profiles_validate_and_never_carry_secrets(store, tmp_path):
    strategies = profiles.StrategyProfiles(store)
    strategies.create("Base")
    copy = strategies.duplicate("Base")
    renamed = strategies.rename(copy, "Other")
    path = tmp_path / "p.json"
    strategies.export(renamed, str(path))
    assert not any(v in path.read_text() for v in SECRETS.values())
    assert strategies.import_file(str(path)) != renamed
    data = json.loads(path.read_text())
    data["settings"] = {"MT5_PASSWORD": "x"}
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        strategies.import_file(str(path))
    before = env(store)
    assert strategies.create("Saved only") and env(store) == before  # saving applies nothing
    assert strategies.apply({"RISK_LOT_MULTIPLIER": "2"}) == ["RISK_LOT_MULTIPLIER"]
    assert float(strategies.previous()["RISK_LOT_MULTIPLIER"]) == 1.0
    assert env(store)["MT5_PASSWORD"] == SECRETS["MT5_PASSWORD"]


def test_backup_has_no_credentials_and_restore_keeps_current_ones(store):
    state = store.data_dir / "signals_state.json"
    state.write_text('{"old": 1}')
    (store.data_dir / "telegram.session").write_bytes(b"session-bytes")
    path = backup.create(store)
    with zipfile.ZipFile(path) as archive:
        everything = b"".join(archive.read(n) for n in archive.namelist())
        assert not any(n.endswith(".session") for n in archive.namelist())
    assert not any(v.encode() in everything for v in SECRETS.values())
    store.env_path.write_text(store.env_path.read_text().replace("XAUUSD.s", "GOLD").replace("hunter2", "newer"))
    state.write_text('{"new": 2}')
    restored, safety = backup.restore(store, str(path))
    assert env(store)["DEFAULT_SYMBOL"] == "XAUUSD.s" and env(store)["MT5_PASSWORD"] == "newer-secret"
    assert state.read_text() == '{"new": 2}' and "signals_state.json" not in restored and safety.is_file()
    backup.restore(store, str(path), include_state=True)
    assert state.read_text() == '{"old": 1}'


def test_damaged_or_hostile_backups_are_refused(store, tmp_path):
    good = backup.create(store)
    for label, edit in (("checksum", {"env.settings": b"DRY_RUN=false\n"}), ("extra", {"../evil": b"x"})):
        bad = tmp_path / f"{label}.zip"
        with zipfile.ZipFile(good) as source, zipfile.ZipFile(bad, "w") as target:
            for name in source.namelist():
                target.writestr(name, edit.get(name, source.read(name)))
            for name in set(edit) - set(source.namelist()):
                target.writestr(name, edit[name])
        with pytest.raises(ValueError):
            backup.restore(store, str(bad))
    with pytest.raises(ValueError):
        backup.verify(str(store.env_path))


def test_notifications_are_off_filtered_deduplicated_and_limited():
    sent, clock = [], [0.0]
    notifier = nt.Notifier(lambda *a: sent.append(a), lambda: clock[0])
    assert not notifier.notify("opened", "a")
    notifier.enabled = True
    assert notifier.notify("opened", "a") and not notifier.notify("opened", "a")
    for text in "bcdefg":
        notifier.notify("opened", text)
    assert len(sent) == nt.BURST
    assert notifier.notify("error", "boom")  # critical errors are never rate limited
    clock[0] = 1000.0
    notifier.minimum = 1
    assert not notifier.notify("opened", "z") and notifier.notify("lost", "MT5 connection lost.")
    assert nt.classify({"kind": "position_closed", "reason": "STOP_LOSS", "data": {}})[0] == "stop_loss"
    assert nt.classify({"kind": "breakeven", "reason": "Breakeven is enabled", "data": {}}) is None
    assert nt.classify({"kind": "connection", "reason": "MT5 connection restored after 3s."})[0] == "restored"


def test_update_check_only_trusts_published_releases():
    release = {"tag_name": "v2.0.0", "html_url": "https://evil.example/x", "body": "notes"}
    found = updates.check("1.0.0", lambda _u: json.dumps(release).encode())
    assert found.newer and found.link == updates.PAGE
    assert not updates.check("2.0.0", lambda _u: json.dumps(release).encode()).newer
    assert not updates.check("1.0.0", lambda _u: json.dumps({**release, "prerelease": True}).encode()).newer

    def missing(url):
        raise urllib.error.HTTPError(url, 404, "no", {}, None)

    assert "No published release" in updates.check("1.0.0", missing).message


def test_durations_come_from_recorded_events():
    events = [{"at": 1, "kind": "signal_received"}, {"at": 3, "kind": "order_request"},
              {"at": 3.5, "kind": "broker_response"}]
    assert sysmon.durations(events) == (2, 0.5) and sysmon.durations([]) == (None, None)


def test_live_start_is_refused_for_the_wrong_mt5_account(store, monkeypatch):
    from types import SimpleNamespace
    from dashboard.controller import CopierController

    controller = CopierController(store, simulation=False)
    try:
        started = []
        monkeypatch.setattr(controller._backend, "start", lambda: started.append(True))
        monkeypatch.setattr(controller, "get_market_snapshot",
                            lambda: SimpleNamespace(account=SimpleNamespace(login="999")))
        controller.start_engine()
        kind, text = controller.events.get(timeout=5)
        assert kind == "error" and "different account" in text and not started
    finally:
        controller.shutdown()


def test_chart_overlay_menu_does_not_follow_to_other_screens(tmp_path):
    from dashboard.app import DashboardApp
    from dashboard.controller import CopierController

    app = DashboardApp(CopierController(SettingsStore(tmp_path), simulation=True), confirm=lambda *_: True)
    try:
        app.show_page("Market Watch")
        app.update()
        assert app.overlay_menu.winfo_manager() == "place"
        app.show_page("Profiles & Preferences")
        app.update()
        assert app.overlay_menu.winfo_manager() == ""
    finally:
        app.close()
