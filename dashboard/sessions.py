"""General forex trading sessions with daylight saving handled by the IANA time zone database.

These are the customary local business hours, not any broker's hours for a particular instrument.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import NamedTuple, Tuple
from zoneinfo import ZoneInfo


class Session(NamedTuple):
    name: str
    zone: str
    opens: time
    closes: time


SESSIONS: Tuple[Session, ...] = (
    Session("Sydney", "Australia/Sydney", time(7), time(16)),
    Session("Tokyo", "Asia/Tokyo", time(9), time(18)),
    Session("London", "Europe/London", time(8), time(17)),
    Session("New York", "America/New_York", time(8), time(17)),
)


class Status(NamedTuple):
    name: str
    is_open: bool
    changes_at: datetime  # UTC: the close when open, otherwise the next open
    local: datetime


def _window(session: Session, day) -> Tuple[datetime, datetime]:
    zone = ZoneInfo(session.zone)
    return (datetime.combine(day, session.opens, zone).astimezone(timezone.utc),
            datetime.combine(day, session.closes, zone).astimezone(timezone.utc))


def status(session: Session, now: datetime) -> Status:
    """`now` must be timezone-aware. Weekends (local to the session) are closed."""
    local = now.astimezone(ZoneInfo(session.zone))
    for offset in range(-1, 8):
        day = local.date() + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        opens, closes = _window(session, day)
        if now < opens:
            return Status(session.name, False, opens, local)
        if now < closes:
            return Status(session.name, True, closes, local)
    raise AssertionError("no session within a week")


def sessions_open(now: datetime) -> Tuple[str, ...]:
    return tuple(s.name for s in SESSIONS if status(s, now).is_open)
