from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.schema import InsightThreshold

from posthog.constants import AvailableFeature
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.scoping import team_scope
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.schema_enums import AlertCalculationInterval, AlertState
from posthog.tasks.alerts.utils import due_insight_alerts_q
from posthog.temporal.ai.anomaly_investigation.workflow import _investigated_alert as load_investigated_alert

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.alerts.backend.evaluation.detector import _earlier_flags, _saved_alert_flags
from products.alerts.backend.facade.api import (
    WATCHED_ROWS_PER_INSIGHT,
    alert_inventory,
    enabled_alert_insight_ids,
    first_subscriber_id,
    get_alert_team_id,
    insight_ids_with_alerts,
    insight_ids_with_enabled_alerts,
    insight_short_ids_watched_by,
    list_enabled_alerts,
    list_errored_alerts,
    list_firing_alerts_created_by,
    snooze_alert_from_slack,
)
from products.alerts.backend.facade.contracts import PlatformCannotOwn
from products.alerts.backend.facade.destinations import MAX_DESTINATIONS_PER_ALERT
from products.alerts.backend.judge import (
    LLM_DETECTOR_UNAVAILABLE_ERROR_CODE,
    LLM_DETECTOR_UNAVAILABLE_MESSAGE,
    EarlierFlag,
)
from products.alerts.backend.legacy_row_delete import delete_rows
from products.alerts.backend.llm_detector_limits import count_enabled_llm_alerts
from products.alerts.backend.models.alert import (
    AlertCheck,
    AlertConfiguration,
    AlertSubscription,
    InvestigationStatus,
    InvestigationVerdict,
    Threshold,
)
from products.alerts.backend.models.investigation import InsightAlertInvestigation
from products.alerts.backend.platform_hooks import insight_alert_creator
from products.alerts.backend.platform_insight_alert import BREAKDOWN_GROUPING, rowless_insight_alert_view
from products.alerts.backend.platform_investigation_detail import SUPPRESSED_BY_AGENT_KEY
from products.alerts.backend.platform_native_cleanup import NativeCleanupInputs, delete_native_alert, native_alert_ids
from products.alerts.backend.platform_subscribers import SUBSCRIBER_EVENT_KINDS
from products.alerts.backend.presentation.views.alert import AlertViewSet
from products.alerts.backend.tasks.tasks import remove_departed_subscriber
from products.alerts.backend.test.insight_alerts import create_insight_alert, move_to_platform
from products.alerts_platform.backend.facade import testing as platform_testing
from products.alerts_platform.backend.facade.api import (
    assign_native_creator,
    create_alert_destinations,
    get_configuration,
    list_alert_destinations,
    list_configurations,
    record_verdict_change,
    set_subscriber_destinations,
    subscriber_user_ids_by_public_id,
    update_configuration,
)
from products.alerts_platform.backend.facade.contracts import (
    SOURCE_CONDITION_KEY,
    AlertDelivery,
    AlertDestinationData,
    AlertEventKind,
    DestinationType,
    Grouping,
    InvalidPlatformAlertEdit,
    NewAlertDestination,
    PlatformAlertConfigurationEdit,
    PlatformAlertConfigurationView,
    SourceKind,
    VerdictChange,
)
from products.alerts_platform.backend.facade.enums import HoldRelease, HoldReleasedBy, PlatformAlertOwner
from products.alerts_platform.backend.facade.scheduling import REAL_TIME_CADENCE_MINUTES
from products.cdp.backend.facade.models import HogFunction
from products.cdp.backend.templates.discord.template_discord import template as template_discord
from products.cdp.backend.templates.fixtures import template_pagerduty, template_slack, template_webhook
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.notebooks.backend.facade.api import create_notebook
from products.product_analytics.backend.facade.models import Insight


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


_PLATFORM_WRITES: list[tuple[str, str, str, dict[str, Any] | None]] = [
    ("edit", "patch", "", {"name": "Renamed"}),
    ("delete", "delete", "", None),
    ("snooze", "post", "snooze/", {"snooze_until": None}),
    ("group_snooze", "post", "snooze_group/", {"grouping_key": "checkout", "snooze_until": None}),
    ("reset", "post", "reset/", None),
    ("add_destination", "post", "destinations/", {"type": "webhook", "webhook_url": "https://example.com/a"}),
    ("delete_destination", "post", "destinations/delete/", {"destination_ids": []}),
]


class TestPlatformOwnedInsightAlert(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.now = datetime.now(UTC)
        self.alert = create_insight_alert(
            self.team,
            next_check_at=self.now + timedelta(minutes=3),
            last_checked_at=self.now - timedelta(hours=2),
        )
        AlertCheck.objects.create(alert_configuration=self.alert, calculated_value=1.0, state="Not firing")
        move_to_platform(self.alert, at=self.now)
        with team_scope(self.team.id):
            self.copy_id = platform_testing.copy_of(self.alert.id).id
        self.url = f"/api/projects/{self.team.id}/alerts"

    def _at(self, minutes_ago: int) -> datetime:
        return self.now - timedelta(minutes=minutes_ago)

    def _record(
        self,
        minutes_ago: int,
        state: str,
        *,
        value: float | None = None,
        error: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        platform_testing.record_check(
            self.copy_id,
            team_id=self.team.id,
            at=self._at(minutes_ago),
            previous_state="not_firing",
            state=state,
            value=value,
            error_message=error,
            source_detail=detail,
        )

    def _follow_up(self, minutes_ago: int, *, firing_minutes_ago: int) -> None:
        firing_at = self._at(firing_minutes_ago)
        with team_scope(self.team.id):
            platform_testing.start_firing(self.copy_id, team_id=self.team.id, at=firing_at)
            request = record_verdict_change(
                VerdictChange(
                    team_id=self.team.id,
                    configuration_id=self.copy_id,
                    firing_evaluation_key=f"slot:{firing_at.isoformat()}",
                    episode_started_at=firing_at,
                    firing_event_id="$insight_alert_firing",
                ),
                now=self._at(minutes_ago),
            )
        assert request is not None

    def _own_check(self, minutes_ago: int, date: str, rationale: str) -> None:
        check = AlertCheck.objects.create(
            alert_configuration=self.alert,
            state="Firing",
            triggered_points=[9],
            triggered_dates=[date],
            triggered_metadata={"detector_type": "llm", "rationale": rationale},
        )
        AlertCheck.objects.filter(id=check.id).update(created_at=self._at(minutes_ago))

    def _row(self, action: str, query: str = "") -> dict[str, Any]:
        if action == "list":
            response = self.client.get(f"{self.url}/")
            assert response.status_code == status.HTTP_200_OK
            [row] = response.json()["results"]
            return row
        response = self.client.get(f"{self.url}/{self.alert.id}/{query}")
        assert response.status_code == status.HTTP_200_OK
        return response.json()

    @parameterized.expand([("list",), ("retrieve",)])
    def test_a_moved_alert_shows_the_platform_state_and_last_check(self, action: str) -> None:
        self._record(30, "firing", value=150.0)
        self._follow_up(10, firing_minutes_ago=30)

        row = self._row(action)

        assert (row["state"], row["last_checked_at"], row["last_value"]) == ("Firing", _iso(self._at(30)), 150.0)

    def test_a_moved_alert_lists_its_checks_from_the_platform(self) -> None:
        self._record(90, "not_firing", value=50.0)
        self._record(60, "firing", value=150.0)
        self._record(30, "errored", error="Query timed out")
        # A snoozed check evaluates nothing, so it measures no value either.
        self._record(15, "snoozed")
        self._follow_up(10, firing_minutes_ago=60)

        row = self._row("retrieve", "?checks_limit=2")

        assert row["checks_total"] == 4
        assert [(check["created_at"], check["state"], check["calculated_value"]) for check in row["checks"]] == [
            (_iso(self._at(15)), "Snoozed", None),
            (_iso(self._at(30)), "Errored", None),
        ]
        # The newest check measured nothing, so an older check's value must not stand in for it.
        assert row["last_value"] is None
        # A platform error can carry an internal detail, so the history shows the generic message.
        assert row["checks"][1]["error"] == {
            "message": "This alert encountered an error. Check the alert configuration and try again."
        }
        past_the_end = self._row("retrieve", "?checks_offset=5")
        assert (past_the_end["checks_total"], past_the_end["checks"]) == (4, [])
        # A check made at the window's end, to the microsecond, is inside it.
        up_to_a_check = self._row("retrieve", f"?checks_date_to={_iso(self._at(60))}")
        assert [check["created_at"] for check in up_to_a_check["checks"]] == [_iso(self._at(60)), _iso(self._at(90))]

    def test_a_moved_detector_alert_shows_its_detector_output_from_the_platform(self) -> None:
        detail = {
            "anomaly_scores": [0.99],
            "triggered_points": [9],
            "triggered_dates": ["2026-10-20"],
            "interval": "day",
            "triggered_metadata": {"detector_type": "llm", "rationale": "Signups fell.", "kind": "drop"},
        }
        self._record(30, "firing", value=150.0, detail=detail)
        # History outlives the code that wrote it, so a value of another shape is left out.
        self._record(20, "firing", value=150.0, detail={**detail, "triggered_dates": "2026-10-21"})

        # The history explains a check the model could not answer, as it does for the alert's own checks.
        self._record(
            10,
            "errored",
            error=LLM_DETECTOR_UNAVAILABLE_MESSAGE,
            detail={"error_code": LLM_DETECTOR_UNAVAILABLE_ERROR_CODE},
        )

        unanswered, newest, oldest = self._row("retrieve", "?checks_limit=3")["checks"]

        assert {key: oldest[key] for key in detail} == detail
        assert newest["triggered_dates"] is None
        assert unanswered["error"] == {
            "code": LLM_DETECTOR_UNAVAILABLE_ERROR_CODE,
            "message": LLM_DETECTOR_UNAVAILABLE_MESSAGE,
        }

    def _copy_history(self, *flags: str) -> str:
        out = StringIO()
        call_command("copy_insight_alert_history_to_platform", "--team-id", str(self.team.id), *flags, stdout=out)
        return out.getvalue()

    def _shown_checks(self) -> list[tuple[Any, ...]]:
        return [
            (check["created_at"], check["state"], check["calculated_value"], check["triggered_dates"])
            for check in self._row("retrieve", "?checks_limit=100")["checks"]
        ]

    def test_a_moved_alerts_checks_from_before_the_platforms_first_check_are_copied_once(self) -> None:
        AlertCheck.objects.filter(alert_configuration=self.alert).update(created_at=self._at(110))
        self._own_check(100, "2026-10-20", "Signups fell.")
        self._record(60, "not_firing", value=50.0)
        # The platform checked the alert from here on, so this check is one the page already replaced.
        overlapped = AlertCheck.objects.create(alert_configuration=self.alert, state="Not firing")
        AlertCheck.objects.filter(id=overlapped.id).update(created_at=self._at(50))

        assert self._shown_checks() == [(_iso(self._at(60)), "Not firing", 50.0, None)]
        assert "1 recorded by the platform, 2 to copy, 2 copied" in self._copy_history("--apply")
        assert "2 copied before, 1 recorded by the platform, 0 to copy, 0 copied" in self._copy_history("--check")
        AlertCheck.objects.filter(alert_configuration=self.alert).delete()

        assert self._shown_checks() == [
            (_iso(self._at(60)), "Not firing", 50.0, None),
            (_iso(self._at(100)), "Firing", None, ["2026-10-20"]),
            (_iso(self._at(110)), "Not firing", 1.0, None),
        ]

    def test_a_moved_alert_shows_each_checks_investigation_and_what_the_agent_suppressed(self) -> None:
        notebook = create_notebook(self.team.id, title="Signups investigation", content=None)
        for minutes_ago in (40, 30, 20, 10):
            self._record(
                minutes_ago,
                "firing",
                value=150.0,
                detail={SUPPRESSED_BY_AGENT_KEY: True} if minutes_ago == 10 else None,
            )
        InsightAlertInvestigation.objects.for_team(self.team.id).create(
            team=self.team,
            alert_configuration=self.alert,
            configuration_id=self.copy_id,
            evaluation_key=f"slot:{self._at(40).isoformat()}",
            kind=InsightAlertInvestigation.Kind.AGENT,
            status=InvestigationStatus.DONE,
            verdict=InvestigationVerdict.FALSE_POSITIVE,
            summary="A release changed the event name.",
            notebook_id=notebook.id,
        )
        released = [
            (40, HoldReleasedBy.VERDICT),
            (30, HoldReleasedBy.SAFETY_NET),
            (20, HoldReleasedBy.CLAIM_REFUSED),
        ]
        for minutes_ago, released_by in released:
            platform_testing.released_hold(
                self.copy_id,
                team_id=self.team.id,
                at=self._at(minutes_ago),
                action=HoldRelease.SUPPRESS,
                released_by=released_by,
            )

        checks = self._row("retrieve")["checks"]

        fields = (
            "investigation_status",
            "investigation_verdict",
            "investigation_summary",
            "investigation_notebook_short_id",
            "notification_suppressed_by_agent",
        )
        assert [tuple(check[field] for field in fields) for check in checks] == [
            (None, None, None, None, True),
            (None, None, None, None, True),
            (None, None, None, None, False),
            ("done", "false_positive", "A release changed the event name.", notebook.short_id, True),
        ]

    def test_a_moved_detector_alert_marks_the_points_both_stacks_fired_on(self) -> None:
        self._own_check(60 * 24, "2026-10-18", "Before the move.")
        # The shadow's check after the move sent nothing, so the platform's verdict replaces it.
        self._own_check(-30, "2026-10-19", "The shadow.")
        # Before the move, the platform's copy only ran in parallel, so its verdicts are not the alert's.
        self._record(60, "firing", detail={"triggered_points": [9], "triggered_dates": ["2026-10-17"]})
        self._record(-30, "firing", detail={"triggered_points": [9], "triggered_dates": ["2026-10-20"]})
        self._record(-20, "not_firing", detail={"anomaly_scores": [0.1]})

        row = self._row("list")

        assert [check["triggered_dates"] for check in row["checks"]] == [["2026-10-20"], ["2026-10-18"]]

    @parameterized.expand(
        [
            ("every_check", 500, ["2026-10-18", "2026-10-20"]),
            # A newer statistical check must not use up the limit and push out the AI verdict.
            ("only_the_newest", 1, ["2026-10-20"]),
        ]
    )
    def test_a_moved_ai_alert_reads_its_earlier_flags_from_both_stacks(
        self, _name: str, limit: int, dates: list[str]
    ) -> None:
        self._own_check(60 * 24, "2026-10-18", "Before the move.")
        self._own_check(-30, "2026-10-19", "The shadow.")
        llm = {"detector_type": "llm"}
        # Before the move, the platform's copy only ran in parallel, so its verdicts are not the alert's.
        self._record(60, "firing", detail={"triggered_dates": ["2026-10-17"], "triggered_metadata": llm})
        self._record(
            -30,
            "firing",
            detail={"triggered_dates": ["2026-10-20"], "triggered_metadata": {**llm, "rationale": "After."}},
        )
        self._record(
            -25, "firing", detail={"triggered_dates": ["2026-10-21"], "triggered_metadata": {"detector_type": "zscore"}}
        )
        self._record(
            -20, "errored", error="boom", detail={"triggered_dates": ["2026-10-22"], "triggered_metadata": llm}
        )
        self.alert.refresh_from_db()

        with patch("products.alerts.backend.evaluation.detector.MAX_EARLIER_CHECKS", limit):
            flags = _earlier_flags(self.alert)

        reasons = {"2026-10-18": "Before the move.", "2026-10-20": "After."}
        assert flags == tuple(EarlierFlag(date=date, rationale=reasons[date]) for date in dates)

    @parameterized.expand([("created_with_no_row", True), ("copy_whose_row_is_deleted", False)])
    def test_simulating_an_ai_alert_insight_keeps_no_row_for_reads_its_earlier_flags_from_the_platform(
        self, _name: str, created_with_no_row: bool
    ) -> None:
        public_id = self.alert.id
        if created_with_no_row:
            with team_scope(self.team.id):
                platform_testing.forget_source_row(self.copy_id)
            public_id = self.copy_id
        AlertConfiguration.objects.filter(id=self.alert.id).delete()
        self._record(
            -30,
            "firing",
            detail={
                "triggered_dates": ["2026-10-20"],
                "triggered_metadata": {"detector_type": "llm", "rationale": "Fell."},
            },
        )

        flags = _saved_alert_flags(self.team, public_id)

        assert flags == (EarlierFlag(date="2026-10-20", rationale="Fell."),)

    def test_an_alert_insight_keeps_no_row_for_shows_from_the_platform(self) -> None:
        threshold = self.alert.threshold
        assert threshold is not None
        scheduled = self.client.patch(f"{self.url}/{self.alert.id}/", {"schedule_start_time": "09:30"}, format="json")
        assert scheduled.status_code == status.HTTP_200_OK, scheduled.json()
        with team_scope(self.team.id):
            platform_testing.forget_source_row(self.copy_id)
            platform_testing.start_firing(self.copy_id, team_id=self.team.id, at=self._at(30))
        AlertConfiguration.objects.filter(id=self.alert.id).delete()
        self._record(30, "firing", value=150.0)
        self._record(20, "firing", value=160.0)
        platform_testing.released_hold(
            self.copy_id,
            team_id=self.team.id,
            at=self._at(30),
            action=HoldRelease.SUPPRESS,
            released_by=HoldReleasedBy.VERDICT,
        )

        response = self.client.get(f"{self.url}/{self.copy_id}/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        row = response.json()
        assert (row["id"], row["insight"]["id"], row["threshold"]["configuration"]) == (
            str(self.copy_id),
            self.alert.insight_id,
            threshold.configuration,
        )
        assert (row["state"], row["last_value"], row["checks_total"]) == ("Firing", 160.0, 2)
        assert (row["schedule_start_time"], row["threshold"]["created_at"] is not None) == ("09:30", True)
        assert row["threshold"]["id"] == str(self.copy_id)
        assert [check["notification_suppressed_by_agent"] for check in row["checks"]] == [False, True]
        assert not AlertConfiguration.objects.filter(team=self.team).exists()
        # An alert with no insight row passes the same insight access gate as one with a row.
        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.filter_queryset_by_access_level",
            side_effect=lambda queryset, *args, **kwargs: queryset.none(),
        ):
            hidden = self.client.get(f"{self.url}/{self.copy_id}/")
        assert hidden.status_code == status.HTTP_404_NOT_FOUND

    def test_a_detector_alert_insight_keeps_no_row_for_shows_a_threshold_the_schema_accepts(self) -> None:
        with team_scope(self.team.id):
            native = platform_testing.create_configuration(
                team_id=self.team.id,
                name="detector",
                source_kind="insight",
                source_config={"insight_id": self.alert.insight_id, "condition": {"detector": {"type": "zscore"}}},
                check_interval_minutes=1440,
                owner="platform",
                legacy_configuration_id=None,
            )

        response = self.client.get(f"{self.url}/{native.id}/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        InsightThreshold.model_validate(response.json()["threshold"]["configuration"])

    @parameterized.expand(
        [
            ("everything", "", ["native", "row"]),
            ("other_insight", "insight_id={row_insight}", ["row"]),
            ("search_finds_a_native_name", "search=alert", ["native"]),
            ("detector_alerts_only", "has_detector=true", ["row"]),
        ]
    )
    def test_the_list_merges_alerts_insight_keeps_no_row_for_with_rows(
        self, _name: str, query: str, expected: list[str]
    ) -> None:
        with team_scope(self.team.id):
            platform_testing.forget_source_row(self.copy_id)
        AlertConfiguration.objects.filter(id=self.alert.id).delete()
        row = create_insight_alert(self.team, name="Signups dropped", detector_config={"type": "zscore"})
        AlertConfiguration.objects.filter(id=row.id).update(created_at=self._at(60))
        names = {str(self.copy_id): "native", str(row.id): "row"}

        response = self.client.get(f"{self.url}/?{query.format(row_insight=row.insight_id)}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [names[alert["id"]] for alert in response.json()["results"]] == expected

    def test_an_alert_insight_keeps_no_row_for_shows_the_subscribers_its_destinations_name(self) -> None:
        with team_scope(self.team.id):
            platform_testing.forget_source_row(self.copy_id)
            set_subscriber_destinations(
                team_id=self.team.id,
                public_id=self.copy_id,
                user_ids=[self.user.id],
                event_kinds=SUBSCRIBER_EVENT_KINDS,
                in_app_resource_type="insight",
                in_app_resource_id=self.alert.insight.short_id,
            )
            view = get_configuration(
                team_id=self.team.id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=self.copy_id
            )
        AlertConfiguration.objects.filter(id=self.alert.id).delete()

        listed = self.client.get(f"{self.url}/").json()["results"]
        detail = self.client.get(f"{self.url}/{self.copy_id}/").json()

        assert [[user["id"] for user in alert["subscribed_users"]] for alert in listed] == [[self.user.id]]
        assert [user["id"] for user in detail["subscribed_users"]] == [self.user.id]
        assert view is not None
        assert first_subscriber_id(team_id=self.team.id, alert_id=self.copy_id) == self.user.id

    def test_a_page_of_alerts_insight_keeps_no_row_for_builds_in_queries_that_do_not_grow_with_it(self) -> None:
        def native(insight_id: int) -> PlatformAlertConfigurationView:
            with team_scope(self.team.id):
                created = platform_testing.create_configuration(
                    team_id=self.team.id,
                    name="native",
                    source_kind="insight",
                    source_config={"insight_id": insight_id},
                    check_interval_minutes=1440,
                    owner="platform",
                    legacy_configuration_id=None,
                    created_by_id=self.user.id,
                )
                view = get_configuration(
                    team_id=self.team.id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=created.id
                )
            assert view is not None
            return view

        views = [native(create_insight_alert(self.team).insight_id) for _ in range(3)]

        def built_queries(page: list[PlatformAlertConfigurationView]) -> int:
            with CaptureQueriesContext(connection) as queries:
                built = AlertConfiguration.from_platform_views(page, team_id=self.team.id)
                for alert in built.values():
                    assert list(alert.subscribed_users.all()) == []
                    assert (alert.insight.name, alert.created_by, hasattr(alert.insight, "prefetched_tags")) == (
                        "insight",
                        self.user,
                        True,
                    )
            assert len(built) == len(page)
            return len(queries)

        # The first build also loads the tag content type, which Django then caches.
        built_queries(views[:1])
        assert built_queries(views[:1]) == built_queries(views)

    def test_the_list_hides_an_alert_insight_keeps_no_row_for_without_insight_access(self) -> None:
        with team_scope(self.team.id):
            platform_testing.forget_source_row(self.copy_id)
        AlertConfiguration.objects.filter(id=self.alert.id).delete()

        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.filter_queryset_by_access_level",
            side_effect=lambda queryset, *args, **kwargs: queryset.none(),
        ):
            response = self.client.get(f"{self.url}/")

        assert response.json()["results"] == []

    def _platform_alerts_url(self) -> str:
        self.enterContext(patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True))
        return f"/api/projects/{self.team.id}/platform_alerts/"

    def _assert_platform_reads(self, url: str, *, shown: bool) -> None:
        listed = self.client.get(url)
        retrieved = self.client.get(f"{url}{self.copy_id}/")
        events = self.client.get(f"{url}{self.copy_id}/events/")
        facets = self.client.get(f"{url}facets/")

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert [row["id"] for row in listed.json()["results"]] == ([str(self.copy_id)] if shown else [])
        assert listed.json()["count"] == (1 if shown else 0)
        assert facets.json()["source_kinds"] == ([{"value": "insight", "count": 1}] if shown else []), facets.json()
        expected = status.HTTP_200_OK if shown else status.HTTP_404_NOT_FOUND
        assert (retrieved.status_code, events.status_code) == (expected, expected), retrieved.json()

    @parameterized.expand(
        [
            ("member_who_can_view_the_insight", None, None, False, None, True),
            ("member_who_cannot_view_the_insight", None, "none", False, None, False),
            ("member_with_a_viewer_grant_on_the_insight_only", "none", "viewer", False, None, True),
            ("creator_of_the_insight_without_insight_access", "none", None, True, None, True),
            ("member_without_insight_access", "none", None, False, None, False),
            ("key_with_only_the_alert_read_scope", None, None, False, ["alert:read"], True),
        ]
    )
    def test_the_platform_api_shows_an_insight_alert_only_to_a_reader_of_its_insight(
        self,
        _name: str,
        insights_access: str | None,
        insight_access: str | None,
        is_creator: bool,
        key_scopes: list[str] | None,
        shown: bool,
    ) -> None:
        url = self._platform_alerts_url()
        if insights_access is not None or insight_access is not None:
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
        if insights_access is not None:
            AccessControl.objects.create(resource="insight", team=self.team, access_level=insights_access)
        if insight_access is not None:
            AccessControl.objects.create(
                resource="insight",
                resource_id=str(self.alert.insight_id),
                team=self.team,
                access_level=insight_access,
                organization_member=self.organization_membership if insight_access == "viewer" else None,
            )
        if is_creator:
            Insight.objects.filter(id=self.alert.insight_id).update(created_by=self.user)
        if key_scopes is not None:
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(key_scopes)}")

        self._assert_platform_reads(url, shown=shown)

    @parameterized.expand(
        [
            ("platform_owned_copy", PlatformAlertOwner.PLATFORM, True, True),
            ("source_owned_copy", PlatformAlertOwner.SOURCE, True, False),
            ("native_alert", PlatformAlertOwner.PLATFORM, False, True),
        ]
    )
    def test_the_platform_api_shows_only_the_insight_alerts_the_platform_holds(
        self, _name: str, owner: PlatformAlertOwner, has_source_row: bool, shown: bool
    ) -> None:
        url = self._platform_alerts_url()
        with team_scope(self.team.id):
            platform_testing.set_owner(self.copy_id, owner)
            if not has_source_row:
                platform_testing.forget_source_row(self.copy_id)

        self._assert_platform_reads(url, shown=shown)

    @parameterized.expand(
        [
            (f"{write}_{alert}", method, path, body, has_source_row)
            for write, method, path, body in _PLATFORM_WRITES
            for alert, has_source_row in [("copy", True), ("native_alert", False)]
        ]
    )
    def test_the_platform_api_does_not_write_an_insight_alert(
        self, _name: str, method: str, path: str, body: dict[str, Any] | None, has_source_row: bool
    ) -> None:
        url = f"{self._platform_alerts_url()}{self.copy_id}/{path}"
        if not has_source_row:
            with team_scope(self.team.id):
                platform_testing.forget_source_row(self.copy_id)

        response = getattr(self.client, method)(url, body, format="json")

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert response.json()["detail"] == "This alert is managed by the insight product. Change it there."
        copy = get_configuration(team_id=self.team.id, source_kinds=["insight"], configuration_id=self.copy_id)
        assert copy is not None and copy.name == self.alert.name

    @parameterized.expand([("list",), ("retrieve",)])
    def test_a_moved_alert_reads_back_its_settings_from_the_platform_after_its_row_drifts(self, action: str) -> None:
        threshold = {"type": "absolute", "bounds": {"lower": 10.0, "upper": 50.0}}
        written: dict[str, Any] = {
            "name": "Written",
            "enabled": True,
            "condition": {"type": "absolute_value"},
            "config": {"type": "TrendsAlertConfig", "series_index": 0, "check_ongoing_interval": True},
            "calculation_interval": AlertCalculationInterval.HOURLY.value,
            "skip_weekend": True,
            "schedule_restriction": {"blocked_windows": [{"start": "22:00", "end": "07:00"}]},
            "snoozed_until": _iso(self.now + timedelta(days=1)),
        }
        patched = self.client.patch(
            f"{self.url}/{self.alert.id}/", {**written, "threshold": {"configuration": threshold}}, format="json"
        )
        assert patched.status_code == status.HTTP_200_OK, patched.json()
        # Writes that bypass the API leave the row apart from the copy.
        AlertConfiguration.objects.filter(id=self.alert.id).update(
            name="Drifted",
            enabled=False,
            condition={"type": "relative_increase"},
            config={"type": "TrendsAlertConfig", "series_index": 1},
            calculation_interval=AlertCalculationInterval.DAILY.value,
            skip_weekend=False,
            schedule_restriction=None,
            snoozed_until=None,
        )
        Threshold.objects.filter(alertconfiguration__id=self.alert.id).update(
            configuration={"type": "percentage", "bounds": {"upper": 0.5}}
        )

        row = self._row(action)

        assert {key: row[key] for key in written} == written
        assert (row["threshold"]["configuration"], row["state"]) == (threshold, "Snoozed")

    def test_a_moved_alert_keeps_its_rows_settings_that_an_older_copy_lacks(self) -> None:
        row_config = {"type": "TrendsAlertConfig", "series_index": 0, "check_ongoing_interval": True}
        AlertConfiguration.objects.filter(id=self.alert.id).update(config=row_config, skip_weekend=True)
        with team_scope(self.team.id):
            platform_testing.set_source_config(
                self.copy_id,
                {
                    "insight_id": self.alert.insight_id,
                    SOURCE_CONDITION_KEY: {
                        "comparison": {"type": "absolute_value"},
                        "threshold": {"type": "absolute", "bounds": {"upper": 100.0}},
                    },
                },
            )

        row = self._row("retrieve")

        assert (row["config"], row["skip_weekend"]) == (row_config, True)

    @parameterized.expand([("search",), ("created_by",), ("has_detector",)])
    def test_the_list_filters_a_moved_alert_on_its_copys_values(self, filter_name: str) -> None:
        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        with team_scope(self.team.id):
            platform_testing.set_created_by(self.copy_id, self.user.id)
        # Writes that bypass the API leave the row apart from the copy.
        AlertConfiguration.objects.filter(id=self.alert.id).update(
            name="Quarterly revenue drop", created_by=other, detector_config={"type": "zscore"}
        )
        matching, missing = {
            "search": ({"search": self.alert.name}, {"search": "Quarterly revenue drop"}),
            "created_by": ({"created_by": str(self.user.uuid)}, {"created_by": str(other.uuid)}),
            "has_detector": ({"has_detector": "false"}, {"has_detector": "true"}),
        }[filter_name]

        def listed(params: dict[str, str]) -> list[str]:
            response = self.client.get(f"{self.url}/", params)
            assert response.status_code == status.HTTP_200_OK, response.json()
            return [alert["id"] for alert in response.json()["results"]]

        assert (listed(matching), listed(missing)) == ([str(self.alert.id)], [])

    @parameterized.expand(
        [
            ("list", "list", None, False, False),
            ("retrieve", "retrieve", None, False, False),
            ("list_after_its_row_is_deleted", "list", None, False, True),
            ("retrieve_after_its_row_is_deleted", "retrieve", None, False, True),
            ("shared_with_an_alert_the_insight_stack_owns", "list", None, True, False),
            ("threshold_insight_hidden", "list", "threshold", False, False),
            ("alert_moved_to_a_hidden_insight", "list", "alert", False, False),
        ]
    )
    def test_the_thresholds_endpoint_shows_a_moved_alert_from_its_copy(
        self, _name: str, action: str, hidden: str | None, shared_with_row_alert: bool, row_deleted: bool
    ) -> None:
        assert self.alert.threshold is not None
        threshold_insight_id = self.alert.insight_id
        AlertConfiguration.objects.filter(id=self.alert.id).update(name="Drifted")
        copy_threshold = self.alert.threshold.configuration
        row_threshold = {"type": "absolute", "bounds": {"upper": 999.0}}
        Threshold.objects.filter(id=self.alert.threshold.id).update(configuration=row_threshold, name="Revenue bound")
        expected = [(str(self.alert.id), copy_threshold, self.alert.name, copy_threshold, "")]
        if shared_with_row_alert:
            row_alert = AlertConfiguration.objects.create(
                team=self.team,
                insight=self.alert.insight,
                threshold=self.alert.threshold,
                name="Row alert",
                created_by=self.user,
            )
            # Edits to the row alert still write the threshold row, so the row's bounds are current.
            expected = sorted(
                [
                    *expected,
                    (str(self.alert.threshold.id), row_threshold, row_alert.name, row_threshold, "Revenue bound"),
                ]
            )
        if hidden is not None:
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            hidden_insight_id = threshold_insight_id
            if hidden == "alert":
                # An edit can move an alert to another insight and keep its threshold.
                hidden_insight_id = Insight.objects.create(team=self.team, query=self.alert.insight.query).id
                AlertConfiguration.objects.filter(id=self.alert.id).update(insight_id=hidden_insight_id)
            AccessControl.objects.create(
                resource="insight", resource_id=hidden_insight_id, team=self.team, access_level="none"
            )
        if row_deleted:
            delete_rows(self.team.id, [self.alert.id], apply=True)
        url = f"/api/projects/{self.team.id}/insights/{threshold_insight_id}/thresholds/"

        response = self.client.get(url if action != "retrieve" else f"{url}{self.alert.id}/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        thresholds = [response.json()] if action == "retrieve" else response.json()["results"]
        assert sorted(
            (
                threshold["id"],
                threshold["configuration"],
                alert["name"],
                alert["threshold"]["configuration"],
                alert["threshold"]["name"],
            )
            for threshold in thresholds
            for alert in threshold["alerts"]
        ) == (expected if hidden is None else [])
        if action == "retrieve" and not row_deleted:
            by_row_id = self.client.get(f"{url}{self.alert.threshold_id}/")
            assert by_row_id.status_code == status.HTTP_200_OK, by_row_id.json()
            assert by_row_id.json()["id"] == str(self.alert.id)

    @parameterized.expand(
        [
            ("asked_for_checks", "?checks_limit=5", True),
            ("plain_read", "", False),
            ("list", None, False),
        ]
    )
    def test_a_platform_history_failure_never_shows_the_alerts_stale_checks(
        self, _name: str, query: str | None, refused: bool
    ) -> None:
        self._record(30, "firing", value=150.0)

        with (
            patch(
                "products.alerts.backend.platform_alert_reads.check_page_by_public_id",
                side_effect=RuntimeError("ClickHouse is down"),
            ),
            patch(
                "products.alerts.backend.platform_alert_reads.last_check_by_public_id",
                side_effect=RuntimeError("ClickHouse is down"),
            ),
        ):
            response = self.client.get(f"{self.url}/" if query is None else f"{self.url}/{self.alert.id}/{query}")

        if refused:
            assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.json()
            assert response.json()["code"] == "alert_check_history_unavailable"
            return
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()["results"][0] if query is None else response.json()
        assert (body["last_checked_at"], body["last_value"]) == (None, None)
        if query is not None:
            assert (body["checks"], body["checks_total"]) == ([], 0)


class TestPlatformOwnedInsightAlertWrites(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.now = datetime.now(UTC)
        self.alert = create_insight_alert(self.team, next_check_at=self.now + timedelta(minutes=3))
        move_to_platform(self.alert, at=self.now)
        with team_scope(self.team.id):
            self.copy_id = platform_testing.copy_of(self.alert.id).id
        self.url = f"/api/projects/{self.team.id}/alerts"

    def test_a_new_destination_is_a_row_that_keeps_its_id_through_customize_and_reset(self) -> None:
        sync_template_to_db(template_discord)
        destinations_url = f"{self.url}/{self.alert.id}/destinations/"

        with patch("products.alerts.backend.presentation.views.alert.posthoganalytics.capture") as capture:
            created = self.client.post(
                f"{destinations_url}webhook/",
                {"type": "discord", "webhook_url": "https://discord.com/api/webhooks/1/secret"},
                format="json",
            )
            assert created.status_code == status.HTTP_201_CREATED, created.json()
            (row_only,) = self.client.get(destinations_url).json()
            assert created.json() == {"id": row_only["id"], "hog_function_ids": []}
            assert (row_only["hog_function_ids"], row_only["message_customized"]) == ([], False)
            assert not HogFunction.objects.filter(team=self.team, deleted=False).exists()

            customized = self.client.post(
                f"{destinations_url}customize/", {"destination_id": row_only["id"]}, format="json"
            )
            assert customized.status_code == status.HTTP_200_OK, customized.json()
            (listed,) = self.client.get(destinations_url).json()
            assert (listed["id"], listed["hog_function_ids"]) == (row_only["id"], customized.json()["hog_function_ids"])
            (hog_function_id,) = listed["hog_function_ids"]
            assert HogFunction.objects.get(id=hog_function_id).encrypted_inputs["webhookUrl"]["value"] == (
                "https://discord.com/api/webhooks/1/secret"
            )

            reset = self.client.post(
                f"{destinations_url}reset/", {"hog_function_ids": [hog_function_id]}, format="json"
            )

        assert reset.status_code == status.HTTP_200_OK, reset.json()
        (after_reset,) = self.client.get(destinations_url).json()
        assert (reset.json()["id"], after_reset["id"], after_reset["hog_function_ids"]) == (
            row_only["id"],
            row_only["id"],
            [],
        )
        assert [call.kwargs["event"] for call in capture.call_args_list] == [
            "insight alert destination created",
            "insight alert destination customized",
            "insight alert destination reset",
        ]
        changes = [
            (change["action"], (change["before"] or change["after"])["id"])
            for row in ActivityLog.objects.filter(
                team_id=self.team.id, item_id=str(self.alert.id), detail__type="alert_destination_change"
            ).order_by("created_at")
            for change in (row.detail or {})["changes"]
        ]
        assert changes == [
            ("created", row_only["id"]),
            ("created", hog_function_id),
            ("deleted", hog_function_id),
            ("created", row_only["id"]),
        ]

    @parameterized.expand([("row_only", False, 1, 0), ("row_copying_live_hog_functions", True, 0, 1)])
    @patch("products.alerts.backend.presentation.views.alert.trigger_alert_hog_functions")
    def test_a_slack_destination_is_counted_and_sent_a_test_once(
        self, _name: str, through_hog_functions: bool, native_sends: int, hog_function_triggers: int, mock_trigger
    ) -> None:
        mock_trigger.return_value = [
            AlertDelivery(channel="hog_function", target="Slack", template="slack", at="2026-11-18T00:00:00+00:00")
        ]
        sync_template_to_db(template_slack)
        integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"authed_user": {"id": "u"}},
            sensitive_config={"access_token": "xoxb-test"},
        )
        slack = {"type": "slack", "slack_workspace_id": integration.id, "slack_channel_id": "C123"}
        alert_url = f"{self.url}/{self.alert.id}"
        if through_hog_functions:
            created = self.client.post(f"{alert_url}/destinations/", slack, format="json")
            assert created.status_code == status.HTTP_201_CREATED, created.json()
            customized = self.client.post(
                f"{alert_url}/destinations/customize/", {"destination_id": created.json()["id"]}, format="json"
            )
            assert customized.status_code == status.HTTP_200_OK, customized.json()
        else:
            with team_scope(self.team.id):
                create_alert_destinations(
                    team_id=self.team.id,
                    configuration_id=self.copy_id,
                    destinations=(
                        NewAlertDestination(
                            data=cast(AlertDestinationData, slack), event_kinds=(AlertEventKind.FIRING,)
                        ),
                    ),
                )
        (listed,) = self.client.get(f"{alert_url}/destinations/").json()
        counted = [
            (alert["id"], alert["destination_count"])
            for alert in self.client.get(f"{self.url}/").json()["results"]
            if alert["id"] == str(self.alert.id)
        ]

        with patch(
            "slack_sdk.WebClient.chat_postMessage",
            return_value={"ok": True, "channel": "C123", "ts": "1.0"},
        ) as chat_post_message:
            tested = self.client.post(f"{alert_url}/test-delivery/")

        assert listed["hears_firing"] is True
        assert counted == [(str(self.alert.id), 1)]
        assert self.client.get(f"{alert_url}/").json()["destination_count"] == 1
        assert (tested.status_code, tested.json()) == (
            status.HTTP_202_ACCEPTED,
            {"destination_count": 1, "email_recipient_count": 0, "failed_delivery_channels": []},
        )
        assert (chat_post_message.call_count, mock_trigger.call_count) == (native_sends, hog_function_triggers)

    def test_an_alert_stops_taking_destinations_when_its_rows_reach_the_cap(self) -> None:
        with team_scope(self.team.id):
            create_alert_destinations(
                team_id=self.team.id,
                configuration_id=self.copy_id,
                destinations=tuple(
                    NewAlertDestination(
                        data=cast(
                            AlertDestinationData,
                            {"type": "webhook", "webhook_url": f"https://hooks.example.com/{index}"},
                        ),
                        event_kinds=(AlertEventKind.FIRING,),
                    )
                    for index in range(MAX_DESTINATIONS_PER_ALERT)
                ),
            )

        response = self.client.post(
            f"{self.url}/{self.alert.id}/destinations/webhook/",
            {"type": "webhook", "webhook_url": "https://hooks.example.com/one-too-many"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == "This alert already has 5 destinations. Remove one to add another."
        assert not HogFunction.objects.filter(team=self.team, deleted=False).exists()

    @parameterized.expand([("by_its_id",), ("customized_then_deleted_as_a_hog_function",)])
    def test_a_deleted_destination_takes_its_platform_row_with_it(self, delete_path: str) -> None:
        sync_template_to_db(template_discord)
        destinations_url = f"{self.url}/{self.alert.id}/destinations/"
        created = self.client.post(
            f"{destinations_url}webhook/",
            {"type": "discord", "webhook_url": "https://discord.com/api/webhooks/1/secret"},
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        if delete_path == "by_its_id":
            response = self.client.post(
                f"{destinations_url}delete/", {"destination_ids": [created.json()["id"]]}, format="json"
            )
        else:
            customized = self.client.post(
                f"{destinations_url}customize/", {"destination_id": created.json()["id"]}, format="json"
            )
            (hog_function_id,) = customized.json()["hog_function_ids"]
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{hog_function_id}/", {"deleted": True}, format="json"
            )

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT), response.content
        assert self.client.get(destinations_url).json() == []

    @parameterized.expand(
        [
            ("platform_sends_the_alertmanager_body", PlatformAlertOwner.PLATFORM, False, "webhook", False),
            ("team_keeps_the_legacy_webhook_body", PlatformAlertOwner.PLATFORM, True, "webhook", True),
            ("webhook_body_flag_unreadable", PlatformAlertOwner.PLATFORM, None, "webhook", True),
            ("handed_back_after_the_alert_was_read", PlatformAlertOwner.SOURCE, False, "webhook", True),
            ("pagerduty_keeps_the_stock_incident", PlatformAlertOwner.PLATFORM, False, "pagerduty", True),
        ]
    )
    def test_a_new_destination_gets_hog_functions_only_where_a_row_would_not_send_what_they_send(
        self,
        _name: str,
        copy_owner: PlatformAlertOwner,
        keeps_legacy_body: bool | None,
        route: str,
        has_hog_functions: bool,
    ) -> None:
        sync_template_to_db(template_webhook)
        sync_template_to_db(template_pagerduty)
        with team_scope(self.team.id):
            platform_testing.set_owner(self.copy_id, copy_owner)
        destinations_url = f"{self.url}/{self.alert.id}/destinations/"
        payload = (
            {"type": "webhook", "webhook_url": "https://hooks.example.com/secret"}
            if route == "webhook"
            else {"pagerduty_routing_key": "a" * 32}
        )

        with patch(
            "products.alerts.backend.presentation.views.alert.keeps_legacy_webhook_body",
            return_value=keeps_legacy_body,
        ):
            created = self.client.post(f"{destinations_url}{route}/", payload, format="json")

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        (listed,) = self.client.get(destinations_url).json()
        assert listed["id"] == created.json()["id"]
        assert sorted(listed["hog_function_ids"]) == sorted(created.json()["hog_function_ids"])
        assert bool(listed["hog_function_ids"]) is has_hog_functions

    def test_an_alert_stops_taking_row_only_destinations_at_the_cap(self) -> None:
        destinations_url = f"{self.url}/{self.alert.id}/destinations/webhook/"
        for index in range(MAX_DESTINATIONS_PER_ALERT):
            response = self.client.post(
                destinations_url,
                {"type": "discord", "webhook_url": f"https://discord.com/api/webhooks/{index}/secret"},
                format="json",
            )
            assert response.status_code == status.HTTP_201_CREATED, response.json()

        response = self.client.post(
            destinations_url,
            {"type": "discord", "webhook_url": "https://discord.com/api/webhooks/one-too-many/secret"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert len(self.client.get(f"{self.url}/{self.alert.id}/destinations/").json()) == MAX_DESTINATIONS_PER_ALERT

    @parameterized.expand([("update", "patch"), ("destroy", "delete")])
    def test_a_moved_alert_a_list_filter_hides_is_never_served_from_its_copy(self, _name: str, method: str) -> None:
        response = getattr(self.client, method)(
            f"{self.url}/{self.alert.id}/?created_by={uuid4()}", {"name": "renamed"}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        assert self._copy().name == "alert"

    def _copy(self) -> Any:
        with team_scope(self.team.id):
            view = get_configuration(
                team_id=self.team.id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=self.copy_id
            )
        assert view is not None
        return view

    def _edit_on_the_platform(
        self, change: Callable[[PlatformAlertConfigurationEdit], PlatformAlertConfigurationEdit]
    ) -> None:
        # The platform API does not serve insight copies yet, so this calls the edit it would make.
        with team_scope(self.team.id):
            update_configuration(
                team_id=self.team.id,
                source_kinds=[SourceKind.INSIGHT.value],
                configuration_id=self.copy_id,
                change=change,
            )

    def _give_the_insight_a_breakdown(self) -> None:
        insight = Insight.objects.get(id=self.alert.insight_id)
        # A time series, because anomaly detection refuses the fixture's bold-number display before this check.
        assert insight.query is not None
        query = {key: value for key, value in insight.query.items() if key != "trendsFilter"}
        insight.query = {**query, "breakdownFilter": {"breakdown": "$browser", "breakdown_type": "event"}}
        insight.save(update_fields=["query"])

    @parameterized.expand([("native", True), ("copy", False)])
    def test_firing_per_breakdown_value_is_the_copys_grouping_and_other_edits_keep_it(
        self, _name: str, native: bool
    ) -> None:
        self._give_the_insight_a_breakdown()
        if native:
            self._forget_the_insight_row()
        alert_url = f"{self.url}/{self.copy_id if native else self.alert.id}"

        turned_on = self.client.patch(alert_url, {"fires_per_breakdown_value": True}, format="json")
        assert turned_on.status_code == status.HTTP_200_OK, turned_on.json()
        renamed = self.client.patch(alert_url, {"name": "renamed"}, format="json")
        assert renamed.status_code == status.HTTP_200_OK, renamed.json()

        assert self._copy().grouping == BREAKDOWN_GROUPING
        assert self.client.get(alert_url).json()["fires_per_breakdown_value"] is True

        turned_off = self.client.patch(alert_url, {"fires_per_breakdown_value": False}, format="json")
        assert turned_off.status_code == status.HTTP_200_OK, turned_off.json()
        assert (self._copy().grouping, turned_off.json()["fires_per_breakdown_value"]) == (Grouping(), False)
        if not native:
            logged = [
                (change["before"], change["after"])
                for row in ActivityLog.objects.filter(team_id=self.team.id, item_id=str(self.alert.id)).order_by(
                    "created_at"
                )
                for change in (row.detail or {}).get("changes") or []
                if change["field"] == "fires_per_breakdown_value"
            ]
            assert logged == [(False, True), (True, False)]

    @parameterized.expand(
        [
            ("insight_without_a_breakdown", False, None),
            ("anomaly_detector", True, {"type": "zscore", "threshold": 0.95, "window": 30}),
        ]
    )
    def test_firing_per_breakdown_value_is_refused_where_the_check_cannot_split_by_value(
        self, _name: str, breakdown: bool, detector: dict[str, Any] | None
    ) -> None:
        if breakdown:
            self._give_the_insight_a_breakdown()
        body: dict[str, Any] = {"fires_per_breakdown_value": True}
        if detector is not None:
            body["detector_config"] = detector

        response = self.client.patch(f"{self.url}/{self.alert.id}", body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "fires_per_breakdown_value"
        assert self._copy().grouping == Grouping()

    @parameterized.expand([("native", True), ("handed_over", False)])
    def test_a_create_can_fire_per_breakdown_value(self, _name: str, native: bool) -> None:
        self._give_the_insight_a_breakdown()
        with patch("products.alerts.backend.presentation.views.alert.creates_native_alert", return_value=native):
            response = self.client.post(
                self.url,
                {
                    "insight": self.alert.insight_id,
                    "name": "per value",
                    "subscribed_users": [self.user.id],
                    "condition": {"type": "absolute_value"},
                    "config": {"type": "TrendsAlertConfig", "series_index": 0},
                    "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 100}}},
                    "fires_per_breakdown_value": True,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["fires_per_breakdown_value"] is True
        with team_scope(self.team.id):
            page = list_configurations(
                team_id=self.team.id, source_kinds=[SourceKind.INSIGHT.value], limit=10, offset=0
            )
        (created,) = [view for view in page.configurations if view.name == "per value"]
        assert created.grouping == BREAKDOWN_GROUPING

    def test_each_subscriber_writer_keeps_the_copys_subscriber_destinations_in_step(self) -> None:
        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        handed_over = create_insight_alert(self.team, next_check_at=self.now + timedelta(minutes=3))
        handed_over.subscribed_users.add(other)

        def copied(alert_id: Any) -> Any:
            with team_scope(self.team.id):
                return subscriber_user_ids_by_public_id(team_id=self.team.id, public_ids=[alert_id])

        move_to_platform(handed_over, at=self.now)
        assert copied(handed_over.id) == {handed_over.id: (other.id,)}

        edit = self.client.patch(
            f"{self.url}/{self.alert.id}/", {"subscribed_users": [self.user.id, other.id]}, format="json"
        )
        assert edit.status_code == status.HTTP_200_OK, edit.json()
        assert copied(self.alert.id) == {self.alert.id: tuple(sorted([self.user.id, other.id]))}

        with team_scope(self.team.id):
            native = platform_testing.create_configuration(
                team_id=self.team.id,
                name="native",
                source_kind="insight",
                source_config={"insight_id": self.alert.insight_id},
                check_interval_minutes=1440,
                owner="platform",
                legacy_configuration_id=None,
            )
            set_subscriber_destinations(
                team_id=self.team.id,
                public_id=native.id,
                user_ids=[self.user.id, other.id],
                event_kinds=SUBSCRIBER_EVENT_KINDS,
                in_app_resource_type="insight",
                in_app_resource_id=self.alert.insight.short_id,
            )

        with self.captureOnCommitCallbacks(execute=True):
            OrganizationMembership.objects.get(user=other, organization=self.organization).delete()
        assert copied(self.alert.id) == {self.alert.id: (self.user.id,)}
        assert copied(handed_over.id) == {}
        assert copied(native.id) == {native.id: (self.user.id,)}
        # A cleanup that runs after the user joined again, such as a retry, leaves an alert the platform
        # owns alone, with an insight row or without one.
        with team_scope(self.team.id):
            for public_id in (self.alert.id, native.id):
                set_subscriber_destinations(
                    team_id=self.team.id,
                    public_id=public_id,
                    user_ids=[self.user.id, other.id],
                    event_kinds=SUBSCRIBER_EVENT_KINDS,
                    in_app_resource_type="insight",
                    in_app_resource_id=self.alert.insight.short_id,
                )
        self.organization.memberships.create(user=other)
        remove_departed_subscriber(
            organization_id=str(self.organization.id), user_id=other.id, alert_ids=[str(self.alert.id)]
        )
        assert copied(self.alert.id) == {self.alert.id: tuple(sorted([self.user.id, other.id]))}
        assert copied(native.id) == {native.id: tuple(sorted([self.user.id, other.id]))}

        # A subscription left on the row from before the move, which no read or write follows.
        AlertSubscription.objects.create(alert_configuration=self.alert, user=self.user)
        cleared = self.client.patch(f"{self.url}/{self.alert.id}/", {"subscribed_users": []}, format="json")
        assert cleared.status_code == status.HTTP_200_OK, cleared.json()
        assert cleared.json()["subscribed_users"] == []
        assert copied(self.alert.id) == {}
        assert first_subscriber_id(team_id=self.team.id, alert_id=self.alert.id) is None
        tested = self.client.post(f"{self.url}/{self.alert.id}/test-delivery/")
        assert tested.status_code == status.HTTP_409_CONFLICT, tested.json()

    def test_an_insight_edit_starts_from_the_copy_and_leaves_the_row_as_it_was(self) -> None:
        copy = self._copy()
        # Writes that bypass the API leave the row apart from the copy.
        AlertConfiguration.objects.filter(id=self.alert.id).update(skip_weekend=not copy.source_config["skip_weekend"])
        Threshold.objects.filter(alertconfiguration__id=self.alert.id).update(
            configuration={"type": "absolute", "bounds": {"upper": 999.0}}
        )
        row_before = AlertConfiguration.objects.get(id=self.alert.id)

        edit = self.client.patch(f"{self.url}/{self.alert.id}/", {"name": "Renamed"}, format="json")

        assert edit.status_code == status.HTTP_200_OK, edit.json()
        edited = self._copy()
        assert (edited.name, edited.source_config["skip_weekend"], edited.source_config["condition"]["threshold"]) == (
            "Renamed",
            copy.source_config["skip_weekend"],
            copy.source_config["condition"]["threshold"],
        )
        row = AlertConfiguration.objects.select_related("threshold").get(id=self.alert.id)
        assert (row.name, row.skip_weekend, row.threshold.configuration if row.threshold else None) == (
            row_before.name,
            row_before.skip_weekend,
            {"type": "absolute", "bounds": {"upper": 999.0}},
        )

    def test_an_insight_edit_keeps_the_settings_it_does_not_send_as_the_copy_holds_them(self) -> None:
        stored_config = self._copy().source_config
        # A platform edit names only the settings it sends, so the insight check settings stay as stored.
        self._edit_on_the_platform(
            lambda stored: replace(
                stored,
                name="Edited on the platform",
                source_config={key: stored_config[key] for key in ("insight_id", "condition")},
            )
        )
        assert self._copy().source_config["config"] == stored_config["config"] is not None
        insight_edit = self.client.patch(
            f"{self.url}/{self.alert.id}/",
            {"threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 200}}}},
            format="json",
        )

        assert insight_edit.status_code == status.HTTP_200_OK, insight_edit.json()
        assert insight_edit.json()["name"] == "Edited on the platform"
        copy = self._copy()
        assert (copy.name, copy.source_config["condition"]["threshold"]["bounds"]) == (
            "Edited on the platform",
            {"upper": 200},
        )

    @parameterized.expand(
        [
            ("rename", {"name": "Renamed"}, "firing"),
            (
                "threshold",
                {"threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 200}}}},
                "not_firing",
            ),
        ]
    )
    def test_an_insight_edit_to_a_copy_without_the_check_settings_ends_a_firing_only_on_a_real_change(
        self, _name: str, payload: dict[str, Any], state: str
    ) -> None:
        with team_scope(self.team.id):
            stored_config = self._copy().source_config
            older = {key: stored_config[key] for key in ("insight_id", "condition")}
            platform_testing.set_source_config(self.copy_id, older)
            platform_testing.start_firing(self.copy_id, team_id=self.team.id, at=self.now)

        response = self.client.patch(f"{self.url}/{self.alert.id}/", payload, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        with team_scope(self.team.id):
            instance = platform_testing.alert_for(self.copy_id)
        assert instance is not None
        assert instance.state == state

    @parameterized.expand(
        [
            (name, condition_change, settings_change)
            for name, condition_change, settings_change in [
                ("percentage_bound", {"threshold": {"type": "percentage", "bounds": {"upper": 0.5}}}, {}),
                # The insight API checks a detector against its insight and its access rules, so only it may set one.
                ("detector", {"detector": {"type": "zscore"}}, {}),
                ("series", {}, {"config": {"type": "TrendsAlertConfig", "series_index": 1}}),
                ("skip_weekend", {}, {"skip_weekend": True}),
                ("evaluation_delay", {}, {"evaluation_delay_intervals": 3}),
                ("investigation_agent", {}, {"investigation_agent_enabled": True}),
            ]
        ]
    )
    def test_a_platform_edit_only_the_insight_api_may_make_is_refused(
        self, _name: str, condition_change: dict[str, Any], settings_change: dict[str, Any]
    ) -> None:
        self._forget_the_insight_row()
        stored_config = self._copy().source_config

        def edit(stored: PlatformAlertConfigurationEdit) -> PlatformAlertConfigurationEdit:
            condition = {**stored.source_config["condition"], **condition_change}
            return replace(stored, source_config={**stored.source_config, **settings_change, "condition": condition})

        with pytest.raises(InvalidPlatformAlertEdit):
            self._edit_on_the_platform(edit)

        assert self._copy().source_config == stored_config

    @parameterized.expand(
        [
            ("rename", {"name": "Renamed"}, status.HTTP_200_OK, lambda copy: copy.name, "Renamed"),
            (
                "threshold",
                {"threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 200}}}},
                status.HTTP_200_OK,
                lambda copy: copy.source_config["condition"]["threshold"]["bounds"],
                {"upper": 200},
            ),
            (
                "cadence",
                {"calculation_interval": AlertCalculationInterval.HOURLY.value},
                status.HTTP_200_OK,
                lambda copy: copy.check_interval_minutes,
                60,
            ),
            ("snooze", {"snoozed_until": "1d"}, status.HTTP_200_OK, lambda copy: copy.snooze_until is not None, True),
            (
                "snooze_with_a_threshold",
                {"snoozed_until": "1d", "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 200}}}},
                status.HTTP_200_OK,
                lambda copy: copy.next_check_at >= copy.snooze_until,
                True,
            ),
            (
                "investigation_without_a_detector",
                {"investigation_agent_enabled": True},
                status.HTTP_400_BAD_REQUEST,
                lambda copy: copy.source_config["investigation_agent_enabled"],
                False,
            ),
            (
                "gating_without_the_agent",
                {"investigation_gates_notifications": True},
                status.HTTP_400_BAD_REQUEST,
                lambda copy: copy.source_config["investigation_gates_notifications"],
                False,
            ),
        ]
    )
    def test_the_insight_api_edits_an_alert_insight_keeps_no_row_for_with_its_checks(
        self,
        _name: str,
        payload: dict[str, Any],
        expected_status: int,
        read: Callable[[PlatformAlertConfigurationView], Any],
        expected: Any,
    ) -> None:
        self._forget_the_insight_row()
        self._edit_on_the_platform(lambda stored: replace(stored, name="native"))

        response = self.client.patch(f"{self.url}/{self.copy_id}/", payload, format="json")

        assert response.status_code == expected_status, response.json()
        assert read(self._copy()) == expected
        assert not AlertConfiguration.objects.filter(team=self.team).exists()

    def test_subscribers_of_an_alert_insight_keeps_no_row_for_are_its_destinations(self) -> None:
        self._forget_the_insight_row()
        other_insight = Insight.objects.create(
            team=self.team, name="Signups", short_id="signups", query=self.alert.insight.query
        )
        with team_scope(self.team.id):
            assign_native_creator(
                team_id=self.team.id,
                source_kinds=[SourceKind.INSIGHT.value],
                configuration_id=self.copy_id,
                created_by_id=User.objects.create_and_join(self.organization, "creator@example.com", None).id,
            )

        subscribed = self.client.patch(
            f"{self.url}/{self.copy_id}/", {"subscribed_users": [self.user.id]}, format="json"
        )
        moved = self.client.patch(f"{self.url}/{self.copy_id}/", {"insight": other_insight.id}, format="json")

        assert subscribed.status_code == status.HTTP_200_OK, subscribed.json()
        assert [user["id"] for user in subscribed.json()["subscribed_users"]] == [self.user.id]
        assert moved.status_code == status.HTTP_200_OK, moved.json()
        assert [user["id"] for user in moved.json()["subscribed_users"]] == [self.user.id]
        with team_scope(self.team.id):
            in_app = [
                destination.data
                for destination in list_alert_destinations(team_id=self.team.id, configuration_id=self.copy_id)
                if destination.data["type"] == DestinationType.IN_APP
            ]
        assert [(data["in_app_user_ids"], data["in_app_resource_id"]) for data in in_app] == [
            ([self.user.id], "signups")
        ]
        assert insight_short_ids_watched_by(team_id=self.team.id, user_id=self.user.id, limit=10) == ["signups"]
        denied = User.objects.create_and_join(self.organization, "denied@example.com", None)
        self.client.patch(f"{self.url}/{self.copy_id}/", {"subscribed_users": [self.user.id, denied.id]}, format="json")

        def can_view(access_control: UserAccessControl, *_args: object) -> bool:
            return access_control._user.id != denied.id

        with (
            patch.object(UserAccessControl, "check_access_level_for_object", autospec=True, side_effect=can_view),
            patch(
                "products.alerts.backend.presentation.views.alert.send_test_alert_email", return_value=True
            ) as mock_send,
        ):
            tested = self.client.post(f"{self.url}/{self.copy_id}/test-delivery/")
        assert (tested.status_code, tested.json()["email_recipient_count"]) == (status.HTTP_202_ACCEPTED, 1)
        assert mock_send.call_args.kwargs["recipients"] == [self.user.email]

        self.client.patch(f"{self.url}/{self.copy_id}/", {"subscribed_users": [denied.id]}, format="json")

        logged = ActivityLog.objects.filter(
            team_id=self.team.id,
            scope="AlertConfiguration",
            item_id=str(self.copy_id),
            detail__type="alert_subscription_change",
        ).order_by("created_at")
        assert [
            (
                row.activity,
                row.user_id,
                (row.detail or {})["context"]["subscriber_email"],
                (row.detail or {})["context"]["insight_name"],
            )
            for row in logged
        ] == [
            ("created", self.user.id, self.user.email, self.alert.insight.name),
            ("created", self.user.id, denied.email, "Signups"),
            ("deleted", self.user.id, self.user.email, "Signups"),
        ]

    def test_enabling_an_alert_insight_keeps_no_row_for_keeps_its_requested_start_time(self) -> None:
        self._forget_the_insight_row()
        with team_scope(self.team.id):
            platform_testing.set_enabled(self.copy_id, False)
            assign_native_creator(
                team_id=self.team.id,
                source_kinds=[SourceKind.INSIGHT.value],
                configuration_id=self.copy_id,
                created_by_id=self.user.id,
            )
        start = timezone.now() + timedelta(hours=3)

        response = self.client.patch(
            f"{self.url}/{self.copy_id}/",
            {"enabled": True, "schedule_start_time": start.strftime("%H:%M")},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        next_check_at = self._copy().next_check_at
        assert next_check_at is not None and next_check_at > timezone.now() + timedelta(hours=2)

    def test_an_anonymous_request_for_the_current_project_is_refused_not_failed(self) -> None:
        self.client.logout()

        response = self.client.get("/api/projects/@current/alerts/")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content

    @parameterized.expand([("moved", False), ("insight_keeps_no_row", True)])
    def test_a_terraform_read_shows_when_terraform_last_read_the_alert(self, _name: str, no_row: bool) -> None:
        alert_id = self.copy_id if no_row else self.alert.id
        if no_row:
            self._forget_the_insight_row()
        url = f"{self.url}/{alert_id}/"
        read_at = self.now + timedelta(minutes=1)

        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Terraform", user=self.user, secure_value=hash_key_value(key_value), scopes=["alert:write"]
        )

        with time_machine.travel(read_at, tick=False):
            self.client.get(
                url,
                headers={
                    "User-Agent": "posthog/terraform-provider; version: 1.0.40",
                    "Authorization": f"Bearer {key_value}",
                },
            )
        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["managed_via"] == {"terraform": _iso(read_at)}

    def test_renaming_a_firing_alert_insight_keeps_no_row_for_answers_with_its_state(self) -> None:
        with team_scope(self.team.id):
            platform_testing.start_firing(self.copy_id, team_id=self.team.id, at=timezone.now())
        self._forget_the_insight_row()

        response = self.client.patch(f"{self.url}/{self.copy_id}/", {"name": "Renamed"}, format="json")

        assert (response.status_code, response.json()["state"]) == (status.HTTP_200_OK, "Firing"), response.json()

    def test_an_edit_is_validated_against_the_copy_not_the_stale_row(self) -> None:
        insight = self.alert.insight
        insight.query = {**(insight.query or {}), "trendsFilter": {"display": "ActionsLineGraph"}}
        insight.save(update_fields=["query"])
        # A percentage threshold needs a relative condition, which the copy has and the row does not.
        with team_scope(self.team.id):
            stored_config = self._copy().source_config
            platform_testing.set_source_config(
                self.copy_id,
                {
                    **stored_config,
                    "condition": {**stored_config["condition"], "comparison": {"type": "relative_increase"}},
                },
            )
        percentage = {"type": "percentage", "bounds": {"upper": 0.5}}

        response = self.client.patch(
            f"{self.url}/{self.alert.id}/", {"threshold": {"configuration": percentage}}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._copy().source_config["condition"]["threshold"] == percentage

    def test_an_investigation_reads_a_moved_alert_as_its_copy_holds_it(self) -> None:
        with team_scope(self.team.id):
            stored_config = self._copy().source_config
            platform_testing.set_source_config(
                self.copy_id,
                {
                    **stored_config,
                    "config": {**stored_config["config"], "series_index": 1},
                    "investigation_inconclusive_action": "suppress",
                },
            )

        investigated = load_investigated_alert(self.team.id, self.alert.id)

        assert investigated is not None
        assert (
            investigated.id,
            (investigated.config or {}).get("series_index"),
            investigated.investigation_inconclusive_action,
        ) == (
            self.alert.id,
            1,
            "suppress",
        )

    @parameterized.expand([("another_member", True), ("nobody", False)])
    def test_a_moved_alerts_creator_is_the_one_its_copy_names(self, _name: str, has_creator: bool) -> None:
        other = User.objects.create_and_join(self.organization, "new-owner@example.com", None)
        AlertConfiguration.objects.filter(id=self.alert.id).update(created_by=self.user)
        with team_scope(self.team.id):
            platform_testing.set_created_by(self.copy_id, other.id if has_creator else None)

        creator = insight_alert_creator(team_id=self.team.id, alert_id=self.alert.id)
        edit = self.client.patch(f"{self.url}/{self.alert.id}/", {"name": "Renamed"}, format="json")

        assert edit.status_code == status.HTTP_200_OK, edit.json()
        expected = other.id if has_creator else None
        assert (creator, self._copy().created_by_id) == (expected, expected)

    def test_renaming_a_detector_alert_insight_keeps_no_row_for_keeps_it_without_a_threshold(self) -> None:
        insight = self.alert.insight
        insight.query = {**(insight.query or {}), "trendsFilter": {"display": "ActionsLineGraph"}}
        insight.save(update_fields=["query"])
        self._forget_the_insight_row()
        with team_scope(self.team.id):
            stored_config = self._copy().source_config
            platform_testing.set_source_config(
                self.copy_id,
                {
                    **stored_config,
                    "condition": {**stored_config["condition"], "threshold": None, "detector": {"type": "zscore"}},
                },
            )

        response = self.client.patch(f"{self.url}/{self.copy_id}/", {"name": "Renamed"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        copy = self._copy()
        assert (copy.name, copy.source_config["condition"]["threshold"]) == ("Renamed", None)

    @parameterized.expand(
        [
            (f"{kind}_{action}", kind, action)
            for kind in ("moved_with_a_threshold_row", "moved_without_a_threshold_row", "native")
            for action in ("list", "retrieve")
        ]
    )
    def test_the_thresholds_endpoint_lists_a_threshold_only_the_platform_holds(
        self, _name: str, kind: str, action: str
    ) -> None:
        if kind == "native":
            self._forget_the_insight_row()
            alert_id = self.copy_id
        else:
            if kind == "moved_without_a_threshold_row":
                AlertConfiguration.objects.filter(id=self.alert.id).update(threshold=None)
            alert_id = self.alert.id
        assert self.alert.threshold_id is not None
        if kind != "moved_with_a_threshold_row":
            Threshold.objects.filter(id=self.alert.threshold_id).delete()
        Threshold.objects.create(
            team=self.team, insight=self.alert.insight, configuration={"type": "absolute", "bounds": {"upper": 1.0}}
        )
        url = f"/api/projects/{self.team.id}/insights/{self.alert.insight_id}/thresholds/"

        response = self.client.get(url if action == "list" else f"{url}{alert_id}/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        thresholds = response.json()["results"] if action == "list" else [response.json()]
        assert [
            (threshold["id"], threshold["configuration"], [alert["id"] for alert in threshold["alerts"]])
            for threshold in thresholds
        ] == [(str(alert_id), self._copy().source_config["condition"]["threshold"], [str(alert_id)])]

    def test_a_create_the_platform_takes_keeps_its_threshold_only_on_the_copy(self) -> None:
        threshold = {"name": "Revenue bound", "configuration": {"type": "absolute", "bounds": {"upper": 100.0}}}
        thresholds_before = Threshold.objects.filter(team=self.team).count()

        created = self.client.post(
            self.url,
            {
                "insight": self.alert.insight_id,
                "subscribed_users": [self.user.id],
                "condition": {"type": "absolute_value"},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "name": "A new alert",
                "threshold": threshold,
            },
            format="json",
        )

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        alert_id = UUID(created.json()["id"])
        assert Threshold.objects.filter(team=self.team).count() == thresholds_before
        with team_scope(self.team.id):
            copy = get_configuration(
                team_id=self.team.id,
                source_kinds=[SourceKind.INSIGHT.value],
                configuration_id=platform_testing.copy_of(alert_id).id,
            )
        assert copy is not None
        condition = copy.source_config["condition"]
        assert (condition["threshold"], condition["threshold_name"]) == (threshold["configuration"], threshold["name"])
        read = self.client.get(f"{self.url}/{alert_id}/").json()["threshold"]
        listed = self.client.get(f"/api/projects/{self.team.id}/insights/{self.alert.insight_id}/thresholds/").json()
        listed_item = next(item for item in listed["results"] if item["id"] == str(alert_id))
        assert created.json()["threshold"] == read == {key: listed_item[key] for key in read}
        assert read["id"] == str(alert_id)

    @parameterized.expand([("moved_with_a_threshold_row",), ("moved_without_a_threshold_row",), ("native",)])
    def test_a_threshold_name_is_kept_on_the_copy(self, kind: str) -> None:
        if kind == "native":
            self._forget_the_insight_row()
            alert_id = self.copy_id
        else:
            if kind == "moved_without_a_threshold_row":
                AlertConfiguration.objects.filter(id=self.alert.id).update(threshold=None)
            alert_id = self.alert.id
        named = {"name": "Revenue bound", "configuration": {"type": "absolute", "bounds": {"upper": 50.0}}}
        bounds_only = {"configuration": {"type": "absolute", "bounds": {"upper": 60.0}}}

        for threshold in (named, bounds_only):
            edit = self.client.patch(f"{self.url}/{alert_id}/", {"threshold": threshold}, format="json")
            assert edit.status_code == status.HTTP_200_OK, edit.json()

        read = self.client.get(f"{self.url}/{alert_id}/").json()["threshold"]
        assert (read["name"], read["configuration"]["bounds"]["upper"]) == ("Revenue bound", 60.0)
        assert self._copy().source_config["condition"]["threshold_name"] == "Revenue bound"

    @parameterized.expand(
        [
            (f"{cap}_{kind}_{name}", cap, kind, editing_it, counted)
            for cap in ("alerts", "inventory", "ai_detector", "real_time")
            # A copy's row still says daily with no detector, which the caps must not follow.
            for kind in (
                "native",
                "copy",
                "copy_whose_row_is_gone",
                "copy_whose_row_says_insight_owns_it",
                # The insight stack edits and checks such a row, so the caps follow the row when the copy is stale.
                "stale_copy_whose_row_says_insight_owns_it",
            )
            for name, editing_it, counted in [("counted", False, True), ("left_out_of_its_own_edit", True, False)]
            # An edit is not checked against the alerts limit, and the inventory has no edit.
            if not (cap in ("alerts", "inventory") and editing_it)
        ]
    )
    def test_the_plan_caps_count_an_alert_the_platform_owns_from_the_platform(
        self, _name: str, cap: str, kind: str, editing_it: bool, counted: bool
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ALERTS, "name": "Alerts", "limit": 1},
            {"key": AvailableFeature.REAL_TIME_ALERTS, "name": "Real-time alerts", "limit": 1},
        ]
        self.organization.save()
        native = kind == "native"
        stale_copy = kind.startswith("stale")
        if native:
            self._forget_the_insight_row()
        elif kind == "copy_whose_row_is_gone":
            AlertConfiguration.objects.filter(id=self.alert.id).delete()
        elif kind.endswith("copy_whose_row_says_insight_owns_it"):
            row_settings: dict[str, Any] = {}
            if cap == "ai_detector":
                row_settings["detector_config"] = {"type": "llm"}
            elif cap == "real_time" and stale_copy:
                row_settings["calculation_interval"] = AlertCalculationInterval.REAL_TIME
            AlertConfiguration.objects.filter(id=self.alert.id).update(owner=PlatformAlertOwner.SOURCE, **row_settings)
        with team_scope(self.team.id):
            if cap == "ai_detector" and not stale_copy:
                stored_config = self._copy().source_config
                platform_testing.set_source_config(
                    self.copy_id,
                    {**stored_config, "condition": {**stored_config["condition"], "detector": {"type": "llm"}}},
                )
            elif cap == "real_time" and not stale_copy:
                platform_testing.set_check_interval_minutes(self.copy_id, REAL_TIME_CADENCE_MINUTES)
        excluded = str(self.copy_id if native else self.alert.id) if editing_it else None

        if cap == "real_time":
            # The limit of 1 tells counted from not counted, but not one count from two.
            is_counted = (
                AlertConfiguration.check_real_time_alert_limit(self.team.id, self.organization, exclude_id=excluded)
                is not None
            )
            assert is_counted is counted
            return
        if cap == "alerts":
            count = AlertConfiguration.team_alert_count(self.team.id)
        elif cap == "inventory":
            inventory = alert_inventory(team_id=self.team.id, recent_limit=10)
            assert len(inventory.recent) == inventory.enabled_count == inventory.total_count
            count = inventory.total_count
        else:
            count = count_enabled_llm_alerts(team_id=self.team.id, exclude_alert_id=excluded)

        # Both stacks run a split alert's charged checks, so the AI cap counts its row and its copy.
        both_sides_charged = cap == "ai_detector" and kind == "copy_whose_row_says_insight_owns_it"
        assert count == (0 if not counted else 2 if both_sides_charged else 1)

    @parameterized.expand(
        [
            ("does_not_count_it_against_itself", True, {}),
            ("is_admitted_at_the_cadence_it_moves_to", False, {"calculation_interval": "hourly"}),
        ]
    )
    def test_turning_on_a_real_time_alert_insight_keeps_no_row_for(
        self, _name: str, on_the_plan: bool, payload: dict[str, Any]
    ) -> None:
        self.organization.available_product_features = (
            [{"key": AvailableFeature.REAL_TIME_ALERTS, "name": "Real-time alerts", "limit": 1}] if on_the_plan else []
        )
        self.organization.save()
        self._forget_the_insight_row()
        with team_scope(self.team.id):
            platform_testing.set_check_interval_minutes(self.copy_id, REAL_TIME_CADENCE_MINUTES)
            platform_testing.set_enabled(self.copy_id, False)
            assign_native_creator(
                team_id=self.team.id,
                source_kinds=[SourceKind.INSIGHT.value],
                configuration_id=self.copy_id,
                created_by_id=self.user.id,
            )

        response = self.client.patch(f"{self.url}/{self.copy_id}/", {"enabled": True, **payload}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._copy().enabled is True

    @parameterized.expand(
        [
            ("row", "row"),
            ("row_drifted", "row_drifted"),
            ("native", "native"),
            ("copy_whose_row_is_deleted", "row_deleted"),
        ]
    )
    def test_a_snooze_from_slack_mutes_the_platform_copy(self, _name: str, kept_as: str) -> None:
        if kept_as == "native":
            self._forget_the_insight_row()
        elif kept_as == "row_drifted":
            AlertConfiguration.objects.filter(id=self.alert.id).update(name="Renamed")
        elif kept_as == "row_deleted":
            AlertConfiguration.objects.filter(id=self.alert.id).delete()

        # The snooze menu of an alert with no insight row carries its platform alert's id.
        public_id = self.copy_id if kept_as == "native" else self.alert.id
        outcome = snooze_alert_from_slack(public_id, user=self.user, duration="1d")

        assert outcome == "snoozed"
        assert self._copy().snooze_until is not None
        if kept_as in ("row", "row_drifted"):
            self.alert.refresh_from_db()
            assert (self._copy().name, self.alert.snoozed_until) == ("alert", None)
            # The platform's history records the snooze, so the row keeps no check for it.
            assert not AlertCheck.objects.filter(alert_configuration_id=self.alert.id).exists()
        if kept_as != "native":
            logged = ActivityLog.objects.filter(
                team_id=self.team.id, scope="AlertConfiguration", item_id=str(self.alert.id), activity="updated"
            ).get()
            assert (logged.user, [change["field"] for change in (logged.detail or {})["changes"]]) == (
                self.user,
                ["snoozed_until"],
            )

    def test_a_snooze_through_the_api_writes_no_check_to_an_owned_alerts_row(self) -> None:
        snoozed = self.client.patch(
            f"{self.url}/{self.alert.id}/", {"snoozed_until": (self.now + timedelta(hours=1)).isoformat()}
        )

        assert snoozed.status_code == status.HTTP_200_OK, snoozed.json()
        assert self._copy().snooze_until is not None
        assert not AlertCheck.objects.filter(alert_configuration_id=self.alert.id).exists()

    @parameterized.expand([("copy_off", True, False, "disabled"), ("row_off", False, True, "snoozed")])
    def test_a_snooze_from_slack_follows_whether_the_copy_is_on(
        self, _name: str, row_on: bool, copy_on: bool, expected: str
    ) -> None:
        AlertConfiguration.objects.filter(id=self.alert.id).update(enabled=row_on)
        with team_scope(self.team.id):
            platform_testing.set_enabled(self.copy_id, copy_on)

        outcome = snooze_alert_from_slack(self.alert.id, user=self.user, duration="1d")

        assert outcome == expected
        self.alert.refresh_from_db()
        copy = self._copy()
        assert (self.alert.snoozed_until, copy.enabled, copy.snooze_until is not None) == (
            None,
            copy_on,
            expected == "snoozed",
        )

    def test_a_snooze_the_platform_refuses_leaves_both_rows_unsnoozed(self) -> None:
        with patch(
            "products.alerts.backend.platform_ownership.on_updated",
            side_effect=PlatformCannotOwn("The alerts platform cannot run this alert."),
        ):
            outcome = snooze_alert_from_slack(self.alert.id, user=self.user, duration="1d")

        assert outcome == "not_snoozable"
        self.alert.refresh_from_db()
        assert (self.alert.snoozed_until, self._copy().snooze_until) == (None, None)

    @parameterized.expand(
        [
            ("to_real_time", {"calculation_interval": AlertCalculationInterval.REAL_TIME.value}, True),
            ("threshold", {"threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 50}}}}, True),
            ("name_only", {"name": "Renamed"}, False),
        ]
    )
    def test_an_edit_reschedules_the_copy_when_it_reschedules_the_insight_alert(
        self, _name: str, edit: dict[str, Any], rescheduled: bool
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.REAL_TIME_ALERTS, "name": "Real-time alerts"}
        ]
        self.organization.save()
        with team_scope(self.team.id):
            due_before = platform_testing.copy_of(self.alert.id).next_check_at
        requested_at = datetime.now(UTC)

        response = self.client.patch(f"{self.url}/{self.alert.id}/", edit, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        with team_scope(self.team.id):
            due_after = platform_testing.copy_of(self.alert.id).next_check_at
        assert due_before is not None and due_after is not None
        if rescheduled:
            assert requested_at + timedelta(minutes=1) <= due_after < due_before
        else:
            assert due_after == due_before

    @parameterized.expand([("a_team_on_the_platform", "platform"), ("a_team_with_no_other_alert", None)])
    def test_a_new_alert_starts_on_the_platform_and_the_insight_stack_never_checks_it(
        self, _name: str, team_owner: str | None
    ) -> None:
        insight = create_insight_alert(self.team).insight
        if team_owner is None:
            AlertConfiguration.objects.filter(team_id=self.team.id).delete()
        else:
            AlertConfiguration.objects.filter(team_id=self.team.id).update(
                owner=team_owner, owner_changed_at=self.now - timedelta(days=30)
            )

        response = self.client.post(
            f"{self.url}",
            {
                "insight": insight.id,
                "subscribed_users": [self.user.id],
                "condition": {"type": "absolute_value"},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "name": "A new alert",
                "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 100}}},
                "calculation_interval": "daily",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        created = AlertConfiguration.objects.get(id=response.json()["id"])
        assert created.owner == "platform"
        assert not AlertConfiguration.objects.filter(
            due_insight_alerts_q(timezone.now() + timedelta(days=1)), id=created.id
        ).exists()
        assert [user["id"] for user in response.json()["subscribed_users"]] == [self.user.id]
        with team_scope(self.team.id):
            assert subscriber_user_ids_by_public_id(team_id=self.team.id, public_ids=[created.id]) == {
                created.id: (self.user.id,)
            }

    @parameterized.expand(
        [
            ("hourly", {"calculation_interval": "hourly"}, (60, None, None), None),
            (
                "weekly_from_a_start_time",
                {"calculation_interval": "weekly", "schedule_start_time": "09:30"},
                (60 * 24 * 7, "week", "09:30"),
                None,
            ),
            (
                "snoozed",
                {"calculation_interval": "hourly", "snoozed_until": "2099-01-01T00:00:00Z"},
                (60, None, None),
                datetime(2099, 1, 1, tzinfo=UTC),
            ),
        ]
    )
    def test_a_create_in_a_team_creating_native_alerts_writes_only_the_platform(
        self,
        _name: str,
        schedule: dict[str, str],
        cadence: tuple[int, str | None, str | None],
        snooze_until: datetime | None,
    ) -> None:
        insight = create_insight_alert(self.team).insight
        payload = {
            "insight": insight.id,
            "subscribed_users": [self.user.id],
            "condition": {"type": "absolute_value"},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "A new alert",
            "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 100}}},
            **schedule,
        }
        row = self.client.post(f"{self.url}", payload, format="json")
        rows_before = AlertConfiguration.objects.filter(team=self.team).count()

        with patch("products.alerts.backend.platform_ownership.posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(f"{self.url}", payload, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert AlertConfiguration.objects.filter(team=self.team).count() == rows_before
        created_id = UUID(response.json()["id"])
        with team_scope(self.team.id):
            created = get_configuration(
                team_id=self.team.id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=created_id
            )
        assert created is not None
        assert (created.legacy_configuration_id, created.created_by_id) == (None, self.user.id)
        assert (created.check_interval_minutes, created.recurrence_unit, created.anchor_time) == cadence
        assert created.snooze_until == snooze_until
        assert (response.json()["snoozed_until"] is not None) == (snooze_until is not None)
        assert created.source_config["condition"]["threshold"]["bounds"] == {"upper": 100}
        assert set(response.json()) == set(row.json())
        assert [user["id"] for user in response.json()["subscribed_users"]] == [self.user.id]
        assert subscriber_user_ids_by_public_id(team_id=self.team.id, public_ids=[created_id]) == {
            created_id: (self.user.id,)
        }

    def test_the_insight_api_embeds_alerts_insight_keeps_no_row_for_in_one_read_per_page(self) -> None:
        def create_native_alert(insight: Insight | None = None) -> tuple[int, str]:
            insight = insight or Insight.objects.create(team=self.team, query=self.alert.insight.query)
            with patch(
                "products.alerts.backend.platform_ownership.posthoganalytics.feature_enabled", return_value=True
            ):
                created = self.client.post(
                    self.url,
                    {
                        "insight": insight.id,
                        "subscribed_users": [self.user.id],
                        "condition": {"type": "absolute_value"},
                        "config": {"type": "TrendsAlertConfig", "series_index": 0},
                        "name": "A new alert",
                        "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 100}}},
                    },
                    format="json",
                )
            assert created.status_code == status.HTTP_201_CREATED, created.json()
            return insight.id, created.json()["id"]

        self.organization.available_product_features = [{"key": AvailableFeature.ALERTS, "name": "Alerts"}]
        self.organization.save()
        insights_url = f"/api/environments/{self.team.id}/insights/"
        insight_id, alert_id = create_native_alert()

        retrieved = self.client.get(f"{insights_url}{insight_id}/")
        with CaptureQueriesContext(connection) as one_native:
            listed = self.client.get(insights_url)
        create_native_alert()
        create_native_alert()
        with CaptureQueriesContext(connection) as three_native:
            self.client.get(insights_url)

        embedded = [
            (alert["id"], alert["threshold"]["configuration"]["bounds"]) for alert in retrieved.json()["alerts"]
        ]
        assert embedded == [(alert_id, {"upper": 100})]
        listed_alerts = {
            insight["id"]: [alert["id"] for alert in insight["alerts"]] for insight in listed.json()["results"]
        }
        assert listed_alerts[insight_id] == [alert_id]
        assert len(three_native.captured_queries) == len(one_native.captured_queries)

        watched = Insight.objects.get(id=insight_id)
        create_native_alert(watched)
        create_native_alert(watched)
        retrieved_three = self.client.get(f"{insights_url}{insight_id}/")
        assert len(retrieved_three.json()["alerts"]) == 3

        sharing = SharingConfiguration.objects.create(team=self.team, insight=watched, enabled=True)
        self.client.logout()
        shared = self.client.get(f"{insights_url}{insight_id}/?sharing_access_token={sharing.access_token}")
        assert shared.status_code == status.HTTP_200_OK, shared.json()
        assert shared.json()["alerts"] == []

    def test_the_insight_api_embeds_a_moved_alert_as_the_platform_holds_it(self) -> None:
        self._edit_on_the_platform(lambda stored: replace(stored, name="Edited on the platform", enabled=False))
        AlertConfiguration.objects.filter(id=self.alert.id).update(name="Drifted", enabled=True)

        retrieved = self.client.get(f"/api/environments/{self.team.id}/insights/{self.alert.insight_id}/")

        assert [(alert["id"], alert["name"], alert["enabled"]) for alert in retrieved.json()["alerts"]] == [
            (str(self.alert.id), "Edited on the platform", False)
        ]

    def test_the_insight_api_embeds_no_native_alert_that_moved_to_another_insight(self) -> None:
        listed_on = Insight.objects.create(team=self.team, query=self.alert.insight.query)
        moved_to = Insight.objects.create(team=self.team, query=self.alert.insight.query)
        with patch("products.alerts.backend.platform_ownership.posthoganalytics.feature_enabled", return_value=True):
            created = self.client.post(
                self.url,
                {
                    "insight": moved_to.id,
                    "subscribed_users": [],
                    "condition": {"type": "absolute_value"},
                    "config": {"type": "TrendsAlertConfig", "series_index": 0},
                    "name": "Moved",
                    "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 100}}},
                },
                format="json",
            )
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        # The alert moves between the read that lists it under an insight and the read of its settings.
        with patch(
            "products.alerts.backend.facade.platform.native_insight_alert_ids_by_insight",
            return_value={listed_on.id: [UUID(created.json()["id"])]},
        ):
            retrieved = self.client.get(f"/api/environments/{self.team.id}/insights/{listed_on.id}/")

        assert retrieved.status_code == status.HTTP_200_OK, retrieved.json()
        assert retrieved.json()["alerts"] == []

    def test_a_native_alerts_activity_names_its_insight_after_it_is_deleted(self) -> None:
        insight = Insight.objects.create(team=self.team, name="Signups", query=self.alert.insight.query)
        with patch("products.alerts.backend.platform_ownership.posthoganalytics.feature_enabled", return_value=True):
            created = self.client.post(
                self.url,
                {
                    "insight": insight.id,
                    "subscribed_users": [],
                    "condition": {"type": "absolute_value"},
                    "config": {"type": "TrendsAlertConfig", "series_index": 0},
                    "name": "A new alert",
                    "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 100}}},
                },
                format="json",
            )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        deleted = self.client.delete(f"{self.url}/{created.json()['id']}/")

        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        logged = ActivityLog.objects.filter(
            team_id=self.team.id, scope="PlatformAlertConfiguration", item_id=created.json()["id"]
        )
        assert sorted((row.activity, (row.detail or {}).get("context")) for row in logged) == [
            (
                activity,
                {
                    "source_kind": "insight",
                    "alert_id": created.json()["id"],
                    "source_id": insight.short_id,
                    "source_name": "Signups",
                },
            )
            for activity in ("created", "deleted")
        ]

    def test_taking_ownership_of_a_moved_alert_makes_the_new_owner_its_copys_creator(self) -> None:
        former_owner = User.objects.create_and_join(self.organization, "former-owner@example.com", None)
        AlertConfiguration.objects.filter(id=self.alert.id).update(created_by=former_owner)
        with team_scope(self.team.id):
            platform_testing.set_created_by(self.copy_id, former_owner.id)

        subscribed = self.client.patch(
            f"{self.url}/{self.alert.id}/", {"subscribed_users": [former_owner.id]}, format="json"
        )
        assert subscribed.status_code == status.HTTP_200_OK, subscribed.json()

        response = self.client.post(f"{self.url}/{self.alert.id}/take_ownership/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._copy().created_by_id == self.user.id
        assert [user["id"] for user in response.json()["subscribed_users"]] == [former_owner.id]

    def _forget_the_insight_row(self) -> None:
        with team_scope(self.team.id):
            platform_testing.forget_source_row(self.copy_id)
        AlertConfiguration.objects.filter(id=self.alert.id).delete()

    @parameterized.expand(
        [
            (f"{name}_{kind}", detector, rolled_out, series_index, expected, kind == "native")
            for name, detector, rolled_out, series_index, expected in [
                ("statistical_alert", None, True, None, status.HTTP_200_OK),
                # Its checks would run as the requester, who is not on the AI detector's rollout.
                ("ai_alert_without_the_rollout", {"type": "llm"}, False, None, status.HTTP_400_BAD_REQUEST),
                ("series_gone_from_the_insight", None, True, 5, status.HTTP_400_BAD_REQUEST),
            ]
            for kind in ("native", "copy")
        ]
    )
    def test_taking_ownership_of_an_alert_the_platform_owns_writes_only_the_platform(
        self,
        _name: str,
        detector: dict[str, Any] | None,
        rolled_out: bool,
        series_index: int | None,
        expected: int,
        native: bool,
    ) -> None:
        former_member = User.objects.create_user(email="former-member@example.com", first_name="", password=None)
        with team_scope(self.team.id):
            stored_config = self._copy().source_config
            config = (
                stored_config["config"]
                if series_index is None
                else {**stored_config["config"], "series_index": series_index}
            )
            platform_testing.set_source_config(
                self.copy_id,
                {**stored_config, "config": config, "condition": {**stored_config["condition"], "detector": detector}},
            )
            platform_testing.set_enabled(self.copy_id, False)
            platform_testing.set_created_by(self.copy_id, former_member.id)
        if native:
            self._forget_the_insight_row()
        row_before = None if native else AlertConfiguration.objects.get(id=self.alert.id)
        public_id = self.copy_id if native else self.alert.id

        with patch(
            "products.alerts.backend.llm_detector_limits.posthoganalytics.feature_enabled", return_value=rolled_out
        ):
            response = self.client.post(f"{self.url}/{public_id}/take_ownership/")

        assert response.status_code == expected, response.json()
        copy = self._copy()
        taken = expected == status.HTTP_200_OK
        assert (copy.created_by_id, copy.enabled) == ((self.user.id, True) if taken else (former_member.id, False))
        if taken:
            assert (response.json()["created_by"]["id"], response.json()["enabled"]) == (self.user.id, True)
            assert ActivityLog.objects.filter(
                scope="AlertConfiguration", item_id=str(public_id), activity="took_ownership", user=self.user
            ).exists()
        if row_before is not None:
            row = AlertConfiguration.objects.get(id=self.alert.id)
            assert (row.created_by_id, row.enabled) == (row_before.created_by_id, row_before.enabled)

    @parameterized.expand(
        [
            (f"{name}_{kind}", reader, enabled, expected, kind)
            for name, reader, enabled, expected in [
                ("team", "team_of", True, True),
                # A snooze from Slack resolves the team first, and a switched-off alert answers it with "disabled".
                ("team_of_a_switched_off_alert", "team_of", False, True),
                ("enabled_insights", "enabled_alert_insights", True, True),
                ("enabled_insights_skip_a_switched_off_alert", "enabled_alert_insights", False, False),
                ("enabled_given_insights", "enabled_alerts_of_given_insights", True, True),
                ("enabled_list", "enabled_alerts_list", True, True),
                ("enabled_list_skips_a_switched_off_alert", "enabled_alerts_list", False, False),
                ("watched_insights", "insights_the_creator_watches", True, True),
                # The cleanup of generated insights keeps an insight any alert points at, on or off.
                ("insights_with_alerts", "insights_with_alerts", True, True),
                ("insights_with_alerts_include_a_switched_off_alert", "insights_with_alerts", False, True),
            ]
            for kind in ("native", "copy", "copy_whose_row_is_deleted")
        ]
    )
    def test_the_facade_readers_read_an_alert_the_platform_owns_from_the_platform(
        self, _name: str, reader: str, enabled: bool, expected: bool, kind: str
    ) -> None:
        if kind == "native":
            self._forget_the_insight_row()
        elif kind == "copy":
            # A row that drifted from its copy, which the readers must not follow.
            AlertConfiguration.objects.filter(id=self.alert.id).update(enabled=not enabled, created_by=self.user)
        else:
            AlertConfiguration.objects.filter(id=self.alert.id).delete()
        public_id = self.copy_id if kind == "native" else self.alert.id
        with team_scope(self.team.id):
            platform_testing.set_enabled(self.copy_id, enabled)
            platform_testing.set_created_by(self.copy_id, self.user.id)
        insight = self.alert.insight
        reads: dict[str, Callable[[], bool]] = {
            "team_of": lambda: get_alert_team_id(public_id) == self.team.id,
            "enabled_alert_insights": lambda: insight.id in enabled_alert_insight_ids(team_ids=[self.team.id]),
            "enabled_alerts_of_given_insights": lambda: (
                insight_ids_with_enabled_alerts(team_id=self.team.id, insight_ids=[insight.id]) == {insight.id}
            ),
            "enabled_alerts_list": lambda: (
                [alert.id for alert in list_enabled_alerts(self.team, self.user, limit=10)] == [public_id]
            ),
            "insights_the_creator_watches": lambda: (
                insight_short_ids_watched_by(team_id=self.team.id, user_id=self.user.id, limit=10) == [insight.short_id]
            ),
            "insights_with_alerts": lambda: insight_ids_with_alerts([insight.id]) == {insight.id},
        }

        assert reads[reader]() is expected

    @parameterized.expand([("copy_on", True), ("copy_off", False)])
    def test_a_subscriber_watches_a_moved_alert_behind_newer_alerts(self, _name: str, copy_on: bool) -> None:
        subscriber = User.objects.create_and_join(self.organization, "subscriber@example.com", None)
        with team_scope(self.team.id):
            set_subscriber_destinations(
                team_id=self.team.id,
                public_id=self.alert.id,
                user_ids=[subscriber.id],
                event_kinds=SUBSCRIBER_EVENT_KINDS,
                in_app_resource_type="insight",
                in_app_resource_id=self.alert.insight.short_id,
            )
            platform_testing.set_enabled(self.copy_id, copy_on)
            for _ in range(WATCHED_ROWS_PER_INSIGHT):
                newer = Insight.objects.create(team=self.team, query=self.alert.insight.query)
                platform_testing.create_configuration(
                    team_id=self.team.id,
                    name="newer",
                    source_kind=SourceKind.INSIGHT,
                    source_config={"insight_id": newer.id},
                    check_interval_minutes=60 * 24,
                    recurrence_unit="day",
                    owner=PlatformAlertOwner.PLATFORM,
                )

        watched = insight_short_ids_watched_by(team_id=self.team.id, user_id=subscriber.id, limit=1)

        assert watched == ([self.alert.insight.short_id] if copy_on else [])

    @parameterized.expand(
        [
            (f"{situation}_{kind}", situation, listed, kind == "native")
            for situation, listed in [
                ("firing", True),
                ("not_firing", False),
                ("snoozed", False),
                ("errored_check", False),
                ("switched_off", False),
            ]
            for kind in ("native", "copy")
        ]
    )
    def test_todays_firing_alerts_list_an_alert_the_platform_owns_while_it_fires(
        self, _name: str, situation: str, listed: bool, native: bool
    ) -> None:
        if native:
            self._forget_the_insight_row()
        else:
            AlertConfiguration.objects.filter(id=self.alert.id).update(
                state=AlertState.NOT_FIRING if listed else AlertState.FIRING, created_by=self.user
            )
        public_id = self.copy_id if native else self.alert.id
        with team_scope(self.team.id):
            platform_testing.set_created_by(self.copy_id, self.user.id)
            if situation != "not_firing":
                platform_testing.start_firing(self.copy_id, team_id=self.team.id, at=self.now)
            if situation == "errored_check":
                platform_testing.set_check_status(self.copy_id, "errored")
            if situation == "switched_off":
                platform_testing.set_enabled(self.copy_id, False)
        if situation == "snoozed":
            snoozed = self.client.patch(
                f"{self.url}/{public_id}/", {"snoozed_until": (self.now + timedelta(hours=1)).isoformat()}
            )
            assert snoozed.status_code == status.HTTP_200_OK, snoozed.json()

        firing = list_firing_alerts_created_by(self.team, self.user, include_metrics_insights=True, limit=10)
        errored = list_errored_alerts(self.team, UserAccessControl(self.user, team=self.team), limit=10)

        assert [alert.id for alert in firing] == ([public_id] if listed else [])
        assert [alert.id for alert in errored] == ([public_id] if situation == "errored_check" else [])

    def test_taking_ownership_of_an_ai_alert_insight_keeps_no_row_for_reads_it_under_the_lock(self) -> None:
        insight = self.alert.insight
        insight.query = {**(insight.query or {}), "trendsFilter": {"display": "ActionsLineGraph"}}
        insight.save(update_fields=["query"])
        create_insight_alert(self.team, detector_config={"type": "llm"}, enabled=True)
        with team_scope(self.team.id):
            stored_config = self._copy().source_config
            platform_testing.set_source_config(
                self.copy_id,
                {**stored_config, "condition": {**stored_config["condition"], "detector": {"type": "llm"}}},
            )
        self._forget_the_insight_row()
        with team_scope(self.team.id):
            view = rowless_insight_alert_view(self.team.id, self.copy_id)
            assert view is not None
            seen_enabled = AlertConfiguration.from_platform_view(view, team_id=self.team.id)
            assert seen_enabled is not None and seen_enabled.enabled
            platform_testing.set_enabled(self.copy_id, False)

        with (
            patch.object(AlertViewSet, "_alert_or_native", return_value=seen_enabled),
            patch("products.alerts.backend.llm_detector_limits.posthoganalytics.feature_enabled", return_value=True),
            patch("products.alerts.backend.llm_detector_limits.max_llm_alerts_per_team", return_value=1),
        ):
            response = self.client.post(f"{self.url}/{self.copy_id}/take_ownership/")

        assert (response.status_code, response.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "detector_config")
        assert self._copy().enabled is False

    @parameterized.expand([("row", False), ("insight_keeps_no_row_for", True)])
    def test_simulate_reads_a_saved_alert_only_with_the_insight_it_watches(self, _name: str, native: bool) -> None:
        other_insight = create_insight_alert(self.team).insight
        if native:
            self._forget_the_insight_row()
        alert_id = str(self.copy_id if native else self.alert.id)

        with patch(
            "products.alerts.backend.presentation.views.alert.simulate_detector_on_insight",
            side_effect=ValueError("simulated"),
        ):
            elsewhere = self.client.post(
                f"{self.url}/simulate/", {"insight": other_insight.id, "alert": alert_id}, format="json"
            )
            watched = self.client.post(
                f"{self.url}/simulate/", {"insight": self.alert.insight_id, "alert": alert_id}, format="json"
            )

        assert elsewhere.json()["attr"] == "alert", elsewhere.json()
        assert watched.json()["detail"] == "simulated", watched.json()

    @parameterized.expand([("created_with_no_row", True), ("copy_whose_row_is_deleted", False)])
    def test_destinations_of_an_alert_insight_keeps_no_row_for_match_its_public_id(
        self, _name: str, created_with_no_row: bool
    ) -> None:
        integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"authed_user": {"id": "u"}},
            sensitive_config={"access_token": "xoxb-test"},
        )
        if created_with_no_row:
            self._forget_the_insight_row()
            public_id = self.copy_id
        else:
            AlertConfiguration.objects.filter(id=self.alert.id).delete()
            public_id = self.alert.id
        alert_url = f"{self.url}/{public_id}"
        slack = {
            "type": "slack",
            "slack_workspace_id": integration.id,
            "slack_channel_id": "C123",
            "slack_channel_name": "product-alerts",
        }

        created = self.client.post(f"{alert_url}/destinations/", slack, format="json")
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        destination_id = created.json()["id"]
        assert created.json()["hog_function_ids"] == []
        assert [destination["id"] for destination in self.client.get(f"{alert_url}/destinations/").json()] == [
            destination_id
        ]
        again = self.client.post(f"{alert_url}/destinations/", slack, format="json")
        assert again.status_code == status.HTTP_400_BAD_REQUEST, again.json()
        assert again.json()["detail"] == "This alert already sends to this destination."

        deleted = self.client.post(
            f"{alert_url}/destinations/delete/", {"destination_ids": [destination_id]}, format="json"
        )

        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        assert self.client.get(f"{alert_url}/destinations/").json() == []
        logged = ActivityLog.objects.filter(
            team_id=self.team.id,
            scope="AlertConfiguration",
            item_id=str(public_id),
            detail__type="alert_destination_change",
        ).order_by("created_at")
        assert [
            (
                row.user_id,
                [(change["action"], change["before"] or change["after"]) for change in (row.detail or {})["changes"]],
            )
            for row in logged
        ] == [
            (self.user.id, [("created", {"id": destination_id, "type": "slack"})]),
            (self.user.id, [("deleted", {"id": destination_id, "type": "slack"})]),
        ]

    def _destination(self, alert_id: UUID | None = None) -> HogFunction:
        return HogFunction.objects.create(
            team=self.team,
            type="internal_destination",
            name="Slack",
            hog="return event",
            enabled=True,
            filters={
                "events": [{"id": "$insight_alert_firing", "type": "events"}],
                "properties": [
                    {"key": "alert_id", "value": str(alert_id or self.alert.id), "operator": "exact", "type": "event"}
                ],
            },
        )

    @parameterized.expand([("alert_api",), ("insight_delete",), ("alert_api_with_no_insight_row",)])
    def test_deleting_a_moved_alert_deletes_its_copy_and_destinations(self, route: str) -> None:
        native = route == "alert_api_with_no_insight_row"
        if native:
            self._forget_the_insight_row()
        destination = self._destination(self.copy_id if native else None)

        async def run_cleanup_inline(inputs: NativeCleanupInputs) -> None:
            for configuration_id in native_alert_ids(inputs):
                delete_native_alert(inputs.team_id, configuration_id)

        with (
            patch("products.alerts.backend.platform_native_cleanup._start", side_effect=run_cleanup_inline),
            self.captureOnCommitCallbacks(execute=True),
        ):
            if route != "insight_delete":
                response = self.client.delete(f"{self.url}/{self.copy_id if native else self.alert.id}/")
            else:
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/insights/{self.alert.insight_id}", {"deleted": True}
                )

        assert response.status_code in (status.HTTP_204_NO_CONTENT, status.HTTP_200_OK)
        destination.refresh_from_db()
        with team_scope(self.team.id):
            copy = get_configuration(
                team_id=self.team.id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=self.copy_id
            )
        assert (copy, destination.deleted, AlertConfiguration.objects.filter(id=self.alert.id).exists()) == (
            None,
            True,
            False,
        )

    def test_deleting_an_alert_row_directly_leaves_its_copy_and_destinations(self) -> None:
        destination = self._destination()

        with self.captureOnCommitCallbacks(execute=True):
            AlertConfiguration.objects.get(id=self.alert.id).delete()

        destination.refresh_from_db()
        with team_scope(self.team.id):
            copy = get_configuration(
                team_id=self.team.id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=self.copy_id
            )
        assert (copy is not None, destination.deleted) == (True, False)
