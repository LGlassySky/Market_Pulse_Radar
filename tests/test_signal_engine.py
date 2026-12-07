from decimal import Decimal
import json

import httpx

import pytest

import signal_engine
from signal_engine import analyze_event, build_plan


SNAPSHOT = {
    "as_of": "2026-09-15",
    "close": 100.0,
    "atr14": 2.0,
    "ma5": 100.0,
    "ma20": 99.0,
    "rsi14": 55.0,
    "support": 92.0,
    "resistance": 108.0,
}
FED_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a.htm"
FED_RAISE = "The Committee decided to raise the target range for the federal funds rate."
FED_KEEP = "The Committee decided to maintain the target range for the federal funds rate."


def report(body="", url=FED_URL, source="federal_reserve"):
    return {"source": source, "title": "Federal Reserve issues FOMC statement", "body": body, "url": url}


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_levels_are_ordered_and_ratio_uses_worst_entry(direction):
    plan = build_plan({"direction": direction, "reason": "Test", "holding_days": 5}, SNAPSHOT)

    assert plan["direction"] == direction
    assert plan["entry_wait_sessions"] == 3
    low, high = (Decimal(str(plan[key])) for key in ("entry_low", "entry_high"))
    stop, target = (Decimal(str(plan[key])) for key in ("stop_loss", "take_profit"))
    if direction == "LONG":
        assert stop < low < high < target
        expected = (target - high) / (high - stop)
    else:
        assert target < low < high < stop
        expected = (low - target) / (stop - low)
    assert plan["reward_risk"] == pytest.approx(float(expected), abs=0.00005)


@pytest.mark.parametrize(
    ("updates", "invalid"),
    [
        ({"holding_days": True}, {}),
        ({"holding_days": "5"}, {}),
        ({"entry_wait_sessions": 0}, {}),
        ({"direction": "BUY"}, {}),
        ({}, {"atr14": float("nan")}),
        ({}, {"resistance": 104.0}),
        ({}, {"close": 1.0, "ma5": 1.0}),
    ],
)
def test_invalid_horizon_and_market_levels_become_watch(updates, invalid):
    decision = {"direction": "LONG", "reason": "Test", "holding_days": 5, **updates}
    plan = build_plan(decision, {**SNAPSHOT, **invalid})

    assert plan["direction"] == "WATCH"
    assert plan["entry_low"] is None
    assert plan["reward_risk"] is None


def test_technical_extension_moves_the_entry_zone_before_validation():
    decision = {"direction": "LONG", "reason": "Test", "holding_days": 5}
    plan = build_plan(decision, {**SNAPSHOT, "ma5": 95.0})

    assert plan["direction"] == "LONG"
    assert plan["entry_high"] < SNAPSHOT["close"]


def test_fed_official_article_is_used_when_rss_contains_only_a_headline(monkeypatch):
    def fetch(url):
        assert url == FED_URL
        return FED_RAISE

    monkeypatch.setattr(signal_engine, "_fed_statement", fetch)
    event = {"sources": [report(url=FED_URL + "?utm_source=smoke#top")]}
    plan = analyze_event(event, "SPY.US", SNAPSHOT, mode="rules")

    assert plan["direction"] == "SHORT"
    assert plan["model"] == "rules"
    assert plan["evidence_url"] == FED_URL
    assert "raise" in plan["evidence_summary"]


def test_hold_or_unsupported_benchmark_becomes_watch():
    unchanged = analyze_event({"sources": [report(FED_KEEP)]}, "SPY.US", SNAPSHOT, mode="rules")
    unsupported = analyze_event({"sources": [report(FED_RAISE)]}, "AAPL.US", SNAPSHOT, mode="rules")

    assert unchanged["direction"] == unsupported["direction"] == "WATCH"
    assert "maintained" in unchanged["reason"]


def test_excludes_private_material_and_validates_model_proposal(monkeypatch):
    event = {
        "title": "PRIVATE AGGREGATE TITLE",
        "sources": [
            report("PRIVATE BODY", source="manual"),
            report("UNVERIFIED BODY", url="https://www.federalreserve.gov.example.com/post"),
            report(FED_RAISE),
        ],
    }

    def model(evidence, symbol, snapshot):
        assert len(evidence) == 1
        assert evidence[0]["body"] == FED_RAISE
        return {"direction": "SHORT", "holding_days": 5, "reason": "Test", "entry": -50, "model": "llm:mock"}

    monkeypatch.setattr(signal_engine, "_llm_decision", model)
    plan = analyze_event(event, "SPY.US", SNAPSHOT, mode="llm")

    assert plan["entry_low"] > 0
    assert plan["model"] == "llm:mock"


def test_auto_falls_back_and_explicit_llm_reports_unavailable(monkeypatch):
    def unavailable(*_):
        raise signal_engine.ModelUnavailable("Model key is not configured.")

    monkeypatch.setattr(signal_engine, "_llm_decision", unavailable)
    event = {"sources": [report(FED_RAISE)]}
    auto = analyze_event(event, "SPY.US", SNAPSHOT)
    strict = analyze_event(event, "SPY.US", SNAPSHOT, mode="llm")

    assert auto["direction"] == "SHORT"
    assert auto["model"] == "rules"
    assert auto["model_fallback"] == "Model key is not configured."
    assert strict["direction"] == "WATCH"
    assert strict["model"] == "llm:unavailable"


def test_model_http_adapter_requests_json_and_handles_malformed_provider_output(monkeypatch):
    real_client = httpx.Client
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-only"
        return httpx.Response(200, json={"choices": [{"message": {"content": "unstructured response"}}]})

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(signal_engine.httpx, "Client", client)
    monkeypatch.setattr(signal_engine, "_configured_model",
                        lambda: [signal_engine.ModelCandidate("test-only", "https://example.com/v1",
                                                              "mock-model", "test")])
    plan = analyze_event({"sources": [report(FED_RAISE)]}, "SPY.US", SNAPSHOT, mode="auto")

    assert len(sent) == 1
    assert sent[0]["response_format"] == {"type": "json_object"}
    assert plan["direction"] == "WATCH"
    assert plan["model"] == "llm:mock-model"
    assert "model_fallback" not in plan


@pytest.mark.parametrize("assignment", ["routed", ["disabled", "routed", "missing"]])
def test_registry_routing_and_webui_credentials_are_kept_separate(tmp_path, monkeypatch, assignment):
    monkeypatch.setenv("RADAR_AI_SHARE_DIR", str(tmp_path))
    for name in ("AI_API_KEY", "AI_BASE_URL", "AI_MODEL", "AI_FALLBACK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    package = tmp_path / "stock_ai_trader"
    registry_path = package / "config" / "ai_models.json"
    registry_path.parent.mkdir(parents=True)

    def model(name, **fields):
        return {"id": name, "provider": "custom", "model": name, "api_key": f"{name}-test-only",
                "base_url": f"https://{name}.example.test/v1", **fields}

    registry_path.write_text(json.dumps({
        "models": [
            model("ordinary", capabilities=["chat"]),
            model("disabled", enabled=False, is_default=True),
            model("default", is_default=True),
            model("routed"),
            model("analyzer", capabilities=["analysis"]),
            model("unsafe", base_url="http://unsafe.example.test/v1"),
        ],
        "task_assignments": {"analysis": assignment},
    }), encoding="utf-8")
    webui_path = package / "webui" / "data" / "user_settings.json"
    webui_path.parent.mkdir(parents=True)
    webui_path.write_text(json.dumps({
        "broker": {"apiKey": "never-a-model-key"},
        "ai": {"apiKey": "webui-test-only", "apiBase": "https://ui.example.test/v1", "model": "webui"},
    }), encoding="utf-8")

    choices = signal_engine._configured_model()

    assert [choice.model for choice in choices] == ["routed", "default", "analyzer", "ordinary", "webui"]
    assert choices[-1].api_key == "webui-test-only"
    assert choices[-1].endpoint == "https://ui.example.test/v1"
    assert "test-only" not in repr(choices)
    assert ".example.test" not in repr(choices)


def test_model_fallback_uses_each_credential_with_its_own_host_and_hides_errors(monkeypatch):
    real_client = httpx.Client
    requests = []
    choices = [
        signal_engine.ModelCandidate("test-key-a", "https://registry.example.test/v1", "model-a", "ai_share_registry"),
        signal_engine.ModelCandidate("test-key-b", "https://webui.example.test/v1", "model-b", "ai_share_webui"),
    ]

    def respond(request):
        requests.append((request.url.host, request.headers["Authorization"]))
        if len(requests) == 1:
            return httpx.Response(401, text="private response referencing test-key-a")
        answer = {"direction": "SHORT", "reason": "test-key-b", "holding_days": 5}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    monkeypatch.setattr(signal_engine.httpx, "Client",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(signal_engine, "_configured_model", lambda: choices)

    plan = analyze_event({"sources": [report(FED_RAISE)]}, "SPY.US", SNAPSHOT, mode="llm")

    assert requests == [("registry.example.test", "Bearer test-key-a"), ("webui.example.test", "Bearer test-key-b")]
    assert plan["direction"] == "SHORT"
    assert plan["model"] == "llm:model-b"
    assert plan["model_config_source"] == "ai_share_webui"
    assert "HTTP 401" in plan["model_fallback"]
    assert "test-key-" not in str(plan)
    assert "example.test" not in str(plan)


def test_incomplete_environment_does_not_borrow_a_different_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_AI_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("AI_API_KEY", "dedicated-test-key")
    monkeypatch.setenv("AI_MODEL", "dedicated-test-model")
    monkeypatch.delenv("AI_BASE_URL", raising=False)

    assert signal_engine._configured_model() == []


def test_available_model_fallback_uses_catalogue_of_same_account_and_caches_it(monkeypatch):
    real_client = httpx.Client
    requests = []
    choice = signal_engine.ModelCandidate("registry-private-key", "https://registry.example.test/v1",
                                          "missing-registered-model", "ai_share_registry")

    def respond(request):
        assert request.url.host == "registry.example.test"
        assert request.headers["Authorization"] == "Bearer registry-private-key"
        if request.method == "GET":
            requests.append("catalogue")
            return httpx.Response(200, json={"data": [
                {"id": "unverified-unknown-model"}, {"id": signal_engine.VERIFIED_LIGHTWEIGHT_MODEL},
            ]})
        model = json.loads(request.content)["model"]
        requests.append(model)
        if model == choice.model:
            return httpx.Response(404)
        assert model == signal_engine.VERIFIED_LIGHTWEIGHT_MODEL
        decision = {"direction": "WATCH", "reason": "Public policy fixture", "holding_days": 0}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(decision)}}]})

    monkeypatch.setattr(signal_engine.httpx, "Client",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(signal_engine, "_configured_model", lambda: [choice])
    monkeypatch.setattr(signal_engine, "monotonic", lambda: 20_000)
    signal_engine._advertises_lightweight_model.cache_clear()

    event = {"sources": [report(FED_RAISE)]}
    result = analyze_event(event, "SPY.US", SNAPSHOT, mode="llm")
    analyze_event(event, "SPY.US", SNAPSHOT, mode="llm")

    assert requests == [choice.model, "catalogue", signal_engine.VERIFIED_LIGHTWEIGHT_MODEL,
                        choice.model, signal_engine.VERIFIED_LIGHTWEIGHT_MODEL]
    assert result["direction"] == "WATCH"
    assert result["model_config_source"] == "ai_share_available_model"
    assert result["model"] == "llm:" + signal_engine.VERIFIED_LIGHTWEIGHT_MODEL
    assert "HTTP 404" in result["model_fallback"]
    assert "registry-private-key" not in str(result)
    assert "example.test" not in str(result)
    signal_engine._advertises_lightweight_model.cache_clear()


def test_llm_receives_extended_market_context_and_sanitizes_debate_fields(monkeypatch):
    real_client = httpx.Client
    payloads = []
    choice = signal_engine.ModelCandidate("secret-token-xyz", "https://private.example.test/v1", "mock-v2", "test")

    def respond(request):
        payloads.append(json.loads(request.content))
        answer = {
            "direction": "SHORT",
            "reason": "Hawkish surprise from FOMC.",
            "holding_days": 5,
            "bull_case": "Equities may bounce near support secret-token-xyz.",
            "bear_case": "Rate hike pressures valuation via https://private.example.test/v1.",
            "priced_in_note": "RSI neutral and close near MA5, not yet fully priced in.",
            "instrument_bias": "option_single or micro futures (MES)",
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    monkeypatch.setattr(signal_engine.httpx, "Client",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(signal_engine, "_configured_model", lambda: [choice])

    plan = analyze_event({"sources": [report(FED_RAISE)]}, "SPY.US", {**SNAPSHOT, "change_pct": -0.35}, mode="llm")
    sent_market = json.loads(payloads[0]["messages"][1]["content"])["market"]

    assert sent_market["rsi14"] == 55.0
    assert sent_market["support"] == 92.0
    assert sent_market["resistance"] == 108.0
    assert sent_market["change_pct"] == -0.35
    assert plan["direction"] == "SHORT"
    assert "bull_case" in plan and "bear_case" in plan and "priced_in_note" in plan and "instrument_bias" in plan
    assert "secret-token-xyz" not in str(plan)
    assert "private.example.test" not in str(plan)
