from datetime import UTC, datetime

from posthog.test.base import BaseTest

from products.cohorts.backend.facade.readiness import cohorts_reading_an_uncalculated_dynamic_cohort
from products.cohorts.backend.models.cohort import Cohort

_CALCULATED = datetime(2026, 1, 1, tzinfo=UTC)


class TestCohortsReadingAnUncalculatedDynamicCohort(BaseTest):
    def _reads(self, *cohorts: Cohort) -> dict:
        values = [{"type": "AND", "values": [{"key": "id", "type": "cohort", "value": c.pk}]} for c in cohorts]
        return {"properties": {"type": "OR", "values": values}}

    def test_cohorts_sharing_descendants_take_one_query_per_level(self):
        uncalculated = Cohort.objects.create(team=self.team, name="Never calculated")
        shared = [
            Cohort.objects.create(team=self.team, last_calculation=_CALCULATED, filters=self._reads(uncalculated))
            for _ in range(2)
        ]
        roots = [
            Cohort.objects.create(team=self.team, last_calculation=_CALCULATED, filters=self._reads(*shared))
            for _ in range(3)
        ]
        calculated_root = Cohort.objects.create(team=self.team, last_calculation=_CALCULATED)

        with self.assertNumQueries(3):
            refused = cohorts_reading_an_uncalculated_dynamic_cohort(
                project_id=self.team.project_id, cohort_ids=[*(r.pk for r in roots), calculated_root.pk]
            )

        assert refused == {r.pk for r in roots}
