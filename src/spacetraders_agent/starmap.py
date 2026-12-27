"""Shared map of what the ships have found, kept in SQLite.

Explorers write it, and any ship or command can read it: which places a system
has and their traits, and which gates connect. What markets trade is in the
shared ``PriceCache``, and what shipyards sell in the ``ShipyardCache``.

The whole map is also held in memory, so a behavior can decide its next step
without reading the database. Use one instance per process: explorers share it
to see each other's findings, and the claims that keep two of them from going
to the same place live only in memory.
"""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime

from spacetraders_agent.api.endpoints import system_of
from spacetraders_agent.api.models import Waypoint

UNCHARTED = "UNCHARTED"
MARKETPLACE = "MARKETPLACE"
SHIPYARD = "SHIPYARD"
JUMP_GATE = "JUMP_GATE"

SCHEMA = """
CREATE TABLE IF NOT EXISTS map_systems (
    system      TEXT PRIMARY KEY,
    type        TEXT NOT NULL,
    x           INTEGER NOT NULL,
    y           INTEGER NOT NULL,
    listed_ts   REAL NOT NULL,
    explored_ts REAL,           -- when a ship first found nothing left to visit; NULL = not yet
    seen_by     TEXT
);
CREATE TABLE IF NOT EXISTS map_places (
    waypoint           TEXT PRIMARY KEY,
    system             TEXT NOT NULL,
    type               TEXT NOT NULL,
    x                  INTEGER NOT NULL,
    y                  INTEGER NOT NULL,
    orbits             TEXT,
    traits             TEXT NOT NULL,   -- JSON list; empty while they are unknown
    charted            INTEGER NOT NULL,
    under_construction INTEGER NOT NULL,
    seen_ts            REAL NOT NULL,
    seen_by            TEXT
);
CREATE TABLE IF NOT EXISTS map_gates (
    waypoint TEXT PRIMARY KEY,
    links    TEXT NOT NULL,             -- JSON list of the gates it connects to
    seen_ts  REAL NOT NULL,
    seen_by  TEXT
);
"""


@dataclass(frozen=True)
class Place:
    symbol: str
    type: str
    x: int
    y: int
    orbits: str | None = None
    traits: frozenset[str] = frozenset()  # empty while unknown: check ``charted``
    charted: bool = True
    under_construction: bool = False
    seen_ts: float = 0.0

    @property
    def is_gate(self) -> bool:
        return self.type == JUMP_GATE

    @property
    def unknown(self) -> bool:
        """Uncharted, and no scan has shown its traits either."""
        return not self.charted and not self.traits

    def distance_to(self, other: Place) -> float:
        return ((self.x - other.x) ** 2 + (self.y - other.y) ** 2) ** 0.5


@dataclass
class SystemMap:
    symbol: str
    type: str
    x: int
    y: int
    explored_ts: float | None = None
    places: dict[str, Place] = field(default_factory=dict)
    gate_symbol: str | None = None

    @property
    def gate(self) -> Place | None:
        return self.places[self.gate_symbol] if self.gate_symbol is not None else None

    def add(self, place: Place) -> None:
        self.places[place.symbol] = place
        if place.is_gate:
            self.gate_symbol = place.symbol


class StarMap:
    """Every system, place and gate link we know of, kept across restarts."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()
        self.systems: dict[str, SystemMap] = {}
        self.links: dict[str, tuple[str, ...]] = {}  # gate -> the gates it connects to
        self._claims: dict[tuple[str, str], str] = {}  # (ship, kind of claim) -> symbol
        self._load()

    def _load(self) -> None:
        for r in self._db.execute("SELECT * FROM map_systems ORDER BY system"):
            self.systems[r["system"]] = SystemMap(r["system"], r["type"], r["x"], r["y"], r["explored_ts"])
        for r in self._db.execute("SELECT * FROM map_places ORDER BY waypoint"):
            place = Place(
                symbol=r["waypoint"],
                type=r["type"],
                x=r["x"],
                y=r["y"],
                orbits=r["orbits"],
                traits=frozenset(json.loads(r["traits"])),
                charted=bool(r["charted"]),
                under_construction=bool(r["under_construction"]),
                seen_ts=r["seen_ts"],
            )
            self.systems[r["system"]].add(place)
        for r in self._db.execute("SELECT * FROM map_gates"):
            self.links[r["waypoint"]] = tuple(json.loads(r["links"]))

    # -- writes --------------------------------------------------------------

    def record_system(
        self,
        symbol: str,
        kind: str,
        x: int,
        y: int,
        places: Iterable[Waypoint],
        now_wall: datetime,
        seen_by: str | None = None,
    ) -> SystemMap:
        """Store a system together with the complete list of its places."""
        with self._db:
            self._db.execute(
                """
                INSERT INTO map_systems (system, type, x, y, listed_ts, seen_by) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(system) DO UPDATE SET
                    type = excluded.type, x = excluded.x, y = excluded.y,
                    listed_ts = excluded.listed_ts, seen_by = excluded.seen_by
                """,
                (symbol, kind, x, y, now_wall.timestamp(), seen_by),
            )
        known = self.systems.get(symbol)
        self.systems[symbol] = (
            replace(known, type=kind, x=x, y=y) if known is not None else SystemMap(symbol, kind, x, y)
        )
        self.record_places(places, now_wall, seen_by)
        return self.systems[symbol]

    def record_places(
        self, places: Iterable[Waypoint], now_wall: datetime, seen_by: str | None = None, scanned: bool = False
    ) -> list[Place]:
        """Store places from a list, a single read, a chart or a scan. Their system must be listed already.

        An answer that hides the traits, or leaves something out as a scan
        does, never erases what is already known.
        """
        merged = [self._merged(w, now_wall, scanned) for w in places]
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO map_places VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        p.symbol,
                        system_of(p.symbol),
                        p.type,
                        p.x,
                        p.y,
                        p.orbits,
                        json.dumps(sorted(p.traits)),
                        p.charted,
                        p.under_construction,
                        p.seen_ts,
                        seen_by,
                    )
                    for p in merged
                ],
            )
        for p in merged:
            self.systems[system_of(p.symbol)].add(p)
        return merged

    def _merged(self, waypoint: Waypoint, now_wall: datetime, scanned: bool) -> Place:
        system = self.systems[system_of(waypoint.symbol)]
        old = system.places.get(waypoint.symbol)
        traits = frozenset(t.symbol for t in waypoint.traits)
        charted = UNCHARTED not in traits
        if scanned:
            # A scan shows the traits of uncharted places too, so only the chart
            # itself says whether there is one.
            charted = bool((waypoint.chart or {}).get("submittedBy"))
        traits -= {UNCHARTED}
        building = waypoint.is_under_construction
        if building is None:
            building = old.under_construction if old is not None else False
        return Place(
            symbol=waypoint.symbol,
            type=waypoint.type,
            x=waypoint.x,
            y=waypoint.y,
            orbits=waypoint.orbits or (old.orbits if old is not None else None),
            traits=traits or (old.traits if old is not None else traits),
            charted=charted or (old is not None and old.charted),
            under_construction=building,
            seen_ts=now_wall.timestamp(),
        )

    def record_gate(self, gate: str, links: Iterable[str], now_wall: datetime, seen_by: str | None = None) -> None:
        links = tuple(links)
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO map_gates VALUES (?, ?, ?, ?)",
                (gate, json.dumps(links), now_wall.timestamp(), seen_by),
            )
        self.links[gate] = links

    def set_under_construction(self, waypoint: str, building: bool, now_wall: datetime) -> None:
        system = self.systems.get(system_of(waypoint))
        if system is None or waypoint not in system.places:
            return
        ts = now_wall.timestamp()
        system.places[waypoint] = replace(system.places[waypoint], under_construction=building, seen_ts=ts)
        with self._db:
            self._db.execute(
                "UPDATE map_places SET under_construction = ?, seen_ts = ? WHERE waypoint = ?", (building, ts, waypoint)
            )

    def mark_explored(self, system: str, now_wall: datetime) -> None:
        self.systems[system].explored_ts = now_wall.timestamp()
        with self._db:
            self._db.execute("UPDATE map_systems SET explored_ts = ? WHERE system = ?", (now_wall.timestamp(), system))

    def clear(self) -> None:
        """Forget everything, for a server reset: the new game has a new universe."""
        with self._db:
            for table in ("map_systems", "map_places", "map_gates"):
                self._db.execute(f"DELETE FROM {table}")
        self.systems.clear()
        self.links.clear()
        self._claims.clear()

    # -- reads ---------------------------------------------------------------

    def place(self, waypoint: str) -> Place | None:
        system = self.systems.get(system_of(waypoint))
        return system.places.get(waypoint) if system is not None else None

    def linked_gates(self, system: str) -> tuple[str, ...]:
        """The gates a system's own gate connects to, as far as we know."""
        info = self.systems.get(system)
        gate = info.gate if info is not None else None
        return self.links.get(gate.symbol, ()) if gate is not None else ()

    def hops_from(self, start: str, max_hops: int) -> dict[str, int]:
        """Every known system within ``max_hops`` gates of ``start``, nearest first."""
        hops = {start: 0}
        queue = deque([start])
        while queue:
            system = queue.popleft()
            if hops[system] == max_hops:
                continue
            for gate in self.linked_gates(system):
                neighbour = system_of(gate)
                if neighbour not in hops:
                    hops[neighbour] = hops[system] + 1
                    queue.append(neighbour)
        return hops

    # -- claims --------------------------------------------------------------

    def claim(
        self, ship: str, *, place: str | None = None, system: str | None = None, reading: str | None = None
    ) -> None:
        """Say what ``ship`` is working on, in place of whatever it claimed before.

        ``place`` is where it is or is going to, ``system`` the system it works
        in or is on its way to, and ``reading`` what it is asking the server for.
        """
        for kind, symbol in (("place", place), ("system", system), ("reading", reading)):
            if symbol is None:
                self._claims.pop((ship, kind), None)
            else:
                self._claims[ship, kind] = symbol

    def release(self, ship: str) -> None:
        self.claim(ship)

    def claimed_by(self, ship: str, kind: str) -> str | None:
        return self._claims.get((ship, kind))

    def claimed_by_others(self, ship: str, kind: str) -> frozenset[str]:
        return frozenset(symbol for (owner, k), symbol in self._claims.items() if owner != ship and k == kind)
