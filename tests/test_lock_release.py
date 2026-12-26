"""Regression tests for #301 and #339: the limiter locks must NOT be held during
blocking sleeps, otherwise a long wait on one key serializes acquisitions for
every other key and stalls non-blocking calls sharing the limiter.
"""

import asyncio
import threading
import time

import pytest

from pyrate_limiter import BucketAsyncWrapper, BucketFactory, InMemoryBucket, Limiter, Rate, RateItem
from pyrate_limiter.clocks import MonotonicClock


class _KeyedInMemoryFactory(BucketFactory):
    """Minimal per-key factory: one InMemoryBucket per name, all sharing the
    single limiter lock. No background leak (not needed for correctness)."""

    def __init__(self, rates, *, wrap_async: bool = False):
        self._rates = rates
        self._wrap_async = wrap_async
        self._buckets: dict = {}
        self._clock = MonotonicClock()

    def wrap_item(self, name, weight=1):
        return RateItem(name, self._clock.now(), weight=weight)

    def get(self, item):
        if item.name not in self._buckets:
            bucket = InMemoryBucket(list(self._rates))
            self._buckets[item.name] = BucketAsyncWrapper(bucket) if self._wrap_async else bucket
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


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap_async", [False, True])
@pytest.mark.parametrize("kwargs", [{}, {"timeout": 0.2}, {"blocking": False}])
async def test_async_blocking_wait_on_one_key_does_not_serialize_other_keys(wrap_async, kwargs):
    """Issue #339: try_acquire_async must release its asyncio.Lock while sleeping
    so unrelated keys acquire immediately instead of waiting or timing out."""
    limiter = Limiter(_KeyedInMemoryFactory([Rate(1, 400)], wrap_async=wrap_async), buffer_ms=10)
    try:
        assert await limiter.try_acquire_async("A") is True
        waiter = asyncio.create_task(limiter.try_acquire_async("A"))
        await asyncio.sleep(0.05)

        t0 = time.perf_counter()
        assert await limiter.try_acquire_async("B", **kwargs) is True
        dt = time.perf_counter() - t0
        assert dt < 0.15, f"B acquire ({kwargs}) took {dt:.3f}s behind A's sleep"

        assert await waiter is True
    finally:
        limiter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"blocking": False}, {"timeout": 0}])
async def test_async_nonblocking_returns_immediately_while_waiter_sleeps(kwargs):
    """Issue #339: blocking=False and timeout=0 must return False right away
    even while another coroutine is sleeping on the same single-bucket limiter."""
    limiter = Limiter(Rate(1, 400), buffer_ms=10)
    try:
        assert await limiter.try_acquire_async("A") is True
        waiter = asyncio.create_task(limiter.try_acquire_async("A"))
        await asyncio.sleep(0.05)

        t0 = time.perf_counter()
        assert await limiter.try_acquire_async("A", **kwargs) is False
        dt = time.perf_counter() - t0
        assert dt < 0.15, f"non-waiting acquire ({kwargs}) took {dt:.3f}s behind sleeper"

        assert await waiter is True
    finally:
        limiter.close()


@pytest.mark.asyncio
async def test_async_waiter_timeout_and_cancellation_leave_lock_usable():
    """Timing out or cancelling a sleeping waiter must never leak or double-release
    the limiter's asyncio.Lock."""
    limiter = Limiter(Rate(1, 400), buffer_ms=10)
    try:
        assert await limiter.try_acquire_async("A") is True

        # Waiter whose timeout expires mid-sleep (timed_out=True path).
        short_waiter = asyncio.create_task(limiter.try_acquire_async("A", timeout=0.15))
        await asyncio.sleep(0.05)
        t0 = time.perf_counter()
        assert await limiter.try_acquire_async("A", blocking=False) is False
        assert (time.perf_counter() - t0) < 0.1
        assert await short_waiter is False

        # Waiter cancelled while sleeping without holding the lock.
        cancelled_waiter = asyncio.create_task(limiter.try_acquire_async("A"))
        await asyncio.sleep(0.05)
        cancelled_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_waiter

        # Lock remains unlocked and usable after both timeout and cancellation.
        assert not limiter._get_async_lock().locked()
        assert await limiter.try_acquire_async("A") is True
    finally:
        limiter.close()


@pytest.mark.asyncio
async def test_async_concurrent_waiters_same_key_respect_rate_limit():
    """Releasing the lock during sleeps must still enforce the rate limit across
    concurrent waiters competing for the same key."""
    bucket = InMemoryBucket([Rate(2, 150)])
    limiter = Limiter(bucket, buffer_ms=10)
    try:
        t0 = time.perf_counter()
        results = await asyncio.gather(*(limiter.try_acquire_async("A") for _ in range(5)))
        elapsed = time.perf_counter() - t0

        assert results == [True] * 5
        # 5 permits at 2/150ms needs at least 2 full windows (~300ms).
        assert elapsed >= 0.25, f"5 permits acquired in {elapsed:.3f}s (exceeded 2/150ms)"
    finally:
        limiter.close()
