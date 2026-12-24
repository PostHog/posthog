from datetime import timedelta
from decimal import Decimal

from posthog.test.base import BaseTest

from django.apps import apps
from django.utils import timezone

from products.signals.backend.models import SignalScoutRun
from products.signals.backend.scout_harness.run_spend import MIN_RUNS_FOR_SPEND, ScoutRunSpend, own_run_spend
from products.signals.backend.scout_harness.trial_state import SCOUT_TRIAL_METADATA_KEY

SKILL = "signals-scout-errors"


class TestOwnRunSpend(BaseTest):
    def _run(
        self,
        cents: str | None,
        *,
        status: str = "completed",
        skill_name: str = SKILL,
        emitted_count: int = 0,
        emitted_report_ids: list[str] | None = None,
        edited_report_ids: list[str] | None = None,
        age: timedelta = timedelta(days=1),
        metadata: dict | None = None,
    ) -> None:
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(
            team=self.team, title="scout run", description="scout run", origin_product=Task.OriginProduct.SIGNALS_SCOUT
        )
        run = SignalScoutRun.objects.create(
            team=self.team,
            task_run=TaskRun.objects.create(task=task, team=self.team, status=status),
            skill_name=skill_name,
            skill_version=1,
            total_spend=Decimal(cents) if cents is not None else None,
            emitted_count=emitted_count,
            emitted_report_ids=emitted_report_ids or [],
            edited_report_ids=edited_report_ids or [],
            metadata=metadata or {},
        )
        SignalScoutRun.objects.unscoped().filter(pk=run.pk).update(created_at=timezone.now() - age)

    def test_reads_only_the_scouts_own_finished_billed_runs_in_the_window(self) -> None:
        self._run("10")
        self._run("30", emitted_count=2)
        self._run("40", status="failed", emitted_report_ids=["r1"])
        self._run("50", status="cancelled", edited_report_ids=["r2"])
        self._run("20")
        # Each of these would change a figure if it were read.
        self._run("900", status="in_progress")
        self._run(None)
        self._run("900", skill_name="signals-scout-general")
        self._run("900", age=timedelta(days=20))
        self._run("900", metadata={SCOUT_TRIAL_METADATA_KEY: {}})

        spend = own_run_spend(self.team.id, SKILL, since=timezone.now() - timedelta(days=14))

        assert spend == ScoutRunSpend(runs=5, total_cents=Decimal(150), median_cents=Decimal(30), quiet_runs=2)

    def test_too_few_runs_read_as_nothing(self) -> None:
        for _ in range(MIN_RUNS_FOR_SPEND - 1):
            self._run("10")

        assert own_run_spend(self.team.id, SKILL, since=timezone.now() - timedelta(days=14)) is None
