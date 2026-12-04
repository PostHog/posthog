"""Answers lists with the current access rules (`UserAccessControl`), so each list matches today's list filter."""

from typing import Any, cast

from posthog.models import Organization, User
from posthog.scopes.catalog import APIScopeObject, translate_renamed_scopes
from posthog.scopes.checks import scopes_covered_by_legacy_fallback, scopes_not_covered
from posthog.scopes.exposure import INTERNAL_API_SCOPE_OBJECTS
from posthog.synthetic_user import SyntheticUser

from products.access_control.backend.facade.user_access_control import RESOURCE_FALLBACK_MAP, UserAccessControl

from ..facade.contracts import Context, ObjectIds, ParentCheck, Resource, Subject
from ..facade.enums import Action, ResourceType
from .legacy import (
    MEMBERSHIP_LEVELS,
    _access,
    _check_project,
    _Level,
    _principal,
    _principal_key,
    _scope,
    _user_permissions,
)
from .session import Session, current

READ_ACTIONS = frozenset({Action.VIEW, Action.QUERY})

_NOTHING = ObjectIds(ids=frozenset(), complete=True)
_EVERYTHING = ObjectIds(ids=frozenset(), complete=True, excluded=True)


def list_objects(
    resource: Resource,
    action: Action,
    subject: Subject | None,
    context: Context | None,
    limit: int | None,
    creator_exempt: bool,
) -> ObjectIds:
    if context is not None and context != Context():
        raise NotImplementedError("The current access rules read no request context.")
    if limit is not None and limit < 1:
        raise ValueError("`limit` must be positive.")
    if action not in READ_ACTIONS:
        raise NotImplementedError("The current access rules list objects only for VIEW and QUERY.")
    session = current() or Session()
    if resource.type == ResourceType.PROJECT:
        result = _list_projects(session, resource, action, subject)
    else:
        result = _list_project_objects(session, resource, action, subject, creator_exempt)
    if limit is not None and len(result.ids) > limit:
        return ObjectIds(ids=frozenset(), complete=False)
    return result


def principal_user_id(subject: Subject | None) -> int | None:
    principal = _principal(current() or Session(), subject)
    return principal.pk if isinstance(principal, User) else None


def _list_project_objects(
    session: Session, resource: Resource, action: Action, subject: Subject | None, creator_exempt: bool
) -> ObjectIds:
    principal = _principal(session, subject)
    if (key := _project_secret_key(principal)) is not None:
        _list_access(session, resource, None)  # Raises on a resource that no list takes, as for a user.
        return _list_for_project_secret_key(key, resource)
    access = _list_access(session, resource, principal)
    if access is None:
        return _NOTHING
    # Only a project member lists its objects, as `check` and a view's permission class require.
    if not isinstance(principal, User) or not _check_project(
        session, principal, cast(int, resource.project_id), Action.VIEW, _Level.MEMBER
    ):
        return _NOTHING
    # The query guard reads every object for an org admin. Lists apply the object rules to them,
    # unless the call site asks for every row with `include_all_if_admin`.
    access_filter = access.list_access_filter(_scope(resource.type), include_all_if_admin=action == Action.QUERY)
    if access_filter is None:
        return _EVERYTHING
    if access_filter.only_allowed:
        ids, excluded = access_filter.allowed_ids, False
    else:
        ids, excluded = access_filter.blocked_ids, True
    exempt = creator_exempt and (bool(ids) or not excluded)
    return ObjectIds(
        ids=ids,
        complete=True,
        excluded=excluded,
        creator_exempt=exempt,
        creator_user_id=principal.pk if exempt else None,
        parent_check=_parent_check(access, _scope(resource.type), access_filter.only_allowed),
    )


def _project_secret_key(principal: Any) -> Any | None:
    """The project secret API key that a service principal acts for, or None for any other principal."""
    return getattr(principal, "project_secret_api_key", None) if isinstance(principal, SyntheticUser) else None


def _list_for_project_secret_key(key: Any, resource: Resource) -> ObjectIds:
    """A project secret API key reads every row of its own project, for each type its scopes let it read.

    Its scopes give project-wide access and skip the object rules, as the views that accept the key apply them.
    """
    if key.team_id != resource.project_id:
        return _NOTHING
    held = translate_renamed_scopes(key.scopes or [])
    scope = _scope(resource.type)
    required = f"{scope}:read"
    if "*" in held and scope not in INTERNAL_API_SCOPE_OBJECTS:
        return _EVERYTHING
    if not scopes_not_covered(held, [required]) or scopes_covered_by_legacy_fallback(held, [required]):
        return _EVERYTHING
    return _NOTHING


def _parent_check(access: UserAccessControl, scope: APIScopeObject, only_allowed: bool) -> ParentCheck | None:
    """The rows whose parent's rules can hide them, as the warehouse table list hides them today.

    The list filter reads only each object's own rules. The table list then hides each table that its
    source denies, except for an org admin, and except when the user has no access to the type. Then the
    list keeps only the user's own and granted objects, and a rule on the parent cannot change that.
    """
    parent = RESOURCE_FALLBACK_MAP.get(scope)
    if parent is None or only_allowed or access.is_organization_admin:
        return None
    if not access.has_resource_access(parent):
        # Without access to the parent type, any parent can hide its rows, so every row with a parent needs a check.
        return ParentCheck(type=ResourceType(parent), parent_ids=None)
    # With access to both types, only a parent that a rule denies can hide a row.
    denied_parents = access.blocked_resource_ids_by_scope.get(parent, frozenset())
    return ParentCheck(type=ResourceType(parent), parent_ids=denied_parents) if denied_parents else None


def _list_projects(session: Session, resource: Resource, action: Action, subject: Subject | None) -> ObjectIds:
    if action != Action.VIEW:
        raise NotImplementedError("The current access rules list projects only for VIEW.")
    principal = _principal(session, subject)
    if resource.organization_id is None:
        # Without an organization, list the projects of every organization the user belongs to, in one lookup.
        if not isinstance(principal, User):
            return _NOTHING
        team_ids = _user_permissions(session, principal).team_ids_visible_for_user
        return ObjectIds(ids=frozenset(str(team_id) for team_id in team_ids), complete=True)
    access = _list_access(session, resource, principal)
    if access is None:
        return _NOTHING
    organization = Organization.objects.filter(pk=resource.organization_id).first()
    if organization is None:
        return _NOTHING
    # The rows of `visible_teams_for_user`, which resolves membership for the projects of every
    # organization the user is in. This resolves it only for the projects of this organization.
    permissions = _user_permissions(session, cast(User, principal))
    teams = access.filter_queryset_by_access_level(organization.teams.all(), include_all_if_admin=True)
    return ObjectIds(
        ids=frozenset(
            str(team.pk)
            for team in teams.only("pk", "organization_id", "project_id")
            if permissions.team(team).effective_membership_level is not None
        ),
        complete=True,
    )


def _list_access(session: Session, resource: Resource, principal: Any) -> UserAccessControl | None:
    """The rules a list of `resource` reads: its project's rules, or its organization's for a project list."""
    if resource.id is not None:
        raise ValueError("A list takes a resource type, so `resource` has no `id`.")
    if resource.type == ResourceType.PROJECT:
        if resource.organization_id is None:
            raise ValueError("A project list needs organization_id.")
        # Only a user holds a membership, so the other principals see no project.
        if not isinstance(principal, User):
            return None
        return _organization_access(session, principal, str(resource.organization_id))
    if resource.type in MEMBERSHIP_LEVELS:
        raise ValueError(f"The current access rules do not list {resource.type} resources.")
    if resource.project_id is None:
        raise ValueError(f"A {resource.type} list needs project_id.")
    if principal is None:
        return None
    return _access(session, principal, resource.project_id)


def _organization_access(session: Session, user: User, organization_id: str) -> UserAccessControl:
    key = _principal_key(user)
    if (organization_access := session.organization_access.get((key, organization_id))) is not None:
        return organization_access
    access = session.access.get(key)
    # A project list reads the organization's rules, which an instance for any of its teams already holds.
    if access is not None and access.team is not None and str(access.team.organization_id) == organization_id:
        return access
    return UserAccessControl(user=user, organization_id=organization_id)
