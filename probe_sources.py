"""Check the radar's starting set of read-only market and policy sources."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
import json
import os
from pathlib import Path
import sqlite3
from time import perf_counter
from xml.etree import ElementTree

import httpx

from feeds import FED_RSS, HKEX_RSS, fetch_rss
from tencent import probe_tencent


DEFAULT_DB = Path(__file__).resolve().parent / "data" / "radar.sqlite3"
WALLSTREETCN = "https://api-one.wallstcn.com/apiv1/content/lives"


def probe_rss(client, url):
    items, entry_count = fetch_rss(client, url)
    timestamps = [item.published_at for item in items if item.published_at is not None]
    if not timestamps:
        raise ValueError("RSS contains no dated entries with a title and link")
    return {
        "entries": entry_count,
        "dated_entries": len(timestamps),
        "latest_published_at": max(timestamps).isoformat(),
    }


def probe_wallstreetcn(client):
    response = client.get(WALLSTREETCN, params={"channel": "global-channel", "limit": 3})
    response.raise_for_status()
    items = response.json()["data"]["items"]
    timestamps = [
        item["display_time"]
        for item in items
        if isinstance(item.get("display_time"), (int, float)) and item["display_time"] > 0
    ]
    if not timestamps:
        raise ValueError("News response contains no timestamped entries")
    return {
        "entries": len(items),
        "dated_entries": len(timestamps),
        "latest_published_at": datetime.fromtimestamp(max(timestamps), UTC).isoformat(),
    }


def probe_status(detail):
    if "quotes" in detail:
        samples = [*detail["quotes"].values(), *detail["daily_bars"].values()]
        succeeded = sum("error" not in sample for sample in samples)
        if succeeded == len(samples) and samples:
            return "ok"
        return "partial" if succeeded else "error"
    return "ok" if detail["entries"] == detail["dated_entries"] else "partial"


def check_source(name, handler, proxy):
    started = perf_counter()
    try:
        with httpx.Client(timeout=8, follow_redirects=True, proxy=proxy, trust_env=False) as client:
            detail = handler(client)
        status = probe_status(detail)
    except httpx.HTTPStatusError as exc:
        status = "error"
        detail = {"error": f"HTTP {exc.response.status_code}"}
    except httpx.RequestError as exc:
        status = "error"
        detail = {"error": type(exc).__name__}
    except (ElementTree.ParseError, ValueError, KeyError, TypeError, OverflowError) as exc:
        status = "error"
        detail = {"error": f"Invalid data ({type(exc).__name__})"}
    return {
        "source": name,
        "status": status,
        "duration_ms": round((perf_counter() - started) * 1000),
        "detail": detail,
    }


def run_checks(policy_proxy=None, market_proxy=None):
    sources = (
        ("federal_reserve", partial(probe_rss, url=FED_RSS), policy_proxy),
        ("hkex", partial(probe_rss, url=HKEX_RSS), policy_proxy),
        ("wallstreetcn", probe_wallstreetcn, policy_proxy),
        ("tencent", probe_tencent, market_proxy),
    )
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futures = [pool.submit(check_source, *source) for source in sources]
        return [future.result() for future in futures]


def save_checks(path, checked_at, results):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS source_checks (
                    id INTEGER PRIMARY KEY,
                    checked_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL,
                    detail_json TEXT NOT NULL
                )
            """)
            connection.executemany(
                """
                INSERT INTO source_checks (checked_at, source, status, duration_ms, detail_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (checked_at, row["source"], row["status"], row["duration_ms"],
                     json.dumps(row["detail"], ensure_ascii=False))
                    for row in results
                ],
            )
    finally:
        connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite database path")
    parser.add_argument("--policy-proxy", default=os.getenv("RADAR_POLICY_PROXY"))
    parser.add_argument("--market-proxy", default=os.getenv("RADAR_MARKET_PROXY"))
    args = parser.parse_args(argv)
    checked_at = datetime.now(UTC).isoformat()
    results = run_checks(policy_proxy=args.policy_proxy, market_proxy=args.market_proxy)
    save_checks(args.db, checked_at, results)
    print(json.dumps({"checked_at": checked_at, "sources": results}, ensure_ascii=True, indent=2))
    return int(all(row["status"] == "error" for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
