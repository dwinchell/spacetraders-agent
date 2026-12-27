"""Shared shipyard cache, kept in SQLite: which ships each yard sells, and for how much.

It works like the market price cache in ``prices.py``: a shipyard shows its
prices only while one of our ships is there, so whichever ship is there writes
them down. The ship types a yard sells are visible from anywhere, so a yard can
be listed here without any prices.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from spacetraders_agent.api.models import Shipyard

SCHEMA = """
CREATE TABLE IF NOT EXISTS shipyards (
    waypoint  TEXT PRIMARY KEY,
    types     TEXT NOT NULL,
    priced_ts REAL,          -- when a ship of ours last saw the prices; NULL = never
    priced_by TEXT
);
CREATE TABLE IF NOT EXISTS shipyard_prices (
    waypoint TEXT NOT NULL,
    type     TEXT NOT NULL,
    supply   TEXT NOT NULL,
    price    INTEGER NOT NULL,
    PRIMARY KEY (waypoint, type)
);
"""


@dataclass(frozen=True)
class ShipPrice:
    type: str  # such as SHIP_PROBE
    supply: str
    price: int


@dataclass(frozen=True)
class ShipyardView:
    """What we know about one shipyard. ``prices`` can be old: check ``age``."""

    waypoint: str
    types: frozenset[str] = frozenset()
    prices: dict[str, ShipPrice] = field(default_factory=dict)
    age: float | None = None  # seconds since the prices were seen; None = never seen
    priced_by: str | None = None


class ShipyardCache:
    """Latest known ship prices per shipyard, shared by every ship and kept across restarts."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

    def record(self, yard: Shipyard, now_wall: datetime, seen_by: str | None = None) -> None:
        """Store a get-shipyard response. Without prices, only the ship types are updated."""
        types = {t.type for t in yard.ship_types} | {s.type for s in yard.ships}
        with self._db:
            self._db.execute(
                "INSERT INTO shipyards (waypoint, types) VALUES (?, ?)"
                " ON CONFLICT(waypoint) DO UPDATE SET types = excluded.types",
                (yard.symbol, json.dumps(sorted(types))),
            )
            if yard.ships:
                self._db.execute(
                    "UPDATE shipyards SET priced_ts = ?, priced_by = ? WHERE waypoint = ?",
                    (now_wall.timestamp(), seen_by, yard.symbol),
                )
                self._db.execute("DELETE FROM shipyard_prices WHERE waypoint = ?", (yard.symbol,))
                self._db.executemany(
                    "INSERT OR REPLACE INTO shipyard_prices VALUES (?, ?, ?, ?)",
                    [(yard.symbol, s.type, s.supply, s.purchase_price) for s in yard.ships],
                )

    def clear(self) -> None:
        """Forget everything, for a server reset: the new game has new shipyards."""
        with self._db:
            self._db.execute("DELETE FROM shipyard_prices")
            self._db.execute("DELETE FROM shipyards")

    def view(self, waypoint: str, now_wall: datetime) -> ShipyardView | None:
        """What we know about a shipyard, or None if no ship has ever looked it up."""
        row = self._db.execute("SELECT * FROM shipyards WHERE waypoint = ?", (waypoint,)).fetchone()
        return self._view(row, now_wall) if row is not None else None

    def views(self, now_wall: datetime) -> list[ShipyardView]:
        rows = self._db.execute("SELECT * FROM shipyards ORDER BY waypoint").fetchall()
        return [self._view(row, now_wall) for row in rows]

    def ages(self, now_wall: datetime) -> dict[str, float | None]:
        """Every known shipyard with how old its prices are, in seconds; None = never seen."""
        rows = self._db.execute("SELECT waypoint, priced_ts FROM shipyards")
        return {r["waypoint"]: None if r["priced_ts"] is None else now_wall.timestamp() - r["priced_ts"] for r in rows}

    def _view(self, row: sqlite3.Row, now_wall: datetime) -> ShipyardView:
        prices = self._db.execute(
            "SELECT type, supply, price FROM shipyard_prices WHERE waypoint = ? ORDER BY price, type",
            (row["waypoint"],),
        )
        return ShipyardView(
            waypoint=row["waypoint"],
            types=frozenset(json.loads(row["types"])),
            prices={p["type"]: ShipPrice(**dict(p)) for p in prices},
            age=None if row["priced_ts"] is None else now_wall.timestamp() - row["priced_ts"],
            priced_by=row["priced_by"],
        )
