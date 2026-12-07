"""Unadjusted Tencent daily bars and shared AI_Share technical indicators."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
import math
import os
from pathlib import Path
import re
import runpy

import httpx

from tencent import DAILY_BASE_URL, HEADERS, QUOTE_RECORD, QUOTE_URL


@dataclass(frozen=True)
class Bar:
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self):
        prices = (self.open, self.high, self.low, self.close)
        if not all(math.isfinite(value) and value > 0 for value in prices):
            raise ValueError(f"Invalid prices for {self.day}")
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError(f"Inconsistent OHLC for {self.day}")
        if not math.isfinite(self.volume) or self.volume < 0:
            raise ValueError(f"Invalid volume for {self.day}")


@dataclass(frozen=True)
class MarketHistory:
    symbol: str
    market: str
    source: str
    adjustment: str
    bars: tuple[Bar, ...]


def _symbol_parts(symbol: str) -> tuple[str, str, str]:
    code, _, exchange = symbol.strip().upper().rpartition(".")
    if exchange in {"SH", "SZ"} and re.fullmatch(r"[0-9]{6}", code):
        return code + "." + exchange, "CN", exchange.lower() + code
    if exchange == "HK" and re.fullmatch(r"[0-9]{1,5}", code):
        code = code.zfill(5)
        return code + ".HK", "HK", "hk" + code
    if exchange == "US" and re.fullmatch(r"[A-Z][A-Z0-9]{0,9}", code):
        return code + ".US", "US", "us" + code
    raise ValueError("Unsupported symbol. Use AAPL.US, 00700.HK, 600519.SH, or 000001.SZ.")


def _us_history_symbol(client: httpx.Client, quote_symbol: str) -> str:
    url = httpx.URL(QUOTE_URL).copy_with(path=f"/q={quote_symbol}")
    response = client.get(url, headers=HEADERS)
    response.raise_for_status()
    records = dict(QUOTE_RECORD.findall(response.content.decode("gb18030", errors="replace")))
    fields = records.get(quote_symbol, "").split("~")
    if len(fields) < 3 or not re.fullmatch(re.escape(quote_symbol[2:]) + r"\.[A-Z]{1,5}", fields[2]):
        raise ValueError(f"Could not verify the Tencent exchange code for {quote_symbol[2:]}.US")
    return "us" + fields[2]


def _unadjusted_bars(
    payload: dict, provider_symbol: str, start: date | None, end: date | None, limit: int
) -> tuple[Bar, ...]:
    data = payload.get("data") if isinstance(payload, dict) else None
    series = data.get(provider_symbol) if isinstance(data, dict) else None
    rows = series.get("day") if isinstance(series, dict) else None
    if not isinstance(payload, dict) or payload.get("code") != 0 or not isinstance(rows, list) or not rows:
        raise ValueError(f"Tencent returned no unadjusted daily bars for {provider_symbol}")

    bars = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 6 or not isinstance(row[0], str):
            raise ValueError(f"Malformed Tencent daily bar for {provider_symbol}")
        day = date.fromisoformat(row[0])
        if (start is not None and day < start) or (end is not None and day > end):
            continue
        try:
            open_price, close, high, low, volume = map(float, row[1:6])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid Tencent daily bar values for {provider_symbol} on {day}") from exc
        bar = Bar(day, open_price, high, low, close, volume)
        if day in bars and bars[day] != bar:
            raise ValueError(f"Conflicting Tencent daily bars for {provider_symbol} on {day}")
        bars[day] = bar
    if not bars:
        raise ValueError(f"Tencent returned no daily bars for {provider_symbol} within the date range")
    return tuple(bars[day] for day in sorted(bars)[-limit:])


def fetch_daily_history(
    symbol: str, *,
    start: date | None = None,
    end: date | None = None,
    limit: int = 100,
    proxy: str | None = None,
) -> MarketHistory:
    """Return at most limit bars in the inclusive range, using traded prices."""
    if start is not None and end is not None and start > end:
        raise ValueError("The start date must precede or equal the end date.")
    if not 1 <= limit <= 640:
        raise ValueError("The history limit must be between 1 and 640 bars.")
    canonical, market, quote_symbol = _symbol_parts(symbol)
    with httpx.Client(timeout=8, proxy=proxy, follow_redirects=True, trust_env=False) as client:
        provider_symbol = _us_history_symbol(client, quote_symbol) if market == "US" else quote_symbol
        param = f"{provider_symbol},day,{start or ''},{end or ''},{limit},"
        response = client.get(f"{DAILY_BASE_URL}/fqkline/get", params={"param": param}, headers=HEADERS)
        response.raise_for_status()
        bars = _unadjusted_bars(response.json(), provider_symbol, start, end, limit)
    return MarketHistory(canonical, market, "tencent", "none", bars)


@lru_cache(maxsize=1)
def _load_technical_analyzer(path: Path):
    # Load this standalone file without importing the old project's application packages.
    return runpy.run_path(str(path))["TechnicalAnalyzer"]


def technical_snapshot(bars: Sequence[Bar]) -> dict:
    """Calculate indicators on exactly the supplied chronological daily bars."""
    if len(bars) < 20:
        raise ValueError("Technical analysis requires at least 20 daily bars.")
    if any(a.day >= b.day for a, b in zip(bars, bars[1:])):
        raise ValueError("Daily bars for technical analysis must be chronological and unique.")
    sibling = Path(__file__).resolve().parent.parent / "AI_Share"
    ai_share = Path(os.environ.get("RADAR_AI_SHARE_DIR", sibling)).resolve()
    path = ai_share / "stock_ai_trader" / "analysis" / "technical.py"
    analyzer_class = _load_technical_analyzer(path)
    analyzer = analyzer_class([
        {"open": bar.open, "high": bar.high, "low": bar.low, "close": bar.close, "volume": bar.volume}
        for bar in bars
    ])
    levels = analyzer.support_resistance(20)
    return {
        "as_of": bars[-1].day.isoformat(),
        "range_start": bars[0].day.isoformat(),
        "bar_count": len(bars),
        "close": bars[-1].close,
        "ma5": analyzer.sma(5)[-1],
        "ma20": analyzer.sma(20)[-1],
        "rsi14": analyzer.rsi(14)[-1],
        "atr14": analyzer.atr(14)[-1],
        "support": levels["support"][0] if levels["support"] else min(bar.low for bar in bars[-20:]),
        "resistance": levels["resistance"][0] if levels["resistance"] else max(bar.high for bar in bars[-20:]),
    }
