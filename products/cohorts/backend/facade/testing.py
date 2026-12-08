"""Fixtures other products' tests use to set up cohorts, without importing the cohort model."""

from typing import Any

from ..models.cohort import Cohort


def create_cohort(
    *,
    team_id: int,
    name: str,
    groups: list[dict[str, Any]] | None = None,
    is_static: bool = False,
) -> int:
    return Cohort.objects.create(team_id=team_id, name=name, groups=groups or [], is_static=is_static).pk


def calculate_cohort_people(*, team_id: int, cohort_id: int) -> None:
    """Writes the cohort's current members to ClickHouse, as the first calculation would."""
    Cohort.objects.get(team_id=team_id, pk=cohort_id).calculate_people_ch(pending_version=0)


def add_static_cohort_members(*, team_id: int, cohort_id: int, distinct_ids: list[str]) -> None:
    Cohort.objects.get(team_id=team_id, pk=cohort_id).insert_users_by_list(distinct_ids)
