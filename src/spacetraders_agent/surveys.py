"""Shared survey store, kept in SQLite.

Surveys belong to an asteroid, not to the ship that made them: one ship can
survey while any number of others mine with the results. Each survey row also
tracks how often it was used, how many units it yielded, and why it stopped
being usable (expired, exhausted, or rejected by the server).
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

# Surveys expire on the server's wall clock and ours may drift (WSL after
# the host sleeps), so stop using a survey well before it expires.
EXPIRY_MARGIN = timedelta(seconds=60)
SIZE_RANK = {"LARGE": 3, "MODERATE": 2, "SMALL": 1}

ACTIVE = "active"
EXHAUSTED = "exhausted"
EXPIRED = "expired"
REJECTED = "rejected"

SCHEMA = """
CREATE TABLE IF NOT EXISTS surveys (
    signature    TEXT PRIMARY KEY,
    waypoint     TEXT NOT NULL,
    size         TEXT NOT NULL,
    deposits     TEXT NOT NULL,
    expiration   TEXT NOT NULL,
    raw          TEXT NOT NULL,
    surveyed_by  TEXT,
    created_ts   REAL NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active',
    uses         INTEGER NOT NULL DEFAULT 0,
    units_mined  INTEGER NOT NULL DEFAULT 0,
    last_used_by TEXT
);
CREATE INDEX IF NOT EXISTS surveys_waypoint_status ON surveys (waypoint, status);
"""


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def deposit_counts(raw: dict[str, Any]) -> Counter[str]:
    """``{"IRON_ORE": 3, "QUARTZ_SAND": 2}`` from a survey's deposits list."""
    return Counter(d["symbol"] for d in raw.get("deposits", []))


def describe(raw: dict[str, Any]) -> str:
    """``MODERATE IRON_ORE 3, QUARTZ_SAND 2`` for logs."""
    counts = deposit_counts(raw).most_common()
    return f"{raw.get('size', '?')} " + ", ".join(f"{symbol} {n}" for symbol, n in counts)


@dataclass
class StoredSurvey:
    signature: str
    waypoint: str
    size: str
    deposits: list[str]
    expiration: datetime
    raw: dict[str, Any]  # sent back verbatim; the server checks its signature
    surveyed_by: str | None
    status: str
    uses: int
    units_mined: int

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> StoredSurvey:
        return cls(
            signature=row["signature"],
            waypoint=row["waypoint"],
            size=row["size"],
            deposits=json.loads(row["deposits"]),
            expiration=parse_time(row["expiration"]),
            raw=json.loads(row["raw"]),
            surveyed_by=row["surveyed_by"],
            status=row["status"],
            uses=row["uses"],
            units_mined=row["units_mined"],
        )


class SurveyStore:
    """Surveys shared by every ship in the process, and kept across restarts."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

    # -- writes --------------------------------------------------------------

    def add(self, raw_surveys: list[dict[str, Any]], surveyed_by: str | None = None) -> None:
        for raw in raw_surveys:
            self._db.execute(
                """
                INSERT OR IGNORE INTO surveys
                    (signature, waypoint, size, deposits, expiration, raw, surveyed_by, created_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    raw["signature"],
                    raw["symbol"],
                    raw.get("size", "SMALL"),
                    json.dumps([d["symbol"] for d in raw.get("deposits", [])]),
                    raw["expiration"],
                    json.dumps(raw),
                    surveyed_by,
                    time.time(),
                ),
            )
        self._db.commit()

    def record_use(self, signature: str, units: int, ship: str) -> None:
        self._db.execute(
            "UPDATE surveys SET uses = uses + 1, units_mined = units_mined + ?, last_used_by = ? WHERE signature = ?",
            (units, ship, signature),
        )
        self._db.commit()

    def retire(self, signature: str, status: str) -> None:
        """Stop offering a survey because it is exhausted, expired or was rejected."""
        self._db.execute("UPDATE surveys SET status = ? WHERE signature = ?", (status, signature))
        self._db.commit()

    def prune(self, now_wall: datetime) -> None:
        cutoff = now_wall + EXPIRY_MARGIN
        for survey in self._active():
            if survey.expiration <= cutoff:
                self.retire(survey.signature, EXPIRED)

    # -- reads ---------------------------------------------------------------

    def _active(self, waypoint: str | None = None) -> list[StoredSurvey]:
        sql = "SELECT * FROM surveys WHERE status = ?"
        args: list[Any] = [ACTIVE]
        if waypoint is not None:
            sql += " AND waypoint = ?"
            args.append(waypoint)
        return [StoredSurvey.from_row(r) for r in self._db.execute(sql, args)]

    def usable(self, waypoint: str, now_wall: datetime) -> list[StoredSurvey]:
        self.prune(now_wall)
        return self._active(waypoint)

    def active_count(self, waypoint: str, now_wall: datetime) -> int:
        return len(self.usable(waypoint, now_wall))

    @staticmethod
    def score(survey: StoredSurvey, wanted: set[str]) -> float:
        """Share of the survey's deposits that are goods we want."""
        if not survey.deposits:
            return 0.0
        if not wanted:
            return 1.0
        return sum(1 for d in survey.deposits if d in wanted) / len(survey.deposits)

    def best(
        self, waypoint: str, wanted: set[str], min_fraction: float, now_wall: datetime
    ) -> dict[str, Any] | None:
        """The best usable survey for ``waypoint``, or None if none is good enough."""
        scored = [(self.score(s, wanted), SIZE_RANK.get(s.size, 0), s) for s in self.usable(waypoint, now_wall)]
        scored = [entry for entry in scored if entry[0] >= min_fraction and entry[0] > 0]
        if not scored:
            return None
        scored.sort(key=lambda e: (e[0], e[1]), reverse=True)
        return scored[0][2].raw

    def entries(self, waypoint: str | None = None, include_retired: bool = False) -> list[StoredSurvey]:
        sql = "SELECT * FROM surveys WHERE 1=1"
        args: list[Any] = []
        if waypoint is not None:
            sql += " AND waypoint = ?"
            args.append(waypoint)
        if not include_retired:
            sql += " AND status = ?"
            args.append(ACTIVE)
        sql += " ORDER BY waypoint, expiration"
        return [StoredSurvey.from_row(r) for r in self._db.execute(sql, args)]

    def __len__(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM surveys WHERE status = ?", (ACTIVE,)).fetchone()[0]
