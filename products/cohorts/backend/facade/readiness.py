"""Whether a cohort has calculated its members."""

from collections.abc import Iterable

from products.cohorts.backend.models.cohort import Cohort


def uncalculated_dynamic_cohort_ids(*, project_id: int, cohort_ids: Iterable[int]) -> set[int]:
    """The given cohorts that are dynamic and have never calculated.

    Cohorts resolve the way the audience expansion reads them: across the project, deleted ones included.
    """
    return set(
        Cohort.objects.filter(
            pk__in=set(cohort_ids), team__project_id=project_id, is_static=False, last_calculation__isnull=True
        ).values_list("pk", flat=True)
    )
