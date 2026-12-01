from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema_field
from rest_framework import serializers

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.workload import Workload
from posthog.errors import ClickHouseAtCapacity, ClickHouseQueryTimeOut
from posthog.taxonomy.query_usage import QUERY_USAGE_MAX_EXECUTION_SECONDS, DefinitionInclude

if TYPE_CHECKING:
    from posthog.models import Team

EXAMPLE_VALUES_PER_PROPERTY = 3
EXAMPLE_VALUES_CONTEXT_KEY = "example_values_by_name"

PROPERTY_INCLUDE_PARAMETER = OpenApiParameter(
    "include",
    OpenApiTypes.STR,
    location=OpenApiParameter.QUERY,
    required=False,
    many=True,
    enum=DefinitionInclude.values,
    description=(
        "Extra data to compute for each definition. `query_usage` adds how often queries used the definition in the "
        "last 30 days. `example_values` adds up to three values seen recently, for event properties on the list. "
        "Pass values as repeated or comma-separated parameters."
    ),
)

# property_values_distributed routes to the aggregated table on the aux cluster. Grouping drops the duplicate rows
# that unmerged parts still hold, and the order makes the three values stable between requests. Each shard can apply
# LIMIT BY on its own, so the caller still dedupes and cuts the merged rows.
SELECT_EXAMPLE_VALUES_SQL = """
SELECT property_key, property_value
FROM property_values_distributed
WHERE team_id = %(team_id)s
  AND property_type = 'event'
  AND property_key IN %(keys)s
GROUP BY property_key, property_value
ORDER BY property_key, property_value
LIMIT %(per_key)s BY property_key
"""


def fetch_example_values(team: "Team", keys: Sequence[str]) -> dict[str, list[str]] | None:
    """Up to three values per event property key. Returns None when ClickHouse is too slow or busy to answer.

    The table cannot rank values by how often they occur, so the examples are the first values in sort order.
    """
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return {}
    try:
        rows = sync_execute(
            SELECT_EXAMPLE_VALUES_SQL,
            {"team_id": team.pk, "keys": unique_keys, "per_key": EXAMPLE_VALUES_PER_PROPERTY},
            settings={"max_execution_time": QUERY_USAGE_MAX_EXECUTION_SECONDS},
            team_id=team.pk,
            workload=Workload.ONLINE,
        )
    except (ClickHouseQueryTimeOut, ClickHouseAtCapacity):
        return None
    values_by_key: dict[str, set[str]] = {key: set() for key in unique_keys}
    for key, value in rows or []:
        if key in values_by_key:
            values_by_key[key].add(value)
    # The first values across every shard are among the first values of some shard, so this cut is exact.
    return {key: sorted(values)[:EXAMPLE_VALUES_PER_PROPERTY] for key, values in values_by_key.items()}


class ExampleValuesFieldMixin(serializers.Serializer):
    example_values = serializers.SerializerMethodField(
        help_text=(
            "Up to three values recently seen for this event property, in sort order. Only computed on the list when "
            "the request passes `include=example_values`. Null when it doesn't, for other property types, for hidden "
            "or restricted properties, and when the values could not be loaded in time."
        )
    )

    @extend_schema_field(serializers.ListField(child=serializers.CharField(), allow_null=True))
    def get_example_values(self, instance: Any) -> list[str] | None:
        examples_by_name: dict[str, list[str]] | None = self.context.get(EXAMPLE_VALUES_CONTEXT_KEY)
        if examples_by_name is None:
            return None
        return examples_by_name.get(instance.name)
