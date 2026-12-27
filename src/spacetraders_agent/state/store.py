"""SQLite store for events, ship status and small bits of metadata.

Writes are tiny and infrequent (a few per ship per minute), so plain
synchronous sqlite3 on the event loop thread is fine for now.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    REAL NOT NULL,
    ship  TEXT,
    kind  TEXT NOT NULL,
    data  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ship_ts ON events (ship, ts);
CREATE TABLE IF NOT EXISTS ship_status (
    ship                TEXT PRIMARY KEY,
    phase               TEXT NOT NULL,
    message             TEXT NOT NULL DEFAULT '',
    observed_generation TEXT NOT NULL DEFAULT '',
    cycles_completed    INTEGER NOT NULL DEFAULT 0,
    last_cycle_credits  INTEGER NOT NULL DEFAULT 0,
    updated_ts          REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path))
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

    @property
    def connection(self) -> sqlite3.Connection:
        """Shared with the survey store so everything lives in one database file."""
        return self._db

    def close(self) -> None:
        self._db.close()

    # -- meta ----------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self._db.commit()

    # -- events --------------------------------------------------------------

    def record_event(self, ship: str | None, kind: str, data: dict[str, Any] | None = None) -> None:
        self._db.execute(
            "INSERT INTO events (ts, ship, kind, data) VALUES (?, ?, ?, ?)",
            (time.time(), ship, kind, json.dumps(data or {}, default=str)),
        )
        self._db.commit()

    def events(self, ship: str | None = None, kind: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT ts, ship, kind, data FROM events WHERE 1=1"
        args: list[Any] = []
        if ship is not None:
            sql += " AND ship = ?"
            args.append(ship)
        if kind is not None:
            sql += " AND kind = ?"
            args.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [
            {"ts": r["ts"], "ship": r["ship"], "kind": r["kind"], "data": json.loads(r["data"])}
            for r in self._db.execute(sql, args)
        ]

    # -- status --------------------------------------------------------------

    def set_status(self, ship: str, **fields: Any) -> None:
        allowed = {"phase", "message", "observed_generation", "cycles_completed", "last_cycle_credits"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown status fields: {sorted(unknown)}")
        current = self.get_status(ship) or {
            "phase": "Pending",
            "message": "",
            "observed_generation": "",
            "cycles_completed": 0,
            "last_cycle_credits": 0,
        }
        current.update(fields)
        self._db.execute(
            """
            INSERT INTO ship_status (ship, phase, message, observed_generation, cycles_completed,
                                     last_cycle_credits, updated_ts)
            VALUES (:ship, :phase, :message, :observed_generation, :cycles_completed, :last_cycle_credits, :ts)
            ON CONFLICT(ship) DO UPDATE SET
                phase = excluded.phase,
                message = excluded.message,
                observed_generation = excluded.observed_generation,
                cycles_completed = excluded.cycles_completed,
                last_cycle_credits = excluded.last_cycle_credits,
                updated_ts = excluded.updated_ts
            """,
            {**current, "ship": ship, "ts": time.time()},
        )
        self._db.commit()

    def get_status(self, ship: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT phase, message, observed_generation, cycles_completed, last_cycle_credits FROM ship_status"
            " WHERE ship = ?",
            (ship,),
        ).fetchone()
        return dict(row) if row else None

    def all_status(self) -> dict[str, dict[str, Any]]:
        rows = self._db.execute("SELECT * FROM ship_status ORDER BY ship").fetchall()
        return {r["ship"]: {k: r[k] for k in r.keys() if k != "ship"} for r in rows}
