import time
import socket
from typing import Any

import time_machine
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import SimpleTestCase

import redis
from fakeredis import FakeRedis
from parameterized import parameterized
from redis.exceptions import ConnectionError as RedisConnectionError

from posthog.redis import TEST_clear_clients
from posthog.token_bucket import (
    REDIS_BREAKER_SECONDS,
    BucketDecision,
    BucketUnavailable,
    Budget,
    LocalBuckets,
    TEST_reset_scripts,
    consume,
    consume_or_local,
    peek,
    refund,
)

# 1 token per second, so refill math reads directly in seconds.
ONE_PER_SECOND = Budget(burst=10, per_hour=3600)


class TestTokenBucket(SimpleTestCase):
    def setUp(self) -> None:
        TEST_clear_clients()
        TEST_reset_scripts()
        self.addCleanup(TEST_clear_clients)
        self.addCleanup(TEST_reset_scripts)

    def test_burst_then_deny_with_accurate_retry_after(self) -> None:
        with time_machine.travel("2026-01-01 00:00:00", tick=False):
            for _ in range(ONE_PER_SECOND.burst):
                decision = consume("bucket:burst", ONE_PER_SECOND)
                assert isinstance(decision, BucketDecision)
                assert decision.allowed

            denied = consume("bucket:burst", ONE_PER_SECOND)
            assert isinstance(denied, BucketDecision)
            assert not denied.allowed
            assert denied.remaining == 0
            assert denied.retry_after == 1
            assert denied.reset == ONE_PER_SECOND.burst

    def test_continuous_refill_and_burst_cap(self) -> None:
        with time_machine.travel("2026-01-01 00:00:00", tick=False) as frozen:
            for _ in range(ONE_PER_SECOND.burst):
                consume("bucket:refill", ONE_PER_SECOND)

            frozen.shift(5)
            decision = consume("bucket:refill", ONE_PER_SECOND)
            assert isinstance(decision, BucketDecision)
            assert decision.allowed
            assert decision.remaining == 4

            # A long idle refills to capacity, never beyond it.
            frozen.shift(100_000)
            decision = consume("bucket:refill", ONE_PER_SECOND)
            assert isinstance(decision, BucketDecision)
            assert decision.remaining == ONE_PER_SECOND.burst - 1

    def test_explicit_client_overrides_cached_scripts(self) -> None:
        budget = Budget(burst=1, per_hour=3600)
        with time_machine.travel("2026-01-01", tick=False):
            consume("bucket:client", budget)
            client = FakeRedis()
            first = consume("bucket:client", budget, client=client)
            second = consume("bucket:client", budget, client=client)
            default = consume("bucket:client", budget)

        assert isinstance(first, BucketDecision) and first.allowed
        assert isinstance(second, BucketDecision) and not second.allowed
        assert isinstance(default, BucketDecision) and not default.allowed

    def test_refund_returns_tokens_capped_at_capacity(self) -> None:
        with time_machine.travel("2026-01-01 00:00:00", tick=False):
            for _ in range(3):
                consume("bucket:refund", ONE_PER_SECOND)
            assert refund("bucket:refund", ONE_PER_SECOND) == 8
            assert refund("bucket:refund", ONE_PER_SECOND, cost=100) == ONE_PER_SECOND.burst
            # A missing key is a full bucket; nothing to give back.
            assert refund("bucket:never-charged", ONE_PER_SECOND) == ONE_PER_SECOND.burst

    def test_peek_reads_without_charging(self) -> None:
        with time_machine.travel("2026-01-01 00:00:00", tick=False):
            fresh = peek("bucket:peek", ONE_PER_SECOND)
            assert isinstance(fresh, BucketDecision)
            assert fresh.allowed
            assert fresh.remaining == ONE_PER_SECOND.burst

            consume("bucket:peek", ONE_PER_SECOND)
            first, second = (peek("bucket:peek", ONE_PER_SECOND) for _ in range(2))
            assert isinstance(first, BucketDecision) and isinstance(second, BucketDecision)
            assert first.remaining == second.remaining == ONE_PER_SECOND.burst - 1

    def test_redis_error_returns_unavailable_instead_of_raising(self) -> None:
        broken = MagicMock()
        broken.register_script.return_value.side_effect = RedisConnectionError("down")
        broken.hmget.side_effect = RedisConnectionError("down")
        TEST_reset_scripts()
        with patch("posthog.token_bucket.get_client", return_value=broken):
            assert isinstance(consume("bucket:down", ONE_PER_SECOND), BucketUnavailable)
            assert isinstance(refund("bucket:down", ONE_PER_SECOND), BucketUnavailable)
            assert isinstance(peek("bucket:down", ONE_PER_SECOND), BucketUnavailable)
        TEST_reset_scripts()

    def test_consume_or_local_falls_back_to_a_bounded_bucket_in_this_process(self) -> None:
        broken = MagicMock()
        broken.register_script.return_value.side_effect = RedisConnectionError("down")
        fallback = Budget(burst=2, per_hour=3600)
        TEST_reset_scripts()
        with (
            patch("posthog.token_bucket.get_client", return_value=broken),
            time_machine.travel("2026-01-01 00:00:00", tick=False) as frozen,
        ):
            decisions = [consume_or_local("bucket:down", ONE_PER_SECOND, fallback=fallback) for _ in range(3)]
            other_key = consume_or_local("bucket:other", ONE_PER_SECOND, fallback=fallback)
            frozen.shift(1)
            refilled = consume_or_local("bucket:down", ONE_PER_SECOND, fallback=fallback)

        assert [(d.allowed, d.retry_after) for d in decisions] == [(True, 0), (True, 0), (False, 1)]
        assert other_key.allowed
        assert refilled.allowed

    def test_a_stalled_redis_answers_from_the_local_bucket_within_the_deadline(self) -> None:
        stalled = socket.socket()
        stalled.bind(("127.0.0.1", 0))
        stalled.listen()
        self.addCleanup(stalled.close)

        def client(*_args: Any, socket_timeout: float | None = None, **_kwargs: Any) -> redis.Redis:
            timeout = settings.REDIS_SOCKET_TIMEOUT_SECONDS if socket_timeout is None else socket_timeout
            return redis.Redis(port=stalled.getsockname()[1], socket_timeout=timeout, socket_connect_timeout=timeout)

        TEST_reset_scripts()
        with patch("posthog.token_bucket.get_client", side_effect=client):
            started = time.monotonic()
            decision = consume_or_local("bucket:stalled", ONE_PER_SECOND, fallback=ONE_PER_SECOND)
            elapsed = time.monotonic() - started

        assert decision.allowed
        assert elapsed < 2

    def test_after_a_redis_failure_the_local_bucket_answers_until_one_probe_finds_redis_back(self) -> None:
        script = MagicMock(side_effect=RedisConnectionError("down"))
        redis_client = MagicMock()
        redis_client.register_script.return_value = script
        TEST_reset_scripts()
        with (
            patch("posthog.token_bucket.get_client", return_value=redis_client),
            time_machine.travel("2026-01-01 00:00:00", tick=False) as frozen,
        ):
            consume_or_local("bucket:breaker", ONE_PER_SECOND, fallback=ONE_PER_SECOND)
            frozen.shift(REDIS_BREAKER_SECONDS - 1)
            consume_or_local("bucket:breaker", ONE_PER_SECOND, fallback=ONE_PER_SECOND)
            calls_in_window = script.call_count
            frozen.shift(2)
            script.side_effect = None
            script.return_value = [1, 7, 0, 3000]
            probe = consume_or_local("bucket:breaker", ONE_PER_SECOND, fallback=ONE_PER_SECOND)
            consume_or_local("bucket:breaker", ONE_PER_SECOND, fallback=ONE_PER_SECOND)

        assert calls_in_window == 1
        assert probe.remaining == 7
        assert script.call_count == 3

    def test_a_full_local_store_drops_refilled_buckets_and_never_resets_or_shares_a_spent_one(self) -> None:
        buckets = LocalBuckets(max_keys=2)
        one = Budget(burst=1, per_hour=1)
        fast = Budget(burst=1, per_hour=3600)
        with time_machine.travel("2026-01-01 00:00:00", tick=False) as frozen:
            buckets.consume("sender:1:a", one)
            buckets.consume("pace:1", fast)
            frozen.shift(5)
            # The refilled pace bucket goes first, so the spent sender bucket survives.
            buckets.consume("sender:2:a", one)
            kept = buckets.consume("sender:1:a", one)
            newcomer = buckets.consume("sender:8:a", one)
            # Making room for a new key used to drop the longest idle spent bucket, so its next call had a full burst.
            still_spent = buckets.consume("sender:2:a", one)

        assert not kept.allowed
        assert not newcomer.allowed
        assert not still_spent.allowed

    @parameterized.expand(
        [
            ("zero_cost", 0),
            ("cost_above_burst", 11),
        ]
    )
    def test_invalid_cost_is_a_programmer_error(self, _name: str, cost: int) -> None:
        with self.assertRaises(ValueError):
            consume("bucket:invalid", ONE_PER_SECOND, cost=cost)

    @parameterized.expand(
        [
            ("zero_burst", 0, 60),
            ("zero_rate", 10, 0),
        ]
    )
    def test_invalid_budget_is_a_programmer_error(self, _name: str, burst: int, per_hour: int) -> None:
        with self.assertRaises(ValueError):
            Budget(burst=burst, per_hour=per_hour)
