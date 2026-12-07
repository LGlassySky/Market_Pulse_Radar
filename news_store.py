"""Store collected news and group reports that refer to the same event."""

import hashlib
import json
import sqlite3
import unicodedata
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


MATCH_WINDOW = timedelta(hours=6)
TRACKING_KEYS = {
    "_hsenc", "_hsmi", "dclid", "fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "msclkid", "ttclid",
}


@dataclass(frozen=True)
class NewsItem:
    source: str
    title: str
    url: str | None = None
    body: str = ""
    published_at: datetime | None = None


def _normalize_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _normalize_url(url: str) -> str | None:
    if "\\" in url or any(character.isspace() or ord(character) < 32 for character in url):
        return None
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not host or parts.username is not None:
        return None

    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != {"http": 80, "https": 443}[parts.scheme]:
        authority = f"{authority}:{port}"
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in TRACKING_KEYS
    ]
    query.sort(key=lambda pair: pair[0])
    return urlunsplit((parts.scheme, authority, parts.path or "/", urlencode(query), ""))


def _utc_text(timestamp: datetime) -> str:
    if timestamp.utcoffset() is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _prepare(item: NewsItem) -> dict:
    title = item.title.strip()
    source = item.source.strip()
    if not title or not source:
        raise ValueError("news item requires a source and title")

    published_at = _utc_text(item.published_at) if item.published_at is not None else None
    original_url = item.url.strip() if item.url is not None else None
    url_key = _normalize_url(original_url) if original_url is not None else None
    if original_url is not None and url_key is None:
        raise ValueError("news URL must be an absolute http(s) address")
    title_text = _normalize_text(title)
    body_text = _normalize_text(item.body)
    item_key = url_key or _fingerprint(json.dumps([title_text, body_text, published_at]))
    return {
        "source": source,
        "source_key": _normalize_text(source),
        "title": title,
        "title_key": _fingerprint(title_text) if len(title_text) >= 12 else None,
        "body": item.body,
        "body_key": _fingerprint(body_text) if len(body_text) >= 40 else None,
        "url": original_url,
        "url_key": url_key,
        "item_key": item_key,
        "published_at": published_at,
    }


def _create_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS news_events (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            created_at TEXT NOT NULL,
            published_at TEXT
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS news_event_sources (
            id INTEGER PRIMARY KEY,
            event_id INTEGER NOT NULL REFERENCES news_events(id),
            source TEXT NOT NULL,
            source_key TEXT NOT NULL,
            title TEXT NOT NULL,
            title_key TEXT,
            body TEXT NOT NULL,
            body_key TEXT,
            url TEXT,
            url_key TEXT,
            item_key TEXT NOT NULL,
            received_at TEXT NOT NULL,
            published_at TEXT,
            UNIQUE(source_key, item_key)
        )"""
    )
    connection.execute("CREATE INDEX IF NOT EXISTS news_sources_by_url ON news_event_sources(url_key)")
    connection.execute("CREATE INDEX IF NOT EXISTS news_sources_by_event ON news_event_sources(event_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS news_events_by_publication ON news_events(published_at)")


def _matching_event(connection: sqlite3.Connection, item: dict) -> int | None:
    if item["url_key"] is not None:
        match = connection.execute(
            "SELECT event_id FROM news_event_sources WHERE url_key = ? LIMIT 1", (item["url_key"],)
        ).fetchone()
        if match is not None:
            return match[0]

    if item["published_at"] is None or (item["title_key"] is None and item["body_key"] is None):
        return None
    published_at = datetime.fromisoformat(item["published_at"])
    matches = connection.execute(
        """SELECT DISTINCT event.id
        FROM news_events AS event
        JOIN news_event_sources AS report ON report.event_id = event.id
        WHERE event.published_at BETWEEN :earliest AND :latest
          AND report.published_at BETWEEN :earliest AND :latest
          AND report.source_key <> :source_key
          AND (
            report.body_key = :body_key
            OR (report.title_key = :title_key
                AND NOT EXISTS (
                    SELECT 1 FROM news_event_sources AS other
                    WHERE other.event_id = event.id AND other.title_key = :title_key
                      AND other.body_key <> :body_key
                ))
          )
        LIMIT 2""",
        {
            "earliest": _utc_text(published_at - MATCH_WINDOW),
            "latest": _utc_text(published_at + MATCH_WINDOW),
            "title_key": item["title_key"],
            "body_key": item["body_key"],
            "source_key": item["source_key"],
        },
    ).fetchall()
    return matches[0][0] if len(matches) == 1 else None


def ingest_news(db: Path, items: Iterable[NewsItem], *, event_ids: list[int] | None = None) -> dict:
    """Add new source reports atomically and return counts for the collection batch."""
    prepared = [_prepare(item) for item in items]
    matched_ids = []
    counts = {"received": len(prepared), "created_events": 0, "added_sources": 0, "already_seen": 0}
    if not prepared:
        return counts

    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db, timeout=30)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        # Acquire the writer lock before matching so concurrent batches see each other's commits.
        connection.execute("BEGIN IMMEDIATE")
        _create_tables(connection)
        received_at = _utc_text(datetime.now(timezone.utc))
        for item in prepared:
            duplicate = connection.execute(
                "SELECT event_id FROM news_event_sources WHERE source_key = :source_key AND item_key = :item_key", item
            ).fetchone()
            if duplicate is not None:
                counts["already_seen"] += 1
                matched_ids.append(duplicate[0])
                continue

            event_id = _matching_event(connection, item)
            if event_id is None:
                result = connection.execute(
                    "INSERT INTO news_events (title, created_at, published_at) VALUES (?, ?, ?)",
                    (item["title"], received_at, item["published_at"]),
                )
                event_id = result.lastrowid
                counts["created_events"] += 1
            elif item["published_at"] is not None:
                connection.execute(
                    "UPDATE news_events SET published_at = ? WHERE id = ? AND published_at IS NULL",
                    (item["published_at"], event_id),
                )
            connection.execute(
                """INSERT INTO news_event_sources (
                    event_id, source, source_key, title, title_key, body, body_key, url, url_key,
                    item_key, received_at, published_at
                ) VALUES (
                    :event_id, :source, :source_key, :title, :title_key, :body, :body_key, :url, :url_key,
                    :item_key, :received_at, :published_at
                )""",
                {**item, "received_at": received_at, "event_id": event_id},
            )
            counts["added_sources"] += 1
            matched_ids.append(event_id)
    if event_ids is not None:
        event_ids.extend(matched_ids)
    return counts


def list_events(db: Path, limit: int, *, event_id: int | None = None) -> list[dict]:
    """List the latest events and all original source reports for each event."""
    if limit <= 0 or not db.is_file():
        return []
    with closing(sqlite3.connect(db, timeout=30)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'news_events'").fetchone() is None:
            return []
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """WITH recent AS (
                SELECT id, title, created_at, published_at
                FROM news_events
                WHERE (? IS NULL OR id = ?)
                ORDER BY COALESCE(published_at, created_at) DESC, id DESC
                LIMIT ?
            )
            SELECT event.id, event.title, event.created_at, event.published_at,
                   report.source, report.url, report.title AS source_title, report.body,
                   report.received_at, report.published_at AS source_published_at
            FROM recent AS event
            JOIN news_event_sources AS report ON report.event_id = event.id
            ORDER BY COALESCE(event.published_at, event.created_at) DESC, event.id DESC, report.id""",
            (event_id, event_id, limit),
        ).fetchall()

    events = {}
    for row in rows:
        event = events.setdefault(row["id"], {
            "id": row["id"], "title": row["title"], "created_at": row["created_at"],
            "published_at": row["published_at"], "sources": [],
        })
        event["sources"].append({
            "source": row["source"], "url": row["url"], "title": row["source_title"], "body": row["body"],
            "received_at": row["received_at"], "published_at": row["source_published_at"],
        })
    return list(events.values())
