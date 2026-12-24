"""Timestamped, checksummed backups. Credentials and Telegram sessions are never included."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Dict, List, Tuple

from dashboard.settings_store import SettingsStore

SETTINGS = ("dashboard_config.json", "strategy_profiles.json", "broker_profiles.json", "market_intel_settings.json")
JOURNAL = ("trades_ledger.jsonl", "equity_history.jsonl", "audit.db")
STATE = ("signals_state.json", "us30_channel_state.json", "skipped_signals.json")
_SECRET = re.compile(r"(?i)password|hash|token|secret|api_?key|api_id|phone|session|2fa")
_PROFILE_FILE = re.compile(r"^profiles/[a-z0-9-]+/(signals_state\.json|trades_ledger\.jsonl)$|"
                           r"^profiles/us30/[a-z0-9-]+\.json$")
MAX_TOTAL = 500_000_000


def public_env(text: str) -> str:
    """.env without any line that could be a credential."""
    kept = []
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        if "=" in line and not line.lstrip().startswith("#") and not _SECRET.search(key):
            kept.append(line)
    return "\n".join(kept) + "\n"


def _kind(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    if name == "env.settings" or name in SETTINGS:
        return "settings"
    if name in JOURNAL or name.endswith("trades_ledger.jsonl"):
        return "journal"
    return "state" if base in STATE or name.startswith("profiles/") else ""


def create(store: SettingsStore, folder: Path = None) -> Path:
    data = store.data_dir
    folder = Path(folder or data / "backups")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"copier-backup-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    number = 2
    while path.exists():
        path, number = folder / f"copier-backup-{time.strftime('%Y%m%d-%H%M%S')}-{number}.zip", number + 1
    contents: Dict[str, bytes] = {}
    if store.env_path.exists():
        contents["env.settings"] = public_env(store.env_path.read_text(encoding="utf-8")).encode()
    names = [*SETTINGS, *(n for n in (*JOURNAL, *STATE) if n != "audit.db")]
    names += [p.relative_to(data).as_posix() for p in data.glob("profiles/*/*")
              if _PROFILE_FILE.match(p.relative_to(data).as_posix())]
    for name in names:
        source = data / name
        if source.is_file():
            contents[name] = source.read_bytes()
    database = data / "audit.db"
    if database.is_file():  # copied through SQLite so a half-written page cannot be captured
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "audit.db"
            source_db, copy_db = sqlite3.connect(database), sqlite3.connect(copy)
            try:
                source_db.backup(copy_db)
            finally:
                source_db.close()
                copy_db.close()
            contents["audit.db"] = copy.read_bytes()
    manifest = {"kind": "copier-backup", "version": 1, "created": time.time(),
                "files": {name: hashlib.sha256(blob).hexdigest() for name, blob in contents.items()}}
    with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2))
        for name, blob in contents.items():
            archive.writestr(name, blob)
    return path


def verify(path: str) -> Tuple[dict, Dict[str, bytes]]:
    """(manifest, contents) only if every file is expected and matches its checksum."""
    try:
        with zipfile.ZipFile(path) as archive:
            if sum(i.file_size for i in archive.infolist()) > MAX_TOTAL:
                raise ValueError("The backup is unreasonably large.")
            manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("kind") != "copier-backup":
                raise ValueError("This is not a copier backup.")
            listed = manifest["files"]
            if set(archive.namelist()) != {"manifest.json", *listed}:
                raise ValueError("The backup's contents do not match its list.")
            contents = {}
            for name, digest in listed.items():
                if not (_kind(name) and (not name.startswith("profiles/") or _PROFILE_FILE.match(name))):
                    raise ValueError(f"Unexpected file in the backup: {name}")
                blob = archive.read(name)
                if hashlib.sha256(blob).hexdigest() != digest:
                    raise ValueError(f"The backup is damaged: {name} does not match its checksum.")
                contents[name] = blob
    except (zipfile.BadZipFile, KeyError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"The backup cannot be read ({type(exc).__name__}).") from None
    return manifest, contents


def restore(store: SettingsStore, path: str, include_state: bool = False) -> Tuple[List[str], Path]:
    """Restore settings and journal (and state only when asked). Returns (restored, safety backup).

    The caller must have stopped the engine and, for state, confirmed against the broker.
    Current credentials are kept: they are never in a backup.
    """
    _, contents = verify(path)
    safety = create(store)
    data = store.data_dir
    restored = []
    for name, blob in contents.items():
        kind = _kind(name)
        if kind == "state" and not include_state:
            continue
        if name == "env.settings":
            current = store.env_path.read_text(encoding="utf-8") if store.env_path.exists() else ""
            secrets = [line for line in current.splitlines()
                       if "=" in line and _SECRET.search(line.split("=", 1)[0])]
            text = public_env(io.TextIOWrapper(io.BytesIO(blob), encoding="utf-8").read())
            target, blob = store.env_path, (text + "".join(f"{line}\n" for line in secrets)).encode()
        else:
            target = data / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name == "audit.db":
            for extra in ("audit.db-wal", "audit.db-shm"):
                (data / extra).unlink(missing_ok=True)
        temp = target.with_name(target.name + ".restore")
        temp.write_bytes(blob)
        temp.replace(target)
        restored.append(name)
    return restored, safety
