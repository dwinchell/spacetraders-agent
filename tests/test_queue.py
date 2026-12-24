import pytest

from spacetraders_agent.sched.queue import TaskQueue
from spacetraders_agent.sched.task import Priority, Task


def task(ship, op="x", priority=Priority.REVENUE, not_before=0.0, expires=None):
    return Task(ship=ship, op=op, method="POST", path="/", priority=priority, not_before=not_before, expires=expires)


def test_delayed_task_is_not_ready_early():
    q = TaskQueue()
    t = task("A", not_before=10.0)
    q.push(t, now=0.0)
    assert q.peek(5.0) is None
    assert q.next_wake(5.0) == 10.0
    assert q.pop(10.0) is t


def test_priority_then_fifo():
    q = TaskQueue(aging_seconds=0)
    a = task("A", priority=Priority.REVENUE)
    b = task("B", priority=Priority.SCOUTING)
    c = task("C", priority=Priority.CONTRACTS)
    d = task("D", priority=Priority.REVENUE)
    for t in (a, b, c, d):
        q.push(t, now=0.0)
    assert [q.pop(0.0).ship for _ in range(4)] == ["C", "A", "D", "B"]


def test_aging_lets_low_priority_through():
    q = TaskQueue(aging_seconds=10)
    scout = task("S", priority=Priority.SCOUTING)
    q.push(scout, now=0.0)
    miner = task("M", priority=Priority.REVENUE)
    q.push(miner, now=15.0)  # scout has waited 15 s: one class better = REVENUE, and earlier
    assert q.pop(15.0) is scout


def test_one_outstanding_task_per_ship():
    q = TaskQueue()
    q.push(task("A"), now=0.0)
    with pytest.raises(ValueError):
        q.push(task("A"), now=0.0)
    # Ship-less tasks are not limited.
    q.push(task(None), now=0.0)
    q.push(task(None), now=0.0)


def test_cancel_frees_the_ship_slot():
    q = TaskQueue()
    first = task("A", not_before=50.0)
    q.push(first, now=0.0)
    q.cancel_ship("A")
    assert first.cancelled
    q.push(task("A"), now=0.0)
    assert q.next_wake(0.0) == 0.0


def test_expired_tasks_are_removed():
    q = TaskQueue()
    late = task("A", expires=5.0)
    waiting = task("B", not_before=20.0, expires=10.0)
    q.push(late, now=0.0)
    q.push(waiting, now=0.0)
    assert q.take_expired(11.0) == [late, waiting]
    assert q.next_wake(11.0) is None
    assert len(q) == 0
