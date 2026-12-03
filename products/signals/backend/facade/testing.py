from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from unittest.mock import patch

from django.db.models import Q
from django.test import override_settings

from posthog.models import Team

from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalScoutRun, SignalSpend
from products.signals.backend.trial.policy import TrialPolicy

__all__ = [
    "claim_trial",
    "file_scout_report",
    "create_source_scout",
    "report_task_run_limits_payload",
    "trial_incomplete_sources",
]


def claim_trial(*, team: Team, user_id: int) -> UUID:
    return TrialPolicy(team).claim(user_id=user_id).id


def trial_incomplete_sources(*, team: Team, grant_id: UUID) -> int:
    return (
        SignalSpend.objects.unscoped()
        .filter(trial_grant_id=grant_id, trial_grant__team_id=team.parent_team_id or team.id)
        .filter(Q(accounting_pending=True) | Q(accounting_failed=True))
        .count()
    )


@contextmanager
def report_task_run_limits_payload(region_config: dict) -> Iterator[None]:
    """Serve `region_config` as the US entry of the `signal-report-task-limits` flag payload."""
    with (
        override_settings(CLOUD_DEPLOYMENT="US"),
        patch("products.signals.backend.report_task_limits.read_flag_payload", return_value={"US": region_config}),
    ):
        yield


def file_scout_report(*, team_id: int, scout_id: str, task_run_id: UUID, title: str, summary: str) -> UUID:
    scout = SignalScoutConfig.objects.for_team(team_id).get(pk=scout_id)
    report = SignalReport.objects.create(
        team_id=team_id, status=SignalReport.Status.READY, title=title, summary=summary
    )
    SignalScoutRun.objects.for_team(team_id).create(
        team_id=team_id,
        task_run_id=task_run_id,
        scout_config=scout,
        skill_name=scout.skill_name,
        skill_version=1,
        emitted_report_ids=[str(report.pk)],
    )
    return report.pk


def create_source_scout(*, team_id: int, owner_id: int, source_product: str, source_id: str, skill_name: str) -> UUID:
    return (
        SignalScoutConfig.objects.for_team(team_id)
        .create(
            team_id=team_id,
            source_product=source_product,
            source_id=source_id,
            skill_name=skill_name,
            enabled=True,
            created_by_id=owner_id,
            enabled_by_id=owner_id,
        )
        .pk
    )
