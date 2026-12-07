from datetime import UTC, date, datetime, timedelta
import json
from zoneinfo import ZoneInfo

import pytest

import market_providers as market
from market_history import Bar, MarketHistory


def _quote(source, stamp, stale):
    return {"source": source, "source_time": stamp.isoformat(), "price": 100.0, "stale": stale}


def test_quotes_degrade_on_expired_and_stale_sources(monkeypatch):
    stamp = datetime(2026, 9, 16, 15, tzinfo=UTC)

    class ExpiredError(Exception):
        code = 401003

    def expired(*_):
        raise ExpiredError("Fake secret in upstream exception")

    monkeypatch.setattr(market, "_quote_longbridge", expired)
    monkeypatch.setattr(market, "_quote_schwab", lambda *_: _quote("schwab", stamp, True))
    monkeypatch.setattr(market, "_quote_tencent", lambda *_: _quote("tencent", stamp, False))
    result = market.fetch_quote("SPY.US")
    assert result["source"] == "tencent"
    assert [item["status"] for item in result["attempts"]] == ["unavailable", "stale", "used"]
    assert "401003" in result["attempts"][0]["error"]
    assert "Fake secret" not in str(result)


def test_quotes_preserve_staleness_if_all_sources_are_outdated(monkeypatch):
    stamp = datetime(2026, 9, 16, 15, tzinfo=UTC)
    monkeypatch.setattr(market, "_quote_longbridge", lambda *_: _quote("longbridge", stamp, True))
    monkeypatch.setattr(market, "_quote_tencent", lambda *_: _quote("tencent", stamp + timedelta(minutes=1), True))
    result = market.fetch_quote("HSI.HK")
    assert result["source"] == "tencent"
    assert result["stale"]
    assert [item["source"] for item in result["attempts"]] == ["longbridge", "tencent"]


def test_freshness_accounts_for_us_weekend_and_hk_lunch():
    us = ZoneInfo("America/New_York")
    friday_close = datetime(2026, 9, 18, 16, 0, tzinfo=us)
    saturday = datetime(2026, 9, 19, 12, 0, tzinfo=us)
    assert not market.quote_stale("US", friday_close, saturday)
    assert market.quote_stale("US", friday_close - timedelta(minutes=21), saturday)

    hk = ZoneInfo("Asia/Hong_Kong")
    close_for_lunch = datetime(2026, 9, 16, 12, 0, tzinfo=hk)
    assert not market.quote_stale("HK", close_for_lunch, close_for_lunch + timedelta(minutes=40))
    assert market.quote_stale("HK", close_for_lunch, close_for_lunch + timedelta(minutes=85))


def test_pinning_history_does_not_silently_switch_providers(monkeypatch):
    requested = []
    bar = Bar(date(2026, 9, 16), 100, 101, 99, 100)

    def empty(*_):
        requested.append("longbridge")
        return MarketHistory("SPY.US", "US", "longbridge", "none", ())

    def raw(*_):
        requested.append("tencent")
        return MarketHistory("SPY.US", "US", "tencent", "none", (bar,))

    monkeypatch.setattr(market, "_history_longbridge", empty)
    monkeypatch.setattr(market, "_history_tencent", raw)

    with pytest.raises(market.ProviderUnavailable, match="schwab: no verified unadjusted daily history mode"):
        market.fetch_history("SPY.US", provider="schwab")
    assert requested == []
    assert market.fetch_history("SPY.US", end=bar.day).source == "tencent"
    assert requested == ["longbridge", "tencent"]

    with pytest.raises(market.ProviderUnavailable, match="longbridge: Missing bars"):
        market.fetch_history("SPY.US", end=bar.day, provider="longbridge")
    assert requested == ["longbridge", "tencent", "longbridge"]


def test_expired_schwab_access_token_does_not_refresh(monkeypatch, tmp_path):
    token_file = tmp_path / "token.json"
    monkeypatch.delenv("SCHWAB_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("SCHWAB_TOKEN_PATH", str(token_file))
    now = datetime.now(UTC)
    token = {"created_at": (now - timedelta(hours=1)).isoformat(), "access_token": "fake-access", "expires_in": 1800}
    token_file.write_text(json.dumps(token), encoding="utf-8")

    with pytest.raises(market.ProviderUnavailable, match="Saved access token has expired"):
        market._schwab_access_token()
    assert token_file.read_text(encoding="utf-8") == json.dumps(token)

    token["created_at"] = (now - timedelta(minutes=1)).isoformat()
    token_file.write_text(json.dumps(token), encoding="utf-8")
    assert market._schwab_access_token() == "fake-access"


def test_market_temperature_uses_read_only_sdk_and_no_synthetic_fallback(monkeypatch):
    from types import SimpleNamespace
    from longport.openapi import Market

    stamp = datetime(2026, 9, 16, 15, tzinfo=UTC)

    def temperature(value):
        assert value == Market.HK
        return SimpleNamespace(temperature=51, description="Moderate", sentiment=40, valuation=61, timestamp=stamp)

    monkeypatch.setattr(market, "_longbridge", lambda: SimpleNamespace(market_temperature=temperature))
    result = market.fetch_market_temperature("hk")
    assert result["status"] == "available" and result["temperature"] == 51
    assert result["source_time"] == stamp.isoformat()

    def expired():
        raise market.ProviderUnavailable("Saved access token has expired")

    monkeypatch.setattr(market, "_longbridge", expired)
    result = market.fetch_market_temperature("US")
    assert result["status"] == "unavailable" and result["temperature"] is None


def test_unpinned_stale_history_degrades_while_fixed_history_stays_pinned(monkeypatch):
    stale_bar = Bar(date(2026, 9, 15), 100, 101, 99, 100)
    current_bar = Bar(date(2026, 9, 16), 100, 101, 99, 100)
    monkeypatch.setattr(market, "_history_longbridge", lambda *_: MarketHistory(
        "SPY.US", "US", "longbridge", "none", (stale_bar,),
    ))
    monkeypatch.setattr(market, "_history_tencent", lambda *_: MarketHistory(
        "SPY.US", "US", "tencent", "none", (current_bar,),
    ))
    assert market.fetch_history("SPY.US", end=current_bar.day).source == "tencent"
    assert market.fetch_history("SPY.US", end=current_bar.day, provider="longbridge").source == "longbridge"
