"""Feature flag replication: project links, for views and for code outside the feature flags product."""

from collections.abc import Iterable
from datetime import datetime

from posthog.dataclasses import frozen
from posthog.models import Team, User

from products.feature_flags.backend.models.replication import FeatureFlagReplicationLink
from products.feature_flags.backend.replication import links as _links


@frozen
class ReplicationLinkProject:
    id: int
    name: str


@frozen
class ReplicationLink:
    id: int
    source_project: ReplicationLinkProject
    target_project: ReplicationLinkProject
    created_at: datetime


def _to_contract(link: FeatureFlagReplicationLink) -> ReplicationLink:
    return ReplicationLink(
        id=link.pk,
        source_project=ReplicationLinkProject(id=link.team_id, name=link.team.name),
        target_project=ReplicationLinkProject(id=link.target_team_id, name=link.target_team.name),
        created_at=link.created_at,
    )


def replication_enabled(user: User, organization_id: str) -> bool:
    return _links.replication_enabled(user, organization_id)


def links_of_project(project_id: int) -> list[ReplicationLink]:
    """The links where the project sends or receives flags."""
    return [_to_contract(link) for link in _links.links_of_team(project_id)]


def create_replication_link(source: Team, target: Team, *, user: User, was_impersonated: bool) -> ReplicationLink:
    """Let ``source`` send flags to ``target``. Raises ValidationError when the link breaks a rule."""
    return _to_contract(_links.create_link(source, target, user=user, was_impersonated=was_impersonated))


def delete_replication_link(project_id: int, link_id: int, *, user: User | None, was_impersonated: bool) -> bool:
    """Remove a link where the project sends or receives. Returns False when no such link exists."""
    link = _links.link_of_team(project_id, link_id)
    if link is None:
        return False
    return _links.delete_link(link, user=user, was_impersonated=was_impersonated)


def remove_replication_links_of_teams(team_ids: Iterable[int], *, user: User | None, was_impersonated: bool) -> None:
    """Stop replication to and from these projects. Call it before they move to another organization."""
    _links.remove_links_of_teams(team_ids, user=user, was_impersonated=was_impersonated)
