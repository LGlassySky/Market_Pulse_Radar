from datetime import datetime, timedelta

import pytest

import instruments
from market_providers import TIMEZONES


def test_etf_direction_and_benchmark_mappings():
    report = instruments.tool_candidates("HSI.HK", "SHORT", 100, 5)
    assert report["options"]["status"] == "unavailable"
    assert [(row["symbol"], row["multiple"], row["rebalance"]) for row in report["etfs"]] == [
        ("07500.HK", -2, "daily")
    ]
    assert report["etfs"][0]["reference"].startswith("https://www.hkex.com.hk/")
    assert instruments.tool_candidates("000300.SH", "LONG", 100, 5)["etfs"] == []
    assert instruments.tool_candidates("SPY.US", "WATCH", None, None)["etfs"] == []


def test_option_candidates_fallback_and_screen_spread_age_volume(monkeypatch):
    now = datetime.now(TIMEZONES["US"])
    called = []

    def sources(symbol, option_type, price, lower, upper, target, proxy):
        called.append((symbol, option_type, price, lower, upper, target, proxy))
        good = {
            "symbol": "VALID", "expiry": target, "timestamp": now, "strike": 100,
            "bid": 2, "ask": 2.2, "volume": 54, "open_interest": 230,
            "time_basis": "last_trade", "implied_volatility": 0.65,
        }
        yield "longbridge", [], "Access token has expired"
        yield "schwab", [{**good, "symbol": "OUTDATED", "timestamp": now - timedelta(days=10)}], None
        yield "yfinance", [
            {**good, "symbol": "NO_VOLUME", "volume": 0},
            {**good, "symbol": "WIDE_SPREAD", "ask": 5},
            {**good, "symbol": "DEEP_OTM", "strike": 50},
            {**good, "symbol": "EARLY", "expiry": lower - timedelta(days=1)},
            good,
        ], None

    monkeypatch.setenv("RADAR_HIGH_IV_THRESHOLD", "0.60")
    monkeypatch.setattr(instruments, "option_sources", sources)
    report = instruments.tool_candidates("SPY.US", "SHORT", 100, 5, proxy="http://localhost:1")
    options = report["options"]
    assert options["source"] == "yfinance" and options["status"] == "available"
    assert [item["status"] for item in options["attempts"]] == ["unavailable", "no_match", "available"]
    assert called[0][:3] == ("SPY.US", "PUT", 100)
    assert called[0][-1] == "http://localhost:1"
    assert len(options["items"]) == 1
    row = options["items"][0]
    assert row["symbol"] == "VALID" and row["dte"] == 21 and row["type"] == "PUT"
    assert row["mid"] == 2.1 and row["spread_pct"] == pytest.approx(9.5238)
    assert row["source_time"] == now.isoformat() and row["time_basis"] == "last_trade"
    assert options["dte_window"] == {"minimum": 14, "maximum": 21, "target": 21, "unit": "calendar_days"}
    assert row["high_iv"] and options["high_iv_threshold"] == 0.60
    assert options["alternatives_note"]


def test_unpriced_local_derivatives_catalog_only_returns_related_products():
    products = {
        "510050.SH": {"510050.SH", "HO", "IH"},
        "000300.SH": {"510300.SH", "IO", "IF"},
        "510500.SH": {"510500.SH", "IC"},
        "588000.SH": {"588000.SH"},
        "HSTECH.HK": {"HTI"},
        "00700.HK": {"HKEX"},
    }
    for symbol, expected in products.items():
        options = instruments.tool_candidates(symbol, "WATCH", None, None)["options"]
        assert options["status"] == "unavailable" and options["items"] == []
        assert {row["symbol"] for row in options["catalog"]} == expected
        assert all(row["reference"].startswith("https://") for row in options["catalog"])
    assert instruments.tool_candidates("600519.SH", "LONG", 100, 5)["options"]["catalog"] == []


def test_futures_recommendations_tier_priority_and_optional_quotes(monkeypatch):
    def fake_quote(quote_symbol, proxy=None):
        if quote_symbol == "MES=F":
            return {"source": "yfinance", "quote_symbol": "MES=F", "price": 5920.25, "change_pct": 0.45}
        return None

    monkeypatch.setattr(instruments, "fetch_future_quote", fake_quote)
    us_short = instruments.tool_candidates("SPY.US", "SHORT", 590.0, 5, fetch_futures_quotes=True)
    futures = us_short["futures"]
    assert futures["status"] == "available"
    assert [row["symbol"] for row in futures["items"]] == ["MES", "ES"]
    assert futures["items"][0]["action"] == "SELL_TO_OPEN"
    assert futures["items"][0]["quote"]["price"] == 5920.25
    assert futures["strategy_advice"]["preferred_symbol"] == "MES"
    assert "保证金" in futures["strategy_advice"]["risk_notice"]

    cn_long = instruments.tool_candidates("000300.SH", "LONG", 4000.0, 2)
    assert [row["symbol"] for row in cn_long["futures"]["items"]] == ["CN", "IF"]
    assert cn_long["futures"]["items"][0]["action"] == "BUY_TO_OPEN"

    hk_watch = instruments.tool_candidates("HSI.HK", "WATCH", None, None)
    assert hk_watch["futures"]["status"] == "watch_only"
    assert [row["symbol"] for row in hk_watch["futures"]["items"]] == ["MHI", "HSI"]
    assert hk_watch["futures"]["items"][0]["action"] == "WATCH"


def test_option_strategy_advice_notional_and_index_proxy(monkeypatch):
    now = datetime.now(TIMEZONES["US"])

    def low_iv_source(symbol, option_type, price, lower, upper, target, proxy):
        yield "yfinance", [{
            "symbol": "SPY_CALL_LOW_IV", "expiry": target, "timestamp": now, "strike": 590.0,
            "bid": 4.0, "ask": 4.2, "volume": 120, "open_interest": 800,
            "time_basis": "last_trade", "implied_volatility": 0.22,
        }], None

    monkeypatch.setattr(instruments, "option_sources", low_iv_source)
    low_iv = instruments.tool_candidates("SPY.US", "LONG", 590.0, 5)
    assert low_iv["options"]["items"][0]["contract_notional"] == 410.0
    assert low_iv["options"]["strategy_advice"]["mode"] == "long_single_leg"
    assert low_iv["options"]["strategy_advice"]["estimated_max_loss_per_contract"] == 410.0

    index_report = instruments.tool_candidates("SPX.US", "SHORT", 5900.0, 5)
    assert index_report["options"]["strategy_advice"]["mode"] == "proxy_etf_option"
    assert index_report["options"]["strategy_advice"]["proxy_symbol"] == "SPY.US"
