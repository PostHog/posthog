from typing import Any

from posthog.test.base import APIBaseTest
from unittest import mock

from parameterized import parameterized
from rest_framework import status

from posthog.api.query_access_check import denied_query_resources
from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership

from products.access_control.backend.models.access_control import AccessControl
from products.cohorts.backend.models.cohort import Cohort


def _pageviews(**fields: Any) -> dict[str, Any]:
    return {"kind": "TrendsQuery", "series": [{"kind": "EventsNode", "event": "$pageview"}], **fields}


class TestInsightCohortPublishGate(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        self.hidden = Cohort.objects.create(team=self.team, name="Hidden", is_static=True)
        self.visible = Cohort.objects.create(team=self.team, name="Visible", is_static=True)
        AccessControl.objects.create(
            team=self.team, resource="cohort", resource_id=str(self.hidden.pk), access_level="none"
        )

    @parameterized.expand(
        [
            (
                "cohort_filter",
                lambda t: _pageviews(properties=[{"type": "cohort", "key": "id", "value": t.hidden.pk}]),
                ["cohort"],
            ),
            (
                "cohort_breakdown",
                lambda t: _pageviews(breakdownFilter={"breakdown_type": "cohort", "breakdown": [t.hidden.pk]}),
                ["cohort"],
            ),
            (
                "funnel_breakdown_on_readable",
                lambda t: {
                    "kind": "FunnelsQuery",
                    "series": [{"kind": "EventsNode", "event": "a"}, {"kind": "EventsNode", "event": "b"}],
                    "breakdownFilter": {"breakdown_type": "cohort", "breakdown": [t.visible.pk, "all"]},
                },
                [],
            ),
        ]
    )
    def test_insight_cohort_reads_are_denied_when_they_reach_a_hidden_cohort(self, _name, build_query, expected):
        assert denied_query_resources(self.user, self.team, [build_query(self)]) == expected


class TestInsightEndpointMaterializationCohortGate(APIBaseTest):
    def setUp(self):
        super().setUp()
        # Scheduling a materialization needs Temporal, which these tests don't run.
        patcher = mock.patch(
            "products.data_modeling.backend.schedule.get_v2_scheduled_dag_ids",
            side_effect=lambda candidate_dag_ids=None, **_kwargs: set(candidate_dag_ids or []),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @parameterized.expand(
        [
            ("filter_on_hidden", True, status.HTTP_403_FORBIDDEN),
            ("filter_on_readable_while_another_cohort_is_hidden", False, status.HTTP_200_OK),
        ]
    )
    def test_enabling_materialization_checks_only_the_cohorts_the_insight_reads(
        self, _name: str, filter_on_hidden: bool, expected_status: int
    ):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        hidden = Cohort.objects.create(team=self.team, name="Hidden", is_static=True)
        readable = Cohort.objects.create(team=self.team, name="Readable", is_static=True)
        AccessControl.objects.create(team=self.team, resource="cohort", resource_id=str(hidden.pk), access_level="none")
        cohort = hidden if filter_on_hidden else readable
        created = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/",
            {
                "name": "cohort-pageviews",
                "query": _pageviews(properties=[{"type": "cohort", "key": "id", "value": cohort.pk}]),
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/cohort-pageviews/", {"is_materialized": True}, format="json"
        )

        assert response.status_code == expected_status, response.json()
