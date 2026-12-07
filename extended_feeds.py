"""Adapters for the radar's additional public and credentialed news sources."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from hashlib import sha1, sha256
from hmac import new as hmac_digest
from html import unescape
import json
import os
from pathlib import Path
import re
from time import monotonic, time
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx
from dotenv import dotenv_values

from feeds import FeedItem, FeedResult, REQUEST_TIMEOUT, _is_article_url, fetch_rss


SINA_API = "https://zhibo.sina.com.cn/api/zhibo/feed"
WALLSTREETCN_API = "https://api-one-wscn.awtmt.com/apiv1/content/lives"
WALLSTREETCN_CHANNELS = ("global-channel", "a-stock-channel", "hk-stock-channel", "us-stock-channel")
CNBC_RSS = "https://www.cnbc.com/id/100727362/device/rss/rss.html"
US_BEA_RSS = "https://www.bea.gov/news/rss"
FINNHUB_API = "https://api.finnhub.io/api/v1/news"
JIN10_MCP = "https://mcp.jin10.com/mcp"
LONGBRIDGE_API = "https://openapi.longbridge.com"
LONGBRIDGE_CN_API = "https://openapi.longbridge.cn"
LONGBRIDGE_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,23}\.[A-Z]{2}")
LONGBRIDGE_FIELDS = ("APP_KEY", "APP_SECRET", "ACCESS_TOKEN")
INHERITED_SETTINGS = {
    f"{prefix}_{field}"
    for prefix in ("LONGBRIDGE", "LONGPORT")
    for field in (*LONGBRIDGE_FIELDS, "REGION")
} | {"FINNHUB_API_KEY", "JIN10_MCP_TOKEN", "JIN10_BEARER_TOKEN"}
MAX_LONGBRIDGE_SYMBOLS = 8
SHANGHAI = ZoneInfo("Asia/Shanghai")


class FeedError(ValueError):
    """A provider-specific error whose message is safe to report."""


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _plain(value: object) -> str:
    return " ".join(unescape(re.sub(r"</?[A-Za-z][^>]*>", " ", _text(value))).split())


def _published(value: object, local_zone=None) -> datetime | None:
    try:
        if isinstance(value, str) and value.isdecimal():
            value = int(value)
        if isinstance(value, str):
            date = datetime.fromisoformat(value)
            if date.tzinfo is None:
                return date.replace(tzinfo=local_zone).astimezone(UTC) if local_zone else None
            return date.astimezone(UTC)
        if type(value) in (int, float) and value > 0:
            return datetime.fromtimestamp(value, UTC)
    except (OSError, ValueError, OverflowError):
        pass
    return None


def _json(response: httpx.Response):
    response.raise_for_status()
    return response.json()


def _rows(payload, *keys) -> list:
    for key in keys:
        if not isinstance(payload, dict) or key not in payload:
            raise ValueError("Missing news records")
        payload = payload[key]
    if not isinstance(payload, list):
        raise ValueError("Invalid news records")
    return payload


def _items(rows: list, field_mapper) -> list[FeedItem]:
    items = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title, url, body, published_at = field_mapper(row)
        title = title or body[:140]
        if title and _is_article_url(url):
            items.append(FeedItem(title, url, body, published_at))
    if rows and not items:
        raise ValueError("No valid news records")
    return items


def _sina_item(row: dict):
    url = _text(row.get("docurl"))
    record_id = str(row.get("id"))
    if not url and record_id.isdecimal():
        url = f"https://wap.cj.sina.cn/pc/7x24/{record_id}"
    return "", url, _plain(row.get("rich_text")), _published(row.get("create_time"), SHANGHAI)


def _sina(client: httpx.Client) -> list[FeedItem]:
    payload = _json(client.get(SINA_API, params={"zhibo_id": 152, "page": 1, "page_size": 20}))
    return _items(_rows(payload, "result", "data", "feed", "list"), _sina_item)


def _wallstreetcn_item(row: dict):
    url = _text(row.get("uri"))
    record_id = str(row.get("id"))
    if not url and record_id.isdecimal():
        url = f"https://wallstreetcn.com/livenews/{record_id}"
    return (
        _plain(row.get("title")), url,
        _plain(row.get("content_text")) or _plain(row.get("content")),
        _published(row.get("display_time")),
    )


def _wallstreetcn_channel(client: httpx.Client, channel: str) -> list[FeedItem]:
    params = {"channel": channel, "client": "pc", "limit": 15}
    payload = _json(client.get(WALLSTREETCN_API, params=params))
    return _items(_rows(payload, "data", "items"), _wallstreetcn_item)


def _rss_items(client: httpx.Client, url: str) -> list[FeedItem]:
    items, _ = fetch_rss(client, url)
    return items


def _finnhub(client: httpx.Client, token: str) -> list[FeedItem]:
    payload = _json(client.get(
        FINNHUB_API, params={"category": "general"}, headers={"X-Finnhub-Token": token},
    ))
    return _items(_rows(payload)[:30], lambda row: (
        _text(row.get("headline")), _text(row.get("url")), _text(row.get("summary")),
        _published(row.get("datetime")),
    ))


def _mcp_result(client, headers, method, params, request_id=None):
    message = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        message["id"] = request_id
    with client.stream("POST", JIN10_MCP, headers=headers, json=message) as response:
        response.raise_for_status()
        session_id = response.headers.get("MCP-Session-Id")
        if request_id is None:
            return None, session_id
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            payload = _mcp_event(response, request_id)
        else:
            response.read()
            payload = response.json()
    if not isinstance(payload, dict) or payload.get("id") != request_id:
        raise ValueError("Invalid MCP response")
    result = payload.get("result")
    if "error" in payload or not isinstance(result, dict) or result.get("isError"):
        raise FeedError(f"Jin10 MCP {method} failed")
    return result, session_id


def _mcp_event(response: httpx.Response, request_id: int) -> dict:
    deadline = monotonic() + REQUEST_TIMEOUT
    event_data = []
    for line in response.iter_lines():
        if monotonic() > deadline:
            raise FeedError("Jin10 MCP response timed out")
        if line.startswith("data:"):
            event_data.append(line[5:].lstrip())
        elif not line and event_data:
            payload = json.loads("\n".join(event_data))
            if isinstance(payload, dict) and payload.get("id") == request_id:
                return payload
            event_data.clear()
    raise ValueError("Missing MCP response event")


def _jin10(client: httpx.Client, token: str) -> list[FeedItem]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    initial, session_id = _mcp_result(client, headers, "initialize", {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "market-pulse-radar", "version": "1.0"},
    }, 1)
    version = initial.get("protocolVersion")
    if version not in ("2025-11-25", "2025-06-18", "2025-03-26"):
        raise FeedError("Unsupported Jin10 MCP protocol version")
    headers["MCP-Protocol-Version"] = version
    if session_id:
        headers["MCP-Session-Id"] = session_id
    try:
        _mcp_result(client, headers, "notifications/initialized", {})
        result, _ = _mcp_result(client, headers, "tools/call", {"name": "list_flash", "arguments": {}}, 2)
    finally:
        if session_id:
            try:
                client.request("DELETE", JIN10_MCP, headers=headers, timeout=2)
            except httpx.RequestError:
                pass

    payload = result.get("structuredContent")
    if payload is None:
        fragments = result.get("content")
        for fragment in fragments if isinstance(fragments, list) else []:
            if isinstance(fragment, dict) and fragment.get("type") == "text":
                payload = json.loads(_text(fragment.get("text")))
                break
    if not isinstance(payload, dict) or str(payload.get("status")) != "200":
        raise FeedError("Jin10 flash request failed")
    return _items(_rows(payload, "data", "items")[:30], lambda row: (
        _plain(row.get("title")), _text(row.get("url")), _plain(row.get("content")),
        _published(row.get("time"), SHANGHAI),
    ))


def _longbridge_headers(path: str, app_key: str, app_secret: str, access_token: str) -> dict[str, str]:
    timestamp = str(int(time()))
    signed_headers = "authorization;x-api-key;x-timestamp"
    canonical_headers = f"authorization:{access_token}\nx-api-key:{app_key}\nx-timestamp:{timestamp}\n"
    canonical = f"GET|{path}||{canonical_headers}|{signed_headers}|"
    message = f"HMAC-SHA256|{sha1(canonical.encode()).hexdigest()}"
    signature = hmac_digest(app_secret.encode(), message.encode(), sha256).hexdigest()
    return {
        "Authorization": access_token,
        "X-Api-Key": app_key,
        "X-Timestamp": timestamp,
        "X-Api-Signature": f"HMAC-SHA256 SignedHeaders={signed_headers}, Signature={signature}",
    }


def _longbridge_symbol(client: httpx.Client, symbol: str, credentials: tuple[str, ...], host: str) -> list[FeedItem]:
    path = f"/v1/content/{symbol}/news"
    response = client.get(f"{host}{path}", headers=_longbridge_headers(path, *credentials))
    if response.status_code == 401:
        try:
            rejection = response.json()
        except ValueError:
            rejection = None
        if isinstance(rejection, dict) and str(rejection.get("code")) == "401003":
            raise FeedError("Longbridge access token expired (401003)")
    payload = _json(response)
    if not isinstance(payload, dict) or str(payload.get("code")) != "0":
        code = _text(str(payload.get("code"))) if isinstance(payload, dict) else ""
        raise FeedError(f"Longbridge API {code}" if code.isdecimal() else "Longbridge API error")
    return _items(_rows(payload, "data", "items")[:20], lambda row: (
        _text(row.get("title")), _text(row.get("url")), _text(row.get("description")),
        _published(row.get("published_at")),
    ))


def _fetch(source, connect, proxy) -> FeedResult:
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT, proxy=proxy, trust_env=False) as client:
            items = connect(client)
    except FeedError as error:
        return FeedResult(source, [], str(error))
    except httpx.HTTPStatusError as error:
        return FeedResult(source, [], f"HTTP {error.response.status_code}")
    except (httpx.RequestError, httpx.InvalidURL) as error:
        return FeedResult(source, [], type(error).__name__)
    except (ElementTree.ParseError, ValueError) as error:
        return FeedResult(source, [], f"Invalid data ({type(error).__name__})")
    return FeedResult(source, items, None)


def _combine(source: str, results: list[FeedResult]) -> FeedResult:
    items = {}
    errors = []
    for result in results:
        for item in result.items:
            items.setdefault(item.url, item)
        if result.error:
            errors.append(f"{result.source}: {result.error}")
    return FeedResult(source, list(items.values()), "; ".join(errors) or None)


def _shared_settings() -> list[dict[str, str]]:
    sibling = Path(__file__).resolve().parent.parent / "AI_Share"
    root = Path(os.getenv("RADAR_AI_SHARE_DIR") or sibling)
    configured = []
    for path in (root / "stock_ai_trader" / ".env", root / ".env"):
        try:
            if path.is_file():
                values = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
                configured.append({key: _text(values.get(key)) for key in INHERITED_SETTINGS})
        except (OSError, UnicodeError):
            continue
    return configured


def collect_extended_feeds(*, proxy: str | None = None, symbols=()) -> list[FeedResult]:
    """Collect independent news sources, including partial provider results."""
    settings = [os.environ, *_shared_settings()]

    def credential(*names: str) -> str:
        for scope in settings:
            for name in names:
                if value := _text(scope.get(name)):
                    return value
        return ""

    public = {
        "sina_7x24": _sina,
        "cnbc": partial(_rss_items, url=CNBC_RSS),
        "us_bea": partial(_rss_items, url=US_BEA_RSS),
    }
    inactive = {}
    for name, token, handler, env in (
        ("jin10", credential("JIN10_MCP_TOKEN", "JIN10_BEARER_TOKEN"), _jin10, "JIN10_MCP_TOKEN"),
        ("finnhub", credential("FINNHUB_API_KEY"), _finnhub, "FINNHUB_API_KEY"),
    ):
        if token:
            public[name] = partial(handler, token=token)
        else:
            inactive[name] = FeedResult(name, [], f"Not configured ({env})")

    credentials = tuple(
        credential(f"LONGBRIDGE_{suffix}", f"LONGPORT_{suffix}") for suffix in LONGBRIDGE_FIELDS
    )
    region = credential("LONGBRIDGE_REGION", "LONGPORT_REGION").casefold()
    longbridge_host = LONGBRIDGE_CN_API if region == "cn" else LONGBRIDGE_API
    configured = tuple(symbols) or tuple(re.split(r"[,\s]+", os.getenv("RADAR_LONGBRIDGE_NEWS_SYMBOLS", "")))
    targets = tuple(dict.fromkeys(symbol.strip().upper() for symbol in configured if symbol.strip()))
    longbridge_issue = None
    if not all(credentials) or not targets:
        longbridge_issue = "Not configured (Longbridge credentials and symbols required)"
    elif len(targets) > MAX_LONGBRIDGE_SYMBOLS or any(not LONGBRIDGE_SYMBOL.fullmatch(symbol) for symbol in targets):
        longbridge_issue = f"Invalid Longbridge symbols (up to {MAX_LONGBRIDGE_SYMBOLS} ticker.region values)"

    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {name: pool.submit(_fetch, name, handler, proxy) for name, handler in public.items()}
        wallstreetcn = [
            pool.submit(_fetch, channel, partial(_wallstreetcn_channel, channel=channel), proxy)
            for channel in WALLSTREETCN_CHANNELS
        ]
        longbridge = [
            pool.submit(_fetch, symbol, partial(
                _longbridge_symbol, symbol=symbol, credentials=credentials, host=longbridge_host,
            ), proxy)
            for symbol in targets if longbridge_issue is None
        ]
        results = {**inactive, **{name: job.result() for name, job in jobs.items()}}
        results["wallstreetcn"] = _combine("wallstreetcn", [job.result() for job in wallstreetcn])
        results["longbridge_news"] = (
            FeedResult("longbridge_news", [], longbridge_issue)
            if longbridge_issue else _combine("longbridge_news", [job.result() for job in longbridge])
        )
    return [results[name] for name in (
        "sina_7x24", "jin10", "wallstreetcn", "cnbc", "us_bea", "finnhub", "longbridge_news",
    )]
