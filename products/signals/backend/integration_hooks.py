"""The work of the foreign keys to integration rows. The integrations SDK loads this module."""

from functools import partial

from django.db import transaction

from posthog.integrations import IntegrationRecord
from posthog.models import Team

from products.signals.backend.models import (
    SignalReportSlackThread,
    SignalReportTrackerIssue,
    SignalTeamConfig,
    SignalUserAutonomyConfig,
)


def before_integration_delete(row: IntegrationRecord) -> None:
    if row.kind == "github":
        from products.signals.backend.github_identity.oauth_sync import (
            integration_is_github_organization,  # noqa: PLC0415
        )
        from products.signals.backend.tasks import revoke_disconnected_github_role_memberships  # noqa: PLC0415

        if integration_is_github_organization(row):
            org_id = Team.objects.filter(pk=row.team_id).values_list("organization_id", flat=True).first()
            if org_id is not None:
                transaction.on_commit(
                    partial(
                        revoke_disconnected_github_role_memberships.delay,
                        organization_id=str(org_id),
                        github_org=str(row.config["account"]["name"]).strip().lower(),
                    )
                )
    SignalTeamConfig.objects.filter(team_id=row.team_id, issue_tracking_integration_id=row.id).update(
        issue_tracking_integration=None
    )
    SignalUserAutonomyConfig.objects.filter(slack_notification_integration_id=row.id).update(
        slack_notification_integration=None
    )
    SignalReportTrackerIssue.objects.for_team(row.team_id).filter(integration_id=row.id).update(integration=None)
    SignalReportSlackThread.objects.for_team(row.team_id).filter(integration_id=row.id).update(integration=None)
