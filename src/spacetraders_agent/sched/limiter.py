"""Client-side rate limiting for the SpaceTraders API.

The API allows 2 requests per second per account and per IP, plus a burst of
30 requests over 60 seconds (https://docs.spacetraders.io/api-guide/rate-limits).

We model that as two token buckets:

* a steady bucket refilled at 2 tokens/s with capacity 2, used for every task;
* a burst pool of 30 tokens refilled over 60 s, held in reserve for urgent
  tasks or a backed-up queue.

Everything here is pure: callers pass ``now`` (monotonic seconds) in, which
keeps the logic testable without real time.
"""

from __future__ import annotations


class TokenBucket:
    def __init__(self, rate: float, capacity: float, now: float) -> None:
        if rate <= 0 or capacity <= 0:
            raise ValueError("rate and capacity must be positive")
        self.rate = rate
        self.capacity = capacity
        self.tokens = capacity
        self.updated = now

    def _refill(self, now: float) -> None:
        if now > self.updated:
            self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
            self.updated = now

    def try_take(self, now: float) -> bool:
        self._refill(now)
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False

    def wait_time(self, now: float) -> float:
        """Seconds until one token is available."""
        self._refill(now)
        if self.tokens >= 1.0:
            return 0.0
        return (1.0 - self.tokens) / self.rate

    def drain(self, now: float) -> None:
        self._refill(now)
        self.tokens = 0.0


class RateLimiter:
    def __init__(
        self,
        now: float,
        *,
        steady_rate: float = 2.0,
        steady_capacity: float = 2.0,
        burst_size: float = 30.0,
        burst_window: float = 60.0,
    ) -> None:
        self.steady = TokenBucket(steady_rate, steady_capacity, now)
        self.burst: TokenBucket | None = (
            TokenBucket(burst_size / burst_window, burst_size, now) if burst_size > 0 else None
        )
        self.blocked_until = 0.0
        self.burst_used = 0

    def acquire(self, now: float, allow_burst: bool = False) -> float:
        """Take a token if one is available.

        Returns 0.0 when a token was taken (the caller may send now), otherwise
        the number of seconds to wait before asking again.
        """
        if now < self.blocked_until:
            return self.blocked_until - now
        if self.steady.try_take(now):
            return 0.0
        if allow_burst and self.burst is not None and self.burst.try_take(now):
            self.burst_used += 1
            return 0.0
        return self.steady.wait_time(now)

    def penalize(self, now: float, seconds: float) -> None:
        """The server said slow down: send nothing for ``seconds`` and empty both buckets."""
        self.blocked_until = max(self.blocked_until, now + max(0.0, seconds))
        self.steady.drain(now)
        if self.burst is not None:
            self.burst.drain(now)
