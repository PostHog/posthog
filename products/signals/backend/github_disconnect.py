from datetime import datetime
from functools import partial
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from posthog.egress.limiter.policies import Priority
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models.integration import GitHubIntegration
from posthog.models.integration.github_readiness import GitHubAccessUnavailable, GitHubReadinessStatus, github_readiness
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team import Team

from products.replay_vision.backend.facade.api import has_signal_emitting_scanner
from products.signals.backend.github_optional import ResearchAccessPolicy
from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalSourceConfig, SignalTeamConfig
from products.tasks.backend.facade.github_readiness import get_team_github_readiness


def _applicable_environments(team_id: int) -> Q:
    return Q(team_id=team_id) | Q(team_id=Team.objects.filter(pk=team_id).values("parent_team_id")[:1])


def _pending_episode(team_id: int) -> tuple[int, UUID] | None:
    row = (
        SignalTeamConfig.objects.filter(_applicable_environments(team_id), github_disconnect_id__isnull=False)
        .order_by(F("team__parent_team_id").asc(nulls_first=True))
        .values_list("team_id", "github_disconnect_id")
        .first()
    )
    if row is None or row[1] is None:
        return None
    return row[0], row[1]


def pending_github_disconnect(team_id: int) -> UUID | None:
    episode = _pending_episode(team_id)
    return episode[1] if episode else None


def record_github_disconnect(row: IntegrationRecord) -> None:
    project = Team.objects.filter(pk=row.team_id).first()
    if project is None:
        return
    environments = Team.objects.filter(Q(pk=project.pk) | Q(parent_team=project)).values("pk")
    if not (
        SignalTeamConfig.objects.filter(team_id__in=environments, onboarding__completed_at__isnull=False)
        .exclude(onboarding__completed_at=None)
        .exists()
        or SignalSourceConfig.objects.filter(team_id__in=environments, enabled=True).exists()
        or SignalScoutConfig.objects.for_team(project.id).filter(enabled=True).exists()
        or SignalReport.objects.filter(team_id__in=environments).exists()
        or has_signal_emitting_scanner(project.id, include_child_teams=True)
    ):
        return
    config = get_or_create_team_extension(project, SignalTeamConfig)
    with transaction.atomic():
        config = SignalTeamConfig.objects.select_for_update().get(pk=config.pk)
        verify_remaining = False
        for other in IntegrationManager.github.oauth.list(project.id):
            if other.id == row.id:
                continue
            readiness = github_readiness(
                GitHubIntegration(other, source="signals_github_disconnect", priority=Priority.BATCH)
            )
            if readiness.status == GitHubReadinessStatus.READY:
                return
            verify_remaining |= readiness.status == GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE
        config.github_disconnect_id = uuid4()
        config.save(update_fields=["github_disconnect_id", "updated_at"])
        if verify_remaining:
            _schedule_project_recovery(project.id)


def clear_disconnect_after_reconnect(team_id: int) -> bool:
    pending = _pending_episode(team_id)
    if pending is None:
        return True
    project_id, episode = pending
    readiness = get_team_github_readiness(project_id, verify=True)
    if readiness.status == GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE:
        raise GitHubAccessUnavailable(readiness.status)
    if readiness.status != GitHubReadinessStatus.READY:
        return False
    with transaction.atomic():
        config = (
            SignalTeamConfig.objects.select_for_update()
            .filter(team_id=project_id, github_disconnect_id=episode)
            .first()
        )
        if config is None:
            return pending_github_disconnect(team_id) is None
        config.github_disconnect_id = None
        config.onboarding = {**(config.onboarding or {}), "signal_backlog_resumed_at": timezone.now().isoformat()}
        config.save(update_fields=["github_disconnect_id", "onboarding", "updated_at"])
        _schedule_project_recovery(config.team_id)
    return pending_github_disconnect(team_id) is None


def predates_signal_activation(team: Team, observed_at: datetime) -> bool:
    project_id = team.parent_team_id or team.id
    states = SignalTeamConfig.objects.filter(team_id__in={team.id, project_id}).values_list("onboarding", flat=True)
    for state in states:
        if state and any(
            value and observed_at <= datetime.fromisoformat(value)
            for value in (
                state.get("completed_at"),
                state.get("signal_backlog_resumed_at"),
                (state.get("github_disconnect_confirmation") or {}).get("confirmed_at"),
            )
        ):
            return True
    if ResearchAccessPolicy.enabled(project_id):
        return False
    installs = IntegrationManager.github.oauth.list(team.id)
    return all(observed_at <= install.created_at for install in installs)


def _schedule_project_recovery(project_id: int) -> None:
    from products.signals.backend.github_readiness_tasks import resume_github_blocked_reports  # noqa: PLC0415

    team_ids = Team.objects.filter(Q(id=project_id) | Q(parent_team_id=project_id)).values_list("id", flat=True)
    for team_id in team_ids:
        transaction.on_commit(partial(resume_github_blocked_reports.delay, team_id), robust=True)


def confirm_github_disconnect(team_id: int, episode: UUID, user_id: int) -> None:
    with transaction.atomic():
        config = (
            SignalTeamConfig.objects.select_for_update()
            .filter(_applicable_environments(team_id), github_disconnect_id=episode)
            .first()
        )
        if config is None:
            return
        config.onboarding = {
            **(config.onboarding or {}),
            "github_disconnect_confirmation": {
                "disconnect_id": str(episode),
                "user_id": user_id,
                "confirmed_at": timezone.now().isoformat(),
            },
        }
        config.github_disconnect_id = None
        config.save(update_fields=["onboarding", "github_disconnect_id", "updated_at"])
        _schedule_project_recovery(config.team_id)
