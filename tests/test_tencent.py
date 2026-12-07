import httpx

from tencent import probe_tencent


def quote_record(symbol, name, provider_symbol, price, timestamp, change_pct):
    fields = [""] * 33
    fields[1:4] = [name, provider_symbol, price]
    fields[30] = timestamp
    fields[32] = change_pct
    return f'v_{symbol}="{"~".join(fields)}";'


def test_three_market_quotes_and_daily_series():
    quote_body = "\n".join(
        (
            quote_record("usAAPL", "苹果", "AAPL.OQ", "195.25", "2026-07-06 16:00:00", "-0.79"),
            quote_record("hk00700", "腾讯控股", "00700", "345.00", "2026/07/07 16:08:15", "-1.43"),
            quote_record("sh600519", "贵州茅台", "600519", "1481.78", "20260707161448", "0.05"),
        )
    ).encode("gb18030")
    series_by_endpoint = {
        "usfqkline": ("usAAPL.OQ", "qfqday"),
        "hkfqkline": ("hk00700", "day"),
        "fqkline": ("sh600519", "qfqday"),
    }

    def respond(request):
        assert request.headers["referer"] == "https://gu.qq.com/"
        if request.url.host == "qt.gtimg.cn":
            assert request.url.path == "/q=usAAPL,hk00700,sh600519"
            return httpx.Response(200, content=quote_body)
        assert request.url.host == "web.ifzq.gtimg.cn"
        endpoint = request.url.path.split("/")[-2]
        symbol, series_key = series_by_endpoint[endpoint]
        assert request.url.params["param"] == f"{symbol},day,,,60,qfq"
        rows = [
            ["2026-07-07", "10", "12", "13", "9", "203"],
            ["2026-07-06", "11", "10", "11", "9", "102", {"event": "example"}],
        ]
        return httpx.Response(200, json={"code": 0, "data": {symbol: {series_key: rows}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = probe_tencent(client)

    assert list(report["quotes"]) == ["US", "HK", "CN"]
    assert report["quotes"]["US"] == {
        "symbol": "usAAPL",
        "provider_symbol": "AAPL.OQ",
        "name": "苹果",
        "price": 195.25,
        "change_pct": -0.79,
        "source_time": "2026-07-06T16:00:00-04:00",
    }
    assert report["quotes"]["HK"]["source_time"] == "2026-07-07T16:08:15+08:00"
    assert report["quotes"]["CN"]["source_time"] == "2026-07-07T16:14:48+08:00"
    assert report["daily_bars"]["HK"] == {
        "symbol": "hk00700",
        "sample_count": 2,
        "latest_date": "2026-07-07",
        "adjustment": "none",
        "series_key": "day",
    }
    assert report["daily_bars"]["US"]["symbol"] == "usAAPL.OQ"
    assert report["daily_bars"]["CN"]["adjustment"] == "qfq"


def test_missing_or_malformed_market_fields_are_isolated():
    us_record = quote_record("usAAPL", "Apple", "AAPL.OQ", "10", "2026-07-06 16:00:00", "0")
    cn_record = quote_record("sh600519", "Sample", "600519", "nan", "20260707160000", "0")

    def respond(request):
        if request.url.host == "qt.gtimg.cn":
            return httpx.Response(200, content=f"{us_record}\n{cn_record}".encode())
        symbol = request.url.params["param"].split(",", 1)[0]
        if symbol == "hk00700":
            return httpx.Response(200, json={"code": 1, "msg": "bad params"})
        row = ["2026-07-07", "10", "12", "13", "9", "203"]
        if symbol == "sh600519":
            row[1] = ""
        return httpx.Response(200, json={"code": 0, "data": {symbol: {"qfqday": [row]}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = probe_tencent(client)

    assert report["quotes"]["US"]["price"] == 10
    assert "missing quote" in report["quotes"]["HK"]["error"]
    assert report["quotes"]["CN"]["error"] == "invalid quote price"
    assert report["daily_bars"]["US"]["sample_count"] == 1
    assert report["daily_bars"]["HK"]["error"] == "provider error 1: bad params"
    assert report["daily_bars"]["CN"]["error"] == "invalid daily bar open"


def test_quote_transport_failure_does_not_skip_daily_requests():
    def respond(request):
        if request.url.host == "qt.gtimg.cn":
            raise httpx.ConnectTimeout("quote service timed out", request=request)
        symbol = request.url.params["param"].split(",", 1)[0]
        row = ["2026-07-07", "10", "12", "13", "9", "203"]
        return httpx.Response(200, json={"code": 0, "data": {symbol: {"qfqday": [row]}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = probe_tencent(client)

    assert all(quote["error"] == "quote service timed out" for quote in report["quotes"].values())
    assert all(bars["sample_count"] == 1 for bars in report["daily_bars"].values())
