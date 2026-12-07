from datetime import UTC, datetime, timedelta
from typing import Optional

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import caches

from clickhouse_driver.errors import ServerException
from parameterized import param, parameterized

from posthog.schema import EventsNode, ExperimentMeanMetric, ExperimentMetricMathType, ExperimentQuery

from posthog.caching.redis_cluster_connection_factory import QUERY_CACHE_ALIAS
from posthog.errors import CHQueryErrorTooManyBytes, wrap_clickhouse_query_error
from posthog.event_usage import EventSource
from posthog.exceptions import ClickHouseBytesLimitExceeded, ClickHouseQueryTimeOut
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.query_cache.failures import KIND_POLICIES, RECORD_TTL, QueryFailureCache

from products.experiments.backend.hogql_queries.experiment_query_runner import ExperimentQueryRunner
from products.experiments.backend.hogql_queries.query_failure_cache import BYTE_LIMIT_FAILURE_BACKOFF
from products.experiments.backend.models.experiment import Experiment
from products.experiments.backend.test.utils import patch_calculation_key_version
from products.feature_flags.backend.models.feature_flag import FeatureFlag

_FAILED_AT = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
_PINNED_QUERY_TO = _FAILED_AT - timedelta(hours=1)


class TestExperimentQueryRunnerCacheKey(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(caches[QUERY_CACHE_ALIAS].clear)
        feature_flag = FeatureFlag.objects.create(
            name="Test flag",
            key="test-flag",
            team=self.team,
            filters={
                "groups": [{"properties": [], "rollout_percentage": None}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "name": "control", "rollout_percentage": 50},
                        {"key": "test", "name": "test", "rollout_percentage": 50},
                    ]
                },
            },
            created_by=self.user,
        )
        self.experiment = Experiment.objects.create(name="test-experiment", team=self.team, feature_flag=feature_flag)
        self.query = ExperimentQuery(
            experiment_id=self.experiment.id,
            kind="ExperimentQuery",
            metric=ExperimentMeanMetric(source=EventsNode(event="$pageview", math=ExperimentMetricMathType.TOTAL)),
        )

    @parameterized.expand(
        [
            ("as_of", {"as_of": datetime(2026, 1, 1, tzinfo=UTC)}),
            ("bypass_warehouse_access_control", {"bypass_warehouse_access_control": True}),
            ("max_execution_time", {"max_execution_time": 30}),
        ]
    )
    def test_recalculation_does_not_pair_with_a_results_request(self, _name, recalculation_kwargs):
        results_request = ExperimentQueryRunner(query=self.query, team=self.team)
        recalculation = ExperimentQueryRunner(query=self.query, team=self.team, **recalculation_kwargs)
        assert (recalculation.get_cache_key(), recalculation.single_flight_variant()) != (
            results_request.get_cache_key(),
            results_request.single_flight_variant(),
        )

    @parameterized.expand(
        [
            ("the_experiment_ends", None, datetime(2026, 1, 10, tzinfo=UTC)),
            ("the_end_date_moves", datetime(2026, 1, 10, tzinfo=UTC), datetime(2026, 1, 20, tzinfo=UTC)),
        ]
    )
    def test_an_end_date_change_changes_the_cache_key(
        self, _name: str, end_date: datetime | None, new_end_date: datetime
    ) -> None:
        Experiment.objects.filter(id=self.experiment.id).update(end_date=end_date)
        before = ExperimentQueryRunner(query=self.query, team=self.team).get_cache_key()

        Experiment.objects.filter(id=self.experiment.id).update(end_date=new_end_date)

        assert ExperimentQueryRunner(query=self.query, team=self.team).get_cache_key() != before

    def _run(
        self,
        *,
        as_of: Optional[datetime] = None,
        warming: bool = False,
    ) -> None:
        ExperimentQueryRunner(query=self.query, team=self.team, user_facing=False, as_of=as_of).run(
            execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
            analytics_props={"source": EventSource.CACHE_WARMING} if warming else None,
        )

    @parameterized.expand(
        [
            param("refused_a_day_later", refused=True),
            param("refused_for_cache_warming", warming=True, refused=True),
            param(
                "refused_for_the_same_pinned_window",
                failed_as_of=_PINNED_QUERY_TO,
                as_of=_PINNED_QUERY_TO,
                refused=True,
            ),
            param("runs_once_the_backoff_ends", wait=BYTE_LIMIT_FAILURE_BACKOFF),
            param("runs_under_key_version_1", key_version=1),
            param("runs_for_another_cuped_lookback", cuped_lookback_days=7),
            param("runs_for_an_earlier_window", as_of=_PINNED_QUERY_TO),
        ]
    )
    def test_a_byte_limit_failure_refuses_later_runs_of_a_window_that_contains_it(
        self,
        _name: str,
        *,
        refused: bool = False,
        key_version: int = 2,
        wait: timedelta = timedelta(days=1),
        failed_as_of: Optional[datetime] = None,
        as_of: Optional[datetime] = None,
        cuped_lookback_days: int = 14,
        warming: bool = False,
    ) -> None:
        Experiment.objects.filter(id=self.experiment.id).update(
            stats_config={"cuped": {"enabled": True, "lookback_days": 14}}
        )
        byte_limit = wrap_clickhouse_query_error(ServerException("Limit for bytes to read exceeded", code=307))
        with (
            patch_calculation_key_version(key_version),
            patch.object(ExperimentQueryRunner, "_calculate", autospec=True, side_effect=byte_limit) as calculate,
            time_machine.travel(_FAILED_AT, tick=False) as frozen,
        ):
            with self.assertRaises(CHQueryErrorTooManyBytes):
                self._run(as_of=failed_as_of)

            frozen.shift(wait)
            Experiment.objects.filter(id=self.experiment.id).update(
                stats_config={"cuped": {"enabled": True, "lookback_days": cuped_lookback_days}}
            )
            with self.assertRaises((CHQueryErrorTooManyBytes, ClickHouseBytesLimitExceeded)) as ctx:
                self._run(as_of=as_of, warming=warming)

        assert calculate.call_count == (1 if refused else 2)
        assert getattr(ctx.exception, "served_from_query_failure_cache", False) is refused
        if refused:
            assert isinstance(ctx.exception, ClickHouseBytesLimitExceeded)
            assert "It can run again in about 6 days." in str(ctx.exception.detail)

    @parameterized.expand(
        [("refused_for_a_window_that_covers_it", None, True), ("runs_for_an_earlier_window", _PINNED_QUERY_TO, False)]
    )
    def test_a_record_without_a_window_end_falls_back_to_its_failure_time(
        self, _name: str, as_of: Optional[datetime], refused: bool
    ) -> None:
        byte_limit = wrap_clickhouse_query_error(ServerException("Limit for bytes to read exceeded", code=307))
        with (
            patch_calculation_key_version(2),
            patch.object(ExperimentQueryRunner, "_calculate", autospec=True, side_effect=byte_limit) as calculate,
            time_machine.travel(_FAILED_AT, tick=False) as frozen,
        ):
            cache_key = ExperimentQueryRunner(query=self.query, team=self.team, user_facing=False).get_cache_key()
            QueryFailureCache(cache_key).record_failure("too_many_bytes", "Limit for bytes to read exceeded")
            frozen.shift(timedelta(hours=1))
            with self.assertRaises((CHQueryErrorTooManyBytes, ClickHouseBytesLimitExceeded)) as ctx:
                self._run(as_of=as_of)

        assert calculate.call_count == (0 if refused else 1)
        assert getattr(ctx.exception, "served_from_query_failure_cache", False) is refused

    def test_timeouts_a_day_apart_do_not_add_up_to_an_open_breaker(self) -> None:
        threshold = KIND_POLICIES["timeout"].open_threshold
        with (
            patch_calculation_key_version(2),
            patch.object(
                ExperimentQueryRunner, "_calculate", autospec=True, side_effect=ClickHouseQueryTimeOut()
            ) as calculate,
            time_machine.travel(_FAILED_AT, tick=False) as frozen,
        ):
            for _ in range(threshold):
                frozen.shift(RECORD_TTL + timedelta(seconds=1))
                with self.assertRaises(ClickHouseQueryTimeOut):
                    self._run()
            with self.assertRaises(ClickHouseQueryTimeOut) as ctx:
                self._run()

        assert calculate.call_count == threshold + 1
        assert not getattr(ctx.exception, "served_from_query_failure_cache", False)
