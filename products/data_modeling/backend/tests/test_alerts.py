import uuid
from datetime import timedelta
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.scoping import team_scope
from posthog.models.tag import Tag
from posthog.models.team.team import Team
from posthog.models.user import User

from products.access_control.backend.models.access_control import AccessControl
from products.alerts_platform.backend.facade import testing as platform_testing
from products.alerts_platform.backend.facade.api import create_configuration, record_outcomes, slot_of
from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    AnnouncedTransition,
    Grouping,
    GroupingMode,
    PlatformAlertConfigurationEdit,
    PlatformAlertOutcome,
    SourceBatchEvaluation,
    SourceKind,
)
from products.data_modeling.backend.alerts.evaluation import CREATOR_GONE_MESSAGE, evaluate_data_modeling_alert_batch
from products.data_modeling.backend.alerts.wording import describe_transition
from products.data_modeling.backend.facade.api import mark_node_suspended, sync_saved_query_to_dag
from products.data_modeling.backend.models import (
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobStatus,
    DataWarehouseSavedQuery,
    Node,
    NodeType,
)
from products.data_modeling.backend.temporal.activities.utils import QUALITY_BLOCKED_ERROR_PREFIX

CLICKHOUSE = DataModelingJobEngine.CLICKHOUSE
FAILED = (DataModelingJobStatus.FAILED, "Code: 60. Unknown table", CLICKHOUSE)
COMPLETED = (DataModelingJobStatus.COMPLETED, None, CLICKHOUSE)
RUNNING = (DataModelingJobStatus.RUNNING, None, CLICKHOUSE)
QUALITY_BLOCKED = (DataModelingJobStatus.FAILED, f"{QUALITY_BLOCKED_ERROR_PREFIX} 1 check failed.", CLICKHOUSE)
FAILED_ELSEWHERE = (DataModelingJobStatus.FAILED, "boom", DataModelingJobEngine.MANAGED_WAREHOUSE)
GROUPING = Grouping(mode=GroupingMode.BY_RESULT_LABELS, keys=("saved_query_id",), max_instances=25)


class TestDataModelingAlerts(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.cutoff = timezone.now().replace(second=0, microsecond=0) + timedelta(minutes=5)
        self.enterContext(patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True))

    def _view(
        self,
        name: str,
        jobs: list[tuple] | None = None,
        *,
        node_type: NodeType = NodeType.MAT_VIEW,
        suspended: bool = False,
        tags: tuple[str, ...] = (),
        created_by: User | None = None,
    ) -> DataWarehouseSavedQuery:
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name=name, query={"query": "SELECT 1"}, created_by=created_by or self.user
        )
        node = sync_saved_query_to_dag(view)
        assert node is not None
        Node.objects.filter(id=node.id).update(type=node_type)
        if suspended:
            node.refresh_from_db()
            mark_node_suspended(node, engine=CLICKHOUSE.value, reason="boom", job_id=str(uuid.uuid4()))
            node.save()
        for hours_ago, (status_, error, engine) in enumerate(reversed(jobs or []), start=1):
            DataModelingJob.objects.create(
                team=self.team,
                saved_query=view,
                status=status_,
                error=error,
                engine=engine,
                last_run_at=timezone.now() - timedelta(hours=hours_ago),
            )
        for tag in tags:
            view.tagged_items.create(tag=Tag.objects.get_or_create(team=self.team, name=tag)[0])
        return view

    def _alert(self, source_config: dict[str, Any] | None = None, created_by: User | None = None) -> UUID:
        with team_scope(self.team.id):
            alert = create_configuration(
                team_id=self.team.id,
                source_kind=SourceKind.DATA_MODELING,
                edit=PlatformAlertConfigurationEdit(
                    name="Materialization failures",
                    enabled=True,
                    source_config=source_config or {},
                    grouping=GROUPING,
                    schedule_restriction=None,
                    evaluation_periods=1,
                    datapoints_to_alarm=1,
                    cooldown_minutes=0,
                ),
                created_by_id=(created_by or self.user).id,
            )
            platform_testing.set_due_at(alert.id, self.cutoff - timedelta(minutes=1))
        return alert.id

    def _evaluation(self) -> SourceBatchEvaluation:
        with team_scope(self.team.id):
            return evaluate_data_modeling_alert_batch(
                self.team.id, slot_of(self.cutoff - timedelta(minutes=1), self.cutoff), self.cutoff
            )

    def _evaluate(self) -> PlatformAlertOutcome:
        (outcome,) = self._evaluation().outcomes
        return outcome

    def _record(self, alert_id: UUID, outcome: PlatformAlertOutcome) -> None:
        with team_scope(self.team.id):
            record_outcomes(self.team.id, [outcome], self.cutoff)
            self.cutoff += timedelta(minutes=5)
            platform_testing.set_due_at(alert_id, self.cutoff - timedelta(minutes=1))

    def _groups(self, outcome: PlatformAlertOutcome) -> dict[str, tuple[AlertEventKind, dict[str, str]]]:
        return {group.grouping_key: (group.kind, dict(group.labels)) for group in outcome.groups}

    def _other_member(self) -> User:
        return User.objects.create_and_join(self.organization, f"{uuid.uuid4().hex}@example.com", "password")

    def _enable_access_control(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])

    def _deny(self, resource: str, resource_id: str) -> None:
        AccessControl.objects.create(team=self.team, resource=resource, resource_id=resource_id, access_level="none")

    def test_each_failing_materialized_view_fires_with_why_it_fails(self) -> None:
        views = {
            "failed": self._view("failed", [FAILED]),
            "quality_blocked": self._view("quality_blocked", [QUALITY_BLOCKED]),
            "suspended": self._view("suspended", [QUALITY_BLOCKED], suspended=True),
            "retrying": self._view("retrying", [FAILED, RUNNING]),
        }
        self._view("recovered", [FAILED, COMPLETED])
        self._view("failed_on_another_engine", [COMPLETED, FAILED_ELSEWHERE])
        self._view("not_materialized", [FAILED], node_type=NodeType.VIEW)
        DataWarehouseSavedQuery.objects.filter(id=self._view("deleted", [FAILED]).id).update(deleted=True)
        self._alert()

        groups = self._groups(self._evaluate())

        assert groups == {
            str(view.id): (
                AlertEventKind.FIRING,
                {"saved_query_id": str(view.id), "view": name, "reason": "failed" if name == "retrying" else name},
            )
            for name, view in views.items()
        }

    @parameterized.expand(
        [
            ("by_id", "ids"),
            ("by_tag_in_any_case", {"tags": ["Payments"]}),
        ]
    )
    def test_a_scoped_alert_watches_only_its_views(self, _name: str, source_config: Any) -> None:
        watched = self._view("revenue", [FAILED], tags=("payments",))
        self._view("signups", [FAILED])
        self._alert({"saved_query_ids": [str(watched.id)]} if source_config == "ids" else source_config)

        assert set(self._groups(self._evaluate())) == {str(watched.id)}

    @parameterized.expand(
        [
            ("materialized_again", {"jobs": COMPLETED}, None),
            ("deleted", {"deleted": True}, "no_longer_watched"),
            ("no_longer_materialized", {"node_type": NodeType.VIEW}, "no_longer_watched"),
        ]
    )
    def test_a_view_that_stops_failing_resolves_and_names_it(
        self, _name: str, change: dict[str, Any], reason: str | None
    ) -> None:
        view = self._view("revenue", [FAILED])
        alert_id = self._alert()
        self._record(alert_id, self._evaluate())
        if "jobs" in change:
            DataModelingJob.objects.create(
                team=self.team, saved_query=view, status=COMPLETED[0], engine=CLICKHOUSE, last_run_at=timezone.now()
            )
        if "deleted" in change:
            DataWarehouseSavedQuery.objects.filter(id=view.id).update(deleted=True)
        if "node_type" in change:
            Node.objects.filter(saved_query=view).update(type=change["node_type"])

        expected_labels = {"saved_query_id": str(view.id), "view": "revenue"}
        if reason:
            expected_labels["reason"] = reason
        assert self._groups(self._evaluate()) == {str(view.id): (AlertEventKind.RESOLVED, expected_labels)}

    def test_a_scoped_alert_finds_its_view_past_the_failing_row_limit(self) -> None:
        self._view("signups", [FAILED])
        watched = self._view("revenue", [FAILED])
        self._alert({"saved_query_ids": [str(watched.id)]})

        with patch("products.data_modeling.backend.alerts.evaluation.MAX_FAILING_ROWS", 1):
            groups = self._groups(self._evaluate())

        assert set(groups) == {str(watched.id)}

    def test_a_view_hidden_from_the_creator_neither_fires_nor_resolves(self) -> None:
        self._enable_access_control()
        view = self._view("revenue", [FAILED], created_by=self._other_member())
        alert_id = self._alert()
        self._record(alert_id, self._evaluate())
        self._deny("warehouse_view", str(view.id))
        hidden = self._view("payroll", [FAILED], created_by=self._other_member())
        self._deny("warehouse_view", str(hidden.id))

        assert self._groups(self._evaluate()) == {}

    @parameterized.expand([("left_the_organization",), ("lost_the_project",)])
    def test_an_alert_whose_creator_lost_access_reports_a_failed_check_its_destinations_hear(self, how: str) -> None:
        self._enable_access_control()
        self._view("revenue", [FAILED])
        creator = self._other_member()
        self._alert(created_by=creator)
        if how == "left_the_organization":
            OrganizationMembership.objects.filter(user=creator).delete()
        else:
            self._deny("project", str(self.team.id))

        evaluation = self._evaluation()

        (outcome,) = evaluation.outcomes
        (delivery,) = evaluation.deliveries
        assert outcome.failure is not None
        assert (outcome.groups, outcome.error_message) == ((), CREATOR_GONE_MESSAGE)
        assert outcome.failure.kind in delivery.event_ids_by_kind

    def test_a_member_denied_a_view_cannot_read_an_alert_that_shows_it(self) -> None:
        self._enable_access_control()
        owner = self._other_member()
        hidden = self._view("payroll", [FAILED], created_by=owner)
        fired = self._alert(created_by=owner)
        self._record(fired, self._evaluate())
        scoped = self._alert({"saved_query_ids": [str(hidden.id)]}, created_by=owner)
        readable = self._alert({"saved_query_ids": [str(self._view("revenue").id)]}, created_by=owner)
        self._deny("warehouse_view", str(hidden.id))
        url = f"/api/projects/{self.team.id}/platform_alerts/"

        listed = self.client.get(url, {"source_kind": SourceKind.DATA_MODELING.value}).json()["results"]

        assert {alert["id"] for alert in listed} == {str(readable)}
        assert {self.client.get(f"{url}{alert_id}/").status_code for alert_id in (fired, scoped)} == {
            status.HTTP_404_NOT_FOUND
        }

    def test_a_create_that_names_no_grouping_groups_by_view(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/platform_alerts/",
            {"source_kind": SourceKind.DATA_MODELING.value, "source_config": {}},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        grouping = response.json()["grouping"]
        assert (grouping["mode"], grouping["keys"], grouping["max_instances"]) == (
            GroupingMode.BY_RESULT_LABELS,
            ["saved_query_id"],
            25,
        )

    def test_saving_an_alert_makes_the_saver_its_creator_and_refuses_another_projects_view(self) -> None:
        alert_id = self._alert(created_by=self._other_member())
        with team_scope(self.team.id):
            platform_testing.set_check_status(alert_id, "broken")
        other_view = DataWarehouseSavedQuery.objects.create(
            team=Team.objects.create(organization=self.organization), name="theirs", query={"query": "SELECT 1"}
        )
        url = f"/api/projects/{self.team.id}/platform_alerts/{alert_id}/"

        refused = self.client.patch(url, {"source_config": {"saved_query_ids": [str(other_view.id)]}}, format="json")
        saved = self.client.patch(url, {"name": "Revenue failures"}, format="json")

        assert (refused.status_code, saved.status_code) == (status.HTTP_400_BAD_REQUEST, status.HTTP_200_OK)
        assert str(other_view.id) in refused.json()["detail"]
        assert (saved.json()["created_by"]["id"], saved.json()["check_status"]) == (self.user.id, "ok")

    def test_a_node_lists_the_enabled_alerts_that_watch_its_view(self) -> None:
        view = self._view("revenue", tags=("payments",))
        by_tag = self._alert({"tags": ["payments"]})
        by_id = self._alert({"saved_query_ids": [str(view.id)]})
        self._alert({"tags": ["growth"]})
        leaver = self._other_member()
        self._alert(created_by=leaver)
        leaver.is_active = False
        leaver.save(update_fields=["is_active"])
        self._enable_access_control()
        denied = self._other_member()
        self._alert(created_by=denied)
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(view.id),
            access_level="none",
            organization_member=OrganizationMembership.objects.get(user=denied),
        )
        node = Node.objects.get(saved_query=view)

        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{node.id}/failure_alerts/", {"search": "nomatch"}
        )

        assert response.status_code == status.HTTP_200_OK
        assert {alert["id"] for alert in response.json()} == {str(by_tag), str(by_id)}


class TestDataModelingAlertWording(SimpleTestCase):
    @parameterized.expand(
        [
            ("failed", AlertEventKind.FIRING, "failed", "revenue failed to materialize"),
            (
                "suspended",
                AlertEventKind.FIRING,
                "suspended",
                "revenue stopped materializing after 5 failures in a row. Resume it in PostHog.",
            ),
            (
                "quality_blocked",
                AlertEventKind.FIRING,
                "quality_blocked",
                "revenue was not published: data quality checks failed",
            ),
            ("recovered", AlertEventKind.RESOLVED, None, "revenue materialized again"),
            ("recovered_while_muted", AlertEventKind.CHECK, None, None),
            ("removed", AlertEventKind.RESOLVED, "no_longer_watched", "revenue is no longer watched by this alert"),
        ]
    )
    def test_each_transition_reads_as_the_copy_table_says(
        self, _name: str, kind: AlertEventKind, reason: str | None, headline: str | None
    ) -> None:
        saved_query_id = str(uuid.uuid4())
        labels = {"saved_query_id": saved_query_id, "view": "revenue", **({"reason": reason} if reason else {})}

        description = describe_transition(
            project_id=1,
            transition=AnnouncedTransition(
                grouping_key=saved_query_id,
                kind=kind,
                episode_started_at=None,
                value=None,
                labels=labels,
                condition={},
                source_config={},
                error_message=None,
                occurred_at=timezone.now(),
            ),
        )

        assert description.headline == headline
        assert description.data_link is not None
        assert f"/project/1/models/{saved_query_id}/materialization" in description.data_link.url
