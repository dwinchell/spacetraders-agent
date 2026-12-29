"""What our ships know together about each contract, kept in SQLite.

Several ships can work on one contract, and a restart can find a ship halfway
with goods aboard. So these facts belong to the contract, not to one ship:

* the contract as the game last reported it,
* what our ships have spent on its goods, and on fuel while working on it,
* what each ship carries for it, and how much it has set out to fetch.

A ship writes down what it will fetch before it goes, so that two ships do not
buy the same units.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Mapping

from spacetraders_agent.api.models import Contract

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
    id   TEXT PRIMARY KEY,
    data TEXT NOT NULL             -- the game's own JSON, as last seen
);
CREATE TABLE IF NOT EXISTS contract_ships (
    contract   TEXT NOT NULL,
    ship       TEXT NOT NULL,
    goods_cost INTEGER NOT NULL DEFAULT 0,
    fuel_cost  INTEGER NOT NULL DEFAULT 0,
    active     INTEGER NOT NULL DEFAULT 1,   -- 0 = its orders no longer name this contract
    PRIMARY KEY (contract, ship)
);
CREATE TABLE IF NOT EXISTS contract_loads (
    contract TEXT NOT NULL,
    ship     TEXT NOT NULL,
    symbol   TEXT NOT NULL,
    aboard   INTEGER NOT NULL,     -- in the hold now
    planned  INTEGER NOT NULL,     -- in the hold once the ship has bought what it set out for
    PRIMARY KEY (contract, ship, symbol)
);
"""


@dataclass(frozen=True)
class Load:
    aboard: int = 0
    planned: int = 0


@dataclass(frozen=True)
class Team:
    """Everybody's part in one contract, as one of its ships sees it."""

    goods_cost: int = 0  # spent on its goods so far, by all ships
    fuel_cost: int = 0
    ships: int = 1  # working on it now, this ship included
    others_aboard: Mapping[str, int] = field(default_factory=Counter)
    others_planned: Mapping[str, int] = field(default_factory=Counter)


class ContractBook:
    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

    # -- the contract itself ---------------------------------------------------

    def save(self, raw: Mapping[str, Any]) -> Contract:
        """Store a contract from a response, and return the newest version we have.

        Two ships' responses can arrive out of order. Deliveries only go up, so
        the version with more delivered is the newer one.
        """
        new = Contract.model_validate(raw)
        known = self.get(new.id)
        if known is not None and known.progress > new.progress:
            return known
        with self._db:
            self._db.execute(
                "INSERT INTO contracts (id, data) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                (new.id, json.dumps(raw)),
            )
        return new

    def get(self, contract_id: str) -> Contract | None:
        row = self._db.execute("SELECT data FROM contracts WHERE id = ?", (contract_id,)).fetchone()
        return Contract.model_validate_json(row["data"]) if row is not None else None

    def all(self) -> list[Contract]:
        rows = self._db.execute("SELECT data FROM contracts ORDER BY id").fetchall()
        return [Contract.model_validate_json(r["data"]) for r in rows]

    # -- who does what ---------------------------------------------------------

    def join(self, contract_id: str, ship: str) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO contract_ships (contract, ship) VALUES (?, ?)"
                " ON CONFLICT(contract, ship) DO UPDATE SET active = 1",
                (contract_id, ship),
            )

    def set_loads(self, contract_id: str, ship: str, loads: Mapping[str, Load]) -> None:
        with self._db:
            self._db.execute("DELETE FROM contract_loads WHERE contract = ? AND ship = ?", (contract_id, ship))
            self._db.executemany(
                "INSERT INTO contract_loads VALUES (?, ?, ?, ?, ?)",
                [(contract_id, ship, s, n.aboard, n.planned) for s, n in loads.items() if n.aboard or n.planned],
            )

    def loads(self, contract_id: str, ship: str) -> dict[str, Load]:
        rows = self._db.execute(
            "SELECT symbol, aboard, planned FROM contract_loads WHERE contract = ? AND ship = ?", (contract_id, ship)
        )
        return {r["symbol"]: Load(r["aboard"], r["planned"]) for r in rows}

    def keep_only(self, assigned: Mapping[str, str]) -> None:
        """Release what other ships planned or carry. ``assigned`` maps each ship to its contract."""
        with self._db:
            for r in self._db.execute("SELECT contract, ship FROM contract_ships WHERE active = 1").fetchall():
                if assigned.get(r["ship"]) != r["contract"]:
                    key = (r["contract"], r["ship"])
                    self._db.execute("UPDATE contract_ships SET active = 0 WHERE contract = ? AND ship = ?", key)
                    self._db.execute("DELETE FROM contract_loads WHERE contract = ? AND ship = ?", key)

    # -- money -----------------------------------------------------------------

    def add_cost(self, contract_id: str, ship: str, *, goods: int = 0, fuel: int = 0) -> None:
        with self._db:
            self._db.execute(
                "UPDATE contract_ships SET goods_cost = goods_cost + ?, fuel_cost = fuel_cost + ?"
                " WHERE contract = ? AND ship = ?",
                (goods, fuel, contract_id, ship),
            )

    def team(self, contract_id: str, ship: str) -> Team:
        """What this contract has cost so far, and what the other ships carry for it."""
        cost = self._db.execute(
            "SELECT COALESCE(SUM(goods_cost), 0) AS goods, COALESCE(SUM(fuel_cost), 0) AS fuel,"
            " COALESCE(SUM(active), 0) AS ships FROM contract_ships WHERE contract = ?",
            (contract_id,),
        ).fetchone()
        aboard: Counter[str] = Counter()
        planned: Counter[str] = Counter()
        for r in self._db.execute(
            "SELECT symbol, aboard, planned FROM contract_loads WHERE contract = ? AND ship != ?", (contract_id, ship)
        ):
            aboard[r["symbol"]] += r["aboard"]
            planned[r["symbol"]] += max(r["aboard"], r["planned"])
        return Team(cost["goods"], cost["fuel"], max(1, cost["ships"]), aboard, planned)

    def clear(self) -> None:
        """Forget everything, for a server reset."""
        with self._db:
            for table in ("contracts", "contract_ships", "contract_loads"):
                self._db.execute(f"DELETE FROM {table}")
