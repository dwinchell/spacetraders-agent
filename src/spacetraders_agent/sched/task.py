"""The unit of work a behavior hands to the scheduler: one API call."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any


class Priority(IntEnum):
    """Lower value runs first."""

    CRITICAL = 0  # out of fuel, about to miss a deadline
    CONTRACTS = 10
    REVENUE = 20  # extract, sell, navigate for a miner or siphoner
    SCOUTING = 30


PRIORITY_BY_CLASS: dict[str, Priority] = {
    "contracts": Priority.CONTRACTS,
    "revenue": Priority.REVENUE,
    "scouting": Priority.SCOUTING,
}


@dataclass(eq=False)
class Task:
    """One API call plus when it may run and how much it matters.

    ``ship`` groups tasks for the one-outstanding-task-per-ship rule; use
    ``None`` for calls that do not belong to a ship (status, player).
    Times are ``time.monotonic()`` seconds.
    """

    ship: str | None
    op: str
    method: str
    path: str
    body: Any = None
    params: dict[str, Any] | None = None
    priority: Priority = Priority.REVENUE
    not_before: float = 0.0
    expires: float | None = None
    attempt: int = 0
    # Filled in by the queue and scheduler.
    seq: int = 0
    ready_at: float = 0.0
    cancelled: bool = False
    future: asyncio.Future[Any] | None = field(default=None, repr=False)

    @property
    def is_dead(self) -> bool:
        """True when nobody is waiting for this task any more."""
        return self.cancelled or (self.future is not None and self.future.done())
