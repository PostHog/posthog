from collections.abc import Iterable

from django.db.models import Q

from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import TEMP_PRECALCULATED_MARKER


def uncalculated_dynamic_cohort_ids(*, project_id: int, cohort_ids: Iterable[int]) -> set[int]:
    """The given cohorts that are dynamic and have no calculation the audience expansion reads members from.

    That is a cohort that never calculated, or last calculated at or before the date the expansion starts reading
    stored members from; the expansion rebuilds both from their conditions. Cohorts resolve the way the expansion
    reads them: across the project, deleted ones included.
    """
    return set(
        Cohort.objects.filter(
            Q(last_calculation__isnull=True) | Q(last_calculation__lte=TEMP_PRECALCULATED_MARKER),
            pk__in=set(cohort_ids),
            team__project_id=project_id,
            is_static=False,
        ).values_list("pk", flat=True)
    )
