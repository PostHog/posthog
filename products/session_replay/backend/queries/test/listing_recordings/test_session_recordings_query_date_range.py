from datetime import UTC, datetime

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import override_settings

from parameterized import parameterized

from posthog.schema import (
    DateRange,
    HogQLPropertyFilter,
    HogQLQueryModifiers,
    PropertyOperator,
    RecordingsQuery,
    SessionPropertyFilter,
    SessionTableVersion,
)

from posthog.models.utils import uuid7

from products.session_replay.backend.queries.recordings_query_runner import RecordingsQueryRunner
from products.session_replay.backend.queries.session_recording_list_from_query import SessionRecordingListFromQuery
from products.session_replay.backend.queries.sub_queries.base_query import SessionRecordingsQueryDateRange


@time_machine.travel("2021-01-01T13:46:23", tick=False)
class TestSessionRecordingsQueryDateRange(APIBaseTest):
    @parameterized.expand(
        [
            (
                "relative_dates",
                "-3d",
                "-24h",
                datetime(2020, 12, 29, 0, 0, 0, 0, UTC),
                datetime(2020, 12, 31, 13, 46, 23, tzinfo=UTC),
            ),
            (
                "date_only_strings_get_start_and_end_of_day",
                "2020-12-29",
                "2021-01-01",
                datetime(2020, 12, 29, 0, 0, 0, 0, UTC),
                datetime(2021, 1, 1, 23, 59, 59, 999999, UTC),
            ),
            (
                "datetime_strings_preserve_exact_time",
                "2020-12-29T12:23:45Z",
                "2021-01-01T13:34:42Z",
                datetime(2020, 12, 29, 12, 23, 45, tzinfo=UTC),
                datetime(2021, 1, 1, 13, 34, 42, tzinfo=UTC),
            ),
            (
                "missing_date_from_defaults_to_7_days_ago",
                None,
                "2021-01-01T13:34:42Z",
                datetime(2020, 12, 25, 0, 0, 0, 0, UTC),
                datetime(2021, 1, 1, 13, 34, 42, tzinfo=UTC),
            ),
            (
                "missing_date_to_defaults_to_now",
                "2021-01-01T11:34:42Z",
                None,
                datetime(2021, 1, 1, 11, 34, 42, tzinfo=UTC),
                datetime(2021, 1, 1, 13, 46, 23, tzinfo=UTC),
            ),
        ]
    )
    def test_date_range_parsing(
        self,
        _name: str,
        input_date_from: str | None,
        input_date_to: str | None,
        expected_date_from: datetime,
        expected_date_to: datetime,
    ) -> None:
        query_date_range = SessionRecordingsQueryDateRange(
            date_range=DateRange(date_from=input_date_from, date_to=input_date_to, explicitDate=True),
            team=self.team,
            interval=None,
            now=datetime.now(UTC),
        )

        assert query_date_range.date_from() == expected_date_from
        assert query_date_range.date_to() == expected_date_to


@time_machine.travel("2026-11-13T12:00:00", tick=False)
class TestReplaySessionsTableVersion(APIBaseTest):
    @parameterized.expand(
        [
            ("recent_range_in_a_covered_region", {"date_from": "-7d"}, "US", None, None, {}, SessionTableVersion.V3),
            ("last_30_days_in_a_covered_region", {"date_from": "-30d"}, "US", None, None, {}, SessionTableVersion.V3),
            ("range_longer_than_30_days", {"date_from": "-60d"}, "US", None, None, {}, None),
            ("range_before_the_coverage_start", {"date_from": "2026-09-25"}, "US", None, None, {}, None),
            ("region_without_coverage", {"date_from": "-7d"}, "EU", None, None, {}, None),
            ("team_pins_v2", {"date_from": "-7d"}, "US", "v2", None, {}, None),
            ("team_pins_v3", {"date_from": "-60d"}, "US", "v3", None, {}, None),
            ("team_stores_an_unrecognized_version", {"date_from": "-7d"}, "US", "V3", None, {}, None),
            ("request_pins_v2", {"date_from": "-7d"}, "US", None, SessionTableVersion.V2, {}, SessionTableVersion.V2),
            (
                "pinned_recent_session_ids",
                {"date_from": "-60d", "session_ids": [str(uuid7("2026-11-10"))]},
                "US",
                None,
                None,
                {"bypass_date_window_for_session_ids": True},
                SessionTableVersion.V3,
            ),
            (
                "pinned_session_id_before_the_coverage_start",
                {"date_from": "-7d", "session_ids": [str(uuid7("2026-11-10")), str(uuid7("2026-09-01"))]},
                "US",
                None,
                None,
                {"bypass_date_window_for_session_ids": True},
                None,
            ),
            (
                "pinned_session_id_without_a_timestamp",
                {"date_from": "-7d", "session_ids": ["custom-session-id"]},
                "US",
                None,
                None,
                {"bypass_date_window_for_session_ids": True},
                None,
            ),
            (
                "flag_off",
                {"date_from": "-7d"},
                "US",
                None,
                None,
                {},
                None,
                False,
            ),
            (
                "hogql_filter_on_a_field_only_v2_has",
                {"date_from": "-7d", "properties": [HogQLPropertyFilter(key="session.$vitals_lcp > 2500")]},
                "US",
                None,
                None,
                {},
                SessionTableVersion.V2,
            ),
            (
                "filter_on_a_field_only_v2_has",
                {
                    "date_from": "-7d",
                    "properties": [SessionPropertyFilter(key="$vitals_lcp", value=2.5, operator=PropertyOperator.GT)],
                },
                "US",
                None,
                None,
                {},
                SessionTableVersion.V2,
            ),
        ]
    )
    def test_recent_ranges_read_sessions_v3(
        self, _name, query_kwargs, region, team_version, requested_version, list_kwargs, expected_version, flag_on=True
    ) -> None:
        if team_version:
            self.team.modifiers = {"sessionTableVersion": team_version}
            self.team.save()
        query = SessionRecordingListFromQuery(
            team=self.team,
            query=RecordingsQuery(**query_kwargs),
            hogql_query_modifiers=HogQLQueryModifiers(sessionTableVersion=requested_version)
            if requested_version
            else None,
            **list_kwargs,
        )

        with (
            patch(
                "products.session_replay.backend.queries.session_recording_list_from_query.is_cloud", return_value=True
            ),
            patch(
                "products.session_replay.backend.queries.session_recording_list_from_query.feature_enabled_or_false",
                return_value=flag_on,
            ),
            override_settings(CLOUD_DEPLOYMENT=region),
        ):
            modifiers = query._execution_modifiers
            read_version = query._resolved_sessions_table_version()

        assert (modifiers.sessionTableVersion if modifiers else None) == expected_version
        assert read_version == (
            expected_version
            or {None: SessionTableVersion.V2, "v2": SessionTableVersion.V2, "v3": SessionTableVersion.V3}.get(
                team_version, SessionTableVersion.V1
            )
        )

    @parameterized.expand(
        [
            ("recent_range", {"date_from": "-7d"}, SessionTableVersion.V3),
            ("range_past_the_replay_window", {"date_from": "-90d"}, SessionTableVersion.V3),
            (
                "filter_on_a_field_only_v2_has",
                {"date_from": "-7d", "properties": [HogQLPropertyFilter(key="session.$vitals_lcp > 2500")]},
                SessionTableVersion.V2,
            ),
            ("recent_range_through_the_query_runner", {"date_from": "-7d"}, SessionTableVersion.V3, True),
            (
                "filter_on_a_field_only_v2_has_through_the_query_runner",
                {"date_from": "-7d", "properties": [HogQLPropertyFilter(key="session.$vitals_lcp > 2500")]},
                SessionTableVersion.V2,
                True,
            ),
        ]
    )
    def test_new_org_reads_its_default_sessions_table(
        self, _name, query_kwargs, expected_read_version, through_runner=False
    ) -> None:
        self.organization.created_at = datetime(2026, 11, 10, tzinfo=UTC)
        self.organization.save()
        self.team.created_at = datetime(2026, 11, 10, tzinfo=UTC)
        self.team.save()

        with (
            patch(
                "products.session_replay.backend.queries.session_recording_list_from_query.is_cloud", return_value=True
            ),
            patch("posthog.hogql.modifiers.is_cloud", return_value=True),
            patch(
                "products.session_replay.backend.queries.session_recording_list_from_query.feature_enabled_or_false",
                return_value=False,
            ),
            patch("posthog.ph_client.feature_enabled_or_false", return_value=True),
            override_settings(CLOUD_DEPLOYMENT="US"),
        ):
            if through_runner:
                query = RecordingsQueryRunner(team=self.team, query=RecordingsQuery(**query_kwargs))._listing()
            else:
                query = SessionRecordingListFromQuery(team=self.team, query=RecordingsQuery(**query_kwargs))
            read_version = query._resolved_sessions_table_version()

        assert read_version == expected_read_version

    @parameterized.expand(
        [
            ("range_inside_coverage", {"date_from": "-30d"}, {}, SessionTableVersion.V3),
            ("range_before_coverage", {"date_from": "-60d"}, {}, SessionTableVersion.V2),
            (
                "pinned_session_inside_coverage",
                {"date_from": "-60d", "session_ids": [str(uuid7("2026-11-10"))]},
                {"bypass_date_window_for_session_ids": True},
                SessionTableVersion.V3,
            ),
        ]
    )
    def test_rollout_reads_v3_when_the_range_is_inside_the_coverage(
        self, _name, query_kwargs, list_kwargs, expected_read_version
    ) -> None:
        self.team.created_at = datetime(2024, 1, 1, tzinfo=UTC)
        self.team.save()

        with (
            patch("posthog.hogql.modifiers.is_cloud", return_value=True),
            patch(
                "products.session_replay.backend.queries.session_recording_list_from_query.is_cloud", return_value=True
            ),
            patch(
                "products.session_replay.backend.queries.session_recording_list_from_query.feature_enabled_or_false",
                return_value=False,
            ),
            patch(
                "posthog.ph_client.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == "sessions-v3-rollout",
            ),
            override_settings(CLOUD_DEPLOYMENT="US"),
        ):
            query = SessionRecordingListFromQuery(team=self.team, query=RecordingsQuery(**query_kwargs), **list_kwargs)
            read_version = query._resolved_sessions_table_version()

        assert read_version == expected_read_version
