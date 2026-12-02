"""Whether a cohort, with every cohort it reads, has calculated its members."""

from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import get_all_cohort_dependencies


def reads_an_uncalculated_dynamic_cohort(*, project_id: int, cohort_id: int | str) -> bool:
    """Whether this cohort, or a cohort it reads, is dynamic and has never calculated.

    A deleted cohort counts, because an audience can still read it. A static cohort's members are fixed, so the
    cohorts its source criteria read don't count.
    """
    try:
        pk = int(cohort_id)
    except (TypeError, ValueError):
        return False
    cohort = Cohort.objects.filter(pk=pk, team__project_id=project_id).first()
    if cohort is None:
        return False
    return any(
        not dependency.is_static and dependency.last_calculation is None
        for dependency in [cohort, *get_all_cohort_dependencies(cohort, stop_traversal_at_static=True)]
    )
