from datetime import UTC, datetime

import httpx
import pytest

import feeds


RSS = b"""
    <rss><channel>
        <item><title>Policy release</title><link>https://example.com/release?src=rss&amp;id=1</link>
            <description><![CDATA[<p>Excerpt from the official feed.</p>]]></description>
            <pubDate>Mon, 30 Nov 2026 19:10:00 +0800</pubDate></item>
        <item><title>Invalid date</title><link>https://example.com/bad-date</link>
            <pubDate>no date</pubDate></item>
        <item><title>No date</title><link>https://example.com/no-date</link></item>
        <item><title>Incomplete</title><link> </link></item>
    </channel></rss>
"""


def test_parse_rss_preserves_body_and_url_and_normalizes_dates():
    items, total = feeds.parse_rss(RSS)

    assert total == 4
    assert len(items) == 3
    assert items[0] == feeds.FeedItem(
        "Policy release",
        "https://example.com/release?src=rss&id=1",
        "<p>Excerpt from the official feed.</p>",
        datetime(2026, 11, 30, 11, 10, tzinfo=UTC),
    )
    assert [item.published_at for item in items[1:]] == [None, None]


def test_parse_rss_skips_invalid_links_but_keeps_other_entries():
    items, total = feeds.parse_rss(b"""
        <rss><channel>
            <item><title>Valid</title><link>https://example.com:443/release</link></item>
            <item><title>Relative link</title><link>/relative</link></item>
            <item><title>Invalid port</title><link>https://example.com:65536/bad</link></item>
            <item><title>Credentials</title><link>https://user@example.com/bad</link></item>
            <item><title>Other scheme</title><link>ftp://example.com/bad</link></item>
        </channel></rss>
    """)

    assert total == 5
    assert items == [feeds.FeedItem("Valid", "https://example.com:443/release", "", None)]


@pytest.mark.parametrize(
    ("failure", "expected_error"),
    [
        ("timeout", "ReadTimeout"),
        ("status", "HTTP 503"),
        ("bad_xml", "Invalid data (ParseError)"),
        ("not_rss", "Invalid data (ValueError)"),
    ],
)
def test_collect_feeds_isolates_source_failures(monkeypatch, failure, expected_error):
    client_factory = httpx.Client

    def respond(request):
        if str(request.url) == feeds.HKEX_RSS:
            return httpx.Response(200, content=RSS)
        assert str(request.url) == feeds.FED_RSS
        if failure == "timeout":
            assert request.extensions["timeout"] == dict.fromkeys(
                ("connect", "read", "write", "pool"), 8
            )
            raise httpx.ReadTimeout("timed out", request=request)
        if failure == "status":
            return httpx.Response(503)
        document = b"<rss><broken" if failure == "bad_xml" else b"<html />"
        return httpx.Response(200, content=document)

    def mock_client(**kwargs):
        assert kwargs.pop("proxy") == "http://127.0.0.1:7890"
        return client_factory(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(feeds.httpx, "Client", mock_client)

    fed, hkex = feeds.collect_feeds(proxy="http://127.0.0.1:7890")

    assert fed == feeds.FeedResult("federal_reserve", [], expected_error)
    assert hkex.source == "hkex"
    assert hkex.error is None
    assert len(hkex.items) == 3
