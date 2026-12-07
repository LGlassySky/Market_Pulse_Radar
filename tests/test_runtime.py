from datetime import UTC, datetime, timedelta

import httpx
from fastapi.testclient import TestClient

from notifiers import dispatch_notifications, RetryLater
from radar_runtime import signal_statistics
from server import create_app


def signal(signal_id=1, *, origin="live", status="SETTLED", value=1.2, reward_risk=2.5):
    return {
        "id": signal_id, "origin": origin, "market": "US", "symbol": "SPY.US",
        "created_at": datetime.now(UTC).isoformat(), "sources": ["federal_reserve"],
        "plan": {"direction": "LONG", "entry_low": 101, "entry_high": 102, "stop_loss": 100,
                 "take_profit": 107, "reward_risk": reward_risk, "holding_days": 5},
        "latest_result": {"status": status, "return_pct": value},
    }


def test_statistics_count_only_decided_simulations():
    stats = signal_statistics([
        signal(1), signal(2, value=-1.5), signal(3, status="AMBIGUOUS", value=None),
        signal(4, origin="replay"), signal(5, value=0),
    ])
    assert stats["total"] == 4 and stats["settled"] == 3 and stats["wins"] == 1
    assert stats["win_rate"] == 33.33
    assert stats["by_source"]["federal_reserve"]["settled"] == 3
    assert stats["by_market"]["US"]["settled"] == 3
    assert stats["replay"]["settled"] == 1


def test_manual_submission_webhook_and_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_WEBHOOK_TOKEN", "a-local-test-token")
    app = create_app(tmp_path / "radar.sqlite3", background=False)
    item = {"title": "Public policy release", "url": "https://example.com/release", "body": "正文"}
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/api/state").json()["stats"]["win_rate"] is None
        assert client.post("/api/news", json=item, headers={"origin": "http://evil.example"}).status_code == 403
        manual = client.post("/api/news", json=item).json()
        assert manual["result"]["created_events"] == 1
        repeated = client.post("/api/news", json=item).json()
        assert repeated["event_id"] == manual["event_id"] and repeated["result"]["already_seen"] == 1
        assert client.post("/api/webhook", json=item).status_code == 401
        valid = client.post("/api/webhook", json=item,
                            headers={"Authorization": "Bearer a-local-test-token"})
        assert valid.status_code == 201 and valid.json()["event_id"] == manual["event_id"]
        events = client.get("/api/state").json()["events"]
        assert len(events) == 1
        assert sorted(report["source"] for report in events[0]["sources"]) == ["manual", "webhook"]
        assert all(report["url"] == item["url"] for report in events[0]["sources"])


def test_dry_run_is_idempotent_and_skips_historical_signals(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_NOTIFY_MODE", "dry-run")
    source = [signal(), signal(2, origin="replay"), signal(3, reward_risk=1.6)]
    db = tmp_path / "radar.sqlite3"
    first = dispatch_notifications(db, source)
    assert {(entry["signal_id"], entry["channel"], entry["status"]) for entry in first} == {
        (1, "email", "dry_run"), (1, "discord", "dry_run"), (3, "discord", "dry_run")
    }
    assert dispatch_notifications(db, source) == []


def test_safe_retry_and_uncertain_delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_NOTIFY_MODE", "live")
    monkeypatch.setenv("RADAR_DISCORD_WEBHOOK", "https://discord.com/api/webhooks/mock")
    for name in ("RADAR_SMTP_HOST", "RADAR_SMTP_FROM", "RADAR_SMTP_TO"):
        monkeypatch.delenv(name, raising=False)
    calls = []

    def rate_limit_then_uncertain(title, description):
        calls.append((title, description))
        if len(calls) == 1:
            raise RetryLater(10)
        raise httpx.ReadTimeout("acknowledgment lost")

    monkeypatch.setattr("notifiers._send_discord", rate_limit_then_uncertain)
    db = tmp_path / "radar.sqlite3"
    now = datetime.now(UTC)
    source = [signal()]
    assert dispatch_notifications(db, source, now)[0]["status"] == "retry"
    assert dispatch_notifications(db, source, now + timedelta(seconds=2)) == []
    assert dispatch_notifications(db, source, now + timedelta(seconds=11))[0]["status"] == "uncertain"
    assert dispatch_notifications(db, source, now + timedelta(seconds=30)) == []
    assert len(calls) == 2



def test_smtp_delivery_uses_tls_and_message_fields(monkeypatch):
    monkeypatch.setenv("RADAR_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("RADAR_SMTP_PORT", "465")
    monkeypatch.setenv("RADAR_SMTP_FROM", "radar@example.com")
    monkeypatch.setenv("RADAR_SMTP_TO", "desk@example.com")
    monkeypatch.setenv("RADAR_SMTP_USER", "radar")
    monkeypatch.setenv("RADAR_SMTP_PASSWORD", "fixture-password")
    captured = {}

    class Connection:
        def __init__(self, host, port, *, timeout, context):
            captured["connection"] = (host, port, bool(context))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def login(self, user, password):
            captured["logged_in"] = (user, bool(password))

        def send_message(self, message):
            captured["message"] = message

    monkeypatch.setattr("notifiers.smtplib.SMTP_SSL", Connection)
    from notifiers import _send_email
    _send_email("测试信号", "测试邮件")
    assert captured["connection"] == ("smtp.example.com", 465, True)
    assert captured["logged_in"] == ("radar", True)
    assert captured["message"]["To"] == "desk@example.com"
    assert captured["message"].get_content().strip() == "测试邮件"


def test_paste_default_does_not_send_manually_supplied_text(monkeypatch):
    from signal_engine import analyze_event
    sent = []

    def classify(evidence, symbol, snapshot):
        sent.append(evidence)
        return {"direction": "WATCH", "reason": "Test fixture", "model": "stub"}

    monkeypatch.setattr("signal_engine._llm_decision", classify)
    data = {"sources": [{"source": "manual", "title": "Manual note", "body": "Example note."}]}
    values = {"close": 100, "atr14": 2, "ma5": 99}
    assert analyze_event(data, "SPY.US", values)["model"] == "manual_rules"
    assert sent == []
    assert analyze_event(data, "SPY.US", values, mode="llm")["model"] == "stub"
    assert sent == [[{"source": "manual", "title": "Manual note", "body": "Example note.",
                     "url": None, "published_at": None}]]


def test_auto_route_uses_the_market_of_the_policy():
    from radar_runtime import auto_symbol

    def event(title):
        return {"title": title, "sources": [{"source": "sina_7x24"}]}

    assert auto_symbol(event("欧洲央行首席经济学家谈货币政策")) is None
    assert auto_symbol(event("美国财政部拍卖四个月期国债")) is None
    assert auto_symbol(event("美联储公布货币政策决定")) == "SPY.US"
    assert auto_symbol(event("香港证监会公布市场规则")) == "02800.HK"
    assert auto_symbol(event("中国人民银行决定下调存款准备金率")) == "510300.SH"


def test_notification_message_includes_derivatives_summary():
    from notifiers import _message

    enriched = {
        **signal(1),
        "tools": {
            "etfs": [{"symbol": "UPRO.US", "multiple": 3}],
            "options": {
                "items": [{"symbol": "SPY261218C00590000", "expiry": "2026-12-18", "contract_notional": 410.0}],
                "strategy_advice": {"strategy": "单腿买入平值/轻度虚值 认购 (Call)"},
            },
            "futures": {
                "status": "available",
                "items": [{"symbol": "MES", "label": "微型标普 500 指数期货", "multiplier": "5 USD / 点",
                           "action_label": "做多开仓", "quote": {"price": 5920.25}}],
            },
        },
    }
    title, description = _message(enriched)
    assert "SPY.US LONG" in title
    assert "UPRO.US(3x)" in description
    assert "SPY261218C00590000" in description
    assert "做多开仓 MES" in description
