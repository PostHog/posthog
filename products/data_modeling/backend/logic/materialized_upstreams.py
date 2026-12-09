"""The materialized views a saved query's definition reads, for deciding whether its copy is stale."""

from collections.abc import Collection
from datetime import datetime

from pydantic.dataclasses import dataclass

from ..models.datawarehouse_saved_query import DataWarehouseSavedQuery


@dataclass(frozen=True)
class MaterializedUpstream:
    saved_query_id: str
    name: str
    definition: str | None
    query_updated_at: datetime | None
    last_run_at: datetime | None


def materialized_upstreams(
    team_id: int, names: Collection[str], *, exclude_saved_query_id: str
) -> list[MaterializedUpstream]:
    """The team's materialized, undeleted views called one of `names`, other than `exclude_saved_query_id`."""
    rows = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, name__in=names, is_materialized=True)
        .exclude(deleted=True)
        .exclude(id=exclude_saved_query_id)
        .values_list("id", "name", "query", "query_updated_at", "last_run_at")
    )
    return [
        MaterializedUpstream(
            saved_query_id=str(saved_query_id),
            name=name,
            definition=query.get("query") if isinstance(query, dict) and isinstance(query.get("query"), str) else None,
            query_updated_at=query_updated_at,
            last_run_at=last_run_at,
        )
        for saved_query_id, name, query, query_updated_at, last_run_at in rows
    ]
