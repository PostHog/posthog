import datetime as dt
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.db import transaction
from django.utils import timezone

from parameterized import parameterized

from posthog.schema import DateRange, FilterLogicalOperator, LogsQuery, PropertyGroupFilter

from posthog.models import Team, User
from posthog.models.scoping import team_scope

from products.access_control.backend.facade.testing import PropertyAccess, set_member_property_access
from products.alerts_platform.backend.facade import testing as platform_testing
from products.logs.backend import native_alerts
from products.logs.backend.alert_check_query import AlertCheckQuery, BatchedAlertCheckQuery
from products.logs.backend.anomaly_scan import TimeRange, fetch_bucket_counts
from products.logs.backend.has_logs_query_runner import team_has_logs
from products.logs.backend.models import LogsAlertConfiguration, LogsAlertEvent
from products.logs.backend.natural_language_query import gather_filter_context
from products.logs.backend.pattern_diff import _first_seen_ever
from products.logs.backend.platform_hooks import logs_counts_withheld
from products.logs.backend.platform_ownership import hand_over
from products.logs.backend.series_bands import fetch_series_slot_rows
from products.logs.backend.test.volume_rollup_fixtures import insert_logs_and_rollups, log_row

_NOW = dt.datetime(2026, 3, 4, 13, 0, tzinfo=dt.UTC)
_START = dt.datetime(2026, 3, 4, 12, 0, tzinfo=dt.UTC)
_PIPELINE = "posthog-internal-hog-functions"
_APP = "pipeline-access-app"
_PATTERN = "step <*> failed"


class TestPipelineLogAccess(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        insert_logs_and_rollups(
            [
                log_row(self.team.id, _START + dt.timedelta(minutes=minute), service=service, pattern=_PATTERN)
                for service in (_PIPELINE, _APP)
                for minute in range(3)
            ]
        )

    def _alert_count(self, service: str, user: User | None) -> int:
        alert = LogsAlertConfiguration(team=self.team, filters={"serviceNames": [service]}, window_minutes=60)
        return AlertCheckQuery(team=self.team, alert=alert, date_from=_START, date_to=_NOW, user=user).execute().count

    def _anomaly_count(self, service: str, user: User | None) -> int:
        counts = fetch_bucket_counts(self.team, service, [TimeRange(start=_START, end=_NOW)], user=user)
        return sum(sum(by_bucket.values()) for by_bucket in counts.values())

    def _series_count(self, service: str, user: User | None) -> int:
        return len(fetch_series_slot_rows(self.team, service, _START, _NOW, 60, user=user))

    def _first_seen_count(self, service: str, user: User | None) -> int:
        query = LogsQuery(
            dateRange=DateRange(date_from=_START.isoformat(), date_to=_NOW.isoformat()),
            filterGroup=PropertyGroupFilter(type=FilterLogicalOperator.AND_, values=[]),
            severityLevels=[],
            serviceNames=[service],
        )
        entries = [{"pattern": {"match_patterns": [_PATTERN]}}]
        return len(_first_seen_ever(self.team, query, entries, 1, _NOW, user=user) or {})

    def _search_suggestion_count(self, service: str, user: User | None) -> int:
        date_range = DateRange(date_from=_START.isoformat(), date_to=_NOW.isoformat())
        return int(service in gather_filter_context(self.team, date_range, user).services)

    def _readers(self) -> dict[str, Callable[[str, User | None], int]]:
        return {
            "alert_check": self._alert_count,
            "anomaly_scan": self._anomaly_count,
            "series_bands": self._series_count,
            "pattern_first_seen": self._first_seen_count,
            "search_suggestions": self._search_suggestion_count,
        }

    @parameterized.expand(
        [
            (reader, access)
            for reader in ("alert_check", "anomaly_scan", "series_bands", "pattern_first_seen", "search_suggestions")
            for access in ("restricted", "granted")
        ]
    )
    @time_machine.travel(_NOW, tick=False)
    def test_reader_follows_the_callers_property_access(self, reader: str, access: PropertyAccess) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)
        read = self._readers()[reader]

        assert read(_APP, self.user) > 0
        assert (read(_PIPELINE, self.user) > 0) == (access != "restricted")
        assert (read(_PIPELINE, None) > 0) == (reader == "alert_check")

    @parameterized.expand([("restricted", False), ("granted", True)])
    def test_has_logs_of_a_pipeline_only_team_follows_property_access(
        self, access: PropertyAccess, expected: bool
    ) -> None:
        pipeline_only = Team.objects.create(organization=self.organization, name="Pipeline only")
        insert_logs_and_rollups([log_row(pipeline_only.id, _START, service=_PIPELINE, pattern=_PATTERN)])
        # The replay check fills the team-wide answer first, so a restricted reader must not reuse it.
        assert team_has_logs(pipeline_only) is True
        set_member_property_access(team=pipeline_only, membership=self.organization_membership, access=access)

        response = self.client.get(f"/api/projects/{pipeline_only.id}/logs/has_logs/")

        assert response.json() == {"hasLogs": expected}

        # The empty-state poll repeats the check, and a restricted reader's no costs a scan of every hidden log.
        with patch("products.logs.backend.has_logs_query_runner.HasLogsQueryRunner.run") as rescan:
            repeat = self.client.get(f"/api/projects/{pipeline_only.id}/logs/has_logs/")

        assert repeat.json() == {"hasLogs": expected}
        rescan.assert_not_called()

        # Replay's session query skips the scan when the team has no logs, so it must not count hidden ones.
        session_query = {"query": {"dateRange": {"date_from": "-1h"}, "sessionId": "some-session"}}
        with patch("products.logs.backend.presentation.views.api.LogsQueryRunner") as logs_runner:
            self.client.post(f"/api/projects/{pipeline_only.id}/logs/query/", session_query, format="json")

        assert logs_runner.called is expected

    @time_machine.travel(_NOW, tick=False)
    def test_scheduled_alert_check_counts_pipeline_logs_under_a_team_rule(self) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")
        alert = LogsAlertConfiguration.objects.create(
            team=self.team, name="pipeline errors", filters={"serviceNames": [_PIPELINE]}, window_minutes=60
        )

        result = BatchedAlertCheckQuery(team=self.team, alerts=[alert], date_from=_START, date_to=_NOW).execute_periods(
            60, 1
        )

        assert sum(bucket.count for bucket in result.per_alert[str(alert.id)]) == 3

    @parameterized.expand([("restricted", 0), ("granted", 3)])
    @time_machine.travel(_NOW, tick=False)
    def test_alert_simulation_follows_property_access(self, access: PropertyAccess, expected: int) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(
                f"/api/projects/{self.team.pk}/logs/alerts/simulate/",
                {
                    "filters": {"serviceNames": [_PIPELINE]},
                    "threshold_count": 100,
                    "threshold_operator": "above",
                    "window_minutes": 60,
                    "date_from": "-2h",
                },
                format="json",
            )

        assert response.status_code == 200, response.json()
        assert max(bucket["count"] for bucket in response.json()["buckets"]) == expected

    @parameterized.expand(
        [
            ("restricted_pipeline", "restricted", [_PIPELINE], 403),
            ("restricted_all_services", "restricted", [], 403),
            ("restricted_app", "restricted", [_APP], 201),
            ("restricted_pipeline_draft", "restricted", [_PIPELINE], 403, False),
            ("granted_pipeline", "granted", [_PIPELINE], 201),
        ]
    )
    def test_alert_on_pipeline_logs_follows_property_access(
        self, _name: str, access: PropertyAccess, services: list[str], expected: int, enabled: bool = True
    ) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(
                f"/api/projects/{self.team.pk}/logs/alerts/",
                {
                    "name": "Pipeline alert",
                    "enabled": enabled,
                    "filters": {"serviceNames": services, "severityLevels": ["error"]},
                    "threshold_count": 0,
                    "threshold_operator": "above",
                    "window_minutes": 5,
                },
                format="json",
            )

            listed = self.client.get(f"/api/projects/{self.team.pk}/logs/alerts/").json()["results"]

        assert response.status_code == expected, response.json()
        assert [alert["name"] for alert in listed] == (["Pipeline alert"] if expected == 201 else [])

    @parameterized.expand(
        [
            ("rename", True, {"name": "Renamed"}, 200),
            ("snooze", True, {"snooze_until": "2099-01-01T00:00:00Z"}, 200),
            ("change_filters", True, {"filters": {"serviceNames": [_PIPELINE], "severityLevels": ["warn"]}}, 403),
            ("turn_on", False, {"enabled": True}, 403),
            ("rename_draft", False, {"name": "Renamed"}, 200),
            ("change_draft_filters", False, {"filters": {"severityLevels": ["warn"]}}, 403),
            ("change_routing_labels", True, {"labels": {"team": "payments"}}, 403),
            ("change_grouping", True, {"grouping": {"mode": "by_result_labels", "keys": ["service_name"]}}, 403),
            ("change_threshold", True, {"threshold_count": 5}, 403),
            ("change_window", True, {"window_minutes": 60}, 403),
            ("change_evaluation", True, {"evaluation_periods": 3, "datapoints_to_alarm": 2}, 403),
            ("change_cooldown", True, {"cooldown_minutes": 30}, 403),
            ("move_off_pipeline_logs", True, {"filters": {"serviceNames": [_APP]}}, 403),
            ("stop_resolve_messages", True, {"send_resolved": False}, 403),
            ("send_no_routing_labels", True, {"labels": {}}, 200),
        ]
    )
    def test_restricted_member_updating_a_pipeline_log_alert(
        self, _name: str, enabled: bool, change: dict, expected: int
    ) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=True):
            alert = self.client.post(
                f"/api/projects/{self.team.pk}/logs/alerts/",
                {
                    "name": "Pipeline alert",
                    "enabled": enabled,
                    "filters": {"serviceNames": [_PIPELINE]},
                    "threshold_count": 0,
                    "threshold_operator": "above",
                    "window_minutes": 5,
                },
                format="json",
            ).json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")

            response = self.client.patch(
                f"/api/projects/{self.team.pk}/logs/alerts/{alert['id']}/", change, format="json"
            )

        assert response.status_code == expected, response.json()

    def test_restricted_member_renames_a_grouped_pipeline_log_alert_without_the_defaulted_grouping_fields(
        self,
    ) -> None:
        grouping = {"mode": "by_result_labels", "keys": ["service_name"]}
        with patch("posthoganalytics.feature_enabled", return_value=True):
            alert = self.client.post(
                f"/api/projects/{self.team.pk}/logs/alerts/",
                {
                    "name": "Pipeline alert",
                    "filters": {"serviceNames": [_PIPELINE]},
                    "threshold_count": 0,
                    "threshold_operator": "above",
                    "window_minutes": 5,
                    "grouping": grouping,
                },
                format="json",
            ).json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")

            response = self.client.patch(
                f"/api/projects/{self.team.pk}/logs/alerts/{alert['id']}/",
                {"name": "Renamed", "grouping": grouping},
                format="json",
            )

        assert response.status_code == 200, response.json()

    @parameterized.expand(
        [
            ("threshold", {"threshold_count": 7}, True, None),
            ("enable_what_another_member_turned_off", {"enabled": True}, False, None),
            (
                "delete_a_destination",
                {"hog_function_ids": [str(uuid4())], "destination_ids": [str(uuid4())]},
                True,
                "destinations/delete",
            ),
        ]
    )
    def test_restricted_member_edit_rechecks_a_handed_over_alert_moved_onto_pipeline_logs_meanwhile(
        self, _name: str, change: dict, still_enabled: bool, action: str | None
    ) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=True):
            alert = LogsAlertConfiguration.objects.create(
                team=self.team,
                created_by=self.user,
                name="App alert",
                filters={"serviceNames": [_APP]},
                threshold_count=0,
                threshold_operator="above",
                window_minutes=5,
            )
            with transaction.atomic():
                assert hand_over(LogsAlertConfiguration.objects.select_for_update().get(pk=alert.pk), timezone.now())
            set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")
            locked_view = native_alerts._platform_view

            def moved_onto_pipeline_logs(**kwargs: Any) -> Any:
                view = locked_view(**kwargs)
                if view is None or not kwargs.get("lock"):
                    return view
                filters = {**view.source_config["filters"], "serviceNames": [_PIPELINE]}
                return replace(view, enabled=still_enabled, source_config={**view.source_config, "filters": filters})

            with patch.object(native_alerts, "_platform_view", side_effect=moved_onto_pipeline_logs):
                url = f"/api/projects/{self.team.pk}/logs/alerts/{alert.id}/"
                if action is None:
                    response = self.client.patch(url, change, format="json")
                else:
                    response = self.client.post(f"{url}{action}/", change, format="json")

        assert response.status_code == 403, response.json()

    def test_restricted_member_renames_a_pipeline_log_alert_by_sending_it_back_whole(self) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=True):
            alert = self.client.post(
                f"/api/projects/{self.team.pk}/logs/alerts/",
                {
                    "name": "Pipeline alert",
                    "filters": {"serviceNames": [_PIPELINE]},
                    "threshold_count": 0,
                    "threshold_operator": "above",
                    "window_minutes": 5,
                },
                format="json",
            ).json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")
            stored = self.client.get(f"/api/projects/{self.team.pk}/logs/alerts/{alert['id']}/").json()
            writable = (
                "filters",
                "threshold_count",
                "threshold_operator",
                "window_minutes",
                "grouping",
                "labels",
                "annotations",
                "send_resolved",
            )

            response = self.client.patch(
                f"/api/projects/{self.team.pk}/logs/alerts/{alert['id']}/",
                {**{key: stored[key] for key in writable}, "name": "Renamed"},
                format="json",
            )

        assert response.status_code == 200, response.json()

    def test_restricted_member_cannot_create_a_pipeline_log_alert_by_naming_another_project_in_the_form(
        self,
    ) -> None:
        other = Team.objects.create(organization=self.organization, name="Unrestricted project")
        set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(
                "/api/projects/@current/logs/alerts/",
                {"name": "Pipeline draft", "enabled": "false", "api_key": other.api_token},
                format="multipart",
            )

        assert response.status_code == 403, response.json()

    def test_restricted_member_cannot_edit_a_pipeline_log_alert_by_naming_its_project_in_the_form(self) -> None:
        restricted = Team.objects.create(organization=self.organization, name="Restricted project")
        with patch("posthoganalytics.feature_enabled", return_value=True):
            alert = self.client.post(
                f"/api/projects/{restricted.pk}/logs/alerts/",
                {
                    "name": "Pipeline alert",
                    "filters": {"serviceNames": [_PIPELINE]},
                    "threshold_count": 0,
                    "threshold_operator": "above",
                    "window_minutes": 5,
                },
                format="json",
            )
            assert alert.status_code == 201, alert.json()
            set_member_property_access(team=restricted, membership=self.organization_membership, access="restricted")

            response = self.client.patch(
                f"/api/projects/@current/logs/alerts/{alert.json()['id']}/",
                {"threshold_count": "5", "api_key": restricted.api_token},
                format="multipart",
            )

        assert response.status_code == 403, response.json()

    @parameterized.expand([("logs",), ("platform",)])
    def test_restricted_member_cannot_swap_a_filter_value_for_an_equal_one_of_another_type(self, api: str) -> None:
        def message_contains(value: object) -> dict[str, Any]:
            leaf = {"key": "message", "value": value, "operator": "icontains", "type": "log"}
            return {
                "serviceNames": [_PIPELINE],
                "filterGroup": {"type": "AND", "values": [{"type": "AND", "values": [leaf]}]},
            }

        filters, swapped = message_contains(True), message_contains(1)
        condition = {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5}
        if api == "logs":
            url = f"/api/projects/{self.team.pk}/logs/alerts/"
            created = {"name": "Pipeline alert", "filters": filters, **condition}
            change: dict[str, Any] = {"filters": swapped}
        else:
            url = f"/api/projects/{self.team.pk}/platform_alerts/"
            created = {"source_kind": "logs", "source_config": {"filters": filters, "condition": condition}}
            change = {"source_config": {"filters": swapped, "condition": condition}}

        with (
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True),
        ):
            alert = self.client.post(url, created, format="json")
            assert alert.status_code == 201, alert.json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")

            response = self.client.patch(f"{url}{alert.json()['id']}/", change, format="json")

        assert response.status_code == 403, response.json()

    @parameterized.expand(
        [
            ("restricted_pipeline", "restricted", [_PIPELINE], 403),
            ("restricted_all_services", "restricted", [], 403),
            ("restricted_app", "restricted", [_APP], 201),
            ("restricted_pipeline_draft", "restricted", [_PIPELINE], 403, False),
            ("granted_pipeline", "granted", [_PIPELINE], 201),
        ]
    )
    def test_platform_logs_alert_follows_property_access(
        self, _name: str, access: PropertyAccess, services: list[str], expected: int, enabled: bool = True
    ) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

        with patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True):
            response = self.client.post(
                f"/api/projects/{self.team.pk}/platform_alerts/",
                {
                    "source_kind": "logs",
                    "enabled": enabled,
                    "source_config": {
                        "filters": {"serviceNames": services},
                        "condition": {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5},
                    },
                },
                format="json",
            )

        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            ("rename", {"name": "Renamed"}, 200),
            ("route", {"labels": {"team": "payments"}}, 403),
            ("group", {"grouping": {"mode": "by_result_labels", "keys": ["service_name"]}}, 403),
            (
                "move_off_pipeline_logs",
                {
                    "source_config": {
                        "filters": {"serviceNames": [_APP]},
                        "condition": {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5},
                    }
                },
                403,
            ),
        ]
    )
    def test_restricted_member_edits_a_pipeline_platform_alert_with_its_config_unchanged(
        self, _name: str, change: dict, expected: int
    ) -> None:
        config = {
            "filters": {"serviceNames": [_PIPELINE]},
            "condition": {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5},
        }
        with patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True):
            alert = self.client.post(
                f"/api/projects/{self.team.pk}/platform_alerts/",
                {"source_kind": "logs", "source_config": config},
                format="json",
            ).json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")
            stored = self.client.get(f"/api/projects/{self.team.pk}/platform_alerts/{alert['id']}/").json()

            response = self.client.patch(
                f"/api/projects/{self.team.pk}/platform_alerts/{alert['id']}/",
                {"source_config": stored["source_config"], **change},
                format="json",
            )

        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            ("logs_restricted", "logs", "restricted", 403),
            ("logs_granted", "logs", "granted", 400),
            ("platform_restricted", "platform", "restricted", 403),
            ("platform_granted", "platform", "granted", 400),
        ]
    )
    def test_reset_of_a_pipeline_log_alert_follows_property_access(
        self, _name: str, api: str, access: PropertyAccess, expected: int
    ) -> None:
        condition = {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5}
        filters = {"serviceNames": [_PIPELINE]}
        with (
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True),
        ):
            if api == "logs":
                base = f"/api/projects/{self.team.pk}/logs/alerts/"
                created = self.client.post(
                    base, {"name": "Pipeline alert", "filters": filters, **condition}, format="json"
                )
            else:
                base = f"/api/projects/{self.team.pk}/platform_alerts/"
                created = self.client.post(
                    base,
                    {"source_kind": "logs", "source_config": {"filters": filters, "condition": condition}},
                    format="json",
                )
            set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

            response = self.client.post(f"{base}{created.json()['id']}/reset/")

        # The alert is not broken, so a member allowed past the check gets the "only broken alerts" error.
        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            ("logs_unsnooze_restricted", "logs", "restricted", None, 403),
            ("logs_shorten_restricted", "logs", "restricted", 10, 403),
            ("logs_extend_restricted", "logs", "restricted", 25, 200),
            ("logs_unsnooze_granted", "logs", "granted", None, 200),
            ("platform_unsnooze_restricted", "platform", "restricted", None, 403),
            ("platform_shorten_restricted", "platform", "restricted", 10, 403),
            ("platform_extend_restricted", "platform", "restricted", 25, 200),
            ("platform_unsnooze_granted", "platform", "granted", None, 200),
            ("logs_clear_without_snooze_restricted", "logs", "restricted", None, 200, False),
            ("platform_clear_without_snooze_restricted", "platform", "restricted", None, 200, False),
            ("logs_clear_without_snooze_on_broken_restricted", "logs", "restricted", None, 403, False, True),
            ("logs_clear_without_snooze_on_broken_granted", "logs", "granted", None, 200, False, True),
            ("logs_snooze_on_broken_restricted", "logs", "restricted", 5, 403, False, True),
        ]
    )
    def test_ending_a_pipeline_log_alert_snooze_early_follows_property_access(
        self,
        _name: str,
        api: str,
        access: PropertyAccess,
        days: int | None,
        expected: int,
        snoozed_first: bool = True,
        broken: bool = False,
    ) -> None:
        condition = {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5}
        filters = {"serviceNames": [_PIPELINE]}
        snooze_until = None if days is None else (timezone.now() + dt.timedelta(days=days)).isoformat()
        with (
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True),
        ):
            if api == "logs":
                base = f"/api/projects/{self.team.pk}/logs/alerts/"
                if broken:
                    # Only an alert with its own logs row stores the broken state here.
                    alert_id = str(
                        LogsAlertConfiguration.objects.create(
                            team=self.team,
                            created_by=self.user,
                            name="Pipeline alert",
                            filters=filters,
                            state=LogsAlertConfiguration.State.BROKEN,
                            consecutive_failures=5,
                            **condition,
                        ).id
                    )
                else:
                    alert_id = self.client.post(
                        base, {"name": "Pipeline alert", "filters": filters, **condition}, format="json"
                    ).json()["id"]

                def snooze(until: str | None) -> Any:
                    return self.client.patch(f"{base}{alert_id}/", {"snooze_until": until}, format="json")
            else:
                base = f"/api/projects/{self.team.pk}/platform_alerts/"
                alert_id = self.client.post(
                    base,
                    {"source_kind": "logs", "source_config": {"filters": filters, "condition": condition}},
                    format="json",
                ).json()["id"]

                def snooze(until: str | None) -> Any:
                    return self.client.post(f"{base}{alert_id}/snooze/", {"snooze_until": until}, format="json")

            if snoozed_first:
                first = snooze((timezone.now() + dt.timedelta(days=20)).isoformat())
                assert first.status_code == 200, first.json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

            response = snooze(snooze_until)

        assert response.status_code == expected, response.json()
        if broken:
            alert = LogsAlertConfiguration.objects.get(id=alert_id)
            assert (alert.state == LogsAlertConfiguration.State.BROKEN) == (expected == 403)

    @parameterized.expand(
        [
            ("logs_restricted", "logs", "restricted", 403),
            ("logs_granted", "logs", "granted", 204),
            ("platform_restricted", "platform", "restricted", 403),
            ("platform_granted", "platform", "granted", 204),
        ]
    )
    def test_deleting_a_pipeline_log_alert_follows_property_access(
        self, _name: str, api: str, access: PropertyAccess, expected: int
    ) -> None:
        condition = {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5}
        filters = {"serviceNames": [_PIPELINE]}
        with (
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True),
        ):
            if api == "logs":
                base = f"/api/projects/{self.team.pk}/logs/alerts/"
                created = self.client.post(
                    base, {"name": "Pipeline alert", "filters": filters, **condition}, format="json"
                )
            else:
                base = f"/api/projects/{self.team.pk}/platform_alerts/"
                created = self.client.post(
                    base,
                    {"source_kind": "logs", "source_config": {"filters": filters, "condition": condition}},
                    format="json",
                )
            set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

            response = self.client.delete(f"{base}{created.json()['id']}/")
            still_there = self.client.get(f"{base}{created.json()['id']}/").status_code

        assert response.status_code == expected
        assert still_there == (200 if expected == 403 else 404)

    @parameterized.expand(
        [
            ("unmute_restricted", "restricted", None, 403),
            ("shorten_restricted", "restricted", 10, 403),
            ("extend_restricted", "restricted", 25, 200),
            ("unmute_granted", "granted", None, 200),
            ("clear_without_mute_restricted", "restricted", None, 200, False),
            ("unmute_under_a_longer_alert_snooze_restricted", "restricted", None, 200, True, True),
        ]
    )
    def test_ending_a_pipeline_log_alert_group_mute_early_follows_property_access(
        self,
        _name: str,
        access: PropertyAccess,
        days: int | None,
        expected: int,
        muted_first: bool = True,
        alert_snoozed: bool = False,
    ) -> None:
        base = f"/api/projects/{self.team.pk}/platform_alerts/"
        with patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True):
            alert_id = self.client.post(
                base,
                {
                    "source_kind": "logs",
                    "grouping": {"mode": "by_result_labels", "keys": ["service_name"]},
                    "source_config": {
                        "filters": {"serviceNames": [_PIPELINE]},
                        "condition": {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5},
                    },
                },
                format="json",
            ).json()["id"]
            with team_scope(self.team.pk):
                platform_testing.mute_group(
                    alert_id,
                    team_id=self.team.pk,
                    grouping_key=_PIPELINE,
                    until=timezone.now() + dt.timedelta(days=20 if muted_first else -1),
                )
            if alert_snoozed:
                snoozed = self.client.post(
                    f"{base}{alert_id}/snooze/",
                    {"snooze_until": (timezone.now() + dt.timedelta(days=30)).isoformat()},
                    format="json",
                )
                assert snoozed.status_code == 200, snoozed.json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

            response = self.client.post(
                f"{base}{alert_id}/snooze_group/",
                {
                    "grouping_key": _PIPELINE,
                    "snooze_until": None if days is None else (timezone.now() + dt.timedelta(days=days)).isoformat(),
                },
                format="json",
            )

        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            ("not_an_object", []),
            ("services_not_a_list", {"filters": {"serviceNames": 1}}),
            ("services_not_names", {"filters": {"serviceNames": [{}]}}),
        ]
    )
    def test_platform_logs_alert_with_a_malformed_config_is_a_validation_error(
        self, _name: str, source_config: object
    ) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")

        with patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True):
            response = self.client.post(
                f"/api/projects/{self.team.pk}/platform_alerts/",
                {"source_kind": "logs", "source_config": source_config},
                format="json",
            )

        assert response.status_code == 400, response.json()

    @parameterized.expand(
        [
            (access, refused, action)
            for access, refused in (("restricted", True), ("granted", False))
            for action in ("destinations", "destinations/customize", "destinations/reset", "destinations/delete")
        ]
    )
    def test_destination_on_pipeline_log_alert_follows_property_access(
        self, access: PropertyAccess, refused: bool, action: str
    ) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=True):
            alert = self.client.post(
                f"/api/projects/{self.team.pk}/logs/alerts/",
                {
                    "name": "Pipeline alert",
                    "filters": {"serviceNames": [_PIPELINE]},
                    "threshold_count": 0,
                    "threshold_operator": "above",
                    "window_minutes": 5,
                },
                format="json",
            ).json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

            response = self.client.post(
                f"/api/projects/{self.team.pk}/logs/alerts/{alert['id']}/{action}/",
                {
                    "type": "webhook",
                    "webhook_url": "https://hooks.example.com/alert",
                    "destination_id": str(uuid4()),
                    "hog_function_ids": [str(uuid4())],
                    "destination_ids": [str(uuid4())],
                },
                format="json",
            )

        assert (response.status_code == 403) == refused, response.json()

    @parameterized.expand(
        [
            ("pipeline_alert_with_rules", [_PIPELINE], True, True),
            ("all_services_alert_with_rules", [], True, True),
            ("app_alert_with_rules", [_APP], True, False),
            ("pipeline_alert_without_rules", [_PIPELINE], False, False),
        ]
    )
    def test_deliveries_leave_out_pipeline_counts_in_a_project_with_property_rules(
        self, _name: str, services: list[str], has_rules: bool, withheld: bool
    ) -> None:
        if has_rules:
            set_member_property_access(team=self.team, membership=self.organization_membership, access="granted")
        source_config = {
            "filters": {"serviceNames": services},
            "condition": {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5},
        }

        assert logs_counts_withheld(team_id=self.team.id, source_configs=[source_config]) == withheld

    @parameterized.expand([("to_pipeline_logs", _APP, _PIPELINE, True), ("to_app_logs", _PIPELINE, _APP, False)])
    def test_destination_on_a_handed_over_alert_follows_its_current_filters(
        self, _name: str, service_on_logs_row: str, current_service: str, refused: bool
    ) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=True):
            alert = LogsAlertConfiguration.objects.create(
                team=self.team,
                created_by=self.user,
                name="Handed over alert",
                filters={"serviceNames": [service_on_logs_row]},
                threshold_count=0,
                threshold_operator="above",
                window_minutes=5,
            )
            with transaction.atomic():
                assert hand_over(LogsAlertConfiguration.objects.select_for_update().get(pk=alert.pk), timezone.now())
            edited = self.client.patch(
                f"/api/projects/{self.team.pk}/logs/alerts/{alert.pk}/",
                {"filters": {"serviceNames": [current_service]}},
                format="json",
            )
            assert edited.status_code == 200, edited.json()
            set_member_property_access(team=self.team, membership=self.organization_membership, access="restricted")

            response = self.client.post(
                f"/api/projects/{self.team.pk}/logs/alerts/{alert.pk}/destinations/",
                {"type": "webhook", "webhook_url": "https://hooks.example.com/alert"},
                format="json",
            )

        assert (response.status_code == 403) == refused, response.json()

    @parameterized.expand(
        [
            (f"{api}_api_{name}", api, access, record, expected)
            for api in ("logs", "platform")
            for name, access, record, expected in (
                ("restricted_pipeline_check", "restricted", {"filters": {"serviceNames": [_PIPELINE]}}, None),
                ("restricted_all_services_check", "restricted", {"filters": {"serviceNames": []}}, None),
                ("restricted_app_check", "restricted", {"filters": {"serviceNames": [_APP]}}, 6),
                ("restricted_app_check_stored_flat", "restricted", {"serviceNames": [_APP]}, 6),
                ("restricted_check_without_a_record", "restricted", None, None),
                ("granted_pipeline_check", "granted", {"filters": {"serviceNames": [_PIPELINE]}}, 6),
            )
        ]
    )
    def test_alert_history_counts_follow_what_each_check_read(
        self, _name: str, api: str, access: PropertyAccess, record: dict[str, Any] | None, expected: int | None
    ) -> None:
        condition = {"threshold_count": 0, "threshold_operator": "above", "window_minutes": 5}
        created_at = timezone.now()
        checked_at, read_at = (created_at + dt.timedelta(minutes=n) for n in (1, 2))
        with (
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True),
        ):
            # The alert watches an app service now. Only the check's own record says what it read.
            with time_machine.travel(created_at, tick=False):
                alert = self.client.post(
                    f"/api/projects/{self.team.pk}/platform_alerts/",
                    {
                        "source_kind": "logs",
                        "source_config": {"filters": {"serviceNames": [_APP]}, "condition": condition},
                    },
                    format="json",
                ).json()
            platform_testing.record_check(
                alert["id"],
                team_id=self.team.id,
                at=checked_at,
                previous_state="not_firing",
                state="firing",
                value=6,
                condition=condition,
                source_config=None if record is None else {**record, "condition": condition},
            )
            set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

            resource = "logs/alerts" if api == "logs" else "platform_alerts"
            with time_machine.travel(read_at, tick=False):
                response = self.client.get(f"/api/projects/{self.team.pk}/{resource}/{alert['id']}/events/")

        assert response.status_code == 200, response.json()
        events = response.json()
        events = events["results"] if api == "logs" else events
        checks = [event for event in events if event["kind"] == "check"]
        if api == "logs":
            breached = None if expected is None else True
            assert [(e["state_after"], e["result_count"], e["threshold_breached"]) for e in checks] == [
                ("firing", expected, breached)
            ]
        else:
            assert [(e["state"], e["value"]) for e in checks] == [("firing", expected)]

    @parameterized.expand([("restricted", None, None), ("granted", 6, True)])
    def test_a_check_the_logs_stack_made_shows_its_count_only_to_members_who_see_pipeline_logs(
        self, access: PropertyAccess, expected: int | None, breached: bool | None
    ) -> None:
        alert = LogsAlertConfiguration.objects.create(
            team=self.team,
            created_by=self.user,
            name="Alert",
            filters={"serviceNames": [_APP]},
            threshold_count=0,
            threshold_operator="above",
            window_minutes=5,
        )
        LogsAlertEvent.objects.create(
            alert=alert, threshold_breached=True, state_before="not_firing", state_after="firing", result_count=6
        )
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.get(f"/api/projects/{self.team.pk}/logs/alerts/{alert.pk}/events/")

        assert response.status_code == 200, response.json()
        assert [(e["result_count"], e["threshold_breached"]) for e in response.json()["results"]] == [
            (expected, breached)
        ]
