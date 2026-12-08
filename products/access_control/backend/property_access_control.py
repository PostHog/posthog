from __future__ import annotations

import contextlib
from collections import defaultdict
from collections.abc import Iterator
from contextvars import ContextVar
from typing import TYPE_CHECKING
from uuid import UUID

from django.core.signals import request_finished, request_started
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_delete, post_save
from django.dispatch import Signal, receiver

from celery.signals import task_postrun, task_prerun

from posthog.hogql.property_access_types import RestrictedProperty

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership
from posthog.models.team import Team
from posthog.plugins.plugin_server_api import reload_hidden_properties_on_workers
from posthog.shared_link_user import SharedLinkUser
from posthog.synthetic_user import SyntheticUser

from products.access_control.backend.facade.contracts import PropertyAccessLevel, UserNotOrganizationMemberError
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.models.role import RoleMembership

# Scoped memoization for `get_restricted_properties_for_team`. A single request, Celery task,
# or other unit of work can construct many query runners (e.g. a dashboard with N insights),
# each of which would otherwise issue an identical PropertyAccessControl lookup. We cache the
# computed set keyed by (team_id, user_id) for the lifetime of an explicitly-opened scope and
# discard the cache when the scope closes.
#
# The ContextVar defaults to ``None`` which means "no scope active — do not cache". This is
# critical: a thread-lifetime cache on a Celery worker could serve restricted data to a user
# whose access was revoked between tasks. Scopes are opened explicitly at HTTP request
# boundaries (`request_started` / `request_finished`) and Celery task boundaries
# (`task_prerun` / `task_postrun`); callers running outside those boundaries (management
# commands, ad-hoc scripts, code paths we haven't instrumented) simply pay the query cost
# rather than risk stale authorization data.
_restriction_cache_var: ContextVar[dict[tuple[int, int | None], set[RestrictedProperty]] | None] = ContextVar(
    "property_access_restriction_cache", default=None
)


@contextlib.contextmanager
def restriction_cache_scope() -> Iterator[None]:
    """Open a memoization scope for ``get_restricted_properties_for_team``.

    Use this to bracket any non-HTTP, non-Celery code path that calls
    ``get_restricted_properties_for_team`` more than once for the same user
    (e.g. management commands or tests that want the per-request behavior
    without going through the signal plumbing).
    """
    token = _restriction_cache_var.set({})
    try:
        yield
    finally:
        _restriction_cache_var.reset(token)


@receiver(request_started)
@receiver(task_prerun)
def _open_restriction_cache_scope(**_kwargs: object) -> None:
    _restriction_cache_var.set({})


@receiver(request_finished)
@receiver(task_postrun)
def _close_restriction_cache_scope(**_kwargs: object) -> None:
    _restriction_cache_var.set(None)


@receiver(post_save, sender=PropertyAccessControl)
@receiver(post_delete, sender=PropertyAccessControl)
@receiver(post_save, sender=OrganizationMembership)
@receiver(post_delete, sender=OrganizationMembership)
@receiver(post_save, sender=RoleMembership)
@receiver(post_delete, sender=RoleMembership)
def _invalidate_restriction_cache_on_change(**_kwargs: object) -> None:
    # The cached restrictions depend on PropertyAccessControl rules plus the user's organization
    # membership and role memberships. Any change to those rows invalidates the cache for the
    # current scope so subsequent calls within the same request/task see fresh data.
    cache = _restriction_cache_var.get()
    if cache is not None:
        cache.clear()


# Sent with `team_id` inside the transaction of a rule save that hides a property no rule hid before. See
# `on_hidden_properties_changed`.
hidden_properties_changed = Signal()


def _hides_a_new_property(rule: PropertyAccessControl) -> bool:
    """Whether saving `rule` adds a property to `get_hidden_properties_for_team`.

    Deleting a rule, or saving one that grants access, can only take properties out of it.
    """
    if rule.property_definition_id is None or PropertyAccessLevel(rule.access_level).grants_access():
        return False
    granting_levels = [level.value for level in PropertyAccessLevel if level.grants_access()]
    return (
        not PropertyAccessControl.objects.filter(
            team_id=rule.team_id, property_definition_id=rule.property_definition_id
        )
        .exclude(pk=rule.pk)
        .exclude(access_level__in=granting_levels)
        .exists()
    )


@receiver(post_save, sender=PropertyAccessControl)
@receiver(post_delete, sender=PropertyAccessControl)
def _reload_hidden_properties_on_workers(instance: PropertyAccessControl, signal: Signal, **_kwargs: object) -> None:
    # Destinations strip the hidden properties in the CDP workers, which otherwise see a new rule only
    # when their cache expires.
    team_id = instance.team_id
    if signal is post_save and _hides_a_new_property(instance):
        hidden_properties_changed.send(sender=PropertyAccessControl, team_id=team_id)
    transaction.on_commit(lambda: reload_hidden_properties_on_workers(team_id), robust=True)


if TYPE_CHECKING:
    from posthog.models import User

    from products.event_definitions.backend.models.property_definition import PropertyDefinition


# Re-exported for legacy callers; canonical definition lives in facade.contracts.
__all__ = [
    "PropertyAccessLevel",
    "get_default_access_level",
    "get_hidden_properties_for_team",
    "get_non_writable_property_names",
    "get_property_access_level",
    "get_restricted_properties_for_team",
    "get_restricted_properties_with_group_type_index_for_team",
    "get_restricted_property_names",
    "is_property_access_control_enabled",
    "strip_restricted_properties",
]


def get_default_access_level() -> PropertyAccessLevel:
    """
    :returns: The default access level for a property
    """
    return PropertyAccessLevel.READ_WRITE


def get_property_access_levels(
    *, team: Team, membership: OrganizationMembership | None
) -> dict[str, PropertyAccessLevel]:
    """Resolve all ruled property definitions in one pass, keyed by definition ID."""
    if not is_property_access_control_enabled(team=team) or (
        membership is not None and membership.effective_level >= OrganizationMembership.Level.ADMIN
    ):
        return {}

    rules_by_property: defaultdict[UUID, list[PropertyAccessControl]] = defaultdict(list)
    for rule in PropertyAccessControl.objects.filter(team=team, property_definition__isnull=False):
        if rule.property_definition_id is not None:
            rules_by_property[rule.property_definition_id].append(rule)
    if not rules_by_property:
        return {}

    role_ids = _get_user_role_ids(membership, team.organization)
    return {
        str(property_id): _resolve_access_level(rules, membership=membership, user_role_ids=role_ids)
        for property_id, rules in rules_by_property.items()
    }


def is_property_access_control_enabled(*, team: Team | None = None, team_id: int | None = None) -> bool:
    if team is None and team_id is not None:
        team = Team.objects.select_related("organization").filter(id=team_id).first()

    if team is None:
        return False

    organization = team.organization
    if organization is None:
        return False  # type: ignore

    return organization.is_feature_available(AvailableFeature.PROPERTY_ACCESS_CONTROL)


def get_property_access_level(
    *,
    property: PropertyDefinition,
    user: User | None,
) -> PropertyAccessLevel:
    """
    Determines the effective access level for a property. If a user is provided, then the user's membership and role are
    used in the calculation for the access level.

    The hierarchy is:
    1. user-specific rules (access control rule has non-null membership foreign key)
    2. role-specific rules (access control rule has non-null role foreign key)
    3. the default rule for the property definition (access control rule has null membership and role foreign keys)

    :param property: The property which we are checking access for.
    :param user: (optional) The user who is attempting to access the property. When not provided the property's default access level is
    returned.

    :returns: The `PropertyAccessLevel` for the property.
    """
    if not is_property_access_control_enabled(team=property.team):
        return get_default_access_level()

    rules = list(
        PropertyAccessControl.objects.filter(property_definition=property).select_related("organization_member", "role")
    )

    if not rules:
        return get_default_access_level()

    membership = None
    user_role_ids: set[UUID] = set()
    if user is not None:
        membership = (
            OrganizationMembership.objects.filter(
                user=user,
                organization_id=property.team.organization_id,
            )
            .only("id", "level", "user_id")
            .first()
        )

        if membership is None:
            raise UserNotOrganizationMemberError("user does not have organization membership")

        user_role_ids = _get_user_role_ids(membership, property.team.organization)

    return _resolve_access_level(rules, membership=membership, user_role_ids=user_role_ids)


def strip_restricted_properties(
    properties: dict,
    restricted_names: set[str],
) -> dict:
    """
    Returns a copy of the properties dict with restricted keys removed.
    """
    if not restricted_names:
        return properties
    return {k: v for k, v in properties.items() if k not in restricted_names}


def get_restricted_property_names(
    *,
    team_id: int,
    user: User | None,
    property_type: int,
) -> set[str]:
    """
    Convenience wrapper over get_restricted_properties_for_team that returns just the property names
    restricted for a specific PropertyDefinition.Type (EVENT or PERSON).

    :param team_id: The team whose restrictions to check.
    :param user: The user making the request.
    :param property_type: PropertyDefinition.Type value (e.g., PropertyDefinition.Type.EVENT).
    :returns: Set of restricted property name strings.
    """
    restricted = get_restricted_properties_for_team(team_id=team_id, user=user)
    return {name for name, ptype in restricted if ptype == property_type}


def get_non_writable_property_names(
    *,
    team_id: int,
    user: User | None,
    property_type: int,
    group_type_index: int | None = None,
) -> set[str]:
    """
    Returns property names where the user does not have write access (i.e., the effective
    access level is READ or NONE).

    :param team_id: The team whose restrictions to check.
    :param user: The user making the request.
    :param property_type: PropertyDefinition.Type value (e.g., PropertyDefinition.Type.PERSON).
    :param group_type_index: For group properties, limits the rules to this group type (definitions
        without a group type index apply to every group type).
    :returns: Set of property name strings that the user cannot write to.
    """
    from posthog.models import OrganizationMembership

    from products.access_control.backend.models.property_access_control import PropertyAccessControl

    # Short-circuit: no PROPERTY_ACCESS_CONTROL means no property access control rules exist
    if not is_property_access_control_enabled(team_id=team_id):
        return set()

    rules = (
        PropertyAccessControl.objects.filter(team_id=team_id)
        .select_related("property_definition", "organization_member", "role")
        .exclude(property_definition__isnull=True)
        .filter(property_definition__type=property_type)
    )
    if group_type_index is not None:
        rules = rules.filter(
            Q(property_definition__group_type_index=group_type_index)
            | Q(property_definition__group_type_index__isnull=True)
        )

    rules_by_property: dict[UUID, list[PropertyAccessControl]] = {}
    for rule in rules:
        prop_def_id = rule.property_definition_id

        if prop_def_id is None:
            continue

        if prop_def_id not in rules_by_property:
            rules_by_property[prop_def_id] = []
        rules_by_property[prop_def_id].append(rule)

    if len(rules_by_property) == 0:
        return set()

    membership = None
    user_role_ids: set[UUID] = set()
    if user is not None:
        organization = Organization.objects.get(team__id=team_id)
        membership = (
            OrganizationMembership.objects.filter(user=user, organization_id=organization.id)
            .only("id", "level", "user_id")
            .first()
        )
        user_role_ids = _get_user_role_ids(membership, organization)

    non_writable: set[str] = set()
    for _prop_def_id, prop_rules in rules_by_property.items():
        prop_def = prop_rules[0].property_definition
        if prop_def is None:
            continue

        level = _resolve_access_level(prop_rules, membership=membership, user_role_ids=user_role_ids)
        if level != PropertyAccessLevel.READ_WRITE:
            non_writable.add(prop_def.name)

    return non_writable


def get_restricted_properties_with_group_type_index_for_team(
    *,
    user: User | SyntheticUser | SharedLinkUser | None,
    team: Team | None = None,
    team_id: int | None = None,
) -> set[RestrictedProperty]:
    """
    Returns the set of (property_name, property_type, group_type_index) tuples that are restricted for the given user.
    This is designed to be called once per query to batch-load all restrictions rather than checking one property
    at a time.

    The result is memoized per scope (HTTP request, Celery task, or an explicit
    ``restriction_cache_scope()`` block), keyed by ``(team_id, user_id)``, so that rendering a dashboard
    with many insights doesn't trigger one ``PropertyAccessControl`` lookup per insight. Outside of an
    active scope (e.g. ad-hoc scripts) the lookup runs uncached so we never serve stale authorization data.

    :param user: (optional) The user making the query. When not provided, only the default (property-level) rules apply.
    :param team: The team whose property restrictions we are checking. Preferred over ``team_id`` when the
        instance is already loaded, as it lets the feature-availability check skip its per-call Team lookup.
    :param team_id: The team's id, for callers that don't have the instance loaded. Pass exactly one of
        ``team`` and ``team_id``.

    :returns: Restricted property metadata. ``group_type_index`` is only set for group properties.
    """
    # Shared-link user and synthetic user have no membership to resolve restrictions against;
    # treat them as userless so only the default rules apply.
    if isinstance(user, SyntheticUser | SharedLinkUser):
        user = None

    if team is not None:
        if team_id is not None:
            raise ValueError("pass either team or team_id, not both")
        team_id = team.pk
    elif team_id is None:
        raise ValueError("one of team or team_id is required")

    cache = _restriction_cache_var.get()
    cache_key = (team_id, user.pk if user is not None else None)
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    # Short-circuit: no PROPERTY_ACCESS_CONTROL means no property access control rules exist
    if not is_property_access_control_enabled(team=team, team_id=team_id):
        empty_no_feature: set[RestrictedProperty] = set()
        if cache is not None:
            cache[cache_key] = empty_no_feature
        return empty_no_feature

    rules = (
        PropertyAccessControl.objects.filter(team_id=team_id)
        .select_related("property_definition", "organization_member", "role")
        .exclude(property_definition__isnull=True)
    )

    if not rules.exists():
        empty: set[RestrictedProperty] = set()
        if cache is not None:
            cache[cache_key] = empty
        return empty

    # group rules by property definition
    rules_by_property: dict[UUID, list[PropertyAccessControl]] = {}
    for rule in rules:
        if rule.property_definition_id is None:
            continue

        prop_def_id = rule.property_definition_id
        if prop_def_id not in rules_by_property:
            rules_by_property[prop_def_id] = []
        rules_by_property[prop_def_id].append(rule)

    # resolve the user's membership and roles once
    membership = None
    user_role_ids: set[UUID] = set()
    if user is not None:
        organization = team.organization if team is not None else Organization.objects.get(team__id=team_id)
        membership_qs = OrganizationMembership.objects.filter(
            user=user,
            organization_id=organization.id,
        ).only("id", "level", "user_id")
        membership = membership_qs.first()

        if membership is None:
            raise UserNotOrganizationMemberError("user does not have organization membership")

        user_role_ids = _get_user_role_ids(membership, organization)

    restricted: set[RestrictedProperty] = set()

    for _prop_def_id, prop_rules in rules_by_property.items():
        prop_def = prop_rules[0].property_definition
        level = _resolve_access_level(
            prop_rules,
            membership=membership,
            user_role_ids=user_role_ids,
        )
        if prop_def is not None and not level.grants_access():
            restricted.add(
                RestrictedProperty(
                    name=prop_def.name,
                    property_type=prop_def.type,
                    group_type_index=prop_def.group_type_index,
                )
            )

    if cache is not None:
        cache[cache_key] = restricted
    return restricted


def get_restricted_properties_for_team(
    *,
    user: User | SyntheticUser | SharedLinkUser | None,
    team: Team | None = None,
    team_id: int | None = None,
) -> set[tuple[str, int]]:
    """Return restricted property names and types for callers that do not need group index scope."""
    restrictions = get_restricted_properties_with_group_type_index_for_team(user=user, team=team, team_id=team_id)
    return {(restriction.name, restriction.property_type) for restriction in restrictions}


def get_hidden_properties_for_team(*, team_id: int) -> set[RestrictedProperty]:
    """Properties that at least one rule in the project hides from someone, whoever that is.

    The CDP workers in `nodejs/` read the same rules with their own query, so a change here must change
    `HiddenPropertiesManagerService` too.
    """
    if not is_property_access_control_enabled(team_id=team_id):
        return set()

    granting_levels = [level.value for level in PropertyAccessLevel if level.grants_access()]
    rows = (
        PropertyAccessControl.objects.filter(team_id=team_id, property_definition__isnull=False)
        .exclude(access_level__in=granting_levels)
        .values_list("property_definition__name", "property_definition__type", "property_definition__group_type_index")
        .distinct()
    )
    return {
        RestrictedProperty(name=name, property_type=property_type, group_type_index=group_type_index)
        for name, property_type, group_type_index in rows
    }


def has_restricted_properties_in_organization(*, user: User | None, organization_id: UUID) -> bool:
    organization = Organization.objects.get(id=organization_id)
    if not organization.is_feature_available(AvailableFeature.PROPERTY_ACCESS_CONTROL):
        return False

    membership = None
    if user is not None:
        membership = (
            OrganizationMembership.objects.filter(user=user, organization_id=organization_id)
            .only("id", "level", "user_id")
            .first()
        )
        if membership is None:
            raise UserNotOrganizationMemberError("user does not have organization membership")
        if membership.level >= OrganizationMembership.Level.ADMIN:
            return False

    user_role_ids = _get_user_role_ids(membership, organization)
    rules_by_property: dict[tuple[int, UUID], list[PropertyAccessControl]] = {}
    rules = (
        PropertyAccessControl.objects.filter(team__organization_id=organization_id)
        .exclude(property_definition_id__isnull=True)
        .only("team_id", "property_definition_id", "organization_member_id", "role_id", "access_level")
    )
    for rule in rules:
        assert rule.property_definition_id is not None
        rules_by_property.setdefault((rule.team_id, rule.property_definition_id), []).append(rule)

    return any(
        not _resolve_access_level(prop_rules, membership=membership, user_role_ids=user_role_ids).grants_access()
        for prop_rules in rules_by_property.values()
    )


def _get_user_role_ids(membership: OrganizationMembership | None, organization: Organization) -> set[UUID]:
    """Roles the member holds for property rule resolution.

    Returns no roles without the role-based access feature, so role rules do not apply. Object
    rules skip role rules the same way.
    """
    if membership is None or not organization.is_feature_available(AvailableFeature.ROLE_BASED_ACCESS):
        return set()
    # Looked up by user, not by organization member: valid_for_authorization() accepts memberships
    # without an organization member, and the access control facade loads roles the same way.
    return set(
        RoleMembership.objects.filter(user_id=membership.user_id, role__organization_id=organization.id)
        .valid_for_authorization()
        .values_list("role_id", flat=True)
    )


_ACCESS_LEVELS_MOST_PERMISSIVE_FIRST = (
    PropertyAccessLevel.READ_WRITE,
    PropertyAccessLevel.READ,
    PropertyAccessLevel.NONE,
)


def _resolve_access_level(
    rules: list[PropertyAccessControl],
    *,
    membership: OrganizationMembership | None,
    user_role_ids: set[UUID],
) -> PropertyAccessLevel:
    """
    Resolves the effective access level from a set of rules for a single property definition,
    following the hierarchy: user-specific > role-specific > default.

    Org admins bypass member- and role-specific overrides and always get the default access level
    for the property, mirroring the admin bypass in `UserAccessControl.access_level_for_object`.
    """
    # Org admins bypass all access control rules and get full access
    if membership is not None and membership.effective_level >= OrganizationMembership.Level.ADMIN:
        return get_default_access_level()

    # 1. user-specific rule
    if membership is not None:
        for rule in rules:
            if rule.organization_member_id == membership.pk:
                return PropertyAccessLevel(rule.access_level)

    # 2. role-specific rules (most permissive wins)
    role_levels = {
        PropertyAccessLevel(r.access_level) for r in rules if r.role_id is not None and r.role_id in user_role_ids
    }
    if role_levels:
        return next(level for level in _ACCESS_LEVELS_MOST_PERMISSIVE_FIRST if level in role_levels)

    # 3. default rule (null membership and null role)
    for rule in rules:
        if rule.organization_member_id is None and rule.role_id is None:
            return PropertyAccessLevel(rule.access_level)

    return get_default_access_level()
