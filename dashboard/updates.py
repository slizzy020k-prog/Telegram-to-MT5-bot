"""Looks for a newer published GitHub release. It never downloads or installs anything."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Callable, NamedTuple

REPOSITORY = "slizzy020k-prog/Telegram-to-MT5-bot"
API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
PAGE = f"https://github.com/{REPOSITORY}/releases"


class Release(NamedTuple):
    message: str
    version: str = ""
    notes: str = ""
    link: str = PAGE
    newer: bool = False


def version_tuple(text: str) -> tuple:
    match = re.match(r"\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(text), re.IGNORECASE)
    return tuple(int(x or 0) for x in match.groups()) if match else ()


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "TelegramMT5Copier",
                                                   "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 - fixed https address
        return response.read(1_000_000)


def check(installed: str, fetch: Callable[[str], bytes] = _download) -> Release:
    try:
        data = json.loads(fetch(API))
        tag = str(data["tag_name"])
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return Release("No published release was found (a private repository also shows this).")
        return Release(f"GitHub refused the check (HTTP {exc.code}).")
    except Exception as exc:
        return Release(f"Could not check for updates: {type(exc).__name__}.")
    latest = version_tuple(tag)
    if data.get("draft") or data.get("prerelease") or not latest:
        return Release("No published release was found.")
    link = str(data.get("html_url") or PAGE)
    if not link.startswith(f"https://github.com/{REPOSITORY}/"):
        link = PAGE
    newer = latest > version_tuple(installed)
    message = f"Version {tag} is available." if newer else f"You have the latest release ({installed})."
    return Release(message, tag, str(data.get("body") or "")[:3000], link, newer)
