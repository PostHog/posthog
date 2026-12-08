import io
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

import requests
from parameterized import parameterized
from pydantic import ValidationError
from rest_framework import status

from posthog import redis
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import ClickHouseUser, Workload
from posthog.models import Team, User
from posthog.models.integration import Integration
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.scoping import team_scope
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.alerts.backend.models.alert import AlertConfiguration, Threshold
from products.alerts_platform.backend.facade import testing as platform_testing
from products.alerts_platform.backend.facade.api import (
    create_configuration,
    list_alert_destinations,
    record_outcomes,
    slot_of,
)
from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    Grouping,
    GroupingMode,
    IncidentAction,
    PlatformAlertConfigurationEdit,
    PlatformAlertOutcome,
    SourceBatchEvaluation,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import OnMissingData, PlatformAlertCheckStatus
from products.alerts_platform.backend.facade.fair_share_pool import FairSharePool, release_token, take_token
from products.metrics.backend.alerts.evaluation import (
    ABSENT_RESOLVE_AFTER,
    BATCH_POOL_KEY,
    QUERY_POOL_KEY,
    evaluate_metrics_alert_batch,
)
from products.metrics.backend.alerts.freshness import (
    CHECKPOINT_EVAL_DELAY,
    IngestionReach,
    fetch_metrics_freshness,
    fetch_partition_checkpoint,
    freshness_workload,
)
from products.metrics.backend.alerts.source_config import (
    RAISED_CAP_FLAG,
    MetricsPlatformAlertConfig,
    max_alerts_per_team,
)
from products.metrics.backend.query_counts import list_metric_query_counts
from products.metrics.backend.tests._seeder import seed_metric, truncate_metrics_tables
from products.product_analytics.backend.facade.models import Insight

_QUERY = 'sum(kafka_consumer_group_lag{group="example"})'


class TestMetricsAlertConfig(SimpleTestCase):
    @parameterized.expand(
        [
            ("threshold_without_operator", {"query": _QUERY, "condition": {"threshold": 10}}),
            ("threshold_without_value", {"query": _QUERY, "condition": {"operator": "gt"}}),
            ("present_with_threshold", {"query": _QUERY, "condition": {"kind": "present", "threshold": 1}}),
            ("empty_query", {"query": "", "condition": {"kind": "present"}}),
            ("unknown_operator", {"query": _QUERY, "condition": {"operator": ">", "threshold": 1}}),
            ("nan_threshold", {"query": _QUERY, "condition": {"operator": "gt", "threshold": float("nan")}}),
        ]
    )
    def test_a_config_that_cannot_be_evaluated_is_refused(self, _name: str, config: dict[str, object]) -> None:
        with self.assertRaises(ValidationError):
            MetricsPlatformAlertConfig.model_validate(config)


class TestMetricsAlertCreate(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("posthoganalytics.feature_enabled", return_value=True))

    def _create(self, source_config: dict[str, object], **settings: object) -> Any:
        return self.client.post(
            f"/api/projects/{self.team.id}/platform_alerts/",
            {
                "source_kind": "metrics",
                "name": "Consumer lag",
                "enabled": True,
                "source_config": source_config,
                **settings,
            },
            format="json",
        )

    @parameterized.expand([("default", {}, 1), ("every_5_minutes", {"check_interval_minutes": 5}, 5)])
    def test_a_metrics_alert_is_created_through_the_platform_api(
        self, _name: str, settings: dict[str, object], expected_interval: int
    ) -> None:
        response = self._create({"query": _QUERY, "condition": {"operator": "gt", "threshold": 1000}}, **settings)

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["source_kind"] == "metrics"
        assert response.json()["check_interval_minutes"] == expected_interval

    @parameterized.expand([("not_dividing_an_hour", 7), ("over_an_hour", 120), ("zero", 0)])
    def test_an_interval_outside_the_allowed_set_is_refused(self, _name: str, minutes: int) -> None:
        created = self._create({"query": _QUERY, "condition": {"kind": "present"}}).json()
        url = f"/api/projects/{self.team.id}/platform_alerts/{created['id']}/"

        refused_create = self._create(
            {"query": _QUERY, "condition": {"kind": "present"}}, check_interval_minutes=minutes
        )
        refused_edit = self.client.patch(url, {"check_interval_minutes": minutes}, format="json")

        assert refused_create.status_code == status.HTTP_400_BAD_REQUEST, refused_create.json()
        assert refused_create.json()["attr"] == "check_interval_minutes"
        assert refused_edit.status_code == status.HTTP_400_BAD_REQUEST, refused_edit.json()
        assert refused_edit.json()["attr"] == "check_interval_minutes"
        assert self.client.get(url).json()["check_interval_minutes"] == 1

    def test_an_edit_moves_the_alert_to_a_new_interval_and_a_later_edit_keeps_it(self) -> None:
        created = self._create({"query": _QUERY, "condition": {"kind": "present"}}).json()
        url = f"/api/projects/{self.team.id}/platform_alerts/{created['id']}/"
        with team_scope(self.team.id):
            platform_testing.set_check_interval_minutes(UUID(created["id"]), 60)
            platform_testing.set_due_at(UUID(created["id"]), timezone.now() + timedelta(minutes=50))

        moved = self.client.patch(url, {"check_interval_minutes": 5}, format="json")
        renamed = self.client.patch(url, {"name": "Consumer lag, renamed"}, format="json")

        assert moved.status_code == status.HTTP_200_OK, moved.json()
        assert datetime.fromisoformat(moved.json()["next_check_at"]) <= timezone.now() + timedelta(minutes=2)
        assert renamed.status_code == status.HTTP_200_OK, renamed.json()
        assert renamed.json()["check_interval_minutes"] == 5

    @parameterized.expand([("a_day", 1441, status.HTTP_201_CREATED), ("past_a_day", 1442, status.HTTP_400_BAD_REQUEST)])
    def test_a_metrics_alert_can_look_back_over_a_day_of_checks(self, _name: str, periods: int, expected: int) -> None:
        response = self._create(
            {"query": _QUERY, "condition": {"operator": "gt", "threshold": 1000}},
            evaluation_periods=periods,
            datapoints_to_alarm=periods,
        )

        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            ("breaching_heartbeat", "breaching", {"operator": "lt", "threshold": 1}, None, status.HTTP_201_CREATED),
            ("breaching_present", "breaching", {"kind": "present"}, None, status.HTTP_400_BAD_REQUEST),
            (
                "breaching_grouped",
                "breaching",
                {"operator": "lt", "threshold": 1},
                {"mode": "by_result_labels", "keys": ["group"]},
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "keep_last_state_grouped",
                "keep_last_state",
                {"kind": "present"},
                {"mode": "by_result_labels", "keys": ["group"]},
                status.HTTP_201_CREATED,
            ),
        ]
    )
    def test_a_missing_data_option_is_stored_only_where_the_alert_can_still_resolve(
        self,
        _name: str,
        on_missing_data: str,
        condition: dict[str, object],
        grouping: dict[str, object] | None,
        expected: int,
    ) -> None:
        settings: dict[str, object] = {"on_missing_data": on_missing_data}
        if grouping is not None:
            settings["grouping"] = grouping

        response = self._create({"query": _QUERY, "condition": condition}, **settings)

        assert response.status_code == expected, response.json()
        if expected == status.HTTP_201_CREATED:
            read = self.client.get(f"/api/projects/{self.team.id}/platform_alerts/{response.json()['id']}/")
            assert read.json()["on_missing_data"] == on_missing_data
        else:
            assert response.json()["attr"] == "on_missing_data"

    @parameterized.expand([("flag_on", True, 500), ("flag_off", False, 20), ("flag_lookup_failed", RuntimeError, 20)])
    def test_the_raised_cap_flag_decides_how_many_alerts_a_project_can_have(
        self, _name: str, raised: bool | type[Exception], expected: int
    ) -> None:
        def feature_enabled(key: str, *_args: object, **_kwargs: object) -> bool:
            if key != RAISED_CAP_FLAG:
                return True
            if isinstance(raised, bool):
                return raised
            raise raised

        self.enterContext(patch("posthoganalytics.feature_enabled", side_effect=feature_enabled))

        assert max_alerts_per_team(self.team.id) == expected

    def test_a_project_without_the_metrics_rollout_flag_cannot_create_one(self) -> None:
        self.enterContext(
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *_args, **_kwargs: key != "platform-alerts-source-metrics",
            )
        )

        response = self._create({"query": _QUERY, "condition": {"operator": "gt", "threshold": 1000}})

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert response.json()["code"] == "feature_flag_required"


class TestEvaluationTime(SimpleTestCase):
    @parameterized.expand(
        [
            ("ingestion_slightly_behind", timedelta(seconds=-30), None, timedelta(seconds=-30)),
            ("ingestion_lagging", timedelta(minutes=-20), None, timedelta(minutes=-20)),
            ("ingestion_past_the_due_time", timedelta(seconds=30), None, timedelta(0)),
            ("freshness_unknown", None, None, timedelta(0)),
            ("checkpoint_overrides_freshness", timedelta(0), timedelta(0), -CHECKPOINT_EVAL_DELAY),
            ("checkpoint_well_past_the_due_time", None, timedelta(minutes=5), timedelta(0)),
        ]
    )
    def test_a_check_reads_no_later_than_ingestion_reached(
        self,
        _name: str,
        freshness_offset: timedelta | None,
        checkpoint_offset: timedelta | None,
        expected_offset: timedelta,
    ) -> None:
        due_at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        freshness = None if freshness_offset is None else due_at + freshness_offset
        checkpoint = None if checkpoint_offset is None else due_at + checkpoint_offset

        reach = IngestionReach(checkpoint=checkpoint, newest_point=freshness)

        assert reach.evaluation_time(due_at) == due_at + expected_offset


def _vector(*series: tuple[dict[str, str], str]) -> dict[str, Any]:
    return {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [{"metric": labels, "value": [0, value]} for labels, value in series],
        },
    }


def _matrix(end: datetime, *series: tuple[dict[str, str], list[str]]) -> dict[str, Any]:
    """A range result whose values are oldest first and end at `end`, one minute apart."""
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {
                    "metric": labels,
                    "values": [
                        [(end - timedelta(minutes=len(values) - 1 - index)).timestamp(), value]
                        for index, value in enumerate(values)
                    ],
                }
                for labels, values in series
            ],
        },
    }


def _response(status_code: int, body: dict[str, Any]) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(body).encode()
    # A streamed read iterates `raw`.
    response.raw = io.BytesIO(response._content)
    return response


class TestFreshnessWorkload(SimpleTestCase):
    @parameterized.expand(
        [
            ("promql_still_on_logs_snuffle", "http://snuffle-logs:9091", Workload.LOGS),
            ("promql_on_metrics_snuffle", "http://snuffle-metrics:9091", Workload.METRICS),
        ]
    )
    def test_reads_the_cluster_promql_reads(self, _name: str, metrics_url: str, expected: Workload) -> None:
        with override_settings(SNUFFLE_APM_URL="http://snuffle-logs:9091", SNUFFLE_METRICS_URL=metrics_url):
            assert freshness_workload() == expected


class TestMetricsFreshnessRead(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        truncate_metrics_tables()

    def test_reads_only_the_teams_own_newest_point(self) -> None:
        # The query compares with ClickHouse's now(), so the points sit just behind the real clock.
        now = datetime.now(UTC).replace(microsecond=0)
        other_team = Team.objects.create(organization=self.organization)
        seed_metric(team_id=self.team.id, metric_name="lag", points=[(now - timedelta(minutes=2), 1.0)])
        seed_metric(team_id=other_team.id, metric_name="lag", points=[(now - timedelta(seconds=30), 1.0)])

        assert fetch_metrics_freshness(self.team, max_execution_time=5) == now - timedelta(minutes=2)

    def test_points_dated_ahead_cannot_rewind_the_read_to_an_older_service(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        seed_metric(
            team_id=self.team.id, metric_name="lag", service_name="decoy", points=[(now - timedelta(minutes=14), 1.0)]
        )
        seed_metric(
            team_id=self.team.id, metric_name="lag", service_name="live", points=[(now + timedelta(minutes=5), 1.0)]
        )

        freshness = fetch_metrics_freshness(self.team, max_execution_time=5)

        assert freshness is not None
        assert now - timedelta(seconds=5) <= freshness <= datetime.now(UTC)


class TestPartitionCheckpointRead(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_execute("TRUNCATE TABLE IF EXISTS metrics_kafka_metrics")

    def _deliver(self, partition: int, observed: datetime) -> None:
        sync_execute(
            "INSERT INTO metrics_kafka_metrics (_partition, _topic, max_offset, max_observed_timestamp) VALUES",
            [(partition, "clickhouse_metrics", 1, observed)],
        )

    @parameterized.expand(
        [
            ("every_partition_recent", timedelta(seconds=40)),
            ("one_partition_stalled", timedelta(minutes=6)),
            ("one_partition_stalled_for_hours", timedelta(hours=3)),
        ]
    )
    def test_reads_the_oldest_partitions_newest_capture(self, _name: str, slowest_age: timedelta) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        # A partition's older block must not lower its checkpoint.
        self._deliver(0, now - timedelta(hours=5))
        self._deliver(0, now - timedelta(seconds=10))
        self._deliver(1, now - slowest_age)

        checkpoint = fetch_partition_checkpoint(self.team, max_execution_time=5)

        assert checkpoint == now - slowest_age

    def test_has_no_checkpoint_before_any_partition_reports(self) -> None:
        assert fetch_partition_checkpoint(self.team, max_execution_time=5) is None


class TestMetricsAlertEvaluation(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        redis.get_client().delete(
            *(f"{key}:{part}" for key in (BATCH_POOL_KEY, QUERY_POOL_KEY) for part in ("inflight", "teams", "wanting"))
        )
        self.cutoff = timezone.now().replace(second=0, microsecond=0) + timedelta(minutes=5)
        self.enterContext(patch("posthoganalytics.feature_enabled", return_value=True))
        self.snuffle = MagicMock()
        self.enterContext(patch("products.metrics.backend.promql.snuffle_request", self.snuffle))
        self.freshness = self.enterContext(
            patch("products.metrics.backend.alerts.evaluation.fetch_metrics_freshness", return_value=None)
        )
        self.checkpoint = self.enterContext(
            patch("products.metrics.backend.alerts.evaluation.fetch_partition_checkpoint", return_value=None)
        )
        with team_scope(self.team.id):
            self.configuration_id = create_configuration(
                team_id=self.team.id,
                source_kind=SourceKind.METRICS,
                edit=PlatformAlertConfigurationEdit(
                    name="Consumer lag",
                    enabled=True,
                    source_config={"query": _QUERY, "condition": {"operator": "gt", "threshold": 1000}},
                    grouping=Grouping(mode=GroupingMode.BY_RESULT_LABELS, keys=("group",)),
                    schedule_restriction=None,
                    evaluation_periods=1,
                    datapoints_to_alarm=1,
                    cooldown_minutes=0,
                ),
                created_by_id=self.user.id,
            ).id
            platform_testing.set_due_at(self.configuration_id, self.due_at)

    @property
    def due_at(self) -> datetime:
        return self.cutoff - timedelta(minutes=1)

    def _evaluate_batch(self) -> SourceBatchEvaluation:
        with team_scope(self.team.id):
            return evaluate_metrics_alert_batch(self.team.id, slot_of(self.due_at, self.cutoff), self.cutoff)

    def _evaluate(self) -> PlatformAlertOutcome:
        (outcome,) = self._evaluate_batch().outcomes
        return outcome

    def _next_check(self, outcome: PlatformAlertOutcome) -> None:
        with team_scope(self.team.id):
            record_outcomes(self.team.id, [outcome], self.cutoff)
            self.cutoff += timedelta(minutes=5)
            platform_testing.set_due_at(self.configuration_id, self.due_at)

    def _kinds(self, outcome: PlatformAlertOutcome) -> dict[str, AlertEventKind]:
        return {
            json.loads(group.grouping_key)["group"]: group.kind
            for group in outcome.groups
            if group.kind != AlertEventKind.CHECK
        }

    def test_a_missing_series_holds_until_it_has_been_gone_an_hour_with_fresh_ingestion(self) -> None:
        self.freshness.return_value = self.due_at - timedelta(seconds=30)
        self.snuffle.return_value = _response(
            200, _vector(({"group": "a"}, "2000"), ({"group": "b"}, "3000"), ({"group": "c"}, "10"))
        )
        first = self._evaluate()

        assert self._kinds(first) == {"a": AlertEventKind.FIRING, "b": AlertEventKind.FIRING}
        assert self.snuffle.call_args.kwargs["data"]["time"] == str((self.due_at - timedelta(seconds=30)).timestamp())
        assert self.snuffle.call_args.kwargs["ch_user"] == ClickHouseUser.ALERTS_PLATFORM_METRICS
        # The step sizes an implicit MetricsQL rollup window, so it matches the range query's step.
        assert self.snuffle.call_args.kwargs["data"]["step"] == "60s"
        assert self.snuffle.call_args.kwargs["workload"] == Workload.METRICS

        self._next_check(first)
        self.snuffle.return_value = _response(
            200, _vector(({"group": "b"}, "NaN"), ({"group": "b"}, "10"), ({"group": "c"}, "10"))
        )
        held = self._evaluate()

        assert self._kinds(held) == {}

        self._next_check(held)
        self.cutoff += ABSENT_RESOLVE_AFTER
        with team_scope(self.team.id):
            platform_testing.set_due_at(self.configuration_id, self.due_at)
        self.snuffle.return_value = _response(200, _vector(({"group": "b"}, "NaN"), ({"group": "c"}, "10")))
        self.freshness.return_value = None

        assert self._kinds(self._evaluate()) == {}

        self.freshness.return_value = self.due_at
        resolved = self._evaluate()

        assert self._kinds(resolved) == {"a": AlertEventKind.RESOLVED}

        self._next_check(resolved)
        self.snuffle.return_value = _response(200, _vector(({"group": "c"}, "10")))
        self.freshness.return_value = self.due_at - timedelta(seconds=30)

        assert self._kinds(self._evaluate()) == {}

    def test_a_missing_series_resolves_at_once_when_every_partition_has_caught_up(self) -> None:
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "2000"), ({"group": "b"}, "2000")))
        with patch("products.metrics.backend.alerts.evaluation.record_ingestion_checkpoint_lag") as lag:
            first = self._evaluate()

        lag.assert_called_once_with(SourceKind.METRICS.value, int((self.cutoff - self.due_at).total_seconds()))
        assert self._kinds(first) == {"a": AlertEventKind.FIRING, "b": AlertEventKind.FIRING}
        assert self.snuffle.call_args.kwargs["data"]["time"] == str((self.due_at - CHECKPOINT_EVAL_DELAY).timestamp())
        assert [(count.metric_name, count.query_count) for count in list_metric_query_counts(self.team)] == [
            ("kafka_consumer_group_lag", 1)
        ]

        self._next_check(first)
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({"group": "b"}, "NaN")))

        assert self._kinds(self._evaluate()) == {"a": AlertEventKind.RESOLVED}

    def test_a_window_fires_only_once_the_condition_has_held_for_every_check_in_it(self) -> None:
        self.checkpoint.return_value = self.due_at
        read_at = self.due_at - CHECKPOINT_EVAL_DELAY
        with team_scope(self.team.id):
            platform_testing.set_evaluation_window(self.configuration_id, periods=3, datapoints=3)
        self.snuffle.return_value = _response(
            200,
            _matrix(
                read_at,
                ({"group": "held"}, ["2000", "2000", "2000"]),
                ({"group": "new"}, ["10", "10", "2000"]),
                ({"group": "gap"}, ["2000", "10", "2000"]),
            ),
        )
        first = self._evaluate()

        assert self._kinds(first) == {"held": AlertEventKind.FIRING}
        request = self.snuffle.call_args
        assert request.args[2] == "/api/v1/query_range"
        assert request.kwargs["data"]["start"] == str((read_at - timedelta(minutes=2)).timestamp())
        assert request.kwargs["data"]["end"] == str(read_at.timestamp())
        assert request.kwargs["data"]["step"] == "60s"

        self._next_check(first)
        self.checkpoint.return_value = self.due_at
        # A value with no number reaches no verdict, so the firing group must not resolve on it.
        self.snuffle.return_value = _response(
            200, _matrix(self.due_at - CHECKPOINT_EVAL_DELAY, ({"group": "held"}, ["2000", "2000", "NaN"]))
        )

        assert self._kinds(self._evaluate()) == {}

    def _heartbeat(self, *, periods: int = 1, datapoints: int = 1) -> None:
        with team_scope(self.team.id):
            platform_testing.set_enabled(self.configuration_id, False)
            self.configuration_id = create_configuration(
                team_id=self.team.id,
                source_kind=SourceKind.METRICS,
                edit=PlatformAlertConfigurationEdit(
                    name="Exporter heartbeat",
                    enabled=True,
                    source_config={"query": _QUERY, "condition": {"operator": "lt", "threshold": 1}},
                    grouping=Grouping(),
                    schedule_restriction=None,
                    evaluation_periods=periods,
                    datapoints_to_alarm=datapoints,
                    cooldown_minutes=0,
                    on_missing_data=OnMissingData.BREACHING,
                ),
                created_by_id=self.user.id,
            ).id
            platform_testing.set_due_at(self.configuration_id, self.due_at)

    def test_a_heartbeat_fires_on_an_empty_result_and_resolves_when_its_series_returns(self) -> None:
        self._heartbeat()
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector())

        fired = self._evaluate()

        assert [(group.grouping_key, group.kind) for group in fired.groups] == [("", AlertEventKind.FIRING)]

        self._next_check(fired)
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({}, "5")))

        assert [(group.grouping_key, group.kind) for group in self._evaluate().groups] == [
            ("", AlertEventKind.RESOLVED)
        ]

    def test_a_firing_series_that_stops_shows_no_data_once_and_resolves_when_it_returns_clear(self) -> None:
        with team_scope(self.team.id):
            platform_testing.set_on_missing_data(self.configuration_id, OnMissingData.NOTIFY_NO_DATA)
        with self.captureOnCommitCallbacks(execute=True):
            pagerduty = self.client.post(
                f"/api/projects/{self.team.id}/platform_alerts/{self.configuration_id}/destinations/",
                {"type": "pagerduty", "pagerduty_routing_key": "0123456789abcdef0123456789abcdef"},
                format="json",
            )
        assert pagerduty.status_code == status.HTTP_201_CREATED, pagerduty.json()
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "2000")))
        fired = self._evaluate()
        assert self._kinds(fired) == {"a": AlertEventKind.FIRING}

        self._next_check(fired)
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector())
        lost_batch = self._evaluate_batch()
        (lost,) = lost_batch.outcomes
        assert self._kinds(lost) == {"a": AlertEventKind.NO_DATA}
        assert [group.firing_episode for group in lost.groups] == [fired.groups[0].firing_episode]
        assert [dict(delivery.incident_actions) for delivery in lost_batch.deliveries] == [{}]

        # An errored configuration reads every group as ERRORED while its stored state stays no_data.
        # Each check below starts from that read, so it runs failed_without_data and failed_while_firing.
        self._next_check(lost)
        with team_scope(self.team.id):
            platform_testing.set_check_status(self.configuration_id, PlatformAlertCheckStatus.ERRORED)
        self.checkpoint.return_value = self.due_at
        still_lost = self._evaluate()
        assert still_lost.groups == ()

        self._next_check(still_lost)
        with team_scope(self.team.id):
            platform_testing.set_check_status(self.configuration_id, PlatformAlertCheckStatus.ERRORED)
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "10")))
        returned_batch = self._evaluate_batch()
        (returned,) = returned_batch.outcomes
        # An errored group recovers without a resolve notification, but its firing still ends.
        assert [(group.new_state, group.kind) for group in returned.groups] == [("not_firing", AlertEventKind.CHECK)]
        assert [dict(delivery.incident_actions) for delivery in returned_batch.deliveries] == [
            {returned.groups[0].grouping_key: IncidentAction.RESOLVE}
        ]

    def test_a_series_that_stops_for_good_shows_no_data_then_gives_up_its_slot(self) -> None:
        with team_scope(self.team.id):
            platform_testing.set_on_missing_data(self.configuration_id, OnMissingData.NO_DATA)
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "2000")))
        fired = self._evaluate()
        (key,) = [group.grouping_key for group in fired.groups]

        self._next_check(fired)
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "10")))
        resolved = self._evaluate()
        assert self._kinds(resolved) == {"a": AlertEventKind.RESOLVED}

        self._next_check(resolved)
        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector())
        lost = self._evaluate()
        assert [(group.grouping_key, group.new_state) for group in lost.groups] == [(key, "no_data")]

        self._next_check(lost)
        self.checkpoint.return_value = self.due_at
        still_lost = self._evaluate()
        assert still_lost.groups == ()

        self._next_check(still_lost)
        # Past the 24 hours the platform waits before it reaps a resting group nobody returned.
        self.cutoff += timedelta(hours=25)
        with team_scope(self.team.id):
            platform_testing.set_due_at(self.configuration_id, self.due_at)
        self.checkpoint.return_value = self.due_at
        self._next_check(self._evaluate())
        with team_scope(self.team.id):
            assert platform_testing.alert_for(self.configuration_id, grouping_key=key) is None

    @parameterized.expand(
        [
            ("missing_for_the_whole_window", [], [("", AlertEventKind.FIRING)]),
            ("healthy_before_it_stopped", [({}, ["5", "5"])], []),
        ]
    )
    def test_a_heartbeat_counts_the_earlier_steps_its_series_was_missing_from(
        self, _name: str, series: list[tuple[dict[str, str], list[str]]], expected: list[tuple[str, AlertEventKind]]
    ) -> None:
        self._heartbeat(periods=3, datapoints=3)
        self.checkpoint.return_value = self.due_at
        # Each series ends one step before the check reads, so the newest step has no series at all.
        newest_with_data = self.due_at - CHECKPOINT_EVAL_DELAY - timedelta(minutes=1)
        self.snuffle.return_value = _response(200, _matrix(newest_with_data, *series))

        assert [(group.grouping_key, group.kind) for group in self._evaluate().groups] == expected

    @parameterized.expand(
        [
            ("checkpoint_known", True, [("", AlertEventKind.FIRING)]),
            ("checkpoint_unknown", False, []),
        ]
    )
    def test_a_heartbeat_counts_earlier_gaps_only_once_ingestion_has_passed_them(
        self, _name: str, checkpoint_known: bool, expected: list[tuple[str, AlertEventKind]]
    ) -> None:
        self._heartbeat(periods=3, datapoints=2)
        if checkpoint_known:
            self.checkpoint.return_value = self.due_at
            read_at = self.due_at - CHECKPOINT_EVAL_DELAY
        else:
            self.freshness.return_value = self.due_at
            read_at = self.due_at
        # A healthy point now, and nothing at the two steps before it.
        self.snuffle.return_value = _response(200, _matrix(read_at, ({}, ["5"])))

        assert [(group.grouping_key, group.kind) for group in self._evaluate().groups] == expected

    def test_a_heartbeat_gone_an_hour_counts_its_earlier_gaps_without_a_checkpoint(self) -> None:
        self._heartbeat(periods=3, datapoints=2)
        # A firing then a recovery leave an instance that knows when the series was last seen.
        for value, kind in (("0", AlertEventKind.FIRING), ("5", AlertEventKind.RESOLVED)):
            self.freshness.return_value = self.due_at
            self.snuffle.return_value = _response(200, _matrix(self.due_at, ({}, [value] * 3)))
            outcome = self._evaluate()
            assert [(group.grouping_key, group.kind) for group in outcome.groups] == [("", kind)]
            self._next_check(outcome)

        self.cutoff += ABSENT_RESOLVE_AFTER
        with team_scope(self.team.id):
            platform_testing.set_due_at(self.configuration_id, self.due_at)
        self.freshness.return_value = self.due_at
        self.snuffle.return_value = _response(200, _matrix(self.due_at))

        assert [(group.grouping_key, group.kind) for group in self._evaluate().groups] == [("", AlertEventKind.FIRING)]

    def test_a_response_over_the_size_budget_records_a_failure(self) -> None:
        self.enterContext(patch("products.metrics.backend.alerts.evaluation.MAX_RESPONSE_BYTES", 1_000))
        self.snuffle.return_value = _response(200, _vector(*(({"group": str(index)}, "2000") for index in range(50))))

        outcome = self._evaluate()

        assert outcome.failure is not None
        assert "more than" in (outcome.error_message or "")
        assert self.snuffle.call_args.kwargs["stream"] is True

    def test_a_group_missing_now_keeps_its_earlier_breaches(self) -> None:
        self.checkpoint.return_value = self.due_at
        with team_scope(self.team.id):
            platform_testing.set_evaluation_window(self.configuration_id, periods=3, datapoints=2)
        self.snuffle.return_value = _response(
            200, _matrix(self.due_at - CHECKPOINT_EVAL_DELAY, ({"group": "a"}, ["2000", "2000", "2000"]))
        )
        first = self._evaluate()

        assert self._kinds(first) == {"a": AlertEventKind.FIRING}

        self._next_check(first)
        self.checkpoint.return_value = self.due_at
        read_at = self.due_at - CHECKPOINT_EVAL_DELAY
        # Two of the last three checks breached, so the group stays firing though it is missing now.
        self.snuffle.return_value = _response(
            200,
            {
                "status": "success",
                "data": {
                    "resultType": "matrix",
                    "result": [
                        {
                            "metric": {"group": "a"},
                            "values": [
                                [(read_at - timedelta(minutes=2)).timestamp(), "2000"],
                                [(read_at - timedelta(minutes=1)).timestamp(), "2000"],
                            ],
                        }
                    ],
                },
            },
        )

        assert self._kinds(self._evaluate()) == {}

    def test_a_check_behind_its_last_read_waits_until_ingestion_passes_it(self) -> None:
        self.freshness.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "2000")))
        first = self._evaluate()

        assert self._kinds(first) == {"a": AlertEventKind.FIRING}

        last_read = self.due_at
        self._next_check(first)
        self.checkpoint.return_value = last_read + CHECKPOINT_EVAL_DELAY - timedelta(seconds=15)
        deferred = self._evaluate_batch()

        assert (deferred.outcomes, deferred.omitted) == ((), 1)

        self.checkpoint.return_value = self.due_at
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "10")))

        assert self._kinds(self._evaluate()) == {"a": AlertEventKind.RESOLVED}
        assert self.snuffle.call_args.kwargs["data"]["time"] == str((self.due_at - CHECKPOINT_EVAL_DELAY).timestamp())

    def test_a_firing_held_back_by_a_mute_is_not_announced_on_a_value_with_no_number(self) -> None:
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "2000")))
        first = self._evaluate()
        self._next_check(first)
        # The state a mute leaves: firing, with the announcement still owed.
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE alerts_platformalert SET last_notified_at = NULL WHERE configuration_id = %s",
                [str(self.configuration_id)],
            )
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "NaN")))

        assert self._kinds(self._evaluate()) == {}

    def test_each_check_in_a_parallel_batch_gets_its_own_query_result(self) -> None:
        queries = {"single": "sum(up)", "rejected": "sum(rate(broken"}
        with team_scope(self.team.id):
            ids = {
                name: create_configuration(
                    team_id=self.team.id,
                    source_kind=SourceKind.METRICS,
                    edit=PlatformAlertConfigurationEdit(
                        name=name,
                        enabled=True,
                        source_config={"query": query, "condition": {"operator": "gt", "threshold": 1}},
                        grouping=Grouping(mode=GroupingMode.SINGLE, keys=()),
                        schedule_restriction=None,
                        evaluation_periods=1,
                        datapoints_to_alarm=1,
                        cooldown_minutes=0,
                    ),
                    created_by_id=self.user.id,
                ).id
                for name, query in queries.items()
            }
            for configuration_id in ids.values():
                platform_testing.set_due_at(configuration_id, self.due_at)
        responses = {
            _QUERY: lambda: _response(200, _vector(({"group": "a"}, "2000"), ({"group": "b"}, "10"))),
            queries["single"]: lambda: _response(200, _vector(({"job": "api"}, "5"))),
            queries["rejected"]: lambda: _response(400, {"status": "error", "error": "parse error"}),
        }
        # Threads call Snuffle in any order, so each response follows the query it answers.
        self.snuffle.side_effect = lambda *args, **kwargs: responses[kwargs["data"]["query"]]()

        outcomes = {str(outcome.configuration_id): outcome for outcome in self._evaluate_batch().outcomes}

        assert self._kinds(outcomes[str(self.configuration_id)]) == {"a": AlertEventKind.FIRING}
        assert outcomes[str(ids["single"])].failure is None
        assert [group.kind for group in outcomes[str(ids["single"])].groups] == [AlertEventKind.FIRING]
        assert outcomes[str(ids["rejected"])].failure is not None

    def test_team_missing_counts_skipped(self) -> None:
        # Deleting the team would cascade its configurations, leaving no check due, so the read misses instead.
        with team_scope(self.team.id):
            second_id = create_configuration(
                team_id=self.team.id,
                source_kind=SourceKind.METRICS,
                edit=PlatformAlertConfigurationEdit(
                    name="Second",
                    enabled=True,
                    source_config={"query": _QUERY, "condition": {"operator": "gt", "threshold": 1}},
                    grouping=Grouping(mode=GroupingMode.SINGLE, keys=()),
                    schedule_restriction=None,
                    evaluation_periods=1,
                    datapoints_to_alarm=1,
                    cooldown_minutes=0,
                ),
                created_by_id=self.user.id,
            ).id
            platform_testing.set_due_at(second_id, self.due_at)

        with (
            patch("products.metrics.backend.alerts.evaluation.Team") as team_model,
            patch("products.metrics.backend.alerts.evaluation.increment_checks_skipped") as skipped,
        ):
            team_model.objects.filter.return_value.first.return_value = None
            evaluation = self._evaluate_batch()

        assert (evaluation.outcomes, self.snuffle.call_count) == ((), 0)
        assert [call.args for call in skipped.call_args_list] == [("metrics", "team_missing")] * 2

    @parameterized.expand([("batch_pool", BATCH_POOL_KEY), ("query_pool", QUERY_POOL_KEY)])
    @override_settings(ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_BATCHES=1, ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_QUERIES=1)
    def test_a_batch_a_full_pool_turns_away_stays_due_for_a_later_tick(self, _name: str, key: str) -> None:
        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "2000")))
        pool = FairSharePool(key=key, limit=1, lease_seconds=60)
        other_team = take_token(pool, self.team.id + 1)
        assert other_team is not None
        with patch("products.metrics.backend.alerts.evaluation.FIRST_TOKEN_WAIT_SECONDS", 0):
            deferred = self._evaluate_batch()
        release_token(pool, other_team)

        assert (deferred.outcomes, deferred.omitted, self.snuffle.call_count) == ((), 1, 0)
        assert self._kinds(self._evaluate()) == {"a": AlertEventKind.FIRING}
        assert self._kinds(self._evaluate()) == {"a": AlertEventKind.FIRING}

    @parameterized.expand(
        [
            ("rejected_query_counts_toward_broken", _response(400, {"status": "error", "error": "parse error"}), 1),
            ("backend_failure_is_transient", _response(503, {"status": "error"}), 0),
            ("timeout_is_transient", requests.Timeout(), 0),
            (
                "deadline_counts_toward_broken",
                _response(422, {"status": "error", "error": "context deadline exceeded"}),
                1,
            ),
            (
                "label_value_in_a_422_counts_toward_broken",
                _response(422, {"status": "error", "error": 'duplicate series {reason="connection refused"}'}),
                1,
            ),
            (
                "too_many_series_counts_toward_broken",
                _response(200, _vector(*(({"group": str(index)}, "1") for index in range(1001)))),
                1,
            ),
        ]
    )
    def test_a_failed_query_records_a_failure(
        self, _name: str, result: requests.Response | Exception, consecutive_failures: int
    ) -> None:
        if isinstance(result, Exception):
            self.snuffle.side_effect = result
        else:
            self.snuffle.return_value = result

        outcome = self._evaluate()

        assert outcome.failure is not None
        assert (outcome.configuration_id, outcome.consecutive_failures) == (
            UUID(str(self.configuration_id)),
            consecutive_failures,
        )

    def test_destinations_are_alert_destination_rows_that_the_firing_reaches(self) -> None:
        workspace = Integration.objects.create(team=self.team, kind="slack", config={}, sensitive_config={})
        destinations_url = f"/api/projects/{self.team.id}/platform_alerts/{self.configuration_id}/destinations/"
        slack = self.client.post(
            destinations_url,
            {
                "type": "slack",
                "slack_workspace_id": workspace.id,
                "slack_channel_id": "C123",
                "webhook_url": "https://example.com/hooks/secret-token",
            },
            format="json",
        )
        with self.captureOnCommitCallbacks(execute=True):
            pagerduty = self.client.post(
                destinations_url,
                {"type": "pagerduty", "pagerduty_routing_key": "0123456789abcdef0123456789abcdef"},
                format="json",
                HTTP_REFERER="https://[",
            )
        assert slack.status_code == pagerduty.status_code == status.HTTP_201_CREATED, (slack.json(), pagerduty.json())
        assert (slack.json()["event_kinds"], pagerduty.json()["event_kinds"]) == (
            ["firing", "resolved", "errored", "broken"],
            ["firing", "resolved"],
        )
        listed = self.client.get(destinations_url).json()
        assert [d["id"] for d in listed] == [slack.json()["id"], pagerduty.json()["id"]]
        with team_scope(self.team.id):
            stored = list_alert_destinations(team_id=self.team.id, configuration_id=self.configuration_id)
        assert [sorted(d.data) for d in stored] == [
            ["slack_channel_id", "slack_workspace_id", "type"],
            ["pagerduty_region", "pagerduty_routing_key", "pagerduty_severity", "type"],
        ]

        self.snuffle.return_value = _response(200, _vector(({"group": "a"}, "2000")))
        (delivery,) = self._evaluate_batch().deliveries
        assert delivery.sends_messages
        assert list(delivery.incident_actions.values()) == [IncidentAction.TRIGGER]

        removed = self.client.post(
            f"{destinations_url}delete/", {"destination_ids": [slack.json()["id"]]}, format="json"
        )
        assert removed.status_code == status.HTTP_204_NO_CONTENT
        assert [d["type"] for d in self.client.get(destinations_url).json()] == ["pagerduty"]
        deleted = self.client.delete(f"/api/projects/{self.team.id}/platform_alerts/{self.configuration_id}/")
        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        with team_scope(self.team.id):
            assert list_alert_destinations(team_id=self.team.id, configuration_id=self.configuration_id) == ()


class TestMetricsInsightAlertOwnership(APIBaseTest):
    def _disabled_alert_of_a_former_member(self) -> AlertConfiguration:
        former_member = User.objects.create_user(email="former-member@example.com", first_name="", password=None)
        insight = Insight.objects.create(
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS value"},
        )
        threshold = Threshold.objects.create(
            team=self.team, insight=insight, configuration={"type": "absolute", "bounds": {"upper": 100.0}}
        )
        return AlertConfiguration.objects.create(
            team=self.team,
            insight=insight,
            threshold=threshold,
            created_by=former_member,
            enabled=False,
            calculation_interval="daily",
            config={"type": "HogQLAlertConfig", "evaluation": "last_row"},
            condition={"type": "absolute_value"},
        )

    @parameterized.expand([False, True])
    def test_take_ownership_checks_token_scope_on_locked_insight(self, has_metrics_scope: bool) -> None:
        alert = self._disabled_alert_of_a_former_member()
        previous_owner = alert.created_by
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="transfer",
            user=self.user,
            secure_value=hash_key_value(token),
            scopes=["alert:write", "metrics:read"] if has_metrics_scope else ["alert:write"],
        )
        self.client.logout()
        edited = False

        def edit_before_recipient_lookup(execute: Callable, sql: str, params: Any, many: bool, context: dict) -> Any:
            nonlocal edited
            if not edited and '"posthog_user"."uuid" =' in sql:
                edited = True
                type(alert.insight).objects.filter(pk=alert.insight_id).update(
                    query={"kind": "MetricsQuery", "clauses": [{"name": "a", "metricName": "queue.depth"}]}
                )
                AlertConfiguration.objects.filter(pk=alert.pk).update(config={"type": "MetricsAlertConfig"})
            return execute(sql, params, many, context)

        with (
            connection.execute_wrapper(edit_before_recipient_lookup),
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch(
                "products.metrics.backend.hogql_queries.metrics_query_runner.posthog_feature_flag_enabled",
                return_value=True,
            ),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/alerts/{alert.id}/take_ownership/",
                {},
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )

        assert edited
        assert response.status_code == (status.HTTP_200_OK if has_metrics_scope else status.HTTP_403_FORBIDDEN), (
            response.content
        )
        if not has_metrics_scope:
            assert response.json()["detail"] == "API key missing required scope 'metrics:read'"
        alert.refresh_from_db()
        assert alert.created_by == (self.user if has_metrics_scope else previous_owner)
        assert alert.enabled is has_metrics_scope
