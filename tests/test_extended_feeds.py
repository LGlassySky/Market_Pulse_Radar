from datetime import UTC, datetime
import json
import os

import httpx

import extended_feeds as feeds
from feeds import FeedItem, FeedResult
from news import run_collection


BEA_RSS = """
    <rss><channel><item><title>Personal Income and Outlays</title>
    <link>https://www.bea.gov/news/example</link><description>National accounts release</description>
    <pubDate>Wed, 02 Dec 2026 08:30:00 -0500</pubDate></item></channel></rss>
"""


def mock_network(monkeypatch, respond, ai_share_dir):
    factory = httpx.Client

    def create_client(**kwargs):
        assert kwargs["trust_env"] is False
        return factory(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(feeds.httpx, "Client", create_client)
    monkeypatch.setenv("RADAR_AI_SHARE_DIR", str(ai_share_dir))
    for name in (
        "JIN10_MCP_TOKEN", "JIN10_BEARER_TOKEN", "FINNHUB_API_KEY", "RADAR_LONGBRIDGE_NEWS_SYMBOLS",
        "LONGBRIDGE_APP_KEY", "LONGBRIDGE_APP_SECRET", "LONGBRIDGE_ACCESS_TOKEN",
        "LONGPORT_APP_KEY", "LONGPORT_APP_SECRET", "LONGPORT_ACCESS_TOKEN",
        "LONGBRIDGE_REGION", "LONGPORT_REGION",
    ):
        monkeypatch.delenv(name, raising=False)


def test_public_sources_keep_valid_entries_and_mark_partial_failure(monkeypatch, tmp_path):
    def respond(request):
        if request.url.host == "zhibo.sina.com.cn":
            assert request.url.params["zhibo_id"] == "152"
            rows = [
                {"id": 5254323, "rich_text": "<p>Global markets &amp; policy</p>",
                 "create_time": "2026-12-03 01:00:03"},
                {"id": 2, "docurl": "https://example.com:65536/bad", "rich_text": "Invalid URL"},
            ]
            return httpx.Response(200, json={"result": {"data": {"feed": {"list": rows}}}})
        if request.url.host == "api-one-wscn.awtmt.com":
            if request.url.params["channel"] == "hk-stock-channel":
                raise httpx.ReadTimeout("unreachable", request=request)
            return httpx.Response(200, json={"data": {"items": [
                {"id": 3209556, "content_text": "Policy announcement", "display_time": 1796230809}
            ]}})
        if request.url.host == "www.bea.gov":
            assert str(request.url) == feeds.US_BEA_RSS
            return httpx.Response(200, text=BEA_RSS)
        assert request.url.host == "www.cnbc.com"
        return httpx.Response(403)

    mock_network(monkeypatch, respond, tmp_path)
    results = {result.source: result for result in feeds.collect_extended_feeds()}

    assert results["sina_7x24"] == FeedResult("sina_7x24", [FeedItem(
        "Global markets & policy", "https://wap.cj.sina.cn/pc/7x24/5254323", "Global markets & policy",
        datetime(2026, 12, 2, 17, 0, 3, tzinfo=UTC),
    )], None)
    assert len(results["wallstreetcn"].items) == 1
    assert results["wallstreetcn"].items[0].url == "https://wallstreetcn.com/livenews/3209556"
    assert results["wallstreetcn"].error == "hk-stock-channel: ReadTimeout"
    assert results["cnbc"].error == "HTTP 403"
    assert results["us_bea"].items[0].published_at == datetime(2026, 12, 2, 13, 30, tzinfo=UTC)
    assert results["us_bea"].error is None
    for name in ("jin10", "longbridge_news", "finnhub"):
        assert results[name].error.startswith("Not configured")


def test_credentialed_clients_use_official_auth_and_isolate_bad_symbols(monkeypatch, tmp_path):
    messages = []

    def respond(request):
        if request.url.host == "api.finnhub.io":
            assert request.headers["X-Finnhub-Token"] == "test-key"
            assert dict(request.url.params) == {"category": "general"}
            return httpx.Response(200, json=[{
                "headline": "Central bank statement", "url": "https://example.com/central-bank",
                "summary": "Market news", "datetime": 1796230809,
            }])
        if request.url.host == "openapi.longbridge.cn":
            if request.url.path == "/v1/content/TSLA.US/news":
                return httpx.Response(401, json={"code": 401003})
            assert request.url.path == "/v1/content/AAPL.US/news"
            assert request.headers["Authorization"] == "test-access"
            assert request.headers["X-Api-Key"] == "test-app"
            assert request.headers["X-Timestamp"] == "1700000000"
            assert request.headers["X-Api-Signature"] == (
                "HMAC-SHA256 SignedHeaders=authorization;x-api-key;x-timestamp, "
                "Signature=651d837c61a9a80b0f364d94f84b1075d286f177678df9d9911736b16c907adc"
            )
            return httpx.Response(200, json={"code": 0, "data": {"items": [{
                "title": "Apple news", "url": "https://longbridge.com/news/1",
                "description": "Short description", "published_at": "1796230809",
            }]}})
        if request.url.host == "mcp.jin10.com":
            assert request.headers["Authorization"] == "Bearer test-mcp"
            assert request.headers["Accept"] == "application/json, text/event-stream"
            if request.method == "DELETE":
                assert request.headers["MCP-Session-Id"] == "test-session"
                messages.append("DELETE")
                return httpx.Response(200)
            message = json.loads(request.content)
            messages.append(message["method"])
            if message["method"] == "initialize":
                return httpx.Response(200, headers={"MCP-Session-Id": "test-session"}, json={
                    "jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}
                })
            assert request.headers["MCP-Session-Id"] == "test-session"
            assert request.headers["MCP-Protocol-Version"] == "2025-11-25"
            if message["method"] == "notifications/initialized":
                return httpx.Response(202)
            assert message["params"] == {"name": "list_flash", "arguments": {}}
            document = {"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": {
                "status": 200, "data": {"items": [{
                    "title": "", "url": "https://flash.jin10.com/detail/123", "content": "Flash news",
                    "time": "2026-12-03T01:00:09+08:00",
                }]},
            }}}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=f": keepalive\n\ndata: {json.dumps(document)}\n\n")
        return httpx.Response(503)

    mock_network(monkeypatch, respond, tmp_path)
    monkeypatch.setattr(feeds, "time", lambda: 1700000000)
    shared = tmp_path / "stock_ai_trader"
    shared.mkdir()
    (shared / ".env").write_text(
        "FINNHUB_API_KEY=test-key\n"
        "LONGPORT_APP_KEY=test-app\n"
        "LONGPORT_APP_SECRET=test-secret\n"
        "LONGBRIDGE_ACCESS_TOKEN=shared-access\n"
        "LONGPORT_REGION=cn\n"
        "JIN10_MCP_TOKEN=shared-mcp\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LONGPORT_ACCESS_TOKEN", "test-access")
    monkeypatch.setenv("JIN10_MCP_TOKEN", "test-mcp")

    results = {result.source: result for result in feeds.collect_extended_feeds(symbols=("aapl.us", "TSLA.US"))}

    assert results["jin10"].items[0].title == "Flash news"
    assert results["finnhub"].items[0].title == "Central bank statement"
    assert results["longbridge_news"].items[0].title == "Apple news"
    assert results["longbridge_news"].error == "TSLA.US: Longbridge access token expired (401003)"
    assert "FINNHUB_API_KEY" not in os.environ
    assert messages == ["initialize", "notifications/initialized", "tools/call", "DELETE"]


def test_news_collection_keeps_partial_sources_and_deduplicates(tmp_path, monkeypatch):
    article = FeedItem("Central bank guidance", "https://example.com/news", "Article excerpt", None)
    monkeypatch.setattr("news.collect_feeds", lambda proxy: [FeedResult("federal_reserve", [article], None)])
    monkeypatch.setattr("news.collect_extended_feeds", lambda *, proxy, symbols: [
        FeedResult("wallstreetcn", [article], "one channel failed"),
        FeedResult("cnbc", [], "HTTP 403"),
    ])

    db = tmp_path / "radar.sqlite3"
    first = run_collection(db, None)
    repeat = run_collection(db, None)

    assert first["received"] == 2
    assert first["created_events"] == 1
    assert first["added_sources"] == 2
    assert first["sources"][1] == {"source": "wallstreetcn", "received": 1, "error": "one channel failed"}
    assert repeat["already_seen"] == 2
