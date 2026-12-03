from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema_field
from rest_framework import serializers

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.clickhouse.workload import Workload
from posthog.taxonomy.query_usage import (
    QUERY_USAGE_MAX_EXECUTION_SECONDS,
    QUERY_USAGE_SOCKET_TIMEOUT_SECONDS,
    QUERY_USAGE_UNAVAILABLE_ERRORS,
    DefinitionInclude,
)

if TYPE_CHECKING:
    from posthog.models import Team

EXAMPLE_VALUES_PER_PROPERTY = 3
# More than three, so that duplicate rows from unmerged parts cannot take the places of distinct values.
EXAMPLE_VALUE_CANDIDATES = 30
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

# property_values_distributed routes to the aggregated table on the aux cluster. Grouping by value would hold every
# distinct value of each key in memory, which a URL property on a large project does not fit in. `groupArraySorted`
# keeps only the smallest values of each key, so memory stays flat and the examples stay stable between requests.
SELECT_EXAMPLE_VALUES_SQL = """
SELECT
    property_key,
    arraySlice(arrayDistinct(groupArraySorted(%(candidates)s)(property_value)), 1, %(per_key)s)
FROM property_values_distributed
WHERE team_id = %(team_id)s
  AND property_type = 'event'
  AND property_key IN %(keys)s
  AND last_seen >= now() - INTERVAL 7 DAY
GROUP BY property_key
"""


def fetch_example_values(team: "Team", keys: Sequence[str]) -> dict[str, list[str]] | None:
    """Up to three values per event property key. Returns None when ClickHouse is too slow or busy to answer.

    The table cannot rank values by how often they occur, so the examples are the first values in sort order.
    """
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return {}
    try:
        with tags_context(
            product=Product.PRODUCT_ANALYTICS, feature=Feature.PROPERTY_DEFINITION_SCENE, team_id=team.pk
        ):
            rows = sync_execute(
                SELECT_EXAMPLE_VALUES_SQL,
                {
                    "team_id": team.pk,
                    "keys": unique_keys,
                    "candidates": EXAMPLE_VALUE_CANDIDATES,
                    "per_key": EXAMPLE_VALUES_PER_PROPERTY,
                },
                settings={"max_execution_time": QUERY_USAGE_MAX_EXECUTION_SECONDS},
                team_id=team.pk,
                workload=Workload.ONLINE,
                send_receive_timeout=QUERY_USAGE_SOCKET_TIMEOUT_SECONDS,
            )
    except QUERY_USAGE_UNAVAILABLE_ERRORS:
        return None
    examples: dict[str, list[str]] = {key: [] for key in unique_keys}
    for key, values in rows or []:
        if key in examples:
            examples[key] = list(values)
    return examples


class ExampleValuesFieldMixin(serializers.Serializer):
    example_values = serializers.SerializerMethodField(
        help_text=(
            "Up to three values recently seen for this event property, in sort order. Only computed on the list when "
            "the request passes `include=example_values`. Null when it doesn't, for other property types, for hidden "
            "or restricted properties, for users without access to query results, and when the values could not be "
            "loaded in time."
        )
    )

    @extend_schema_field(serializers.ListField(child=serializers.CharField(), allow_null=True))
    def get_example_values(self, instance: Any) -> list[str] | None:
        examples_by_name: dict[str, list[str]] | None = self.context.get(EXAMPLE_VALUES_CONTEXT_KEY)
        if examples_by_name is None:
            return None
        return examples_by_name.get(instance.name)
