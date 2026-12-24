"""Shared survey cache: any miner at a waypoint can use any ship's surveys."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

# Surveys expire on the server's wall clock and ours may drift (WSL after
# the host sleeps), so stop using a survey well before it expires.
EXPIRY_MARGIN = timedelta(seconds=60)
SIZE_RANK = {"LARGE": 3, "MODERATE": 2, "SMALL": 1}


@dataclass
class CachedSurvey:
    raw: dict[str, Any]  # sent back verbatim; the server checks its signature
    signature: str
    waypoint: str
    deposits: list[str]
    expiration: datetime
    size: str


class SurveyCache:
    def __init__(self) -> None:
        self._by_signature: dict[str, CachedSurvey] = {}

    def add(self, raw_surveys: list[dict[str, Any]]) -> None:
        for raw in raw_surveys:
            survey = CachedSurvey(
                raw=raw,
                signature=raw["signature"],
                waypoint=raw["symbol"],
                deposits=[d["symbol"] for d in raw.get("deposits", [])],
                expiration=datetime.fromisoformat(raw["expiration"].replace("Z", "+00:00")),
                size=raw.get("size", "SMALL"),
            )
            self._by_signature[survey.signature] = survey

    def discard(self, signature: str) -> None:
        self._by_signature.pop(signature, None)

    def prune(self, now_wall: datetime) -> None:
        for sig, survey in list(self._by_signature.items()):
            if survey.expiration - EXPIRY_MARGIN <= now_wall:
                del self._by_signature[sig]

    @staticmethod
    def score(survey: CachedSurvey, wanted: set[str]) -> float:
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
        self.prune(now_wall)
        candidates = [s for s in self._by_signature.values() if s.waypoint == waypoint]
        scored = [(self.score(s, wanted), SIZE_RANK.get(s.size, 0), s) for s in candidates]
        scored = [entry for entry in scored if entry[0] >= min_fraction and entry[0] > 0]
        if not scored:
            return None
        scored.sort(key=lambda e: (e[0], e[1]), reverse=True)
        return scored[0][2].raw

    def __len__(self) -> int:
        return len(self._by_signature)
