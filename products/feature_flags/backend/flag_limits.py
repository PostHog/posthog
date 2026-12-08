from enum import Enum

from django.conf import settings
from django.db.models import QuerySet

from rest_framework import serializers

from posthog.models.team import Team

from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.team_feature_flags_config import TeamFeatureFlagsConfig


def resolve_max_feature_flags(override: int | None) -> int:
    """Effective flag-count cap for a team, given its stored override."""
    return override if override is not None else settings.MAX_FEATURE_FLAGS_PER_TEAM


def resolve_max_archived_feature_flags(override: int | None) -> int:
    """Effective archived-flag cap for a team, given its stored override."""
    return override if override is not None else settings.MAX_ARCHIVED_FEATURE_FLAGS_PER_TEAM


def _root_team_id_for(team_id: int) -> int:
    """Project root for a team id, or the id itself when it is already the root or unknown.

    Deliberately does not raise the way posthog.models.scoping.manager.resolve_effective_team_id
    does: an unknown team here should fall back to the global default rather than 500 a flag
    create. Private because that difference makes it wrong to reach for from outside this module.
    """
    return Team.objects.filter(id=team_id).values_list("parent_team_id", flat=True).first() or team_id


def _override_for_team(team_id: int, field: str) -> int | None:
    # Resolved against the project root because the flag counts the overrides bound are project-scoped:
    # RootTeamMixin.save stores every flag under the root team, and check_flag_limits_for_write
    # counts through FeatureFlag.objects, whose RootTeamManager rewrites team_id= to the root.
    # Callers also disagree on which id they pass (the viewset passes project_id, the facade
    # passes the request's own team), so reading the literal team would let a grant apply on one
    # path and not the other. The staff API's read side has the same requirement: displaying an
    # environment team's own row would show no override even when its project root has one.
    #
    # A missing config row and a row holding a null override both mean "no override", and
    # .first() returns None for both.
    return (
        TeamFeatureFlagsConfig.objects.filter(team_id=_root_team_id_for(team_id)).values_list(field, flat=True).first()
    )


def get_max_feature_flags_override_for_team(team_id: int) -> int | None:
    return _override_for_team(team_id, "max_feature_flags_override")


def get_max_archived_feature_flags_override_for_team(team_id: int) -> int | None:
    return _override_for_team(team_id, "max_archived_feature_flags_override")


def get_max_feature_flags_for_team(team_id: int) -> int:
    """Effective flag-count cap for a team: its root-resolved override, or the global default."""
    return resolve_max_feature_flags(get_max_feature_flags_override_for_team(team_id))


def get_max_archived_feature_flags_for_team(team_id: int) -> int:
    """Effective archived-flag cap for a team: its root-resolved override, or the global default."""
    return resolve_max_archived_feature_flags(get_max_archived_feature_flags_override_for_team(team_id))


class _FlagLimitSet(Enum):
    """A set of flags that has its own per-team ceiling."""

    # Neither deleted nor archived. The flag limit bounds this set.
    COUNTED = "counted"
    # Archived and not deleted. Archived flags leave the flag limit, so this ceiling bounds them instead.
    ARCHIVED = "archived"


def _flag_limit_set(*, deleted: bool, archived: bool) -> _FlagLimitSet | None:
    """The limited set a flag in this state belongs to, or None for a deleted flag."""
    if deleted:
        return None
    return _FlagLimitSet.ARCHIVED if archived else _FlagLimitSet.COUNTED


def flags_counted_toward_limit() -> QuerySet[FeatureFlag]:
    """Flags that count toward the per-team flag limit, across all teams.

    FeatureFlag.objects already leaves out soft-deleted flags. Filter or group by team_id to count one
    project: RootTeamQuerySet rewrites team_id= to the project root, where every flag is stored.
    """
    return FeatureFlag.objects.filter(archived=False)


def archived_flags() -> QuerySet[FeatureFlag]:
    """Archived flags that are not deleted, across all teams. The archived-flag limit bounds them."""
    return FeatureFlag.objects.filter(archived=True)


def check_flag_limits_for_write(team_id: int, *, current: FeatureFlag | None, deleted: bool, archived: bool) -> None:
    """Refuse a write that moves a flag into a limited set that is already full.

    `current` is the stored flag, or None on create. `deleted` and `archived` are the values the write leaves.
    A write that keeps the flag in the same set leaves every count unchanged, so it is not checked.
    """
    target = _flag_limit_set(deleted=deleted, archived=archived)
    if target is None:
        return
    if current is not None and _flag_limit_set(deleted=current.deleted, archived=current.archived) == target:
        return

    if target is _FlagLimitSet.COUNTED:
        limit = get_max_feature_flags_for_team(team_id)
        if flags_counted_toward_limit().filter(team_id=team_id).count() >= limit:
            raise serializers.ValidationError(
                f"Maximum of {limit:,} feature flags allowed per team. Archived flags don't count toward this "
                "limit. Archive or delete flags you no longer use, or contact support to increase the limit."
            )
    else:
        limit = get_max_archived_feature_flags_for_team(team_id)
        if archived_flags().filter(team_id=team_id).count() >= limit:
            raise serializers.ValidationError(
                f"Maximum of {limit:,} archived feature flags allowed per team. "
                "Delete archived flags you no longer need, or contact support to increase the limit."
            )
