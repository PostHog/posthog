"""Filters a QuerySet to the rows a subject may view, through the authorization SDK.

It lives outside the facade because it takes a QuerySet, which the facade must not accept.
The filters give the same SQL as the current access rules' own filters.
"""

from typing import TYPE_CHECKING, Any, TypeVar
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import ForeignKey, Model, Q, QuerySet, Subquery

from posthog.models import Team, User

from products.access_control.backend.facade.user_access_control import (
    UserAccessControl,
    fallback_parent_field,
    model_to_resource,
)

from ..facade import api
from ..facade.contracts import CheckRequest, Parent, ParentCheck, Resource, Subject
from ..facade.enums import Action, ResourceType

if TYPE_CHECKING:
    from posthog.models.file_system.file_system import FileSystem

M = TypeVar("M", bound=Model)

_RESOURCE_TYPES = frozenset(resource_type.value for resource_type in ResourceType)
# `list_objects` lists no membership types.
_UNFILTERED_RESOURCES = frozenset({"organization", "project", "role"})


def can_filter_queryset(model: type[Model], *, team_lookup: str | None = None) -> bool:
    """Whether `filter_queryset` can filter rows of `model`. A caller keeps the other models on the current filter.

    `team_lookup` is the lookup the caller would pass to `filter_queryset`.
    """
    resource = model_to_resource(model)
    if resource not in _RESOURCE_TYPES or resource in _UNFILTERED_RESOURCES:
        return False
    return (team_lookup or _team_lookup(model)) is not None


def filter_queryset(
    queryset: QuerySet[M],
    *,
    resource: Resource,
    subject: Subject | None = None,
    include_all_if_admin: bool = False,
    team_lookup: str | None = None,
) -> QuerySet[M]:
    """Keep the rows of `queryset` that belong to the project and that the subject may view.

    `resource` names the type and the project whose rules apply, without an `id`. The filter keeps only rows of
    that project, from any of its environments, and applies the rules of the team that `project_id` names.
    `team_lookup` is the lookup from a row to its team id, such as `group__team_id`. Pass it when the model has
    no `team` foreign key and does not point to exactly one model that has one.
    A creator keeps their own rows when the model has `created_by`. `include_all_if_admin` keeps every row for
    an org admin, so pass it only where the call site passes it today. For a type that falls back to a parent,
    such as a warehouse table, the filter also removes the rows that their parent's rules hide.
    `subject=None` means the request's user.
    """
    if resource.type == ResourceType.PROJECT:
        raise ValueError("A project list also reads memberships, so use `filter_projects` for projects.")
    lookup = team_lookup or _team_lookup(queryset.model)
    if lookup is None:
        raise ValueError(f"Rows of {queryset.model.__name__} have no team, so pass `team_lookup`.")
    if resource.project_id is None:
        raise ValueError(f"A {resource.type} list needs project_id.")
    queryset = queryset.filter(**{f"{lookup}__in": _project_team_ids(resource.project_id)})
    # QUERY is the list filter with every row for an org admin, which is what `include_all_if_admin` asks for.
    result = api.list_objects(
        resource=resource,
        action=Action.QUERY if include_all_if_admin else Action.VIEW,
        subject=subject,
        creator_exempt=hasattr(queryset.model, "created_by"),
    )
    if not result.complete:
        return queryset.none()
    # The same conditions that `filter_queryset_by_access_level` builds from the same object ids.
    creator = (
        Q(created_by=result.creator_user_id) if result.creator_exempt and result.creator_user_id is not None else None
    )
    if result.excluded:
        if not result.ids:
            filtered = queryset
        elif creator is not None:
            filtered = queryset.exclude(Q(id__in=result.ids) & ~creator)
        else:
            filtered = queryset.exclude(id__in=result.ids)
    elif creator is not None:
        filtered = queryset.filter(Q(id__in=result.ids) | creator)
    else:
        filtered = queryset.filter(id__in=result.ids)
    if result.parent_check is None:
        return filtered
    return _exclude_rows_the_parent_hides(filtered, resource, result.parent_check, subject)


def _exclude_rows_the_parent_hides(
    queryset: QuerySet[M], resource: Resource, parent_check: ParentCheck, subject: Subject | None
) -> QuerySet[M]:
    """Remove the rows whose own rules do not allow them and whose parent's rules deny them.

    Each candidate row gets the same object check that a retrieve of the row runs, with its parent.
    """
    parent_field = fallback_parent_field(queryset.model, parent_check.type.value)
    if parent_field is None:
        return queryset
    candidates = queryset.filter(**{f"{parent_field.attname}__isnull": False})
    if parent_check.parent_ids is not None:
        parent_ids = _valid_values(parent_field, parent_check.parent_ids)
        if not parent_ids:
            return queryset
        candidates = candidates.filter(**{f"{parent_field.attname}__in": parent_ids})
    has_creator = hasattr(queryset.model, "created_by")
    rows = list(
        candidates.values_list("pk", parent_field.attname, "created_by_id")
        if has_creator
        else candidates.values_list("pk", parent_field.attname)
    )
    if not rows:
        return queryset
    allowed = api.check(
        [
            CheckRequest(
                resource=Resource(
                    type=resource.type,
                    id=str(row[0]),
                    project_id=resource.project_id,
                    created_by_id=row[2] if has_creator else None,
                    parent=Parent(type=parent_check.type, id=str(row[1])),
                ),
                action=Action.VIEW,
                subject=subject,
            )
            for row in rows
        ]
    )
    hidden = [row[0] for row, row_allowed in zip(rows, allowed, strict=True) if not row_allowed]
    return queryset.exclude(pk__in=hidden) if hidden else queryset


def _team_lookup(model: type[Model]) -> str | None:
    """The lookup from a row of `model` to its team id: its own `team`, or the `team` of the one model it points to."""
    if _has_team(model):
        return "team_id"
    lookups = [
        f"{field.name}__team_id"
        for field in model._meta.get_fields()
        if isinstance(field, ForeignKey) and field.related_model is not None and _has_team(field.related_model)
    ]
    return lookups[0] if len(lookups) == 1 else None


def _has_team(model: type[Model] | str) -> bool:
    if isinstance(model, str):
        return False
    field = next((field for field in model._meta.get_fields() if field.name == "team"), None)
    return isinstance(field, ForeignKey) and field.related_model is Team


def _project_team_ids(team_id: int) -> QuerySet[Team, dict[str, Any]]:
    """The teams of the project that `team_id` belongs to, as a subquery."""
    return Team.objects.filter(project_id=Subquery(Team.objects.filter(pk=team_id).values("project_id")[:1])).values(
        "pk"
    )


def _valid_values(field: ForeignKey, values: frozenset[str]) -> list[object]:
    """The values the field's column can hold. A rule's object id is free text, and one bad id must not break the lookup."""
    valid = []
    for value in values:
        try:
            valid.append(field.target_field.to_python(value))
        except ValidationError:
            continue
    return valid


def filter_projects(
    queryset: QuerySet[Team], *, organization_id: UUID, subject: Subject | None = None
) -> QuerySet[Team]:
    """Keep the projects that the subject may view, the rows that `visible_teams_for_user` returns.

    `queryset` must hold only projects of `organization_id`. `subject=None` means the request's user.
    """
    result = api.list_objects(
        resource=Resource(type=ResourceType.PROJECT, organization_id=organization_id),
        action=Action.VIEW,
        subject=subject,
    )
    if not result.complete:
        return queryset.none()
    team_ids = [int(team_id) for team_id in result.ids]
    return queryset.exclude(id__in=team_ids) if result.excluded else queryset.filter(id__in=team_ids)


def filter_visible_projects(queryset: QuerySet[M], *, subject: Subject | None = None) -> QuerySet[M]:
    """Keep the rows whose project the subject may view, in every organization the subject belongs to.

    The rows are teams, or projects keyed by their main team's id, the ids that `team_ids_visible_for_user`
    lists. `subject=None` means the request's user.
    """
    result = api.list_objects(resource=Resource(type=ResourceType.PROJECT), action=Action.VIEW, subject=subject)
    if not result.complete:
        return queryset.none()
    return queryset.filter(pk__in=[int(team_id) for team_id in result.ids])


def filter_file_system_queryset(
    queryset: "QuerySet[FileSystem]",
    *,
    project_id: int,
    subject: Subject | None = None,
    extra_denied_refs: dict[tuple[str, int], list[str]] | None = None,
) -> "QuerySet[FileSystem]":
    """Keep the file system entries that the subject may view, and annotate each with its access level.

    `project_id` is the team whose rules apply. `extra_denied_refs` maps a (file system type, team id)
    pair to refs that a grant denies, where the ref is not the object's primary key.
    """
    # The v1 filter leaves a non-member's queryset unfiltered, because the view's permission class
    # rejected non-members before it ran.
    if not api.check(
        resource=Resource(type=ResourceType.PROJECT, id=str(project_id)), action=Action.VIEW, subject=subject
    ):
        return queryset.none()
    user_id = api.principal_user_id(subject=subject)
    user = User.objects.filter(pk=user_id).first() if user_id is not None else None
    team = Team.objects.filter(pk=project_id).first()
    if user is None or team is None:
        return queryset.none()
    # The file system filter reads its own rule, which object ids cannot carry, so it runs as it is.
    return UserAccessControl(user=user, team=team).filter_and_annotate_file_system_queryset(queryset, extra_denied_refs)
