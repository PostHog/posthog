from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, patch

from django.db import transaction
from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.clickhouse.client.connection import ClickHouseUser

from products.signals.backend.autostart_reevaluation import (
    AUTOSTART_REEVALUATION_LIMIT,
    AutostartSetting,
    start_ready_reports,
)
from products.signals.backend.models import AutonomyPriority, SignalReport, SignalTeamConfig
from products.signals.backend.task_run_artefacts import record_implementation_task
from products.tasks.backend.models import Task

AUTOSTART = "products.signals.backend.auto_start.maybe_autostart_from_report_artefacts"


class TestAutostartSettingWidens(SimpleTestCase):
    @parameterized.expand(
        [
            ("turned_on", (False, "P2"), (True, "P2"), True),
            ("turned_on_by_clearing_the_switch", (False, "P2"), (None, "P2"), True),
            ("threshold_widened", (True, "P1"), (True, "P3"), True),
            ("threshold_narrowed", (True, "P3"), (True, "P1"), False),
            ("turned_off", (True, "P2"), (False, "P4"), False),
            ("stays_off_with_a_wider_threshold", (False, "P1"), (False, "P3"), False),
            ("unchanged", (True, "P2"), (True, "P2"), False),
            # A null switch with the P4 column default reads as the unchosen P2, so storing P4 widens it.
            ("unchosen_default_to_p4", (None, "P4"), (True, "P4"), True),
        ]
    )
    def test_widens(self, _name: str, before: tuple, after: tuple, expected: bool) -> None:
        def setting(switch: bool | None, priority: str) -> AutostartSetting:
            return AutostartSetting.of(SignalTeamConfig(autostart_enabled=switch, default_autostart_priority=priority))

        assert setting(*after).widens(setting(*before)) is expected


class TestStartReadyReports(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        SignalTeamConfig.objects.update_or_create(
            team=self.team, defaults={"autostart_enabled": True, "default_autostart_priority": AutonomyPriority.P2}
        )

    def _report(self, priority: str = "P1", **fields) -> str:
        report = SignalReport.objects.create(
            team=self.team,
            title="t",
            summary="s",
            **{
                "status": SignalReport.Status.READY,
                "latest_actionability": "immediately_actionable",
                "latest_already_addressed": False,
                "priority_sort_rank": AutonomyPriority.values.index(priority),
                **fields,
            },
        )
        return str(report.id)

    def _start_run(self, report_id: str) -> None:
        task = Task.objects.create(
            team=self.team,
            signal_report_id=report_id,
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            title="Implementation",
            repository="example/repo",
            internal=True,
        )
        with transaction.atomic():
            record_implementation_task(team_id=self.team.id, report_id=report_id, task_id=str(task.id))

    @parameterized.expand([("prs_on", True), ("prs_turned_off_again", False)])
    def test_starts_only_fix_ready_reports_the_threshold_covers(self, _name: str, enabled: bool) -> None:
        SignalTeamConfig.objects.filter(team=self.team).update(autostart_enabled=enabled)
        urgent = self._report(priority="P0")
        high = self._report(priority="P1")
        self._report(priority="P3")
        self._report(status=SignalReport.Status.SUPPRESSED)
        self._report(latest_actionability="requires_human_input")
        self._report(latest_already_addressed=True)
        self._report(user_authored=True)
        self._start_run(self._report())

        with patch(AUTOSTART, new_callable=AsyncMock) as autostart:
            evaluated = start_ready_reports(team_id=self.team.id)

        expected = [urgent, high] if enabled else []
        assert evaluated == expected
        assert [call.kwargs for call in autostart.await_args_list] == [
            {"team_id": self.team.id, "report_id": report_id, "ch_user": ClickHouseUser.SIGNALS}
            for report_id in expected
        ]

    def test_one_change_starts_at_most_the_limit(self) -> None:
        for _ in range(AUTOSTART_REEVALUATION_LIMIT + 2):
            self._report()

        with patch(AUTOSTART, new_callable=AsyncMock, side_effect=RuntimeError("temporal down")) as autostart:
            evaluated = start_ready_reports(team_id=self.team.id)

        assert len(evaluated) == AUTOSTART_REEVALUATION_LIMIT
        assert autostart.await_count == AUTOSTART_REEVALUATION_LIMIT
