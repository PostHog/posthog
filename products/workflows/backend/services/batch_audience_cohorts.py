from rest_framework import exceptions

from posthog.models.property import PropertyGroup
from posthog.models.property.parse import parse_property_group_data
from posthog.schema_enums import PropertyOperator

from products.cohorts.backend.facade.readiness import uncalculated_dynamic_cohort_ids
from products.cohorts.backend.models.cohort import Cohort, CohortType
from products.cohorts.backend.models.util import get_all_cohort_dependencies
from products.cohorts.backend.realtime_state import CohortRealtimeState, resolve_realtime_readiness
from products.cohorts.backend.realtime_teams import is_serving_team
from products.workflows.backend.facade.contracts import RealtimeCohortStatus


def is_static_cohort(project_id: int, cohort_id: object) -> bool:
    """Whether the cohort is static, resolved by project the way the audience query resolves it."""
    if not isinstance(cohort_id, str | int):
        return False
    try:
        return Cohort.objects.filter(pk=cohort_id, team__project_id=project_id, deleted=False, is_static=True).exists()
    except (ValueError, TypeError):
        return False


def find_behavioral_cohort_name(project_id: int, cohort_ids: list[int | str]) -> str | None:
    """The name of the first non-static cohort, among the given cohorts and their dependencies,
    that filters on event behavior. Static cohorts are exempt, because their membership is frozen."""
    for cohort_id in cohort_ids:
        try:
            cohort = Cohort.objects.get(pk=cohort_id, team__project_id=project_id, deleted=False)
        except (Cohort.DoesNotExist, ValueError, TypeError):
            continue  # missing/invalid cohort surfaces during audience resolution, not here
        if cohort.is_static:
            continue
        for dep in [cohort, *get_all_cohort_dependencies(cohort)]:
            if dep.is_static:
                continue
            if any(p.type == "behavioral" for p in dep.properties.flat):
                # Cohort.name is nullable, and the caller reads None as "no behavioral cohort".
                return str(dep.name)
    return None


def _filters_on_behavior(cohort: Cohort) -> bool:
    for dep in [cohort, *get_all_cohort_dependencies(cohort)]:
        if not dep.is_static and any(p.type == "behavioral" for p in dep.properties.flat):
            return True
    return False


# The filter kinds the realtime pipeline keys a cohort's membership on. A cohort with none of its own,
# such as one that only references other cohorts, never gets a membership or a readiness stamp.
_REALTIME_LEAF_TYPES = {"behavioral", "person", "person_metadata"}


def find_realtime_behavioral_cohort(project_id: int, cohort_ids: list[int | str]) -> Cohort | None:
    """The first realtime cohort among `cohort_ids` that filters on event behavior and that the realtime
    pipeline can calculate."""
    for cohort_id in cohort_ids:
        try:
            cohort = Cohort.objects.get(
                pk=cohort_id, team__project_id=project_id, deleted=False, cohort_type=CohortType.REALTIME
            )
        except (Cohort.DoesNotExist, ValueError, TypeError):
            continue
        has_own_leaf = any(p.type in _REALTIME_LEAF_TYPES for p in cohort.properties.flat)
        if has_own_leaf and _filters_on_behavior(cohort):
            return cohort
    return None


def reject_excluded_cohort_without_members(project_id: int, prop_group: PropertyGroup) -> None:
    """Refuse an audience that excludes a cohort whose members are not complete yet.

    Cohort expansion turns an included person-property cohort into its own conditions, so it matches
    before any calculation. An excluded one stays a NOT IN over the stored members: none before a dynamic
    cohort's first calculation, and a partial list while an upload matches or after it fails, so the send
    would reach the people it must leave out.
    """
    for prop in prop_group.flat:
        excluded = prop.negation or prop.operator == PropertyOperator.NOT_IN.value
        if (
            prop.type not in ("cohort", "static-cohort", "precalculated-cohort")
            or not excluded
            or not isinstance(prop.value, str | int)
        ):
            continue
        cohort = Cohort.objects.filter(pk=prop.value, team__project_id=project_id, deleted=False).first()
        if cohort is None:
            continue
        if cohort.is_static and (cohort.is_calculating or cohort.errors_calculating > 0):
            raise exceptions.ValidationError(
                {
                    "filters": f"Can't exclude cohort {cohort.pk} until its uploaded list has matched everyone. "
                    "Wait for the upload to finish, or upload the list again if it failed."
                }
            )
        if not cohort.is_static and cohort.last_calculation is None:
            raise exceptions.ValidationError(
                {
                    "filters": f"Can't exclude cohort {cohort.pk} until it has calculated who's in it. "
                    "Try again when its calculation finishes."
                }
            )


class UncalculatedCohortError(exceptions.ValidationError):
    """A refusal that names a cohort's calculation state, which a caller who can't read cohorts must not see."""


def reject_uncalculated_cohorts(project_id: int, filters: dict) -> None:
    """Refuse an audience that lists a dynamic cohort that has never calculated.

    Until then the query rebuilds the cohort from its conditions, and property filters read some of them differently
    from the calculation: a negated condition, an empty group or value list, the cohort's test account filters.
    Waiting for the calculation keeps the send from reaching people the cohort leaves out.
    """
    references = [
        (prop, cohort_id)
        for prop in parse_property_group_data((filters or {}).get("properties")).flat
        if prop.type in ("cohort", "static-cohort", "precalculated-cohort")
        and (cohort_id := _as_cohort_id(prop.value)) is not None
    ]
    if not references:
        return
    refused = uncalculated_dynamic_cohort_ids(
        project_id=project_id, cohort_ids=[cohort_id for _, cohort_id in references]
    )
    for prop, cohort_id in references:
        if cohort_id in refused:
            verb = "exclude" if prop.negation or prop.operator == PropertyOperator.NOT_IN.value else "send to"
            raise UncalculatedCohortError(
                {
                    "filters": f"Can't {verb} cohort {cohort_id} until it has calculated who's in it. "
                    "Try again when its calculation finishes. If it keeps failing, check the cohort's conditions."
                }
            )


def _as_cohort_id(value: object) -> int | None:
    """The cohort id the expansion's lookup resolves the value to: Django's integer field takes `int(value)`."""
    if not isinstance(value, str | int | float):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def sole_audience_cohort_id(filters: object) -> int | str | None:
    """The cohort ID of an audience of exactly one condition, "in" a cohort, or None. Reads no rows."""
    if not isinstance(filters, dict) or filters.get("filter_test_accounts"):
        return None
    properties = filters.get("properties")
    if not isinstance(properties, list) or len(properties) != 1:
        return None
    condition = properties[0]
    if (
        not isinstance(condition, dict)
        or condition.get("type") != "cohort"
        or condition.get("operator") not in (None, "in")
        or condition.get("negation")
    ):
        return None
    cohort_id = condition.get("value")
    return cohort_id if isinstance(cohort_id, int | str) else None


def realtime_audience_cohort(project_id: int, filters: object) -> Cohort | None:
    """The realtime cohort an audience sends to from the realtime pipeline's membership, or None.

    Only an audience of exactly one condition, "in" a realtime cohort that filters on event
    behavior, takes this path. The membership lives in a Postgres database that holds no person
    properties, so any other condition, a negated one, or the test account filter keeps the
    ClickHouse audience query.
    """
    cohort_id = sole_audience_cohort_id(filters)
    if cohort_id is None:
        return None
    return find_realtime_behavioral_cohort(project_id, [cohort_id])


def realtime_cohort_can_finish(cohort: Cohort) -> bool:
    """Whether realtime is on for this cohort and its team is at the `serving` level, so it can become ready at all.

    A `processing` team runs the pipeline, but its users must not see a realtime audience come alive.
    """
    return cohort.realtime_enabled and is_serving_team(cohort.team_id)


def realtime_cohort_is_ready(cohort: Cohort) -> bool:
    """Whether the realtime pipeline holds this cohort's full membership and keeps it current.

    The backfill stamps stay set when a team stops serving, but the pipeline may then stop updating
    the membership, so the team has to be serving too.
    """
    return cohort.is_flag_compatible and realtime_cohort_can_finish(cohort)


# The states the size response declares. Any other state of a cohort that isn't ready yet is building.
_REPORTED_PENDING_STATES = {CohortRealtimeState.REBUILDING, CohortRealtimeState.NEEDS_ATTENTION}


def realtime_cohort_status(cohort: Cohort) -> RealtimeCohortStatus:
    """Whether a realtime cohort audience can send now, and how far its calculation has come."""
    readiness = resolve_realtime_readiness([cohort]).get(cohort.pk)
    if realtime_cohort_is_ready(cohort):
        state: str = CohortRealtimeState.READY
    elif not realtime_cohort_can_finish(cohort):
        state = CohortRealtimeState.NEEDS_ATTENTION
    elif readiness is not None and readiness.state in _REPORTED_PENDING_STATES:
        state = readiness.state
    else:
        state = CohortRealtimeState.BUILDING
    build = readiness.build if readiness is not None else None
    return RealtimeCohortStatus(
        id=cohort.pk,
        name=str(cohort.name),
        state=state,
        percent_complete=build.percent_complete if build is not None and state != CohortRealtimeState.READY else None,
    )
