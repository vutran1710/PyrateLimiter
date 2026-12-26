"""Implement this class to create
a workable bucket for Limiter to use
"""

import asyncio
import logging
from abc import ABC, abstractmethod
from collections import defaultdict
from inspect import isawaitable, iscoroutine
from threading import Event, Lock, Thread, current_thread
from typing import Any, Awaitable, Dict, List, Optional, Tuple, Type, Union

from ..clocks import AbstractClock, MonotonicClock
from ..utils import enforce_rate_list
from .algorithm import ADMITTED, Decision, LogAlgorithm, SlidingWindowLog
from .rate import Rate, RateItem

logger = logging.getLogger("pyrate_limiter")


class AbstractBucket(ABC):
    """Base bucket interface
    Assumption: len(rates) always > 0
    TODO: allow empty rates
    """

    _rates: List[Rate]
    failing_rate: Optional[Rate] = None
    _clock: AbstractClock = MonotonicClock()
    # Default policy; every built-in bucket takes an ``algorithm=`` argument.
    _algorithm: LogAlgorithm = SlidingWindowLog()
    # (weight, absolute timestamp at which that weight fits), from the last
    # put(). Absolute rather than a delay so it survives a later waiting() call.
    _last_wait: Optional[Tuple[int, int]] = None
    # Whether this bucket's operations return awaitables. ``None`` means
    # "unknown" - the Leaker then probes once by calling ``leak(0)`` and
    # checking for a coroutine. Built-in sync/async buckets declare this so no
    # side-effecting probe is needed; ``RedisBucket`` leaves it ``None`` because
    # it may wrap either a sync or an async client (issue #305).
    is_async: Optional[bool] = None

    @property
    def rates(self) -> List[Rate]:
        return self._rates

    @rates.setter
    def rates(self, value: List[Rate]) -> None:
        """Sort, validate, and store the rate list.

        Both sorting and validation are enforced here, at the abstract level,
        so every bucket (built-in or custom) shares the same contract:

        - Rates are sorted by ascending interval. Several backends assume
          ``rates[-1]`` is the largest interval when leaking (e.g. Redis,
          SQLite, Postgres), but historically only some buckets sorted -
          centralizing it fixes that latent leak bug.
        - The sorted list is then validated, rejecting ill-formed rate lists
          at construction instead of silently misbehaving (issue #239).
        """
        ordered = sorted(value, key=lambda r: r.interval)
        enforce_rate_list(ordered)
        self._rates = ordered

    def now(self):
        """Retrieve current timestamp from the clock backend."""
        return self._clock.now()

    def _record(self, item: RateItem, decision: Decision) -> bool:
        """Store a put()'s verdict; return whether it was admitted.

        Every put() path must funnel through here - including trivial admits -
        so a previous denial can never stay visible.
        """
        failing_rate = self.failing_rate = decision.failing_rate
        retry_after_ms = decision.retry_after_ms

        if retry_after_ms is None:
            self._last_wait = None
        else:
            self._last_wait = (item.weight, item.timestamp + retry_after_ms)

        # Same as decision.allowed, without the property call.
        return failing_rate is None

    def _recorded_wait(self, item: RateItem) -> Optional[int]:
        """Last put()'s retry-after, if it was for this same weight."""
        recorded = self._last_wait

        if recorded is None or recorded[0] != item.weight:
            return None

        return max(0, recorded[1] - item.timestamp)

    @abstractmethod
    def put(self, item: RateItem) -> Union[bool, Awaitable[bool]]:
        """Put an item (typically the current time) in the bucket
        return true if successful, otherwise false
        """

    def put_decision(self, item: RateItem) -> Union[Decision, Awaitable[Decision]]:
        """``put()``, returning the full ``Decision`` rather than a bare bool.

        Buckets need not override it; the default reads back what ``put()``
        recorded. ``retry_after_ms`` is ``None`` for buckets that record none.
        """
        result = self.put(item)

        # Sync buckets return a bool: the isinstance check skips the awaitable probe.
        if not isinstance(result, bool) and isawaitable(result):

            async def _await_decision() -> Decision:
                await result
                return self._decision(item)

            return _await_decision()

        return self._decision(item)

    def _decision(self, item: RateItem) -> Decision:
        if item.weight == 0 or self.failing_rate is None:
            return ADMITTED

        return Decision(failing_rate=self.failing_rate, retry_after_ms=self._recorded_wait(item))

    @abstractmethod
    def leak(
        self,
        current_timestamp: Optional[int] = None,
    ) -> Union[int, Awaitable[int]]:
        """leaking bucket - removing items that are outdated"""

    @abstractmethod
    def flush(self) -> Union[None, Awaitable[None]]:
        """Flush the whole bucket
        - Must remove `failing-rate` after flushing
        """

    @abstractmethod
    def count(self) -> Union[int, Awaitable[int]]:
        """Count number of items in the bucket"""

    @abstractmethod
    def peek(self, index: int) -> Union[Optional[RateItem], Awaitable[Optional[RateItem]]]:
        """Peek at the rate-item at a specific index in latest-to-earliest order
        NOTE: The reason we cannot peek from the start of the queue(earliest-to-latest) is
        we can't really tell how many outdated items are still in the queue
        """

    def waiting(self, item: RateItem) -> Union[int, Awaitable[int]]:
        """Calculate time until bucket become availabe to consume an item again"""
        # Read once: a put() outside the limiter's lock, such as a client
        # filling the bucket after a 429, can reset the attribute mid-call.
        failing_rate = self.failing_rate

        if failing_rate is None:
            return 0

        assert item.weight > 0, "Item's weight must > 0"

        if item.weight > self._algorithm.max_weight(failing_rate):
            return -1

        recorded = self._recorded_wait(item)

        if recorded is not None:
            return recorded

        # Fallback for buckets written against the pre-4.5 contract, which
        # record nothing: derive the wait with an extra lookup.
        offset = self._algorithm.blocking_offset(failing_rate, item.weight)

        if offset is None:
            # Policy's wait does not depend on a stored entry (e.g. FixedWindow).
            return self._algorithm.retry_after(failing_rate, item.timestamp, None)

        bound_item = self.peek(offset)

        if isawaitable(bound_item):
            # Closures only for async backends; the sync path computes inline.
            async def _calc_waiting_async() -> int:
                nonlocal bound_item

                while isawaitable(bound_item):
                    bound_item = await bound_item

                assert bound_item is None or isinstance(bound_item, RateItem)
                blocking = None if bound_item is None else bound_item.timestamp
                return self._algorithm.retry_after(failing_rate, item.timestamp, blocking)

            return _calc_waiting_async()

        assert bound_item is None or isinstance(bound_item, RateItem)
        blocking = None if bound_item is None else bound_item.timestamp
        return self._algorithm.retry_after(failing_rate, item.timestamp, blocking)

    def limiter_lock(self) -> Optional[object]:  # type: ignore
        """An additional lock to be used by Limiter in-front of the thread lock.
        Intended for multiprocessing environments where a thread lock is insufficient.
        """
        return None

    def close(self) -> None:  # noqa: B027
        """Release any resources held by the bucket.

        Subclasses may override this method to perform any necessary cleanup
        (e.g., closing files, network connections, or releasing locks) when the
        bucket is no longer needed.
        """
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class Leaker:
    """Responsible for scheduling buckets' leaking at the background either
    through a daemon thread (for sync buckets) or a task using asyncio.Task.

    The sync worker is an *encapsulated* daemon thread rather than ``self``
    (this class used to subclass ``Thread``). A ``Thread`` can only be started
    once, so when the worker exits after every sync bucket has been disposed,
    re-registering a bucket and calling ``start()`` again would raise
    ``RuntimeError: threads can only be started once`` (issue #301). Holding the
    thread as an attribute lets ``start()`` spin up a fresh one on demand.
    """

    name = "PyrateLimiter's Leaker"
    sync_buckets: Dict[int, AbstractBucket]
    async_buckets: Dict[int, AbstractBucket]
    leak_interval: int = 10_000
    aio_leak_task: Optional[asyncio.Task] = None
    _stop_event: Any
    _thread: Optional[Thread] = None

    def __init__(self, leak_interval: int):
        self.sync_buckets = defaultdict()
        self.async_buckets = defaultdict()
        self.leak_interval = leak_interval
        self._stop_event = Event()
        self._thread = None
        self._lifecycle_lock = Lock()
        self._closing = 0
        self._sync_task: Optional[asyncio.Task] = None
        self.aio_leak_task = None

    def register(self, bucket: AbstractBucket):
        """Register a new bucket, routing it to the sync or async leak loop.

        Prefers the bucket's declared ``is_async``; only falls back to the
        side-effecting ``leak(0)`` probe when that is ``None`` (issue #305).
        """
        assert self.sync_buckets is not None
        assert self.async_buckets is not None

        bucket_id = id(bucket)
        is_async = bucket.is_async

        if is_async is None:
            try_leak = bucket.leak(0)
            if iscoroutine(try_leak):
                try_leak.close()
                is_async = True
            else:
                is_async = False

        if is_async:
            self.async_buckets[bucket_id] = bucket
        else:
            self.sync_buckets[bucket_id] = bucket

    def deregister(self, bucket_id: int) -> bool:
        """Deregister a bucket"""
        if self.sync_buckets and bucket_id in self.sync_buckets:
            del self.sync_buckets[bucket_id]
            return True

        if self.async_buckets and bucket_id in self.async_buckets:
            del self.async_buckets[bucket_id]

            if not self.async_buckets and self.aio_leak_task:
                self._cancel_task(self.aio_leak_task)
                self.aio_leak_task = None

            return True

        return False

    async def _leak(self, buckets: Dict[int, AbstractBucket]) -> None:
        while not self._stop_event.is_set() and buckets:
            try:
                for _, bucket in tuple(buckets.items()):
                    if self._stop_event.is_set():
                        return
                    try:
                        now = bucket.now()

                        while isawaitable(now):
                            now = await now

                        if self._stop_event.is_set():
                            return
                        assert isinstance(now, int)
                        leak = bucket.leak(now)

                        while isawaitable(leak):
                            leak = await leak

                        assert isinstance(leak, int)
                    except RuntimeError:
                        raise
                    except Exception as e:
                        # A transient backend error (a dropped connection, a locked database)
                        # must not end the loop: nothing would leak any of its buckets again.
                        logger.warning("Leak error for bucket %s: %s: %s", id(bucket), type(e).__name__, e)

                await asyncio.sleep(self.leak_interval / 1000)
            except RuntimeError as e:
                logger.debug("Leak task stopped due to event loop shutdown. %s", e)
                return

    def leak_async(self):
        with self._lifecycle_lock:
            if self.async_buckets and not self.aio_leak_task and not self._closing:
                self._stop_event.clear()
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError as e:
                    raise RuntimeError(
                        "Cannot schedule background leaking for an async bucket without a running event loop. "
                        "Create the Limiter while the event loop is running."
                    ) from e

                self.aio_leak_task = loop.create_task(self._leak(self.async_buckets))

    def is_alive(self) -> bool:
        """Whether the sync-leak worker thread is currently running."""
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        """Worker-thread target; not meant to be called directly."""
        asyncio.run(self._run_sync())

    async def _run_sync(self) -> None:
        with self._lifecycle_lock:
            if self._stop_event.is_set():
                return
            self._sync_task = asyncio.current_task()

        try:
            await self._leak(self.sync_buckets)
        except asyncio.CancelledError:
            if not self._stop_event.is_set():
                raise
        finally:
            with self._lifecycle_lock:
                self._sync_task = None

    @staticmethod
    def _cancel_task(task: Optional[asyncio.Task]) -> None:
        if task is None or task.done():
            return
        loop = task.get_loop()
        if not loop.is_closed():
            try:
                caller_loop = asyncio.get_running_loop()
            except RuntimeError:
                caller_loop = None
            if caller_loop is loop and asyncio.current_task() is not task:
                # Cancel before a pending task can start on the next loop turn.
                task.cancel()
                return
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                # The loop may have closed between the check and the request.
                pass

    def start(self) -> None:
        """Start (or restart) the daemon thread that leaks sync buckets.

        The worker exits once every sync bucket is disposed; a finished
        ``Thread`` cannot be restarted, so we create a fresh one here instead of
        re-starting the dead one (which would raise ``RuntimeError``).
        """
        with self._lifecycle_lock:
            if self.sync_buckets and not self.is_alive() and not self._closing:
                self._stop_event.clear()
                self._thread = Thread(target=self._run, name=self.name, daemon=True)
                self._thread.start()

    def close(self):
        """Stop leaking before a factory releases its synchronous buckets.

        An async worker is only asked to cancel: this synchronous API cannot
        wait for a task on the caller's event loop. A callback in the sync
        worker can also close its limiter, without joining its own thread.
        """
        with self._lifecycle_lock:
            self._closing += 1
            self._stop_event.set()
            worker, sync_task = self._thread, self._sync_task
            async_task, self.aio_leak_task = self.aio_leak_task, None

        try:
            self._cancel_task(sync_task)
            self._cancel_task(async_task)
            # Never hold the lifecycle lock while waiting: a running callback
            # may itself call close(), or the worker may be publishing its task.
            if worker is not None and worker is not current_thread():
                worker.join()
        finally:
            with self._lifecycle_lock:
                self.sync_buckets.clear()
                self.async_buckets.clear()
                self._closing -= 1


class BucketFactory(ABC):
    """Asbtract BucketFactory class.
    It is reserved for user to implement/override this class with
    his own bucket-routing/creating logic
    """

    _leaker: Optional[Leaker] = None
    _leak_interval: int = 10_000

    @property
    def leak_interval(self) -> int:
        """Retrieve leak-interval from inner Leaker task"""
        if not self._leaker:
            return self._leak_interval
        return self._leaker.leak_interval

    @leak_interval.setter
    def leak_interval(self, value: int):
        """Set leak-interval for inner Leaker task"""
        if self._leaker:
            self._leaker.leak_interval = value
        self._leak_interval = value

    @abstractmethod
    def wrap_item(
        self,
        name: str,
        weight: int = 1,
    ) -> Union[RateItem, Awaitable[RateItem]]:
        """Add the current timestamp to the receiving item using any clock backend
        - Turn it into a RateItem
        - Can return either a coroutine or a RateItem instance
        """

    @abstractmethod
    def get(self, item: RateItem) -> Union[AbstractBucket, Awaitable[AbstractBucket]]:
        """Get the corresponding bucket to this item"""

    def create(
        self,
        bucket_class: Type[AbstractBucket],
        *args,
        **kwargs,
    ) -> AbstractBucket:
        """Creating a bucket dynamically"""
        bucket = bucket_class(*args, **kwargs)
        self.schedule_leak(bucket)
        return bucket

    def schedule_leak(self, new_bucket: AbstractBucket) -> None:
        """Schedule all the buckets' leak, reset bucket's failing rate"""
        assert new_bucket.rates, "Bucket rates are not set"

        if not self._leaker:
            self._leaker = Leaker(self.leak_interval)

        leaker = self._leaker
        bucket_id = id(new_bucket)
        already_registered = bucket_id in leaker.sync_buckets or bucket_id in leaker.async_buckets
        leaker.register(new_bucket)
        leaker.start()
        try:
            leaker.leak_async()
        except RuntimeError:
            if not already_registered:
                leaker.deregister(bucket_id)
            raise

    def get_buckets(self) -> List[AbstractBucket]:
        """Iterator over all buckets in the factory"""
        if not self._leaker:
            return []

        buckets = []

        if self._leaker.sync_buckets:
            for _, bucket in self._leaker.sync_buckets.items():
                buckets.append(bucket)

        if self._leaker.async_buckets:
            for _, bucket in self._leaker.async_buckets.items():
                buckets.append(bucket)

        return buckets

    def dispose(self, bucket: Union[int, AbstractBucket]) -> bool:
        """Delete a bucket from the factory"""
        if isinstance(bucket, AbstractBucket):
            bucket = id(bucket)

        assert isinstance(bucket, int), "not valid bucket id"

        if not self._leaker:
            return False

        return self._leaker.deregister(bucket)

    def __del__(self):
        # Make sure all leakers are deregistered
        for bucket in self.get_buckets():
            try:
                self.dispose(bucket)
            except Exception as e:
                logger.debug("Exception %s (%s) deleting bucket %r", type(e).__name__, e, bucket)

    def owned_buckets(self) -> List[AbstractBucket]:
        """Buckets this factory is responsible for releasing on ``close()``.

        Deliberately distinct from ``get_buckets()``, which reports what the
        Leaker currently tracks. A bucket can be owned and in use while absent
        from that registry and it still needs closing. Subclasses that retain
        buckets of their own should extend this.
        """
        return self.get_buckets()

    def close(self) -> None:
        buckets = self.owned_buckets()

        try:
            if self._leaker is not None:
                self._leaker.close()
                self._leaker = None
        except Exception as e:
            logger.info("Exception %s (%s) deleting bucket %r", type(e).__name__, e, self._leaker)

        for bucket in buckets:
            try:
                logger.debug("Closing bucket %s", bucket)
                bucket.close()
            except Exception as e:
                logger.info("Exception %s (%s) deleting bucket %r", type(e).__name__, e, bucket)

    def __getstate__(self):
        """Get state for pickling"""
        state = self.__dict__.copy()
        state.pop("_leaker", None)
        return state

    def __setstate__(self, state):
        """Restore state after unpickling"""
        self.__dict__.update(state)
        self._leaker = None
