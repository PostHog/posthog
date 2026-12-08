import os
import sys
import tempfile
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

import time_machine
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from prometheus_client import REGISTRY
from redis import Redis
from redis.client import Pipeline
from redis.cluster import NodesManager
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
    MovedError,
    RedisClusterException,
    ResponseError,
    TimeoutError as RedisTimeoutError,
)
from structlog.testing import capture_logs

from posthog import quota_redis
from posthog.quota_migration import (
    QUOTA_COMPARE_LAST_SUCCESS,
    QUOTA_COMPARE_MISMATCHES,
    SecondaryQuotaStoreUnavailable,
    _effective_read_mode,
    _read_retry_after,
    _retry_after,
    compare_quota_stores,
    reconcile_secondary_quota_sets,
    shadow_read_secondary_quota_store,
    snapshot_quota_stores,
)
from posthog.quota_redis import clear_quota_redis_clients
from posthog.redis import get_client

from ee.billing.quota_limiting import (
    QuotaLimitingCaches,
    QuotaResource,
    _last_copy_limited_team_attributes,
    add_limited_team_tokens,
    get_fresh_team_limited_resources,
    get_teams_limited_until,
    is_team_limited,
    list_limited_team_attributes,
    reconcile_limited_team_tokens,
    remove_limited_team_tokens,
)

COPY_URL = "redis://quota-secondary.test:6379/0"
READERS = [
    "is_team_limited",
    "get_fresh_team_limited_resources",
    "list_limited_team_attributes",
    "get_teams_limited_until",
]


def _is_limited(reader: str, token: str) -> bool:
    resource, cache = QuotaResource.EVENTS, QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY
    if reader == "is_team_limited":
        return is_team_limited(token, resource, cache)
    if reader == "get_fresh_team_limited_resources":
        return get_fresh_team_limited_resources(token)[resource]
    if reader == "get_teams_limited_until":
        return resource.value in get_teams_limited_until([token], [resource.value])[token]
    return token in list_limited_team_attributes(resource, cache, use_cache=False)


def _answer(reader: str, token: str) -> bool | type[Exception]:
    try:
        return _is_limited(reader, token)
    except SecondaryQuotaStoreUnavailable:
        return SecondaryQuotaStoreUnavailable


def _read_counts(reader: str) -> dict[str, float]:
    operation = "read_set" if reader == "list_limited_team_attributes" else "read_score"
    resource = "all" if reader == "get_fresh_team_limited_resources" else "events"
    copy_reads = {
        f"copy_{result}": REGISTRY.get_sample_value(
            "billing_quota_secondary_operations_total", {"operation": operation, "result": result}
        )
        or 0
        for result in ("success", "failure", "cooldown", "busy")
    }
    comparisons = {
        result if error == "none" else f"{result}_{error}": REGISTRY.get_sample_value(
            "billing_quota_shadow_read_comparisons_total",
            {"function": reader, "resource": resource, "result": result, "error": error},
        )
        or 0
        for result, error in [
            ("match", "none"),
            ("mismatch", "none"),
            ("error", "timeout"),
            ("error", "not_connected"),
            ("error", "cooldown"),
            ("error", "busy"),
            ("error", "compare"),
            ("error", "other"),
        ]
    }
    timed = REGISTRY.get_sample_value("billing_quota_shadow_read_duration_seconds_count", {"function": reader}) or 0
    return copy_reads | comparisons | {"timed": timed}


def _changes(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {name: value - before[name] for name, value in after.items() if value != before[name]}


def _cluster_client_error(error: Exception) -> RedisClusterException:
    wrapped = RedisClusterException("Redis Cluster cannot be connected")
    wrapped.__context__ = error
    wrapped.__suppress_context__ = True
    return wrapped


def _reject_transactions(client: Redis) -> Callable[..., Pipeline]:
    pipeline = client.pipeline

    def cluster_pipeline(transaction: bool = True, shard_hint: str | None = None) -> Pipeline:
        if transaction:
            raise RedisClusterException("transactional pipelines are unsupported")
        return pipeline(transaction=False, shard_hint=shard_hint)

    return cluster_pipeline


@override_settings(
    QUOTA_LIMITING_REDIS_URL=COPY_URL,
    QUOTA_LIMITING_REDIS_CLUSTER_ENABLED=False,
)
@time_machine.travel("2026-11-12T12:00:00Z", tick=False)
class TestQuotaMigration(SimpleTestCase):
    key = "@posthog/quota-limits/events"
    resource = QuotaResource.EVENTS
    cache = QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY

    def setUp(self) -> None:
        for state in (_retry_after, _read_retry_after, _last_copy_limited_team_attributes):
            state.clear()
            self.addCleanup(state.clear)
        clear_quota_redis_clients()
        self.addCleanup(clear_quota_redis_clients)
        _effective_read_mode.cache_clear()
        self.addCleanup(_effective_read_mode.cache_clear)
        self.shared = get_client()
        self.secondary = get_client(COPY_URL)
        self.shared.flushdb()
        self.secondary.flushdb()

    @parameterized.expand([("add",), ("remove",)])
    def test_mutations_reach_both_stores(self, operation: str) -> None:
        for client in (self.shared, self.secondary):
            client.zadd(self.key, {"existing": 1900000000})

        if operation == "add":
            add_limited_team_tokens(self.resource, {"new": 1900000100}, self.cache)
            expected = [(b"existing", 1900000000.0), (b"new", 1900000100.0)]
        else:
            remove_limited_team_tokens(self.resource, ["existing"], self.cache)
            expected = []

        assert self.shared.zrange(self.key, 0, -1, withscores=True) == expected
        assert self.secondary.zrange(self.key, 0, -1, withscores=True) == expected

    def test_bulk_writes_send_no_script_commands(self) -> None:
        for client in (self.shared, self.secondary):
            client.zadd(self.key, {"existing": 1900000000})
        snapshots = snapshot_quota_stores({self.key: ["existing"]})
        with (
            patch.object(quota_redis, "monotonic", return_value=100, create=True),
            patch.object(self.shared, "execute_command", wraps=self.shared.execute_command) as shared_commands,
            patch.object(
                Pipeline, "execute_command", autospec=True, side_effect=Pipeline.execute_command
            ) as pipeline_commands,
            patch.object(self.secondary, "execute_command", wraps=self.secondary.execute_command) as secondary_commands,
        ):
            reconcile_limited_team_tokens(
                self.resource, ["existing"], {"new": 1900000100}, self.cache, store_snapshots=snapshots
            )
            reconcile_secondary_quota_sets(snapshots, {self.key: {"new": 1900000100}})
        commands = [call.args[0] for call in shared_commands.call_args_list + secondary_commands.call_args_list]
        commands.extend(call.args[1] for call in pipeline_commands.call_args_list)
        assert not any(str(command).upper().split()[0] in {"EVAL", "EVALSHA", "SCRIPT"} for command in commands)
        for client in (self.shared, self.secondary):
            assert client.zrange(self.key, 0, -1, withscores=True) == [(b"new", 1900000100.0)]

    @parameterized.expand(
        [
            ("before_shared_reconcile", False, True, True),
            ("before_secondary_reconcile", True, True, True),
            ("missing_from_secondary_snapshot", False, True, False),
            ("missing_from_both_snapshots", False, False, False),
        ]
    )
    def test_rows_synced_reconcile_does_not_restore_a_cleared_limit(
        self, _name: str, clear_after_shared_reconcile: bool, in_shared: bool, in_secondary: bool
    ) -> None:
        self.enterContext(patch("posthog.quota_migration.monotonic", return_value=100))
        self.enterContext(patch.object(quota_redis, "monotonic", return_value=100))
        resource = QuotaResource.ROWS_SYNCED
        key = f"{self.cache.value}{resource.value}"
        original = {"removed": 1900000000, "renewed": 1794484801, "stale": 1900000000}
        add_limited_team_tokens(resource, original, self.cache)
        if not in_shared:
            original.pop("removed")
            self.shared.zrem(key, "removed")
        if not in_secondary:
            self.secondary.zrem(key, "removed")
        snapshots = snapshot_quota_stores({key: list(original)})
        verdict = {"removed": 1900000100, "renewed": 1900000100, "new": 1900000200}

        with time_machine.travel("2026-11-12T12:00:02Z", tick=False):
            if not clear_after_shared_reconcile:
                remove_limited_team_tokens(resource, ["removed"], self.cache)
            reconcile_limited_team_tokens(resource, original, verdict, self.cache, store_snapshots=snapshots)
            if clear_after_shared_reconcile:
                remove_limited_team_tokens(resource, ["removed"], self.cache)
            reconcile_secondary_quota_sets(snapshots, {key: verdict})

        expected = {b"renewed": 1900000100, b"new": 1900000200}
        assert dict(self.shared.zrange(key, 0, -1, withscores=True)) == expected
        assert dict(self.secondary.zrange(key, 0, -1, withscores=True)) == expected

        with time_machine.travel("2026-11-12T12:00:03Z", tick=False):
            next_snapshot = snapshot_quota_stores({key: ["new", "renewed"]})
            reconcile_limited_team_tokens(
                resource, next_snapshot.shared[key], verdict, self.cache, store_snapshots=next_snapshot
            )
            reconcile_secondary_quota_sets(next_snapshot, {key: verdict})

        assert self.shared.zscore(key, "removed") == verdict["removed"]
        assert self.secondary.zscore(key, "removed") == verdict["removed"]

    @parameterized.expand(
        [
            ("stale", {"stale": 1900000000}, ["stale"], {}, {}),
            ("additions", {}, [], {"new": 1900000100}, {b"new": 1900000100.0}),
            (
                "both",
                {"stale": 1900000000, "kept": 1900000000},
                ["stale", "kept"],
                {"kept": 1900000100, "new": 1900000200},
                {b"kept": 1900000100.0, b"new": 1900000200.0},
            ),
            ("empty", {}, [], {}, {}),
            ("expires_now", {"expired": 1794484800}, [], {}, {}),
        ]
    )
    def test_reconcile_matches_shared_state(
        self,
        _name: str,
        initial: dict[str, int],
        selected: list[str],
        tokens: dict[str, int],
        expected: dict[bytes, float],
    ) -> None:
        for client in (self.shared, self.secondary):
            if initial:
                client.zadd(self.key, initial)  # type: ignore[arg-type]
        snapshots = snapshot_quota_stores({self.key: selected})
        with (
            patch.object(quota_redis, "QUOTA_WRITE_BATCH_SIZE", 2, create=True),
            patch.object(quota_redis, "monotonic", return_value=100, create=True),
            patch.object(self.secondary, "execute_command", wraps=self.secondary.execute_command) as commands,
        ):
            reconcile_limited_team_tokens(self.resource, selected, tokens, self.cache, store_snapshots=snapshots)
            assert dict(self.secondary.zrange(self.key, 0, -1, withscores=True)) == {
                token.encode(): float(score) for token, score in initial.items()
            }
            commands.reset_mock()
            reconcile_secondary_quota_sets(snapshots, {self.key: tokens})
        assert dict(self.shared.zrange(self.key, 0, -1, withscores=True)) == expected
        assert dict(self.secondary.zrange(self.key, 0, -1, withscores=True)) == expected
        assert commands.call_args_list[0].args == ("ZREMRANGEBYSCORE", self.key, "-inf", 1794484800.0)

    @parameterized.expand(
        [(f"{command}_{batch}", command, batch) for command in ["ZREM", "ZADD"] for batch in [1, 2, 3]]
    )
    def test_failed_batch_preserves_shared_write_and_recovers(
        self, _name: str, command: str, failed_batch: int
    ) -> None:
        stale = {f"stale-{index}": 1900000000 for index in range(5)}
        tokens = {f"new-{index}": 1900000100 for index in range(5)}
        for client in (self.shared, self.secondary):
            client.zadd(self.key, stale)  # type: ignore[arg-type]
        snapshots = snapshot_quota_stores({self.key: list(stale)})
        labels = {"operation": "reconcile", "result": "failure"}
        before = REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) or 0
        execute = self.secondary.execute_command
        seen_batches = 0

        def fail_batch(*arguments: object, **options: object) -> object:
            nonlocal seen_batches
            if arguments[0] == command:
                seen_batches += 1
                if seen_batches == failed_batch:
                    raise RedisTimeoutError("batch unavailable")
            return execute(*arguments, **options)

        with (
            patch.object(quota_redis, "QUOTA_WRITE_BATCH_SIZE", 2, create=True),
            patch.object(quota_redis, "monotonic", return_value=100, create=True),
            patch("posthog.quota_migration.monotonic", return_value=100),
            patch.object(self.secondary, "execute_command", side_effect=fail_batch) as commands,
        ):
            reconcile_limited_team_tokens(self.resource, list(stale), tokens, self.cache, store_snapshots=snapshots)
            reconcile_secondary_quota_sets(snapshots, {self.key: tokens})
        expected_prefix = ["ZREMRANGEBYSCORE"]
        if command == "ZADD":
            expected_prefix += ["ZREM"] * 3
        assert [call.args[0] for call in commands.call_args_list] == expected_prefix + [command] * failed_batch
        assert dict(self.shared.zrange(self.key, 0, -1, withscores=True)) == {
            token.encode(): float(score) for token, score in tokens.items()
        }
        assert REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) == before + 1
        assert _retry_after["redis://quota-secondary.test:6379/0"] == 130
        with (
            patch.object(quota_redis, "QUOTA_WRITE_BATCH_SIZE", 2, create=True),
            patch.object(quota_redis, "monotonic", return_value=131, create=True),
            patch("posthog.quota_migration.monotonic", return_value=131),
        ):
            snapshots = snapshot_quota_stores({self.key: list(tokens)})
            reconcile_limited_team_tokens(self.resource, list(tokens), tokens, self.cache, store_snapshots=snapshots)
            reconcile_secondary_quota_sets(snapshots, {self.key: tokens})
        assert self.secondary.zrange(self.key, 0, -1, withscores=True) == self.shared.zrange(
            self.key, 0, -1, withscores=True
        )
        assert REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) == before + 1

    @parameterized.expand(
        [("set", completed) for completed in [0, 1, 3, 4, 6]] + [("run", completed) for completed in [1, 4]]
    )
    def test_expired_write_budget_preserves_shared_write(self, budget: str, completed: int) -> None:
        stale = {f"stale-{index}": 1900000000 for index in range(5)}
        tokens = {f"new-{index}": 1900000100 for index in range(5)}
        for client in (self.shared, self.secondary):
            client.zadd(self.key, stale)  # type: ignore[arg-type]
        set_budget, run_budget = (completed * 10, 300) if budget == "set" else (1000, completed * 10)
        with (
            patch("posthog.quota_migration.monotonic", return_value=100),
            patch("posthog.quota_migration.QUOTA_SECONDARY_RUN_BUDGET_SECONDS", run_budget),
        ):
            snapshots = snapshot_quota_stores({self.key: list(stale)})
        labels = {"operation": "reconcile", "result": "failure"}
        before = REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) or 0
        execute = self.secondary.execute_command
        elapsed = 0

        def advance_clock(*arguments: object, **options: object) -> object:
            nonlocal elapsed
            result = execute(*arguments, **options)
            elapsed += 10
            return result

        with (
            patch.object(quota_redis, "QUOTA_WRITE_BATCH_SIZE", 2, create=True),
            patch.object(quota_redis, "QUOTA_WRITE_BUDGET_SECONDS", set_budget, create=True),
            patch.object(quota_redis, "monotonic", side_effect=lambda: 100 + elapsed, create=True),
            patch("posthog.quota_migration.monotonic", return_value=100),
            patch.object(self.secondary, "execute_command", side_effect=advance_clock) as commands,
        ):
            reconcile_limited_team_tokens(self.resource, list(stale), tokens, self.cache, store_snapshots=snapshots)
            reconcile_secondary_quota_sets(snapshots, {self.key: tokens})
        assert commands.call_count == completed
        assert dict(self.shared.zrange(self.key, 0, -1, withscores=True)) == {
            token.encode(): float(score) for token, score in tokens.items()
        }
        assert REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) == before + 1
        assert _retry_after["redis://quota-secondary.test:6379/0"] == 130

    @parameterized.expand([("reconcile",), ("snapshot",), ("compare",)])
    def test_bulk_operations_use_the_maintenance_connection(self, operation: str) -> None:
        snapshots = snapshot_quota_stores({self.key: []})
        with patch(
            "posthog.quota_migration.get_secondary_quota_redis_client", return_value=self.secondary
        ) as get_secondary:
            if operation == "reconcile":
                reconcile_secondary_quota_sets(snapshots, {self.key: {}})
            elif operation == "snapshot":
                snapshot_quota_stores({self.key: []})
            else:
                compare_quota_stores([self.key])
        get_secondary.assert_called_once_with(maintenance=True)

    @parameterized.expand([("snapshot",), ("compare",)])
    def test_copy_reads_use_bounded_pages(self, operation: str) -> None:
        members = {f"team-{index}": 1794484798 + index for index in range(7)}
        copy_members = {**members, "team-6": 1794484900, "copy-only": 1794484900}
        self.shared.zadd(self.key, members)  # type: ignore[arg-type]
        self.secondary.zadd(self.key, copy_members)  # type: ignore[arg-type]
        with (
            patch("posthog.quota_migration.QUOTA_READ_PAGE_SIZE", 2, create=True),
            patch("posthog.quota_migration.sleep"),
            patch.object(self.secondary, "execute_command", wraps=self.secondary.execute_command) as commands,
        ):
            if operation == "snapshot":
                secondary = snapshot_quota_stores({self.key: []}).secondary
                assert secondary is not None
                assert sorted(secondary[self.key]) == ["copy-only", "team-2", "team-3", "team-4", "team-5", "team-6"]
            else:
                assert compare_quota_stores([self.key])
                assert QUOTA_COMPARE_MISMATCHES.labels(key=self.key)._value.get() == 2
        reads = [call.args for call in commands.call_args_list]
        assert {read[0] for read in reads} == {"ZSCAN"}
        assert {read[3:] for read in reads} == {(b"COUNT", 2)}
        assert len(reads) > 1

    def test_secondary_failure_does_not_fail_shared_write(self) -> None:
        with patch.object(self.secondary, "zadd", side_effect=RedisTimeoutError("secondary unavailable")):
            add_limited_team_tokens(self.resource, {"new": 1900000100}, self.cache)

        assert self.shared.zscore(self.key, "new") == 1900000100
        assert self.secondary.zscore(self.key, "new") is None

    def test_secondary_client_failure_does_not_fail_shared_write(self) -> None:
        labels = {"operation": "add", "result": "failure"}
        before = REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) or 0
        with patch(
            "posthog.quota_migration.get_secondary_quota_redis_client",
            side_effect=RedisConnectionError("secondary unavailable"),
        ):
            add_limited_team_tokens(self.resource, {"new": 1900000100}, self.cache)

        assert self.shared.zscore(self.key, "new") == 1900000100
        assert self.secondary.zscore(self.key, "new") is None
        assert REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) == before + 1

    def test_shared_failure_stops_the_write(self) -> None:
        with (
            patch.object(self.shared, "zadd", side_effect=RedisTimeoutError("shared unavailable")),
            self.assertRaises(RedisTimeoutError),
        ):
            add_limited_team_tokens(self.resource, {"new": 1900000100}, self.cache)

        assert self.secondary.zscore(self.key, "new") is None

    def test_outage_cooldown_and_recovery(self) -> None:
        def count(result: str) -> float:
            labels = {"operation": "add", "result": result}
            return REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) or 0

        before = {result: count(result) for result in ("failure", "cooldown", "success")}
        sensitive_message = "redis://user:secret@quota-secondary.test/0 member=private-token"
        with (
            capture_logs() as logs,
            patch("posthog.quota_migration.monotonic", return_value=100),
            patch.object(self.secondary, "zadd", side_effect=RedisTimeoutError(sensitive_message)) as write,
        ):
            add_limited_team_tokens(self.resource, {"first": 1900000100}, self.cache)
            add_limited_team_tokens(self.resource, {"second": 1900000100}, self.cache)
            assert write.call_count == 1
            assert count("failure") == before["failure"] + 1
        assert logs == [
            {
                "event": "quota_secondary_operation_failed",
                "operation": "add",
                "resource": self.key,
                "error_type": "TimeoutError",
                "log_level": "warning",
            }
        ]
        assert count("cooldown") == before["cooldown"] + 1
        with patch("posthog.quota_migration.monotonic", return_value=131):
            add_limited_team_tokens(self.resource, {"recovered": 1900000100}, self.cache)
        assert count("success") == before["success"] + 1
        assert self.shared.zcard(self.key) == 3
        assert self.secondary.zrange(self.key, 0, -1) == [b"recovered"]

    def test_reconciliation_uses_each_stores_snapshot(self) -> None:
        self.shared.zadd(self.key, {"shared-stale": 1900000000, "protected": 1900000000})
        self.secondary.zadd(self.key, {"secondary-stale": 1900000000, "protected": 1900000000})
        selected = ["shared-stale", "protected"]
        snapshots = snapshot_quota_stores({self.key: selected}).without_tokens({"protected"})
        # Neither store may remove an entry added after its own snapshot.
        self.shared.zadd(self.key, {"shared-concurrent": 1900000000})
        self.secondary.zadd(self.key, {"secondary-concurrent": 1900000000})
        reconcile_limited_team_tokens(
            self.resource, selected, {"limited": 1900000100}, self.cache, store_snapshots=snapshots
        )
        reconcile_secondary_quota_sets(snapshots, {self.key: {"limited": 1900000100}})
        assert set(self.shared.zrange(self.key, 0, -1)) == {b"protected", b"shared-concurrent", b"limited"}
        assert set(self.secondary.zrange(self.key, 0, -1)) == {b"protected", b"secondary-concurrent", b"limited"}

    def test_failed_secondary_snapshot_skips_reconciliation_even_after_recovery(self) -> None:
        self.shared.zadd(self.key, {"old": 1900000000})
        self.secondary.zadd(self.key, {"unknown": 1900000000})
        with (
            patch("posthog.quota_migration.sleep"),
            patch.object(self.secondary, "zscan", side_effect=RedisTimeoutError("unavailable")),
        ):
            snapshots = snapshot_quota_stores({self.key: ["old"]})
        _retry_after.clear()
        reconcile_limited_team_tokens(self.resource, ["old"], {}, self.cache, store_snapshots=snapshots)
        reconcile_secondary_quota_sets(snapshots, {self.key: {}})
        assert self.shared.zcard(self.key) == 0
        assert self.secondary.zrange(self.key, 0, -1) == [b"unknown"]

    @parameterized.expand([("fast_snapshot", 0, 2), ("slow_snapshot", 50, 1)])
    def test_run_budget_skips_remaining_sets_until_the_next_run(
        self, _name: str, read_seconds: int, reconciled_sets: int
    ) -> None:
        resources = [QuotaResource.EVENTS, QuotaResource.RECORDINGS, QuotaResource.EXCEPTIONS]
        keys = [f"{self.cache.value}{resource.value}" for resource in resources]
        for client in (self.shared, self.secondary):
            for key in keys:
                client.zadd(key, {"stale": 1900000000})
        verdict = {"limited": 1900000100}
        labels = {"operation": "reconcile", "result": "run_budget_exceeded"}
        before = REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) or 0
        execute = self.secondary.execute_command
        delays = {"ZSCAN": read_seconds, "ZADD": 200}
        clock = 0

        def slow_secondary(*arguments: object, **options: object) -> object:
            nonlocal clock
            result = execute(*arguments, **options)
            clock += delays.get(str(arguments[0]), 0)
            return result

        with (
            capture_logs() as logs,
            patch("posthog.quota_migration.monotonic", side_effect=lambda: clock),
            patch.object(quota_redis, "monotonic", side_effect=lambda: clock, create=True),
            patch.object(self.secondary, "execute_command", side_effect=slow_secondary),
        ):
            snapshots = snapshot_quota_stores(dict.fromkeys(keys, ["stale"]))
            for resource in resources:
                reconcile_limited_team_tokens(resource, ["stale"], verdict, self.cache, store_snapshots=snapshots)
            clock += 10_000
            reconcile_secondary_quota_sets(snapshots, dict.fromkeys(keys, verdict))
        skipped_sets = len(keys) - reconciled_sets
        assert REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) == before + skipped_sets
        assert logs == [
            {"event": "quota_secondary_run_budget_exceeded", "skipped_sets": skipped_sets, "log_level": "warning"}
        ]
        assert [self.shared.zrange(key, 0, -1) for key in keys] == [[b"limited"]] * len(keys)
        assert [self.secondary.zrange(key, 0, -1) for key in keys] == [[b"limited"]] * reconciled_sets + [
            [b"stale"]
        ] * skipped_sets
        snapshots = snapshot_quota_stores(dict.fromkeys(keys, ["limited"]))
        reconcile_secondary_quota_sets(snapshots, dict.fromkeys(keys, verdict))
        assert [self.secondary.zrange(key, 0, -1) for key in keys] == [[b"limited"]] * len(keys)

    @parameterized.expand([("slow_set", 1, 300, 1), ("slow_page", 7, 100, 3)])
    def test_snapshot_over_the_run_budget_skips_reconciliation(
        self, _name: str, members: int, read_seconds: int, expected_reads: int
    ) -> None:
        keys = [self.key, f"{self.cache.value}{QuotaResource.RECORDINGS.value}"]
        for key in keys:
            self.secondary.zadd(key, {f"unknown-{index}": 1900000000 for index in range(members)})
        stored = [self.secondary.zrange(key, 0, -1) for key in keys]
        labels = {"operation": "snapshot", "result": "failure"}
        before = REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) or 0
        execute = self.secondary.execute_command
        clock = 0

        def slow_read(*arguments: object, **options: object) -> object:
            nonlocal clock
            clock += read_seconds
            return execute(*arguments, **options)

        with (
            patch("posthog.quota_migration.QUOTA_READ_PAGE_SIZE", 2, create=True),
            patch("posthog.quota_migration.monotonic", side_effect=lambda: clock),
            patch.object(self.secondary, "execute_command", side_effect=slow_read) as commands,
        ):
            snapshots = snapshot_quota_stores(dict.fromkeys(keys, []))
        assert snapshots.secondary is None
        assert commands.call_count == expected_reads
        assert REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) == before + 1
        _retry_after.clear()
        reconcile_secondary_quota_sets(snapshots, dict.fromkeys(keys, {}))
        assert [self.secondary.zrange(key, 0, -1) for key in keys] == stored

    @parameterized.expand(
        [
            ("snapshot_one_timeout", "snapshot", 0, {2: RedisTimeoutError}, [1.0], True),
            ("snapshot_two_timeouts", "snapshot", 0, dict.fromkeys([2, 3], RedisTimeoutError), [1.0, 2.0], True),
            (
                "snapshot_lost_seed",
                "snapshot",
                0,
                {2: RedisClusterException, 3: RedisConnectionError},
                [1.0, 2.0],
                True,
            ),
            ("snapshot_three_timeouts", "snapshot", 0, dict.fromkeys([2, 3, 4], RedisTimeoutError), [1.0, 2.0], False),
            (
                "snapshot_failures_on_two_keys",
                "snapshot",
                0,
                dict.fromkeys([2, 7], RedisTimeoutError),
                [1.0, 2.0],
                True,
            ),
            ("snapshot_third_failure", "snapshot", 0, dict.fromkeys([2, 4, 7], RedisTimeoutError), [1.0, 2.0], False),
            ("snapshot_first_retry_past_deadline", "snapshot", 299, {2: RedisTimeoutError}, [], False),
            (
                "snapshot_second_retry_past_deadline",
                "snapshot",
                297,
                dict.fromkeys([2, 3], RedisTimeoutError),
                [1.0],
                False,
            ),
            ("snapshot_error_reply", "snapshot", 0, {2: ResponseError}, [], False),
            ("compare_lost_seed", "compare", 0, {2: RedisClusterException}, [1.0], True),
        ]
    )
    def test_failed_copy_page_is_retried(
        self,
        _name: str,
        operation: str,
        first_page_seconds: int,
        failures: dict[int, type[Exception]],
        expected_delays: list[float],
        recovers: bool,
    ) -> None:
        keys = [self.key, f"{self.cache.value}{QuotaResource.RECORDINGS.value}"]
        members = {f"team-{index}": 1900000000 for index in range(7)}
        for client in (self.shared, self.secondary):
            for key in keys:
                client.zadd(key, members)  # type: ignore[arg-type]
        labels = {"operation": "snapshot", "result": "failure"}
        before = REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) or 0
        stale = self.secondary
        replacement = get_client("redis://quota-secondary.test:6379/0", socket_timeout=5)
        raised: list[tuple[str, type[Exception]]] = []
        cursors: list[int] = []
        clock = 0.0

        def scanner(client: Redis) -> Callable[..., object]:
            zscan = client.zscan

            def scan(key: str, cursor: int, count: int) -> object:
                nonlocal clock
                cursors.append(cursor)
                if client is stale and raised:
                    raise AttributeError("'NoneType' object has no attribute 'redis_connection'")
                if len(cursors) == 1:
                    clock += first_page_seconds
                if failure := failures.get(len(cursors)):
                    raised.append((key, failure))
                    raise failure("member=private-token")
                return zscan(key, cursor, count=count)

            return scan

        def wait(seconds: float) -> None:
            nonlocal clock
            clock += seconds

        with (
            capture_logs() as logs,
            patch("posthog.quota_migration.QUOTA_READ_PAGE_SIZE", 2, create=True),
            patch("posthog.quota_migration.monotonic", side_effect=lambda: clock),
            patch("posthog.quota_migration.sleep", side_effect=wait) as delay,
            patch(
                "posthog.quota_migration.get_secondary_quota_redis_client",
                side_effect=[stale, replacement, replacement],
            ),
            patch.object(stale, "zscan", side_effect=scanner(stale)),
            patch.object(replacement, "zscan", side_effect=scanner(replacement)),
        ):
            if operation == "snapshot":
                secondary = snapshot_quota_stores(dict.fromkeys(keys, [])).secondary
                read = None if secondary is None else {key: sorted(tokens) for key, tokens in secondary.items()}
                assert read == (dict.fromkeys(keys, sorted(members)) if recovers else None)
            else:
                assert compare_quota_stores(keys) == recovers
        assert [failure for _key, failure in raised] == list(failures.values())
        assert [call.args[0] for call in delay.call_args_list] == expected_delays
        expected_logs = [
            {
                "event": "quota_secondary_read_retry",
                "key": key,
                "attempt": attempt,
                "error_type": failure.__name__,
                "log_level": "warning",
            }
            for attempt, (key, failure) in enumerate(raised[: len(expected_delays)], start=1)
        ]
        if recovers:
            assert cursors.count(0) == len(keys)
        else:
            assert REGISTRY.get_sample_value("billing_quota_secondary_operations_total", labels) == before + 1
            expected_logs.append(
                {
                    "event": "quota_secondary_operation_failed",
                    "operation": "snapshot",
                    "resource": "snapshot",
                    "error_type": raised[-1][1].__name__,
                    "log_level": "warning",
                }
            )
        assert logs == expected_logs

    def test_snapshot_retries_secondary_rows_synced_cutoff(self) -> None:
        cutoff = quota_redis.rows_synced_snapshot_cutoff
        secondary_calls = 0

        def flaky_cutoff(client: Redis, keys: Mapping[str, object]) -> int | None:
            nonlocal secondary_calls
            if client is self.secondary:
                secondary_calls += 1
                if secondary_calls == 1:
                    raise RedisTimeoutError("member=private-token")
            return cutoff(client, keys)

        clock = 0.0

        def wait(seconds: float) -> None:
            nonlocal clock
            clock += seconds
            # A billing clear lands while the cutoff read waits to retry.
            for at, action in (("12:00:00.5", "clear"), ("12:00:01", None)):
                traveller = time_machine.travel(f"2026-11-12T{at}Z", tick=False)
                traveller.start()
                self.addCleanup(traveller.stop)
                if action:
                    quota_redis.remove_quota_tokens(self.secondary, quota_redis.ROWS_SYNCED_LIMIT_KEY, ["cleared"])

        with (
            capture_logs() as logs,
            patch("posthog.quota_migration.monotonic", side_effect=lambda: clock),
            patch("posthog.quota_migration.sleep", side_effect=wait) as delay,
            patch(
                "posthog.quota_migration.get_secondary_quota_redis_client",
                return_value=self.secondary,
            ),
            patch("posthog.quota_migration.rows_synced_snapshot_cutoff", side_effect=flaky_cutoff),
        ):
            snapshots = snapshot_quota_stores({quota_redis.ROWS_SYNCED_LIMIT_KEY: []})
        assert secondary_calls == 2
        assert delay.call_count == 1
        assert snapshots.secondary == {quota_redis.ROWS_SYNCED_LIMIT_KEY: []}
        secondary_cutoff = snapshots.secondary_rows_synced_cutoff
        assert isinstance(secondary_cutoff, int)
        quota_redis.add_rows_synced_quota_batch(self.secondary, (("cleared", 1900000100),), secondary_cutoff)
        assert self.secondary.zscore(quota_redis.ROWS_SYNCED_LIMIT_KEY, "cleared") is None
        assert logs == [
            {
                "event": "quota_secondary_read_retry",
                "key": quota_redis.ROWS_SYNCED_LIMIT_KEY,
                "attempt": 1,
                "error_type": "TimeoutError",
                "log_level": "warning",
            }
        ]

    @parameterized.expand(
        [
            (f"{reader}_{case}", reader, mode, url, rate, copy_answers, counts)
            for reader in READERS
            for case, mode, url, rate, copy_answers, counts in [
                ("disabled", "disabled", COPY_URL, 1.0, False, {}),
                ("unknown_mode", "enabled", COPY_URL, 1.0, False, {}),
                ("shadow_at_rate_0", "shadow", COPY_URL, 0.0, False, {}),
                ("shadow_at_rate_1", "shadow", COPY_URL, 1.0, False, {"copy_success": 2, "mismatch": 2, "timed": 2}),
                ("shadow_without_copy", "shadow", None, 1.0, False, {}),
                ("live", "live", COPY_URL, 1.0, True, {"copy_success": 2}),
                ("live_without_copy", "live", None, 1.0, False, {}),
            ]
        ]
    )
    def test_reads_follow_the_mode(
        self,
        _name: str,
        reader: str,
        mode: str,
        url: str | None,
        rate: float,
        copy_answers: bool,
        counts: dict[str, float],
    ) -> None:
        self.shared.zadd(self.key, {"shared-only": 1900000000})
        self.secondary.zadd(self.key, {"copy-only": 1900000000})
        before = _read_counts(reader)
        with (
            self.settings(
                QUOTA_LIMITING_REDIS_READ_MODE=mode,
                QUOTA_LIMITING_REDIS_SHADOW_READ_RATE=rate,
                QUOTA_LIMITING_REDIS_URL=url,
            ),
            patch.object(self.secondary, "pipeline", side_effect=_reject_transactions(self.secondary)),
        ):
            limited = {token: _is_limited(reader, token) for token in ("shared-only", "copy-only")}
        assert limited == {"shared-only": not copy_answers, "copy-only": copy_answers}
        assert _changes(before, _read_counts(reader)) == counts

    @parameterized.expand(
        [
            (f"{reader}_{case}", reader, error, answers, batches)
            for reader, unavailable in [
                ("get_fresh_team_limited_resources", False),
                ("get_teams_limited_until", SecondaryQuotaStoreUnavailable),
            ]
            for case, error, answers, batches in [
                ("timeout", RedisTimeoutError("Timeout reading from socket"), [unavailable] * 2, {"node-a.test": 2}),
                ("moved", MovedError("1 node-b.test:6379"), [unavailable, True], {"node-a.test": 1, "node-b.test": 1}),
            ]
        ]
    )
    def test_cluster_copy_read_does_not_retry_commands_one_by_one(
        self,
        _name: str,
        reader: str,
        error: Exception,
        answers: list[bool | type[Exception]],
        batches: dict[str, int],
    ) -> None:
        owner = ["node-a.test"]
        nodes: dict[str, Mock] = {}

        def fail(*_args: object, **_kwargs: object) -> None:
            if isinstance(error, MovedError):
                owner[0] = "node-b.test"
            raise error

        def create_redis_node(host: str, port: int, **_kwargs: object) -> Mock:
            node = nodes.setdefault(host, Mock())
            node.execute_command.side_effect = lambda *_args: [[0, 16383, [owner[0].encode(), port, b"id"]]]
            node.parse_response.side_effect = fail if host == "node-a.test" else lambda *_args, **_kwargs: 1900000000.0
            return node

        with (
            self.settings(TEST=False, QUOTA_LIMITING_REDIS_CLUSTER_ENABLED=True, QUOTA_LIMITING_REDIS_READ_MODE="live"),
            patch.object(NodesManager, "create_redis_node", side_effect=create_redis_node),
            patch("redis.cluster.CommandsParser.initialize"),
            patch("redis.cluster.CommandsParser.get_keys", side_effect=lambda _connection, *args: [args[1]]),
        ):
            first = _answer(reader, "limited")
            _read_retry_after.clear()
            assert [first, _answer(reader, "limited")] == answers
        sent = {host: node.connection.send_packed_command.call_count for host, node in nodes.items()}
        assert {host: count for host, count in sent.items() if count} == batches
        assert sum(node.connection.send_command.call_count for node in nodes.values()) == 0

    @parameterized.expand(
        [
            ("unknown_mode", "Live", COPY_URL, False, "unknown_mode"),
            ("shadow_with_empty_url", "shadow", "", False, "missing_url"),
            ("live_with_empty_url", "live", "", False, "missing_url"),
            ("unsupported_scheme", "live", "valkeys://quota-secondary.test:6379/0", False, "invalid_url"),
            ("bad_port", "live", "rediss://user:secret@quota-secondary.test:notaport/0", False, "invalid_url"),
            ("broken_host", "shadow", "rediss://[broken", False, "invalid_url"),
            ("cluster_database_one", "live", "rediss://quota-secondary.test:6379/1", True, "invalid_url"),
            ("usable_cluster_url", "live", COPY_URL, True, None),
        ]
    )
    def test_bad_read_settings_read_shared_redis_and_log_once(
        self, _name: str, mode: str, url: str, cluster: bool, reason: str | None
    ) -> None:
        self.shared.zadd(self.key, {"shared-only": 1900000000})
        self.secondary.zadd(self.key, {"copy-only": 1900000000})
        before = _read_counts("is_team_limited")
        with (
            self.settings(
                QUOTA_LIMITING_REDIS_READ_MODE=mode,
                QUOTA_LIMITING_REDIS_SHADOW_READ_RATE=1.0,
                QUOTA_LIMITING_REDIS_URL=url,
                QUOTA_LIMITING_REDIS_CLUSTER_ENABLED=cluster,
            ),
            capture_logs() as logs,
        ):
            limited = {token: _is_limited("is_team_limited", token) for token in ("shared-only", "copy-only")}
        copy_answers = reason is None
        assert limited == {"shared-only": not copy_answers, "copy-only": copy_answers}
        assert _changes(before, _read_counts("is_team_limited")) == ({"copy_success": 2} if copy_answers else {})
        assert logs == (
            []
            if copy_answers
            else [{"event": "quota_read_mode_disabled", "mode": mode, "reason": reason, "log_level": "error"}]
        )

    @parameterized.expand(
        [
            (
                f"{reader}_{mode}",
                reader,
                operation,
                resource,
                mode,
                answer,
                RedisTimeoutError("member=private-token"),
                comparisons,
            )
            for reader, operation, resource, live_answer in [
                ("is_team_limited", "read_score", "@posthog/quota-limits/events", False),
                ("get_fresh_team_limited_resources", "read_score", "@posthog/quota-limits/", False),
                ("list_limited_team_attributes", "read_set", "@posthog/quota-limits/events", False),
                ("get_teams_limited_until", "read_score", "@posthog/quota-limits/", SecondaryQuotaStoreUnavailable),
            ]
            for mode, answer, comparisons in [
                ("live", live_answer, {}),
                ("shadow", True, {"error_timeout": 1, "error_cooldown": 1}),
            ]
        ]
        + [
            (
                f"list_limited_team_attributes_shadow_{name}",
                "list_limited_team_attributes",
                "read_set",
                "@posthog/quota-limits/events",
                "shadow",
                True,
                error,
                comparisons,
            )
            for name, error, comparisons in [
                (
                    "connection_refused",
                    RedisConnectionError("member=private-token"),
                    {"error_not_connected": 1, "error_cooldown": 1},
                ),
                (
                    "connect_timeout",
                    RedisTimeoutError("Timeout connecting to server"),
                    {"error_not_connected": 1, "error_cooldown": 1},
                ),
                ("other_error", ResponseError("member=private-token"), {"error_other": 1, "error_cooldown": 1}),
                (
                    "cluster_timeout",
                    _cluster_client_error(RedisTimeoutError("member=private-token")),
                    {"error_timeout": 1, "error_cooldown": 1},
                ),
            ]
        ]
    )
    def test_failed_copy_read_cools_down_and_leaves_writes_running(
        self,
        _name: str,
        reader: str,
        operation: str,
        resource: str,
        mode: str,
        answer: bool | type[Exception],
        error: Exception,
        comparisons: dict[str, float],
    ) -> None:
        for client in (self.shared, self.secondary):
            client.zadd(self.key, {"limited": 1900000000})
        before = _read_counts(reader)
        mode_settings = {"QUOTA_LIMITING_REDIS_READ_MODE": mode, "QUOTA_LIMITING_REDIS_SHADOW_READ_RATE": 1.0}
        with (
            self.settings(**mode_settings),
            capture_logs() as logs,
            patch("posthog.quota_migration.monotonic", return_value=100),
            patch.object(self.secondary, "zscore", side_effect=error),
            patch.object(self.secondary, "zrangebyscore", side_effect=error),
            patch.object(self.secondary, "pipeline", side_effect=error),
        ):
            assert [_answer(reader, "limited") for _ in range(2)] == [answer, answer]
            assert get_teams_limited_until([], [self.resource.value]) == {}
        assert _changes(before, _read_counts(reader)) == {"copy_failure": 1, "copy_cooldown": 1, **comparisons}
        assert logs == [
            {
                "event": "quota_secondary_operation_failed",
                "operation": operation,
                "resource": resource,
                "error_type": type(error).__name__,
                "log_level": "warning",
            }
        ]
        assert _read_retry_after == {COPY_URL: 105}
        with patch("posthog.quota_migration.monotonic", return_value=100):
            add_limited_team_tokens(self.resource, {"new": 1900000100}, self.cache)
        assert self.secondary.zscore(self.key, "new") == 1900000100
        for now, limited, copy_read in [(104.9, answer, "copy_cooldown"), (105, True, "copy_success")]:
            before = _read_counts(reader)
            with self.settings(**mode_settings), patch("posthog.quota_migration.monotonic", return_value=now):
                assert _answer(reader, "limited") == limited
            assert _changes(before, _read_counts(reader)).get(copy_read) == 1

    def test_busy_client_initialization_skips_the_copy_without_a_cooldown(self) -> None:
        for client in (self.shared, self.secondary):
            client.zadd(self.key, {"limited": 1900000000})
        busy = Mock()
        busy.acquire.return_value = False
        write_labels = {"operation": "add", "result": "busy"}
        writes_before = REGISTRY.get_sample_value("billing_quota_secondary_operations_total", write_labels) or 0
        reads_before = _read_counts("is_team_limited")
        with (
            self.settings(QUOTA_LIMITING_REDIS_READ_MODE="shadow", QUOTA_LIMITING_REDIS_SHADOW_READ_RATE=1.0),
            patch.object(quota_redis, "threading", Mock(Lock=Mock(return_value=busy))),
        ):
            add_limited_team_tokens(self.resource, {"new": 1900000100}, self.cache)
            assert is_team_limited("limited", self.resource, self.cache)
        assert self.shared.zscore(self.key, "new") == 1900000100
        assert self.secondary.zscore(self.key, "new") is None
        assert REGISTRY.get_sample_value("billing_quota_secondary_operations_total", write_labels) == writes_before + 1
        assert _changes(reads_before, _read_counts("is_team_limited")) == {"copy_busy": 1, "error_busy": 1}
        assert (_retry_after, _read_retry_after) == ({}, {})

    def test_failed_shadow_compare_counts_an_error_without_raising(self) -> None:
        self.secondary.zadd(self.key, {"limited": 1900000000})
        before = _read_counts("is_team_limited")

        def compare(_copy_score: float | None) -> bool:
            raise TypeError("member=private-token")

        with capture_logs() as logs:
            shadow_read_secondary_quota_store(
                "read_score",
                lambda client: client.zscore(self.key, "limited"),
                compare,
                function="is_team_limited",
                resource="events",
                key=self.key,
            )
        assert _changes(before, _read_counts("is_team_limited")) == {
            "copy_success": 1,
            "error_compare": 1,
            "timed": 1,
        }
        assert logs == [
            {
                "event": "quota_shadow_read_compare_failed",
                "function": "is_team_limited",
                "error_type": "TypeError",
                "log_level": "warning",
            }
        ]

    @parameterized.expand(
        [
            ("after_a_copy_read", "live", QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY, ["limited"]),
            ("after_a_copy_read_of_another_set", "live", QuotaLimitingCaches.QUOTA_LIMITING_SUSPENDED_KEY, []),
            ("after_a_shared_read", "disabled", QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY, []),
            ("after_a_shadow_read", "shadow", QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY, []),
            ("without_a_previous_read", "live", None, []),
        ]
    )
    def test_failed_copy_set_read_returns_the_last_copy_list(
        self, _name: str, primed_mode: str, primed_cache: QuotaLimitingCaches | None, expected: list[str]
    ) -> None:
        self.shared.zadd(self.key, {"shared": 1900000000})
        self.secondary.zadd(self.key, {"limited": 1900000000})
        self.secondary.zadd("@posthog/quota-limiting-suspended/events", {"suspended": 1900000000})
        if primed_cache is not None:
            with self.settings(QUOTA_LIMITING_REDIS_READ_MODE=primed_mode, QUOTA_LIMITING_REDIS_SHADOW_READ_RATE=1.0):
                list_limited_team_attributes(self.resource, primed_cache, use_cache=False)
        with (
            self.settings(QUOTA_LIMITING_REDIS_READ_MODE="live"),
            patch.object(self.secondary, "zrangebyscore", side_effect=RedisTimeoutError("member=private-token")),
        ):
            assert list_limited_team_attributes(self.resource, self.cache, use_cache=False) == expected

    def test_cached_set_shadow_reads_once_per_refresh(self) -> None:
        for client in (self.shared, self.secondary):
            client.zadd(self.key, {"limited": 1900000000})
        list_limited_team_attributes.clear_cache()
        self.addCleanup(list_limited_team_attributes.clear_cache)
        before = _read_counts("list_limited_team_attributes")
        with self.settings(QUOTA_LIMITING_REDIS_READ_MODE="shadow", QUOTA_LIMITING_REDIS_SHADOW_READ_RATE=1.0):
            answers = [list_limited_team_attributes(self.resource, self.cache, use_cache=True) for _ in range(3)]
        assert answers == [["limited"]] * 3
        assert _changes(before, _read_counts("list_limited_team_attributes")) == {
            "copy_success": 1,
            "match": 1,
            "timed": 1,
        }

    @override_settings(QUOTA_LIMITING_REDIS_URL=None)
    def test_unconfigured_secondary_preserves_shared_writes(self) -> None:
        add_limited_team_tokens(self.resource, {"new": 1900000100}, self.cache)
        assert self.shared.zscore(self.key, "new") == 1900000100
        assert self.secondary.zcard(self.key) == 0

    def test_comparison_rechecks_members_and_scores(self) -> None:
        self.shared.zadd(self.key, {"same": 10, "missing": 20, "score": 30, "in-flight": 40})
        self.secondary.zadd(self.key, {"same": 10, "extra": 20, "score": 31})

        def finish_write(_delay: float) -> None:
            self.secondary.zadd(self.key, {"in-flight": 40})

        with patch("posthog.quota_migration.sleep", side_effect=finish_write) as delay:
            assert compare_quota_stores([self.key])
        assert delay.call_count == 1
        assert QUOTA_COMPARE_MISMATCHES.labels(key=self.key)._value.get() == 3

    def test_changing_difference_does_not_count_as_persistent(self) -> None:
        self.shared.zadd(self.key, {"updating": 10})

        def update_again(_delay: float) -> None:
            self.shared.zadd(self.key, {"updating": 20})

        with patch("posthog.quota_migration.sleep", side_effect=update_again):
            assert compare_quota_stores([self.key])
        assert QUOTA_COMPARE_MISMATCHES.labels(key=self.key)._value.get() == 0

    def test_comparison_failure_keeps_previous_results(self) -> None:
        QUOTA_COMPARE_MISMATCHES.labels(key=self.key).set(7)
        QUOTA_COMPARE_LAST_SUCCESS.set(123)
        self.shared.zadd(self.key, {"missing": 10})
        with (
            capture_logs() as logs,
            patch("posthog.quota_migration.sleep"),
            patch.object(
                self.secondary, "zscan", side_effect=[(0, []), *[RedisTimeoutError("member=private-token")] * 3]
            ),
        ):
            assert not compare_quota_stores([self.key])
        retry = {"event": "quota_secondary_read_retry", "key": self.key, "error_type": "TimeoutError"}
        assert logs == [
            {**retry, "attempt": 1, "log_level": "warning"},
            {**retry, "attempt": 2, "log_level": "warning"},
            {"event": "quota_comparison_failed", "error_type": "TimeoutError", "log_level": "warning"},
        ]
        assert QUOTA_COMPARE_MISMATCHES.labels(key=self.key)._value.get() == 7
        assert QUOTA_COMPARE_LAST_SUCCESS._value.get() == 123

    @override_settings(REDIS_READER_URL="redis://shared-reader.test:6379/0")
    def test_comparison_reads_shared_replica_and_secondary_primary(self) -> None:
        reader = get_client("redis://shared-reader.test:6379/0")
        reader.flushdb()
        self.shared.zadd(self.key, {"primary-only": 10})
        with patch("posthog.quota_migration.sleep") as delay:
            assert compare_quota_stores([self.key])
        delay.assert_not_called()
        assert QUOTA_COMPARE_MISMATCHES.labels(key=self.key)._value.get() == 0

    def test_comparison_evidence_survives_celery_worker_recycling(self) -> None:
        worker = """
import os, sys
from posthog.quota_migration import QUOTA_COMPARE_MISMATCHES, QUOTA_COMPARE_LAST_SUCCESS
QUOTA_COMPARE_MISMATCHES.labels(key="@posthog/quota-limits/events").set(float(sys.argv[1]))
QUOTA_COMPARE_LAST_SUCCESS.set(float(sys.argv[2]))
print(os.getpid())
"""
        collector = """
import sys
from prometheus_client import CollectorRegistry, multiprocess
registry = CollectorRegistry()
multiprocess.MultiProcessCollector(registry)
def values():
    return {s.name: s.value for m in registry.collect() for s in m.samples}
before = values()
assert before["billing_quota_compare_mismatches"] == 7
assert before["billing_quota_compare_last_success_timestamp_seconds"] == 200
multiprocess.mark_process_dead(int(sys.argv[1]))
after = values()
assert after["billing_quota_compare_mismatches"] == 7
assert after["billing_quota_compare_last_success_timestamp_seconds"] == 200
"""
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": directory}
            subprocess.run([sys.executable, "-c", worker, "0", "100"], env=env, check=True, capture_output=True)
            newest = subprocess.run(
                [sys.executable, "-c", worker, "7", "200"], env=env, check=True, capture_output=True, text=True
            )
            result = subprocess.run(
                [sys.executable, "-c", collector, newest.stdout.strip()], env=env, capture_output=True, text=True
            )
            assert result.returncode == 0, result.stderr


@override_settings(
    REDIS_URL="redis://quota-cluster-commands:6379/0",
)
@time_machine.travel("2026-11-12T12:00:00Z", tick=False)
class TestQuotaWriteCommands(SimpleTestCase):
    def setUp(self) -> None:
        quota_redis.clear_quota_redis_clients()
        self.addCleanup(quota_redis.clear_quota_redis_clients)
        self.redis = get_client()
        self.redis.flushdb()
        self.addCleanup(self.redis.flushdb)
        self.key = f"{QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value}events"
        original_pipeline = self.redis.pipeline

        def cluster_pipeline(transaction: bool = True, shard_hint: str | None = None) -> Pipeline:
            if transaction:
                raise RedisClusterException("transactional pipelines are unsupported")
            return original_pipeline(transaction=False, shard_hint=shard_hint)

        pipeline_guard = patch.object(self.redis, "pipeline", side_effect=cluster_pipeline)
        pipeline_guard.start()
        self.addCleanup(pipeline_guard.stop)

    @parameterized.expand([(size,) for size in [0, 1, 2, 3, 7]])
    def test_bulk_writes_use_bounded_commands(self, size: int) -> None:
        stale = {f"stale-{index}": 1794571200 for index in range(size)}
        self.redis.zadd(self.key, {"expired": 1, **stale})  # type: ignore[dict-item]
        tokens = {f"team-{index}": 1794571300 + index for index in range(size)}
        with (
            patch.object(quota_redis, "QUOTA_WRITE_BATCH_SIZE", 2, create=True),
            patch.object(quota_redis, "monotonic", return_value=100, create=True),
            patch.object(self.redis, "pipeline", side_effect=AssertionError("Unexpected pipeline")),
            patch.object(self.redis, "execute_command", wraps=self.redis.execute_command) as commands,
        ):
            quota_redis.reconcile_quota_set(self.redis, self.key, iter(stale), tokens, 1794484800)
        batches = (size + 1) // 2
        expected_commands = ["ZREMRANGEBYSCORE"] + ["ZREM"] * batches
        assert [call.args[0] for call in commands.call_args_list] == expected_commands + ["ZADD"] * batches
        assert all(len(call.args) <= 6 for call in commands.call_args_list)
        actual = {token.decode(): score for token, score in self.redis.zrange(self.key, 0, -1, withscores=True)}
        assert actual == tokens

    def test_reconciliation_preserves_additions_missing_from_the_snapshot(self) -> None:
        self.redis.zadd(self.key, {"kept": 1794571200, "stale": 1794571200, "concurrent": 1794571200, "expired": 1})
        additions = {f"new-{i}": 1794571300 + i for i in range(5000)}
        stale = {f"stale-{i}": 1794571200 for i in range(5000)}
        self.redis.zadd(self.key, dict(stale.items()))

        quota_redis.reconcile_quota_set(
            self.redis,
            self.key,
            ["kept", "stale", "expired", *stale],
            {"kept": 1794571300, **additions},
            datetime(2026, 11, 12, 12, tzinfo=UTC).timestamp(),
        )

        actual = {token.decode(): score for token, score in self.redis.zrange(self.key, 0, -1, withscores=True)}
        self.assertEqual(actual, {"kept": 1794571300, "concurrent": 1794571200, **additions})
