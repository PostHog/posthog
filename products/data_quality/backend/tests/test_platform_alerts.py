from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, Team, User
from posthog.models.scoping import team_scope

from products.access_control.backend.facade.testing import create_access_control
from products.alerts_platform.backend.facade import testing as platform_testing
from products.alerts_platform.backend.facade.api import (
    create_alert_destinations,
    create_configuration,
    record_outcomes,
    slot_of,
)
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationData,
    AlertEventKind,
    AnnouncedTransition,
    DestinationType,
    Grouping,
    GroupingMode,
    NewAlertDestination,
    PlatformAlertConfigurationEdit,
    PlatformAlertOutcome,
    SourceBatchEvaluation,
    SourceKind,
)
from products.alerts_platform.backend.facade.lifecycle import MAX_CONSECUTIVE_FAILURES
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_quality.backend.alerts import (
    evaluation as evaluation_module,
    source_config,
)
from products.data_quality.backend.alerts.evaluation import CREATOR_GONE_MESSAGE, evaluate_data_quality_alert_batch
from products.data_quality.backend.alerts.wording import describe_transition
from products.data_quality.backend.facade.enums import (
    CheckRunStatus,
    CheckSeverity,
    CheckType,
    SubjectStatus,
    SubjectType,
)
from products.data_quality.backend.logic.exceptions import SubjectAccessUnverifiable
from products.data_quality.backend.models import DataQualityCheck

if TYPE_CHECKING:
    from rest_framework.response import _MonkeyPatchedResponse

SLACK = cast(
    AlertDestinationData,
    {"type": DestinationType.SLACK, "slack_workspace_id": 7, "slack_channel_id": "C1", "slack_channel_name": "data"},
)
WEBHOOK = cast(AlertDestinationData, {"type": DestinationType.WEBHOOK, "webhook_url": "https://example.com/hooks/dq"})


def _transition(kind: AlertEventKind, labels: dict[str, str]) -> AnnouncedTransition:
    return AnnouncedTransition(
        grouping_key=labels.get("check_id", ""),
        kind=kind,
        episode_started_at=None,
        value=None,
        labels=labels,
        condition={},
        source_config={},
        error_message=None,
        occurred_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


class TestDataQualityAlertWording(SimpleTestCase):
    @parameterized.expand(
        [
            ("failed", AlertEventKind.FIRING, {"check": "Orders", "status": "failed"}, "Orders found failing rows"),
            ("errored", AlertEventKind.FIRING, {"check": "Orders", "status": "errored"}, "Orders could not run"),
            ("passed", AlertEventKind.RESOLVED, {"check": "Orders", "status": "passed"}, "Orders passes again"),
            (
                "not_watched",
                AlertEventKind.RESOLVED,
                {"check": "Orders", "status": "not_watched"},
                "Orders is no longer watched by this alert",
            ),
            (
                "gone",
                AlertEventKind.RESOLVED,
                {"check_id": "abc", "status": "not_watched"},
                "A check is no longer watched by this alert",
            ),
        ]
    )
    def test_the_headline_names_the_check_and_what_happened(
        self, _name: str, kind: AlertEventKind, labels: dict[str, str], headline: str
    ) -> None:
        assert describe_transition(project_id=1, transition=_transition(kind, labels)).headline == headline


class TestDataQualityAlerts(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.cutoff = timezone.now().replace(second=0, microsecond=0) + timedelta(minutes=5)
        self.enterContext(patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True))
        self.orders = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS customer_id"}
        )

    def _check(self, name: str, last_status: str = CheckRunStatus.FAILED, **fields: Any) -> DataQualityCheck:
        defaults = {
            "team": self.team,
            "name": name,
            "subject_type": SubjectType.VIEW,
            "saved_query_id": self.orders.id,
            "subject_name": self.orders.name,
            "check_type": CheckType.NOT_NULL,
            "column_name": "customer_id",
            "fingerprint": uuid4().hex,
            "last_status": last_status,
        }
        return DataQualityCheck.objects.for_team(self.team.id).create(**{**defaults, **fields})

    def _edit(self, source_config: dict[str, Any], **fields: Any) -> PlatformAlertConfigurationEdit:
        return PlatformAlertConfigurationEdit(
            **{
                "name": "Failing checks",
                "enabled": True,
                "source_config": source_config,
                "grouping": Grouping(mode=GroupingMode.BY_RESULT_LABELS, keys=("check_id",)),
                "evaluation_periods": 1,
                "datapoints_to_alarm": 1,
                "cooldown_minutes": 0,
                "schedule_restriction": None,
                **fields,
            }
        )

    def _alert(
        self, source_config: dict[str, Any] | None = None, team: Team | None = None, creator: User | None = None
    ) -> UUID:
        team = team or self.team
        with team_scope(team.id):
            view = create_configuration(
                team_id=team.id,
                source_kind=SourceKind.DATA_QUALITY,
                edit=self._edit(source_config or {}),
                created_by_id=(creator or self.user).id,
            )
            platform_testing.set_due_at(view.id, self.cutoff - timedelta(minutes=1))
        return view.id

    def _evaluate(self) -> SourceBatchEvaluation:
        with team_scope(self.team.id):
            return evaluate_data_quality_alert_batch(
                self.team.id, slot_of(self.cutoff - timedelta(minutes=1), self.cutoff), self.cutoff
            )

    def _only_outcome(self) -> PlatformAlertOutcome:
        (outcome,) = self._evaluate().outcomes
        return outcome

    def _next_check(self, configuration_id: UUID) -> None:
        with team_scope(self.team.id):
            record_outcomes(self.team.id, [self._only_outcome()], self.cutoff)
            self.cutoff += timedelta(minutes=5)
            platform_testing.set_due_at(configuration_id, self.cutoff - timedelta(minutes=1))

    def _deny_orders(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        create_access_control(
            team_id=self.team.id,
            resource="warehouse_view",
            resource_id=str(self.orders.id),
            organization_member_id=self.organization_membership.id,
            access_level="none",
        )
        self.enterContext(
            patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda name, *a, **k: name == "hogql-warehouse-access-control",
            )
        )
        cache.clear()

    @parameterized.expand(
        [
            ("every_error_check", {}, {"failed", "errored", "tagged"}),
            ("warn_too", {"min_severity": "warn"}, {"failed", "errored", "tagged", "warn"}),
            ("by_id", {"check_ids": ["errored"]}, {"errored"}),
            ("by_tag_in_any_case", {"tags": ["payments"]}, {"tagged"}),
        ]
    )
    def test_an_alert_fires_for_each_failing_check_it_watches(
        self, _name: str, source_config: dict[str, Any], expected: set[str]
    ) -> None:
        checks = {
            "failed": self._check("failed"),
            "errored": self._check("errored", CheckRunStatus.ERRORED),
            "tagged": self._check("tagged", tags=["Payments"]),
            "warn": self._check("warn", severity=CheckSeverity.WARN),
            "passed": self._check("passed", CheckRunStatus.PASSED),
            "skipped": self._check("skipped", CheckRunStatus.SKIPPED),
            "disabled": self._check("disabled", enabled=False),
            "deleted": self._check("deleted", deleted=True),
        }
        ids = {name: str(check.id) for name, check in checks.items()}
        if "check_ids" in source_config:
            source_config = {"check_ids": [ids[name] for name in source_config["check_ids"]]}
        self._alert(source_config)

        evaluation = self._evaluate()

        (outcome,) = evaluation.outcomes
        assert {group.grouping_key: group.kind for group in outcome.groups} == {
            ids[name]: AlertEventKind.FIRING for name in expected
        }
        (delivery,) = evaluation.deliveries
        assert AlertEventKind.FIRING.value in delivery.event_ids_by_kind

    def test_a_firing_names_the_check_and_why_it_fires(self) -> None:
        check = self._check("", CheckRunStatus.ERRORED)
        self._alert()

        (group,) = self._only_outcome().groups

        assert group.labels == {
            "check_id": str(check.id),
            "check": "not_null check on orders.customer_id",
            "status": "errored",
            "severity": "error",
        }

    @parameterized.expand(
        [
            ("passes", {"last_status": CheckRunStatus.PASSED}, "passed"),
            ("disabled", {"enabled": False}, "not_watched"),
            ("deleted", {"deleted": True}, "not_watched"),
            ("orphaned_then_skipped", {"subject_status": "orphaned", "last_status": "skipped"}, "not_watched"),
            ("turned_to_warn", {"severity": CheckSeverity.WARN}, "not_watched"),
        ]
    )
    def test_a_check_that_stops_failing_resolves_with_its_name(
        self, _name: str, change: dict[str, Any], resolved_status: str
    ) -> None:
        check = self._check("Orders not null")
        configuration_id = self._alert()
        self._next_check(configuration_id)
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(**change)

        (group,) = self._only_outcome().groups

        assert (group.kind, group.labels["check"], group.labels["status"]) == (
            AlertEventKind.RESOLVED,
            "Orders not null",
            resolved_status,
        )

    @parameterized.expand([("row_deleted",), ("subject_deleted_under_access_control",)])
    def test_a_check_whose_row_or_subject_is_gone_resolves_without_a_name(self, how: str) -> None:
        check = self._check("Orders not null")
        configuration_id = self._alert()
        self._next_check(configuration_id)
        checks = DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id)
        if how == "row_deleted":
            checks.delete()
        else:
            self._deny_orders()
            checks.update(saved_query_id=None, subject_status=SubjectStatus.ORPHANED)

        (group,) = self._only_outcome().groups

        assert (group.kind, group.labels) == (
            AlertEventKind.RESOLVED,
            {"check_id": str(check.id), "status": "not_watched"},
        )

    @parameterized.expand(
        [
            ("skipped", CheckRunStatus.SKIPPED, False),
            ("passes_while_hidden_from_the_creator", CheckRunStatus.PASSED, True),
        ]
    )
    def test_an_open_check_the_alert_cannot_judge_keeps_firing(self, _name: str, new_status: str, hidden: bool) -> None:
        check = self._check("Orders not null")
        configuration_id = self._alert()
        self._next_check(configuration_id)
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(last_status=new_status)
        if hidden:
            self._deny_orders()

        outcome = self._only_outcome()

        assert [group.kind for group in outcome.groups if group.kind == AlertEventKind.RESOLVED] == []

    @parameterized.expand([("deactivated",), ("left_the_organization",)])
    def test_an_alert_whose_creator_is_gone_fails_with_a_fixed_message(self, how: str) -> None:
        self._check("Orders not null")
        creator = User.objects.create_and_join(self.organization, "creator@example.com", None)
        self._alert(creator=creator)
        if how == "deactivated":
            creator.is_active = False
            creator.save(update_fields=["is_active"])
        else:
            OrganizationMembership.objects.filter(organization=self.organization, user=creator).delete()

        evaluation = self._evaluate()

        (outcome,) = evaluation.outcomes
        assert (outcome.groups, outcome.failure is not None, outcome.error_message) == (
            (),
            True,
            CREATOR_GONE_MESSAGE,
        )
        (delivery,) = evaluation.deliveries
        assert AlertEventKind.ERRORED.value in delivery.event_ids_by_kind

    def test_saving_an_alert_broken_by_a_gone_creator_checks_it_again(self) -> None:
        self._check("Orders not null")
        creator = self._inactive_user()
        configuration_id = self._alert(creator=creator)
        for _ in range(MAX_CONSECUTIVE_FAILURES):
            self._next_check(configuration_id)
        assert self._evaluate().outcomes == ()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/platform_alerts/{configuration_id}/",
            {"source_kind": "data_quality", "name": "Taken over"},
            format="json",
        )
        with team_scope(self.team.id):
            platform_testing.set_due_at(configuration_id, self.cutoff - timedelta(minutes=1))

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [group.kind for group in self._only_outcome().groups] == [AlertEventKind.FIRING]

    def test_an_unreadable_creator_defers_only_their_own_alerts(self) -> None:
        self._check("Orders not null")
        unreadable = User.objects.create_and_join(self.organization, "unreadable@example.com", None)
        self._alert(creator=unreadable)
        readable = self._alert()
        real_checks_visible_to = source_config.checks_visible_to

        def checks_visible_to(
            team: Team, user: User, checks: Sequence[DataQualityCheck], allowed: frozenset[SubjectType]
        ) -> list[DataQualityCheck]:
            if user.id == unreadable.id:
                raise SubjectAccessUnverifiable
            return real_checks_visible_to(team, user, checks, allowed)

        with patch.object(source_config, "checks_visible_to", side_effect=checks_visible_to):
            evaluation = self._evaluate()

        assert ([outcome.configuration_id for outcome in evaluation.outcomes], evaluation.omitted) == ([readable], 1)

    def test_unrelated_failures_cannot_crowd_out_a_watched_check(self) -> None:
        self._check("Unrelated", id=UUID(int=0))
        watched = self._check("Orders not null", tags=["payments"])
        self._alert({"tags": ["payments"]})

        with patch.object(evaluation_module, "MAX_FAILING_ROWS", 1):
            (group,) = self._only_outcome().groups

        assert (group.grouping_key, group.kind) == (str(watched.id), AlertEventKind.FIRING)

    def test_alerts_with_the_same_creator_share_one_access_check(self) -> None:
        self._check("Orders not null", CheckRunStatus.PASSED)
        self._alert()
        with CaptureQueriesContext(connection) as one_alert:
            self._evaluate()
        self._alert()
        self._alert()

        with CaptureQueriesContext(connection) as three_alerts:
            self._evaluate()

        assert len(three_alerts.captured_queries) == len(one_alert.captured_queries)

    def _create(self, source_config: dict[str, Any], **fields: Any) -> Any:
        return self.client.post(
            f"/api/projects/{self.team.id}/platform_alerts/",
            {
                "source_kind": "data_quality",
                "name": "Failing checks",
                "source_config": source_config,
                "grouping": {"mode": "by_result_labels", "keys": ["check_id"]},
                **fields,
            },
            format="json",
        )

    @parameterized.expand(
        [
            ("not_in_this_project", "source_config"),
            ("deleted", "source_config"),
            ("hidden_from_the_saver", "source_config"),
            ("grouped_by_another_label", "grouping"),
        ]
    )
    def test_an_alert_the_saver_cannot_watch_is_refused(self, case: str, field: str) -> None:
        fields: dict[str, Any] = {}
        check_id = str(self._check("Orders not null", deleted=case == "deleted").id)
        if case == "not_in_this_project":
            check_id = str(uuid4())
        if case == "hidden_from_the_saver":
            self._deny_orders()
        if case == "grouped_by_another_label":
            fields["grouping"] = {"mode": "by_result_labels", "keys": ["check"]}

        response = self._create({"check_ids": [check_id]}, **fields)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == field

    def _save_as_self(self, configuration_id: UUID, how: str) -> "_MonkeyPatchedResponse":
        url = f"/api/projects/{self.team.id}/platform_alerts/{configuration_id}/"
        if how == "edits_its_name":
            return self.client.patch(url, {"source_kind": "data_quality", "name": "Taken over"}, format="json")
        return self.client.post(
            f"{url}destinations/",
            {"type": "pagerduty", "pagerduty_routing_key": "0123456789abcdef0123456789abcdef"},
            format="json",
        )

    @parameterized.expand([("edits_its_name",), ("adds_a_destination",)])
    def test_the_person_who_saves_an_alert_becomes_its_creator(self, how: str) -> None:
        self._check("Orders not null")
        creator = User.objects.create_and_join(self.organization, "creator@example.com", None)
        configuration_id = self._alert(creator=creator)

        response = self._save_as_self(configuration_id, how)

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.json()
        url = f"/api/projects/{self.team.id}/platform_alerts/{configuration_id}/"
        assert self.client.get(url).json()["created_by"]["id"] == self.user.id

    @parameterized.expand([("edits_its_name",), ("adds_a_destination",)])
    def test_a_member_who_cannot_see_a_watched_check_cannot_take_the_alert_over(self, how: str) -> None:
        check = self._check("Orders not null")
        creator = User.objects.create_and_join(self.organization, "creator@example.com", None)
        configuration_id = self._alert({"check_ids": [str(check.id)]}, creator=creator)
        self._deny_orders()

        response = self._save_as_self(configuration_id, how)

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        assert [group.kind for group in self._only_outcome().groups] == [AlertEventKind.FIRING]

    def test_a_member_cannot_read_an_alert_that_watches_a_check_they_cannot_see(self) -> None:
        self._check("Orders not null")
        configuration_id = self._alert(
            creator=User.objects.create_and_join(self.organization, "admin@example.com", None)
        )
        self._deny_orders()

        listed = self.client.get(f"/api/projects/{self.team.id}/platform_alerts/?source_kind=data_quality").json()
        retrieved = self.client.get(f"/api/projects/{self.team.id}/platform_alerts/{configuration_id}/")

        assert (listed["results"], retrieved.status_code) == ([], status.HTTP_404_NOT_FOUND)

    def test_the_check_lists_the_alerts_that_would_send_its_failures(self) -> None:
        check = self._check("Orders not null", tags=["Payments"])
        other = self._check("Other")
        by_id = self._alert({"check_ids": [str(check.id)]})
        by_tag = self._alert({"tags": ["payments"]})
        self._alert({"check_ids": [str(other.id)]})
        self._alert({"min_severity": "error"}, creator=self._inactive_user())
        left = User.objects.create_and_join(self.organization, "left@example.com", None)
        self._alert(creator=left)
        OrganizationMembership.objects.filter(organization=self.organization, user=left).delete()
        self._alert(team=Team.objects.create(organization=self.organization))
        with team_scope(self.team.id):
            create_alert_destinations(
                team_id=self.team.id,
                configuration_id=by_id,
                destinations=(
                    NewAlertDestination(data=SLACK, event_kinds=(AlertEventKind.FIRING,)),
                    NewAlertDestination(data=WEBHOOK, event_kinds=(AlertEventKind.FIRING,), enabled=False),
                    NewAlertDestination(
                        data=cast(
                            AlertDestinationData,
                            {"type": DestinationType.WEBHOOK, "webhook_url": "https://example.com/hooks/resolved"},
                        ),
                        event_kinds=(AlertEventKind.RESOLVED,),
                    ),
                ),
            )

        response = self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/{check.id}/failure_alerts/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert {alert["id"]: alert for alert in response.json()} == {
            str(by_id): {
                "id": str(by_id),
                "name": "Failing checks",
                "destinations": [{"type": "slack", "name": "data"}],
            },
            str(by_tag): {"id": str(by_tag), "name": "Failing checks", "destinations": []},
        }

    def _inactive_user(self) -> User:
        user = User.objects.create_and_join(self.organization, "inactive@example.com", None)
        user.is_active = False
        user.save(update_fields=["is_active"])
        return user
