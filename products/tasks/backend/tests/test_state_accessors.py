from datetime import UTC, datetime, timedelta

from django.test import SimpleTestCase, TestCase

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.models import Organization, Team

from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY, OwnershipVersion, TaskOptions


def _mismatches(model: str, key: str = "ownership_version") -> float:
    sample = {"key": key, "model": model}
    return REGISTRY.get_sample_value("posthog_tasks_state_shadow_mismatch_total", sample) or 0


class TestOwnershipVersion(SimpleTestCase):
    @parameterized.expand(
        [
            ("column_matches_state", "owner", "owner", "owner", 0),
            ("state_fills_in_for_an_empty_column", "owner", None, "owner", 1),
            ("column_alone", None, "owner", "owner", 1),
            ("never_handed_off", None, None, None, 0),
        ]
    )
    def test_read_prefers_the_column_and_counts_a_disagreement(
        self, _name: str, in_state: str | None, in_column: str | None, expected: str | None, expected_mismatches: int
    ) -> None:
        state = {TASK_OWNERSHIP_VERSION_STATE_KEY: in_state} if in_state is not None else {}
        for model, row in (
            ("task", Task(state=state, stored_ownership_version=in_column)),
            ("taskrun", TaskRun(state=state, stored_ownership_version=in_column)),
        ):
            before = _mismatches(model)

            version = OwnershipVersion.of(row)

            self.assertEqual(version, expected)
            self.assertEqual(_mismatches(model) - before, expected_mismatches)

    @parameterized.expand(
        [
            ("a_run_of_the_owner_in_state", "in-state"),
            ("a_run_of_the_owner_in_the_column", "in-column"),
        ]
    )
    def test_a_task_whose_column_and_state_disagree_matches_no_run(self, _name: str, run_version: str) -> None:
        task = Task(state={TASK_OWNERSHIP_VERSION_STATE_KEY: "in-state"}, stored_ownership_version="in-column")
        run = TaskRun(state={TASK_OWNERSHIP_VERSION_STATE_KEY: run_version}, stored_ownership_version=run_version)
        before = _mismatches("task")

        self.assertFalse(run.matches_task_ownership(task))
        self.assertEqual(_mismatches("task") - before, 1)

    def test_a_task_whose_column_and_state_disagree_does_not_match_itself(self) -> None:
        task = Task(state={TASK_OWNERSHIP_VERSION_STATE_KEY: "in-state"}, stored_ownership_version="in-column")

        self.assertNotEqual(task.ownership_version, task.ownership_version)


class TestTaskOptions(SimpleTestCase):
    @parameterized.expand(
        [
            ("options_match_the_run", {"model": "a"}, {"model": "a"}, None, 0),
            ("options_hold_another_model", {"model": "a"}, {"model": "b"}, None, 1),
            ("options_were_never_recorded", {"model": "a"}, None, None, 1),
            ("neither_holds_a_setting", {}, None, None, 0),
            (
                "only_the_asked_setting_counts",
                {"model": "a", "sandbox_template": "t"},
                {"model": "b", "sandbox_template": "t"},
                ("sandbox_template",),
                0,
            ),
            (
                "the_asked_setting_differs",
                {"sandbox_template": "t"},
                {"sandbox_template": "u"},
                ("sandbox_template",),
                1,
            ),
        ]
    )
    def test_inherited_state_counts_options_that_disagree_with_the_run(
        self,
        _name: str,
        run_state: dict,
        recorded: dict | None,
        settings: tuple[str, ...] | None,
        expected_mismatches: int,
    ) -> None:
        task = Task(options=TaskOptions.settings_of(recorded) if recorded is not None else None)
        before = _mismatches("task", "options")

        inherited = (
            TaskOptions.inherited_state(task, run_state, settings=settings)
            if settings is not None
            else TaskOptions.inherited_state(task, run_state)
        )

        self.assertEqual(inherited, run_state)
        self.assertEqual(_mismatches("task", "options") - before, expected_mismatches)


class TestTaskOptionsOfAResumedRun(TestCase):
    @parameterized.expand(
        [
            ("the_newest_run", ("older", "resumed"), 1),
            ("an_older_run", ("resumed", "newer"), 0),
            ("the_run_before_a_waiting_warm_run", ("resumed", "warm"), 1),
        ]
    )
    def test_inherited_state_counts_only_the_run_the_options_came_from(
        self, _name: str, models_in_creation_order: tuple[str, ...], expected_mismatches: int
    ) -> None:
        team = Team.objects.create(organization=Organization.objects.create(name="Org"), name="Team")
        task = Task.objects.create(
            team=team,
            title="Task",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
            options=TaskOptions.settings_of({"model": "recorded"}),
        )
        runs = {}
        for minutes, model in enumerate(models_in_creation_order):
            run = TaskRun.objects.create(
                task=task, team=team, state={"model": model, "await_user_message": model == "warm"}
            )
            TaskRun.objects.filter(pk=run.pk).update(
                created_at=datetime(2026, 1, 1, 10, tzinfo=UTC) + timedelta(minutes=minutes)
            )
            runs[model] = run
        resumed = runs["resumed"]
        before = _mismatches("task", "options")

        TaskOptions.inherited_state(task, resumed.state, run_id=resumed.id)

        self.assertEqual(_mismatches("task", "options") - before, expected_mismatches)
