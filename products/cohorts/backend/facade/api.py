"""
Facade API for cohorts.

This is the module that other apps should import from. It accepts plain inputs and
returns contract DTOs or primitives, never ORM instances or QuerySets.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from django.db import connection, router
from django.db.models import QuerySet

from posthog.hogql.cohort_access import hogql_may_read_cohort_membership

from posthog.dataclasses import frozen
from posthog.models.person.util import get_persons_by_distinct_ids
from posthog.models.team import Team
from posthog.tasks.calculate_cohort import insert_cohort_from_query, schedule_static_cohort_count_refresh

from products.cohorts.backend.models.cohort import Cohort, CohortType, ImportResolution
from products.cohorts.backend.models.util import (
    get_nested_cohort_ids,
    hidden_reads_in_cohort_query as _hidden_reads_in_cohort_query,
    list_cohort_member_ids,
    remove_static_cohort_members,
)

if TYPE_CHECKING:
    from posthog.models import User

_MEMBER_LOOKUP_CHUNK_SIZE = 1000


def hidden_reads_in_cohort_query(query: dict[str, Any], *, team: Team, user: User) -> set[str]:
    """What a cohort's source query reads that the user may not see in full. Empty when the user can read everything."""
    return _hidden_reads_in_cohort_query(query, team=team, user=user)


def cohort_exists_for_team(*, team_id: int, cohort_id: int) -> bool:
    """Whether the team owns that cohort.

    A soft-deleted cohort still counts, so a caller that holds a reference to one keeps it.
    """
    return Cohort.objects.filter(team_id=team_id, id=cohort_id).exists()


def cohort_ids_created_by(*, project_id: int, user_id: int, cohort_ids: Collection[str] | None) -> frozenset[str]:
    """Ids of the project's cohorts that the user created, deleted cohorts included, among `cohort_ids`
    (or among all of them when it is None)."""
    cohorts = Cohort.objects.filter(team__project_id=project_id, created_by_id=user_id)
    if cohort_ids is not None:
        cohorts = cohorts.filter(id__in=[int(id) for id in cohort_ids if id.isdigit()])
    return frozenset(str(id) for id in cohorts.values_list("id", flat=True))


@frozen
class CohortQueryRef:
    id: int
    name: str | None
    is_static: bool
    version: int | None


def _cohort_query_refs(cohorts: QuerySet[Cohort]) -> list[CohortQueryRef]:
    return [
        CohortQueryRef(id=id, name=name, is_static=is_static, version=version)
        for id, name, is_static, version in cohorts.values_list("id", "name", "is_static", "version")
    ]


def get_cohort_query_ref(*, project_id: int, cohort_id: int) -> CohortQueryRef | None:
    """The project's cohort with this id, unless it is deleted."""
    refs = _cohort_query_refs(Cohort.objects.filter(team__project_id=project_id, deleted=False, id=cohort_id))
    return refs[0] if refs else None


def cohort_query_refs_named(*, project_id: int, name: str) -> list[CohortQueryRef]:
    """The project's cohorts with this name, except deleted ones."""
    return _cohort_query_refs(Cohort.objects.filter(team__project_id=project_id, deleted=False, name=name))


@frozen
class InlineCohortReads:
    expanded: frozenset[int]
    stored: frozenset[int]
    # A HogQL filter in the root or an expanded definition may read cohort membership that `expanded` and `stored` don't list.
    hogql_may_read_membership: bool = False


# Inlining expands a dynamic cohort that one of these references into the cohort's own filters.
_COHORT_REFERENCE_TYPES = frozenset({"cohort"})
# HogQLCohortQuery reads the stored members of these, whatever the referenced cohort's type.
_STORED_MEMBERSHIP_REFERENCE_TYPES = frozenset({"static-cohort", "dynamic-cohort", "precalculated-cohort"})
# An event filter or an action step compiles through property_to_expr, which reads each of these as `IN COHORT` on the
# referenced cohort.
_PROPERTY_FILTER_COHORT_REFERENCE_TYPES = frozenset({"cohort", "static-cohort", "precalculated-cohort"})
# property_to_expr compiles each of these to a fixed column or to a key of a properties column, so the filter's key
# can't name a saved expression or a lazy join. `_with_nested_leaves` lists what a behavioral filter reads.
_FIXED_COLUMN_FILTER_TYPES = frozenset({"event", "person", "element", "behavioral"})
# The exception: property_to_expr reads a key with this prefix as a field of the table that owns the properties
# column, and a saved expression or a lazy join can define that field.
_TABLE_FIELD_KEY_PREFIX = "$virt"
# The types of a cohort's own criteria that `cohort_ids_read_inline` reads by their own rules. A criterion of any other
# type, such as a person property, is scanned as a leaf filter, because its key can also name a field of the table.
_CRITERION_TYPES_SCANNED_SEPARATELY = (
    frozenset({"behavioral", "hogql"}) | _COHORT_REFERENCE_TYPES | _STORED_MEMBERSHIP_REFERENCE_TYPES
)


def cohort_ids_read_inline(
    *,
    project_id: int,
    cohort_id: int,
    action_step_filters: Callable[[Collection[int]], list[list[Mapping[str, object]]]],
    filter_may_read: Callable[[Mapping[str, object]], bool],
) -> InlineCohortReads:
    """The cohorts that the cohort's inlined definition reads, at any depth. Inlining expands each dynamic cohort that
    the definition references by a `cohort` filter into its own filters. It reads the stored members of a static
    cohort and of any cohort that a `static-cohort`, `dynamic-cohort` or `precalculated-cohort` filter references, so
    the references of those cohorts are not followed. A behavioral filter compiles its event filters, and the steps
    of the action it matches on, into the definition, so the cohorts that those filters reference count the same way. `action_step_filters` returns
    the property filters of each step of the actions with the given ids. `filter_may_read` says whether a leaf event
    filter or action step filter may read cohort membership through the fields that it names."""
    seen = {cohort_id}
    root = Cohort.objects.filter(team__project_id=project_id, id=cohort_id).first()
    to_scan = [root] if root is not None else []
    expanded: set[int] = set()
    stored: set[int] = set()
    hogql_may_read_membership = False
    while to_scan:
        pending: set[int] = set()
        action_ids: set[int] = set()
        leaf_filters: list[Mapping[str, object]] = []
        for c in to_scan:
            pending |= get_nested_cohort_ids(c, _COHORT_REFERENCE_TYPES)
            stored |= get_nested_cohort_ids(c, _STORED_MEMBERSHIP_REFERENCE_TYPES)
            hogql_may_read_membership = hogql_may_read_membership or any(
                hogql_may_read_cohort_membership(prop.key)
                for prop in c.properties.flat
                if prop.type == "hogql" and isinstance(prop.key, str)
            )
            leaf_filters += [
                f for prop in c.properties.flat if prop.event_filters for f in _leaf_filters(prop.event_filters)
            ]
            leaf_filters += [
                prop.to_dict() for prop in c.properties.flat if prop.type not in _CRITERION_TYPES_SCANNED_SEPARATELY
            ]
            action_ids |= _referenced_action_ids(c)
        leaf_filters = _with_nested_leaves(leaf_filters, action_ids, action_step_filters)
        reads = _filter_reads(leaf_filters, filter_may_read)
        pending |= reads.expanded
        stored |= reads.stored
        hogql_may_read_membership = hogql_may_read_membership or reads.hogql_may_read_membership
        pending -= seen
        seen |= pending
        nested = list(Cohort.objects.filter(team__project_id=project_id, pk__in=pending))
        stored.update(c.pk for c in nested if c.is_static)
        to_scan = [c for c in nested if not c.is_static]
        expanded.update(c.pk for c in to_scan)
    return InlineCohortReads(
        expanded=frozenset(expanded),
        stored=frozenset(stored - expanded),
        hogql_may_read_membership=hogql_may_read_membership,
    )


def _referenced_action_ids(cohort: Cohort) -> set[int]:
    """The actions that the cohort's behavioral filters match on, as the event or as the sequence's second event."""
    return {
        action_id
        for prop in cohort.properties.flat
        if prop.type == "behavioral"
        for action_id in _matched_action_ids(prop.event_type, prop.key, prop.seq_event_type, prop.seq_event)
    }


def _matched_action_ids(event_type: object, key: object, seq_event_type: object, seq_event: object) -> set[int]:
    return {
        action_id
        for kind, value in ((event_type, key), (seq_event_type, seq_event))
        if kind == "actions" and (action_id := _as_id(value)) is not None
    }


def _with_nested_leaves(
    leaves: list[Mapping[str, object]],
    action_ids: set[int],
    action_step_filters: Callable[[Collection[int]], list[list[Mapping[str, object]]]],
) -> list[Mapping[str, object]]:
    """`leaves`, plus the step filters of the actions with `action_ids`, plus the event filters and action step filters
    of each behavioral filter among them at any depth. property_to_expr compiles a behavioral leaf's event filters and
    the steps of the action it matches on into the definition."""
    result: list[Mapping[str, object]] = []
    pending = list(leaves)
    pending_actions = set(action_ids)
    seen_actions: set[int] = set()
    while pending or pending_actions:
        if pending_actions:
            seen_actions |= pending_actions
            pending += [leaf for step in action_step_filters(pending_actions) for leaf in _leaf_filters(step)]
            pending_actions = set()
            continue
        leaf = pending.pop()
        result.append(leaf)
        if leaf.get("type") == "behavioral":
            pending += _leaf_filters(leaf.get("event_filters"))
            pending_actions = (
                _matched_action_ids(
                    leaf.get("event_type"), leaf.get("key"), leaf.get("seq_event_type"), leaf.get("seq_event")
                )
                - seen_actions
            )
    return result


def _as_id(value: object) -> int | None:
    """The id that compilation reads from a filter value, which converts it with `int()`. A boolean counts, because
    a lookup by `true` finds id 1."""
    try:
        return int(value) if isinstance(value, int | float) else int(str(value))
    except (ValueError, TypeError, OverflowError):
        return None


def _filter_reads(
    filters: list[Mapping[str, object]], filter_may_read: Callable[[Mapping[str, object]], bool]
) -> InlineCohortReads:
    """The cohorts that leaf event filters and action step filters read, split as `cohort_ids_read_inline` splits a
    definition's. Both compile through property_to_expr. `expanded` holds the ids that the caller still has to expand.
    A filter of any type that isn't known to read fixed columns, or whose key names a field of the table, goes to
    `filter_may_read`, because its key can name a saved expression or a lazy join that reads membership."""
    expanded: set[int] = set()
    stored: set[int] = set()
    field_filters: list[Mapping[str, object]] = []
    for f in filters:
        # Property reads a missing type as "event".
        kind = f.get("type") or "event"
        if not isinstance(kind, str):
            field_filters.append(f)
        elif kind in _PROPERTY_FILTER_COHORT_REFERENCE_TYPES or kind in _STORED_MEMBERSHIP_REFERENCE_TYPES:
            if (value := _as_id(f.get("value"))) is not None:
                (expanded if kind in _PROPERTY_FILTER_COHORT_REFERENCE_TYPES else stored).add(value)
        elif kind not in _FIXED_COLUMN_FILTER_TYPES or _names_a_table_field(f.get("key")):
            field_filters.append(f)
    return InlineCohortReads(
        expanded=frozenset(expanded),
        stored=frozenset(stored),
        hogql_may_read_membership=any(filter_may_read(f) for f in field_filters),
    )


def _names_a_table_field(key: object) -> bool:
    # A key that isn't a string counts, because how it compiles can't be shown.
    return not isinstance(key, str) or key.startswith(_TABLE_FIELD_KEY_PREFIX)


def _leaf_filters(filters: object) -> list[Mapping[str, object]]:
    """The leaf filters of a filter list or of a property group dict, at any depth, as the cohort query builder
    parses them."""
    if isinstance(filters, str):
        try:
            filters = json.loads(filters)
        except json.JSONDecodeError:
            return []
    if isinstance(filters, list):
        return [leaf for f in filters for leaf in _leaf_filters(f)]
    if not isinstance(filters, Mapping):
        return []
    # parse_property_group accepts a group type in any case.
    if str(filters.get("type", "")).upper() in ("AND", "OR") and isinstance(filters.get("values"), list):
        return _leaf_filters(filters["values"])
    return [filters]


@frozen
class CohortRef:
    id: int
    team_id: int
    created_by_id: int | None
    is_static: bool
    deleted: bool


def get_cohort_ref(*, team_id: int, cohort_id: int) -> CohortRef | None:
    cohort = (
        Cohort.objects.filter(team_id=team_id, id=cohort_id)
        .only("id", "team_id", "created_by_id", "is_static", "deleted")
        .first()
    )
    if cohort is None:
        return None
    return CohortRef(
        id=cohort.id,
        team_id=cohort.team_id,
        created_by_id=cohort.created_by_id,
        is_static=cohort.is_static,
        deleted=cohort.deleted,
    )


def find_cohort_ref_by_description(*, team_id: int, description: str) -> CohortRef | None:
    """The oldest cohort with this description, deleted or not, so an import can respect a cohort someone deleted."""
    cohort = (
        Cohort.objects.filter(team_id=team_id, description=description)
        .only("id", "team_id", "created_by_id", "is_static", "deleted")
        .order_by("id")
        .first()
    )
    if cohort is None:
        return None
    return CohortRef(
        id=cohort.id,
        team_id=cohort.team_id,
        created_by_id=cohort.created_by_id,
        is_static=cohort.is_static,
        deleted=cohort.deleted,
    )


@frozen
class DescribedCohort:
    id: int
    name: str
    description: str


def static_cohorts_by_description_prefix(*, team_id: int, prefix: str) -> list[DescribedCohort]:
    """The team's static cohorts whose description starts with `prefix`, oldest first, without deleted ones."""
    cohorts = (
        Cohort.objects.filter(team_id=team_id, is_static=True, deleted=False, description__startswith=prefix)
        .order_by("id")
        .values_list("id", "name", "description")
    )
    return [DescribedCohort(id=pk, name=name or "", description=description) for pk, name, description in cohorts]


def create_empty_static_cohort(*, team_id: int, name: str, description: str, created_by_id: int) -> CohortRef:
    cohort = Cohort.objects.create(
        team_id=team_id, name=name, description=description, is_static=True, count=0, created_by_id=created_by_id
    )
    return CohortRef(id=cohort.id, team_id=cohort.team_id, created_by_id=created_by_id, is_static=True, deleted=False)


def add_person_to_static_cohort(*, team_id: int, cohort_id: int, person_uuid: str) -> bool:
    """Add one person to a static cohort. Returns False when the team has no person with that UUID.

    A person who is already a member is not inserted again, but the check and the insert are separate
    statements, so the caller must serialize concurrent calls for the same cohort and person.
    """
    cohort = Cohort.objects.get(team_id=team_id, id=cohort_id)
    resolution = ImportResolution()
    # save_state=False skips the full recount after each insert. The scheduled refresh updates the count.
    cohort.insert_users_list_by_uuid([person_uuid], team_id=team_id, save_state=False, import_resolution=resolution)
    if not resolution.matched_inputs:
        return False
    schedule_static_cohort_count_refresh(team_id=team_id, cohort_id=cohort_id)
    return True


@frozen
class StaticCohortReplaced:
    """How a static cohort changed when it was set to exactly a list of people."""

    matched: int
    unmatched: int
    removed: int


def replace_static_cohort_members(*, team_id: int, cohort_id: int, distinct_ids: Sequence[str]) -> StaticCohortReplaced:
    """Set a static cohort's members to the people behind `distinct_ids`. Members not in the list are removed.

    Safe to run again: a person who is already a member is not added twice, and removing a missing member is a no-op.
    Raises on a failed insert, and leaves the cohort's final state to the caller then.
    """
    cohort = Cohort.objects.get(team_id=team_id, id=cohort_id, is_static=True, deleted=False)
    keep: set[int] = set()
    for start in range(0, len(distinct_ids), _MEMBER_LOOKUP_CHUNK_SIZE):
        persons = get_persons_by_distinct_ids(
            team_id, list(distinct_ids[start : start + _MEMBER_LOOKUP_CHUNK_SIZE]), distinct_id_limit=0
        )
        keep.update(person.id for person in persons)
    stale = sorted(set(list_cohort_member_ids(team_id, cohort_id)) - keep)
    remove_static_cohort_members(team_id, cohort_id, stale)
    resolution = ImportResolution()
    # Finishes the cohort's calculation and recounts it on success.
    cohort.insert_users_by_list(list(distinct_ids), team_id=team_id, raise_on_error=True, import_resolution=resolution)
    Cohort.objects.filter(team_id=team_id, id=cohort_id).update(
        last_import_total_count=resolution.total, last_import_unmatched_count=resolution.unmatched
    )
    return StaticCohortReplaced(
        matched=len(resolution.matched_inputs), unmatched=resolution.unmatched, removed=len(stale)
    )


@frozen
class CohortActionReference:
    """A live cohort whose filters reference an action, in a behavioral or a sequence condition."""

    id: int
    name: str | None
    created_at: datetime | None
    created_by_id: int | None


# A stored filter can hold the action id as a number or a string, so the patterns match `id` and `id_str`.
_BEHAVIORAL_ACTION_JSONPATH = '$.** ? (@.event_type == "actions" && (@.key == $id || @.key == $id_str))'
_SEQUENCE_ACTION_JSONPATH = '$.** ? (@.seq_event_type == "actions" && (@.seq_event == $id || @.seq_event == $id_str))'


def cohorts_referencing_action(*, project_id: int, action_id: int, limit: int) -> list[CohortActionReference]:
    """Up to `limit` live cohorts of the project whose filters reference the action."""
    vars_json = json.dumps({"id": action_id, "id_str": str(action_id)})
    rows = (
        # nosemgrep: python.django.security.audit.query-set-extra.avoid-query-set-extra (parameterized via params)
        Cohort.objects.filter(team__project_id=project_id, deleted=False)
        .extra(
            where=[
                f"""
                jsonb_path_exists(filters, '{_BEHAVIORAL_ACTION_JSONPATH}', %s::jsonb)
                OR jsonb_path_exists(filters, '{_SEQUENCE_ACTION_JSONPATH}', %s::jsonb)
                """
            ],
            params=[vars_json] * 2,
        )
        .values("id", "name", "created_at", "created_by_id")
    )
    return [CohortActionReference(**row) for row in rows[:limit]]


def count_cohorts_referencing_actions(*, project_id: int, action_ids: Sequence[int]) -> dict[int, int]:
    """For each action, how many live cohorts of the project reference it. An action without one is absent."""
    if not action_ids:
        return {}
    cohort_table = Cohort._meta.db_table
    team_table = Team._meta.db_table
    # nosemgrep: python.django.security.audit.raw-query.avoid-raw-sql (parameterized via %s)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT aid, count(*) FROM unnest(%s::int[]) AS aid
            CROSS JOIN LATERAL (
                SELECT 1 FROM {cohort_table}
                WHERE team_id IN (SELECT id FROM {team_table} WHERE project_id = %s) AND NOT deleted
                AND (
                    jsonb_path_exists(filters, '{_BEHAVIORAL_ACTION_JSONPATH}', jsonb_build_object('id', aid, 'id_str', aid::text))
                    OR jsonb_path_exists(filters, '{_SEQUENCE_ACTION_JSONPATH}', jsonb_build_object('id', aid, 'id_str', aid::text))
                )
            ) AS matched
            GROUP BY aid
            """,
            [list(action_ids), project_id],
        )
        return dict(cursor.fetchall())


StaticCohortResyncSkipReason = Literal["not_found", "not_static", "no_source_query"]

# One re-sync request covers at most this many cohorts, from the console form or the Django admin action.
MAX_STATIC_COHORT_RESYNCS = 100


@frozen
class StaticCohortResyncCandidate:
    """A cohort staff asked to re-sync from its source query. `skip_reason` is None when it will be re-synced."""

    cohort_id: int
    name: str | None
    team_id: int | None
    team_name: str | None
    count: int | None
    skip_reason: StaticCohortResyncSkipReason | None


@frozen
class StaticCohortResync:
    queued: tuple[StaticCohortResyncCandidate, ...]
    skipped: tuple[StaticCohortResyncCandidate, ...]


def _resync_skip_reason(cohort: Cohort) -> StaticCohortResyncSkipReason | None:
    if not cohort.is_static:
        return "not_static"
    if not cohort.query:
        return "no_source_query"
    return None


def get_static_cohort_resync_candidates(*, cohort_ids: list[int]) -> list[StaticCohortResyncCandidate]:
    """Looks up cohorts across all teams for a staff re-sync, in the order of `cohort_ids`, and says which it skips."""
    # Staff re-sync cohorts of any team from the admin console, which checks staff access before this runs.
    # nosemgrep: idor-lookup-without-team
    cohorts = Cohort.objects.filter(id__in=cohort_ids).select_related("team").in_bulk()
    candidates: list[StaticCohortResyncCandidate] = []
    for cohort_id in cohort_ids:
        cohort = cohorts.get(cohort_id)
        if cohort is None:
            candidates.append(
                StaticCohortResyncCandidate(
                    cohort_id=cohort_id, name=None, team_id=None, team_name=None, count=None, skip_reason="not_found"
                )
            )
            continue
        candidates.append(
            StaticCohortResyncCandidate(
                cohort_id=cohort.id,
                name=cohort.name,
                team_id=cohort.team_id,
                team_name=cohort.team.name,
                count=cohort.count,
                skip_reason=_resync_skip_reason(cohort),
            )
        )
    return candidates


def queue_static_cohort_resyncs(*, cohort_ids: list[int]) -> StaticCohortResync:
    """Queues a re-sync of each static cohort from its source query, which adds the people who match it now and keeps existing members.

    It reads the cohorts again rather than trusting an earlier preview, because a cohort can change in between.
    """
    candidates = get_static_cohort_resync_candidates(cohort_ids=cohort_ids)
    queued = tuple(candidate for candidate in candidates if candidate.skip_reason is None)
    for candidate in queued:
        insert_cohort_from_query.delay(candidate.cohort_id, candidate.team_id)
    return StaticCohortResync(
        queued=queued,
        skipped=tuple(candidate for candidate in candidates if candidate.skip_reason is not None),
    )


@frozen
class CohortSummary:
    id: int
    name: str
    # Whether the cohort updates in real time, which workflow triggers need: its filters allow it, it is not static,
    # and realtime is on for it.
    is_realtime: bool


def realtime_cohorts_available(*, team_id: int) -> bool:
    """Whether the team's users can use realtime cohorts, in workflows and flags."""
    from products.cohorts.backend.realtime_teams import is_serving_team

    return is_serving_team(team_id)


def find_cohort_by_description_prefix(*, team_id: int, prefix: str) -> CohortSummary | None:
    """The oldest cohort of the team that is not deleted and whose description starts with `prefix`."""
    # Reads the writer, so a cohort created a moment ago by another import is found despite replica lag.
    cohort = (
        Cohort.objects.using(router.db_for_write(Cohort))
        .filter(team_id=team_id, deleted=False, description__startswith=prefix)
        .only("id", "name", "cohort_type", "is_static", "realtime_enabled_at")
        .order_by("id")
        .first()
    )
    if cohort is None:
        return None
    # A cohort switched to static, or one with realtime turned off, keeps its realtime type, but it no longer updates.
    return CohortSummary(
        id=cohort.id,
        name=cohort.name or "",
        is_realtime=cohort.cohort_type == CohortType.REALTIME and not cohort.is_static and cohort.realtime_enabled,
    )


def create_cohort_from_filters(
    *, team_id: int, user_id: int, was_impersonated: bool, name: str, description: str, filters: dict[str, Any]
) -> CohortSummary:
    """Creates a dynamic cohort the way the cohort API does: checked filters, a queued calculation and an activity log entry.

    Turns realtime on for the cohort when its filters allow it. A refusal leaves the cohort saved with realtime off.
    Raises `ValueError` when the filters are not valid cohort filters, or read a property the user cannot read.
    """
    from posthog.api.cohort import unreadable_criteria_refusal, validate_filters_and_compute_realtime_support
    from posthog.event_usage import report_user_action
    from posthog.models import User
    from posthog.models.activity_logging.activity_log import Detail, log_activity

    from products.cohorts.backend.cohort_enablement import RealtimeLimitReached, RealtimeTurnOnRefused, turn_realtime_on

    team = Team.objects.get(id=team_id)
    user = User.objects.get(id=user_id)
    clean_filters, cohort_type, errors = validate_filters_and_compute_realtime_support(filters, team)
    if errors:
        raise ValueError("; ".join(errors))
    if refusal := unreadable_criteria_refusal(clean_filters, stored_filters=None, team=team, user=user):
        raise ValueError(refusal)
    cohort = Cohort.objects.create(
        team_id=team_id,
        name=name,
        description=description,
        filters=clean_filters,
        cohort_type=cohort_type,
        is_calculating=True,
        created_by=user,
    )
    cohort.enqueue_calculation(initiating_user=user)
    if cohort.cohort_type == CohortType.REALTIME:
        # Only the new cohort may be turned on, so a cohort its filters include stays as its owner left it.
        try:
            turn_realtime_on(team_id, cohort.id, can_edit=lambda each: each.id == cohort.id)
        except RealtimeLimitReached as error:
            report_user_action(
                user,
                "cohort realtime limit reached",
                {
                    **cohort.get_analytics_metadata(),
                    "limit": error.limit,
                    "allowed": error.allowed,
                    "used": error.used,
                    "source": "workflow_import",
                },
                team=team,
            )
        except RealtimeTurnOnRefused:
            pass
        cohort.refresh_from_db(fields=["realtime_enabled_at"])
    report_user_action(user, "cohort created", cohort.get_analytics_metadata(), team=team)
    log_activity(
        organization_id=team.organization_id,
        team_id=team_id,
        user=user,
        was_impersonated=was_impersonated,
        item_id=cohort.id,
        scope="Cohort",
        activity="created",
        detail=Detail(name=cohort.name),
    )
    return CohortSummary(id=cohort.id, name=cohort.name or "", is_realtime=cohort.realtime_enabled)


@frozen
class CohortCriteria:
    """The criteria a dynamic cohort runs, for checks that read them."""

    id: int
    name: str | None
    team_id: int
    created_by_id: int | None
    # The stored filters as saved, which can hold criteria that `properties` drops while parsing.
    filters: dict[str, Any] | None
    properties: dict[str, Any]


def get_dynamic_cohort_criteria(*, project_id: int, cohort_ids: Collection[int]) -> list[CohortCriteria]:
    """The criteria of the project's dynamic cohorts with these ids. Deleted cohorts are included."""
    return [
        CohortCriteria(
            id=cohort.id,
            name=cohort.name,
            team_id=cohort.team_id,
            created_by_id=cohort.created_by_id,
            filters=cohort.filters,
            properties=cohort.properties.to_dict(),
        )
        for cohort in Cohort.objects.filter(team__project_id=project_id, pk__in=cohort_ids, is_static=False)
    ]


@frozen
class LegacyGroupsCriteria:
    properties: dict[str, Any]


def legacy_groups_criteria(groups: list[dict[str, Any]]) -> LegacyGroupsCriteria:
    """The property group that a cohort stored with these legacy groups runs.

    It keeps the groups that parse, where legacy_groups_to_filters gives up on the whole list when one group is empty.
    """
    # Cohort.properties changes the groups it reads.
    return LegacyGroupsCriteria(properties=Cohort(groups=copy.deepcopy(groups)).properties.to_dict())
