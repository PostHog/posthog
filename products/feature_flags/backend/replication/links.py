"""Project links for feature flag replication: which project sends flags to which.

A project sends or receives, never both, and receives from at most one project.
Both projects belong to the same organization. Callers check admin access to both projects to link them, and to
one of them to unlink them.
"""

from collections.abc import Iterable
from typing import Literal
from uuid import UUID

from django.db import connection, transaction
from django.db.models import Q

from rest_framework.exceptions import ValidationError

from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.ph_client import feature_enabled_or_false

from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink
from products.feature_flags.backend.replication.replicas import detach_rows, release_sources_without_targets

# pinned: feature flag key, rollout state lives server-side
REPLICATION_FEATURE_FLAG = "feature-flag-replication"
REPLICATION_UNAVAILABLE_ERROR = "Feature flag replication isn't available for this organization yet."


def replication_enabled(user: User, organization_id: str) -> bool:
    return feature_enabled_or_false(
        REPLICATION_FEATURE_FLAG,
        user.distinct_id or str(user.uuid),
        groups={"organization": organization_id},
        only_evaluate_locally=False,
        send_feature_flag_events=False,
    )


def links_of_team(team_id: int) -> list[FeatureFlagReplicationLink]:
    """The links where the project sends or receives, with both projects loaded."""
    # unscoped: a link concerns both projects, and the receiving one reads it too.
    return list(
        FeatureFlagReplicationLink.objects.unscoped()
        .filter(Q(team_id=team_id) | Q(target_team_id=team_id))
        .select_related("team", "target_team")
        .order_by("created_at", "id")
    )


def link_of_team(team_id: int, link_id: int) -> FeatureFlagReplicationLink | None:
    """The link where the project sends or receives, or None when it belongs to other projects."""
    # unscoped: the receiving project reads the link too.
    return (
        # nosemgrep: idor-lookup-without-team -- the Q filter keeps only links where this team sends or receives.
        FeatureFlagReplicationLink.objects.unscoped()
        .filter(Q(team_id=team_id) | Q(target_team_id=team_id), pk=link_id)
        .select_related("team", "target_team")
        .first()
    )


def _lock_organization_links(organization_id: str) -> None:
    # The rules read links of several projects, so two concurrent creates could both pass them.
    # A transaction-scoped advisory lock per organization serializes link changes without locking a hot row.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"ff-replication-links:{organization_id}"])


def _validate_new_link(source: Team, target: Team, organization_id: UUID) -> None:
    if source.pk == target.pk:
        raise ValidationError({"target_project_id": "A project can't send flags to itself."})
    if source.organization_id != organization_id or target.organization_id != organization_id:
        raise ValidationError({"target_project_id": "Both projects must be in this organization."})
    # Access checks run on the project, so an environment ID would skip the check of the project that owns it.
    if source.pk != source.project_id or target.pk != target.project_id:
        raise ValidationError({"target_project_id": "Link projects, not their environments."})
    links = FeatureFlagReplicationLink.objects.unscoped()
    if links.filter(target_team_id=source.pk).exists():
        raise ValidationError(
            {"target_project_id": f"{source.name} receives flags, so it can't send them. A project can't do both."}
        )
    if links.filter(team_id=target.pk).exists():
        raise ValidationError(
            {"target_project_id": f"{target.name} sends flags, so it can't receive them. A project can't do both."}
        )
    if links.filter(target_team_id=target.pk).exists():
        raise ValidationError({"target_project_id": f"{target.name} already receives flags from another project."})


def _log_link_change(
    link: FeatureFlagReplicationLink, user: User | None, was_impersonated: bool, action: Literal["created", "deleted"]
) -> None:
    value = {"source_project": link.team_id, "target_project": link.target_team_id}
    change = Change(
        type="Team",
        action=action,
        field="feature_flag_replication_link",
        before=value if action == "deleted" else None,
        after=value if action == "created" else None,
    )
    for team in (link.team, link.target_team):
        log_activity(
            organization_id=team.organization_id,
            team_id=team.pk,
            user=user,
            was_impersonated=was_impersonated,
            item_id=team.pk,
            scope="Team",
            activity="updated",
            detail=Detail(name=team.name, changes=[change]),
        )


def create_link(source: Team, target: Team, *, user: User, was_impersonated: bool) -> FeatureFlagReplicationLink:
    # The caller checked access in this organization, so both projects must still be in it.
    organization_id = source.organization_id
    with transaction.atomic():
        _lock_organization_links(str(organization_id))
        # Read both projects again under the lock: a project that moved to another organization meanwhile
        # must fail the same-organization rule.
        source = Team.objects.get(pk=source.pk)
        target = Team.objects.get(pk=target.pk)
        _validate_new_link(source, target, organization_id)
        link = FeatureFlagReplicationLink.objects.unscoped().create(team=source, target_team=target, created_by=user)
        _log_link_change(link, user, was_impersonated, "created")
    return link


def delete_link(link: FeatureFlagReplicationLink, *, user: User | None, was_impersonated: bool) -> bool:
    """Remove a link. The replicas in the target project become normal flags."""
    with transaction.atomic():
        # The link is locked before the rows. A save that adds this project holds its source flag and then locks
        # the link, so this transaction doesn't lock source flags, and the sources stop replicating after the
        # commit instead.
        locked = FeatureFlagReplicationLink.objects.unscoped().select_for_update().filter(pk=link.pk)
        if not list(locked.values_list("pk", flat=True)):
            # A concurrent delete of the same link already detached its replicas and logged it.
            return False
        source_ids = detach_rows(
            list(
                FeatureFlagReplica.objects.unscoped()
                .filter(team_id=link.team_id, target_team_id=link.target_team_id)
                .values_list("id", flat=True)
            ),
            release_sources=False,
        )
        locked.delete()
        _log_link_change(link, user, was_impersonated, "deleted")
        transaction.on_commit(lambda: release_sources_without_targets(source_ids))
    return True


def remove_links_of_teams(team_ids: Iterable[int], *, user: User | None, was_impersonated: bool) -> None:
    """Remove every link of these projects, for example when they move to another organization."""
    team_ids = list(team_ids)
    with transaction.atomic():
        for organization_id in sorted(
            {str(org) for org in Team.objects.filter(pk__in=team_ids).values_list("organization_id", flat=True)}
        ):
            _lock_organization_links(organization_id)
        links = (
            FeatureFlagReplicationLink.objects.unscoped()
            .filter(Q(team_id__in=team_ids) | Q(target_team_id__in=team_ids))
            .select_related("team", "target_team")
        )
        for link in links:
            delete_link(link, user=user, was_impersonated=was_impersonated)
