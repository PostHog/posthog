"""Answers checks with the current access rules (`UserAccessControl`), so each decision matches today's."""

from collections import defaultdict
from collections.abc import Sequence
from typing import Any, cast
from uuid import UUID

from posthog.models import OrganizationMembership, Team, User
from posthog.organization_caching import get_cached_organization_membership
from posthog.scopes.catalog import API_SCOPE_OBJECTS, APIScopeObject
from posthog.user_permissions import UserPermissions, UserTeamPermissions

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import FallbackParent, ObjectAccessRef, PropertyAccessLevel
from products.access_control.backend.facade.user_access_control import (
    RESOURCE_FALLBACK_MAP,
    AccessControlLevelMember,
    AccessControlLevelResource,
    UserAccessControl,
)

from ..facade.contracts import CheckRequest, Context, Resource, Subject
from ..facade.enums import Action, ResourceType
from .session import PrincipalKey, Session, current

# MANAGE_ACCESS reads its level through the "can modify access levels" rule, which also lets
# the creator and project admins in.
RESOURCE_LEVELS: dict[Action, AccessControlLevelResource] = {
    Action.VIEW: "viewer",
    Action.QUERY: "viewer",
    Action.EDIT: "editor",
    Action.DELETE: "editor",
    Action.SHARE: "editor",
    Action.CREATE: "editor",
    Action.MANAGE_ACCESS: "manager",
}
PROPERTY_VALUE_ACTIONS = (Action.QUERY, Action.EDIT)

_Level = OrganizationMembership.Level
_ADMIN_ACTIONS = dict.fromkeys((Action.EDIT, Action.DELETE, Action.SHARE, Action.MANAGE_ACCESS), _Level.ADMIN)

# JOIN and the staff-only actions have no row, so asking for them raises instead of granting admins.
MEMBERSHIP_LEVELS: dict[ResourceType, dict[Action, OrganizationMembership.Level]] = {
    ResourceType.ORGANIZATION: {
        **_ADMIN_ACTIONS,
        Action.VIEW: _Level.MEMBER,
        Action.CREATE: _Level.ADMIN,
        Action.DELETE: _Level.OWNER,
        Action.MANAGE_OWNERS: _Level.OWNER,
    },
    ResourceType.PROJECT: {**_ADMIN_ACTIONS, Action.VIEW: _Level.MEMBER, Action.CREATE: _Level.ADMIN},
    ResourceType.ROLE: {**_ADMIN_ACTIONS, Action.VIEW: _Level.MEMBER},
}

# A project or organization check without an id asks about the type. The current rules answer it
# from the type's default level, read with these levels.
MEMBERSHIP_TYPE_LEVELS: dict[Action, AccessControlLevelMember] = {Action.VIEW: "member", Action.EDIT: "admin"}
MEMBERSHIP_TYPES = frozenset({ResourceType.ORGANIZATION, ResourceType.PROJECT})


def check(requests: Sequence[CheckRequest], context: Context | None) -> list[bool]:
    if context is not None and context != Context():
        raise NotImplementedError("The current access rules read no request context.")
    session = current() or Session()
    _load_subjects_by_project(session, requests)
    _load_projects(session, requests)
    property_levels: dict[tuple[int, Subject | None], dict[str, PropertyAccessLevel] | None] = {}
    results: list[bool] = []
    for request in requests:
        resource = request.resource
        if resource.type == ResourceType.PROPERTY_VALUES:
            if request.action not in PROPERTY_VALUE_ACTIONS:
                raise ValueError(f"{request.action} does not apply to property values.")
            if resource.id is None or resource.project_id is None:
                raise ValueError("A property value check needs a project ID and a property definition ID.")
            key = (resource.project_id, request.subject)
            if key not in property_levels:
                property_levels[key] = property_access_levels(session, resource.project_id, request.subject)
            levels = property_levels[key]
            results.append(
                levels is not None
                and property_level_allows(levels.get(resource.id, PropertyAccessLevel.READ_WRITE), request.action)
            )
        else:
            results.append(_check(session, request))
    return results


def reuse(access: UserAccessControl, permissions: UserPermissions | None = None) -> None:
    """Let the checks in the current session read rules and memberships that a view already loaded."""
    session = current()
    if session is None or session.fresh or not isinstance(access.user, User) or not session.can_cache():
        return
    key = _principal_key(access.user)
    session.users.setdefault(access.user.pk, access.user)
    if access.team is not None:
        session.access.setdefault(key, access)
    elif (membership := access.organization_membership) is not None:
        session.organization_access.setdefault((key, str(membership.organization_id)), access)
    if permissions is not None and permissions.user.pk == access.user.pk:
        session.permissions.setdefault(access.user.pk, permissions)


def permissions(resource: Resource, subject: Subject | None, context: Context | None) -> frozenset[Action]:
    actions = (
        PROPERTY_VALUE_ACTIONS
        if resource.type == ResourceType.PROPERTY_VALUES
        else tuple(MEMBERSHIP_LEVELS.get(resource.type, RESOURCE_LEVELS))
    )
    results = check([CheckRequest(resource=resource, action=action, subject=subject) for action in actions], context)
    return frozenset(action for action, allowed in zip(actions, results, strict=True) if allowed)


def property_access_levels(
    session: Session, project_id: int, subject: Subject | None
) -> dict[str, PropertyAccessLevel] | None:
    principal = _principal(session, subject)
    if principal is None:
        return None
    access = _access(session, principal, project_id)
    if access is None or access.team is None:
        return None
    membership = access.organization_membership
    if isinstance(principal, User) and (
        membership is None or not _check_project(session, principal, project_id, Action.VIEW, _Level.MEMBER)
    ):
        return None
    return access_control_api.get_property_access_levels(team=access.team, membership=membership)


def property_level_allows(level: PropertyAccessLevel, action: Action) -> bool:
    return level == PropertyAccessLevel.READ_WRITE if action == Action.EDIT else level.grants_access()


def _check(session: Session, request: CheckRequest) -> bool:
    resource, action = request.resource, request.action
    if resource.type in MEMBERSHIP_TYPES and resource.id is None:
        return _check_membership_type(session, request)
    if resource.type in MEMBERSHIP_LEVELS:
        return _check_membership(session, request)
    level = RESOURCE_LEVELS.get(action)
    if level is None:
        raise ValueError(f"{action} does not apply to {resource.type} resources.")
    # Access rules are scoped to a team, so project_id carries the team id.
    if resource.project_id is None:
        raise ValueError(f"A {resource.type} check needs project_id.")
    scope = _scope(resource.type)
    parent_type = RESOURCE_FALLBACK_MAP.get(scope)
    if resource.id is not None and parent_type and resource.parent is None:
        raise ValueError(
            f"A {resource.type} check needs `parent`, or it skips the parent's rules. "
            f"Use Parent(type=ResourceType.{parent_type.upper()}, id=None) when the object has no parent."
        )
    if resource.parent is not None and resource.parent.type.value != parent_type:
        raise ValueError(f"A {resource.type} falls back to {parent_type}, not {resource.parent.type}.")

    principal = _principal(session, request.subject)
    if principal is None:
        return False
    access = _access(session, principal, resource.project_id)
    if access is None:
        return False

    if resource.id is None:
        if action == Action.MANAGE_ACCESS:
            return access.check_can_modify_access_levels_for_object(cast(Team, access.team))
        return access.check_access_level_for_resource(scope, required_level=level)

    ref = ObjectAccessRef(
        resource=scope,
        id=resource.id,
        team_id=resource.project_id,
        created_by_id=resource.created_by_id,
        fallback_parent=(
            FallbackParent(resource=_scope(resource.parent.type), id=resource.parent.id)
            if resource.parent is not None
            else None
        ),
    )
    if action == Action.MANAGE_ACCESS:
        return access.check_can_modify_access_levels_for_ref(ref)
    return access.check_access_level_for_ref(ref, required_level=level)


def _check_membership(session: Session, request: CheckRequest) -> bool:
    resource, action = request.resource, request.action
    level = MEMBERSHIP_LEVELS[resource.type].get(action)
    if level is None:
        raise ValueError(f"{action} does not apply to {resource.type} resources.")
    if resource.id is None:
        raise ValueError(f"A {resource.type} check needs `id`.")
    if resource.type == ResourceType.ROLE and resource.organization_id is None:
        raise ValueError("A role check needs `organization_id`.")

    principal = _principal(session, request.subject)
    # Only a user holds a membership. The other principals have no organization or project level.
    if not isinstance(principal, User):
        return False

    if resource.type == ResourceType.PROJECT:
        return _check_project(session, principal, int(resource.id), action, level)
    if resource.type == ResourceType.ROLE:
        organization_id = cast(UUID, resource.organization_id)
        if not access_control_api.role_belongs_to_organization(
            role_id=UUID(resource.id), organization_id=organization_id
        ):
            return False
    else:
        organization_id = UUID(resource.id)
    membership = _organization_membership(session, organization_id, principal)
    return membership is not None and membership.effective_level >= level


def _organization_membership(session: Session, organization_id: UUID, user: User) -> OrganizationMembership | None:
    if session.fresh:
        return (
            OrganizationMembership.objects.filter(organization_id=organization_id, user_id=user.pk)
            .select_related("organization")
            .first()
        )
    return get_cached_organization_membership(organization_id, user)


def _check_membership_type(session: Session, request: CheckRequest) -> bool:
    resource = request.resource
    level = MEMBERSHIP_TYPE_LEVELS.get(request.action)
    if level is None:
        raise ValueError(f"{request.action} does not apply to every {resource.type}.")
    if resource.project_id is None:
        raise ValueError(f"A {resource.type} check needs `id`, or `project_id` for a check on the type.")
    principal = _principal(session, request.subject)
    # The rules give every principal the type's default level, so only a project member gets it.
    if not isinstance(principal, User) or not _check_project(
        session, principal, resource.project_id, Action.VIEW, _Level.MEMBER
    ):
        return False
    access = _access(session, principal, resource.project_id)
    return access is not None and access.check_access_level_for_resource(_scope(resource.type), required_level=level)


def _check_project(
    session: Session, user: User, project_id: int, action: Action, level: OrganizationMembership.Level
) -> bool:
    access = _access(session, user, project_id)
    if access is None:
        return False
    team = cast(Team, access.team)
    if action == Action.MANAGE_ACCESS:
        return access.check_can_modify_access_levels_for_object(team)
    if session.fresh:
        membership = access.organization_membership
        if membership is None:
            return False
        fresh_level = UserTeamPermissions.resolve_membership_level(
            organization=membership.organization, organization_membership=membership, team=team, user=user
        )
        return fresh_level is not None and fresh_level >= level
    key = (user.pk, project_id)
    user_level = (
        session.project_levels[key]
        if key in session.project_levels
        else _user_permissions(session, user, access).team(team).effective_membership_level
    )
    return user_level is not None and user_level >= level


def _user_permissions(session: Session, user: User, access: UserAccessControl | None = None) -> UserPermissions:
    if user.pk in session.permissions:
        return session.permissions[user.pk]
    permissions = UserPermissions(user, organization_membership=access.organization_membership if access else None)
    if session.can_cache():
        session.permissions[user.pk] = permissions
    return permissions


def _scope(resource_type: ResourceType) -> APIScopeObject:
    if resource_type.value not in API_SCOPE_OBJECTS:
        raise ValueError(f"The current access rules have no scope for {resource_type}.")
    return cast(APIScopeObject, resource_type.value)


def _principal(session: Session, subject: Subject | None) -> Any:
    """The user that the current access rules evaluate, or None to deny.

    Without a subject this is the request's user as authentication left it, which can also be a
    share link or a service principal. The rules evaluate it the same way a view does today.
    """
    request_user = session.principal() if session.principal is not None else None
    if subject is None:
        if session.principal is None:
            raise ValueError("Pass a subject. No request is active, so there is no current user.")
        return request_user if getattr(request_user, "is_authenticated", False) else None
    if subject.user_id is None:
        raise NotImplementedError("Only user subjects are supported yet.")
    if isinstance(request_user, User) and request_user.pk == subject.user_id:
        return request_user
    if subject.user_id in session.users:
        return session.users[subject.user_id]
    user = User.objects.filter(pk=subject.user_id).first()
    if session.can_cache():
        session.users[subject.user_id] = user
    return user


def _principal_key(principal: Any) -> PrincipalKey:
    if isinstance(principal, User):
        return ("user", principal.pk)
    return ("object", id(principal))


def _project_id(resource: Resource) -> int | None:
    """The team whose rules a check on `resource` reads, or None when it reads none."""
    if resource.type in MEMBERSHIP_TYPES and resource.id is None:
        return resource.project_id
    if resource.type == ResourceType.PROJECT:
        return int(resource.id) if resource.id is not None and resource.id.isdigit() else None
    if resource.type in MEMBERSHIP_LEVELS:
        return None
    return resource.project_id


def _load_subjects_by_project(session: Session, requests: Sequence[CheckRequest]) -> None:
    if len(requests) < 2 or session.fresh or not session.can_cache():
        return
    user_ids_by_project: dict[int, set[int]] = defaultdict(set)
    for request in requests:
        project_id = _project_id(request.resource)
        user_id = request.subject.user_id if request.subject is not None else None
        if project_id is not None and user_id is not None:
            user_ids_by_project[project_id].add(user_id)

    for team in Team.objects.filter(pk__in=[pk for pk, user_ids in user_ids_by_project.items() if len(user_ids) > 1]):
        access_by_user = UserAccessControl.for_user_ids(user_ids=user_ids_by_project[team.pk], team=team)
        for user_id, access in access_by_user.items():
            member = access.organization_membership
            if member is None:
                continue
            session.users.setdefault(user_id, access.user)
            session.access.setdefault(_principal_key(access.user), access)
            session.project_levels[(user_id, team.pk)] = UserTeamPermissions.resolve_membership_level(
                organization=member.organization,
                organization_membership=member,
                team=team,
                user=access.user,
                preloaded_rows=[row for row in access._cached_access_controls if row.resource == "project"],
                subject_role_ids=[str(role_id) for role_id in access._user_role_ids],
            )


def _load_projects(session: Session, requests: Sequence[CheckRequest]) -> None:
    """Load every project of a batch with one query, instead of one query for each project."""
    if len(requests) < 2 or session.fresh or not session.can_cache():
        return
    project_ids: dict[PrincipalKey, tuple[Any, set[int]]] = {}
    for request in requests:
        project_id = _project_id(request.resource)
        if project_id is None:
            continue
        principal = _principal(session, request.subject)
        if principal is not None:
            project_ids.setdefault(_principal_key(principal), (principal, set()))[1].add(project_id)

    for key, (principal, ids) in project_ids.items():
        if len(ids) < 2:
            continue
        access = session.access.get(key)
        if access is None:
            first = Team.objects.filter(pk__in=ids).first()
            if first is None:
                continue
            access = session.access[key] = UserAccessControl(user=cast(User, principal), team=first)
        access.for_team_ids(ids)


def _access(session: Session, principal: Any, team_id: int) -> UserAccessControl | None:
    key = _principal_key(principal)
    cached = session.access.get(key)
    if cached is not None and (not session.fresh or (cached.team is not None and cached.team.pk == team_id)):
        # v1 keeps one instance per team, sharing the user's membership and roles across them.
        return cached.for_team_ids([team_id]).get(team_id)
    team = Team.objects.filter(pk=team_id).first()
    if team is None:
        return None
    access = UserAccessControl(user=cast(User, principal), team=team)
    if session.fresh and isinstance(principal, User):
        access.__dict__["_organization_membership"] = _organization_membership(session, team.organization_id, principal)
    if session.can_cache():
        session.access[key] = access
    return access
