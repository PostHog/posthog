"""The per-scout lifecycle lock: who may pause, silence, or remove one scout.

`signal_scout:write` is project-wide, and an unattended agent holding a member's credential
carries it exactly as a person does. That is the right bar for tuning a schedule, and too weak
for the lifecycle: one bulk pause silences a project's whole fleet, and a resume has to pass the
enabled-scout maximum that a pause does not, so the fleet does not come back in one step.

A scout that opts in (`SignalScoutConfig.lifecycle_locked`) therefore asks for the same claim
`write_scopes` asks for, resolved the same way: the person the runs act as, or a project admin.

This module holds the parts two products share. The signals config API reads them for its own
write paths, and the skills product reads them through the signals facade, because archiving a
scout's skill stops the scout just as surely as deleting its config does.
"""

from collections.abc import Mapping, Sequence

from django.db.models import OuterRef, Q, Subquery

import structlog
from prometheus_client import Counter

from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.models.team.team import Team
from posthog.models.user import User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action
from products.signals.backend.models import SignalScoutConfig
from products.signals.backend.scout_harness.skill_loader import (
    latest_scout_version_author,
    resolve_scout_acting_user_id,
)
from products.skills.backend.models.skills import LLMSkill

logger = structlog.get_logger(__name__)

LIFECYCLE_WRITES_REFUSED = Counter(
    "signals_scout_lifecycle_writes_refused",
    "Writes to a locked scout's lifecycle refused by the owner gate",
    labelnames=["action", "auth_kind"],
)

# The fields the lock protects, alongside removing the scout. `enabled` stops the scout running
# and `emit` stops it reporting, so either one silences it.
LOCK_PROTECTED_FIELDS = ("enabled", "emit", "lifecycle_locked")


class ScoutLifecycleLocked(Exception):
    """A locked scout refused a lifecycle write. Carries the message to show the caller.

    A plain exception rather than a DRF error, because the skills product raises it from an MCP
    tool as well as from an endpoint, and each entrypoint renders it its own way.
    """


class ScoutConfigNameTaken(Exception):
    """A skill rename would move a scout's config onto a name another config already holds."""


def resolve_auth_kind(authenticator: object) -> str:
    """How a caller authenticated, as a bounded metric label.

    A refusal matters most when it comes from an unattended agent holding a member's credential,
    so the counter has to separate a token from a person at a browser.
    """
    if isinstance(authenticator, OAuthAccessTokenAuthentication):
        return "oauth"
    if isinstance(authenticator, PersonalAPIKeyAuthentication):
        return "personal_api_key"
    if isinstance(authenticator, SessionAuthentication):
        return "session"
    return "other"


def canonical_team(team: Team) -> Team:
    """The team a scout config lives under. A child environment resolves to its parent."""
    return team.parent_team or team


def lock_protected_changes(requested: object, *, config: SignalScoutConfig | None) -> list[str]:
    """Which protected fields a write body would actually change on an existing scout.

    Only a change counts: clients resend whole config objects, so a body repeating the current
    `enabled` must not be refused as a pause. A malformed value counts as an attempt to change the
    field — the serializer rejects it afterwards, and the gate must not be the thing that lets it
    through. Nothing is protected while the scout is unlocked, except the lock itself: turning it
    on decides who may turn it off, so it asks for the same claim from the start.
    """
    if config is None or not isinstance(requested, Mapping):
        return []
    changed = [
        field for field in LOCK_PROTECTED_FIELDS if field in requested and requested[field] != getattr(config, field)
    ]
    if not changed:
        return []
    return changed if config.lifecycle_locked or "lifecycle_locked" in changed else []


def _resolve_scout_lifecycle_owner_ids(team: Team, configs: Mapping[str, SignalScoutConfig]) -> dict[str, int | None]:
    """The person the lock protects: the acting user, also after the skill is archived.

    Same rule as `resolve_scout_acting_user_id`: the latest authored version names the owner, and
    nobody holds the claim when that author lost access.

    The delete flow archives the skill before it deletes the config. The acting-user lookup reads
    live versions only, so without this fallback the skill author loses the claim between the two
    steps and gets a refusal for their own scout. Only the most recent archive counts: an archive
    stamps one `updated_at` on every version it tombstones, and an older skill that once used the
    name must not give its author the claim.
    """
    versions = LLMSkill.objects.filter(team=team, name__in=configs)
    live_names = set(versions.filter(deleted=False).values_list("name", flat=True))
    last_archive = versions.filter(name=OuterRef("name"), deleted=True).order_by("-updated_at").values("updated_at")[:1]
    authors: dict[str, int] = dict(
        versions.filter(Q(deleted=False) | Q(deleted=True, updated_at=Subquery(last_archive)))
        .exclude(deleted=True, name__in=live_names)
        .filter(created_by__isnull=False)
        .order_by("name", "-version", "-created_at")
        .distinct("name")
        .values_list("name", "created_by_id")
    )
    author_members = set(team.all_users_with_access().filter(id__in=authors.values()).values_list("id", flat=True))
    owners: dict[str, int | None] = {
        name: author_id if author_id in author_members else None for name, author_id in authors.items()
    }
    # A newest version that lost its author to a deleted account leaves nobody holding the claim,
    # as it leaves the runs with nobody to act as.
    latest_authorless_names = [
        name
        for name, author_id in versions.filter(deleted=False, name__in=authors)
        .order_by("name", "-version", "-created_at")
        .distinct("name")
        .values_list("name", "created_by_id")
        if author_id is None
    ]
    for name in latest_authorless_names:
        latest_author = latest_scout_version_author(team, name)
        if latest_author is not None and latest_author.user_id is None:
            owners[name] = None
    missing = {name: config for name, config in configs.items() if name not in owners}
    if missing:
        candidate_ids = {
            user_id
            for config in missing.values()
            for user_id in (config.enabled_by_id, config.created_by_id)
            if user_id is not None
        }
        members = set(team.all_users_with_access().filter(id__in=candidate_ids).values_list("id", flat=True))
        for name, config in missing.items():
            owners[name] = next(
                (user_id for user_id in (config.enabled_by_id, config.created_by_id) if user_id in members), None
            )
    return owners


def resolve_scout_lifecycle_owner_id(team: Team, skill_name: str, config: SignalScoutConfig) -> int | None:
    return _resolve_scout_lifecycle_owner_ids(team, {skill_name: config})[skill_name]


def _is_project_admin(user: User, team: Team) -> bool:
    # Editing the project needs the admin level, the same bar as the lock's admin override.
    return authorization.check(resource=Resource.project(team.id), action=Action.EDIT, subject=Subject(user_id=user.pk))


def user_holds_scout_lifecycle_claims(*, team: Team, configs: Sequence[SignalScoutConfig], user: User) -> bool:
    if not configs:
        return True
    if _is_project_admin(user, team):
        return True
    owners = _resolve_scout_lifecycle_owner_ids(team, {config.skill_name: config for config in configs})
    return all(owner_id == user.pk for owner_id in owners.values())


def user_holds_scout_lifecycle_claim(
    *,
    team: Team,
    skill_name: str,
    config: SignalScoutConfig,
    user: User,
) -> bool:
    """Whether this person may move a locked scout's lifecycle.

    The acting user comes from `resolve_scout_acting_user_id`, never `LLMSkillOwner`: any skill
    editor can rewrite that owner list, so reading it here would let an editor appoint themselves
    and pass the gate.
    """
    if _is_project_admin(user, team):
        return True
    return resolve_scout_lifecycle_owner_id(team, skill_name, config) == user.pk


def record_lifecycle_refusal(
    *,
    team: Team,
    skill_name: str,
    action: str,
    auth_kind: str,
    user_id: int | None,
    fields: list[str] | None = None,
) -> None:
    """Count and log a refused lifecycle write, so the rate is visible per action and auth kind."""
    LIFECYCLE_WRITES_REFUSED.labels(action=action, auth_kind=auth_kind).inc()
    logger.warning(
        "signals_scout: locked lifecycle write refused",
        team_id=team.id,
        skill_name=skill_name,
        action=action,
        fields=sorted(fields or []),
        user_id=user_id,
        auth_kind=auth_kind,
    )


def _refuse_without_claim(
    *,
    team: Team,
    skill_name: str,
    config: SignalScoutConfig,
    user: User,
    authenticator: object,
    action: str,
    verb: str,
) -> None:
    """Raise `ScoutLifecycleLocked` for a locked scout unless the caller holds its claim."""
    if not config.lifecycle_locked:
        return
    if user_holds_scout_lifecycle_claim(team=team, skill_name=skill_name, config=config, user=user):
        return
    record_lifecycle_refusal(
        team=team,
        skill_name=skill_name,
        action=action,
        auth_kind=resolve_auth_kind(authenticator),
        user_id=user.pk,
    )
    raise ScoutLifecycleLocked(
        f"This scout is locked, so only the person its runs act as or a project admin can {verb} it."
    )


def assert_can_archive_scout_skill(
    *,
    team: Team,
    skill_name: str,
    user: User,
    authenticator: object = None,
) -> None:
    """Refuse to archive the skill behind a locked scout unless the caller owns it.

    Archiving is how the product removes a custom scout: the delete flow tombstones the skill
    first, and only then deletes the config. So a lock that guarded the config alone would still
    let a non-owner stop a locked scout for good, and there is no way to unarchive a skill.

    A no-op for a skill that is not a scout, or whose scout never opted in.
    """
    scoped_team = canonical_team(team)
    config = SignalScoutConfig.objects.for_team(scoped_team.id).filter(skill_name=skill_name).first()
    if config is None:
        return
    _refuse_without_claim(
        team=scoped_team,
        skill_name=skill_name,
        config=config,
        user=user,
        authenticator=authenticator,
        action="archive_skill",
        verb="delete",
    )


def _publish_claim_holder_id(team: Team, skill_name: str, config: SignalScoutConfig, *, version: int) -> int | None:
    """Who may publish `version` of a locked scout's skill, read from the versions before it.

    A first version recreates an archived skill. Its claim stays with the author of the most recent
    archive, as `_resolve_scout_lifecycle_owner_ids` reads it, so whoever enabled the config cannot
    take back a scout that a teammate edited, locked and archived.
    """
    if version == 1:
        last_archive = (
            LLMSkill.objects.filter(team=team, name=skill_name, deleted=True)
            .order_by("-updated_at")
            .values_list("updated_at", flat=True)
            .first()
        )
        if last_archive is not None:
            author_id = (
                LLMSkill.objects.filter(
                    team=team, name=skill_name, deleted=True, updated_at=last_archive, created_by__isnull=False
                )
                .order_by("-version", "-created_at")
                .values_list("created_by_id", flat=True)
                .first()
            )
            if author_id is not None:
                return author_id if team.all_users_with_access().filter(id=author_id).exists() else None
    return resolve_scout_acting_user_id(team, skill_name, config, version=version - 1)


def assert_can_publish_scout_skill(*, team: Team, skill_name: str, version: int, user: User) -> None:
    """Refuse a new version of a locked scout's skill unless the caller holds its claim.

    A scout runs as the author of its latest version, so publishing hands the scout, and with it
    the lock, to the publisher. The claim is read from the versions before `version`, because the
    guard runs after the new version is written.

    The config row lock serializes this with a config update that turns the lock on: whichever
    commits second sees the other's change.
    """
    scoped_team = canonical_team(team)
    if team.pk != scoped_team.pk:
        # Scouts read their skill from the project's own team, so a child environment's skill
        # with the same name never runs as the scout.
        return
    config = (
        SignalScoutConfig.objects.for_team(scoped_team.id).select_for_update().filter(skill_name=skill_name).first()
    )
    if config is None or not config.lifecycle_locked:
        return
    if _is_project_admin(user, scoped_team):
        return
    if _publish_claim_holder_id(scoped_team, skill_name, config, version=version) == user.pk:
        return
    record_lifecycle_refusal(
        team=scoped_team, skill_name=skill_name, action="publish_skill", auth_kind="other", user_id=user.pk
    )
    raise ScoutLifecycleLocked(
        "This scout is locked, so only the person its runs act as or a project admin can edit its instructions."
    )


def rename_scout_with_skill(
    *,
    team: Team,
    skill_name: str,
    new_name: str,
    user: User | None,
    authenticator: object = None,
) -> None:
    """Move a scout's config to its skill's new name, behind the same gate as archiving.

    The config is keyed on the skill name. A rename that left it behind would orphan the config
    and stop the scout, so a rename removes a scout as surely as an archive does. Call it inside
    the rename transaction, before the skill rows move: the owner lookup reads the old name.

    A no-op for a skill that is not a scout. A caller with no acting user is a system path, so it
    is not gated.
    """
    scoped_team = canonical_team(team)
    configs = SignalScoutConfig.objects.for_team(scoped_team.id)
    config = configs.select_for_update().filter(skill_name=skill_name).first()
    if config is None:
        return
    if user is not None:
        _refuse_without_claim(
            team=scoped_team,
            skill_name=skill_name,
            config=config,
            user=user,
            authenticator=authenticator,
            action="rename_skill",
            verb="rename",
        )
    if configs.filter(skill_name=new_name).exists():
        raise ScoutConfigNameTaken(
            "Another scout config already uses this name. Delete that config or pick another name."
        )
    config.skill_name = new_name
    config.save(update_fields=["skill_name", "updated_at"])
