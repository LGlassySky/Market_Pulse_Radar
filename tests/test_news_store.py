import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from news_store import NewsItem, ingest_news, list_events


PUB = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
TITLE = "Federal Reserve releases its latest monetary policy decision"


def test_groups_cross_source_coverage_and_keeps_original_links(tmp_path):
    db = tmp_path / "data" / "radar.sqlite3"
    first_url = "https://EXAMPLE.org:443/policy?story=42&lang=en&utm_source=rss#latest"
    second_url = "https://reports.example.net/policy/42"
    first = NewsItem("Federal Reserve", TITLE, first_url, published_at=PUB)
    second = NewsItem(
        "News service", "  FEDERAL  RESERVE releases its latest monetary policy decision  ",
        second_url, published_at=PUB + timedelta(minutes=15),
    )
    retry = NewsItem(
        "federal reserve", TITLE, "https://example.org/policy?fbclid=abcd&lang=en&story=42",
        published_at=PUB,
    )

    counts = ingest_news(db, iter([first, second, retry]))
    duplicate_counts = ingest_news(db, [first, second])

    assert counts == {"received": 3, "created_events": 1, "added_sources": 2, "already_seen": 1}
    assert duplicate_counts == {"received": 2, "created_events": 0, "added_sources": 0, "already_seen": 2}
    (event,) = list_events(db, 10)
    assert event["title"] == TITLE
    assert datetime.fromisoformat(event["published_at"]) == PUB
    assert [(source["source"], source["url"]) for source in event["sources"]] == [
        ("Federal Reserve", first_url), ("News service", second_url),
    ]
    assert all(source["received_at"].endswith("+00:00") for source in event["sources"])


def test_preserves_business_query_and_keeps_sources_sharing_same_url(tmp_path):
    db = tmp_path / "radar.sqlite3"
    items = [
        NewsItem("feed 1", "Market update", "https://example.org/item?id=19"),
        NewsItem("feed 2", "Market bulletin", "https://example.org/item?id=19&utm_medium=rss"),
        NewsItem("feed 1", "Market update", "https://example.org/item?id=29"),
    ]

    counts = ingest_news(db, items)

    assert counts == {"received": 3, "created_events": 2, "added_sources": 3, "already_seen": 0}
    newest, older = list_events(db, 10)
    assert newest["sources"][0]["url"].endswith("id=29")
    assert [source["url"] for source in older["sources"]] == [item.url for item in items[:2]]


def test_matches_equivalent_body_across_feeds(tmp_path):
    db = tmp_path / "radar.sqlite3"
    body = "The central bank published a detailed policy statement following its December meeting."
    reports = [
        NewsItem("feed 1", TITLE, "https://example.org/bulletin/1", body, PUB),
        NewsItem(
            "feed 2", "December monetary policy guidance", "https://example.org/bulletin/2",
            f" {body.upper()} ", PUB + timedelta(minutes=10),
        ),
    ]

    assert ingest_news(db, reports)["created_events"] == 1
    (event,) = list_events(db, 10)
    assert [source["url"] for source in event["sources"]] == [report.url for report in reports]


@pytest.mark.parametrize(
    ("title", "other_title", "first_body", "second_body", "second_time"),
    [
        (TITLE, TITLE, "", "", PUB + timedelta(hours=6, seconds=1)),
        (TITLE, TITLE, "", "", None),
        ("快讯", "快讯", "", "", PUB),
        ("Inflation estimate rose 1.5% this quarter", "Inflation estimate rose 15% this quarter", "", "", PUB),
        (
            TITLE, TITLE,
            "The monetary policy committee voted to raise its benchmark rate by 25 basis points.",
            "The monetary policy committee voted to lower its benchmark rate by 25 basis points.",
            PUB,
        ),
    ],
)
def test_keeps_repeated_or_conflicting_headlines_separate(
    tmp_path, title, other_title, first_body, second_body, second_time,
):
    db = tmp_path / "radar.sqlite3"
    reports = [
        NewsItem("feed 1", title, "https://news.example.org/1", first_body, PUB),
        NewsItem("feed 2", other_title, "https://news.example.org/2", second_body, second_time),
    ]

    assert ingest_news(db, reports)["created_events"] == 2
    assert len(list_events(db, 10)) == 2


def test_repeated_unlinked_report_is_idempotent_with_equivalent_time(tmp_path):
    db = tmp_path / "radar.sqlite3"
    asia = timezone(timedelta(hours=8))
    item = NewsItem("feed", TITLE, body="One brief release.", published_at=PUB)
    retry = NewsItem("feed", TITLE, body="One brief release.", published_at=PUB.astimezone(asia))

    assert ingest_news(db, [item, retry])["already_seen"] == 1
    assert list_events(db, 1)[0]["sources"][0]["url"] is None


def test_keeps_reports_with_different_links_from_same_feed_separate(tmp_path):
    db = tmp_path / "radar.sqlite3"
    reports = [
        NewsItem("feed", TITLE, "https://example.org/item/1", published_at=PUB),
        NewsItem("feed", TITLE, "https://example.org/item/2", published_at=PUB + timedelta(minutes=10)),
    ]

    assert ingest_news(db, reports)["created_events"] == 2


def test_rejects_invalid_explicit_url_without_writing_batch(tmp_path):
    db = tmp_path / "radar.sqlite3"
    good = NewsItem("feed", TITLE, "https://example.org/item/1", published_at=PUB)
    bad = NewsItem("feed", TITLE, "ftp://example.org/item/1", published_at=PUB)

    with pytest.raises(ValueError, match=r"absolute http\(s\)"):
        ingest_news(db, [good, bad])
    assert list_events(db, 10) == []


def test_existing_source_checks_are_preserved_and_event_limit_applies(tmp_path):
    db = tmp_path / "radar.sqlite3"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("CREATE TABLE source_checks (source TEXT NOT NULL)")
        connection.execute("INSERT INTO source_checks (source) VALUES ('prior check')")

    assert list_events(db, 10) == []
    newer = NewsItem("feed", "Morning market summary", published_at=PUB)
    older = NewsItem("feed", "Previous market summary", published_at=PUB - timedelta(days=1))
    ingest_news(db, [newer, older])

    assert [event["title"] for event in list_events(db, 1)] == [newer.title]
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT source FROM source_checks").fetchall() == [("prior check",)]


def test_concurrent_ingestion_creates_one_event_and_one_report(tmp_path):
    db = tmp_path / "radar.sqlite3"
    item = NewsItem("feed", TITLE, "https://example.org/news/31", published_at=PUB)
    ready = Barrier(2, timeout=5)

    def ingest():
        ready.wait()
        return ingest_news(db, [item])

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(ingest) for _ in range(2)]
        results = [job.result(timeout=10) for job in jobs]

    assert sum(result["created_events"] for result in results) == 1
    assert sum(result["added_sources"] for result in results) == 1
    assert sum(result["already_seen"] for result in results) == 1
    (event,) = list_events(db, 10)
    assert len(event["sources"]) == 1
