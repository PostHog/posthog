from typing import Any

from posthog.test.base import APIBaseTest

from parameterized import parameterized

from posthog.api.query_access_check import denied_query_resources
from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership

from products.access_control.backend.models.access_control import AccessControl
from products.cohorts.backend.models.cohort import Cohort


def _pageviews(**fields: Any) -> dict[str, Any]:
    return {"kind": "LifecycleQuery", "series": [{"kind": "EventsNode", "event": "$pageview"}], **fields}


class TestInsightCohortReads(APIBaseTest):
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
            *[
                (
                    f"funnel_breakdown_on_{reference}",
                    lambda t, reference=reference: {
                        "kind": "FunnelsQuery",
                        "series": [{"kind": "EventsNode", "event": "a"}, {"kind": "EventsNode", "event": "b"}],
                        "breakdownFilter": {"breakdown_type": "cohort", "breakdown": [getattr(t, reference).pk, "all"]},
                    },
                    expected,
                )
                for reference, expected in (("hidden", ["cohort"]), ("visible", ["cohort"]))
            ],
        ]
    )
    def test_insight_cohort_reads_are_denied_when_they_reach_a_hidden_cohort(self, _name, build_query, expected):
        assert denied_query_resources(self.user, self.team, [build_query(self)]) == expected
