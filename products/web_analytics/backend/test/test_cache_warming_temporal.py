import gzip
import json
import uuid
import logging
from datetime import UTC, datetime, timedelta

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized
from prometheus_client import REGISTRY
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.models import Team
from posthog.models.instance_setting import override_instance_config
from posthog.storage.object_storage import ObjectStorageError
from posthog.temporal.common.registration import validate_registration

from products.web_analytics.backend.facade.temporal import TEMPORAL
from products.web_analytics.backend.temporal.cache_warming import activities
from products.web_analytics.backend.temporal.cache_warming.types import (
    EXECUTION_TIMEOUT,
    CacheWarmingInputs,
    CacheWarmingResult,
    SelectionInputs,
    SelectionResult,
    ShardInputs,
    ShardResult,
)
from products.web_analytics.backend.temporal.cache_warming.workflows import WebAnalyticsCacheWarmingWorkflow
from products.web_analytics.backend.warming import warm_pass

UNSUPPORTED_DEMAND = json.dumps({"lane": "demand", "outcome": "unsupported"}, sort_keys=True)


class _FakeObjectStorage:
    def __init__(self, undeletable: frozenset[str] = frozenset()) -> None:
        self.store: dict[str, bytes] = {}
        self.undeletable = undeletable

    def write(self, key: str, content: bytes) -> None:
        self.store[key] = content

    def read_bytes(self, key: str, *, missing_ok: bool = False) -> bytes | None:
        if key not in self.store and not missing_ok:
            raise ObjectStorageError(f"no such key {key}")
        return self.store.get(key)

    def iter_keys(self, prefix: str) -> list[str]:
        return [key for key in self.store if key.startswith(prefix)]

    def delete_objects(self, keys: list[str]) -> list[str]:
        for key in keys:
            if key not in self.undeletable:
                self.store.pop(key, None)
        return [key for key in keys if key in self.undeletable]


def _shape(team_id: int, n: int) -> dict:
    return {
        "team_id": team_id,
        "query_json": {"kind": "WebVitalsQuery", "n": n},
        "query_count": 5,
        "representative_query_count": 5,
        "normalized_query_hash": f"h{n}",
        "observed_date_froms": [],
    }


class _FakeActivities:
    def __init__(self, shard_count: int, failing_shard: int | None, select_fails: bool) -> None:
        self.shard_count = shard_count
        self.failing_shard = failing_shard
        self.select_fails = select_fails
        self.calls: list[str] = []
        self.shards: list[int] = []

    def activities(self) -> list:
        @activity.defn(name="web-analytics-cache-warming-volume-floor")
        async def floor() -> None:
            self.calls.append("floor")

        @activity.defn(name="web-analytics-cache-warming-select")
        async def select(inputs: SelectionInputs) -> SelectionResult:
            self.calls.append("select")
            if self.select_fails:
                raise ApplicationError("selection broke", non_retryable=True)
            shard_count = 0 if inputs.request.dry_run else self.shard_count
            return SelectionResult(run_key=inputs.run_key, shard_count=shard_count, shape_count=12, team_count=4)

        @activity.defn(name="web-analytics-cache-warming-shard")
        async def shard(inputs: ShardInputs) -> ShardResult:
            self.shards.append(inputs.shard_index)
            if inputs.shard_index == self.failing_shard:
                raise ApplicationError("shard broke", non_retryable=True)
            return ShardResult(
                shape_count=3,
                outcomes={"queries_warmed": 2, "queries_failed": 1},
                query_outcomes={},
                model_decisions={},
            )

        @activity.defn(name="web-analytics-cache-warming-cleanup")
        async def cleanup(run_key: str) -> None:
            self.calls.append("cleanup")

        return [floor, select, shard, cleanup]


WARMED_EVERY_SHARD = CacheWarmingResult(
    shape_count=12, team_count=4, outcomes={"queries_warmed": 8, "queries_failed": 4}
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inputs,failing_shard,select_fails,expected_calls,expected_shards,expected_result",
    [
        pytest.param(
            CacheWarmingInputs(),
            None,
            False,
            ["floor", "select", "cleanup"],
            [0, 1, 2, 3],
            WARMED_EVERY_SHARD,
            id="full",
        ),
        pytest.param(
            CacheWarmingInputs(), 1, False, ["floor", "select", "cleanup"], [0, 1, 2, 3], None, id="shard_fails"
        ),
        pytest.param(
            CacheWarmingInputs(team_ids=[2]),
            None,
            False,
            ["select", "cleanup"],
            [0, 1, 2, 3],
            WARMED_EVERY_SHARD,
            id="scoped_skips_floor",
        ),
        pytest.param(
            CacheWarmingInputs(dry_run=True),
            None,
            False,
            ["select", "cleanup"],
            [],
            CacheWarmingResult(shape_count=12, team_count=4, outcomes={}),
            id="dry_run",
        ),
        pytest.param(CacheWarmingInputs(), None, True, ["floor", "select", "cleanup"], [], None, id="selection_fails"),
        pytest.param(CacheWarmingInputs(limit=-1), None, False, [], [], None, id="negative_limit"),
        pytest.param(CacheWarmingInputs(mode="bogus"), None, False, [], [], None, id="bad_mode"),  # type: ignore[arg-type]
        pytest.param(CacheWarmingInputs(release_window_seconds=99999), None, False, [], [], None, id="window_too_wide"),
    ],
)
async def test_workflow_runs_every_shard_and_cleans_up(
    caplog: pytest.LogCaptureFixture,
    inputs: CacheWarmingInputs,
    failing_shard: int | None,
    select_fails: bool,
    expected_calls: list[str],
    expected_shards: list[int],
    expected_result: CacheWarmingResult | None,
) -> None:
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    fakes = _FakeActivities(shard_count=4, failing_shard=failing_shard, select_fails=select_fails)
    invalid_mode = str(inputs.mode) == "bogus"
    task_queue = str(uuid.uuid4())
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[WebAnalyticsCacheWarmingWorkflow],
            activities=fakes.activities(),
            workflow_runner=UnsandboxedWorkflowRunner(),
            # The payload converter rejects invalid Literal values before workflow code runs.
            workflow_failure_exception_types=[TypeError] if invalid_mode else [],
        ):
            run = env.client.execute_workflow(
                WebAnalyticsCacheWarmingWorkflow.run,
                inputs,
                id=str(uuid.uuid4()),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=1),
            )
            if expected_result is None:
                with pytest.raises(WorkflowFailureError) as raised:
                    await run
                if invalid_mode:
                    assert isinstance(raised.value.cause, ApplicationError)
                    assert raised.value.cause.type == "TypeError"
                    assert "Failed converting field mode" in raised.value.cause.message
            else:
                assert await run == expected_result
    assert fakes.calls == expected_calls
    assert sorted(fakes.shards) == expected_shards


@pytest.mark.asyncio
async def test_manual_run_starts_no_shard_attempt_after_the_execution_timeout() -> None:
    attempt_offsets: list[timedelta] = []

    @activity.defn(name="web-analytics-cache-warming-shard")
    async def stalled_shard(inputs: ShardInputs) -> ShardResult:
        info = activity.info()
        attempt_offsets.append(info.started_time - info.scheduled_time)
        raise ApplicationError("shard stalled")

    fakes = _FakeActivities(shard_count=1, failing_shard=None, select_fails=False)
    floor, select, _, cleanup = fakes.activities()
    task_queue = str(uuid.uuid4())
    slow_retry = RetryPolicy(initial_interval=timedelta(hours=4), backoff_coefficient=1.0, maximum_attempts=3)
    with patch("products.web_analytics.backend.temporal.cache_warming.workflows.SHARD_RETRY", slow_retry):
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[WebAnalyticsCacheWarmingWorkflow],
                activities=[floor, select, stalled_shard, cleanup],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                with pytest.raises(WorkflowFailureError):
                    await env.client.execute_workflow(
                        WebAnalyticsCacheWarmingWorkflow.run,
                        CacheWarmingInputs(),
                        id=str(uuid.uuid4()),
                        task_queue=task_queue,
                    )
    assert len(attempt_offsets) == 2
    assert all(offset < EXECUTION_TIMEOUT for offset in attempt_offsets)
    assert fakes.calls == ["floor", "select", "cleanup"]


def test_cleanup_deletes_its_own_run_and_expired_runs_and_raises_on_kept_files() -> None:
    now = datetime(2026, 12, 2, 12, 0, 1, tzinfo=UTC)
    own = activities.run_key_for(now, "own")
    expired = activities.run_key_for(now - timedelta(hours=9), "expired")
    running = activities.run_key_for(now - timedelta(hours=7), "running")
    storage = _FakeObjectStorage()
    with patch.object(activities, "object_storage", storage):
        for run_key in (own, expired, running):
            activities.write_run_queries(run_key, [_shape(2, 0)], shard_count=2)
        activities.delete_run_queries(own, now)
    assert sorted(storage.store) == [activities.run_queries_key(running, index) for index in range(2)]

    storage = _FakeObjectStorage(undeletable=frozenset({activities.run_queries_key(own, 0)}))
    with patch.object(activities, "object_storage", storage):
        activities.write_run_queries(own, [_shape(2, 0)], shard_count=2)
        with pytest.raises(RuntimeError):
            activities.delete_run_queries(own, now)


def test_missing_shard_fails_without_retrying() -> None:
    with patch.object(activities, "object_storage", _FakeObjectStorage()):
        with pytest.raises(ApplicationError) as raised:
            activities.read_run_queries("run", 0)
    assert raised.value.non_retryable


@pytest.mark.asyncio
async def test_shard_activity_exports_child_counters_and_stops_retries_past_the_deadline() -> None:
    inputs = ShardInputs(run_key="run", shard_index=0, mode="full", release_window_seconds=0)
    child_result = ShardResult(shape_count=2, outcomes={}, query_outcomes={UNSUPPORTED_DEMAND: 2.0}, model_decisions={})
    labels = {"lane": "demand", "outcome": "unsupported"}
    before = REGISTRY.get_sample_value("posthog_web_analytics_warming_queries_total", labels) or 0.0

    with patch.object(activities, "run_shard_in_child_process", return_value=child_result):
        await ActivityEnvironment().run(activities.warm_shard_activity, inputs)
    assert REGISTRY.get_sample_value("posthog_web_analytics_warming_queries_total", labels) == before + 2.0

    with patch.object(
        activities,
        "run_shard_in_child_process",
        side_effect=warm_pass.WarmingPassDeadlineExceeded("past the deadline"),
    ):
        with pytest.raises(ApplicationError) as raised:
            await ActivityEnvironment().run(activities.warm_shard_activity, inputs)
    assert raised.value.non_retryable
    assert raised.value.type == activities.PASS_DEADLINE_ERROR


def test_core_accepts_the_web_analytics_temporal_declaration() -> None:
    validate_registration("web_analytics", TEMPORAL)


class TestCacheWarmingActivities(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.storage = _FakeObjectStorage()
        self.even_team = Team.objects.create(id=987660, organization=self.organization, name="even")
        self.odd_team = Team.objects.create(id=987661, organization=self.organization, name="odd")

    def _select(self, **overrides) -> SelectionResult:
        inputs = SelectionInputs(run_key="run", request=CacheWarmingInputs(**overrides))
        rows = [
            (team_id, json.dumps({"kind": "WebOverviewQuery", "n": n}), 10 - n, 10 - n, n, ["-7d"])
            for n, team_id in enumerate([self.even_team.pk, self.odd_team.pk, self.even_team.pk])
        ]
        with (
            patch("products.web_analytics.backend.warming.demand_selection.sync_execute", return_value=rows),
            patch("products.web_analytics.backend.warming.demand_selection.object_storage", self.storage),
            patch.object(activities, "object_storage", self.storage),
            override_instance_config("WEB_ANALYTICS_WARMING_SHARDS", 3),
        ):
            return ActivityEnvironment().run(
                activities.select_warmable_queries_activity.__wrapped__,  # type: ignore[attr-defined]
                inputs,
            )

    def _stored_shard_team_ids(self) -> list[list[int]]:
        return [
            [shape["team_id"] for shape in json.loads(gzip.decompress(self.storage.store[key]))]
            for key in (activities.run_queries_key("run", shard_index) for shard_index in range(3))
        ]

    @parameterized.expand(
        [
            ("whole_selection", False, 0, [[987660, 987660], [987661], []]),
            ("scoped_to_a_team", True, 0, [[987660, 987660], [], []]),
            ("limited", False, 1, [[987660], [], []]),
        ]
    )
    def test_selection_stores_the_scoped_run_split_by_shard(
        self, _name: str, scope_to_even_team: bool, limit: int, expected_shard_team_ids: list[list[int]]
    ) -> None:
        result = self._select(team_ids=[self.even_team.pk] if scope_to_even_team else [], limit=limit)

        self.assertEqual(self._stored_shard_team_ids(), expected_shard_team_ids)
        self.assertEqual(result.shape_count, sum(len(shard) for shard in expected_shard_team_ids))
        self.assertEqual(result.shard_count, 3)

    def test_dry_run_stores_nothing_for_shards(self) -> None:
        result = self._select(dry_run=True)

        self.assertEqual(result.shard_count, 0)
        for shard_index in range(3):
            self.assertNotIn(activities.run_queries_key("run", shard_index), self.storage.store)

    def test_each_shard_warms_only_its_own_teams_and_reports_counter_increases(self) -> None:
        shapes = [
            _shape(team_id, n) for n, team_id in enumerate([self.even_team.pk, self.odd_team.pk, self.even_team.pk])
        ]
        with patch.object(activities, "object_storage", self.storage):
            activities.write_run_queries("run", shapes, shard_count=2)
            results = [
                activities.warm_shard(
                    ShardInputs(run_key="run", shard_index=index, mode="full", release_window_seconds=0)
                )
                for index in range(2)
            ]

        self.assertEqual([result.shape_count for result in results], [2, 1])
        self.assertEqual(
            [result.query_outcomes for result in results], [{UNSUPPORTED_DEMAND: 2.0}, {UNSUPPORTED_DEMAND: 1.0}]
        )
        self.assertEqual([result.outcomes["queries_unsupported"] for result in results], [2, 1])
