"""Whether a cohort, with every cohort it reads, has calculated its members."""

from collections.abc import Iterable

from products.cohorts.backend.models.cohort import Cohort

_COHORT_REFERENCE_TYPES = ("cohort", "static-cohort", "precalculated-cohort")


def cohorts_reading_an_uncalculated_dynamic_cohort(*, project_id: int, cohort_ids: Iterable[int | str]) -> set[int]:
    """The given cohorts that are, or read at any depth, a dynamic cohort that has never calculated.

    The walk resolves cohorts the way the audience expansion does: across the project, deleted ones included. A
    static cohort's members are fixed, so the cohorts its source criteria read don't count. Each level of the walk is
    one query, shared by every cohort asked about.
    """
    roots: set[int] = set()
    for cohort_id in cohort_ids:
        try:
            roots.add(int(cohort_id))
        except (TypeError, ValueError):
            continue
    reads: dict[int, set[int]] = {}
    uncalculated: set[int] = set()
    frontier = set(roots)
    queried: set[int] = set()
    while frontier:
        queried |= frontier
        for cohort in Cohort.objects.filter(pk__in=frontier, team__project_id=project_id):
            if cohort.is_static:
                continue
            if cohort.last_calculation is None:
                uncalculated.add(cohort.pk)
                continue
            reads[cohort.pk] = _referenced_cohort_ids(cohort)
        frontier = {child for pk in frontier for child in reads.get(pk, ())} - queried
    return {root for root in roots if _reaches(root, reads, uncalculated)}


def _referenced_cohort_ids(cohort: Cohort) -> set[int]:
    ids: set[int] = set()
    for prop in cohort.properties.flat:
        if prop.type in _COHORT_REFERENCE_TYPES and isinstance(prop.value, str | int):
            try:
                ids.add(int(prop.value))
            except (TypeError, ValueError):
                continue
    return ids


def _reaches(root: int, reads: dict[int, set[int]], uncalculated: set[int]) -> bool:
    stack, seen = [root], set()
    while stack:
        pk = stack.pop()
        if pk in uncalculated:
            return True
        if pk not in seen:
            seen.add(pk)
            stack.extend(reads.get(pk, ()))
    return False
