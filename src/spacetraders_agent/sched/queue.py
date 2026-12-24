"""Task queue: a delay heap feeding a ready list ordered by priority.

* Tasks whose ``not_before`` is in the future wait in a heap.
* Ready tasks are picked by effective priority, then the time they became
  ready, then submission order, so ships in the same class take turns.
* Effective priority improves by one class (10 points) for every
  ``aging_seconds`` a task has been ready, so low classes cannot starve.

The ready list is scanned linearly. With one outstanding task per ship it
holds at most one entry per ship, so a scan is cheaper than keeping a heap
whose keys change as tasks age.

Pure: callers pass ``now`` (monotonic seconds).
"""

from __future__ import annotations

import heapq
import itertools
from collections import Counter

from spacetraders_agent.sched.task import Priority, Task


class TaskQueue:
    def __init__(self, aging_seconds: float = 30.0) -> None:
        self.aging_seconds = aging_seconds
        self._delayed: list[tuple[float, int, Task]] = []
        self._ready: list[Task] = []
        self._seq = itertools.count(1)
        self._by_ship: dict[str, Task] = {}

    # -- adding and removing -------------------------------------------------

    def push(self, task: Task, now: float) -> None:
        if task.ship is not None:
            existing = self._by_ship.get(task.ship)
            if existing is not None and existing is not task and not existing.is_dead:
                raise ValueError(f"ship {task.ship} already has a queued task ({existing.op})")
            self._by_ship[task.ship] = task
        task.seq = next(self._seq)
        if task.not_before > now:
            heapq.heappush(self._delayed, (task.not_before, task.seq, task))
        else:
            task.ready_at = now
            self._ready.append(task)

    def cancel_task(self, task: Task) -> None:
        task.cancelled = True
        if task in self._ready:
            self._ready.remove(task)
        self._forget(task)

    def cancel_ship(self, ship: str) -> Task | None:
        task = self._by_ship.get(ship)
        if task is not None:
            self.cancel_task(task)
        return task

    def take_expired(self, now: float) -> list[Task]:
        """Remove and return live tasks whose ``expires`` has passed."""
        expired: list[Task] = []
        for task in list(self._ready):
            if task.expires is not None and task.expires <= now and not task.is_dead:
                expired.append(task)
                self._ready.remove(task)
                self._forget(task)
        for _, _, task in self._delayed:
            if task.expires is not None and task.expires <= now and not task.is_dead:
                expired.append(task)
                task.cancelled = True  # removed lazily from the heap
                self._forget(task)
        return expired

    # -- picking -------------------------------------------------------------

    def effective_priority(self, task: Task, now: float) -> int:
        if self.aging_seconds <= 0:
            return int(task.priority)
        steps = int(max(0.0, now - task.ready_at) // self.aging_seconds)
        return max(int(Priority.CRITICAL), int(task.priority) - 10 * steps)

    def peek(self, now: float) -> Task | None:
        self._promote(now)
        self._purge_dead()
        if not self._ready:
            return None
        return min(
            self._ready,
            key=lambda t: (self.effective_priority(t, now), t.ready_at, t.seq),
        )

    def pop(self, now: float) -> Task | None:
        task = self.peek(now)
        if task is not None:
            self._ready.remove(task)
            self._forget(task)
        return task

    def next_wake(self, now: float) -> float | None:
        """When something becomes ready: ``now`` if already, else a future time, else None."""
        self._promote(now)
        self._purge_dead()
        if self._ready:
            return now
        while self._delayed and self._delayed[0][2].is_dead:
            _, _, task = heapq.heappop(self._delayed)
            self._forget(task)
        return self._delayed[0][0] if self._delayed else None

    # -- introspection -------------------------------------------------------

    def ready_count(self) -> int:
        return sum(1 for t in self._ready if not t.is_dead)

    def __len__(self) -> int:
        return self.ready_count() + sum(1 for _, _, t in self._delayed if not t.is_dead)

    def depth_by_priority(self) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for t in self._ready:
            if not t.is_dead:
                counts[t.priority.name] += 1
        for _, _, t in self._delayed:
            if not t.is_dead:
                counts[f"{t.priority.name}_waiting"] += 1
        return dict(counts)

    # -- internals -----------------------------------------------------------

    def _promote(self, now: float) -> None:
        while self._delayed and self._delayed[0][0] <= now:
            _, _, task = heapq.heappop(self._delayed)
            if task.is_dead:
                self._forget(task)
                continue
            task.ready_at = task.not_before
            self._ready.append(task)

    def _purge_dead(self) -> None:
        dead = [t for t in self._ready if t.is_dead]
        for task in dead:
            self._ready.remove(task)
            self._forget(task)

    def _forget(self, task: Task) -> None:
        if task.ship is not None and self._by_ship.get(task.ship) is task:
            del self._by_ship[task.ship]
