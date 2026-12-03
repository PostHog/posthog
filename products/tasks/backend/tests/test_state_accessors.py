from django.test import SimpleTestCase

from parameterized import parameterized
from prometheus_client import REGISTRY

from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY, OwnershipVersion


def _mismatches(model: str) -> float:
    sample = {"key": "ownership_version", "model": model}
    return REGISTRY.get_sample_value("posthog_tasks_state_shadow_mismatch_total", sample) or 0


class TestOwnershipVersion(SimpleTestCase):
    @parameterized.expand(
        [
            ("column_matches_state", "owner", "owner", 0),
            ("column_differs_from_state", "owner", "previous-owner", 1),
            ("column_not_filled_yet", "owner", None, 1),
            ("state_lost_the_version", None, "owner", 1),
            ("never_handed_off", None, None, 0),
        ]
    )
    def test_read_counts_a_column_that_disagrees_with_state(
        self, _name: str, in_state: str | None, in_column: str | None, expected_mismatches: int
    ) -> None:
        state = {TASK_OWNERSHIP_VERSION_STATE_KEY: in_state} if in_state is not None else {}
        for model, row in (
            ("task", Task(state=state, stored_ownership_version=in_column)),
            ("taskrun", TaskRun(state=state, stored_ownership_version=in_column)),
        ):
            before = _mismatches(model)

            version = OwnershipVersion.of(row)

            self.assertEqual(version, in_state)
            self.assertEqual(_mismatches(model) - before, expected_mismatches)
