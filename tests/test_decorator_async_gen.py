"""as_decorator on async generator functions."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from pyrate_limiter import BucketAsyncWrapper, InMemoryBucket, Limiter, Rate


@pytest.mark.asyncio
async def test_as_decorator_async_generator_does_not_block_the_event_loop():
    limiter = Limiter(InMemoryBucket([Rate(1, 500)]))
    ticks = 0

    @limiter.as_decorator()
    async def stream():
        yield 1
        yield 2

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    assert [item async for item in stream()] == [1, 2]
    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    # Waits about 500 ms for its permit; the ticker has to keep running.
    assert [item async for item in stream()] == [1, 2]
    task.cancel()
    limiter.close()

    assert ticks >= 5


@pytest.mark.asyncio
async def test_as_decorator_async_generator_with_async_bucket():
    limiter = Limiter(BucketAsyncWrapper(InMemoryBucket([Rate(3, 60_000)])))

    @limiter.as_decorator()
    async def stream():
        yield 1
        yield 2

    assert [item async for item in stream()] == [1, 2]
    # One permit per call, not per item.
    assert await limiter.buckets()[0].count() == 1
    limiter.close()


@pytest.mark.asyncio
async def test_as_decorator_async_generator_unacquirable_weight_raises():
    limiter = Limiter(Rate(1, 1000))

    @limiter.as_decorator(weight=2)
    async def stream():
        yield 1

    with pytest.raises(RuntimeError, match="can never admit weight=2"):
        await anext(stream())
    limiter.close()


@pytest.mark.asyncio
async def test_as_decorator_async_generator_passes_through_send_throw_and_close():
    limiter = Limiter(Rate(10, 1000))
    seen = []

    @limiter.as_decorator()
    async def stream():
        try:
            seen.append((yield 1))
            yield 2
        except ValueError as exc:
            seen.append(exc)
        finally:
            seen.append("closed")

    gen = stream()
    assert await anext(gen) == 1
    assert await gen.asend("sent") == 2
    await gen.aclose()
    assert seen == ["sent", "closed"]

    seen.clear()
    error = ValueError("body failed")
    async with asynccontextmanager(stream)() as value:
        assert value == 1
        raise error
    assert seen == [error, "closed"]
    limiter.close()
