from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

from market_history import Bar, MarketHistory
from news_store import NewsItem, ingest_news, list_events
from radar_signals import closed_sessions, prepare_signal, run_tracking
from signal_store import list_signals


def test_us_holiday_and_early_close_are_respected():
    start = date(2026, 11, 25)
    end = date(2026, 11, 27)
    before_close = datetime(2026, 11, 27, 17, tzinfo=UTC)
    after_close = datetime(2026, 11, 27, 18, 1, tzinfo=UTC)
    assert closed_sessions("US", start, end, before_close) == [start]
    assert closed_sessions("US", start, end, after_close) == [start, end]


def test_saved_replay_uses_disjoint_price_windows_and_reuses_plan(tmp_path, monkeypatch):
    db = tmp_path / "radar.sqlite3"
    anchor = date(2026, 9, 16)
    now = datetime(2026, 9, 20, tzinfo=UTC)
    before = [anchor - timedelta(days=index) for index in range(20, 0, -1)]
    after = [anchor + timedelta(days=1), anchor + timedelta(days=2)]
    ingest_news(db, [NewsItem(
        source="federal_reserve", title="Test dated public policy",
        url="https://www.federalreserve.gov/test",
        published_at=datetime(2026, 9, 16, 18, tzinfo=UTC),
    )])
    item = list_events(db, 1)[0]
    calls = []

    def history(symbol, *, start, end, limit, proxy, provider=None):
        calls.append((start, end))
        days = before if end < anchor else after
        bars = tuple(Bar(day, 100, 103 if day == after[-1] else 100.5, 99.5, 100.25)
                     for day in days)
        return MarketHistory(symbol, "US", "tencent", "none", bars)

    def assess(event, symbol, snapshot, *, mode):
        assert snapshot["as_of"] == before[-1].isoformat()
        assert event["id"] == item["id"]
        return {
            "direction": "LONG", "entry_low": 99.9, "entry_high": 100.1,
            "stop_loss": 99.0, "take_profit": 102.5, "reward_risk": 2.1818,
            "holding_days": 5, "entry_wait_sessions": 2,
        }

    monkeypatch.setattr("radar_signals.closed_sessions", lambda market, start, end, now:
                        before if end < anchor else after)
    monkeypatch.setattr("radar_signals.fetch_daily_history", history)
    monkeypatch.setattr("radar_signals.analyze_event", assess)
    args = SimpleNamespace(command="replay", db=db, event_id=item["id"], symbol="SPY.US",
                           mode="rules", market_proxy=None, through=after[-1])
    signal = prepare_signal(args, now)
    assert prepare_signal(args, now)["id"] == signal["id"]
    first = run_tracking(db, signal, args.through, now, None)
    second = run_tracking(db, signal, args.through, now, None)
    assert first == second
    assert first["exit_reason"] == "TAKE_PROFIT"
    assert first["entry_day"] == after[0].isoformat()
    assert calls == [(before[0], before[-1]), (after[0], after[-1]), (after[0], after[-1])]
    saved = list_signals(db, signal_id=signal["id"])
    assert len(saved) == 1 and saved[0]["latest_result"]["status"] == "SETTLED"
