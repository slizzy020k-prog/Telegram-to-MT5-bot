"""Calendar and feed parsing, alerts and source failures, from fixed samples. No network."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from dashboard import market_intel as mi

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Gold climbs as yields fall</title><link>https://example.org/a</link>
<pubDate>Thu, 24 Dec 2026 10:00:00 GMT</pubDate><description>&lt;p&gt;Bullion &amp;amp; more&lt;/p&gt;</description></item>
<item><title>Plain item</title><link>javascript:alert(1)</link></item></channel></rss>"""
ICS = (b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Gross Domestic Product\\, 4th Quarter (Advance Estima\r\n te)\r\n"
       b"DTSTART;VALUE=DATE-TIME:20270128T133000Z\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:Cancelled thing\r\n"
       b"DTSTART:20270129T133000Z\r\nSTATUS:CANCELLED\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
FOMC = b"""<h4>2027 FOMC Meetings</h4><div class="fomc-meeting__month x"><strong>January</strong></div>
<div class="fomc-meeting__date y">26-27</div><div class="fomc-meeting__month x"><strong>Apr/May</strong></div>
<div class="fomc-meeting__date y">30-1*</div>"""
US = mi.Source("Src", "https://example.org/c", "ics", "USD", "United States")


def stamp(*args):
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def test_rss_is_cleaned_categorised_and_only_https_links_are_kept():
    gold, plain = mi.parse_rss(RSS, "Feed")
    assert (gold.category, gold.summary, gold.at) == ("Gold", "Bullion & more", stamp(2026, 12, 24, 10))
    assert plain.link == "" and plain.at is None
    with pytest.raises(ValueError):
        mi.parse_rss(b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>', "Bad")


def test_calendar_formats():
    (gdp,) = mi.parse_ics(ICS, US)
    assert gdp.name == "Gross Domestic Product, 4th Quarter (Advance Estimate)"
    assert (gdp.at, gdp.impact, gdp.actual, gdp.forecast) == (stamp(2027, 1, 28, 13, 30), "High", "", "")
    first, second = mi.parse_fomc(FOMC, US)
    assert first.at == stamp(2027, 1, 27, 19)  # 14:00 New York, winter
    assert second.at == stamp(2027, 5, 1, 18)  # summer time
    with pytest.raises(ValueError):
        mi.parse_fomc(b"<html></html>", US)


def test_user_import_needs_readable_rows(tmp_path):
    path = tmp_path / "c.csv"
    path.write_text("time_utc,currency,event,impact,previous,forecast,actual\n"
                    "2027-01-08T13:30:00Z,usd,Employment Situation,high,200K,180K,\n")
    (event,) = mi.parse_import(path)
    assert (event.currency, event.impact, event.previous, event.forecast, event.actual) == (
        "USD", "High", "200K", "180K", "")
    path.write_text("time_utc,currency,event\nsoon,USD,X\n")
    with pytest.raises(ValueError, match="row 2"):
        mi.parse_import(path)


def intel(tmp_path, now, pages):
    def fetch(url):
        if url not in pages:
            raise OSError("offline")
        return pages[url]

    return mi.MarketIntel(tmp_path, fetch, lambda: now[0])


def test_one_failed_source_keeps_the_others_and_the_cache_survives_restart(tmp_path):
    now = [stamp(2026, 12, 24, 10)]
    pages = {mi.CALENDARS[1].url: ICS, mi.FEEDS[0].url: RSS}
    first = intel(tmp_path, now, pages)
    first.fetch_all(first.due())
    assert len(first.all_events()) == 1 and len(first.all_articles()) == 2
    assert "US Federal Reserve (FOMC)" in first.errors
    second = intel(tmp_path, now, {})
    assert len(second.all_events()) == 1 and len(second.all_articles()) == 2
    second.fetch_all(second.due(force=True))
    assert len(second.all_events()) == 1  # last good copy kept


def test_alerts_are_off_by_default_and_fire_once(tmp_path):
    now = [stamp(2027, 1, 28, 13, 20)]
    source = intel(tmp_path, now, {mi.CALENDARS[1].url: ICS})
    source.fetch_all([mi.CALENDARS[1]])
    assert source.due_alerts() == []
    source.alerts["high_impact"] = True
    assert source.due_alerts() == ["High impact in 10 min: USD Gross Domestic Product, 4th Quarter (Advance Estimate)"]
    assert source.due_alerts() == []


def test_disabled_sources_are_not_fetched_or_shown(tmp_path):
    source = intel(tmp_path, [1_800_000_000.0], {})
    source.disabled = {s.name for s in (*mi.CALENDARS, *mi.FEEDS)}
    source.save_settings()
    assert source.due(force=True) == [] and intel(tmp_path, [0.0], {}).disabled == source.disabled


def test_offline_switch_stops_all_network_use(tmp_path):
    assert mi.MarketIntel(tmp_path).offline and mi.MarketIntel(tmp_path).refresh(force=True) is False


def test_only_https_is_downloaded():
    with pytest.raises(ValueError):
        mi.download("file:///etc/passwd")
