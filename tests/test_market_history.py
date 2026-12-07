from datetime import date, timedelta

import httpx
import pytest

import market_history as history


def test_history_uses_tencent_quote_symbol_and_raw_inclusive_date_range(monkeypatch):
    quote_fields = ["", "SPDR S&P 500 ETF", "SPY.AM"]
    raw = (
        ("2026-09-14", "100", "101", "102", "99", "144"),
        ("2026-09-17", "103", "102", "104", "101", "130"),
        ("2026-09-16", "101", "103", "105", "100", "203"),
        ("2026-09-18", "102", "104", "106", "100", "156"),
    )
    client = httpx.Client

    def reply(request):
        if request.url.host == "qt.gtimg.cn":
            assert request.url.path == "/q=usSPY"
            return httpx.Response(200, content=f'v_usSPY="{"~".join(quote_fields)}";'.encode())
        assert request.url.path == "/appstock/app/fqkline/get"
        assert request.url.params["param"] == "usSPY.AM,day,2026-09-16,2026-09-17,10,"
        return httpx.Response(200, json={"code": 0, "data": {"usSPY.AM": {"day": raw}}})

    monkeypatch.setattr(history.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply)))
    result = history.fetch_daily_history("spy.us", start=date(2026, 9, 16), end=date(2026, 9, 17), limit=10)
    assert (result.symbol, result.market, result.source, result.adjustment) == ("SPY.US", "US", "tencent", "none")
    assert result.bars == (
        history.Bar(date(2026, 9, 16), 101, 105, 100, 103, 203),
        history.Bar(date(2026, 9, 17), 103, 104, 101, 102, 130),
    )


def test_history_refuses_adjusted_data(monkeypatch):
    client = httpx.Client

    def reply(request):
        assert request.url.params["param"] == "hk00700,day,,,100,"
        rows = [["2026-09-16", "100", "101", "102", "99", "144"]]
        return httpx.Response(200, json={"code": 0, "data": {"hk00700": {"qfqday": rows}}})

    monkeypatch.setattr(history.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply)))
    with pytest.raises(ValueError, match="no unadjusted daily bars"):
        history.fetch_daily_history("700.HK")


def test_technical_snapshot_reuses_the_sibling_analyzer():
    first = date(2026, 9, 1)
    bars = [
        history.Bar(first + timedelta(days=index), 100 + index, 101 + index, 99 + index, 100 + index)
        for index in range(20)
    ]
    snapshot = history.technical_snapshot(bars)
    assert snapshot == {
        "as_of": "2026-09-20",
        "range_start": "2026-09-01",
        "bar_count": 20,
        "close": 119,
        "ma5": 117,
        "ma20": 109.5,
        "rsi14": 100,
        "atr14": 2,
        "support": 99,
        "resistance": 120,
    }
    with pytest.raises(ValueError, match="chronological"):
        history.technical_snapshot(bars[::-1])
