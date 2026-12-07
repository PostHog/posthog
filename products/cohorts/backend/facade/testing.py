from typing import Any

from products.cohorts.backend.models.cohort import Cohort


def create_cohort_for_test(
    *,
    team_id: int,
    name: str,
    filters: dict[str, Any],
    groups: list[dict[str, Any]] | None = None,
    deleted: bool = False,
) -> int:
    """Seed a cohort row as stored, without validation or a calculation, and return its id.

    `groups` holds the deprecated cohort format, which older cohorts still carry when `filters` is empty.
    """
    return Cohort.objects.create(team_id=team_id, name=name, filters=filters, groups=groups or [], deleted=deleted).id
