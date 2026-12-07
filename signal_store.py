"""Persist simulation plans and their repeatable tracking runs."""

from contextlib import closing, contextmanager
import json
import sqlite3


@contextmanager
def _database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS radar_signals (
                id INTEGER PRIMARY KEY,
                event_id INTEGER NOT NULL REFERENCES news_events(id),
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                origin TEXT NOT NULL CHECK (origin IN ('live', 'replay')),
                signal_day TEXT NOT NULL,
                mode TEXT NOT NULL,
                created_at TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                UNIQUE (event_id, symbol, origin, signal_day, mode)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS radar_signal_runs (
                signal_id INTEGER NOT NULL REFERENCES radar_signals(id),
                through_day TEXT NOT NULL,
                result_json TEXT NOT NULL,
                PRIMARY KEY (signal_id, through_day)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS radar_signal_tools (
                signal_id INTEGER PRIMARY KEY REFERENCES radar_signals(id),
                checked_at TEXT NOT NULL,
                tools_json TEXT NOT NULL
            )
        """)
        yield connection


def _decode(row):
    signal = dict(row)
    signal["plan"] = json.loads(signal.pop("plan_json"))
    signal["snapshot"] = json.loads(signal.pop("snapshot_json"))
    tools_json = signal.pop("tools_json", None)
    if tools_json is not None:
        signal["tools"] = json.loads(tools_json)
        signal["tools_checked_at"] = signal.pop("tools_checked_at")
    else:
        signal.pop("tools_checked_at", None)
    latest_result = signal.pop("result_json", None)
    if latest_result is not None:
        signal["latest_result"] = json.loads(latest_result)
    return signal


def save_signal(db, signal):
    with _database(db) as connection:
        connection.execute("""
            INSERT INTO radar_signals (
                event_id, symbol, market, origin, signal_day, mode, created_at, plan_json, snapshot_json
            ) VALUES (
                :event_id, :symbol, :market, :origin, :signal_day, :mode, :created_at, :plan_json, :snapshot_json
            ) ON CONFLICT (event_id, symbol, origin, signal_day, mode) DO NOTHING
        """, {
            **signal,
            "plan_json": json.dumps(signal["plan"], allow_nan=False),
            "snapshot_json": json.dumps(signal["snapshot"], allow_nan=False),
        })
        row = connection.execute("""
            SELECT * FROM radar_signals
            WHERE event_id = :event_id AND symbol = :symbol AND origin = :origin
              AND signal_day = :signal_day AND mode = :mode
        """, signal).fetchone()
        return _decode(row)


def list_signals(db, *, limit=None, signal_id=None, origin=None, identity=None):
    with _database(db) as connection:
        query = """
            SELECT signal.*, runs.through_day, runs.result_json, tools.tools_json, tools.checked_at AS tools_checked_at
            FROM radar_signals AS signal
            LEFT JOIN radar_signal_runs AS runs
              ON runs.signal_id = signal.id AND runs.through_day = (
                  SELECT MAX(through_day) FROM radar_signal_runs WHERE signal_id = signal.id
              )
            LEFT JOIN radar_signal_tools AS tools ON tools.signal_id = signal.id
            WHERE (:signal_id IS NULL OR signal.id = :signal_id)
              AND (:origin IS NULL OR signal.origin = :origin)
        """
        arguments = {"signal_id": signal_id, "origin": origin, "limit": limit if limit else -1}
        if identity is not None:
            query += """
              AND signal.event_id = :event_id AND signal.symbol = :symbol
              AND signal.signal_day = :signal_day AND signal.mode = :mode
            """
            arguments.update(identity)
        rows = connection.execute(query + " ORDER BY signal.id DESC LIMIT :limit", arguments).fetchall()
        return [_decode(row) for row in rows]


def save_result(db, signal_id, through_day, result):
    with _database(db) as connection:
        connection.execute("""
            INSERT INTO radar_signal_runs (signal_id, through_day, result_json) VALUES (?, ?, ?)
            ON CONFLICT (signal_id, through_day) DO UPDATE SET result_json = excluded.result_json
        """, (signal_id, through_day, json.dumps(result, allow_nan=False)))


def save_signal_tools(db, signal_id, checked_at, tools):
    with _database(db) as connection:
        connection.execute("""
            INSERT INTO radar_signal_tools (signal_id, checked_at, tools_json) VALUES (?, ?, ?)
            ON CONFLICT (signal_id) DO UPDATE SET
                checked_at = excluded.checked_at, tools_json = excluded.tools_json
        """, (signal_id, checked_at, json.dumps(tools, allow_nan=False)))
