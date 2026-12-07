"""Build validated signal plans and run daily-bar simulations."""

import argparse
from datetime import UTC, date, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

import exchange_calendars
import httpx

from dotenv import load_dotenv
from market_history import technical_snapshot
from market_providers import ProviderUnavailable, fetch_history as fetch_daily_history
from news_store import list_events
from probe_sources import DEFAULT_DB
from signal_engine import analyze_event, build_plan
from signal_store import list_signals, save_result, save_signal
from simulator import replay_plan


MARKETS = {"US": "US", "HK": "HK", "SH": "CN", "SZ": "CN"}
CALENDARS = {
    "US": ("XNYS", "America/New_York"),
    "HK": ("XHKG", "Asia/Hong_Kong"),
    "CN": ("XSHG", "Asia/Shanghai"),
}


def market_day(market, instant):
    return instant.astimezone(ZoneInfo(CALENDARS[market][1])).date()


def closed_sessions(market, start, end, now):
    if end < start:
        return []
    calendar = exchange_calendars.get_calendar(CALENDARS[market][0])
    sessions = calendar.sessions_in_range(start.isoformat(), end.isoformat())
    return [session.date() for session in sessions if calendar.session_close(session) <= now]


def prepare_signal(args, now):
    symbol = args.symbol.strip().upper()
    market = MARKETS.get(symbol.rsplit(".", 1)[-1])
    if market is None:
        raise ValueError("Use a symbol ending in .US, .HK, .SH, or .SZ.")
    events = list_events(args.db, 1, event_id=args.event_id)
    if not events:
        raise ValueError(f"News event #{args.event_id} was not found.")
    event = events[0]
    published_at = event["published_at"]
    if args.command == "replay" and published_at is None:
        raise ValueError("Historical replay requires an event with a known publication time.")
    event_time = datetime.fromisoformat(published_at or event["created_at"])
    if event_time > now:
        raise ValueError("The news event timestamp is in the future.")
    if args.command == "replay":
        event = {
            **event,
            "sources": [
                source for source in event["sources"]
                if source["published_at"] and datetime.fromisoformat(source["published_at"]) <= event_time
            ],
        }
    event_day = market_day(market, event_time)
    signal_day = event_day if args.command == "replay" else market_day(market, now)
    origin = "replay" if args.command == "replay" else "live"
    if origin == "replay" and args.through and args.through < signal_day:
        raise ValueError("--through must be on or after the event's local market date.")
    identity = {
        "event_id": event["id"],
        "symbol": symbol,
        "signal_day": signal_day.isoformat(),
        "mode": args.mode,
    }
    existing = list_signals(args.db, origin=origin, identity=identity, limit=1)
    if existing:
        return existing[0]

    lookback = signal_day - timedelta(days=110)
    expected = closed_sessions(market, lookback, signal_day - timedelta(days=1), now)[-60:]
    snapshot = {"provider": "tencent", "adjustment": "none", "calendar": CALENDARS[market][0],
                "rule_version": 1}
    if expected:
        snapshot["expected_as_of"] = expected[-1].isoformat()

    if not expected:
        warning = "No completed exchange sessions available before the signal day."
    else:
        history = fetch_daily_history(symbol, start=expected[0], end=expected[-1], limit=80,
                                      proxy=args.market_proxy)
        bars = [bar for bar in history.bars if expected[0] <= bar.day <= expected[-1]]
        if history.source != "tencent" and [bar.day for bar in bars] != expected:
            try:
                fallback = fetch_daily_history(symbol, start=expected[0], end=expected[-1],
                                               limit=80, proxy=args.market_proxy, provider="tencent")
            except (ProviderUnavailable, httpx.HTTPError, ValueError):
                pass
            else:
                fallback_bars = [bar for bar in fallback.bars if expected[0] <= bar.day <= expected[-1]]
                if [bar.day for bar in fallback_bars] == expected:
                    history, bars = fallback, fallback_bars
        snapshot.update({"provider": history.source, "adjustment": history.adjustment})
        if history.market != market or history.adjustment != "none":
            raise ValueError("Expected unadjusted daily history for the signal's market.")
        if [bar.day for bar in bars] != expected:
            warning = "The daily history has gaps or stale bars before the signal day."
        elif len(bars) < 20:
            warning = "The signal needs at least 20 completed daily bars."
        else:
            snapshot.update(technical_snapshot(bars))
            for average in ("ma5", "ma20"):
                if snapshot[average]:
                    snapshot[f"{average}_deviation_pct"] = round(
                        100 * (snapshot["close"] / snapshot[average] - 1), 4
                    )
            snapshot["change_pct"] = round(100 * (bars[-1].close / bars[-2].close - 1), 4)
            warning = None
            if origin == "live" and event_day < expected[-1]:
                warning = "The news predates the last completed session. Use replay for historical events."
    if warning:
        plan = build_plan({"direction": "WATCH", "reason": warning, "holding_days": 0,
                           "model": "data_guard"}, snapshot)
    else:
        plan = analyze_event(event, symbol, snapshot, mode=args.mode)
    return save_signal(args.db, {
        **identity,
        "market": market,
        "origin": origin,
        "created_at": now.isoformat(),
        "plan": plan,
        "snapshot": snapshot,
    })


def run_tracking(db, signal, through, now, proxy):
    market = signal["market"]
    signal_day = date.fromisoformat(signal["signal_day"])
    local_today = market_day(market, now)
    through_day = min(through or local_today, local_today)
    if through_day < signal_day:
        raise ValueError("--through must be on or after the signal day.")
    plan = signal["plan"]
    bars = ()
    sessions = []
    history_error = None
    if plan["direction"] != "WATCH":
        horizon = plan["entry_wait_sessions"] + max(plan["holding_days"], 5)
        sessions = closed_sessions(market, signal_day + timedelta(days=1), through_day, now)[:horizon]
        if sessions:
            snapshot = signal["snapshot"]
            try:
                history = fetch_daily_history(signal["symbol"], start=sessions[0], end=sessions[-1],
                                              limit=len(sessions) + 5, proxy=proxy,
                                              provider=snapshot["provider"])
            except (ProviderUnavailable, httpx.HTTPError):
                history_error = f'{snapshot["provider"]} daily bars unavailable'
                previous = signal.get("latest_result", {})
                if previous.get("status") in ("SETTLED", "AMBIGUOUS", "EXPIRED"):
                    # A provider failure must not undo a known exit. Retry the marks later.
                    return {"signal_id": signal["id"], "through_day": through_day.isoformat(),
                            **previous, "history_error": history_error}
            else:
                if (history.source, history.adjustment) != (snapshot["provider"], snapshot["adjustment"]):
                    raise ValueError("Replay bars use a different provider or price basis than the signal plan.")
                bars = history.bars
    result = replay_plan(plan, bars, signal_day, sessions=sessions)
    if result["status"] == "SETTLED":
        change = result["return_pct"]
        result["outcome"] = "WIN" if change > 0 else "LOSS" if change < 0 else "FLAT"
    result["exchange_calendar"] = CALENDARS[market][0]
    result["last_checked_session"] = sessions[-1].isoformat() if sessions else None
    if history_error:
        result["history_error"] = history_error
    save_result(db, signal["id"], through_day.isoformat(), result)
    return {"signal_id": signal["id"], "through_day": through_day.isoformat(), **result}


def read_cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    analyze = commands.add_parser("analyze", help="Analyze a stored news event as of today.")
    replay = commands.add_parser("replay", help="Rebuild a historical plan and replay it.")
    track = commands.add_parser("track", help="Advance stored simulations to the last completed session.")
    signals = commands.add_parser("signals", help="List saved plans and the latest simulation result.")
    for command in (analyze, replay):
        command.add_argument("--event-id", type=int, required=True)
        command.add_argument("--symbol", required=True)
        command.add_argument("--mode", choices=("auto", "rules", "llm"),
                             default="auto" if command is analyze else "rules")
    for command in (replay, track):
        command.add_argument("--through", type=date.fromisoformat)
    track.add_argument("--signal-id", type=int)
    signals.add_argument("--limit", type=int, default=10)
    for command in (analyze, replay, track, signals):
        command.add_argument("--db", type=Path, default=DEFAULT_DB)
    for command in (analyze, replay, track):
        command.add_argument("--market-proxy", default=os.getenv("RADAR_MARKET_PROXY"))
    return parser.parse_args(argv)


def main(argv=None):
    load_dotenv(Path(__file__).with_name(".env"), override=False, interpolate=False)
    args = read_cli(argv)
    now = datetime.now(UTC)
    exit_code = 0
    try:
        if args.command == "signals":
            if args.limit < 1:
                raise ValueError("--limit must be positive.")
            output = list_signals(args.db, limit=args.limit)
        elif args.command in {"analyze", "replay"}:
            signal = prepare_signal(args, now)
            output = {"signal": signal}
            if args.command == "replay":
                output["simulation"] = run_tracking(args.db, signal, args.through, now, args.market_proxy)
        else:
            signals = list_signals(args.db, signal_id=args.signal_id,
                                   origin=None if args.signal_id is not None else "live")
            if args.signal_id is not None and not signals:
                raise ValueError(f"Signal #{args.signal_id} was not found.")
            output = []
            for signal in signals:
                try:
                    output.append(run_tracking(args.db, signal, args.through, now, args.market_proxy))
                except (ValueError, httpx.HTTPError, RuntimeError) as exc:
                    exit_code = 1
                    output.append({"signal_id": signal["id"], "error": str(exc)})
    except (ValueError, httpx.HTTPError, OSError, RuntimeError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=True))
        return 1
    print(json.dumps(output, ensure_ascii=True, indent=2, allow_nan=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
