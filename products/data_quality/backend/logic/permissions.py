from collections.abc import Collection, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from posthog.hogql.database.database import Database

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Subject
from products.authorization.backend.facade.enums import Action, ResourceType

from ..facade.enums import SubjectType
from . import posthog_tables
from .access import allowed_table_ids, allowed_view_ids, can_access
from .subject_access import (
    DenialContext,
    ReadableSubjects,
    caller_denial_context,
    can_be_object_denied,
    denial_context,
    visible_checks,
)

if TYPE_CHECKING:
    from posthog.models import Team, User

    from ..models import DataQualityCheck

_SUBJECT_RESOURCES: dict[SubjectType, ResourceType] = {
    SubjectType.TABLE: ResourceType.WAREHOUSE_TABLE,
    SubjectType.VIEW: ResourceType.WAREHOUSE_VIEW,
    SubjectType.METRIC: ResourceType.DATA_CATALOG,
    SubjectType.POSTHOG_TABLE: ResourceType(posthog_tables.RESOURCE),
}
_WAREHOUSE_FAMILY_SCOPE = "warehouse_objects"


def authorized_subject_types(
    team: "Team",
    subject: Subject | None,
    scopes: Collection[str] | None,
    *,
    write: bool = False,
) -> frozenset[SubjectType]:
    action = Action.EDIT if write else Action.VIEW
    # One session for every kind, so a caller outside a request loads its user once.
    with authorization.authorization_session():
        return frozenset(
            kind
            for kind, resource in _SUBJECT_RESOURCES.items()
            if _scope_reaches(scopes, kind, resource, write) and _has_subject_access(team, subject, kind, action)
        )


def _scope_reaches(scopes: Collection[str] | None, kind: SubjectType, resource: str, write: bool) -> bool:
    if _scope_allows(scopes, resource, write):
        return True
    return kind != SubjectType.METRIC and _scope_allows(scopes, _WAREHOUSE_FAMILY_SCOPE, write)


def _has_subject_access(team: "Team", subject: Subject | None, kind: SubjectType, action: Action) -> bool:
    if can_access(team, subject, _SUBJECT_RESOURCES[kind], action):
        return True
    if kind in (SubjectType.METRIC, SubjectType.POSTHOG_TABLE):
        return False
    if kind == SubjectType.TABLE:
        return bool(allowed_table_ids(team, subject, action))
    return bool(allowed_view_ids(team, subject, action))


def writable_subjects(
    context: DenialContext, team: "Team", subject: Subject | None, *, allowed: Collection[SubjectType]
) -> ReadableSubjects:
    """The subjects this caller may change, narrowed to the kinds ``allowed`` permits.

    Takes the restriction rather than a pre-restricted context: the two have to be applied in that
    order, and a caller that passed an unrestricted context would get a wider answer than its scopes
    allow.
    """
    context = restrict_subject_types(context, allowed)
    with authorization.authorization_session():
        return ReadableSubjects(
            table_ids=context.readable.table_ids & allowed_table_ids(team, subject, Action.EDIT),
            view_ids=context.readable.view_ids & allowed_view_ids(team, subject, Action.EDIT),
            metric_ids=context.readable.metric_ids
            if can_access(team, subject, ResourceType.DATA_CATALOG, Action.EDIT)
            else frozenset(),
            posthog_table_ids=context.readable.posthog_table_ids
            if can_access(team, subject, ResourceType(posthog_tables.RESOURCE), Action.EDIT)
            else frozenset(),
        )


def sql_denial_context(team: "Team", subject: Subject | None, database: Database) -> DenialContext:
    """The denial state a HogQL query runs under, narrowed to the subject kinds its caller may read."""
    context = denial_context(team, subject, database)
    return restrict_subject_types(context, authorized_subject_types(team, subject, None))


def checks_visible_to(
    team: "Team", user: "User", checks: Sequence["DataQualityCheck"], allowed: frozenset[SubjectType]
) -> list["DataQualityCheck"]:
    """The checks of the `allowed` subject kinds that a person may see, by the rule the check list API applies."""
    if allowed == frozenset(SubjectType) and not can_be_object_denied(team, Subject(user_id=user.pk)):
        return list(checks)
    denial = restrict_subject_types(caller_denial_context(team, user), allowed)
    return visible_checks(team.id, checks, denial)


def _scope_allows(scopes: Collection[str] | None, resource: str, write: bool) -> bool:
    if scopes is None or "*" in scopes or f"{resource}:write" in scopes:
        return True
    return not write and f"{resource}:read" in scopes


def restrict_subject_types(context: DenialContext, allowed: Collection[SubjectType]) -> DenialContext:
    denied = set(context.denied)
    if SubjectType.TABLE not in allowed:
        # Both spellings, because a query can write either and the matcher compares leaf names.
        denied.update(context.metadata.table_names.values())
        denied.update(context.metadata.table_keys.values())
    if SubjectType.VIEW not in allowed:
        denied.update(context.metadata.view_names.values())
    return replace(
        context,
        denied=denied,
        readable=ReadableSubjects(
            table_ids=context.readable.table_ids if SubjectType.TABLE in allowed else frozenset(),
            view_ids=context.readable.view_ids if SubjectType.VIEW in allowed else frozenset(),
            metric_ids=context.readable.metric_ids if SubjectType.METRIC in allowed else frozenset(),
            posthog_table_ids=context.readable.posthog_table_ids
            if SubjectType.POSTHOG_TABLE in allowed
            else frozenset(),
        ),
    )
