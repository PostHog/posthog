import time
from datetime import datetime, timedelta
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from parameterized import parameterized

from posthog.models.team.team import Team

from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.artefact_schemas import Dismissal, ReportLink
from products.signals.backend.enums import ReportLinkKind
from products.signals.backend.models import (
    SignalActorKind,
    SignalReport,
    SignalReportAction,
    SignalReportArtefact,
    SignalReportPullRequest,
    SignalTeamConfig,
)
from products.signals.backend.report_auto_close import (
    AUTO_CLOSE_DEFAULT_ON_FROM,
    DEFAULT_INACTIVITY_DAYS,
    _close_inactive_report,
    close_inactive_reports,
)

_PAST_THE_WINDOW = timedelta(days=DEFAULT_INACTIVITY_DAYS + 1)
_ONE_DAY = timedelta(days=1)


class TestCloseInactiveReports(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self._set_project_created(AUTO_CLOSE_DEFAULT_ON_FROM + _ONE_DAY)

    def _set_project_created(self, created_at: datetime) -> None:
        Team.objects.filter(pk=self.team.pk).update(created_at=created_at)

    def _report(self, *, untouched_for: timedelta = _PAST_THE_WINDOW, **fields: Any) -> SignalReport:
        report = SignalReport.objects.create(
            team=self.team,
            status=fields.pop("status", SignalReport.Status.READY),
            title="Checkout fails for returning customers",
            signal_count=1,
            total_weight=1.0,
            **fields,
        )
        SignalReport.objects.filter(pk=report.pk).update(updated_at=timezone.now() - untouched_for)
        return report

    def _artefact(
        self,
        report: SignalReport,
        artefact_type: str,
        *,
        age: timedelta,
        edited: timedelta | None = None,
        **fields: Any,
    ) -> None:
        artefact = SignalReportArtefact.objects.create(
            team=self.team, report=report, type=artefact_type, content="{}", **fields
        )
        now = timezone.now()
        SignalReportArtefact.objects.filter(pk=artefact.pk).update(
            created_at=now - age, updated_at=now - (edited if edited is not None else age)
        )

    def _note(self, report: SignalReport) -> None:
        self._artefact(report, SignalReportArtefact.ArtefactType.NOTE, age=_ONE_DAY)

    def _ranking_score(self, report: SignalReport) -> None:
        self._artefact(report, SignalReportArtefact.ArtefactType.RANKING_SCORE, age=_ONE_DAY)

    def _old_note(self, report: SignalReport) -> None:
        self._artefact(report, SignalReportArtefact.ArtefactType.NOTE, age=_PAST_THE_WINDOW)

    def _edited_old_note(self, report: SignalReport) -> None:
        self._artefact(report, SignalReportArtefact.ArtefactType.NOTE, age=_PAST_THE_WINDOW, edited=_ONE_DAY)

    def _step_of(self, step: SignalReport, plan: SignalReport) -> None:
        SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(step.id),
            content=ReportLink(kind=ReportLinkKind.PART_OF, report_id=str(plan.id)),
            attribution=ArtefactAttribution.system(),
        )
        long_ago = timezone.now() - _PAST_THE_WINDOW
        SignalReportArtefact.objects.filter(report=step).update(created_at=long_ago, updated_at=long_ago)

    def _view(self, report: SignalReport) -> None:
        SignalReportAction.objects.for_team(self.team.id).create(
            team=self.team,
            report=report,
            user=self.user,
            type=SignalReportAction.ActionType.VIEW,
            last_at=timezone.now() - _ONE_DAY,
        )

    def _pull_request_event(self, report: SignalReport) -> None:
        pull_request = SignalReportPullRequest.objects.for_team(self.team.id).create(
            team=self.team,
            repository="posthog/posthog",
            number=123,
            url="https://github.com/PostHog/posthog/pull/123",
            state=SignalReportPullRequest.State.OPEN,
        )
        self._artefact(
            report,
            SignalReportArtefact.ArtefactType.PULL_REQUEST,
            age=_PAST_THE_WINDOW,
            pull_request=pull_request,
            actor_kind=SignalActorKind.TASK,
        )

    def _sweep(self) -> tuple[int, MagicMock]:
        with patch("products.signals.backend.tasks.close_inactive_report_pr") as close_pr:
            with self.captureOnCommitCallbacks(execute=True):
                closed = close_inactive_reports(deadline=time.monotonic() + 60)
        return closed, close_pr

    def test_inactive_report_is_dismissed_as_inactive_and_its_pr_close_is_queued(self) -> None:
        report = self._report()

        closed, close_pr = self._sweep()

        assert closed == 1
        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED
        dismissal = SignalReportArtefact.objects.get(report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL)
        assert Dismissal.model_validate_json(dismissal.content) == Dismissal(state="suppressed", reason="inactive")
        assert dismissal.actor_kind == SignalActorKind.SYSTEM
        close_pr.delay.assert_called_once_with(report_id=str(report.id), team_id=self.team.id)

    @parameterized.expand(
        [
            ("old_work_log_entry", "_old_note", {}, True),
            ("ranking_rescore", "_ranking_score", {}, True),
            ("pending_input", None, {"status": SignalReport.Status.PENDING_INPUT}, True),
            ("recent_work_log_entry", "_note", {}, False),
            ("edited_work_log_entry", "_edited_old_note", {}, False),
            ("recent_view", "_view", {}, False),
            ("recent_pull_request_event", "_pull_request_event", {}, False),
            ("recent_signal", None, {"untouched_for": _ONE_DAY}, False),
            ("written_by_a_person", None, {"user_authored": True}, False),
            ("already_resolved", None, {"status": SignalReport.Status.RESOLVED}, False),
        ]
    )
    def test_only_a_report_with_no_recent_activity_closes(
        self, _name: str, activity: str | None, report_fields: dict[str, Any], closes: bool
    ) -> None:
        report = self._report(**report_fields)
        if activity is not None:
            getattr(self, activity)(report)

        closed, _ = self._sweep()

        assert closed == (1 if closes else 0)
        report.refresh_from_db()
        assert (report.status == SignalReport.Status.SUPPRESSED) is closes

    @parameterized.expand(
        [
            ("new_project_without_config", _ONE_DAY, False, None, True),
            ("new_project_never_chose", _ONE_DAY, True, None, True),
            ("new_project_turned_off", _ONE_DAY, True, 0, False),
            ("old_project_without_config", -_ONE_DAY, False, None, False),
            ("old_project_never_chose", -_ONE_DAY, True, None, False),
            ("old_project_turned_on", -_ONE_DAY, True, DEFAULT_INACTIVITY_DAYS, True),
        ]
    )
    def test_sweep_covers_new_projects_and_projects_that_turned_it_on(
        self, _name: str, created_after_default_on: timedelta, has_config: bool, choice: int | None, closes: bool
    ) -> None:
        self._set_project_created(AUTO_CLOSE_DEFAULT_ON_FROM + created_after_default_on)
        if has_config:
            SignalTeamConfig.objects.create(team=self.team, auto_close_inactive_reports_after_days=choice)
        report = self._report()

        closed, _ = self._sweep()

        assert closed == (1 if closes else 0)
        report.refresh_from_db()
        assert (report.status == SignalReport.Status.SUPPRESSED) is closes

    @parameterized.expand([("inside_the_window", 15, False), ("past_the_window", 31, True)])
    def test_sweep_applies_the_window_the_project_stored(self, _name: str, untouched_days: int, closes: bool) -> None:
        SignalTeamConfig.objects.create(team=self.team, auto_close_inactive_reports_after_days=30)
        report = self._report(untouched_for=timedelta(days=untouched_days))

        closed, _ = self._sweep()

        assert closed == (1 if closes else 0)
        report.refresh_from_db()
        assert (report.status == SignalReport.Status.SUPPRESSED) is closes

    def test_report_stays_open_when_the_project_turns_the_setting_off_after_the_listing(self) -> None:
        report = self._report()
        SignalTeamConfig.objects.create(team=self.team, auto_close_inactive_reports_after_days=0)

        closed = _close_inactive_report(self.team.id, report.id, days=DEFAULT_INACTIVITY_DAYS, now=timezone.now())

        assert closed is False
        report.refresh_from_db()
        assert report.status == SignalReport.Status.READY

    def test_closing_an_inactive_step_leaves_its_plan_open(self) -> None:
        plan = self._report(untouched_for=_ONE_DAY, user_authored=True)
        step = self._report()
        self._step_of(step, plan)

        closed, _ = self._sweep()

        assert closed == 1
        step.refresh_from_db()
        plan.refresh_from_db()
        assert step.status == SignalReport.Status.SUPPRESSED
        assert plan.status == SignalReport.Status.READY
