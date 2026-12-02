"""
Testing buckets of all implementations
"""
import asyncio
from inspect import isawaitable
from time import time

import pytest

from .conftest import logger
from pyrate_limiter import AbstractClock
from pyrate_limiter import BucketAsyncWrapper
from pyrate_limiter import Rate
from pyrate_limiter import RateItem
from pyrate_limiter import MonotonicClock


async def get_now(clock: AbstractClock) -> int:
    """Util function to get time now"""
    now = clock.now()

    if isawaitable(now):
        now = await now

    assert isinstance(now, int)
    return now


@pytest.mark.asyncio
async def test_bucket_01(create_bucket):
    rates = [Rate(20, 1000)]
    bucket = BucketAsyncWrapper(await create_bucket(rates))
    assert bucket is not None

    peek = await bucket.peek(0)
    assert peek is None

    await bucket.put(RateItem("my-item", bucket.now()))
    assert await bucket.count() == 1

    await bucket.put(RateItem("my-item", bucket.now(), weight=10))
    assert await bucket.count() == 11

    assert await bucket.put(RateItem("my-item", bucket.now(), weight=20)) is False
    assert bucket.failing_rate == rates[0]

    assert await bucket.put(RateItem("my-item", bucket.now(), weight=9)) is True
    assert await bucket.count() == 20

    assert await bucket.put(RateItem("my-item", bucket.now())) is False

    await asyncio.sleep(2)
    assert await bucket.put(RateItem("my-item", bucket.now())) is True

    await asyncio.sleep(2)
    assert await bucket.put(RateItem("my-item", bucket.now(), weight=30)) is False


@pytest.mark.asyncio
async def test_bucket_02(create_bucket):
    rates = [Rate(30, 1000), Rate(50, 2000)]
    bucket = BucketAsyncWrapper(await create_bucket(rates))
    start = time()

    while await bucket.count() < 150:
        await bucket.put(RateItem("item", bucket.now()))

        if await bucket.count() == 31:
            cost = time() - start
            logger.info(">30 items: %s", cost)
            assert cost > 0.99

        if await bucket.count() == 51:
            cost = time() - start
            logger.info(">50 items: %s", cost)
            assert cost > 2

        if await bucket.count() == 81:
            cost = time() - start
            logger.info(">80 items: %s", cost)
            assert cost > 3

        if await bucket.count() == 101:
            cost = time() - start
            logger.info(">100 items: %s", cost)
            assert cost > 4


@pytest.mark.asyncio
async def test_bucket_03(create_bucket):
    rates = [Rate(30, 1000), Rate(50, 2000)]
    bucket = BucketAsyncWrapper(await create_bucket(rates))

    peek = await bucket.peek(0)
    await bucket.flush()
    assert peek is None

    await bucket.put(RateItem("item1", bucket.now()))
    peek = await bucket.peek(0)
    assert isinstance(peek, RateItem)
    assert "item1" in peek.name

    await bucket.put(RateItem("item2", bucket.now()))
    peek = await bucket.peek(0)
    assert isinstance(peek, RateItem)
    assert "item2" in peek.name

    peek = await bucket.peek(1)
    assert isinstance(peek, RateItem)
    assert "item1" in peek.name

    await bucket.put(RateItem("item3", bucket.now()))
    peek = await bucket.peek(0)
    assert isinstance(peek, RateItem)
    assert "item3" in peek.name

    peek = await bucket.peek(1)
    assert isinstance(peek, RateItem)
    assert "item2" in peek.name

    peek = await bucket.peek(2)
    assert isinstance(peek, RateItem)
    assert "item1" in peek.name

    peek = await bucket.peek(3)
    assert peek is None


@pytest.mark.asyncio
async def test_bucket_waiting(create_bucket):
    rates = [Rate(3, 500)]
    bucket = await create_bucket(rates)

    logger.info("Testing `bucket.waiting` with Bucket: %s", bucket)

    bucket = BucketAsyncWrapper(bucket)

    async def create_item(weight: int = 1) -> RateItem:
        now = bucket.now()

        if isawaitable(now):
            now = await now

        assert isinstance(now, int)
        return RateItem("item", now, weight)

    start = bucket.now()
    assert start > 0

    assert await bucket.waiting(await create_item()) == 0

    for _ in range(3):
        assert await bucket.put(await create_item()) is True
        # NOTE: sleep 100ms between each item
        await asyncio.sleep(0.1)

    end = bucket.now()
    assert end > 0

    elapsed = end - start
    assert elapsed > 0

    logger.info("Elapsed: %s", elapsed)
    assert await bucket.put(await create_item()) is False

    availability = await bucket.waiting(await create_item())  # type: ignore
    assert isinstance(availability, int)
    logger.info("1 space available in: %s", availability)

    await asyncio.sleep(availability / 1000 - 0.02)
    assert await bucket.put(await create_item()) is False
    await asyncio.sleep(0.06)
    assert await bucket.put(await create_item()) is True

    assert await bucket.put(await create_item(2)) is False
    availability = await bucket.waiting(await create_item(2))  # type: ignore
    assert isinstance(availability, int)
    logger.info("2 space available in: %s", availability)

    await asyncio.sleep(availability / 1000 - 0.02)
    assert await bucket.put(await create_item(2)) is False
    await asyncio.sleep(0.06)
    assert await bucket.put(await create_item(2)) is True

    assert await bucket.put(await create_item(3)) is False
    availability = await bucket.waiting(await create_item(3))  # type: ignore
    assert isinstance(availability, int)
    logger.info("3 space available in: %s", availability)

    await asyncio.sleep(availability / 1000 - 0.02)
    assert await bucket.put(await create_item(3)) is False
    await asyncio.sleep(0.06)
    assert await bucket.put(await create_item(3)) is True


@pytest.mark.asyncio
async def test_bucket_records_retry_after(create_bucket):
    """put() records the wait, and it agrees with deriving it from storage."""
    rates = [Rate(3, 1000)]
    bucket = BucketAsyncWrapper(await create_bucket(rates))

    async def derived_wait(item: RateItem) -> int:
        rate = bucket.failing_rate
        assert rate is not None
        bound = await bucket.peek(rate.limit - item.weight)

        if bound is None:
            return 0

        return bound.timestamp - (item.timestamp - rate.interval) + 1

    now = await get_now(bucket)

    for offset in (0, 10, 20):
        assert await bucket.put(RateItem("item", now + offset)) is True

    blocked = RateItem("item", now + 30)
    assert await bucket.put(blocked) is False

    decision = await bucket.put_decision(RateItem("item", now + 30))
    assert decision.failing_rate == rates[0]
    assert decision.retry_after_ms is not None
    assert decision.retry_after_ms > 0

    assert await bucket.waiting(blocked) == await derived_wait(blocked)

    # A successful put clears the standing denial on every backend.
    await asyncio.sleep(1.1)
    admitted = RateItem("item", await get_now(bucket))
    assert await bucket.put(admitted) is True
    assert bucket.failing_rate is None
    assert (await bucket.put_decision(RateItem("item", await get_now(bucket)))).allowed is True


@pytest.mark.asyncio
async def test_bucket_leak(create_bucket):
    rates = [Rate(100, 3000)]
    bucket = BucketAsyncWrapper(await create_bucket(rates))

    while await bucket.count() < 200:
        await bucket.put(RateItem("item", bucket.now()))

    await bucket.leak(bucket.now())
    assert await bucket.count() == 100
    assert await bucket.leak(bucket.now()) == 0
    assert await bucket.count() == 100

    await asyncio.sleep(3.01)
    assert await bucket.leak(bucket.now()) == 100
    assert await bucket.leak(bucket.now()) == 0
    assert await bucket.count() == 0


@pytest.mark.asyncio
async def test_bucket_flush(create_bucket):
    """Testing bucket's flush, only need 1 single clock type"""
    rates = [Rate(50, 1000)]
    bucket = BucketAsyncWrapper(await create_bucket(rates))
    assert isinstance(bucket.rates[0], Rate)

    while await bucket.put(RateItem("item", bucket.now())):
        pass

    assert await bucket.count() == 50
    assert bucket.failing_rate is not None
    await bucket.flush()
    assert await bucket.count() == 0
    assert bucket.failing_rate is None


@pytest.mark.asyncio
async def test_bucket_performance(create_bucket):
    """Bucket's performance test
    Putting a very large number of item into bucket
    Only need to test with a single clock type
    """
    rates = [Rate(30000, 50000)]
    bucket = BucketAsyncWrapper(await create_bucket(rates))
    before = time()

    for _ in range(10_000):
        item = RateItem("item", bucket.now())
        assert await bucket.put(item) is True

    after = time()
    elapsed = after - before
    assert await bucket.count() == 10_000
    logger.info("Bucket: %s \nPerformance test: insert 10k items %s(secs)", bucket.bucket, elapsed)


@pytest.mark.asyncio
async def test_bucket_counts_newer_items(create_bucket):
    """An item that arrives after a newer one, e.g. from another process,
    still counts that newer item against the window"""
    bucket = BucketAsyncWrapper(await create_bucket([Rate(1, 1000)]))
    now = bucket.now()

    assert await bucket.put(RateItem("item", now + 1)) is True
    assert await bucket.put(RateItem("item", now)) is False
    assert await bucket.count() == 1


@pytest.mark.asyncio
async def test_bucket_orders_late_items(create_bucket):
    """An item that arrives after a newer one is counted in timestamp order,
    so a later window still sees both"""
    bucket = BucketAsyncWrapper(await create_bucket([Rate(2, 100)]))
    now = bucket.now()

    results = [await bucket.put(RateItem("item", now + offset)) for offset in (100, 0, 101, 102)]
    assert results == [True, True, True, False]
    assert await bucket.count() == 3


@pytest.mark.asyncio
async def test_bucket_orders_late_weighted_items(create_bucket):
    """A late item with weight > 1 is counted in timestamp order too"""
    bucket = BucketAsyncWrapper(await create_bucket([Rate(3, 100)]))
    now = bucket.now()

    puts = [(100, 1), (0, 2), (101, 1), (102, 1), (103, 1)]
    results = [await bucket.put(RateItem("item", now + offset, weight=weight)) for offset, weight in puts]
    assert results == [True, True, True, True, False]
    assert await bucket.count() == 5
