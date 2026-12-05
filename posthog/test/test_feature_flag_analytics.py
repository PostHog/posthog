import uuid
import datetime
import concurrent.futures

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    BaseTest,
    ClickhouseTestMixin,
    QueryMatchingTest,
    _create_event,
    _create_flag_evaluations,
    flush_persons_and_events,
    snapshot_postgres_queries_context,
)
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from redis.exceptions import ConnectionError as RedisConnectionError

from posthog import redis
from posthog.constants import FlagRequestType
from posthog.errors import CHQueryErrorUnknownTable
from posthog.helpers.feature_flag_usage_insights import (
    FEATURE_FLAG_ENRICHED_INTERACTION_INSIGHT_NAME,
    FEATURE_FLAG_ENRICHED_VIEW_INSIGHT_NAME,
)
from posthog.models.instance_setting import override_instance_config
from posthog.models.team.team import Team
from posthog.tasks.tasks import (
    calculate_decide_usage,
    find_flags_with_enriched_analytics as find_flags_with_enriched_analytics_task,
)

from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.flag_analytics import (
    DJANGO_LOCAL_EVALUATION_USAGE_KEY,
    SDK_LIBRARIES,
    _enriched_flag_key_expr_sql,
    _extract_sdk_breakdown_from_redis,
    _flag_key_filter_sql,
    capture_team_decide_usage,
    capture_usage_for_all_teams,
    find_flags_with_enriched_analytics,
    get_cached_evaluations_7d_by_team,
    get_evaluations_7d_by_team,
    get_team_request_library_key,
    increment_local_evaluation_request_counts,
    increment_request_count,
    report_django_local_evaluation_usage,
)
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.feature_flags.backend.test.usage_dashboard_fixtures import create_usage_dashboard


class TestFeatureFlagAnalytics(BaseTest, QueryMatchingTest):
    maxDiff = None

    def setUp(self):
        # delete all keys in redis
        r = redis.get_client()
        for key in r.scan_iter("*"):
            r.delete(key)
        return super().setUp()

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_increment_request_count_adds_requests_to_appropriate_buckets(self):
        team_id = 3
        other_team_id = 1243

        with time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime:
            for _ in range(10):
                # 10 requests in first bucket
                increment_request_count(team_id)
            for _ in range(7):
                # 7 requests for other team
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=5))

            for _ in range(5):
                # 5 requests in second bucket
                increment_request_count(team_id)
            for _ in range(3):
                # 3 requests for other team
                increment_request_count(other_team_id)

            client = redis.get_client()

            # redis returns encoded bytes
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:{team_id}"),
                {b"165192618": b"10", b"165192619": b"5"},
            )
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:{other_team_id}"),
                {b"165192618": b"7", b"165192619": b"3"},
            )
            self.assertEqual(client.hgetall(f"posthog:decide_requests:other"), {})

    @override_settings(FLAGS_BILLING_COUNTERS_ENABLED=False)
    def test_disabled_counters_write_nothing_to_redis(self):
        increment_request_count(3)
        increment_request_count(3, 1, FlagRequestType.REMOTE_CONFIG)
        increment_local_evaluation_request_counts(3)

        self.assertEqual(list(redis.get_client().scan_iter("*")), [])

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_increment_request_count_uses_one_bucket_per_request_type(self):
        team_id = 3

        with time_machine.travel("2022-05-07 12:23:07", tick=False):
            for _ in range(4):
                increment_request_count(team_id)
            for _ in range(6):
                increment_request_count(team_id, 1, FlagRequestType.REMOTE_CONFIG)
            for _ in range(2):
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED)

            client = redis.get_client()

            # Remote config fetches are telemetry-only, so they must never leak into the
            # decide bucket that billing consumes. The literal keys are the contract with the
            # Rust service, which writes them, so a drift would leave those requests unbilled.
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:{team_id}"),
                {b"165192618": b"4"},
            )
            self.assertEqual(
                client.hgetall(f"posthog:remote_config_requests:{team_id}"),
                {b"165192618": b"6"},
            )
            self.assertEqual(
                client.hgetall(f"posthog:local_evaluation_not_modified_requests:{team_id}"),
                {b"165192618": b"2"},
            )

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_capture_team_decide_usage(self):
        mock_capture = MagicMock()
        team_id = 3
        other_team_id = 1243
        team_uuid = "team-uuid"
        other_team_uuid = "other-team-uuid"

        with (
            time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime,
            self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"),
        ):
            for _ in range(10):
                # 10 requests in first bucket
                increment_request_count(team_id)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED)
                increment_request_count(team_id, 1, FlagRequestType.REMOTE_CONFIG)
            for _ in range(7):
                # 7 requests for other team
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=5))

            for _ in range(5):
                # 5 requests in second bucket
                increment_request_count(team_id)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED)
                increment_request_count(team_id, 1, FlagRequestType.REMOTE_CONFIG)
            for _ in range(3):
                # 3 requests for other team
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=10))

            for _ in range(5):
                # 5 requests in third bucket
                increment_request_count(team_id)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED)
                increment_request_count(team_id, 1, FlagRequestType.REMOTE_CONFIG)
                increment_request_count(other_team_id)

            capture_team_decide_usage(mock_capture, team_id, team_uuid)
            # these other requests should not add duplicate counts
            capture_team_decide_usage(mock_capture, team_id, team_uuid)
            capture_team_decide_usage(mock_capture, team_id, team_uuid)
            assert mock_capture.capture.call_count == 4
            mock_capture.capture.assert_any_call(
                distinct_id=team_id,
                event="decide usage",
                properties={
                    "count": 15,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )
            mock_capture.capture.assert_any_call(
                distinct_id=team_id,
                event="local evaluation usage",
                properties={
                    "count": 15,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )
            mock_capture.capture.assert_any_call(
                distinct_id=team_id,
                event="local evaluation not modified usage",
                properties={
                    "count": 15,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )
            mock_capture.capture.assert_any_call(
                distinct_id=team_id,
                event="remote config usage",
                properties={
                    "count": 15,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )

            mock_capture.reset_mock()
            capture_team_decide_usage(mock_capture, other_team_id, other_team_uuid)
            capture_team_decide_usage(mock_capture, other_team_id, other_team_uuid)
            mock_capture.capture.assert_called_once_with(
                distinct_id=other_team_id,
                event="decide usage",
                properties={
                    "count": 10,
                    "team_id": other_team_id,
                    "team_uuid": other_team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_no_token_loses_capture_team_decide_usage_data(self):
        mock_capture = MagicMock()
        team_id = 3
        other_team_id = 1243
        team_uuid = "team-uuid"
        other_team_uuid = "other-team-uuid"

        with time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime:
            for _ in range(10):
                # 10 requests in first bucket
                increment_request_count(team_id)
            for _ in range(7):
                # 7 requests for other team
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=5))

            for _ in range(5):
                # 5 requests in second bucket
                increment_request_count(team_id)
            for _ in range(3):
                # 3 requests for other team
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=10))

            for _ in range(5):
                # 5 requests in third bucket
                increment_request_count(team_id)
                increment_request_count(other_team_id)

            capture_team_decide_usage(mock_capture, team_id, team_uuid)
            capture_team_decide_usage(mock_capture, team_id, team_uuid)
            mock_capture.capture.assert_not_called()

            client = redis.get_client()
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:{team_id}"),
                {b"165192620": b"5"},
            )

            with self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"):
                capture_team_decide_usage(mock_capture, team_id, team_uuid)
                # no data anymore to capture
                mock_capture.capture.assert_not_called()

                mock_capture.reset_mock()

                capture_team_decide_usage(mock_capture, other_team_id, other_team_uuid)
                mock_capture.capture.assert_called_once_with(
                    distinct_id=other_team_id,
                    event="decide usage",
                    properties={
                        "count": 10,
                        "team_id": other_team_id,
                        "team_uuid": other_team_uuid,
                        "max_time": 1651926190,
                        "min_time": 1651926180,
                        "token": "token",
                    },
                )

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    @patch("products.feature_flags.backend.flag_analytics.TEAM_KEY_CHECK_BATCH_SIZE", 2)
    def test_efficient_querying_of_team_decide_usage_data(self):
        mock_capture = MagicMock()
        team_id = 3901
        other_team_id = 1243
        # generate uuid
        team_uuid = uuid.uuid4()
        other_team_uuid = uuid.uuid4()

        # make sure the teams exist to query them
        Team.objects.create(id=team_id, organization=self.organization, api_token=f"token:::{team_id}", uuid=team_uuid)

        Team.objects.create(
            id=other_team_id, organization=self.organization, api_token=f"token:::{other_team_id}", uuid=other_team_uuid
        )
        local_evaluation_team_id = Team.objects.create(organization=self.organization).id
        remote_config_team_id = Team.objects.create(organization=self.organization).id
        not_modified_team_id = Team.objects.create(organization=self.organization).id

        with time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime:
            for _ in range(10):
                # 10 requests in first bucket
                increment_request_count(team_id)
            for _ in range(7):
                # 7 requests for other team
                increment_request_count(other_team_id)
            increment_request_count(local_evaluation_team_id, request_type=FlagRequestType.LOCAL_EVALUATION)
            increment_request_count(remote_config_team_id, request_type=FlagRequestType.REMOTE_CONFIG)
            increment_request_count(not_modified_team_id, request_type=FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED)

            frozen_datetime.shift(datetime.timedelta(seconds=5))

            for _ in range(5):
                # 5 requests in second bucket
                increment_request_count(team_id)
            for _ in range(3):
                # 3 requests for other team
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=10))

            for _ in range(5):
                # 5 requests in third bucket
                increment_request_count(team_id)
                increment_request_count(other_team_id)
            increment_request_count(local_evaluation_team_id, request_type=FlagRequestType.LOCAL_EVALUATION)
            increment_request_count(remote_config_team_id, request_type=FlagRequestType.REMOTE_CONFIG)
            increment_request_count(not_modified_team_id, request_type=FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED)

            with (
                self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"),
                snapshot_postgres_queries_context(self),
                patch(
                    "products.feature_flags.backend.flag_analytics.capture_team_decide_usage",
                    wraps=capture_team_decide_usage,
                ) as team_export,
            ):
                capture_usage_for_all_teams(mock_capture)

                mock_capture.capture.assert_any_call(
                    distinct_id=team_id,
                    event="decide usage",
                    properties={
                        "count": 15,
                        "team_id": team_id,
                        "team_uuid": team_uuid,
                        "max_time": 1651926190,
                        "min_time": 1651926180,
                        "token": "token",
                    },
                )

                mock_capture.capture.assert_any_call(
                    distinct_id=other_team_id,
                    event="decide usage",
                    properties={
                        "count": 10,
                        "team_id": other_team_id,
                        "team_uuid": other_team_uuid,
                        "max_time": 1651926190,
                        "min_time": 1651926180,
                        "token": "token",
                    },
                )
                exported = {
                    (call.kwargs["distinct_id"], call.kwargs["event"]) for call in mock_capture.capture.call_args_list
                }
                assert exported == {
                    (team_id, "decide usage"),
                    (other_team_id, "decide usage"),
                    (local_evaluation_team_id, "local evaluation usage"),
                    (remote_config_team_id, "remote config usage"),
                    (not_modified_team_id, "local evaluation not modified usage"),
                }
                assert mock_capture.capture.call_count == 5
                assert {call.args[1] for call in team_export.call_args_list} == {
                    team_id,
                    other_team_id,
                    local_evaluation_team_id,
                    remote_config_team_id,
                    not_modified_team_id,
                }

    def test_failed_key_check_exports_every_team_in_the_batch(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        client = MagicMock()
        client.pipeline.return_value.execute.side_effect = RedisConnectionError("Redis unavailable")

        with (
            patch("products.feature_flags.backend.flag_analytics.get_client", return_value=client),
            patch("products.feature_flags.backend.flag_analytics.capture_team_decide_usage") as team_export,
            patch("products.feature_flags.backend.flag_analytics.capture_exception") as capture_error,
        ):
            capture_usage_for_all_teams(MagicMock())

        assert {self.team.id, other_team.id} <= {call.args[1] for call in team_export.call_args_list}
        capture_error.assert_called_once()

    @pytest.mark.skip(
        reason="This works locally, but causes issues in CI because the frozen clock applies to threads as well in unrelated tests, causing timeouts."
    )
    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_no_interference_between_different_types_of_new_incoming_increments(self):
        mock_capture = MagicMock()
        team_id = 3
        other_team_id = 1243
        team_uuid = "team-uuid"

        with (
            time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime,
            self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"),
        ):
            for _ in range(10):
                # 10 requests in first bucket
                increment_request_count(team_id)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION)

            frozen_datetime.shift(datetime.timedelta(seconds=5))

            for _ in range(5):
                # 5 requests in second bucket
                increment_request_count(team_id)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION)

            frozen_datetime.shift(datetime.timedelta(seconds=10))

            for _ in range(3):
                # 3 requests in third bucket
                increment_request_count(team_id)
                increment_request_count(team_id, 1, FlagRequestType.LOCAL_EVALUATION)

            frozen_datetime.shift(datetime.timedelta(seconds=2))

            with concurrent.futures.ThreadPoolExecutor(max_workers=15) as executor:
                future_to_index = {executor.submit(increment_request_count, team_id): index for index in range(5, 10)}
                future_to_index = {
                    executor.submit(capture_team_decide_usage, mock_capture, team_id, team_uuid): index
                    for index in range(5)
                }
                future_to_index = {
                    executor.submit(
                        increment_request_count,
                        team_id,
                        1,
                        FlagRequestType.LOCAL_EVALUATION,
                    ): index
                    for index in range(10, 15)
                }

            for future in concurrent.futures.as_completed(future_to_index):
                result = future.result()
                assert result is None
                assert future.exception() is None

            mock_capture.capture.assert_any_call(
                distinct_id=team_id,
                event="decide usage",
                properties={
                    "count": 15,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )
            mock_capture.capture.assert_any_call(
                distinct_id=team_id,
                event="local evaluation usage",
                properties={
                    "count": 15,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )
            assert mock_capture.capture.call_count == 2

            client = redis.get_client()

            # check that the increments made it through
            # and no extra requests were counted
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:{team_id}"),
                {b"165192620": b"8"},
            )
            self.assertEqual(
                client.hgetall(f"posthog:local_evaluation_requests:{team_id}"),
                {b"165192620": b"8"},
            )
            self.assertEqual(client.hgetall(f"posthog:decide_requests:{other_team_id}"), {})
            self.assertEqual(client.hgetall(f"posthog:local_evaluation_requests:{other_team_id}"), {})

    @pytest.mark.skip(
        reason="This works locally, but causes issues in CI because the frozen clock applies to threads as well in unrelated tests, causing timeouts."
    )
    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_locking_works_for_capture_team_decide_usage(self):
        mock_capture = MagicMock()
        team_id = 3
        other_team_id = 1243
        team_uuid = "team-uuid"
        other_team_uuid = "other-team-uuid"

        with (
            time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime,
            self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"),
        ):
            for _ in range(10):
                # 10 requests in first bucket
                increment_request_count(team_id)
            for _ in range(7):
                # 7 requests for other team
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=5))

            for _ in range(5):
                # 5 requests in second bucket
                increment_request_count(team_id)
            for _ in range(3):
                # 3 requests for other team
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=10))

            for _ in range(5):
                # 5 requests in third bucket
                increment_request_count(team_id)
                increment_request_count(other_team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=10))

            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                future_to_index = {
                    executor.submit(capture_team_decide_usage, mock_capture, team_id, team_uuid): index
                    for index in range(5)
                }
                future_to_index = {
                    executor.submit(
                        capture_team_decide_usage,
                        mock_capture,
                        other_team_id,
                        other_team_uuid,
                    ): index
                    for index in range(5, 10)
                }

            for future in concurrent.futures.as_completed(future_to_index):
                result = future.result()
                assert result is None
                assert future.exception() is None

            mock_capture.capture.assert_any_call(
                distinct_id=team_id,
                event="decide usage",
                properties={
                    "count": 15,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )
            mock_capture.capture.assert_any_call(
                distinct_id=other_team_id,
                event="decide usage",
                properties={
                    "count": 10,
                    "team_id": other_team_id,
                    "team_uuid": other_team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )
            assert mock_capture.capture.call_count == 2

    # TODO: Figure out a way to run these tests in CI
    @pytest.mark.skip(
        reason="This works locally, but causes issues in CI because the frozen clock applies to threads as well in unrelated tests, causing timeouts."
    )
    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_locking_in_redis_doesnt_block_new_incoming_increments(self):
        mock_capture = MagicMock()
        team_id = 3
        other_team_id = 1243
        team_uuid = "team-uuid"

        with (
            time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime,
            self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"),
        ):
            for _ in range(10):
                # 10 requests in first bucket
                increment_request_count(team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=5))

            for _ in range(5):
                # 5 requests in second bucket
                increment_request_count(team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=10))

            for _ in range(3):
                # 3 requests in third bucket
                increment_request_count(team_id)

            frozen_datetime.shift(datetime.timedelta(seconds=2))

            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                future_to_index = {
                    executor.submit(capture_team_decide_usage, mock_capture, team_id, team_uuid): index
                    for index in range(5)
                }
                future_to_index = {executor.submit(increment_request_count, team_id): index for index in range(5, 10)}

            for future in concurrent.futures.as_completed(future_to_index):
                result = future.result()
                assert result is None
                assert future.exception() is None

            mock_capture.capture.assert_any_call(
                distinct_id=team_id,
                event="decide usage",
                properties={
                    "count": 15,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "max_time": 1651926190,
                    "min_time": 1651926180,
                    "token": "token",
                },
            )
            assert mock_capture.capture.call_count == 1

            client = redis.get_client()

            # check that the increments made it through
            # and no extra requests were counted
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:{team_id}"),
                {b"165192620": b"8"},
            )
            self.assertEqual(client.hgetall(f"posthog:decide_requests:{other_team_id}"), {})


class TestSdkBreakdown(BaseTest):
    def setUp(self):
        r = redis.get_client()
        for key in r.scan_iter("*"):
            r.delete(key)
        return super().setUp()

    def test_get_team_request_library_key_decide(self):
        self.assertEqual(
            get_team_request_library_key(123, FlagRequestType.DECIDE, "posthog-js"),
            "posthog:decide_requests:sdk:123:posthog-js",
        )
        self.assertEqual(
            get_team_request_library_key(456, FlagRequestType.DECIDE, "posthog-node"),
            "posthog:decide_requests:sdk:456:posthog-node",
        )

    def test_get_team_request_library_key_local_evaluation(self):
        self.assertEqual(
            get_team_request_library_key(123, FlagRequestType.LOCAL_EVALUATION, "posthog-python"),
            "posthog:local_evaluation_requests:sdk:123:posthog-python",
        )

    def test_sdk_libraries_matches_rust_library_enum(self):
        """
        Verify SDK_LIBRARIES matches Rust Library::as_str() values.

        IMPORTANT: These values must match the Rust Library enum in:
        rust/feature-flags/src/handler/types.rs

        If this test fails after adding a new SDK to Rust, update SDK_LIBRARIES
        in products/feature_flags/backend/flag_analytics.py to match.
        """
        expected_libraries = [
            "posthog-js",
            "posthog-node",
            "posthog-node-mcp",
            "posthog-edge",
            "posthog-convex",
            "posthog-python",
            "posthog-python-mcp",
            "posthog-rs-mcp",
            "posthog-go-mcp",
            "posthog-ruby-mcp",
            "posthog-php",
            "posthog-laravel",
            "posthog-ruby",
            "posthog-rails",
            "posthog-go",
            "posthog-java",
            "posthog-dotnet",
            "posthog-aspnetcore",
            "posthog-elixir",
            "posthog-rs",
            "posthog-android",
            "posthog-ios",
            "posthog-react-native",
            "posthog-flutter",
            "posthog-kmp",
            "posthog-unity",
            "posthog-godot",
            "posthog-unreal",
            "posthog-electron",
            "posthog-server",
            "other",
        ]
        self.assertEqual(SDK_LIBRARIES, expected_libraries)

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_extract_sdk_breakdown_from_redis_empty(self):
        client = redis.get_client()
        team_id = 999

        with time_machine.travel("2022-05-07 12:23:07", tick=False):
            result = _extract_sdk_breakdown_from_redis(client, team_id, FlagRequestType.DECIDE)
            self.assertEqual(result, {})

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_extract_sdk_breakdown_from_redis_with_data(self):
        client = redis.get_client()
        team_id = 888

        with time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime:
            # Set up SDK-specific data in Redis in first bucket
            time_bucket_1 = "165192618"
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-js", time_bucket_1, 100)
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-node", time_bucket_1, 50)

            # Move to second bucket - each SDK key needs 2+ buckets for extraction
            frozen_datetime.shift(datetime.timedelta(seconds=10))
            time_bucket_2 = "165192619"
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-js", time_bucket_2, 10)
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-node", time_bucket_2, 5)

            # Move time forward so bucket 2 is no longer "current"
            frozen_datetime.shift(datetime.timedelta(seconds=15))

            result = _extract_sdk_breakdown_from_redis(client, team_id, FlagRequestType.DECIDE)
            # Only bucket 1 should be extracted (bucket 2 is skipped as it's most recent)
            self.assertEqual(result, {"posthog-js": 100, "posthog-node": 50})

            # Bucket 1 should be consumed, bucket 2 should still exist
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:sdk:{team_id}:posthog-js"),
                {b"165192619": b"10"},
            )
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:sdk:{team_id}:posthog-node"),
                {b"165192619": b"5"},
            )

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_capture_team_decide_usage_includes_sdk_breakdown(self):
        mock_capture = MagicMock()
        team_id = 777
        team_uuid = "team-uuid-777"

        with (
            time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime,
            self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"),
        ):
            client = redis.get_client()

            # Set up aggregate counts in first bucket
            time_bucket_1 = "165192618"
            client.hincrby(f"posthog:decide_requests:{team_id}", time_bucket_1, 150)

            # Set up SDK-specific counts (simulating what Rust would write)
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-js", time_bucket_1, 100)
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-node", time_bucket_1, 50)

            # Move to second bucket - each key needs 2+ buckets for extraction
            frozen_datetime.shift(datetime.timedelta(seconds=10))
            time_bucket_2 = "165192619"
            client.hincrby(f"posthog:decide_requests:{team_id}", time_bucket_2, 1)
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-js", time_bucket_2, 1)
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-node", time_bucket_2, 1)

            # Move time forward so bucket 2 is no longer "current"
            frozen_datetime.shift(datetime.timedelta(seconds=15))

            capture_team_decide_usage(mock_capture, team_id, team_uuid)

            mock_capture.capture.assert_called_once_with(
                distinct_id=team_id,
                event="decide usage",
                properties={
                    "count": 150,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "min_time": 1651926180,
                    "max_time": 1651926180,
                    "token": "token",
                    "sdk_breakdown": {"posthog-js": 100, "posthog-node": 50},
                },
            )

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_capture_team_decide_usage_without_sdk_breakdown(self):
        mock_capture = MagicMock()
        team_id = 666
        team_uuid = "team-uuid-666"

        with (
            time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime,
            self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"),
        ):
            client = redis.get_client()

            # Set up only aggregate counts in first bucket (no SDK-specific data)
            time_bucket_1 = "165192618"
            client.hincrby(f"posthog:decide_requests:{team_id}", time_bucket_1, 100)

            # Move to second bucket (extraction requires 2+ buckets)
            frozen_datetime.shift(datetime.timedelta(seconds=10))
            time_bucket_2 = "165192619"
            client.hincrby(f"posthog:decide_requests:{team_id}", time_bucket_2, 1)

            frozen_datetime.shift(datetime.timedelta(seconds=15))

            capture_team_decide_usage(mock_capture, team_id, team_uuid)

            # Should NOT include sdk_breakdown when there's no SDK data
            mock_capture.capture.assert_called_once_with(
                distinct_id=team_id,
                event="decide usage",
                properties={
                    "count": 100,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "min_time": 1651926180,
                    "max_time": 1651926180,
                    "token": "token",
                },
            )

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_capture_local_evaluation_usage_includes_sdk_breakdown(self):
        mock_capture = MagicMock()
        team_id = 555
        team_uuid = "team-uuid-555"

        with (
            time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime,
            self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="token"),
        ):
            client = redis.get_client()

            # Set up data in first bucket
            time_bucket_1 = "165192618"
            client.hincrby(f"posthog:local_evaluation_requests:{team_id}", time_bucket_1, 80)
            client.hincrby(f"posthog:local_evaluation_requests:sdk:{team_id}:posthog-python", time_bucket_1, 50)
            client.hincrby(f"posthog:local_evaluation_requests:sdk:{team_id}:posthog-node", time_bucket_1, 30)

            # Move to second bucket - each key needs 2+ buckets for extraction
            frozen_datetime.shift(datetime.timedelta(seconds=10))
            time_bucket_2 = "165192619"
            client.hincrby(f"posthog:local_evaluation_requests:{team_id}", time_bucket_2, 1)
            client.hincrby(f"posthog:local_evaluation_requests:sdk:{team_id}:posthog-python", time_bucket_2, 1)
            client.hincrby(f"posthog:local_evaluation_requests:sdk:{team_id}:posthog-node", time_bucket_2, 1)

            frozen_datetime.shift(datetime.timedelta(seconds=15))

            capture_team_decide_usage(mock_capture, team_id, team_uuid)

            mock_capture.capture.assert_called_once_with(
                distinct_id=team_id,
                event="local evaluation usage",
                properties={
                    "count": 80,
                    "team_id": team_id,
                    "team_uuid": team_uuid,
                    "min_time": 1651926180,
                    "max_time": 1651926180,
                    "token": "token",
                    "sdk_breakdown": {"posthog-python": 50, "posthog-node": 30},
                },
            )

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_extract_sdk_breakdown_uses_pipelining_for_all_sdks(self):
        """
        Verify that SDK breakdown extraction works correctly with many SDKs.

        This test exercises the pipelining path by setting up data for multiple
        SDKs and verifying all are extracted and consumed correctly.
        """
        client = redis.get_client()
        team_id = 444

        with time_machine.travel("2022-05-07 12:23:07", tick=False) as frozen_datetime:
            time_bucket_1 = "165192618"

            # Set up data for multiple SDKs (simulating real-world usage)
            test_sdks = {
                "posthog-js": 1000,
                "posthog-node": 500,
                "posthog-python": 300,
                "posthog-android": 200,
                "posthog-ios": 150,
                "posthog-rs-mcp": 80,
                "posthog-go-mcp": 70,
                "posthog-ruby-mcp": 60,
                "posthog-godot": 40,
                "posthog-unreal": 30,
                "other": 50,
            }

            for sdk, count in test_sdks.items():
                client.hincrby(f"posthog:decide_requests:sdk:{team_id}:{sdk}", time_bucket_1, count)

            # Move to second bucket - extraction requires 2+ buckets
            frozen_datetime.shift(datetime.timedelta(seconds=10))
            time_bucket_2 = "165192619"

            for sdk in test_sdks:
                client.hincrby(f"posthog:decide_requests:sdk:{team_id}:{sdk}", time_bucket_2, 1)

            # Move time forward so bucket 2 is no longer "current"
            frozen_datetime.shift(datetime.timedelta(seconds=15))

            result = _extract_sdk_breakdown_from_redis(client, team_id, FlagRequestType.DECIDE)

            # Verify all SDKs were extracted with correct counts from bucket 1
            self.assertEqual(result, test_sdks)

            # Verify bucket 1 was consumed for all SDKs, bucket 2 remains
            for sdk in test_sdks:
                remaining = client.hgetall(f"posthog:decide_requests:sdk:{team_id}:{sdk}")
                self.assertEqual(remaining, {b"165192619": b"1"}, f"SDK {sdk} should only have bucket 2 remaining")

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_extract_sdk_breakdown_handles_single_bucket_gracefully(self):
        """
        Verify that SDKs with only one bucket (still being filled) are not extracted.
        """
        client = redis.get_client()
        team_id = 333

        with time_machine.travel("2022-05-07 12:23:07", tick=False):
            time_bucket = "165192618"

            # Set up data with only one bucket per SDK
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-js", time_bucket, 100)
            client.hincrby(f"posthog:decide_requests:sdk:{team_id}:posthog-node", time_bucket, 50)

            result = _extract_sdk_breakdown_from_redis(client, team_id, FlagRequestType.DECIDE)

            # Should return empty dict since there's only one bucket (still being filled)
            self.assertEqual(result, {})

            # Data should still be in Redis (not consumed)
            self.assertEqual(
                client.hgetall(f"posthog:decide_requests:sdk:{team_id}:posthog-js"),
                {b"165192618": b"100"},
            )


class TestDjangoLocalEvaluationUsage(SimpleTestCase):
    def setUp(self) -> None:
        redis.get_client().delete(DJANGO_LOCAL_EVALUATION_USAGE_KEY)

    def _count(self, *team_ids: int) -> None:
        for team_id in team_ids:
            redis.get_client().hincrby(DJANGO_LOCAL_EVALUATION_USAGE_KEY, str(team_id), 1)

    def _report(self) -> list[list[tuple[int, int]]]:
        with (
            patch.dict("os.environ", {"USAGE_INGESTION_ADDR": "localhost:1", "USAGE_INGESTION_REPORT_TEAMS": "*"}),
            patch("posthog.usage_ingestion.client.grpc.insecure_channel"),
            patch("posthog.usage_ingestion.client.service_pb2_grpc.UsageIngestionStub") as stub,
        ):
            report_django_local_evaluation_usage()
        requests = [call.args[0] for call in stub.return_value.IngestBillingUsage.call_args_list]
        for request in requests:
            for record in request.records:
                self.assertEqual(
                    (record.producer_id, record.usage_key, record.unit),
                    ("feature-flags-django", "feature_flag_local_evaluation_requests", "requests"),
                )
        return [sorted((record.team_id, record.quantity) for record in request.records) for request in requests]

    def test_reports_each_count_once(self) -> None:
        self._count(1, 1, 1, 2)

        self.assertEqual(self._report(), [[(1, 3), (2, 1)]])

        self._count(1)
        self.assertEqual(self._report(), [[(1, 1)]])
        self.assertEqual(self._report(), [])

    @patch("products.feature_flags.backend.flag_analytics.USAGE_RECORDS_PER_REQUEST", 2)
    def test_splits_records_at_the_ingestion_batch_limit(self) -> None:
        self._count(1, 2, 3)

        self.assertEqual(sorted(len(request) for request in self._report()), [1, 2])


class TestEnrichedAnalytics(BaseTest):
    def test_find_flags_with_enriched_analytics(self):
        f1 = FeatureFlag.objects.create(
            team=self.team,
            name="Beta feature",
            key="test_flag",
            created_by=self.user,
            ensure_experience_continuity=False,
        )
        f2 = FeatureFlag.objects.create(
            team=self.team,
            name="Beta feature",
            key="beta-feature",
            created_by=self.user,
            ensure_experience_continuity=True,
        )
        f3 = FeatureFlag.objects.create(
            team=self.team,
            name="Beta feature",
            key="beta-feature2",
            created_by=self.user,
        )
        f4 = FeatureFlag.objects.create(
            team=self.team,
            name="Beta feature",
            key="beta-feature3",
            created_by=self.user,
        )
        f5 = FeatureFlag.objects.create(
            team=self.team,
            name="Beta feature",
            key="beta-feature4",
            created_by=self.user,
        )

        # create usage dashboard for f1 and f3
        create_usage_dashboard(f1, self.user)
        create_usage_dashboard(f3, self.user)

        # create some enriched analytics events
        _create_event(
            team=self.team,
            distinct_id="test",
            event="$feature_view",
            properties={"feature_flag": "test_flag"},
            timestamp="2021-01-01T12:00:00Z",
        )
        _create_event(
            team=self.team,
            distinct_id="test2",
            event="$feature_view",
            properties={"feature_flag": "test_flag"},
            timestamp="2021-01-01T22:05:00Z",
        )
        # out of bounds
        _create_event(
            team=self.team,
            distinct_id="test3",
            event="$feature_view",
            properties={"feature_flag": "test_flag"},
            timestamp="2021-01-12T12:00:10Z",
        )
        # out of bounds for f5 - should not set has_enriched_analytics
        _create_event(
            team=self.team,
            distinct_id="test8",
            event="$feature_view",
            properties={"feature_flag": "beta-feature4"},
            timestamp="2021-01-12T12:00:10Z",
        )
        # different flag
        _create_event(
            team=self.team,
            distinct_id="test4",
            event="$feature_view",
            properties={"feature_flag": "beta-feature"},
            timestamp="2021-01-01T12:00:00Z",
        )
        # non-existing flag
        _create_event(
            team=self.team,
            distinct_id="test5",
            event="$feature_view",
            properties={"feature_flag": "non-existing-flag"},
            timestamp="2021-01-01T12:10:00Z",
        )
        # incorrect event
        _create_event(
            team=self.team,
            distinct_id="test6",
            event="$pageview",
            properties={"feature_flag": "beta-feature2"},
            timestamp="2021-01-01T12:20:00Z",
        )
        # incorrect property
        _create_event(
            team=self.team,
            distinct_id="test7",
            event="$feature_view",
            properties={"$$feature_flag": "beta-feature3"},
            timestamp="2021-01-01T12:30:00Z",
        )

        flush_persons_and_events()

        start = datetime.datetime(2021, 1, 1, 0, 0, 0)
        end = datetime.datetime(2021, 1, 2, 0, 0, 0)

        find_flags_with_enriched_analytics(start, end)

        f1.refresh_from_db()
        f2.refresh_from_db()
        f3.refresh_from_db()
        f4.refresh_from_db()
        f5.refresh_from_db()

        self.assertEqual(f1.has_enriched_analytics, True)
        self.assertEqual(f2.has_enriched_analytics, True)
        self.assertEqual(f3.has_enriched_analytics, False)
        self.assertEqual(f4.has_enriched_analytics, False)
        self.assertEqual(f5.has_enriched_analytics, False)

        # now try deleting a usage dashboard. It should not delete the feature flag
        assert f1.usage_dashboard is not None
        self.assertEqual(f1.usage_dashboard.name, "Generated Dashboard: test_flag Usage")
        self.assertEqual(f2.usage_dashboard, None)
        assert f3.usage_dashboard is not None
        self.assertEqual(f3.usage_dashboard.name, "Generated Dashboard: beta-feature2 Usage")
        self.assertEqual(f4.usage_dashboard, None)

        # 1 should have enriched analytics, but nothing else
        self.assertEqual(f1.usage_dashboard_has_enriched_insights, True)
        self.assertEqual(f2.usage_dashboard_has_enriched_insights, False)
        self.assertEqual(f3.usage_dashboard_has_enriched_insights, False)
        self.assertEqual(f4.usage_dashboard_has_enriched_insights, False)

        self.assertEqual(f1.usage_dashboard.tiles.count(), 4)
        self.assertEqual(f3.usage_dashboard.tiles.count(), 2)

        enriched_insights = {
            tile.insight.name: (
                {series["event"] for series in tile.insight.query["source"]["series"]},
                tile.insight.query["source"]["properties"]["values"][0]["values"][0],
            )
            for tile in f1.usage_dashboard.tiles.select_related("insight")
            if tile.insight
            and tile.insight.query
            and tile.insight.name
            in (FEATURE_FLAG_ENRICHED_VIEW_INSIGHT_NAME, FEATURE_FLAG_ENRICHED_INTERACTION_INSIGHT_NAME)
        }
        self.assertEqual(
            {
                name: (events, flag_filter["key"], flag_filter["value"])
                for name, (events, flag_filter) in enriched_insights.items()
            },
            {
                FEATURE_FLAG_ENRICHED_VIEW_INSIGHT_NAME: ({"$feature_view"}, "feature_flag", "test_flag"),
                FEATURE_FLAG_ENRICHED_INTERACTION_INSIGHT_NAME: ({"$feature_interaction"}, "feature_flag", "test_flag"),
            },
        )

        # now try deleting a usage dashboard. It should not delete the feature flag
        f1.usage_dashboard.delete()

        f1.refresh_from_db()
        self.assertEqual(f1.has_enriched_analytics, True)
        self.assertEqual(f1.usage_dashboard, None)

    def test_find_flags_with_enriched_analytics_via_feature_interaction_only(self):
        # A flag that only ever receives $feature_interaction (no $feature_view) should still be
        # detected as enriched, since the generated usage dashboard charts both events.
        flag = FeatureFlag.objects.create(
            team=self.team,
            name="Interaction only feature",
            key="interaction-only-flag",
            created_by=self.user,
        )

        _create_event(
            team=self.team,
            distinct_id="test",
            event="$feature_interaction",
            properties={"feature_flag": "interaction-only-flag"},
            timestamp="2021-01-01T12:00:00Z",
        )

        flush_persons_and_events()

        start = datetime.datetime(2021, 1, 1, 0, 0, 0)
        end = datetime.datetime(2021, 1, 2, 0, 0, 0)

        find_flags_with_enriched_analytics(start, end)

        flag.refresh_from_db()
        self.assertEqual(flag.has_enriched_analytics, True)

    @parameterized.expand([("empty_row", ()), ("non_sequence_row", 1), ("missing_team", (999999, "test_flag"))])
    def test_bad_row_does_not_stop_later_rows(self, _name: str, bad_row: object) -> None:
        flag = FeatureFlag.objects.create(team=self.team, key="test_flag", created_by=self.user)

        with patch(
            "products.feature_flags.backend.flag_analytics.sync_execute",
            return_value=[bad_row, (self.team.id, "test_flag")],
        ):
            find_flags_with_enriched_analytics(datetime.datetime(2021, 1, 1), datetime.datetime(2021, 1, 2))

        flag.refresh_from_db()
        self.assertEqual(flag.has_enriched_analytics, True)

    def test_soft_deleted_usage_dashboard_gets_enriched_insights_for_a_restore(self) -> None:
        flag = FeatureFlag.objects.create(team=self.team, key="test_flag", created_by=self.user)
        dashboard = create_usage_dashboard(flag, self.user)
        dashboard.deleted = True
        dashboard.save()

        with patch(
            "products.feature_flags.backend.flag_analytics.sync_execute", return_value=[(self.team.id, "test_flag")]
        ):
            find_flags_with_enriched_analytics(datetime.datetime(2021, 1, 1), datetime.datetime(2021, 1, 2))

        dashboard.deleted = False
        dashboard.save()
        flag.refresh_from_db()
        assert flag.usage_dashboard_has_enriched_insights


class TestFindFlagsWithEnrichedAnalyticsTask(SimpleTestCase):
    @patch("products.feature_flags.backend.flag_analytics.find_flags_with_enriched_analytics")
    def test_logs_and_captures_on_failure_without_reraising(self, mock_find_flags: MagicMock) -> None:
        mock_find_flags.side_effect = Exception("boom")

        with patch("posthog.tasks.tasks.capture_exception") as mock_capture:
            find_flags_with_enriched_analytics_task()

        mock_capture.assert_called_once()

    @patch("products.feature_flags.backend.flag_analytics.find_flags_with_enriched_analytics")
    def test_unknown_table_error_is_not_captured(self, mock_find_flags: MagicMock) -> None:
        mock_find_flags.side_effect = CHQueryErrorUnknownTable("Table default.events doesn't exist", code=60)

        with patch("posthog.tasks.tasks.capture_exception") as mock_capture:
            find_flags_with_enriched_analytics_task()

        mock_capture.assert_not_called()


class TestCrossProjectEvaluations(ClickhouseTestMixin, APIBaseTest):
    def test_returns_zero_when_no_events(self):
        counts = get_evaluations_7d_by_team("some_key", [self.team.id], from_flag_evaluations=False)
        assert counts == {self.team.id: 0}

    @parameterized.expand([("events", False, 2, 1), ("flag_evaluations", True, 1, 3)])
    def test_counts_flag_calls_by_team_from_the_selected_table(
        self, _name, from_flag_evaluations, team_count, other_team_count
    ):
        other_team = self.organization.teams.create(name="Other")
        _create_event(
            team=self.team,
            distinct_id="u1",
            event="$feature_flag_called",
            properties={"$feature_flag": "my_flag", "$feature_flag_response": True},
        )
        _create_event(
            team=self.team,
            distinct_id="u2",
            event="$feature_flag_called",
            properties={"$feature_flag": "my_flag", "$feature_flag_response": False},
        )
        _create_event(
            team=other_team,
            distinct_id="u3",
            event="$feature_flag_called",
            properties={"$feature_flag": "my_flag", "$feature_flag_response": True},
        )
        _create_event(
            team=self.team,
            distinct_id="u4",
            event="$feature_flag_called",
            properties={"$feature_flag": "unrelated", "$feature_flag_response": True},
        )
        flush_persons_and_events()

        _create_flag_evaluations(self.team.id, "my_flag")
        _create_flag_evaluations(other_team.id, "my_flag", count=3)
        _create_flag_evaluations(self.team.id, "unrelated")
        _create_flag_evaluations(
            self.team.id, "my_flag", timestamp=datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=8)
        )

        counts = get_evaluations_7d_by_team(
            "my_flag", [self.team.id, other_team.id], from_flag_evaluations=from_flag_evaluations
        )

        assert counts == {self.team.id: team_count, other_team.id: other_team_count}

    @parameterized.expand(
        [
            ("native_events_switch_on", True, True, "flag_evaluations_json"),
            ("native_events_switch_off", True, False, "flag_evaluations"),
            ("legacy_events_switch_on", False, True, "flag_evaluations"),
        ]
    )
    def test_reads_the_flag_calls_table_that_follows_the_teams_events_table(
        self, _name, native_events, reads_json, expected_table
    ):
        with (
            override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=native_events),
            override_instance_config("FLAG_EVALUATIONS_READS_JSON", reads_json),
            patch("products.feature_flags.backend.flag_analytics.sync_execute", return_value=[]) as mock_execute,
        ):
            get_evaluations_7d_by_team("my_flag", [self.team.id], from_flag_evaluations=True)

        assert f"FROM {expected_table}\n" in mock_execute.call_args.args[0]

    def test_queries_each_source_table_for_only_its_own_teams(self):
        with (
            override_instance_config("FLAG_EVALUATIONS_READS_JSON", True),
            patch(
                "products.feature_flags.backend.flag_analytics.use_new_events_schema",
                side_effect=lambda team_id: team_id == 2,
            ),
            patch(
                "products.feature_flags.backend.flag_analytics.sync_execute", return_value=[(1, 2), (2, 5)]
            ) as mock_execute,
        ):
            counts = get_evaluations_7d_by_team("my_flag", [1, 2], from_flag_evaluations=True)

        query, params = mock_execute.call_args.args
        legacy_part, json_part = query.split("UNION ALL")
        assert "FROM flag_evaluations\n" in legacy_part and "%(team_ids_0)s" in legacy_part
        assert "FROM flag_evaluations_json\n" in json_part and "%(team_ids_1)s" in json_part
        assert (params["team_ids_0"], params["team_ids_1"]) == ((1,), (2,))
        assert counts == {1: 2, 2: 5}

    def test_returns_empty_dict_when_no_team_ids(self):
        assert get_evaluations_7d_by_team("any_flag", [], from_flag_evaluations=False) == {}

    @parameterized.expand(
        [("count_query", "sync_execute"), ("column_metadata", "get_materialized_column_for_property")]
    )
    def test_returns_none_when_clickhouse_fails(self, _name, failing_call):
        with patch(
            f"products.feature_flags.backend.flag_analytics.{failing_call}",
            side_effect=RuntimeError("boom"),
        ):
            assert get_evaluations_7d_by_team("my_flag", [self.team.id, 99], from_flag_evaluations=False) is None


class TestCachedCrossProjectEvaluations(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_cached_returns_same_result_on_second_call(self):
        with patch(
            "products.feature_flags.backend.flag_analytics.sync_execute",
            return_value=[(self.team.id, 5)],
        ) as spy:
            first = get_cached_evaluations_7d_by_team("my_flag", [self.team.id], self.organization.id)
            second = get_cached_evaluations_7d_by_team("my_flag", [self.team.id], self.organization.id)

        assert first == {self.team.id: 5}
        assert second == {self.team.id: 5}
        assert spy.call_count == 1

    def test_failure_results_are_not_cached(self):
        with patch(
            "products.feature_flags.backend.flag_analytics.sync_execute",
            side_effect=[RuntimeError("boom"), [(self.team.id, 7)]],
        ) as spy:
            first = get_cached_evaluations_7d_by_team("my_flag", [self.team.id], self.organization.id)
            second = get_cached_evaluations_7d_by_team("my_flag", [self.team.id], self.organization.id)

        assert first is None
        assert second == {self.team.id: 7}
        assert spy.call_count == 2

    def test_moving_a_team_between_tables_already_in_use_misses_the_cache(self):
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY},
        )
        team_ids = [self.team.id, self.team.id + 1, self.team.id + 2]
        native_teams = {self.team.id}
        with (
            override_instance_config("FLAG_EVALUATIONS_READS_JSON", True),
            patch(
                "products.feature_flags.backend.flag_analytics.use_new_events_schema",
                side_effect=lambda team_id: team_id in native_teams,
            ),
            patch(
                "products.feature_flags.backend.flag_analytics.sync_execute",
                side_effect=[[(team_ids[1], 9)], [(team_ids[1], 7)]],
            ),
        ):
            first = get_cached_evaluations_7d_by_team("my_flag", team_ids, self.organization.id)
            native_teams.add(team_ids[1])
            second = get_cached_evaluations_7d_by_team("my_flag", team_ids, self.organization.id)

        assert first == {team_ids[0]: 0, team_ids[1]: 9, team_ids[2]: 0}
        assert second == {team_ids[0]: 0, team_ids[1]: 7, team_ids[2]: 0}

    def test_cached_returns_empty_dict_when_no_team_ids(self):
        assert get_cached_evaluations_7d_by_team("any_flag", [], self.organization.id) == {}

    def test_mode_change_does_not_serve_the_result_cached_under_the_previous_mode(self):
        _create_event(
            team=self.team,
            distinct_id="u1",
            event="$feature_flag_called",
            properties={"$feature_flag": "my_flag", "$feature_flag_response": True},
        )
        flush_persons_and_events()
        _create_flag_evaluations(self.team.id, "my_flag", count=2)
        assert get_cached_evaluations_7d_by_team("my_flag", [self.team.id], self.organization.id) == {self.team.id: 1}

        OrganizationFeatureFlagsConfig.objects.filter(organization=self.organization).update(
            flag_evaluations_mode=FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY
        )
        counts = get_cached_evaluations_7d_by_team("my_flag", [self.team.id], self.organization.id)

        assert counts == {self.team.id: 2}


class TestFlagKeyFilterSQL(SimpleTestCase):
    def test_falls_back_to_json_extract_when_not_materialized(self):
        with patch(
            "products.feature_flags.backend.flag_analytics.get_materialized_column_for_property",
            return_value=None,
        ):
            sql = _flag_key_filter_sql()
        assert "JSONExtractString(properties, '$feature_flag')" in sql

    def test_uses_escaped_materialized_column_when_available(self):
        fake_column = MagicMock()
        fake_column.name = "mat_$feature_flag"
        with patch(
            "products.feature_flags.backend.flag_analytics.get_materialized_column_for_property",
            return_value=fake_column,
        ):
            sql = _flag_key_filter_sql()
        assert "`mat_$feature_flag` = %(flag_key)s" in sql
        assert "JSONExtractString" not in sql


class TestEnrichedFlagKeyExprSQL(SimpleTestCase):
    def test_falls_back_to_json_extract_when_not_materialized(self):
        with patch(
            "products.feature_flags.backend.flag_analytics.get_materialized_column_for_property",
            return_value=None,
        ):
            sql = _enriched_flag_key_expr_sql()
        assert sql == "JSONExtractString(properties, 'feature_flag')"

    def test_uses_escaped_materialized_column_when_available(self):
        fake_column = MagicMock()
        fake_column.name = "mat_feature_flag"
        fake_column.is_nullable = False
        with patch(
            "products.feature_flags.backend.flag_analytics.get_materialized_column_for_property",
            return_value=fake_column,
        ):
            sql = _enriched_flag_key_expr_sql()
        assert sql == "`mat_feature_flag`"

    def test_coalesces_nullable_materialized_column(self):
        fake_column = MagicMock()
        fake_column.name = "mat_feature_flag"
        fake_column.is_nullable = True
        with patch(
            "products.feature_flags.backend.flag_analytics.get_materialized_column_for_property",
            return_value=fake_column,
        ):
            sql = _enriched_flag_key_expr_sql()
        assert sql == "ifNull(`mat_feature_flag`, '')"


class TestCalculateDecideUsage(SimpleTestCase):
    @patch(
        "products.feature_flags.backend.flag_analytics.capture_usage_for_all_teams",
        side_effect=ConnectionError("redis"),
    )
    @patch("posthog.tasks.tasks.get_regional_ph_client")
    def test_shuts_down_the_client_when_the_export_fails(self, get_regional_ph_client, _capture):
        with pytest.raises(ConnectionError):
            calculate_decide_usage()

        get_regional_ph_client.return_value.shutdown.assert_called_once()
