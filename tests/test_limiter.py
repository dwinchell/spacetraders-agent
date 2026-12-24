import pytest

from spacetraders_agent.sched.limiter import RateLimiter, TokenBucket


def test_bucket_starts_full_and_refills():
    b = TokenBucket(rate=2.0, capacity=2.0, now=0.0)
    assert b.try_take(0.0)
    assert b.try_take(0.0)
    assert not b.try_take(0.0)
    assert b.wait_time(0.0) == pytest.approx(0.5)
    assert b.try_take(0.5)


def test_bucket_does_not_overfill():
    b = TokenBucket(rate=2.0, capacity=2.0, now=0.0)
    b.drain(0.0)
    assert b.wait_time(100.0) == 0.0
    assert b.try_take(100.0)
    assert b.try_take(100.0)
    assert not b.try_take(100.0)


def test_steady_rate_is_two_per_second():
    lim = RateLimiter(0.0, burst_size=0)
    sent = 0
    t = 0.0
    while t < 10.0:
        wait = lim.acquire(t)
        if wait == 0.0:
            sent += 1
        else:
            t += wait
    # 2 initial tokens plus 2/s for 10 s
    assert 20 <= sent <= 22


def test_burst_only_when_allowed():
    lim = RateLimiter(0.0)
    assert lim.acquire(0.0) == 0.0
    assert lim.acquire(0.0) == 0.0
    assert lim.acquire(0.0) > 0.0  # steady empty, burst not allowed
    for _ in range(30):
        assert lim.acquire(0.0, allow_burst=True) == 0.0
    assert lim.acquire(0.0, allow_burst=True) > 0.0
    assert lim.burst_used == 30


def test_penalize_blocks_everything():
    lim = RateLimiter(0.0)
    lim.penalize(0.0, 3.0)
    assert lim.acquire(1.0, allow_burst=True) == pytest.approx(2.0)
    assert lim.acquire(3.0) == 0.0
