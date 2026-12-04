"""Answers lists with the current access rules (`UserAccessControl`), so each list matches today's list filter."""

from typing import Any, cast

from django.core.exceptions import ValidationError
from django.db.models import ForeignKey

from posthog.models import Organization, User
from posthog.scopes.catalog import translate_renamed_scopes
from posthog.scopes.checks import scopes_covered_by_legacy_fallback, scopes_not_covered
from posthog.scopes.exposure import INTERNAL_API_SCOPE_OBJECTS
from posthog.synthetic_user import SyntheticUser

from products.access_control.backend.facade.object_names import display_model
from products.access_control.backend.facade.user_access_control import (
    RESOURCE_FALLBACK_MAP,
    UserAccessControl,
    fallback_parent_field,
)

from ..facade.contracts import CheckRequest, Context, ObjectIds, Parent, Resource, Subject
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
    check,
    property_access_levels,
    property_level_allows,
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
    if resource.type == ResourceType.PROPERTY_VALUES:
        if action != Action.QUERY:
            raise ValueError(f"{action} does not apply to a list of property values.")
        result = _list_queryable_properties(session, resource, subject)
    elif resource.type == ResourceType.PROJECT:
        result = _list_projects(session, resource, action, subject)
    else:
        result = _list_project_objects(session, resource, action, subject, creator_exempt)
    if limit is not None and len(result.ids) > limit:
        return ObjectIds(ids=frozenset(), complete=False)
    return result


def principal_user_id(subject: Subject | None) -> int | None:
    principal = _principal(current() or Session(), subject)
    return principal.pk if isinstance(principal, User) else None


def _list_queryable_properties(session: Session, resource: Resource, subject: Subject | None) -> ObjectIds:
    if resource.id is not None or resource.project_id is None:
        raise ValueError("A property list takes a project and no object ID.")
    levels = property_access_levels(session, resource.project_id, subject)
    if levels is None:
        return _NOTHING
    denied = frozenset(id for id, level in levels.items() if not property_level_allows(level, Action.QUERY))
    return ObjectIds(ids=denied, complete=True, excluded=True)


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
    if excluded:
        # The parent's rules can hide only rows the list lets through, and never a creator's own row.
        ids = ids | _rows_the_parent_hides(access, resource, subject)
    return ObjectIds(
        ids=ids,
        complete=True,
        excluded=excluded,
        creator_exempt=exempt,
        creator_user_id=principal.pk if exempt else None,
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


def _rows_the_parent_hides(access: UserAccessControl, resource: Resource, subject: Subject | None) -> frozenset[str]:
    """The ids of the rows that their parent's rules hide, as the warehouse table list hides them today.

    The list filter reads only each object's own rules. The table list then hides each table that its
    source denies, except for an org admin. Each candidate row gets the same object check that a retrieve
    of the row runs, with its parent, so a creator keeps their own rows.
    """
    scope = _scope(resource.type)
    parent = RESOURCE_FALLBACK_MAP.get(scope)
    if parent is None or access.is_organization_admin:
        return frozenset()
    found = display_model(scope)
    parent_field = fallback_parent_field(found.model, parent) if found is not None else None
    if found is None or parent_field is None:
        raise NotImplementedError(f"The SDK cannot find the parent of a {resource.type} row.")
    # The base manager also reads soft-deleted rows, which some lists show.
    candidates = found.model._base_manager.filter(team_id=resource.project_id)
    # nosemgrep: orm-field-injection the field name comes from the model's own _meta, never from a request
    candidates = candidates.filter(**{f"{parent_field.attname}__isnull": False})
    if access.has_resource_access(parent):
        # With access to both types, only a parent that a rule denies can hide a row.
        parent_ids = _valid_values(parent_field, access.blocked_resource_ids_by_scope.get(parent, frozenset()))
        if not parent_ids:
            return frozenset()
        # nosemgrep: orm-field-injection the field name comes from the model's own _meta, never from a request
        candidates = candidates.filter(**{f"{parent_field.attname}__in": parent_ids})
    has_creator = hasattr(found.model, "created_by")
    rows = list(
        candidates.values_list("pk", parent_field.attname, "created_by_id")
        if has_creator
        else candidates.values_list("pk", parent_field.attname)
    )
    if not rows:
        return frozenset()
    allowed = check(
        [
            CheckRequest(
                resource=Resource(
                    type=resource.type,
                    id=str(row[0]),
                    project_id=resource.project_id,
                    created_by_id=row[2] if has_creator else None,
                    parent=Parent(type=ResourceType(parent), id=str(row[1])),
                ),
                action=Action.VIEW,
                subject=subject,
            )
            for row in rows
        ],
        None,
    )
    return frozenset(str(row[0]) for row, row_allowed in zip(rows, allowed, strict=True) if not row_allowed)


def _valid_values(field: ForeignKey, values: frozenset[str]) -> list[object]:
    """The values the field's column can hold. A rule's object id is free text, and one bad id must not break the lookup."""
    valid = []
    for value in values:
        try:
            valid.append(field.target_field.to_python(value))
        except ValidationError:
            continue
    return valid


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
