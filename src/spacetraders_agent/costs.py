"""What each ship paid for the goods in its hold, kept in SQLite.

The game does not remember what cargo cost, and a merchant needs to know so it
does not sell at a loss after a restart or an orders change.

A purchase is written down before it is sent. If the answer never arrives (a
dropped connection, a stop, an orders change), ``reconcile()`` compares the
books with the hold and counts the purchase if the goods are there.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from spacetraders_agent.api.models import Cargo

SCHEMA = """
CREATE TABLE IF NOT EXISTS cargo_costs (
    ship          TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    units         INTEGER NOT NULL DEFAULT 0,
    total_cost    REAL NOT NULL DEFAULT 0,
    bought_at     TEXT NOT NULL,
    pending_units INTEGER NOT NULL DEFAULT 0,   -- sent to the server, not confirmed
    pending_price INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ship, symbol)
);
"""


@dataclass(frozen=True)
class Cost:
    unit_cost: float  # average over everything of this good in the hold
    bought_at: str  # market of the latest purchase


class CostBook:
    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

    def costs(self, ship: str) -> dict[str, Cost]:
        rows = self._db.execute("SELECT * FROM cargo_costs WHERE ship = ? AND units > 0", (ship,))
        return {r["symbol"]: Cost(r["total_cost"] / r["units"], r["bought_at"]) for r in rows}

    def begin_purchase(self, ship: str, symbol: str, units: int, price: int, waypoint: str) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT INTO cargo_costs (ship, symbol, bought_at, pending_units, pending_price) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(ship, symbol) DO UPDATE SET
                    bought_at = excluded.bought_at,
                    pending_units = excluded.pending_units,
                    pending_price = excluded.pending_price
                """,
                (ship, symbol, waypoint, units, price),
            )

    def finish_purchase(self, ship: str, symbol: str, units: int, total: int) -> None:
        """Confirm the pending purchase with what it really cost, or drop it with 0 units."""
        with self._db:
            self._db.execute(
                "UPDATE cargo_costs SET units = units + ?, total_cost = total_cost + ?, pending_units = 0"
                " WHERE ship = ? AND symbol = ?",
                (units, total, ship, symbol),
            )

    def reconcile(self, ship: str, cargo: Cargo) -> int:
        """Make the books match the hold: after a sale, a resync or a restart.

        Returns the credits spent on purchases that turned out to have gone
        through although their answer never arrived.
        """
        recovered = 0
        with self._db:
            for r in self._db.execute("SELECT * FROM cargo_costs WHERE ship = ?", (ship,)).fetchall():
                units, total, held = r["units"], r["total_cost"], cargo.units_of(r["symbol"])
                arrived = max(0, min(held - units, r["pending_units"]))
                units, total = units + arrived, total + arrived * r["pending_price"]
                recovered += arrived * r["pending_price"]
                if held < units:
                    total, units = total * held / units, held
                if units == 0:
                    self._db.execute("DELETE FROM cargo_costs WHERE ship = ? AND symbol = ?", (ship, r["symbol"]))
                else:
                    self._db.execute(
                        "UPDATE cargo_costs SET units = ?, total_cost = ?, pending_units = 0"
                        " WHERE ship = ? AND symbol = ?",
                        (units, total, ship, r["symbol"]),
                    )
        return recovered

    def clear(self) -> None:
        """Forget everything, for a server reset."""
        with self._db:
            self._db.execute("DELETE FROM cargo_costs")
