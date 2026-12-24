"""Economic calendar, news and informational alerts from official calendars and publishers' RSS feeds.

Nothing here touches trading. Nothing is invented: a value a source does not give stays empty.
The impact rating is this app's own rule of thumb based on the release name, and is labelled so.
"""

from __future__ import annotations

import csv
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from dashboard.sessions import SESSIONS, status

USER_AGENT = "TelegramMT5Copier/1.0 (desktop feed reader)"
MAX_BYTES = 4_000_000
CALENDAR_REFRESH, NEWS_REFRESH, RETRY = 6 * 3600, 10 * 60, 5 * 60


@dataclass(frozen=True)
class Event:
    at: float
    name: str
    currency: str
    country: str
    impact: str  # High, Medium, Low
    source: str
    link: str = ""
    previous: str = ""
    forecast: str = ""
    actual: str = ""
    all_day: bool = False

    @property
    def id(self) -> str:
        return f"{self.currency}|{self.name}|{int(self.at)}"

    def released(self, now: float) -> bool:
        return now >= self.at


@dataclass(frozen=True)
class Article:
    at: Optional[float]
    title: str
    source: str
    link: str
    summary: str
    category: str

    @property
    def id(self) -> str:
        return hashlib.sha1((self.link or self.title).encode("utf-8", "replace")).hexdigest()


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    kind: str  # "ics", "fomc" or "rss"
    currency: str = ""
    country: str = ""


CALENDARS: Tuple[Source, ...] = (
    Source("US Federal Reserve (FOMC)", "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm", "fomc",
           "USD", "United States"),
    Source("US Bureau of Economic Analysis", "https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics",
           "ics", "USD", "United States"),
    Source("UK Office for National Statistics", "https://www.ons.gov.uk/calendar/releasecalendar", "ics", "GBP",
           "United Kingdom"),
)
FEEDS: Tuple[Source, ...] = (
    Source("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml", "rss"),
    Source("US BEA", "https://apps.bea.gov/rss/rss.xml", "rss"),
    Source("European Central Bank", "https://www.ecb.europa.eu/rss/press.html", "rss"),
    Source("Bank of England", "https://www.bankofengland.co.uk/rss/news", "rss"),
    Source("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", "rss"),
    Source("CNBC Markets", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
           "rss"),
    Source("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories", "rss"),
)

CATEGORIES = (
    ("Gold", r"\bgold\b|bullion|precious metal|xau"),
    ("Bitcoin", r"bitcoin|\bbtc\b|crypto"),
    ("Dow Jones", r"\bdow\b|djia|dow jones|wall street"),
    ("Federal Reserve", r"federal reserve|\bfomc\b|\bfed\b|powell"),
    ("Interest rates", r"interest rate|rate cut|rate hike|bank rate|monetary policy|yield"),
    ("Inflation", r"inflation|\bcpi\b|\bpce\b|consumer price|producer price"),
    ("Employment", r"employment|unemployment|payroll|jobless|labou?r market|\bjobs\b"),
    ("Geopolitics", r"\bwar\b|sanction|tariff|geopolit|ceasefire|missile|election|trade talks"),
    ("US economy", r"\bgdp\b|gross domestic|u\.s\. econom|us econom|retail sales|trade deficit|personal income"),
)
NEWS_CATEGORIES = tuple(name for name, _ in CATEGORIES) + ("Markets",)
_HIGH = (r"fomc|rate decision|bank rate", r"gross domestic product.*advance", r"personal income and outlays",
         r"consumer price (inflation|index)", r"employment situation|non-?farm", r"labour market overview",
         r"^uk labour market", r"gdp first quarterly estimate")
_MEDIUM = (r"gross domestic product|\bgdp\b", r"international trade", r"retail sales", r"producer price",
           r"labour|employment|unemployment|earnings", r"inflation|price index", r"balance of payments",
           r"index of (production|services)")


def impact_of(name: str) -> str:
    text = name.lower()
    if re.search(r"(state|county|metro|area|industry|regional)\b", text) and "gross domestic product and" not in text:
        if "by state" in text or "by county" in text or "by metropolitan" in text or "by industry" in text:
            return "Low"
    if any(re.search(p, text) for p in _HIGH):
        return "High"
    return "Medium" if any(re.search(p, text) for p in _MEDIUM) else "Low"


def relevant_to(event: Event) -> str:
    """Which monitored instruments an event usually matters for. A general guide, not a prediction."""
    if event.currency == "USD":
        return "XAUUSD · DJ30 · BTCUSD · BTCXAU"
    return "GBP account values" if event.currency == "GBP" else "—"


def category_of(title: str, summary: str) -> str:
    for text in (title.lower(), summary.lower()):
        for name, pattern in CATEGORIES:
            if re.search(pattern, text):
                return name
    return "Markets"


# -- parsing --------------------------------------------------------------------
def clean(text: str, limit: int = 400) -> str:
    text = html.unescape(re.sub(r"<[^>]*>", " ", html.unescape(text or "")))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def safe_link(url: str) -> str:
    url = (url or "").strip()
    return url if url.lower().startswith("https://") and " " not in url else ""


def parse_rss(data: bytes, source: str) -> List[Article]:
    if b"<!DOCTYPE" in data[:4000] or b"<!ENTITY" in data[:20000]:
        raise ValueError("feed declares XML entities")
    root = ET.fromstring(data)
    articles = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        fields: Dict[str, str] = {}
        for child in item:
            name = child.tag.rsplit("}", 1)[-1].lower()
            value = child.text or child.get("href") or ""
            fields.setdefault(name, value)
        title = clean(fields.get("title", ""), 220)
        if not title:
            continue
        raw = fields.get("pubdate") or fields.get("published") or fields.get("updated") or fields.get("date") or ""
        try:
            stamp = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            try:
                stamp = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            except ValueError:
                stamp = None
        if stamp is not None and stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        summary = clean(fields.get("description") or fields.get("summary") or "")
        link = safe_link(fields.get("link", "")) or safe_link(fields.get("guid", ""))
        articles.append(Article(stamp.timestamp() if stamp else None, title, source, link, summary,
                                category_of(title, summary)))
    return articles


def parse_ics(data: bytes, source: Source) -> List[Event]:
    lines: List[str] = []
    for line in data.decode("utf-8-sig", "replace").splitlines():
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    events, current = [], None
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT" and current is not None:
            name = current.get("SUMMARY", "").replace("\\,", ",").replace("\\;", ";").replace("\\n", " ").strip()
            start = current.get("DTSTART", "")
            try:
                if len(start) == 8:
                    stamp = datetime.strptime(start, "%Y%m%d").replace(tzinfo=timezone.utc)
                else:
                    stamp = datetime.strptime(start.rstrip("Z"), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                stamp = None
            if name and stamp and current.get("STATUS", "").upper() != "CANCELLED":
                events.append(Event(stamp.timestamp(), name[:200], source.currency, source.country, impact_of(name),
                                    source.name, safe_link(source.url), all_day=len(start) == 8))
            current = None
        elif current is not None and ":" in line:
            key, value = line.split(":", 1)
            current[key.split(";")[0]] = value
    return events


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def parse_fomc(data: bytes, source: Source) -> List[Event]:
    """Scheduled meetings from the Federal Reserve's page: the statement is due 14:00 New York time."""
    text = data.decode("utf-8-sig", "replace")
    parts = re.split(r"(20\d\d) FOMC Meetings", text)
    zone = ZoneInfo("America/New_York")
    events = []
    for year, block in zip(parts[1::2], parts[2::2]):
        for month, days in re.findall(
                r'fomc-meeting__month[^>]*>\s*<strong>([A-Za-z/]+)</strong>.*?fomc-meeting__date[^>]*>([^<]+)<',
                block, re.S):
            numbers = re.findall(r"\d+", days)
            if not numbers or "unscheduled" in days or "notation" in days:
                continue
            name = month.split("/")[-1].lower()[:3]
            try:
                stamp = datetime(int(year), _MONTHS.index(name) + 1, int(numbers[-1]), 14, tzinfo=zone)
            except ValueError:
                continue
            events.append(Event(stamp.timestamp(), "FOMC interest rate decision", "USD", source.country, "High",
                                source.name, source.url))
    if not events:
        raise ValueError("no meetings found: the page layout may have changed")
    return events


IMPORT_FIELDS = ("time_utc", "currency", "country", "event", "impact", "previous", "forecast", "actual", "source")


def parse_import(path: Path) -> List[Event]:
    """Your own licensed calendar data as CSV. Rows that cannot be read are rejected with their number."""
    events = []
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = {"time_utc", "currency", "event"} - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"missing column(s): {', '.join(sorted(missing))}")
        for number, row in enumerate(reader, start=2):
            row = {k: (v or "").strip() for k, v in row.items() if k}
            try:
                stamp = datetime.fromisoformat(row["time_utc"].replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(f"row {number}: time_utc must look like 2027-01-08T13:30:00Z") from None
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            impact = row.get("impact", "").title()
            events.append(Event(stamp.timestamp(), row["event"][:200], row["currency"].upper()[:5],
                                row.get("country", ""), impact if impact in ("High", "Medium", "Low") else
                                impact_of(row["event"]), row.get("source") or "Imported file", "",
                                row.get("previous", ""), row.get("forecast", ""), row.get("actual", "")))
    return events


def filter_events(events: Sequence[Event], now: float, when: str = "This week", impacts=("High", "Medium", "Low"),
                  currency: str = "All") -> List[Event]:
    today = datetime.fromtimestamp(now).date()
    monday = today - timedelta(days=today.weekday())

    def day_ok(e: Event) -> bool:
        day = datetime.fromtimestamp(e.at).date()
        if when == "Today":
            return day == today
        if when == "Tomorrow":
            return day == today + timedelta(days=1)
        if when == "This week":
            return monday <= day <= monday + timedelta(days=6)
        return day >= today and day <= today + timedelta(days=60)  # "Next 60 days"

    return sorted((e for e in events if day_ok(e) and e.impact in impacts
                   and (currency == "All" or e.currency == currency)), key=lambda e: (e.at, e.name))


# -- fetching -------------------------------------------------------------------
def download(url: str, timeout: float = 15.0) -> bytes:
    if not url.lower().startswith("https://"):
        raise ValueError("only https addresses are read")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https only
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("response is too large")
    return data


ALERTS = {
    "high_impact": "High-impact events, 15 minutes before",
    "rate_decisions": "Interest rate decisions, 1 hour before",
    "releases": "Major releases, when they are due",
    "sessions": "Trading session openings",
    "news": "News about gold, Bitcoin, Dow Jones or the Fed",
}
_NEWS_ALERT = ("Gold", "Bitcoin", "Dow Jones", "Federal Reserve")


class MarketIntel:
    """Fetches on a background thread, keeps the last good copy on disk, and raises informational alerts."""

    def __init__(self, data_dir: Path, fetch: Optional[Callable[[str], bytes]] = None,
                 clock: Callable[[], float] = time.time):
        self.data_dir = Path(data_dir)
        self.offline = fetch is None and os.getenv("COPIER_OFFLINE") == "1"
        self._fetch = fetch or download
        self._clock = clock
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self.events: Dict[str, List[Event]] = {}
        self.articles: Dict[str, List[Article]] = {}
        self.fetched: Dict[str, float] = {}
        self.errors: Dict[str, str] = {}
        self._tried: Dict[str, float] = {}
        self.version = 0
        self.alerts = {name: False for name in ALERTS}
        self.disabled: set = set()
        self._alerted: set = set()
        self._sessions_open: Optional[set] = None
        self._news_seen: Optional[set] = None
        self._load()

    # -- persistence ----------------------------------------------------------
    def _load(self) -> None:
        try:
            saved = json.loads((self.data_dir / "market_intel_settings.json").read_text(encoding="utf-8"))
            self.alerts.update({k: bool(v) for k, v in saved.get("alerts", {}).items() if k in ALERTS})
            self.disabled = set(saved.get("disabled", []))
        except (OSError, ValueError, AttributeError):
            pass
        try:
            cache = json.loads((self.data_dir / "market_intel_cache.json").read_text(encoding="utf-8"))
            self.events = {k: [Event(**e) for e in v] for k, v in cache["events"].items()}
            self.articles = {k: [Article(**a) for a in v] for k, v in cache["articles"].items()}
            self.fetched = dict(cache["fetched"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def _write(self, name: str, content: dict) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            temp = self.data_dir / f"{name}.tmp"
            temp.write_text(json.dumps(content), encoding="utf-8")
            temp.replace(self.data_dir / name)
        except OSError as exc:
            self.errors["Storage"] = str(exc)

    def save_settings(self) -> None:
        self._write("market_intel_settings.json", {"alerts": self.alerts, "disabled": sorted(self.disabled)})

    # -- refresh ----------------------------------------------------------------
    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def due(self, force: bool = False) -> List[Source]:
        now = self._clock()
        due = []
        for source, every in [(s, CALENDAR_REFRESH) for s in CALENDARS] + [(s, NEWS_REFRESH) for s in FEEDS]:
            if source.name in self.disabled:
                continue
            tried = self._tried.get(source.name, 0.0)
            if force:
                if now - tried >= 30:  # a button mashed repeatedly must not hammer the publisher
                    due.append(source)
            elif now - self.fetched.get(source.name, 0.0) >= every and now - tried >= RETRY:
                due.append(source)
        return due

    def refresh(self, force: bool = False) -> bool:
        """Start a background refresh if anything is due. Returns False when nothing was started."""
        if self.offline or self.busy:
            return False
        sources = self.due(force)
        if not sources:
            return False
        for source in sources:
            self._tried[source.name] = self._clock()
        self._thread = threading.Thread(target=self.fetch_all, args=(sources,), name="market-intel", daemon=True)
        self._thread.start()
        return True

    def fetch_all(self, sources: Sequence[Source]) -> None:
        for source in sources:
            try:
                data = self._fetch(source.url)
                if source.kind == "rss":
                    items = parse_rss(data, source.name)[:60]
                elif source.kind == "ics":
                    horizon = self._clock() - 7 * 86400
                    items = [e for e in parse_ics(data, source) if e.at >= horizon][:600]
                else:
                    items = parse_fomc(data, source)
                with self._lock:
                    (self.articles if source.kind == "rss" else self.events)[source.name] = items
                    self.fetched[source.name] = self._clock()
                    self.errors.pop(source.name, None)
            except Exception as exc:  # one bad source never affects the others
                with self._lock:
                    self.errors[source.name] = f"{type(exc).__name__}: {exc}"[:160]
            self.version += 1
        with self._lock:
            cache = {"events": {k: [asdict(e) for e in v] for k, v in self.events.items()},
                     "articles": {k: [asdict(a) for a in v] for k, v in self.articles.items()},
                     "fetched": dict(self.fetched)}
        self._write("market_intel_cache.json", cache)

    def import_calendar(self, path: str) -> int:
        events = parse_import(Path(path))
        with self._lock:
            self.events["Imported file"] = events
            self.fetched["Imported file"] = self._clock()
        self.version += 1
        self.fetch_all(())
        return len(events)

    def all_events(self) -> List[Event]:
        with self._lock:
            merged = {e.id: e for name, group in self.events.items() if name not in self.disabled for e in group}
        return sorted(merged.values(), key=lambda e: e.at)

    def all_articles(self) -> List[Article]:
        with self._lock:
            merged = {a.id: a for name, group in self.articles.items() if name not in self.disabled for a in group}
        return sorted(merged.values(), key=lambda a: -(a.at or 0))

    # -- alerts (information only) -----------------------------------------------
    def due_alerts(self) -> List[str]:
        now = self._clock()
        messages = []

        def once(key: str, text: str) -> None:
            if key not in self._alerted:
                self._alerted.add(key)
                messages.append(text)

        for e in self.all_events():
            wait = e.at - now
            if e.all_day or e.impact != "High" or wait > 3600 or wait < -300:
                continue
            clock = time.strftime("%H:%M", time.localtime(e.at))
            if self.alerts["rate_decisions"] and "rate decision" in e.name.lower() and 0 < wait <= 3600:
                once("rate:" + e.id, f"{e.currency} {e.name} at {clock}")
            if self.alerts["high_impact"] and 0 < wait <= 900:
                once("soon:" + e.id, f"High impact in {max(1, int(wait // 60))} min: {e.currency} {e.name}")
            if self.alerts["releases"] and -300 <= wait <= 0:
                once("due:" + e.id, f"Due now: {e.currency} {e.name}")

        at = datetime.fromtimestamp(now, timezone.utc)
        open_now = {s.name for s in SESSIONS if status(s, at).is_open}
        if self.alerts["sessions"] and self._sessions_open is not None:
            messages += [f"{name} session opened" for name in sorted(open_now - self._sessions_open)]
        self._sessions_open = open_now

        articles = self.all_articles()
        ids = {a.id for a in articles}
        if self._news_seen is not None and self.alerts["news"]:
            fresh = [a for a in articles if a.id not in self._news_seen and a.category in _NEWS_ALERT
                     and a.at and now - a.at < 3600]
            messages += [f"{a.source}: {a.title}" for a in fresh[:2]]
        if ids:  # the first load is old news, not an alert
            self._news_seen = ids | (self._news_seen or set())
        return messages
