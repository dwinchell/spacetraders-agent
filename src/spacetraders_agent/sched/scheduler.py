"""The scheduler: the only code that talks to the API.

Behaviors call ``await scheduler.submit(task)`` and get back the response's
``data`` (or a typed exception). ``run()`` drains the queue through one
rate limiter.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable

from spacetraders_agent.api.client import ApiResponse, Transport
from spacetraders_agent.api.errors import TaskExpired, TransportError, error_from_response
from spacetraders_agent.sched.limiter import RateLimiter
from spacetraders_agent.sched.queue import TaskQueue
from spacetraders_agent.sched.task import Priority, Task

log = logging.getLogger(__name__)

HOUSEKEEPING_INTERVAL = 5.0  # wake at least this often to expire tasks


@dataclass
class SchedulerStats:
    sent: int = 0
    succeeded: int = 0
    failed: int = 0
    rate_limited: int = 0
    server_busy: int = 0
    transport_errors: int = 0
    retried: int = 0
    sent_by_priority: Counter[str] = field(default_factory=Counter)
    total_wait: float = 0.0  # seconds tasks spent ready before being sent

    def as_dict(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "rate_limited": self.rate_limited,
            "server_busy": self.server_busy,
            "transport_errors": self.transport_errors,
            "retried": self.retried,
            "sent_by_priority": dict(self.sent_by_priority),
            "avg_ready_wait_s": round(self.total_wait / self.sent, 3) if self.sent else 0.0,
        }


def retry_after_seconds(response: ApiResponse, fallback: float) -> float:
    header = response.headers.get("retry-after") if response.headers else None
    if header:
        try:
            return max(0.0, float(header))
        except ValueError:
            pass
    if isinstance(response.body, dict):
        data = (response.body.get("error") or {}).get("data") or {}
        if isinstance(data, dict) and data.get("retryAfter") is not None:
            try:
                return max(0.0, float(data["retryAfter"]))
            except (TypeError, ValueError):
                pass
    # A 429 without our headers can come from the cloud provider: back off.
    return fallback


class Scheduler:
    def __init__(
        self,
        transport: Transport,
        *,
        limiter: RateLimiter | None = None,
        queue: TaskQueue | None = None,
        max_in_flight: int = 4,
        burst_queue_threshold: int = 8,
        pause_on_502: float = 180.0,
        max_attempts: int = 5,
        backoff_base: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._clock = clock
        self._limiter = limiter or RateLimiter(clock())
        self._queue = queue or TaskQueue()
        self.max_in_flight = max_in_flight
        self.burst_queue_threshold = burst_queue_threshold
        self.pause_on_502 = pause_on_502
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.stats = SchedulerStats()
        self._wake = asyncio.Event()
        self._in_flight = 0
        self._executions: set[asyncio.Task[None]] = set()

    # -- public API ----------------------------------------------------------

    async def submit(self, task: Task) -> Any:
        """Queue ``task`` and wait for its result."""
        loop = asyncio.get_running_loop()
        task.future = loop.create_future()
        self._queue.push(task, self._clock())
        self._wake.set()
        try:
            return await task.future
        except asyncio.CancelledError:
            self._queue.cancel_task(task)
            raise

    def cancel_ship(self, ship: str) -> None:
        task = self._queue.cancel_ship(ship)
        if task is not None and task.future is not None and not task.future.done():
            task.future.cancel()

    def queue_depth(self) -> dict[str, int]:
        return self._queue.depth_by_priority()

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def burst_used(self) -> int:
        return self._limiter.burst_used

    async def run(self) -> None:
        try:
            while True:
                self._wake.clear()
                now = self._clock()
                for task in self._queue.take_expired(now):
                    self._fail(task, TaskExpired(f"{task.op} for {task.ship} expired"))

                timeout: float | None = HOUSEKEEPING_INTERVAL
                if self._in_flight < self.max_in_flight:
                    wake_at = self._queue.next_wake(now)
                    if wake_at is not None and wake_at <= now:
                        candidate = self._queue.peek(now)
                        assert candidate is not None
                        allow_burst = (
                            candidate.priority <= Priority.CONTRACTS
                            or self._queue.ready_count() >= self.burst_queue_threshold
                        )
                        wait = self._limiter.acquire(now, allow_burst)
                        if wait <= 0:
                            task = self._queue.pop(now)
                            assert task is candidate
                            self._dispatch(task, now)
                            continue
                        timeout = min(timeout, wait)
                    elif wake_at is not None:
                        timeout = min(timeout, wake_at - now)
                await self._wait(timeout)
        finally:
            for execution in list(self._executions):
                execution.cancel()

    # -- internals -----------------------------------------------------------

    async def _wait(self, timeout: float | None) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), timeout)
        except TimeoutError:
            pass

    def _dispatch(self, task: Task, now: float) -> None:
        self._in_flight += 1
        self.stats.sent += 1
        self.stats.sent_by_priority[task.priority.name] += 1
        self.stats.total_wait += max(0.0, now - task.ready_at)
        execution = asyncio.create_task(self._execute(task), name=f"api-{task.op}-{task.ship}")
        self._executions.add(execution)
        execution.add_done_callback(self._executions.discard)

    def _backoff(self, attempt: int) -> float:
        return self.backoff_base * (2 ** max(0, attempt - 1)) * (1 + random.random() * 0.25)

    async def _execute(self, task: Task) -> None:
        try:
            if task.is_dead:
                return
            task.attempt += 1
            try:
                response = await self._transport.send(task)
            except TransportError as exc:
                self.stats.transport_errors += 1
                # A GET is safe to repeat. A POST may already have happened,
                # so hand the error back and let the behavior refetch state.
                if task.method == "GET" and task.attempt < self.max_attempts:
                    self._requeue(task, self._backoff(task.attempt))
                else:
                    self._fail(task, exc)
                return

            now = self._clock()
            status = response.status
            if 200 <= status < 300:
                self.stats.succeeded += 1
                if task.future is not None and not task.future.done():
                    task.future.set_result(response.data)
                return
            if status == 429:
                self.stats.rate_limited += 1
                delay = retry_after_seconds(response, fallback=self._backoff(task.attempt))
                self._limiter.penalize(now, delay)
                log.warning("rate limited by server; pausing %.1fs", delay, extra={"op": task.op, "ship": task.ship})
                if task.attempt < self.max_attempts * 2:
                    self._requeue(task, delay)
                else:
                    self._fail(task, error_from_response(status, response.body))
                return
            if status == 502:
                self.stats.server_busy += 1
                self._limiter.penalize(now, self.pause_on_502)
                log.warning("502 from server (DDoS protection); pausing all requests %.0fs", self.pause_on_502)
                if task.attempt < self.max_attempts:
                    self._requeue(task, self.pause_on_502)
                else:
                    self._fail(task, error_from_response(status, response.body))
                return
            if status >= 500 and task.attempt < self.max_attempts:
                self._requeue(task, self._backoff(task.attempt))
                return
            self._fail(task, error_from_response(status, response.body))
        finally:
            self._in_flight -= 1
            self._wake.set()

    def _requeue(self, task: Task, delay: float) -> None:
        if task.is_dead:
            return
        self.stats.retried += 1
        now = self._clock()
        task.not_before = now + delay
        self._queue.push(task, now)
        self._wake.set()

    def _fail(self, task: Task, exc: BaseException) -> None:
        self.stats.failed += 1
        if task.future is not None and not task.future.done():
            task.future.set_exception(exc)
