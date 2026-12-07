"""Background jobs and dashboard state for the local radar."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import httpx

from instruments import tool_candidates
from market_providers import fetch_market_temperature, fetch_quote
from news import run_collection
from news_store import NewsItem, ingest_news, list_events
from notifiers import dispatch_notifications, notification_settings
from radar_signals import prepare_signal, run_tracking
from signal_store import list_signals, save_signal_tools


WATCHLIST = Path(__file__).with_name("watchlist.json")
BENCHMARKS = {"US": "SPX.US", "HK": "HSI.HK", "CN": "000001.SH"}
ANALYSIS_SYMBOLS = {"US": "SPY.US", "HK": "02800.HK", "CN": "510300.SH"}


def _score(signals):
    finished = [
        signal["latest_result"]["return_pct"]
        for signal in signals
        if signal.get("latest_result", {}).get("status") == "SETTLED"
        and signal["latest_result"].get("return_pct") is not None
    ]
    gains = [value for value in finished if value > 0]
    losses = [-value for value in finished if value < 0]
    realized_ratio = (sum(gains) / len(gains)) / (sum(losses) / len(losses)) if gains and losses else None
    wins = len(gains)
    return {
        "total": len(signals),
        "settled": len(finished),
        "wins": wins,
        "win_rate": round(100 * wins / len(finished), 2) if finished else None,
        "avg_return_pct": round(sum(finished) / len(finished), 4) if finished else None,
        "realized_reward_risk": round(realized_ratio, 4) if realized_ratio is not None else None,
    }


def signal_statistics(signals):
    live = [signal for signal in signals if signal["origin"] == "live"]
    markets, sources, states = {}, {}, {}
    for signal in live:
        markets.setdefault(signal["market"], []).append(signal)
        for source in set(signal["sources"]):
            sources.setdefault(source, []).append(signal)
        status = signal.get("latest_result", {}).get("status")
        if status is None:
            status = "WATCH" if signal["plan"]["direction"] == "WATCH" else "PENDING"
        states[status] = states.get(status, 0) + 1
    return {
        **_score(live),
        "by_market": {key: _score(group) for key, group in markets.items()},
        "by_source": {key: _score(group) for key, group in sources.items()},
        "states": states,
        "replay": _score([signal for signal in signals if signal["origin"] == "replay"]),
    }


def auto_symbol(event):
    reports = event["sources"]
    sources = {report["source"] for report in reports}
    title = event["title"].casefold()
    if "federal_reserve" in sources and "issues fomc statement" in title:
        return ANALYSIS_SYMBOLS["US"]
    bea_reports = ("gross domestic product", "personal income and outlays", "international trade")
    if "us_bea" in sources and any(report in title for report in bea_reports):
        return ANALYSIS_SYMBOLS["US"]
    hk_terms = ("trading rules", "market consultation", "交易規則", "市場諮詢")
    if "hkex" in sources and any(term in title for term in hk_terms):
        return ANALYSIS_SYMBOLS["HK"]
    domestic = {"sina_7x24", "jin10", "wallstreetcn"}
    if any(name.startswith("wallstreetcn") for name in sources):
        sources.add("wallstreetcn")
    if not (domestic & sources or sources & {"cnbc", "finnhub"}):
        return None
    us_policy = ("美联储", "federal reserve", "fomc", "美联储议息", "美国关税新政", "美国债务上限")
    if any(term in title for term in us_policy):
        return ANALYSIS_SYMBOLS["US"]
    hk_policy = ("港交所", "香港证监会", "香港證監會", "香港金融管理局", "香港金管局")
    if any(term in title for term in hk_policy):
        return ANALYSIS_SYMBOLS["HK"]
    cn_policy = ("中国人民银行", "人民银行", "中国证监会", "中国财政部", "国家发改委",
                 "中共中央", "政治局会议", "国务院")
    has_cn_source = bool(domestic & sources)
    china_action = title.startswith(("央行决定降准", "央行决定下调存款准备金率",
                                     "央行决定上调存款准备金率"))
    if has_cn_source and (china_action or any(term in title for term in cn_policy)):
        return ANALYSIS_SYMBOLS["CN"]
    return None


class RadarService:
    def __init__(self, db):
        self.db = db
        self.policy_proxy = os.getenv("RADAR_POLICY_PROXY")
        self.market_proxy = os.getenv("RADAR_MARKET_PROXY")
        self.webhook_token = os.getenv("RADAR_WEBHOOK_TOKEN", "")
        self.sources = []
        self.quotes = {}
        self.errors = {}
        self.running = set()
        self.deliveries = []
        self.updated_at = None
        self.lock = Lock()
        config = json.loads(WATCHLIST.read_text(encoding="utf-8"))
        self.benchmarks = {
            market: config["benchmarks"].get(market, [{"symbol": default}])[0]["symbol"]
            for market, default in BENCHMARKS.items()
        }
        listed_symbols = os.getenv("RADAR_WATCHLIST", "").split(",")
        self.symbols = list(dict.fromkeys(
            [*ANALYSIS_SYMBOLS.values(), *(value.strip().upper() for value in listed_symbols if value.strip())]
        ))

    def job(self, name, operation):
        with self.lock:
            if name in self.running:
                return
            self.running.add(name)
        try:
            return operation()
        except Exception as error:
            with self.lock:
                self.errors[name] = type(error).__name__
        finally:
            with self.lock:
                self.running.remove(name)
                self.updated_at = datetime.now(UTC).isoformat()

    def collect(self):
        return self.job("collect", self._collect)

    def _collect(self):
        result = run_collection(self.db, self.policy_proxy, symbols=self.symbols)
        with self.lock:
            self.sources = result["sources"]
            self.errors.pop("collect", None)
        self.analyze_recent()
        return result

    def _analyze(self, event_id, symbol, mode):
        args = SimpleNamespace(command="analyze", db=self.db, event_id=event_id,
                               symbol=symbol, mode=mode, market_proxy=self.market_proxy)
        return prepare_signal(args, datetime.now(UTC))

    def analyze(self, event_id, symbol, mode):
        signal = self._analyze(event_id, symbol, mode)
        self.refresh_tools(signal)
        self.notify()
        return signal

    def analyze_recent(self):
        now = datetime.now(UTC)
        signals = list_signals(self.db, origin="live")
        completed = {(signal["event_id"], signal["symbol"]) for signal in signals}
        selected = []
        for event in list_events(self.db, 50):
            if not event["published_at"]:
                continue
            age = now - datetime.fromisoformat(event["published_at"])
            if not timedelta(0) <= age <= timedelta(hours=24):
                continue
            symbol = auto_symbol(event)
            if symbol and (event["id"], symbol) not in completed:
                selected.append((event["id"], symbol))
        for event_id, symbol in selected[:3]:
            try:
                signal = self._analyze(event_id, symbol, "auto")
            except (ValueError, RuntimeError, OSError, httpx.HTTPError):
                with self.lock:
                    self.errors["analysis"] = f"Event #{event_id} could not be analyzed."
                continue
            with self.lock:
                self.errors.pop("analysis", None)
            self.refresh_tools(signal)
        if selected:
            self.notify()

    def quote_job(self):
        return self.job("quotes", self._fetch_quotes)

    def _fetch_quotes(self):
        def read_quote(item):
            market, symbol = item
            try:
                quote = fetch_quote(symbol, proxy=self.market_proxy)
            except (ValueError, RuntimeError, OSError, httpx.HTTPError) as error:
                quote = {"symbol": symbol, "error": type(error).__name__}
            quote["temperature"] = fetch_market_temperature(market)
            return quote

        with ThreadPoolExecutor(max_workers=len(self.benchmarks)) as pool:
            results = list(pool.map(read_quote, self.benchmarks.items()))
        with self.lock:
            for market, quote in zip(self.benchmarks, results):
                if quote.get("price") is not None:
                    quote.setdefault("provider", quote.get("source", ""))
                    self.quotes[market] = quote
                elif market in self.quotes and self.quotes[market].get("price") is not None:
                    self.quotes[market] = {**self.quotes[market], "stale": True,
                                           "error": quote.get("error", "Quote unavailable")}
                else:
                    self.quotes[market] = quote
            self.errors.pop("quotes", None)

    def refresh_tools(self, signal):
        direction = signal["plan"]["direction"]
        if direction == "WATCH" or signal["origin"] != "live":
            return
        try:
            result = tool_candidates(
                signal["symbol"], direction, signal["snapshot"]["close"],
                signal["plan"]["holding_days"], proxy=self.market_proxy, fetch_futures_quotes=True,
            )
        except (ValueError, RuntimeError, OSError, httpx.HTTPError):
            return
        save_signal_tools(self.db, signal["id"], datetime.now(UTC).isoformat(), result)

    def track(self, signal_id=None):
        return self.job("track", lambda: self._track(signal_id))

    def _track(self, signal_id):
        now = datetime.now(UTC)
        selected = list_signals(self.db, signal_id=signal_id,
                                origin=None if signal_id is not None else "live")
        results = []
        for signal in selected:
            if signal_id is None and signal["plan"]["direction"] == "WATCH":
                continue
            if signal_id is None:
                latest = signal.get("latest_result", {})
                status = latest.get("status")
                finished_marks = all(latest.get("marks", {}).get(key) for key in ("T+1", "T+3", "T+5"))
                if status == "EXPIRED" or (status in ("SETTLED", "AMBIGUOUS") and finished_marks):
                    continue
                if now - datetime.fromisoformat(signal["created_at"]) > timedelta(days=60):
                    continue
            try:
                results.append(run_tracking(self.db, signal, None, now, self.market_proxy))
            except (ValueError, RuntimeError, OSError, httpx.HTTPError) as error:
                results.append({"signal_id": signal["id"], "error": type(error).__name__})
        with self.lock:
            errors = [f'#{row["signal_id"]} {row["error"]}' for row in results if "error" in row]
            if errors:
                self.errors["track"] = ", ".join(errors)
            else:
                self.errors.pop("track", None)
        return results

    def notify(self):
        return self.job("notifications", self._notify)

    def _notify(self):
        outcomes = dispatch_notifications(self.db, list_signals(self.db, origin="live", limit=100))
        if outcomes:
            with self.lock:
                self.deliveries = (outcomes + self.deliveries)[:12]

    def add_news(self, payload, source):
        event_ids = []
        counts = ingest_news(self.db, [NewsItem(
            source=source, title=payload.title, url=payload.url, body=payload.body
        )], event_ids=event_ids)
        return {"result": counts, "event_id": event_ids[0]}

    def state(self):
        events = list_events(self.db, 40)
        mapped = {event["id"]: event for event in events}
        signals = list_signals(self.db)
        with self.lock:
            state = {
                "quotes": self.quotes.copy(), "sources": self.sources[:], "errors": self.errors.copy(),
                "updated_at": self.updated_at, "running": sorted(self.running),
                "settings": {**notification_settings(), "webhook_enabled": bool(self.webhook_token)},
                "deliveries": self.deliveries[:], "symbols": self.symbols[:],
            }
        for signal in signals:
            event_id = signal["event_id"]
            if event_id not in mapped:
                found = list_events(self.db, 1, event_id=event_id)
                mapped[event_id] = found[0] if found else {}
            event = mapped[event_id]
            signal["event_title"] = event.get("title", "")
            signal["sources"] = list(dict.fromkeys(source["source"] for source in event.get("sources", [])))
            signal.setdefault("tools", None)
        return {**state, "events": events, "signals": signals[:30], "stats": signal_statistics(signals)}
