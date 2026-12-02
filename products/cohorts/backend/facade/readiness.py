"""Whether a cohort, with every cohort it reads, has calculated its members."""

from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import get_all_cohort_dependencies


def first_uncalculated_dynamic_cohort_id(*, project_id: int, cohort_id: int | str) -> int | None:
    """The id of a dynamic cohort that has never calculated, this one or any cohort it reads, else None."""
    cohort = Cohort.objects.filter(pk=cohort_id, team__project_id=project_id, deleted=False).first()
    if cohort is None:
        return None
    for dependency in [cohort, *get_all_cohort_dependencies(cohort)]:
        if not dependency.is_static and dependency.last_calculation is None:
            return dependency.pk
    return None
