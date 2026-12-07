"""Collect, paste, and read policy news for the Market Pulse Radar."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

from extended_feeds import collect_extended_feeds
from feeds import collect_feeds
from news_store import NewsItem, ingest_news, list_events
from probe_sources import DEFAULT_DB


def run_collection(db, proxy, *, symbols=()):
    with ThreadPoolExecutor(max_workers=2) as pool:
        official = pool.submit(collect_feeds, proxy)
        extended = pool.submit(collect_extended_feeds, proxy=proxy, symbols=symbols)
        feeds = [*official.result(), *extended.result()]
    items = [
        NewsItem(
            source=feed.source,
            title=item.title,
            url=item.url,
            body=item.body,
            published_at=item.published_at,
        )
        for feed in feeds
        for item in feed.items
    ]
    counts = ingest_news(db, items) if items else {
        "received": 0, "created_events": 0, "added_sources": 0, "already_seen": 0
    }
    return {
        "sources": [
            {"source": feed.source, "received": len(feed.items), "error": feed.error}
            for feed in feeds
        ],
        **counts,
    }


def read_paste(args):
    if args.title is not None:
        body = args.body_file.read_text(encoding="utf-8-sig") if args.body_file else ""
        return NewsItem(source="manual", title=args.title, url=args.url, body=body)
    if args.url is not None or args.body_file is not None:
        raise ValueError("--url and --body-file require --title in noninteractive mode.")
    title = input("标题：")
    url = input("原文链接（可留空）：").strip() or None
    print("粘贴正文，另起一行输入 . 后回车保存。", file=sys.stderr)
    lines = []
    for line in sys.stdin:
        if line.rstrip("\r\n") == ".":
            break
        lines.append(line)
    return NewsItem(source="manual", title=title, url=url, body="".join(lines))


def main(argv=None):
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="Fetch the configured news feeds once.")
    collect.add_argument("--policy-proxy", default=os.getenv("RADAR_POLICY_PROXY"))
    collect.add_argument("--symbol", action="append", default=[], help="Longbridge news symbol, e.g. AAPL.US.")
    paste = commands.add_parser("paste", help="Paste an article from the terminal.")
    paste.add_argument("--title", help="Article title, or omit for interactive entry.")
    paste.add_argument("--url", help="Original public link.")
    paste.add_argument("--body-file", type=Path, help="Optional UTF-8 text file.")
    events = commands.add_parser("news", help="List recent events with their source links.")
    events.add_argument("--limit", type=int, default=10)
    for command in (collect, paste, events):
        command.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite database path")
    args = parser.parse_args(argv)

    try:
        if args.command == "collect":
            result = run_collection(args.db, args.policy_proxy, symbols=args.symbol)
            print(json.dumps(result, ensure_ascii=True, indent=2))
            return int(all(source["error"] and not source["received"] for source in result["sources"]))
        if args.command == "paste":
            result = ingest_news(args.db, [read_paste(args)])
        else:
            if args.limit < 1:
                parser.error("--limit must be a positive integer.")
            result = list_events(args.db, args.limit)
    except (EOFError, OSError, ValueError) as exc:
        parser.exit(1, f"News: {exc}\n")

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
