from datetime import UTC, datetime
from functools import partial
import json
import sqlite3

import httpx

from probe_sources import probe_rss, probe_status, save_checks


def test_rss_uses_parsed_utc_timestamp_and_reports_incomplete_items():
    rss = b"""
        <rss><channel>
            <item><title>Release</title><link>https://example.com/release</link>
                <pubDate>Mon, 30 Nov 2026 19:10:00 +0800</pubDate></item>
            <item><title>Earlier release</title><link>https://example.com/earlier</link>
                <pubDate>Mon, 30 Nov 2026 10:00:00 GMT</pubDate></item>
            <item><title>Incomplete entry</title></item>
        </channel></rss>
    """
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=rss))
    with httpx.Client(transport=transport) as client:
        details = probe_rss(client, "https://example.com/feed")

    assert details == {
        "entries": 3,
        "dated_entries": 2,
        "latest_published_at": "2026-11-30T11:10:00+00:00",
    }
    assert probe_status(details) == "partial"


def test_market_status_retains_working_samples():
    error = {"error": "Missing sample"}
    quotes = {"US": {"price": 100}, "HK": error, "CN": error}
    daily_bars = {"US": error, "HK": error, "CN": error}
    assert probe_status({"quotes": quotes, "daily_bars": daily_bars}) == "partial"
    quotes["US"] = error
    assert probe_status({"quotes": quotes, "daily_bars": daily_bars}) == "error"


def test_persist_results_from_repeated_checks(tmp_path):
    db = tmp_path / "data" / "radar.sqlite3"
    saved_at = datetime(2026, 12, 2, tzinfo=UTC).isoformat()
    check = {
        "source": "federal_reserve",
        "status": "ok",
        "duration_ms": 100,
        "detail": {"entries": 15, "dated_entries": 15},
    }
    persist = partial(save_checks, db, saved_at)
    persist([check])
    persist([check])

    connection = sqlite3.connect(db)
    try:
        rows = connection.execute("SELECT source, status, detail_json FROM source_checks").fetchall()
    finally:
        connection.close()

    assert len(rows) == 2
    assert rows[0][:2] == (check["source"], check["status"])
    assert json.loads(rows[0][2]) == check["detail"]
