import threading

import pytest

from pyrate_limiter import Duration, FixedWindow, PostgresBucket, Rate
from pyrate_limiter.abstracts import RateItem


@pytest.mark.postgres
class TestPostgresConcurrent:

    @pytest.fixture
    def pg_pool(self):
        pytest.importorskip("psycopg_pool")
        from psycopg_pool import ConnectionPool

        pool = ConnectionPool(
            "postgresql://postgres:postgres@localhost:5432",
            min_size=4,
            max_size=10,
            open=True,
        )
        yield pool
        pool.close()

    @pytest.fixture
    def clean_table(self, pg_pool):
        from pyrate_limiter import id_generator

        table = f"test_concurrent_{id_generator()}"
        yield table
        with pg_pool.connection() as conn:
            conn.execute(f"DROP TABLE IF EXISTS ratelimit___{table}")

    def test_table_name_requiring_quoting(self, pg_pool):
        """A table name that is not a bare SQL identifier (e.g. contains a
        hyphen or mixed case) must be handled via proper identifier quoting,
        not raw f-string interpolation (issue #233)."""
        from pyrate_limiter import id_generator

        raw = f"weird-Name {id_generator()}"
        bucket = PostgresBucket(pg_pool, raw, [Rate(5, Duration.SECOND)])
        try:
            assert bucket.count() == 0
            ts = bucket.now()
            assert bucket.put(RateItem("x", ts, weight=1)) is True
            assert bucket.count() == 1
            assert bucket.leak(ts + Duration.SECOND * 10) == 1
            bucket.flush()
            assert bucket.count() == 0
        finally:
            from psycopg import sql

            with pg_pool.connection() as conn:
                conn.execute(
                    sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(bucket._full_tbl))
                )

    def test_concurrent_put(self, pg_pool, clean_table):
        rate_limit = 5
        rates = [Rate(rate_limit, Duration.SECOND)]
        num_threads = 8
        attempts_per_thread = 10

        results = []
        results_lock = threading.Lock()

        def worker(thread_id: int):
            bucket = PostgresBucket(pg_pool, clean_table, rates)
            thread_results = []

            for _ in range(attempts_per_thread):
                timestamp = bucket.now()
                item = RateItem(f"thread_{thread_id}", timestamp, weight=1)
                success = bucket.put(item)
                thread_results.append((timestamp, success))

            with results_lock:
                results.extend(thread_results)

        threads = [
            threading.Thread(target=worker, args=(i,)) for i in range(num_threads)
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Verify db state
        full_table = f"ratelimit___{clean_table}"
        with pg_pool.connection() as conn:
            cur = conn.execute(f"SELECT COUNT(*) FROM {full_table}")  # noqa: S608
            total_in_db = cur.fetchone()[0]
            cur.close()

            # Check in sliding windows to make sure rate didn't exceed
            cur = conn.execute(
                f"SELECT EXTRACT(EPOCH FROM item_timestamp)::bigint as ts FROM {full_table}"  # noqa: S608
            )
            db_timestamps = [row[0] for row in cur.fetchall()]
            cur.close()

        for ts in db_timestamps:
            window_start = ts - 1  # 1 second window
            count_in_window = sum(1 for t in db_timestamps if t > window_start and t <= ts)
            assert count_in_window <= rate_limit, (
                f"Rate limit exceeded in DB: {count_in_window} items in 1-second window ending at {ts}"
            )

        # Verify anything worked
        total_success = sum(1 for _, success in results if success)
        assert total_success > 0, "No successful acquisitions"
        assert total_success == total_in_db, (
            f"Mismatch: {total_success} reported successes but {total_in_db} items in DB"
        )

        # Verify some rejections
        total_rejected = sum(1 for _, success in results if not success)
        assert total_rejected > 0, (
            "No rejections occurred - rate limiting may not be working"
        )

    def test_concurrent_put_multiple_rates(self, pg_pool, clean_table):
        rates = [
            Rate(3, 500),   # 3 per 500ms
            Rate(5, 1000),  # 5 per second
        ]
        num_threads = 4
        attempts_per_thread = 5

        results = []
        results_lock = threading.Lock()

        def worker(thread_id: int):
            bucket = PostgresBucket(pg_pool, clean_table, rates)
            thread_results = []

            for _ in range(attempts_per_thread):
                timestamp = bucket.now()
                item = RateItem(f"thread_{thread_id}", timestamp, weight=1)
                success = bucket.put(item)
                thread_results.append((timestamp, success))

            with results_lock:
                results.extend(thread_results)

        threads = [
            threading.Thread(target=worker, args=(i,)) for i in range(num_threads)
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        successful_timestamps = sorted([ts for ts, success in results if success])

        # Check sliding windows for both rates
        for ts in successful_timestamps:
            # 1-second sliding window
            count_1s = sum(1 for t in successful_timestamps if ts - 1000 <= t <= ts)
            assert count_1s <= 5, f"1-second rate exceeded: {count_1s} items in window ending at {ts}"

            # 500ms sliding window
            count_500ms = sum(1 for t in successful_timestamps if ts - 500 <= t <= ts)
            assert count_500ms <= 3, f"500ms rate exceeded: {count_500ms} items in window ending at {ts}"

    def test_concurrent_put_weighted(self, pg_pool, clean_table):
        rate_limit = 10
        rates = [Rate(rate_limit, Duration.SECOND)]
        num_threads = 4
        weight = 3

        results = []
        results_lock = threading.Lock()

        def worker(thread_id: int):
            bucket = PostgresBucket(pg_pool, clean_table, rates)
            thread_results = []

            for _ in range(5):
                timestamp = bucket.now()
                item = RateItem(f"thread_{thread_id}", timestamp, weight=weight)
                success = bucket.put(item)
                thread_results.append((timestamp, success, weight))

            with results_lock:
                results.extend(thread_results)

        threads = [
            threading.Thread(target=worker, args=(i,)) for i in range(num_threads)
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        successful_results = sorted([(ts, w) for ts, success, w in results if success])

        # Check sliding windows for weighted items
        for ts, _ in successful_results:
            weight_in_window = sum(w for t, w in successful_results if ts - 1000 <= t <= ts)
            assert weight_in_window <= rate_limit, (
                f"Rate limit exceeded: weight {weight_in_window} in 1-second window ending at {ts}"
            )


def test_advisory_lock_id_is_the_same_in_every_process():
    """Two interpreters with different hash seeds must lock the same key."""
    import os
    import subprocess
    import sys

    code = "from pyrate_limiter.buckets.postgres import advisory_lock_id; print(advisory_lock_id('ratelimit___t'))"
    keys = {
        subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2")
    }
    assert len(keys) == 1
    
    
@pytest.mark.postgres
def test_peek_timestamp_matches_put_outside_utc():
    """The column is a TIMESTAMP that ``TO_TIMESTAMP`` fills through the
    session time zone, so ``peek`` must read it back through the same zone.
    Read as UTC, it was off by the zone's offset, and the waits computed from
    it ran that many hours long."""
    psycopg_pool = pytest.importorskip("psycopg_pool")
    from pyrate_limiter import id_generator

    with psycopg_pool.ConnectionPool(
        "postgresql://postgres:postgres@localhost:5432",
        kwargs={"options": "-c TimeZone=Australia/Brisbane"},
        open=True,
    ) as pool:
        table = f"test_tz_{id_generator()}"
        bucket = PostgresBucket(pool, table, [Rate(5, Duration.SECOND)])
        try:
            item = RateItem("item", bucket.now())
            assert bucket.put(item)
            peeked = bucket.peek(0)
            assert peeked is not None
            assert abs(peeked.timestamp - item.timestamp) <= 1
        finally:
            with pool.connection() as conn:
                conn.execute(f"DROP TABLE IF EXISTS ratelimit___{table}")


@pytest.mark.postgres
def test_put_weight_above_smallint_range(postgres_pool):
    """A weight past 32767 (e.g. a token or byte budget) is admitted like it is
    on the other buckets, instead of failing the insert with a SMALLINT
    overflow."""
    from pyrate_limiter import id_generator

    table = f"test_weight_{id_generator()}"
    bucket = PostgresBucket(postgres_pool, table, [Rate(100_000, Duration.MINUTE)])
    try:
        assert bucket.put(RateItem("item", bucket.now(), weight=40_000))
        assert bucket.count() == 40_000
    finally:
        with postgres_pool.connection() as conn:
            conn.execute(f"DROP TABLE IF EXISTS ratelimit___{table}")


@pytest.mark.postgres
@pytest.mark.parametrize("make_algorithm", [FixedWindow, None], ids=["fixed_window", "sliding_window"])
def test_put_that_loses_the_table_lock_waits_zero(postgres_pool, make_algorithm):
    """A put that finds the table locked by another writer is denied for
    contention, not a full window. The wait it reports must not depend on the
    algorithm: under FixedWindow it used to be the rest of the window, so a
    blocking acquire on an empty bucket slept until the window reset."""
    from pyrate_limiter import id_generator

    table = f"test_lock_{id_generator()}"
    algorithm = make_algorithm() if make_algorithm else None
    bucket = PostgresBucket(postgres_pool, table, [Rate(100, Duration.HOUR)], algorithm=algorithm)
    try:
        with postgres_pool.connection() as holder:
            holder.execute(f"LOCK TABLE ratelimit___{table} IN EXCLUSIVE MODE")
            item = RateItem("item", bucket.now())
            assert bucket.put(item) is False

        assert bucket.count() == 0
        assert bucket.waiting(item) == 0
    finally:
        with postgres_pool.connection() as conn:
            conn.execute(f"DROP TABLE IF EXISTS ratelimit___{table}")
