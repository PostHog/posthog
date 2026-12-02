"""Whether a cohort, with every cohort it reads, has calculated its members."""

from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import get_nested_cohort_ids


def reads_an_uncalculated_dynamic_cohort(*, project_id: int, cohort_id: int | str) -> bool:
    """Whether this cohort, or a cohort it reads, is dynamic and has never calculated.

    The walk resolves cohorts the way the audience expansion does: across the project, deleted ones included. A
    static cohort's members are fixed, so the cohorts its source criteria read don't count.
    """
    try:
        queue = [int(cohort_id)]
    except (TypeError, ValueError):
        return False
    seen: set[int] = set()
    while queue:
        pk = queue.pop()
        if pk in seen:
            continue
        seen.add(pk)
        cohort = Cohort.objects.filter(pk=pk, team__project_id=project_id).first()
        if cohort is None or cohort.is_static:
            continue
        if cohort.last_calculation is None:
            return True
        queue.extend(get_nested_cohort_ids(cohort))
    return False
