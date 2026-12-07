"""Fetch policy announcements from the two verified RSS sources."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx


FED_RSS = "https://www.federalreserve.gov/feeds/press_monetary.xml"
HKEX_RSS = "https://www.hkex.com.hk/Services/RSS-Feeds/market-communications?sc_lang=en"
RSS_SOURCES = (("federal_reserve", FED_RSS), ("hkex", HKEX_RSS))
REQUEST_TIMEOUT = 8


@dataclass(frozen=True)
class FeedItem:
    title: str
    url: str
    body: str
    published_at: datetime | None


@dataclass(frozen=True)
class FeedResult:
    source: str
    items: list[FeedItem]
    error: str | None


def _parse_date(value: str) -> datetime | None:
    try:
        published = parsedate_to_datetime(value)
        return published.astimezone(UTC) if published.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _is_article_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    return (
        parts.scheme in {"http", "https"}
        and bool(host)
        and parts.username is None
        and (port is None or port > 0)
    )


def parse_rss(content: bytes) -> tuple[list[FeedItem], int]:
    """Return usable items and the total number of entries in the feed."""
    try:
        root = ElementTree.fromstring(content)
    except LookupError as error:
        raise ValueError("RSS has an unsupported XML encoding") from error
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise ValueError("Missing RSS channel")

    entries = channel.findall("item")
    items = []
    for entry in entries:
        title = entry.findtext("title", "").strip()
        url = entry.findtext("link", "").strip()
        if title and _is_article_url(url):
            items.append(FeedItem(
                title=title,
                url=url,
                body=entry.findtext("description", "").strip(),
                published_at=_parse_date(entry.findtext("pubDate", "").strip()),
            ))
    if entries and not items:
        raise ValueError("RSS contains no entries with a title and valid link")
    return items, len(entries)


def fetch_rss(client: httpx.Client, url: str) -> tuple[list[FeedItem], int]:
    response = client.get(url, headers={"Accept": "application/rss+xml, application/xml, text/xml"})
    response.raise_for_status()
    return parse_rss(response.content)


def _collect_source(source: str, url: str, proxy: str | None) -> FeedResult:
    try:
        with httpx.Client(
            timeout=REQUEST_TIMEOUT, follow_redirects=True, proxy=proxy, trust_env=False
        ) as client:
            items, _ = fetch_rss(client, url)
    except httpx.HTTPStatusError as error:
        return FeedResult(source, [], f"HTTP {error.response.status_code}")
    except httpx.RequestError as error:
        return FeedResult(source, [], type(error).__name__)
    except (ElementTree.ParseError, ValueError) as error:
        return FeedResult(source, [], f"Invalid data ({type(error).__name__})")
    return FeedResult(source, items, None)


def collect_feeds(proxy: str | None = None) -> list[FeedResult]:
    """Fetch each policy feed independently and keep the configured source order."""
    with ThreadPoolExecutor(max_workers=len(RSS_SOURCES)) as pool:
        futures = [pool.submit(_collect_source, source, url, proxy) for source, url in RSS_SOURCES]
        return [future.result() for future in futures]
