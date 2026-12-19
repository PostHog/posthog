import json
from datetime import UTC, datetime
from typing import Optional

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import EventPropertyFilter, PropertyOperator

from posthog import redis

from products.web_analytics.backend.hogql_queries.session_restriction_preflight import (
    SessionCounts,
    cached_sessions_per_day,
    cached_web_sessions_per_day,
    counts_cache_key,
    hash_filters,
    lookup_session_counts,
    matching_certainly_over_cap,
    range_teaches_estimates,
    range_too_small_to_restrict,
    sessions_per_day_from_counts,
    store_sessions_per_day,
    store_web_sessions_per_day,
    web_sessions_per_day_from_counts,
)

NOVEMBER = (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC))
KEY = counts_cache_key(team_id=1, sessions_table="raw_sessions", periods=[NOVEMBER], filters_hash="abc")
COUNTS = SessionCounts(matching=5_000_000, in_range=77_000_000)


def _host_filter(value: str) -> EventPropertyFilter:
    return EventPropertyFilter(key="$host", value=value, operator=PropertyOperator.EXACT)


class _Counter:
    def __init__(self, result: Optional[SessionCounts]) -> None:
        self.result = result
        self.runs = 0

    def __call__(self) -> Optional[SessionCounts]:
        self.runs += 1
        return self.result


class _SlowClock:
    def __init__(self, seconds_per_reading: float) -> None:
        self.seconds_per_reading = seconds_per_reading
        self.now = 0.0

    def __call__(self) -> float:
        self.now += self.seconds_per_reading
        return self.now


class TestSessionRestrictionPreflight(SimpleTestCase):
    def setUp(self) -> None:
        redis.get_client().flushdb()

    def tearDown(self) -> None:
        redis.get_client().flushdb()

    @parameterized.expand(
        [
            ("no_estimate_yet", None, 7, 1, False),
            ("small_team", 1_000, 7, 1, True),
            ("under_half_the_minimum", 70_000, 7, 1, True),
            ("compare_period_doubles_the_range", 70_000, 7, 2, False),
            ("long_range_of_a_small_team", 12_000, 90, 1, False),
            ("large_team", 2_000_000, 7, 1, False),
        ]
    )
    def test_range_too_small_to_restrict(
        self, _name: str, sessions_per_day: Optional[float], days: int, periods: int, expected: bool
    ) -> None:
        assert range_too_small_to_restrict(sessions_per_day, days, periods, min_sessions_in_range=2_000_000) is expected

    @parameterized.expand(
        [
            ("no_estimate_yet", None, 90, 1, False),
            ("far_over_the_cap", 280_000, 90, 1, True),
            ("over_the_cap_but_inside_the_margin", 150_000, 90, 1, False),
            ("compare_period_doubles_the_range", 150_000, 90, 2, True),
            ("short_range_of_a_large_team", 280_000, 30, 1, False),
        ]
    )
    def test_matching_certainly_over_cap(
        self, _name: str, web_sessions_per_day: Optional[float], days: int, periods: int, expected: bool
    ) -> None:
        assert (
            matching_certainly_over_cap(web_sessions_per_day, days, periods, max_matching_sessions=10_000_000)
            is expected
        )

    def test_a_stored_web_estimate_reproduces_the_count_it_came_from(self) -> None:
        store_web_sessions_per_day(1, web_sessions_per_day_from_counts(matching=25_200_000, days=90, periods=1))

        estimate = cached_web_sessions_per_day(1)

        assert estimate == 280_000
        assert cached_web_sessions_per_day(2) is None
        assert matching_certainly_over_cap(estimate, 90, 1, max_matching_sessions=10_000_000)
        assert not matching_certainly_over_cap(estimate, 30, 1, max_matching_sessions=10_000_000)

    def test_a_stored_estimate_reproduces_the_count_it_came_from(self) -> None:
        store_sessions_per_day(1, "raw_sessions", sessions_per_day_from_counts(in_range=2_600_000, days=7, periods=2))

        estimate = cached_sessions_per_day(1, "raw_sessions")

        assert estimate == 100_000
        assert cached_sessions_per_day(1, "raw_sessions_v3") is None
        assert not range_too_small_to_restrict(estimate, 7, 2, min_sessions_in_range=2_000_000)
        assert range_too_small_to_restrict(estimate, 1, 1, min_sessions_in_range=2_000_000)

    @parameterized.expand(
        [
            ("ends_today", datetime(2026, 11, 24, tzinfo=UTC), datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC), True),
            (
                "ended_yesterday",
                datetime(2026, 11, 23, tzinfo=UTC),
                datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC),
                True,
            ),
            ("historical", datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 7, 23, 59, 59, tzinfo=UTC), False),
            ("inverted", datetime(2026, 12, 2, tzinfo=UTC), datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC), False),
        ]
    )
    def test_range_teaches_estimates(self, _name: str, date_from: datetime, date_to: datetime, expected: bool) -> None:
        assert range_teaches_estimates(date_from, date_to, now=datetime(2026, 11, 30, 12, tzinfo=UTC)) is expected

    def test_counts_key_separates_ranges_inside_the_same_days(self) -> None:
        def key(date_from: datetime, date_to: datetime) -> str:
            return counts_cache_key(
                team_id=1, sessions_table="raw_sessions", periods=[(date_from, date_to)], filters_hash="abc"
            )

        one_hour = key(datetime(2026, 11, 1, 10, tzinfo=UTC), datetime(2026, 11, 1, 11, tzinfo=UTC))
        whole_day = key(datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 1, 23, 59, 59, tzinfo=UTC))

        assert one_hour != whole_day
        assert one_hour == key(datetime(2026, 11, 1, 10, tzinfo=UTC), datetime(2026, 11, 1, 11, tzinfo=UTC))

    def test_filter_hash_ignores_order_and_separates_values(self) -> None:
        test_account_filter = {"key": "realm", "value": "demo", "operator": "is_not", "type": "event"}

        assert hash_filters([_host_filter("a.example.com"), test_account_filter]) == hash_filters(
            [test_account_filter, _host_filter("a.example.com")]
        )
        assert hash_filters([_host_filter("a.example.com")]) != hash_filters([_host_filter("b.example.com")])
        assert hash_filters([]) != hash_filters([_host_filter("a.example.com")])

    def test_second_read_with_the_same_key_reuses_the_counts(self) -> None:
        count = _Counter(COUNTS)

        first = lookup_session_counts(KEY, count)
        second = lookup_session_counts(KEY, count)
        other_range = lookup_session_counts(KEY.replace("2026-11-01", "2026-10-01"), count)

        assert (first.counts, first.cached) == (COUNTS, False)
        assert (second.counts, second.cached) == (COUNTS, True)
        assert other_range.cached is False
        assert count.runs == 2

    def test_concurrent_read_waits_for_the_first_reads_counts(self) -> None:
        client = redis.get_client()
        client.set(f"{KEY}:lock", "1")
        count = _Counter(SessionCounts(matching=1, in_range=1))

        def first_read_finishes(_seconds: float) -> None:
            client.set(KEY, json.dumps({"matching": COUNTS.matching, "in_range": COUNTS.in_range}))

        lookup = lookup_session_counts(KEY, count, sleep=first_read_finishes)

        assert (lookup.counts, lookup.cached) == (COUNTS, True)
        assert count.runs == 0

    def test_concurrent_read_takes_the_lock_and_counts_when_the_first_read_fails(self) -> None:
        client = redis.get_client()
        client.set(f"{KEY}:lock", "1")
        other_waiters = []

        def first_read_fails(_seconds: float) -> None:
            client.delete(f"{KEY}:lock")

        def count_with_another_read_waiting() -> Optional[SessionCounts]:
            other_waiters.append(
                lookup_session_counts(
                    KEY, _Counter(None), sleep=lambda _seconds: None, clock=_SlowClock(seconds_per_reading=5.0)
                )
            )
            return COUNTS

        lookup = lookup_session_counts(KEY, count_with_another_read_waiting, sleep=first_read_fails)

        assert (lookup.counts, lookup.cached) == (COUNTS, False)
        # The read that arrives during the retry finds the lock held, so it waits and does not count as well.
        assert [(waiter.counts, waiter.count_in_flight) for waiter in other_waiters] == [(None, True)]
        assert not client.exists(f"{KEY}:lock")

    def test_concurrent_read_declines_when_the_first_read_is_still_counting(self) -> None:
        redis.get_client().set(f"{KEY}:lock", "1")
        count = _Counter(COUNTS)

        # Each look at the clock is five seconds later, as it is when Redis answers slowly.
        clock = _SlowClock(seconds_per_reading=5.0)
        sleeps: list[float] = []

        lookup = lookup_session_counts(KEY, count, sleep=sleeps.append, clock=clock)

        assert (lookup.counts, lookup.cached, lookup.count_in_flight) == (None, False, True)
        assert count.runs == 0
        assert len(sleeps) <= 3

    def test_read_reuses_counts_stored_just_before_it_took_the_lock(self) -> None:
        client = redis.get_client()
        count = _Counter(SessionCounts(matching=1, in_range=1))

        class _OtherReadFinishesAfterTheFirstMiss:
            def __init__(self) -> None:
                self.missed = False

            def get(self, key: str) -> Optional[bytes]:
                value = client.get(key)
                if not self.missed:
                    self.missed = True
                    client.set(KEY, json.dumps({"matching": COUNTS.matching, "in_range": COUNTS.in_range}))
                return value

            def __getattr__(self, name: str) -> object:
                return getattr(client, name)

        with patch(
            "products.web_analytics.backend.hogql_queries.session_restriction_preflight._client",
            return_value=_OtherReadFinishesAfterTheFirstMiss(),
        ):
            lookup = lookup_session_counts(KEY, count)

        assert (lookup.counts, lookup.cached) == (COUNTS, True)
        assert count.runs == 0
        assert not client.exists(f"{KEY}:lock")

    def test_failed_count_leaves_a_lock_that_another_read_took_over(self) -> None:
        client = redis.get_client()

        def lease_expires_and_count_fails() -> Optional[SessionCounts]:
            client.set(f"{KEY}:lock", "another read")
            return None

        lookup_session_counts(KEY, lease_expires_and_count_fails)

        assert client.get(f"{KEY}:lock") == b"another read"

    def test_cache_uses_a_short_redis_timeout(self) -> None:
        with patch(
            "products.web_analytics.backend.hogql_queries.session_restriction_preflight.redis.get_client",
            wraps=redis.get_client,
        ) as get_client:
            lookup_session_counts(KEY, _Counter(COUNTS))
            cached_sessions_per_day(1, "raw_sessions")
            store_sessions_per_day(1, "raw_sessions", 5.0)

        assert get_client.call_count >= 3
        for call in get_client.call_args_list:
            assert 0 < call.kwargs["socket_timeout"] <= 1
            assert 0 < call.kwargs["socket_connect_timeout"] <= 1

    def test_read_releases_its_lock_when_redis_fails_after_it_took_the_lock(self) -> None:
        client = redis.get_client()
        count = _Counter(COUNTS)

        class _RedisFailsOnTheSecondRead:
            def __init__(self) -> None:
                self.reads = 0

            def get(self, key: str) -> Optional[bytes]:
                self.reads += 1
                if self.reads == 2:
                    raise ConnectionError("redis unavailable")
                return client.get(key)

            def __getattr__(self, name: str) -> object:
                return getattr(client, name)

        with patch(
            "products.web_analytics.backend.hogql_queries.session_restriction_preflight._client",
            return_value=_RedisFailsOnTheSecondRead(),
        ):
            lookup = lookup_session_counts(KEY, count)

        assert (lookup.counts, lookup.cached, count.runs) == (COUNTS, False, 1)
        assert not client.exists(f"{KEY}:lock")

    def test_failed_count_is_not_cached_and_frees_the_key(self) -> None:
        failed = lookup_session_counts(KEY, _Counter(None))
        retry = lookup_session_counts(KEY, _Counter(COUNTS))

        assert (failed.counts, failed.cached) == (None, False)
        assert (retry.counts, retry.cached) == (COUNTS, False)

    def test_count_runs_when_redis_is_unavailable(self) -> None:
        with patch(
            "products.web_analytics.backend.hogql_queries.session_restriction_preflight.redis.get_client",
            side_effect=ConnectionError("redis unavailable"),
        ):
            lookup = lookup_session_counts(KEY, _Counter(COUNTS))
            estimate = cached_sessions_per_day(1, "raw_sessions")
            store_sessions_per_day(1, "raw_sessions", 5.0)

        assert (lookup.counts, lookup.cached) == (COUNTS, False)
        assert estimate is None
