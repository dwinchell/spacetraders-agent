import asyncio
import time

import pytest

from spacetraders_agent.api.client import ApiResponse
from spacetraders_agent.api.errors import ApiError, CooldownError, TransportError
from spacetraders_agent.sched.limiter import RateLimiter
from spacetraders_agent.sched.scheduler import Scheduler
from spacetraders_agent.sched.task import Priority, Task


class FakeTransport:
    def __init__(self, responses=None):
        self.calls: list[tuple[float, Task]] = []
        self.responses = responses or {}

    async def send(self, task):
        self.calls.append((time.monotonic(), task))
        queue = self.responses.get(task.op)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return ApiResponse(200, {}, {"data": {"op": task.op, "ship": task.ship}})


def t(ship, op="op", method="POST", priority=Priority.REVENUE, not_before=0.0):
    return Task(ship=ship, op=op, method=method, path=f"/{op}", priority=priority, not_before=not_before)


@pytest.fixture
async def running():
    started = []

    async def start(transport, **kw):
        sched = Scheduler(transport, **kw)
        task = asyncio.create_task(sched.run())
        started.append(task)
        return sched

    yield start
    for task in started:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_returns_data(running):
    sched = await running(FakeTransport())
    result = await sched.submit(t("A", op="orbit"))
    assert result == {"op": "orbit", "ship": "A"}


async def test_respects_rate(running):
    transport = FakeTransport()
    limiter = RateLimiter(time.monotonic(), steady_rate=20.0, steady_capacity=1.0, burst_size=0)
    sched = await running(transport, limiter=limiter)
    await asyncio.gather(*(sched.submit(t(f"S{i}")) for i in range(11)))
    times = [c[0] for c in transport.calls]
    # 1 immediate token + 10 more at 20/s -> at least ~0.5 s
    assert times[-1] - times[0] >= 0.45


async def test_not_before_is_honoured(running):
    transport = FakeTransport()
    sched = await running(transport)
    start = time.monotonic()
    await sched.submit(t("A", not_before=start + 0.3))
    assert transport.calls[0][0] - start >= 0.29


async def test_priority_order_when_backed_up(running):
    transport = FakeTransport()
    limiter = RateLimiter(time.monotonic(), steady_rate=50.0, steady_capacity=1.0, burst_size=0)
    sched = await running(transport, limiter=limiter, max_in_flight=1)
    # Use up the first token so the rest queue up together.
    await sched.submit(t("warmup"))
    jobs = [
        asyncio.create_task(sched.submit(t("low", priority=Priority.SCOUTING))),
        asyncio.create_task(sched.submit(t("mid", priority=Priority.REVENUE))),
        asyncio.create_task(sched.submit(t("high", priority=Priority.CONTRACTS))),
    ]
    await asyncio.gather(*jobs)
    order = [c[1].ship for c in transport.calls[1:]]
    assert order == ["high", "mid", "low"]


async def test_429_is_retried_after_retry_after(running):
    transport = FakeTransport(
        {"orbit": [ApiResponse(429, {"retry-after": "0.2"}, {"error": {"code": 429, "message": "slow"}})]}
    )
    sched = await running(transport)
    start = time.monotonic()
    result = await sched.submit(t("A", op="orbit"))
    assert result["op"] == "orbit"
    assert len(transport.calls) == 2
    assert transport.calls[1][0] - start >= 0.19
    assert sched.stats.rate_limited == 1


async def test_game_error_is_raised_as_typed_exception(running):
    body = {"error": {"code": 4000, "message": "cooldown", "data": {"cooldown": {"remainingSeconds": 12}}}}
    sched = await running(FakeTransport({"extract": [ApiResponse(409, {}, body)]}))
    with pytest.raises(CooldownError) as info:
        await sched.submit(t("A", op="extract"))
    assert info.value.remaining_seconds == 12


async def test_get_is_retried_on_transport_error_but_post_is_not(running):
    transport = FakeTransport(
        {
            "get_ship": [TransportError("timeout")],
            "sell": [TransportError("timeout")],
        }
    )
    sched = await running(transport, backoff_base=0.01)
    assert (await sched.submit(t("A", op="get_ship", method="GET")))["op"] == "get_ship"
    with pytest.raises(TransportError):
        await sched.submit(t("B", op="sell"))


async def test_cancelled_submit_is_never_sent(running):
    transport = FakeTransport()
    sched = await running(transport)
    job = asyncio.create_task(sched.submit(t("A", not_before=time.monotonic() + 0.3)))
    await asyncio.sleep(0.05)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    await asyncio.sleep(0.4)
    assert transport.calls == []
    # The ship can queue a new task straight away.
    await sched.submit(t("A"))


async def test_4xx_without_code(running):
    sched = await running(FakeTransport({"x": [ApiResponse(404, {}, {"error": {"message": "nope"}})]}))
    with pytest.raises(ApiError) as info:
        await sched.submit(t("A", op="x"))
    assert info.value.status == 404
