"""Regression test for #301: the limiter lock must NOT be held during the
sync blocking sleep, otherwise a long wait on one key serializes acquisitions
for every other key sharing the limiter.
"""
import asyncio
import threading
import time

import pytest

from pyrate_limiter import BucketFactory, InMemoryBucket, Limiter, Rate, RateItem
from pyrate_limiter.clocks import MonotonicClock


class _KeyedInMemoryFactory(BucketFactory):
    """Minimal per-key factory: one InMemoryBucket per name, all sharing the
    single limiter lock. No background leak (not needed for correctness)."""

    def __init__(self, rates):
        self._rates = rates
        self._buckets: dict = {}
        self._clock = MonotonicClock()

    def wrap_item(self, name, weight=1):
        return RateItem(name, self._clock.now(), weight=weight)

    def get(self, item):
        if item.name not in self._buckets:
            self._buckets[item.name] = InMemoryBucket(list(self._rates))
        return self._buckets[item.name]


def test_blocking_wait_on_one_key_does_not_serialize_other_keys():
    """While key 'A' is blocked waiting for its window, an acquire on the
    unrelated key 'B' (with free capacity) must return promptly - i.e. the
    limiter lock is released during A's sleep."""
    limiter = Limiter(_KeyedInMemoryFactory([Rate(1, 400)]), buffer_ms=10)

    assert limiter.try_acquire("A") is True  # consume A's only slot

    started = threading.Event()

    def block_on_a():
        started.set()
        assert limiter.try_acquire("A") is True  # full -> blocks ~400ms then ok

    t = threading.Thread(target=block_on_a)
    t.start()
    started.wait()
    time.sleep(0.05)  # let A's waiter reach its (unlocked) sleep

    t0 = time.perf_counter()
    assert limiter.try_acquire("B") is True  # B has free capacity
    dt = time.perf_counter() - t0

    # Lock released during A's sleep -> B is immediate. Before #301's fix B
    # would block on the limiter lock until A's ~400ms wait elapsed.
    assert dt < 0.15, f"B acquire took {dt:.3f}s - serialized behind A's wait?"

    t.join(timeout=2)
    assert not t.is_alive()


async def _acquire_while_a_sleeps(limiter, name, **kwargs):
    """Start an async waiter on full key 'A', then time another acquire."""
    assert await limiter.try_acquire_async("A") is True
    waiter = asyncio.create_task(limiter.try_acquire_async("A"))
    await asyncio.sleep(0.05)  # let the waiter reach its sleep
    t0 = time.perf_counter()
    result = await limiter.try_acquire_async(name, **kwargs)
    elapsed = time.perf_counter() - t0
    assert await waiter is True
    limiter.close()
    return result, elapsed


async def test_async_wait_on_one_key_does_not_serialize_other_keys():
    """#339: the asyncio lock must not be held while an async waiter sleeps."""
    limiter = Limiter(_KeyedInMemoryFactory([Rate(1, 400)]), buffer_ms=10)
    result, elapsed = await _acquire_while_a_sleeps(limiter, "B")
    assert result is True
    assert elapsed < 0.15, f"B acquire took {elapsed:.3f}s behind A's sleep"


async def test_async_non_blocking_returns_immediately_while_another_call_sleeps():
    limiter = Limiter(Rate(1, 400), buffer_ms=10)
    result, elapsed = await _acquire_while_a_sleeps(limiter, "A", blocking=False)
    assert result is False
    assert elapsed < 0.15, f"non-blocking acquire took {elapsed:.3f}s"


async def test_async_zero_timeout_does_not_wait_for_a_sleeping_call():
    limiter = Limiter(_KeyedInMemoryFactory([Rate(1, 400)]), buffer_ms=10)
    result, elapsed = await _acquire_while_a_sleeps(limiter, "B", timeout=0)
    assert result is True
    assert elapsed < 0.15


async def test_async_waiters_on_same_key_still_respect_the_rate():
    """Waiters that sleep independently must still be admitted one per window."""
    limiter = Limiter(Rate(1, 100), buffer_ms=5)
    stamps = []

    async def go():
        assert await limiter.try_acquire_async("A") is True
        stamps.append(time.perf_counter())

    await asyncio.gather(*(go() for _ in range(4)))
    limiter.close()
    ordered = sorted(stamps)
    gaps = [ordered[i + 1] - ordered[i] for i in range(len(ordered) - 1)]
    assert all(g >= 0.09 for g in gaps), gaps


async def test_cancelled_async_waiter_releases_the_lock():
    limiter = Limiter(Rate(1, 400), buffer_ms=10)
    assert await limiter.try_acquire_async("A") is True
    waiter = asyncio.create_task(limiter.try_acquire_async("A"))
    await asyncio.sleep(0.05)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert await asyncio.wait_for(limiter.try_acquire_async("A", blocking=False), 1) is False
    assert not limiter._get_async_lock().locked()
    limiter.close()
