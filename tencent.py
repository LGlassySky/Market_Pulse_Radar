"""Check Tencent public quotes and daily bars with one sample from each market."""

import math
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx


HEADERS = {"Referer": "https://gu.qq.com/", "User-Agent": "Mozilla/5.0"}
QUOTE_URL = "https://qt.gtimg.cn/q=usAAPL,hk00700,sh600519"
DAILY_BASE_URL = "https://web.ifzq.gtimg.cn/appstock/app"
QUOTE_FORMATS = {
    "US": ("usAAPL", "%Y-%m-%d %H:%M:%S", "America/New_York"),
    "HK": ("hk00700", "%Y/%m/%d %H:%M:%S", "Asia/Hong_Kong"),
    "CN": ("sh600519", "%Y%m%d%H%M%S", "Asia/Shanghai"),
}
DAILY_ENDPOINTS = {
    "US": ("usfqkline", "usAAPL.OQ"),
    "HK": ("hkfqkline", "hk00700"),
    "CN": ("fqkline", "sh600519"),
}
ADJUSTMENTS = {"qfqday": "qfq", "hfqday": "hfq", "day": "none"}
QUOTE_RECORD = re.compile(r'v_([^=;\r\n]+)="([^"]*)"')


def _number(value: str, label: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"invalid {label}") from error
    if not math.isfinite(result):
        raise ValueError(f"invalid {label}")
    return result


def _read_quotes(client: httpx.Client) -> dict[str, dict]:
    try:
        response = client.get(QUOTE_URL, headers=HEADERS)
        response.raise_for_status()
    except httpx.HTTPError as error:
        return {
            market: {"symbol": symbol, "error": str(error)}
            for market, (symbol, _, _) in QUOTE_FORMATS.items()
        }

    records = dict(QUOTE_RECORD.findall(response.content.decode("gb18030", errors="replace")))
    quotes = {}
    for market, (symbol, timestamp_format, timezone) in QUOTE_FORMATS.items():
        try:
            fields = records.get(symbol, "").split("~")
            if len(fields) <= 32 or not fields[1] or not fields[2]:
                raise ValueError("missing quote or required quote fields")
            price = _number(fields[3], "quote price")
            if price <= 0:
                raise ValueError("quote price must be positive")
            source_time = datetime.strptime(fields[30], timestamp_format)
            quotes[market] = {
                "symbol": symbol,
                "provider_symbol": fields[2],
                "name": fields[1],
                "price": price,
                "change_pct": _number(fields[32], "quote change percentage"),
                "source_time": source_time.replace(tzinfo=ZoneInfo(timezone)).isoformat(),
            }
        except ValueError as error:
            quotes[market] = {"symbol": symbol, "error": str(error)}
    return quotes


def _read_daily_bars(client: httpx.Client, endpoint: str, symbol: str) -> dict:
    url = f"{DAILY_BASE_URL}/{endpoint}/get?param={symbol},day,,,60,qfq"
    response = client.get(url, headers=HEADERS)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("invalid daily bars response")
    if payload.get("code") != 0:
        raise ValueError(f"provider error {payload.get('code')}: {payload.get('msg', '')}")
    data = payload.get("data")
    series = data.get(symbol) if isinstance(data, dict) else None
    if not isinstance(series, dict):
        raise ValueError("missing daily bars for requested symbol")

    for key, adjustment in ADJUSTMENTS.items():
        rows = series.get(key)
        if not isinstance(rows, list) or not rows:
            continue
        days = set()
        for row in rows:
            if not isinstance(row, list) or len(row) < 6 or not isinstance(row[0], str):
                raise ValueError("invalid daily bar row")
            days.add(date.fromisoformat(row[0]))
            for value, field in zip(row[1:6], ("open", "close", "high", "low", "volume")):
                _number(value, f"daily bar {field}")
        return {
            "symbol": symbol,
            "sample_count": len(days),
            "latest_date": max(days).isoformat(),
            "adjustment": adjustment,
            "series_key": key,
        }
    raise ValueError("missing daily bar series")


def probe_tencent(client: httpx.Client) -> dict:
    """Return independent market results so partial responses remain usable."""
    quotes = _read_quotes(client)
    daily_bars = {}
    for market, (endpoint, symbol) in DAILY_ENDPOINTS.items():
        try:
            daily_bars[market] = _read_daily_bars(client, endpoint, symbol)
        except (httpx.HTTPError, ValueError) as error:
            daily_bars[market] = {"symbol": symbol, "error": str(error)}
    return {"quotes": quotes, "daily_bars": daily_bars}
