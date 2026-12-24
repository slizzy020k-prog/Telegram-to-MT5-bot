"""Plain-language configuration checks. Reads settings; changes nothing and never returns a secret."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import List, Optional

from dashboard import market as md
from dashboard.settings_store import FIELDS, PLACEHOLDERS, SettingsStore, _CHANNEL_RE, validate

OK, WARN, FAIL = "ok", "warning", "error"


@dataclass(frozen=True)
class Issue:
    level: str
    title: str
    fix: str


def account_check(store: SettingsStore, account: Optional[md.Account]) -> Issue:
    """Does the terminal's account match the configured one? Display only; the engine's preflight still decides."""
    login, server = store.get("MT5_LOGIN"), store.get("MT5_SERVER")
    if not login:
        return Issue(WARN, "MT5 account unverified: MT5_LOGIN is not set",
                     "Enter your account number. Live trading stays halted without it.")
    if account is None:
        return Issue(WARN, "MT5 account not checked yet", "Press Test connection with MetaTrader 5 open.")
    if account.login != login or (server and account.server != server):
        return Issue(FAIL, "MT5 account does not match the saved login/server",
                     "Sign MT5 into the saved account, or correct the saved values.")
    return Issue(OK, "MT5 account matches the saved login" + (" and server" if server else ""), "")


def config_issues(store: SettingsStore, session_exists: bool, market: md.MarketSnapshot) -> List[Issue]:
    issues: List[Issue] = []
    api_id, api_hash = store.get("TELEGRAM_API_ID"), store.get("TELEGRAM_API_HASH")
    for label, key, value in (("API ID", "TELEGRAM_API_ID", api_id), ("API Hash", "TELEGRAM_API_HASH", api_hash)):
        if not value:
            issues.append(Issue(FAIL, f"Telegram {label} is missing", "Get it at my.telegram.org and save it here."))
        elif value in PLACEHOLDERS[key]:
            issues.append(Issue(FAIL, f"Telegram {label} is still the example value",
                                "Replace it with your own from my.telegram.org."))
    raw = store.get("CHANNEL_IDS")
    channels = store.channel_ids()
    if not channels:
        issues.append(Issue(FAIL, "No channels configured", "Add a channel on Channels & Groups."))
    elif raw.strip() in PLACEHOLDERS["CHANNEL_IDS"]:
        issues.append(Issue(FAIL, "Channel list is still the example value", "Add your real channel ID."))
    elif not all(_CHANNEL_RE.match(c) for c in channels):
        issues.append(Issue(FAIL, "A channel ID is not valid", "Use -100… numbers or @username."))
    if not session_exists:
        issues.append(Issue(WARN, "No Telegram session file", "Press Connect Telegram and enter the code."))
    login = store.get("MT5_LOGIN")
    if not login or login in PLACEHOLDERS["MT5_LOGIN"]:
        issues.append(Issue(FAIL if not store.is_dry_run() else WARN, "MT5 login is missing",
                            "Enter your MT5 account number."))
    else:
        check = account_check(store, market.account)
        if check.level != OK:
            issues.append(check)
    values = store.values()
    for key, field in FIELDS.items():
        if field.kind == "symbol" and validate({key: values[key]})[1]:
            issues.append(Issue(FAIL, f"Symbol mapping for {field.label} is not valid", "Fix it on Symbol Mapping."))
    if not market.simulated and market.link == md.CONNECTED:
        for quote in market.quotes:
            if quote.status == md.UNAVAILABLE:
                issues.append(Issue(WARN, f"{quote.key}: broker does not offer {quote.symbol or quote.key}",
                                    "Use Discover on Symbol Mapping."))
    return issues


def classify(message: str) -> str:
    """Which connection a log line is about."""
    text = message.lower()
    if "telegram" in text or "telethon" in text or "channel" in text:
        return "Telegram"
    if "market data" in text or "tick" in text or "price feed" in text:
        return "Market data"
    if "mt5" in text or "metatrader" in text or "broker" in text or "order" in text:
        return "MT5"
    return "Engine"


def uptime(started: float) -> str:
    seconds = int(time.time() - started)
    return f"{seconds // 3600:d}h {seconds % 3600 // 60:02d}m {seconds % 60:02d}s"
