"""The work of the foreign keys to integration rows. The integrations SDK loads this module."""

from collections.abc import Sequence

from django.db import DEFAULT_DB_ALIAS

from posthog.integrations import IntegrationRecord
from posthog.models import Team

from products.signals.backend.models import (
    SignalReportSlackThread,
    SignalReportTrackerIssue,
    SignalTeamConfig,
    SignalUserAutonomyConfig,
)


def before_integrations_delete(rows: Sequence[IntegrationRecord]) -> None:
    if not any(row.kind == "github" for row in rows):
        return

    from products.signals.backend.github_identity.oauth_sync import github_role_source_login  # noqa: PLC0415
    from products.signals.backend.github_identity.triggers import revoke_disconnected_github_roles  # noqa: PLC0415

    team_sources = {(row.team_id, login) for row in rows if (login := github_role_source_login(row)) is not None}
    organizations = dict(
        Team.objects.using(DEFAULT_DB_ALIAS)
        .filter(pk__in={team for team, _ in team_sources})
        .values_list("pk", "organization_id")
    )
    sources = {(organizations[team], login) for team, login in team_sources if team in organizations}
    deleted_ids = {row.id for row in rows}
    for organization_id, github_org in sorted(sources):
        revoke_disconnected_github_roles(organization_id, github_org, exclude_ids=deleted_ids)


def before_integration_delete(row: IntegrationRecord) -> None:
    SignalTeamConfig.objects.filter(team_id=row.team_id, issue_tracking_integration_id=row.id).update(
        issue_tracking_integration=None
    )
    SignalUserAutonomyConfig.objects.filter(slack_notification_integration_id=row.id).update(
        slack_notification_integration=None
    )
    SignalReportTrackerIssue.objects.for_team(row.team_id).filter(integration_id=row.id).update(integration=None)
    SignalReportSlackThread.objects.for_team(row.team_id).filter(integration_id=row.id).update(integration=None)
