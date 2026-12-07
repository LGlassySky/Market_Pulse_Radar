"""Read-only, independently degradable market data sources."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from html import unescape
import json
import math
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import exchange_calendars
import httpx
from dotenv import dotenv_values

from market_history import Bar, MarketHistory, _symbol_parts, fetch_daily_history
from tencent import HEADERS, QUOTE_FORMATS, QUOTE_RECORD, QUOTE_URL


TIMEZONES = {market: ZoneInfo(info[2]) for market, info in QUOTE_FORMATS.items()}
CALENDARS = {"US": "XNYS", "HK": "XHKG", "CN": "XSHG"}
INDEX_CODES = {
    "SPX.US": ("US", "us.INX", ".SPX.US", "$SPX"),
    "IXIC.US": ("US", "us.IXIC", ".IXIC.US", "$COMPX"),
    "DJI.US": ("US", "us.DJI", ".DJI.US", "$DJI"),
    "HSI.HK": ("HK", "hkHSI", "HSI.HK", None),
    "HSTECH.HK": ("HK", "hkHSTECH", "HSTECH.HK", None),
}
SCHWAB_MARKETDATA = "https://api.schwabapi.com/marketdata/v1"
LONGPORT_KEYS = ("APP_KEY", "APP_SECRET", "ACCESS_TOKEN")
CREDENTIAL_KEYS = {
    f"{prefix}_{key}"
    for prefix in ("LONGPORT", "LONGBRIDGE")
    for key in (*LONGPORT_KEYS, "REGION")
} | {"SCHWAB_TOKEN_PATH"}


class ProviderUnavailable(RuntimeError):
    """A market source could not supply the requested capability."""


def market_identity(symbol: str) -> tuple[str, str, str]:
    symbol = symbol.strip().upper()
    if symbol in INDEX_CODES:
        market, provider, _, _ = INDEX_CODES[symbol]
        return symbol, market, provider
    return _symbol_parts(symbol)


def ai_share_directory() -> Path:
    return Path(os.environ.get("RADAR_AI_SHARE_DIR", Path(__file__).resolve().parent.parent / "AI_Share"))


@lru_cache(maxsize=4)
def _read_dotenv(path: Path, changed: int) -> dict:
    settings = dotenv_values(path, interpolate=False)
    return {key: settings.get(key) for key in CREDENTIAL_KEYS}


def _configuration(name: str, *aliases: str) -> str:
    names = (name, *aliases)
    for key in names:
        if os.environ.get(key):
            return os.environ[key].strip()
    ai_share = ai_share_directory()
    for path in (ai_share / "stock_ai_trader" / ".env", ai_share / ".env"):
        if not path.is_file():
            continue
        settings = _read_dotenv(path, path.stat().st_mtime_ns)
        for key in names:
            if settings.get(key):
                return settings[key].strip()
    return ""


@lru_cache(maxsize=4)
def _new_longbridge_context(app_key, app_secret, access_token, region):
    from longport.openapi import Config, QuoteContext

    endpoint = {}
    if region == "cn":
        endpoint = {
            "http_url": "https://openapi.longportapp.cn",
            "quote_ws_url": "wss://openapi-quote.longportapp.cn/v2",
        }
    try:
        context = QuoteContext(Config(
            app_key, app_secret, access_token, enable_print_quote_packages=False, **endpoint,
        ))
    except Exception as error:
        if getattr(error, "code", None) == 401003:
            # The API key must be updated before this expired access token can work.
            return None
        raise
    return context


def _longbridge():
    credentials = tuple(_configuration(f"LONGPORT_{key}", f"LONGBRIDGE_{key}") for key in LONGPORT_KEYS)
    if not all(credentials):
        raise ProviderUnavailable("Credentials are missing")
    region = _configuration("LONGPORT_REGION", "LONGBRIDGE_REGION").lower()
    context = _new_longbridge_context(*credentials, region)
    if context is None:
        raise ProviderUnavailable("Access token has expired (401003)")
    return context


def _schwab_access_token() -> str:
    if token := os.environ.get("SCHWAB_ACCESS_TOKEN", "").strip():
        return token
    ai_share = ai_share_directory()
    configured_path = _configuration("SCHWAB_TOKEN_PATH")
    if configured_path:
        path = Path(configured_path).expanduser()
        if not path.is_absolute():
            path = ai_share / "stock_ai_trader" / path
    else:
        path = ai_share / "stock_ai_trader" / "config" / "tokens" / "schwab_token.json"
    if not path.is_file():
        raise ProviderUnavailable("Token file is missing")
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        token_data = payload.get("token", payload)
        if "created_at" in token_data:
            issued = datetime.fromisoformat(token_data["created_at"]).astimezone(UTC)
        else:
            issued = datetime.fromtimestamp(payload["creation_timestamp"], UTC)
        now = datetime.now(UTC)
        duration = timedelta(seconds=int(token_data.get("expires_in", 1800)))
        if issued > now or issued + duration <= now + timedelta(seconds=30):
            raise ProviderUnavailable("Saved access token has expired")
        token = token_data["access_token"].strip()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise ProviderUnavailable("Saved access token could not be read") from error
    if not token:
        raise ProviderUnavailable("Saved access token is empty")
    return token


@contextmanager
def _schwab_client(proxy):
    token = _schwab_access_token()
    with httpx.Client(
        base_url=SCHWAB_MARKETDATA,
        headers={"Authorization": f"Bearer {token}"},
        timeout=8,
        proxy=proxy,
        trust_env=False,
    ) as client:
        yield client


def _schwab_get(client, path, params):
    response = client.get(path, params=params)
    if response.status_code in {401, 403}:
        raise ProviderUnavailable("Authorization expired or data permission unavailable")
    response.raise_for_status()
    return response.json()


def _number(value, default=None):
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _timestamp(value, market):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            # Schwab returns epoch milliseconds; the SDK normally provides datetime values.
            seconds = value / 1000 if abs(value) >= 10**11 else value
            return datetime.fromtimestamp(seconds, UTC)
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(stamp, datetime):
            return None
        return stamp.replace(tzinfo=TIMEZONES[market]) if stamp.tzinfo is None else stamp
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def quote_stale(market: str, stamp: datetime, now: datetime | None = None) -> bool:
    """Measure age against the most recent regular trading session."""
    now = now or datetime.now(UTC)
    tolerance = timedelta(minutes=20)
    if now + timedelta(minutes=2) < stamp:
        return True
    try:
        calendar = exchange_calendars.get_calendar(CALENDARS[market])
        market_date = now.astimezone(TIMEZONES[market]).date()
        label = calendar.date_to_session(market_date, direction="previous")
        if now < calendar.session_open(label):
            label = calendar.previous_session(label)
        reference = min(now, calendar.session_close(label))
        if calendar.session_has_break(label):
            lunch_start = calendar.session_break_start(label)
            if lunch_start <= now < calendar.session_break_end(label):
                reference = lunch_start
        return stamp < reference - tolerance
    except (ValueError, KeyError):
        return stamp < now - tolerance


def _quote_result(symbol, market, source, price, stamp, *, label=None, change_pct=None):
    price = _number(price)
    if price is None or price <= 0 or stamp is None:
        raise ProviderUnavailable("No valid price and source timestamp")
    if datetime.now(UTC) + timedelta(minutes=2) < stamp:
        raise ProviderUnavailable("Quote timestamp is in the future")
    return {
        "symbol": symbol,
        "label": label or symbol,
        "market": market,
        "source": source,
        "price": price,
        "source_time": stamp.isoformat(),
        "change_pct": _number(change_pct),
        "stale": quote_stale(market, stamp),
    }


def _pct_change(price, previous):
    price, previous = _number(price), _number(previous)
    return (price / previous - 1) * 100 if price is not None and previous else None


def _quote_longbridge(symbol, market, _quote_code, _proxy):
    sdk_symbol = INDEX_CODES[symbol][2] if symbol in INDEX_CODES else symbol
    rows = _longbridge().quote([sdk_symbol])
    if not rows:
        raise ProviderUnavailable("Quote is empty")
    row = rows[0]
    return _quote_result(
        symbol, market, "longbridge", row.last_done, _timestamp(row.timestamp, market),
        change_pct=_pct_change(row.last_done, row.prev_close),
    )


def _quote_schwab(symbol, market, _quote_code, proxy):
    code = INDEX_CODES[symbol][3] if symbol in INDEX_CODES else symbol.removesuffix(".US")
    with _schwab_client(proxy) as client:
        payload = _schwab_get(client, "/quotes", {"symbols": code, "fields": "quote,reference"})
    row = payload.get(code, {})
    quote = row.get("quote", {})
    return _quote_result(
        symbol, market, "schwab", quote.get("lastPrice"), _timestamp(quote.get("tradeTime") or quote.get("quoteTime"), market),
        label=row.get("reference", {}).get("description"), change_pct=quote.get("netPercentChange"),
    )


def _quote_tencent(symbol, market, quote_code, proxy):
    url = httpx.URL(QUOTE_URL).copy_with(path=f"/q={quote_code}")
    with httpx.Client(timeout=8, proxy=proxy, follow_redirects=True, trust_env=False) as client:
        response = client.get(url, headers=HEADERS)
        response.raise_for_status()
    records = dict(QUOTE_RECORD.findall(response.content.decode("gb18030", errors="replace")))
    fields = records.get(quote_code, "").split("~")
    if len(fields) <= 32:
        raise ProviderUnavailable("Quote is empty")
    stamp = datetime.strptime(fields[30], QUOTE_FORMATS[market][1]).replace(tzinfo=TIMEZONES[market])
    return _quote_result(symbol, market, "tencent", fields[3], stamp, label=fields[1], change_pct=fields[32])


def _error_label(error: Exception) -> str:
    if isinstance(error, ProviderUnavailable):
        return str(error)
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(code := getattr(error, "code", None), int):
        return f"{type(error).__name__} ({code})"
    return type(error).__name__


def fetch_quote(symbol: str, *, proxy: str | None = None) -> dict:
    """Return a fresh quote when available, or the newest explicitly stale quote."""
    symbol, market, quote_code = market_identity(symbol)
    sources = [("longbridge", _quote_longbridge)]
    if market == "US":
        sources.append(("schwab", _quote_schwab))
    sources.append(("tencent", _quote_tencent))
    attempts, stale_quotes = [], []
    for name, function in sources:
        try:
            result = function(symbol, market, quote_code, proxy)
        except Exception as error:
            attempts.append({"source": name, "status": "unavailable", "error": _error_label(error)})
            continue
        attempts.append({"source": name, "status": "stale" if result["stale"] else "used"})
        if not result["stale"]:
            return {**result, "attempts": attempts}
        stale_quotes.append(result)
    if stale_quotes:
        newest = max(stale_quotes, key=lambda quote: datetime.fromisoformat(quote["source_time"]))
        return {**newest, "attempts": attempts}
    raise ProviderUnavailable("; ".join(f"{item['source']}: {item['error']}" for item in attempts))


def _history_from_rows(symbol, market, source, rows, start, end, limit):
    bars = {}
    for row in rows:
        bar = Bar(*row)
        if (start and bar.day < start) or (end and bar.day > end):
            continue
        if bar.day in bars and bars[bar.day] != bar:
            raise ProviderUnavailable("Conflicting daily bars")
        bars[bar.day] = bar
    if not bars:
        raise ProviderUnavailable("No unadjusted daily bars in the requested range")
    return MarketHistory(symbol, market, source, "none", tuple(bars[day] for day in sorted(bars)[-limit:]))


def _history_longbridge(symbol, start, end, limit, _proxy):
    from longport.openapi import AdjustType, Period

    market = market_identity(symbol)[1]
    sdk_symbol = INDEX_CODES[symbol][2] if symbol in INDEX_CODES else symbol
    context = _longbridge()
    if start or end:
        rows = context.history_candlesticks_by_date(sdk_symbol, Period.Day, AdjustType.NoAdjust, start, end)
    else:
        rows = context.candlesticks(sdk_symbol, Period.Day, limit, AdjustType.NoAdjust)
    return _history_from_rows(symbol, market, "longbridge", (
        (_timestamp(row.timestamp, market).astimezone(TIMEZONES[market]).date(),
         float(row.open), float(row.high), float(row.low), float(row.close), float(row.volume))
        for row in rows
    ), start, end, limit)


def _history_tencent(symbol, start, end, limit, proxy):
    return fetch_daily_history(symbol, start=start, end=end, limit=limit, proxy=proxy)


def _most_recent_closed_day(market, end):
    now = datetime.now(UTC)
    today = now.astimezone(TIMEZONES[market]).date()
    try:
        calendar = exchange_calendars.get_calendar(CALENDARS[market])
        label = calendar.date_to_session(min(end or today, today), direction="previous")
        if calendar.session_close(label) > now:
            label = calendar.previous_session(label)
        return label.date()
    except ValueError:
        return None


def fetch_history(
    symbol: str, *, start: date | None = None, end: date | None = None, limit: int = 100,
    proxy: str | None = None, provider: str | None = None,
) -> MarketHistory:
    """Read daily OHLC. Passing provider pins the origin for replay and tracking."""
    symbol, market, _ = market_identity(symbol)
    if not 1 <= limit <= 640 or (start and end and start > end):
        raise ValueError("Invalid history date range or limit")
    sources = {"longbridge": _history_longbridge, "tencent": _history_tencent}
    if provider == "schwab":
        raise ProviderUnavailable("schwab: no verified unadjusted daily history mode")
    if provider is not None:
        if provider not in sources:
            raise ProviderUnavailable(f"{provider}: daily history capability unavailable for {market}")
        sources = {provider: sources[provider]}
    required_day = _most_recent_closed_day(market, end) if provider is None else None
    reasons = []
    for name, function in sources.items():
        try:
            result = function(symbol, start, end, limit, proxy)
            if not result.bars or result.source != name or result.adjustment != "none":
                raise ProviderUnavailable("Missing bars or inconsistent data source")
            if required_day is not None and result.bars[-1].day < required_day:
                raise ProviderUnavailable("Latest completed daily bar is missing")
            return result
        except Exception as error:
            reasons.append(f"{name}: {_error_label(error)}")
    raise ProviderUnavailable("; ".join(reasons))


def _cut_expiries(expiries, lower, upper, target, limit):
    valid = [expiry for expiry in expiries if lower <= expiry <= upper]
    return sorted(set(valid), key=lambda expiry: (abs((expiry - target).days), expiry))[:limit]


def _option_row(symbol, strike, expiry, bid, ask, volume, open_interest, stamp, time_basis, iv):
    return {
        "symbol": symbol, "strike": strike, "expiry": expiry, "bid": bid, "ask": ask,
        "volume": volume, "open_interest": open_interest, "timestamp": stamp,
        "time_basis": time_basis, "implied_volatility": iv,
    }


def _options_longbridge(symbol, option_type, reference_price, lower, upper, target, _proxy):
    context = _longbridge()
    expiries = _cut_expiries(context.option_chain_expiry_date_list(symbol), lower, upper, target, 1)
    if not expiries:
        return []
    expiry = expiries[0]
    rights = context.option_chain_info_by_date(symbol, expiry)
    side = "call_symbol" if option_type == "CALL" else "put_symbol"
    strikes = sorted(rights, key=lambda row: abs(float(row.strike_price) - reference_price))
    ids = [getattr(row, side) for row in strikes if row.standard and getattr(row, side)][:4]
    if not ids:
        return []
    output = []
    for row in context.option_quote(ids):
        depth = context.depth(row.symbol)
        if not depth.bids or not depth.asks:
            continue
        output.append(_option_row(
            row.symbol, row.strike_price, row.expiry_date, depth.bids[0].price, depth.asks[0].price,
            row.volume, row.open_interest, _timestamp(row.timestamp, "US"), "last_trade", row.implied_volatility,
        ))
    return output


def _options_schwab(symbol, option_type, _reference_price, lower, upper, _target, proxy):
    with _schwab_client(proxy) as client:
        payload = _schwab_get(client, "/chains", {
            "symbol": symbol.removesuffix(".US"),
            "contractType": option_type,
            "strikeCount": 12,
            "includeUnderlyingQuote": "false",
            "strategy": "SINGLE",
            "fromDate": lower.isoformat(),
            "toDate": upper.isoformat(),
        })
    output = []
    for key, strikes in payload.get(f"{option_type.lower()}ExpDateMap", {}).items():
        expiry = date.fromisoformat(key.split(":", 1)[0])
        for rows in strikes.values():
            for row in rows:
                if row.get("nonStandard") or row.get("mini"):
                    continue
                quote_stamp = _timestamp(row.get("quoteTimeInLong"), "US")
                stamp = quote_stamp or _timestamp(row.get("tradeTimeInLong"), "US")
                iv = _number(row.get("volatility"))
                output.append(_option_row(
                    row.get("symbol"), row.get("strikePrice"), expiry, row.get("bid"), row.get("ask"),
                    row.get("totalVolume"), row.get("openInterest"), stamp,
                    "quote" if quote_stamp else "last_trade", iv / 100 if iv is not None and iv >= 0 else None,
                ))
    return output


def _options_yfinance(symbol, option_type, _reference_price, lower, upper, target, proxy):
    from curl_cffi.requests import Session
    import yfinance

    with Session(impersonate="chrome", timeout=8, trust_env=False, proxy=proxy) as session:
        ticker = yfinance.Ticker(symbol.removesuffix(".US"), session=session)
        expiries = _cut_expiries(map(date.fromisoformat, ticker.options), lower, upper, target, 2)
        output = []
        for expiry in expiries:
            chain = ticker.option_chain(expiry.isoformat())
            contracts = chain.calls if option_type == "CALL" else chain.puts
            if contracts is None:
                continue
            for record in contracts.to_dict(orient="records"):
                if record.get("contractSize") not in (None, "REGULAR"):
                    continue
                output.append(_option_row(
                    record.get("contractSymbol"), record.get("strike"), expiry, record.get("bid"),
                    record.get("ask"), record.get("volume"), record.get("openInterest"),
                    _timestamp(record.get("lastTradeDate"), "US"), "last_trade", record.get("impliedVolatility"),
                ))
        return output


def option_sources(symbol, option_type, reference_price, lower, upper, target, proxy):
    """Yield each source independently, allowing empty or stale chains to degrade."""
    market = market_identity(symbol)[1]
    if market == "HK":
        sources = (("hkex", _options_hkex),) if symbol not in INDEX_CODES else ()
    elif market == "CN":
        sources = (("sse", _options_sse),) if symbol in SSE_ETF_OPTIONS else ()
    else:
        sources = (("longbridge", _options_longbridge), ("schwab", _options_schwab), ("yfinance", _options_yfinance))
    for source, fetch in sources:
        try:
            yield source, fetch(symbol, option_type, reference_price, lower, upper, target, proxy), None
        except Exception as error:
            yield source, [], _error_label(error)


def fetch_market_temperature(market: str) -> dict:
    """Read the optional Longbridge market temperature, preserving unavailable state."""
    market = market.strip().upper()
    if market not in CALENDARS:
        raise ValueError("market must be US, HK, or CN")
    report = {
        "market": market, "source": "longbridge", "status": "unavailable",
        "temperature": None, "description": None, "sentiment": None, "valuation": None,
        "source_time": None, "error": None,
    }
    try:
        from longport.openapi import Market

        row = _longbridge().market_temperature(getattr(Market, market))
        temperature = _number(row.temperature)
        stamp = _timestamp(row.timestamp, market)
        if temperature is None or stamp is None:
            raise ProviderUnavailable("No valid market temperature and timestamp")
        report.update(
            status="available", temperature=temperature, description=row.description,
            sentiment=_number(row.sentiment), valuation=_number(row.valuation), source_time=stamp.isoformat(),
        )
    except Exception as error:
        report["error"] = _error_label(error)
    return report

SSE_OPTION_CATALOG = "https://www.sse.com.cn/disclosure/optioninfo/preinfo/"
SSE_OPTION_QUERY = "https://query.sse.com.cn/commonQuery.do"
SSE_OPTION_QUOTE = "https://yunhq.sse.com.cn:32042/v1/sho"
SSE_ETF_OPTIONS = {"510050.SH", "510300.SH", "510500.SH", "588000.SH", "588080.SH"}
HKEX_OPTION_SEARCH = "https://www.hkex.com.hk/eng/sorc/options/stock_options_search.aspx?sc_site=market_website"
HKEX_OPTION_DETAIL = "https://www.hkex.com.hk/eng/sorc/options/stock_options_detail.aspx"


def _web_number(value):
    return _number(value.replace(",", "")) if isinstance(value, str) else _number(value)


def _sse_contracts(client, code, month):
    rows = []
    for page in range(1, 4):
        response = client.get(SSE_OPTION_QUERY, params={
            "sqlId": "SSE_ZQPZ_YSP_GGQQZSXT_XXPL_DRHY_SEARCH_L",
            "isPagination": "true", "securityId": code, "expireDate": f"{month:%Y%m}",
            "pageHelp.pageSize": 100, "pageHelp.pageNo": page,
            "pageHelp.beginPage": page, "pageHelp.endPage": page, "pageHelp.cacheSize": 1,
        }, headers={"Referer": SSE_OPTION_CATALOG})
        response.raise_for_status()
        payload = response.json()
        page_help = payload.get("pageHelp") or {}
        rows.extend(payload.get("result") or page_help.get("data") or [])
        if page >= int(page_help.get("pageCount") or 1):
            break
    return rows


def _sse_snapshot(client, contract):
    identity, trading_code, expiry, strike, multiplier = contract
    response = client.get(f"{SSE_OPTION_QUOTE}/snap/{identity}", params={
        "select": "code,contractid,ask,bid,volume,open_interest,tradephase",
    }, headers={"Referer": "https://www.sse.com.cn/assortment/options/price/"})
    response.raise_for_status()
    payload = response.json()
    row = payload.get("snap") or []
    if len(row) != 7 or str(row[0]) != identity or row[1] != trading_code:
        return None
    ask, bid = row[2], row[3]
    if not (isinstance(ask, list) and isinstance(bid, list) and min(len(ask), len(bid)) >= 2):
        return None
    ask_size, bid_size = _number(ask[1]), _number(bid[1])
    if not ask_size or ask_size < 0 or not bid_size or bid_size < 0:
        return None
    source_time = datetime.strptime(
        f"{int(payload['date']):08d}{int(payload['time']):06d}", "%Y%m%d%H%M%S",
    ).replace(tzinfo=TIMEZONES["CN"])
    return {
        **_option_row(trading_code, strike, expiry, bid[0], ask[0], row[4], row[5], source_time,
                      "exchange_snapshot", None),
        "source_url": "https://www.sse.com.cn/assortment/options/price/",
        "contract_id": identity, "contract_size": multiplier, "currency": "CNY",
        "price_unit": "per_etf_unit", "bid_size": bid_size, "ask_size": ask_size,
        "open_interest_basis": "exchange_snapshot",
    }


def _options_sse(symbol, option_type, reference_price, lower, upper, target, proxy):
    code = symbol.removesuffix(".SH")
    right = "C" if option_type == "CALL" else "P"
    contracts = []
    with httpx.Client(timeout=8, proxy=proxy, trust_env=False) as client:
        response = client.get(f"{SSE_OPTION_QUOTE}/list/exchange/stockexpire",
                              params={"select": "stockid,expiremonth"})
        response.raise_for_status()
        months = []
        for item in response.json().get("list", []):
            if str(item[0]) != code:
                continue
            month = datetime.strptime(str(item[1]), "%Y%m").date()
            if lower.replace(day=1) <= month <= upper.replace(day=1):
                months.append(month)
        for month in sorted(set(months)):
            for row in _sse_contracts(client, code, month):
                identity, trading_code = str(row.get("SECURITY_ID", "")), row.get("CONTRACT_ID", "")
                if not re.fullmatch(r"[0-9]{8}", identity):
                    continue
                if not re.fullmatch(rf"{code}{right}[0-9]{{4}}M[0-9]{{5}}", trading_code):
                    continue
                if row.get("DELISTFLAG") == "是" or row.get("CHANGEFLAG") == "是":
                    continue
                try:
                    expiry = date.fromisoformat(row["EXPIRE_DATE"])
                except (KeyError, TypeError, ValueError):
                    continue
                strike = _web_number(row.get("EXERCISE_PRICE"))
                multiplier = _web_number(row.get("CONTRACT_UNIT"))
                if strike and multiplier and lower <= expiry <= upper and abs(strike / reference_price - 1) <= 0.08:
                    contracts.append((identity, trading_code, expiry, strike, int(multiplier)))
        contracts.sort(key=lambda row: (abs((row[2] - target).days), abs(row[3] - reference_price)))
        return _pull_option_snapshots(lambda contract: _sse_snapshot(client, contract), contracts[:6])


def _html_text(value):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value)).split())


def _html_cells(value):
    return [_html_text(cell) for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", value, re.I | re.S)]


def _hkex_search(client, action, code, right, expiry=None):
    payload = {
        "action": "ajax", "type": action, "otype": "ucode", "code": code, "wtype": right,
        "mdate": expiry.isoformat() if expiry else "All", "moneyness1": -8, "moneyness2": 8,
        "premium1": 0, "premium2": 10, "ordering": "ucode_asc", "page": 1,
    }
    response = client.post(HKEX_OPTION_SEARCH, data=payload, headers={
        "Referer": HKEX_OPTION_SEARCH, "X-Requested-With": "XMLHttpRequest",
    })
    response.raise_for_status()
    if "SORC_HACK_HANWEB_END" not in response.text:
        raise ProviderUnavailable("Unexpected HKEX search response")
    return response.text.partition("<!--SORC_HACK_HANWEB_END-->")[2]


def _hkex_snapshot(client, contract, code, option_type):
    option_id, hkats, expiry, strike = contract
    response = client.get(HKEX_OPTION_DETAIL, params={"oID": option_id, "ucode": code})
    response.raise_for_status()
    html = response.text
    update = re.search(
        r"Last\s+Updated:\s*(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2})\s*"
        r"\(\s*All data delayed at least\s+(\d+)\s+minutes\s*\)", html, re.I,
    )
    if not update:
        return None
    detail = re.split(r'\bid=["\']detail_page["\']', html, maxsplit=1)
    if len(detail) != 2:
        return None
    fields = _html_cells(detail[1])
    right = "Call" if option_type == "CALL" else "Put"

    def field(name):
        for i, value in enumerate(fields):
            if value == name and i < len(fields) - 1:
                return fields[i + 1]
            if value.startswith(name + " "):
                return value.removeprefix(name).strip()
        return ""

    parts = field("Bid / Ask").split("/")
    bid, ask = map(str.strip, parts) if len(parts) == 2 else ("", "")
    currency = field("Currency")
    multiplier = _web_number(field("Contract Size (Shares)"))
    recorded_strike = _web_number(field("Strike"))
    if (currency != "HKD" or not multiplier or strike != recorded_strike
            or field("Expiry (D/M/Y)") != f"{expiry:%d/%m/%Y}" or field("Call / Put") != right):
        return None
    iv = _web_number(field("Implied Volatility (%)"))
    update_time = datetime.strptime(" ".join(update.group(1).split()), "%d/%m/%Y %H:%M")
    stamp = update_time.replace(tzinfo=TIMEZONES["HK"])
    return {
        **_option_row(f"{hkats} {expiry:%Y-%m-%d} {right.upper()} {strike:g}", strike, expiry,
                      _web_number(bid), _web_number(ask), _web_number(field("Volume")),
                      _web_number(field("Previous Day Gross Open Interest")), stamp,
                      "exchange_delayed_snapshot", iv / 100 if iv is not None else None),
        "source_url": str(response.url), "contract_id": option_id, "contract_size": int(multiplier),
        "currency": currency, "price_unit": "per_share", "delay_minutes_min": int(update.group(2)),
        "open_interest_basis": "previous_day_gross",
    }


def _options_hkex(symbol, option_type, reference_price, lower, upper, target, proxy):
    code = symbol.removesuffix(".HK")
    right = "C" if option_type == "CALL" else "P"
    with httpx.Client(timeout=8, proxy=proxy, trust_env=False) as client:
        options = _hkex_search(client, "initOption", code, right)
        dates = re.findall(r'<option\s+value=[\'"](\d{4}-\d{2}-\d{2})', options, re.I)
        expiries = _cut_expiries(map(date.fromisoformat, dates), lower, upper, target, 1)
        if not expiries:
            return []
        expiry = expiries[0]
        html = _hkex_search(client, "search", code, right, expiry)
        contracts = []
        for html_row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.I | re.S):
            fields = _html_cells(html_row)
            link = re.search(r"\boID=(\d+)&(?:amp;)?ucode=(\d{5})\b", html_row)
            if not (link and len(fields) == 19 and fields[3] == code == link.group(2)):
                continue
            if fields[7] != f"{expiry:%d/%m/%y}" or fields[6].upper() != option_type:
                continue
            strike = _web_number(fields[8])
            if strike and (_web_number(fields[17]) or 0) >= 1 and (_web_number(fields[18]) or 0) >= 50:
                contracts.append((link.group(1), fields[5], expiry, strike))
        contracts.sort(key=lambda row: abs(row[3] - reference_price))
        return _pull_option_snapshots(lambda contract: _hkex_snapshot(client, contract, code, option_type),
                                      contracts[:5])


def _pull_option_snapshots(fetch, contracts):
    if not contracts:
        return []

    def read(contract):
        try:
            return fetch(contract), None
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as error:
            return None, _error_label(error)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(read, contracts))
    failures = [error for _, error in results if error]
    if len(failures) == len(results):
        raise ProviderUnavailable(f"No option snapshot could be read ({failures[0]})")
    return [row for row, _ in results if row is not None]


def fetch_future_quote(quote_symbol: str, proxy: str | None = None) -> dict | None:
    """Best-effort reference quote for a continuous futures contract via Yahoo Finance."""
    if not isinstance(quote_symbol, str) or not re.fullmatch(r"[A-Z0-9]{1,8}=F", quote_symbol.strip().upper()):
        return None
    ticker_code = quote_symbol.strip().upper()
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker_code}"
    try:
        with httpx.Client(timeout=5, proxy=proxy, trust_env=False, headers=HEADERS) as client:
            response = client.get(url, params={"interval": "1d", "range": "2d"})
            response.raise_for_status()
            payload = response.json()
        result = (payload.get("chart") or {}).get("result") or []
        if not result or not isinstance(result[0], dict):
            return None
        meta = result[0].get("meta") or {}
        price = meta.get("regularMarketPrice")
        prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
        stamp = meta.get("regularMarketTime")
        if not (isinstance(price, (int, float)) and math.isfinite(price) and price > 0):
            return None
        change_pct = None
        if isinstance(prev_close, (int, float)) and math.isfinite(prev_close) and prev_close > 0:
            change_pct = round(100.0 * (price / prev_close - 1.0), 4)
        source_time = (
            datetime.fromtimestamp(int(stamp), UTC).isoformat()
            if isinstance(stamp, (int, float)) and stamp > 0 else None
        )
        return {
            "source": "yfinance",
            "quote_symbol": ticker_code,
            "price": round(float(price), 4),
            "change_pct": change_pct,
            "source_time": source_time,
        }
    except (httpx.HTTPError, ValueError, TypeError, KeyError, OSError):
        return None
