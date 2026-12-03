import json
import uuid
import hashlib
import functools
import dataclasses
from collections.abc import Collection, Iterable
from contextlib import nullcontext
from typing import Any, Optional, Self, Union, cast

from django.core.cache import cache
from django.db import connections
from django.db.models import Field, Manager, QuerySet, TextChoices
from django.http import Http404
from django.shortcuts import get_object_or_404

from drf_spectacular.utils import OpenApiResponse, extend_schema_field
from opentelemetry import trace
from prometheus_client import Counter
from rest_framework import mixins, request, response, serializers, status, viewsets
from rest_framework.exceptions import ValidationError

from posthog.api.documentation import extend_schema
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import PrecountedLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.statement_timeout import statement_timeout
from posthog.api.tagged_item import (
    BULK_UPDATE_TAGS_MAX_TAGS,
    TAG_NAME_MAX_LENGTH,
    TaggedItemSerializerMixin,
    TaggedItemViewSetMixin,
)
from posthog.api.utils import action
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.constants import GROUP_TYPES_LIMIT
from posthog.dataclasses import frozen
from posthog.event_usage import report_user_action
from posthog.filters import TermSearchFilterBackend, term_search_filter_sql
from posthog.helpers.impersonation import is_impersonated
from posthog.hogql_queries.utils.event_usage import PROPERTY_USAGE_APP_SOURCE, property_usage_instance_id
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Detail, log_activity
from posthog.models.tagged_item_registry import content_type_for
from posthog.models.utils import UUIDT
from posthog.permissions import request_subject
from posthog.settings import EE_AVAILABLE
from posthog.taxonomy.definition_listing import (
    DEFINITION_LIST_STATEMENT_TIMEOUT_MS,
    DefinitionListTimedOut,
    definition_list_select_column,
    definition_read_db_alias,
)
from posthog.taxonomy.definition_search import search_plan
from posthog.taxonomy.property_examples import (
    EXAMPLE_VALUES_CONTEXT_KEY,
    PROPERTY_INCLUDE_PARAMETER,
    ExampleValuesFieldMixin,
    fetch_example_values,
)
from posthog.taxonomy.query_usage import (
    INCLUDE_PARAMETER,
    MAX_DEFINITIONS_FOR_USAGE_ORDERING,
    QUERY_USAGE_CONTEXT_KEY,
    DefinitionInclude,
    QueryUsage,
    QueryUsageFieldMixin,
    QueryUsageOrdering,
    QueryUsageUnavailable,
    UsedDefinition,
    fetch_query_usage_totals,
    plan_usage_page,
    query_usage_by_definition_id,
    requested_includes,
)
from posthog.taxonomy.taxonomy import (
    CORE_FILTER_DEFINITIONS_BY_GROUP,
    PROPERTY_NAME_ALIASES,
    PROPERTY_NAME_ALIASES_BY_TYPE,
    QUERY_DEPRECATED_EVENT_PROPERTIES,
)
from posthog.utils import relative_date_parse

from products.access_control.backend.facade import api as access_control_api
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.event_definitions.backend.facade.api import get_definition_metadata, lock_definition_for_delete
from products.event_definitions.backend.models import EventProperty, PropertyDefinition, PropertyDefinitionMetadata
from products.event_definitions.backend.models.property_definition import effective_project_id_expr

tracer = trace.get_tracer(__name__)

_METADATA_TABLE = PropertyDefinitionMetadata._meta.db_table

# list of all event properties defined in the taxonomy, that don't start with $
EXCLUDED_EVENT_CORE_PROPERTIES = [
    prop for prop in CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"].keys() if not prop.startswith("$")
]

PROPERTY_DEFINITION_TYPES = ["event", "person", "group", "session"]

PROPERTY_DEFINITIONS_TIMED_OUT_COUNTER = Counter(
    "property_definitions_list_timed_out_total",
    "Property definition list requests cancelled by the statement timeout.",
    labelnames=["property_type"],
)


class PropertyDefinitionsTimedOut(DefinitionListTimedOut):
    default_code = "property_definitions_timeout"
    default_detail = "Loading properties took too long. Try a narrower search, or try again in a moment."


@functools.cache
def property_definition_model(is_enterprise: bool) -> type[PropertyDefinition]:
    """The model the list query runs through, which the enterprise extension replaces."""
    if is_enterprise:
        from ee.models.property_definition import EnterprisePropertyDefinition

        return EnterprisePropertyDefinition
    return PropertyDefinition


def read_db_alias() -> str:
    return definition_read_db_alias(property_definition_model(EE_AVAILABLE))


class SeenTogetherQuerySerializer(serializers.Serializer):
    event_names: serializers.ListField = serializers.ListField(child=serializers.CharField(), required=True)
    property_name: serializers.CharField = serializers.CharField(required=True)


class PropertyDefinitionTypeName(TextChoices):
    # Values match the labels of PropertyDefinition.Type, which stores the type as an integer.
    EVENT = "event"
    PERSON = "person"
    GROUP = "group"
    SESSION = "session"


class PropertyDefinitionTypeSerializerMixin(serializers.Serializer):
    type = serializers.SerializerMethodField(
        help_text="Kind of property: an event, person, group or session property.",
    )
    group_type_index = serializers.SerializerMethodField(
        help_text="Group type index of a group property, null for every other type.",
    )

    @extend_schema_field(serializers.ChoiceField(choices=PropertyDefinitionTypeName.choices))
    def get_type(self, instance: PropertyDefinition) -> str:
        return PropertyDefinitionTypeName(PropertyDefinition.Type(instance.type).label).value

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_group_type_index(self, instance: PropertyDefinition) -> int | None:
        return instance.group_type_index if instance.type == PropertyDefinition.Type.GROUP else None


MAX_USAGE_METRICS_PROPERTIES = 100
USAGE_METRICS_CACHE_TTL_SECONDS = 24 * 60 * 60


@frozen
class _PropertyUsageKey:
    type: str
    name: str
    group_type_index: int | None = None

    @property
    def instance_id(self) -> str:
        return property_usage_instance_id(self.type, self.name, self.group_type_index)


def _usage_metrics_cache_key(team_id: int, key: _PropertyUsageKey) -> str:
    # Property names can contain characters that are invalid in cache keys; hash them.
    digest = hashlib.sha256(key.instance_id.encode()).hexdigest()[:32]
    return f"property_definition:usage_30d:{team_id}:{digest}"


def _fetch_property_usage(team: Team, keys: list[_PropertyUsageKey]) -> dict[_PropertyUsageKey, int]:
    tag_queries(product=Product.PRODUCT_ANALYTICS, feature=Feature.PROPERTY_DEFINITION_SCENE)
    instance_ids = {key.instance_id: key for key in keys}
    rows = sync_execute(
        """
        SELECT instance_id, sum(count)
        FROM app_metrics2
        WHERE team_id = %(team_id)s
          AND app_source = %(app_source)s
          AND metric_name = %(metric_name)s
          AND timestamp >= toDateTime64(%(after)s, 6)
          AND instance_id IN %(instance_ids)s
        GROUP BY instance_id
        """,
        {
            "team_id": team.pk,
            "app_source": PROPERTY_USAGE_APP_SOURCE,
            "metric_name": "viewed",
            "after": relative_date_parse("30d", team.timezone_info).strftime("%Y-%m-%dT%H:%M:%S"),
            "instance_ids": list(instance_ids),
        },
        team_id=team.pk,
    )
    counts = dict.fromkeys(keys, 0)
    for instance_id, total in rows or []:
        key = instance_ids.get(instance_id)
        if key is not None:
            counts[key] = int(total)
    return counts


class PropertyUsageEntrySerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=PropertyDefinitionTypeName.choices,
        default=PropertyDefinitionTypeName.EVENT,
        help_text="Property definition type the name belongs to.",
    )
    name = serializers.CharField(
        max_length=400,
        # Names are exact identities, so ` plan` and `plan` are different properties.
        trim_whitespace=False,
        help_text="Property name, for example `$current_url`.",
    )
    group_type_index = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        max_value=GROUP_TYPES_LIMIT - 1,
        help_text="Group type index of a group property. Required when `type` is `group`, otherwise omit it.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        group_type_index = attrs.get("group_type_index")
        if attrs["type"] == PropertyDefinitionTypeName.GROUP:
            if group_type_index is None:
                raise ValidationError({"group_type_index": "Group properties need a group type index."})
        elif group_type_index is not None:
            raise ValidationError({"group_type_index": "Only group properties take a group type index."})
        return attrs


class PropertyUsageMetricsRequestSerializer(serializers.Serializer):
    properties = PropertyUsageEntrySerializer(
        many=True,
        help_text=f"Properties to fetch 30-day query usage for, at most {MAX_USAGE_METRICS_PROPERTIES} per request.",
    )

    def validate_properties(self, value: list[dict]) -> list[dict]:
        if not value:
            raise ValidationError("Provide at least one property.")
        if len(value) > MAX_USAGE_METRICS_PROPERTIES:
            raise ValidationError(f"At most {MAX_USAGE_METRICS_PROPERTIES} properties per request.")
        return value


class PropertyUsageMetricsItemSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=PropertyDefinitionTypeName.choices,
        help_text="Property definition type the name belongs to.",
    )
    name = serializers.CharField(help_text="Property name.")
    group_type_index = serializers.IntegerField(
        allow_null=True,
        help_text="Group type index of a group property, null for other types.",
    )
    query_usage_30_day = serializers.IntegerField(
        help_text=(
            "Number of query executions in the last 30 days that referenced this property, "
            "including cached insight views."
        ),
    )


class PropertyUsageMetricsResponseSerializer(serializers.Serializer):
    results = PropertyUsageMetricsItemSerializer(
        many=True,
        help_text="One entry per requested property, in request order.",
    )


# Sent as JSON instead of duplicate parameters like event_names[] to work with the frontend's combineUrl
def parse_json_encoded_list(value: str) -> list[str]:
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        raise ValidationError("Must be a JSON-encoded list of strings")

    if not isinstance(decoded, list) or any(isinstance(item, list | dict) or item is None for item in decoded):
        raise ValidationError("Must be a JSON-encoded list of strings")

    return [str(item) for item in decoded]


def example_value_names(definitions: Iterable[PropertyDefinition], restricted_names: Collection[str]) -> list[str]:
    # A restriction on `customer.ssn` also covers `customer`, because an object property's values carry its children.
    return [
        definition.name
        for definition in definitions
        if definition.type == PropertyDefinition.Type.EVENT
        and not getattr(definition, "hidden", False)
        and not access_control_api.property_key_overlaps_restriction(definition.name, restricted_names)
    ]


class PropertyDefinitionQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        help_text="Searches properties by name",
        required=False,
        allow_blank=True,
    )

    type = serializers.ChoiceField(
        choices=PROPERTY_DEFINITION_TYPES,
        help_text="What property definitions to return",
        default="event",
    )
    group_type_index = serializers.IntegerField(
        help_text="What group type is the property for. Only should be set if `type=group`",
        required=False,
    )

    properties = serializers.CharField(
        help_text="Comma-separated list of properties to filter",
        required=False,
    )
    is_numerical = serializers.BooleanField(
        help_text="Whether to return only (or excluding) numerical property definitions",
        required=False,
        allow_null=True,
        default=None,
    )
    # :TODO: Move this under `type`
    is_feature_flag = serializers.BooleanField(
        help_text=(
            "Whether to return only (or excluding) feature flag properties ($feature/*). "
            "Flags are global, not per-event, so they can't be scoped by event_names/filter_by_event_names — "
            "pass is_feature_flag=true to list them all."
        ),
        required=False,
        allow_null=True,
        default=None,
    )
    event_names = serializers.CharField(
        help_text="If sent, response value will have `is_seen_on_filtered_events` populated. JSON-encoded",
        required=False,
    )
    filter_by_event_names = serializers.BooleanField(
        help_text=(
            "Whether to return only properties for events in `event_names`. "
            "Note: this event scoping does not apply to feature flag properties ($feature/*), which are "
            "global and not tracked per-event; to retrieve feature flags use is_feature_flag=true instead."
        ),
        required=False,
        allow_null=True,
        default=None,
    )
    excluded_properties = serializers.CharField(
        help_text="JSON-encoded list of excluded properties",
        required=False,
    )
    exclude_core_properties = serializers.BooleanField(
        help_text="Whether to exclude core properties",
        required=False,
        default=False,
    )

    exclude_hidden = serializers.BooleanField(
        help_text="Whether to exclude properties marked as hidden",
        required=False,
        default=False,
    )

    exclude_restricted = serializers.BooleanField(
        help_text="Whether to exclude properties that the current user does not have read access to via field-level access control",
        required=False,
        default=False,
    )

    verified = serializers.BooleanField(
        help_text="Filter by verified status. True returns only verified, false returns only unverified.",
        required=False,
        allow_null=True,
        default=None,
    )

    tags = serializers.CharField(
        help_text=(
            "JSON-encoded list of tag names, at most 100 names of up to 255 characters each. "
            "Keeps properties that carry any of them."
        ),
        required=False,
    )

    ordering = serializers.ChoiceField(
        choices=QueryUsageOrdering.choices,
        required=False,
        help_text=(
            "Sort by query usage in the last 30 days. `-query_usage` puts the most queried properties first and "
            "`query_usage` puts unqueried ones first. Ties sort by name. Both also set `query_usage` on each result. "
            f"Refused with a 400 when more than {MAX_DEFINITIONS_FOR_USAGE_ORDERING:,} properties have queries. "
            "Omit for the default order."
        ),
    )

    def validate_event_names(self, value: str) -> list[str]:
        return parse_json_encoded_list(value)

    def validate_excluded_properties(self, value: str) -> list[str]:
        return parse_json_encoded_list(value)

    def validate_tags(self, value: str) -> list[str]:
        tags = parse_json_encoded_list(value)
        # Tag writes are capped at these sizes, so a longer list or name can match nothing and only costs the query.
        if len(tags) > BULK_UPDATE_TAGS_MAX_TAGS:
            raise ValidationError(f"At most {BULK_UPDATE_TAGS_MAX_TAGS} tags")
        if any(len(tag) > TAG_NAME_MAX_LENGTH for tag in tags):
            raise ValidationError(f"Tag names are at most {TAG_NAME_MAX_LENGTH} characters")
        return tags

    def validate(self, attrs):
        type_ = attrs.get("type", "event")

        if type_ == "group" and attrs.get("group_type_index") is None:
            raise ValidationError("`group_type_index` must be set for `group` type")

        if type_ != "group" and attrs.get("group_type_index") is not None:
            raise ValidationError("`group_type_index` can only set for `group` type")

        if attrs.get("group_type_index") and not (0 <= attrs.get("group_type_index") < GROUP_TYPES_LIMIT):
            raise ValidationError("Invalid value for `group_type_index`")

        if type_ != "event" and attrs.get("event_names"):
            raise ValidationError("`event_names` can only be set for `event` type")

        return super().validate(attrs)


@dataclasses.dataclass(frozen=False)
class QueryContext:
    """
    The raw query is used to both query and count these results
    """

    project_id: int
    table: str
    property_definition_fields: str
    property_definition_table: str

    limit: Optional[int]
    offset: int

    should_join_event_property: bool = True
    name_filter: str = ""
    numerical_filter: str = ""
    search_query: str = ""
    event_property_filter: str = ""
    event_name_filter: str = ""
    is_feature_flag_filter: str = ""
    excluded_properties_filter: str = ""

    order_by_search_relevance: bool = False

    event_property_join_type: str = ""
    event_property_field: str = "NULL"

    # the event name filter is used with and without a posthog_eventproperty_table_join_alias qualifier
    event_name_join_filter: str = ""

    posthog_eventproperty_table_join_alias = "check_for_matching_event_property"

    params: dict = dataclasses.field(default_factory=dict)

    def __post_init__(self):
        # Add limit and offset to params for parameterized query execution
        self.params = {**self.params, "limit": self.limit, "offset": self.offset}

    def with_properties_to_filter(self, properties_to_filter: Optional[str]) -> Self:
        if properties_to_filter:
            return dataclasses.replace(
                self,
                name_filter="AND name = ANY(%(names)s)",
                params={**self.params, "names": properties_to_filter.split(",")},
            )
        else:
            return self

    def with_is_numerical_flag(self, is_numerical: Optional[str]) -> Self:
        if is_numerical:
            return dataclasses.replace(
                self,
                numerical_filter="AND is_numerical = true AND NOT name = ANY(ARRAY['distinct_id', 'timestamp'])",
            )
        else:
            return self

    def with_feature_flags(self, is_feature_flag: Optional[bool]) -> Self:
        if is_feature_flag is None:
            return self
        elif is_feature_flag:
            # Paired with property-defs-rs skip of $feature/* writes to eventproperty.
            # Do not revert without restoring those writes, or the flag picker empties.
            return dataclasses.replace(
                self,
                should_join_event_property=False,
                is_feature_flag_filter="AND (name LIKE %(is_feature_flag_like)s)",
                params={**self.params, "is_feature_flag_like": "$feature/%"},
            )
        elif not is_feature_flag:
            return dataclasses.replace(
                self,
                is_feature_flag_filter="AND (name NOT LIKE %(is_feature_flag_like)s)",
                params={**self.params, "is_feature_flag_like": "$feature/%"},
            )

    def with_type_filter(self, type: str, group_type_index: Optional[int]):
        if type == "event":
            return dataclasses.replace(
                self,
                params={
                    **self.params,
                    "type": PropertyDefinition.Type.EVENT,
                    "group_type_index": -1,
                },
            )
        elif type == "person":
            return dataclasses.replace(
                self,
                should_join_event_property=False,
                params={
                    **self.params,
                    "type": PropertyDefinition.Type.PERSON,
                    "group_type_index": -1,
                },
            )
        elif type == "group":
            return dataclasses.replace(
                self,
                should_join_event_property=False,
                params={
                    **self.params,
                    "type": PropertyDefinition.Type.GROUP,
                    "group_type_index": group_type_index,
                },
            )
        elif type == "session":
            return dataclasses.replace(
                self,
                should_join_event_property=False,
                params={
                    **self.params,
                    "type": PropertyDefinition.Type.SESSION,
                    "group_type_index": -1,
                },
            )

    def with_event_property_filter(
        self, event_names: Optional[list[str]], filter_by_event_names: Optional[bool]
    ) -> Self:
        event_property_filter = ""
        event_name_filter = ""
        event_property_field = "NULL"
        event_name_join_filter = ""

        if event_names and self.should_join_event_property:
            event_property_field = f"{self.posthog_eventproperty_table_join_alias}.property IS NOT NULL"
            event_name_join_filter = "AND event = ANY(%(event_names)s)"

        return dataclasses.replace(
            self,
            event_property_filter=event_property_filter,
            event_property_field=event_property_field,
            event_name_join_filter=event_name_join_filter,
            event_name_filter=event_name_filter,
            event_property_join_type="INNER JOIN" if filter_by_event_names else "LEFT JOIN",
            params={**self.params, "event_names": event_names or []},
        )

    def with_search(self, search_query: str, search_kwargs: dict, order_by_search_relevance: bool = False) -> Self:
        return dataclasses.replace(
            self,
            search_query=search_query,
            order_by_search_relevance=order_by_search_relevance,
            params={**self.params, "project_id": self.project_id, **search_kwargs},
        )

    def with_excluded_properties(self, excluded_properties: Optional[list[str]]) -> Self:
        excluded_list = list(set(excluded_properties)) if excluded_properties else []

        return dataclasses.replace(
            self,
            excluded_properties_filter=(
                f"AND NOT {self.property_definition_table}.name = ANY(%(excluded_properties)s)"
                if len(excluded_list) > 0
                else ""
            ),
            params={
                **self.params,
                "excluded_properties": excluded_list,
            },
        )

    def with_excluded_core_properties(self, exclude_core_properties: bool, type: str) -> Self:
        if type == "event" and not exclude_core_properties:
            # exclude always excluded event properties
            return dataclasses.replace(
                self,
                excluded_properties_filter=(
                    self.excluded_properties_filter
                    + f"AND NOT {self.property_definition_table}.name = ANY(%(excluded_core_properties)s)"
                ),
                params={**self.params, "excluded_core_properties": list(ALWAYS_EXCLUDED_EVENT_PROPERTIES)},
            )
        elif type == "event" and exclude_core_properties:
            # exclude all properties starting with $ and other event properties defined in the taxonomy
            return dataclasses.replace(
                self,
                excluded_properties_filter=(
                    self.excluded_properties_filter
                    + f"AND NOT {self.property_definition_table}.name LIKE '$%%' AND NOT {self.property_definition_table}.name = ANY(%(excluded_core_properties)s)"
                ),
                params={
                    **self.params,
                    "excluded_core_properties": EXCLUDED_EVENT_CORE_PROPERTIES,
                },
            )
        return self

    def with_verified_filter(self, verified: Optional[bool], use_enterprise_taxonomy: bool) -> Self:
        if verified is not None and use_enterprise_taxonomy:
            if verified:
                verified_filter = f" AND {_METADATA_TABLE}.verified = true"
            else:
                verified_filter = f" AND ({_METADATA_TABLE}.verified IS NULL OR {_METADATA_TABLE}.verified = false)"
            return dataclasses.replace(
                self,
                excluded_properties_filter=(
                    self.excluded_properties_filter + verified_filter
                    if self.excluded_properties_filter
                    else verified_filter
                ),
            )
        return self

    def with_hidden_filter(self, exclude_hidden: bool, use_enterprise_taxonomy: bool) -> Self:
        if exclude_hidden and use_enterprise_taxonomy:
            hidden_filter = f" AND ({_METADATA_TABLE}.hidden IS NULL OR {_METADATA_TABLE}.hidden = false)"
            return dataclasses.replace(
                self,
                excluded_properties_filter=(
                    self.excluded_properties_filter + hidden_filter
                    if self.excluded_properties_filter
                    else hidden_filter
                ),
            )
        return self

    def with_tags_filter(self, tags: list[str] | None) -> Self:
        if not tags:
            return self
        # EXISTS, not a join, keeps one row per definition, so the page stays a page and the count stays a count.
        tags_filter = (
            " AND EXISTS (SELECT 1 FROM posthog_taggeditem"
            " JOIN posthog_tag ON posthog_tag.id = posthog_taggeditem.tag_id"
            " WHERE posthog_taggeditem.content_type_id = %(tagged_content_type_id)s"
            f" AND posthog_taggeditem.object_uuid = {self.property_definition_table}.id"
            " AND posthog_tag.name = ANY(%(tags)s))"
        )
        return dataclasses.replace(
            self,
            excluded_properties_filter=self.excluded_properties_filter + tags_filter,
            params={
                **self.params,
                "tags": tags,
                "tagged_content_type_id": content_type_for(PropertyDefinition).id,
            },
        )

    def with_restricted_filter(self, restricted_property_names: set[str]) -> Self:
        if not restricted_property_names:
            return self
        restricted_filter = f" AND NOT {self.property_definition_table}.name = ANY(%(restricted_properties)s)"
        return dataclasses.replace(
            self,
            excluded_properties_filter=(
                self.excluded_properties_filter + restricted_filter
                if self.excluded_properties_filter
                else restricted_filter
            ),
            params={
                **self.params,
                "restricted_properties": list(restricted_property_names),
            },
        )

    def _select_rows_sql(self) -> str:
        return f"SELECT {self.property_definition_fields}, {self.event_property_field} AS is_seen_on_filtered_events"

    def _from_filtered_sql(self) -> str:
        """The FROM and WHERE clauses that every list statement shares, so all of them see the same rows."""
        return f"""
            FROM {self.table}
            {self._join_on_event_property()}
            WHERE coalesce({self.property_definition_table}.project_id, {self.property_definition_table}.team_id) = %(project_id)s
              AND type = %(type)s
              AND coalesce(group_type_index, -1) = %(group_type_index)s
              {self.excluded_properties_filter}
             {self.name_filter} {self.numerical_filter} {self.search_query} {self.event_property_filter} {self.is_feature_flag_filter}
             {self.event_name_filter}
            """

    def as_sql(self, order_by_verified: bool) -> str:
        verified_ordering = f"{_METADATA_TABLE}.verified DESC NULLS LAST," if order_by_verified else ""
        length_ordering = (
            f"length({self.property_definition_table}.name) ASC," if self.order_by_search_relevance else ""
        )
        return f"""
            {self._select_rows_sql()}
            {self._from_filtered_sql()}
            ORDER BY is_seen_on_filtered_events DESC, {length_ordering} {verified_ordering} {self.property_definition_table}.name ASC
            LIMIT %(limit)s OFFSET %(offset)s
            """

    def as_count_sql(self) -> str:
        return f"""
            SELECT count(*) as full_count
            {self._from_filtered_sql()}
            """

    def with_query_usage(self, used_names: list[str]) -> Self:
        return dataclasses.replace(self, params={**self.params, "query_usage_names": used_names})

    def as_used_rows_sql(self) -> str:
        """The id and name of each matching definition that has queries, for the sort in Python."""
        return f"""
            SELECT {self.property_definition_table}.id, {self.property_definition_table}.name
            {self._from_filtered_sql()}
              AND {self.property_definition_table}.name = ANY(%(query_usage_names)s)
            """

    def as_unused_page_sql(self) -> str:
        # NOT EXISTS over unnest() runs as a hash anti-join. `NOT (name = ANY(...))` compares every row against the
        # whole array, which is much slower on large projects.
        return f"""
            {self._select_rows_sql()}
            {self._from_filtered_sql()}
              AND NOT EXISTS (
                SELECT 1 FROM unnest(%(query_usage_names)s::text[]) AS used_property(name)
                WHERE used_property.name = {self.property_definition_table}.name
              )
            ORDER BY {self.property_definition_table}.name ASC, {self.property_definition_table}.id ASC
            LIMIT %(query_usage_limit)s OFFSET %(query_usage_offset)s
            """

    def as_rows_by_id_sql(self) -> str:
        return f"""
            {self._select_rows_sql()}
            {self._from_filtered_sql()}
              AND {self.property_definition_table}.id = ANY(%(query_usage_ids)s::uuid[])
            """

    def _join_on_event_property(self):
        return (
            f"""
            {self.event_property_join_type} (
                SELECT DISTINCT property
                FROM posthog_eventproperty
                WHERE coalesce(project_id, team_id) = %(project_id)s {self.event_name_join_filter}
            ) {self.posthog_eventproperty_table_join_alias}
            ON {self.posthog_eventproperty_table_join_alias}.property = name
            """
            if self.should_join_event_property
            else ""
        )


def add_name_alias_to_search_query(search_term: str, prop_type: str = "event"):
    if not search_term:
        return ""

    normalised_search_term = search_term.lower()
    search_words = normalised_search_term.split()

    aliases = PROPERTY_NAME_ALIASES_BY_TYPE.get(prop_type, PROPERTY_NAME_ALIASES)

    entries = [f"'{key}'" for (key, value) in aliases.items() if all(word in value.lower() for word in search_words)]

    if not entries:
        return ""
    return f"""OR name = ANY(ARRAY[{", ".join(entries)}])"""


# Event properties generated by ingestion we don't want to show to users
ALWAYS_EXCLUDED_EVENT_PROPERTIES = set(
    [
        # distinct_id is set in properties by some libraries, but not consistently, so we shouldn't allow users to filter on it
        "distinct_id",
        # posthog-js used to send it on events and shouldn't have, now it confuses users
        "$initial_referrer",
        "$initial_referring_domain",
        # Group Analytics
        "$groups",
        "$group_type",
        "$group_key",
        "$group_set",
    ]
    + list(QUERY_DEPRECATED_EVENT_PROPERTIES)
    + [f"$group_{i}" for i in range(GROUP_TYPES_LIMIT)]
    # The $session_entry_X event properties should never be used, the corresponding session property should be used instead.
    # These were added as a workaround for the CDP not supporting true session properties yet.
    + [
        prop
        for prop in CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"].keys()
        if prop.startswith("$session_entry_")
    ]
)


class PropertyDefinitionSerializer(
    PropertyDefinitionTypeSerializerMixin,
    QueryUsageFieldMixin,
    ExampleValuesFieldMixin,
    TaggedItemSerializerMixin,
    serializers.ModelSerializer,
):
    warehouse_origin = serializers.JSONField(
        read_only=True,
        help_text=(
            "Provenance for a person property populated from a data warehouse source "
            "(source/table/column/last synced), or null. Read-only."
        ),
    )

    class Meta:
        model = PropertyDefinition
        fields = (
            "id",
            "name",
            "is_numerical",
            "property_type",
            "tags",
            # This is a calculated property, set when property has been seen with the provided `event_names` query param events. NULL if no `event_names` provided
            "is_seen_on_filtered_events",
            "warehouse_origin",
            "type",
            "group_type_index",
            "query_usage",
            "example_values",
        )

    def validate(self, data):
        validated_data = super().validate(data)

        if "hidden" in validated_data and "verified" in validated_data:
            if validated_data["hidden"] and validated_data["verified"]:
                raise serializers.ValidationError("A property cannot be both hidden and verified")

        return validated_data

    def update(self, property_definition: PropertyDefinition, validated_data: dict):
        # If setting hidden=True, ensure verified becomes false
        if validated_data.get("hidden", False):
            validated_data["verified"] = False
        # If setting verified=True, ensure hidden becomes false
        elif validated_data.get("verified", False):
            validated_data["hidden"] = False

        changed_fields = {
            k: v
            for k, v in validated_data.items()
            if validated_data.get(k) != getattr(property_definition, k, None if k != "tags" else [])
        }
        # free users can update property type but no other properties on property definitions
        if set(changed_fields) == {"property_type"}:
            if changed_fields["property_type"] == "Numeric":
                changed_fields["is_numerical"] = True
            else:
                changed_fields["is_numerical"] = False

            return super().update(property_definition, changed_fields)
        else:
            return super().update(property_definition, validated_data)


@extend_schema(extensions={"x-product": "core"})
class PropertyDefinitionViewSet(
    TeamAndOrgViewSetMixin,
    TaggedItemViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "property_definition"
    serializer_class = PropertyDefinitionSerializer
    lookup_field = "id"
    filter_backends = [TermSearchFilterBackend]
    ordering = "name"
    search_fields = ["name"]
    pagination_class = PrecountedLimitOffsetPagination
    queryset = PropertyDefinition.objects.all()

    @staticmethod
    def _build_virtual_properties(group: str) -> list[dict]:
        return [
            {
                "id": "$builtin_" + key,
                "name": key,
                "description": val.get("description", ""),
                "is_numerical": val["type"] == "Numeric",
                "property_type": val["type"],
                "tags": val.get("tags", []),
                "is_seen_on_filtered_events": True,
                "verified": False,
                "hidden": False,
                "virtual": True,
            }
            for (key, val) in CORE_FILTER_DEFINITIONS_BY_GROUP[group].items()
            if val.get("virtual", False)
        ]

    _BUILTIN_VIRTUAL_PERSON_PROPERTIES = _build_virtual_properties("person_properties")
    _BUILTIN_VIRTUAL_EVENT_PROPERTIES = _build_virtual_properties("event_properties")
    _BUILTIN_VIRTUAL_GROUP_PROPERTIES = _build_virtual_properties("groups")

    def dangerously_get_queryset(self):
        with tracer.start_as_current_span("property_definitions_get_queryset") as span:
            span.set_attribute("team_id", self.team_id)

            queryset: Union[QuerySet[PropertyDefinition], Manager[PropertyDefinition]] = (
                PropertyDefinition.objects.all()
            )
            property_definition_fields = ", ".join(
                [
                    f'posthog_propertydefinition."{f.column}"'
                    for f in PropertyDefinition._meta.get_fields()
                    if isinstance(f, Field) and f.column is not None
                ]
            )

            order_by_verified = False
            if EE_AVAILABLE:
                enterprise_model = property_definition_model(EE_AVAILABLE)

                # Prevent fetching deprecated `tags` field. Tags are separately fetched in TaggedItemSerializerMixin
                property_definition_fields = ", ".join(
                    [
                        definition_list_select_column(f, PropertyDefinition, _METADATA_TABLE)
                        for f in enterprise_model._meta.get_fields()
                        if isinstance(f, Field) and f.column is not None and f.column not in ["deprecated_tags", "tags"]
                    ]
                )

                queryset = enterprise_model.objects

                order_by_verified = True

            span.set_attribute("ee_available", EE_AVAILABLE)

            assert isinstance(self.paginator, PrecountedLimitOffsetPagination)
            limit = self.paginator.get_limit(self.request)
            offset = self.paginator.get_offset(self.request)

            query = PropertyDefinitionQuerySerializer(data=self.request.query_params)
            query.is_valid(raise_exception=True)

            prop_type = query.validated_data.get("type")
            search = query.validated_data.get("search")
            event_names = query.validated_data.get("event_names")
            filter_by_event_names = query.validated_data.get("filter_by_event_names")

            span.set_attribute("property_type", prop_type or "")
            span.set_attribute("has_search", search is not None and search != "")
            span.set_attribute("event_names_count", len(event_names or []))
            span.set_attribute("filter_by_event_names", bool(filter_by_event_names))
            span.set_attribute("limit", limit or 0)
            span.set_attribute("offset", offset or 0)

            plan = search_plan("posthog_propertydefinition", self.project_id, read_db_alias()) if search else None
            search_extra = add_name_alias_to_search_query(search, prop_type)
            search_query, search_kwargs = term_search_filter_sql(
                self.search_fields, search, search_extra, avoid_trigram_index=plan == "project_scan"
            )

            query_context = (
                QueryContext(
                    project_id=self.project_id,
                    table=(
                        f"posthog_propertydefinition LEFT JOIN {_METADATA_TABLE}"
                        f" ON {_METADATA_TABLE}.property_definition_id = posthog_propertydefinition.id"
                        if EE_AVAILABLE
                        else "posthog_propertydefinition"
                    ),
                    property_definition_fields=property_definition_fields,
                    property_definition_table="posthog_propertydefinition",
                    limit=limit,
                    offset=offset,
                )
                .with_type_filter(
                    prop_type,
                    query.validated_data.get("group_type_index"),
                )
                .with_properties_to_filter(query.validated_data.get("properties"))
                .with_is_numerical_flag(query.validated_data.get("is_numerical"))
                .with_feature_flags(query.validated_data.get("is_feature_flag"))
                .with_event_property_filter(
                    event_names=event_names,
                    filter_by_event_names=filter_by_event_names,
                )
                .with_search(
                    search_query,
                    search_kwargs,
                    order_by_search_relevance=bool(search and search.strip()),
                )
                .with_excluded_properties(query.validated_data.get("excluded_properties"))
                .with_excluded_core_properties(
                    query.validated_data.get("exclude_core_properties", False),
                    type=prop_type,
                )
                .with_hidden_filter(
                    query.validated_data.get("exclude_hidden", False), use_enterprise_taxonomy=EE_AVAILABLE
                )
                .with_restricted_filter(
                    self._get_restricted_property_names(prop_type)
                    if query.validated_data.get("exclude_restricted", False)
                    else set()
                )
                .with_verified_filter(query.validated_data.get("verified"), use_enterprise_taxonomy=EE_AVAILABLE)
                .with_tags_filter(query.validated_data.get("tags"))
            )

            span.set_attribute("joins_event_property", query_context.should_join_event_property)

            with tracer.start_as_current_span("property_definitions_count_query") as count_span:
                with connections[read_db_alias()].cursor() as cursor:
                    cursor.execute(query_context.as_count_sql(), query_context.params)
                    full_count = cursor.fetchone()[0]
                count_span.set_attribute("full_count", full_count)

            self.paginator.set_count(full_count)
            span.set_attribute("full_count", full_count)

            # A detail request reaches this queryset too, and it has no page to sort.
            ordering = query.validated_data.get("ordering") if self.action == "list" else None
            span.set_attribute("ordering", ordering or "")
            if ordering:
                return self._usage_ordered_page(
                    queryset,
                    query_context,
                    ordering=QueryUsageOrdering(ordering),
                    usage_instance_id_prefix=property_usage_instance_id(
                        prop_type, "", query.validated_data.get("group_type_index")
                    ),
                    full_count=full_count,
                    offset=offset or 0,
                    limit=limit if limit is not None else full_count,
                )

            # nosemgrep: python.django.security.audit.custom-expression-as-sql.custom-expression-as-sql (all user input goes through query_context.params)
            return queryset.raw(query_context.as_sql(order_by_verified), params=query_context.params)

    def _usage_ordered_page(
        self,
        queryset: Union[QuerySet[PropertyDefinition], Manager[PropertyDefinition]],
        query_context: QueryContext,
        *,
        ordering: QueryUsageOrdering,
        usage_instance_id_prefix: str,
        full_count: int,
        offset: int,
        limit: int,
    ) -> list[PropertyDefinition]:
        """One page of the list sorted by query usage. Every statement applies the same filters as the count."""
        totals = fetch_query_usage_totals(self.team, PROPERTY_USAGE_APP_SOURCE, usage_instance_id_prefix)
        if totals is None:
            raise QueryUsageUnavailable()
        usage_by_name = {
            instance_id.removeprefix(usage_instance_id_prefix): total for instance_id, total in totals.items()
        }
        query_context = query_context.with_query_usage(list(usage_by_name))

        used: list[UsedDefinition] = []
        if usage_by_name:
            with connections[read_db_alias()].cursor() as cursor:
                cursor.execute(query_context.as_used_rows_sql(), query_context.params)
                used = [
                    UsedDefinition(id=uuid.UUID(str(row_id)), name=name, count=usage_by_name[name])
                    for row_id, name in cursor.fetchall()
                ]
        plan = plan_usage_page(ordering, used, full_count, offset, limit)

        used_rows: list[PropertyDefinition] = []
        if plan.used:
            # nosemgrep: python.django.security.audit.custom-expression-as-sql.custom-expression-as-sql (all user input goes through query_context.params)
            fetched = queryset.raw(
                query_context.as_rows_by_id_sql(),
                params={**query_context.params, "query_usage_ids": [str(row.id) for row in plan.used]},
            )
            by_id = {definition.id: definition for definition in fetched}
            used_rows = [by_id[row.id] for row in plan.used if row.id in by_id]

        unused_rows: list[PropertyDefinition] = []
        if plan.unused_limit:
            # nosemgrep: python.django.security.audit.custom-expression-as-sql.custom-expression-as-sql (all user input goes through query_context.params)
            unused_rows = list(
                queryset.raw(
                    query_context.as_unused_page_sql(),
                    params={
                        **query_context.params,
                        "query_usage_limit": plan.unused_limit,
                        "query_usage_offset": plan.unused_offset,
                    },
                )
            )
        return unused_rows + used_rows if plan.unused_first else used_rows + unused_rows

    def filter_queryset(self, queryset: Any) -> Any:
        if isinstance(queryset, list):
            # A page sorted by query usage. Its statements already applied the filters and the paging.
            return queryset
        return super().filter_queryset(queryset)

    def dangerously_get_required_scopes(self, request: request.Request, view: Any) -> list[str] | None:
        # Example values are captured event data, which every other read of property values gates behind
        # query:read. The result replaces the default scope, so both are listed.
        if getattr(view, "action", None) == "list" and DefinitionInclude.EXAMPLE_VALUES in requested_includes(request):
            return ["property_definition:read", "query:read"]
        return None

    def get_serializer(self, *args: Any, **kwargs: Any) -> serializers.BaseSerializer:
        serializer = super().get_serializer(*args, **kwargs)
        if not args:
            return serializer
        definitions = list(args[0]) if kwargs.get("many") else [args[0]]
        if self._wants_query_usage():
            serializer.context[QUERY_USAGE_CONTEXT_KEY] = self._query_usage_by_id(
                definitions, with_previous=self.action == "retrieve"
            )
        if self.action == "list" and DefinitionInclude.EXAMPLE_VALUES in requested_includes(self.request):
            examples = self._example_values_by_name(definitions)
            if examples is not None:
                serializer.context[EXAMPLE_VALUES_CONTEXT_KEY] = examples
        return serializer

    def _example_values_by_name(self, definitions: list[PropertyDefinition]) -> dict[str, list[str]] | None:
        # Session users carry no scopes, so the query:read scope in dangerously_get_required_scopes misses them, and
        # AccessControlPermission checks only the property_definition resource. A member denied query access
        # must not read captured values here either. The list still loads, without the examples.
        if not authorization.check(
            resource=Resource(type=ResourceType.QUERY, project_id=self.team.pk),
            action=Action.VIEW,
            subject=request_subject(self.request),
        ):
            return None
        names = example_value_names(definitions, self._get_restricted_property_names("event"))
        return fetch_example_values(self.team, names)

    def _wants_query_usage(self) -> bool:
        if self.action not in ("list", "retrieve"):
            return False
        if self.action == "list" and self.request.query_params.get("ordering") in QueryUsageOrdering.values:
            return True
        return DefinitionInclude.QUERY_USAGE in requested_includes(self.request)

    def _query_usage_by_id(
        self, definitions: list[PropertyDefinition], *, with_previous: bool
    ) -> dict[str, QueryUsage]:
        instance_ids: dict[str, str] = {}
        for definition in definitions:
            is_group = definition.type == PropertyDefinition.Type.GROUP
            if is_group and definition.group_type_index is None:
                continue
            instance_ids[str(definition.id)] = property_usage_instance_id(
                PropertyDefinition.Type(definition.type).label,
                definition.name,
                definition.group_type_index if is_group else None,
            )
        return query_usage_by_definition_id(
            self.team, PROPERTY_USAGE_APP_SOURCE, instance_ids, with_previous=with_previous
        )

    def get_serializer_class(self) -> type[serializers.ModelSerializer]:
        serializer_class: type[serializers.ModelSerializer] = self.serializer_class
        if EE_AVAILABLE:
            from ee.api.ee_property_definition import EnterprisePropertyDefinitionSerializer

            serializer_class = EnterprisePropertyDefinitionSerializer
        return serializer_class

    def _get_restricted_property_names(self, prop_type: str) -> set[str]:
        """Returns the set of property names that are restricted for the current user and property type."""
        from products.access_control.backend.property_access_control import get_restricted_property_names

        type_map = {
            "event": PropertyDefinition.Type.EVENT,
            "person": PropertyDefinition.Type.PERSON,
            "group": PropertyDefinition.Type.GROUP,
            "session": PropertyDefinition.Type.SESSION,
        }
        pd_type = type_map.get(prop_type)
        if pd_type is None:
            return set()
        user = self.request.user if self.request.user.is_authenticated else None
        return get_restricted_property_names(team_id=self.team_id, user=user, property_type=pd_type)

    def safely_get_object(self, queryset: QuerySet) -> PropertyDefinition:
        id = self.kwargs["id"]
        # A non-UUID lookup (e.g. the literal "undefined" from a link built without a saved
        # definition id) would raise a ValueError deep in the ORM and surface as a 500. Return a
        # clean 404 instead.
        try:
            uuid.UUID(str(id))
        except ValueError:
            raise Http404("Property definition not found.")
        non_enterprise_property = get_object_or_404(
            PropertyDefinition.objects.alias(effective_project_id=effective_project_id_expr()),
            id=id,
            effective_project_id=self.project_id,
        )
        if not EE_AVAILABLE or self.action == "destroy":
            return non_enterprise_property

        from ee.models.property_definition import EnterprisePropertyDefinition

        metadata = get_definition_metadata("property", [non_enterprise_property.id]).get(
            str(non_enterprise_property.id)
        )
        return EnterprisePropertyDefinition.from_metadata(non_enterprise_property, metadata)

    @extend_schema(parameters=[PropertyDefinitionQuerySerializer, PROPERTY_INCLUDE_PARAMETER])
    def list(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        event_type = request.query_params.get("type", "event")

        # `event_type` is raw query input, so clamp it to the known set rather than letting a
        # caller mint unbounded Prometheus label values.
        property_type = event_type if event_type in PROPERTY_DEFINITION_TYPES else "unknown"
        with statement_timeout(
            read_db_alias(),
            DEFINITION_LIST_STATEMENT_TIMEOUT_MS,
            PropertyDefinitionsTimedOut,
            PROPERTY_DEFINITIONS_TIMED_OUT_COUNTER.labels(property_type=property_type),
        ):
            response = super().list(request, *args, **kwargs)

        # Inject virtual event/person/group properties to the end of the results
        if event_type in ["event", "person", "group"]:
            paginator = self.paginator
            assert isinstance(paginator, PrecountedLimitOffsetPagination)

            query = PropertyDefinitionQuerySerializer(data=request.query_params)
            query.is_valid(raise_exception=True)

            if event_type == "event":
                virtual_properties = self._BUILTIN_VIRTUAL_EVENT_PROPERTIES
            elif event_type == "person":
                virtual_properties = self._BUILTIN_VIRTUAL_PERSON_PROPERTIES
            else:
                virtual_properties = self._BUILTIN_VIRTUAL_GROUP_PROPERTIES

            restricted_virtual = (
                self._get_restricted_property_names(event_type)
                if query.validated_data.get("exclude_restricted", False)
                else set()
            )
            matching_virtual_props = [
                p for p in virtual_properties if self._filter_virtual_property(p, query, restricted_virtual)
            ]

            db_count = response.data["count"]
            page_end_index = (paginator.offset or 0) + len(response.data["results"])
            is_last_page = page_end_index >= db_count

            # Add virtual properties to the end of the results
            # Technically, this means that the last page can be longer than the others, but as the number of virtual properties is small, this is acceptable
            if is_last_page:
                response.data["results"].extend(matching_virtual_props)

            response.data["count"] = db_count + len(matching_virtual_props)

        return response

    @extend_schema(parameters=[INCLUDE_PARAMETER])
    def retrieve(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        return super().retrieve(request, *args, **kwargs)

    def _filter_virtual_property(
        self,
        prop: dict,
        q: PropertyDefinitionQuerySerializer,
        restricted: set[str] | None = None,
    ) -> bool:
        # Reimplement filtering logic in python for virtual properties
        v = q.validated_data

        # Virtual properties exist for events, persons, and groups
        if v.get("type") not in ["event", "person", "group"]:
            return False

        # Virtual properties carry no tags
        if v.get("tags"):
            return False

        # explicit name filter  (?properties=a,b,c)
        names = set(v.get("properties", "").split(",")) if v.get("properties") else None
        if names and prop["name"] not in names:
            return False

        # is_numerical flag
        is_num = v.get("is_numerical")
        if is_num is True and not prop["is_numerical"]:
            return False
        if is_num is False and prop["is_numerical"]:
            return False

        # exclusion lists
        excluded = set(v["excluded_properties"]) if v.get("excluded_properties") else set()
        if v.get("exclude_core_properties", False):
            excluded |= set(EXCLUDED_EVENT_CORE_PROPERTIES)
        if prop["name"] in excluded:
            return False

        # text search / aliases
        search = (v.get("search") or "").strip().lower()
        if search:
            words = search.split()
            if not all(w in prop["name"].lower() for w in words):
                # fall back to alias match
                aliases = PROPERTY_NAME_ALIASES_BY_TYPE.get(v.get("type", "event"), PROPERTY_NAME_ALIASES)
                alias = aliases.get(prop["name"])
                if not (alias and all(w in alias.lower() for w in words)):
                    return False

        # hidden filter
        if v.get("exclude_hidden", False) and prop.get("hidden", False):
            return False

        # field-level access control filter
        if v.get("exclude_restricted", False) and restricted and prop["name"] in restricted:
            return False

        # verified filter — virtual properties don't participate in the
        # enterprise verification system, so exclude them whenever the
        # caller explicitly filters by verified status.
        if v.get("verified") is not None:
            return False

        # virtual feature flag filter (not supported anywhere yet but add the logic and tests anyway for completeness)
        if v.get("is_feature_flag") is not None:
            if v["is_feature_flag"]:
                return prop["name"].startswith("$feature/")
            else:
                return not prop["name"].startswith("$feature/")

        return True

    @action(methods=["GET"], detail=False, required_scopes=["property_definition:read"])
    def seen_together(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        """
        Allows a caller to provide a list of event names and a single property name
        Returns a map of the event names to a boolean representing whether that property has ever been seen with that event_name
        """

        serializer = SeenTogetherQuerySerializer(data=request.GET)
        serializer.is_valid(raise_exception=True)

        event_names = serializer.validated_data["event_names"]
        matches = EventProperty.objects.alias(effective_project_id=effective_project_id_expr()).filter(
            effective_project_id=self.project_id,
            event__in=event_names,
            property=serializer.validated_data["property_name"],
        )

        # Single aggregated query instead of one EXISTS per event name — avoids an N+1
        # pattern against posthog_eventproperty that can exceed gateway timeouts on
        # projects with large event-property tables and multi-event filters.
        seen_events = set(matches.values_list("event", flat=True).distinct())
        results = {event_name: event_name in seen_events for event_name in event_names}

        return response.Response(results)

    @validated_request(
        request_serializer=PropertyUsageMetricsRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=PropertyUsageMetricsResponseSerializer,
                description="30-day query usage per requested property.",
            )
        },
        summary="30-day query usage for a set of properties",
        description=(
            "Returns how many query executions referenced each property in the last 30 days, "
            "including cached insight views. Batched: send up to "
            f"{MAX_USAGE_METRICS_PROPERTIES} properties at once. Counts are cached for 24 hours."
        ),
    )
    @action(methods=["POST"], detail=False, required_scopes=["property_definition:read"], url_path="usage_metrics")
    def usage_metrics(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> response.Response:
        keys = [
            _PropertyUsageKey(type=entry["type"], name=entry["name"], group_type_index=entry.get("group_type_index"))
            for entry in request.validated_data["properties"]
        ]

        cache_keys = {key: _usage_metrics_cache_key(self.team_id, key) for key in set(keys)}
        cached = cache.get_many(list(cache_keys.values()))
        counts: dict[_PropertyUsageKey, int] = {}
        missing: list[_PropertyUsageKey] = []
        for key, cache_key in cache_keys.items():
            if cache_key in cached:
                counts[key] = cached[cache_key]
            else:
                missing.append(key)

        if missing:
            counts.update(_fetch_property_usage(self.team, missing))
            cache.set_many(
                {cache_keys[key]: counts[key] for key in missing},
                timeout=USAGE_METRICS_CACHE_TTL_SECONDS,
            )

        results = [
            {
                "type": key.type,
                "name": key.name,
                "group_type_index": key.group_type_index,
                "query_usage_30_day": counts.get(key, 0),
            }
            for key in keys
        ]
        return response.Response(PropertyUsageMetricsResponseSerializer({"results": results}).data)

    def destroy(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        instance: PropertyDefinition = self.get_object()
        instance_id = str(instance.id)
        # Without ee there are no ee rows and no metadata copies to wait for
        with lock_definition_for_delete("property", instance.id) if EE_AVAILABLE else nullcontext():
            self.perform_destroy(instance)
        report_user_action(
            request.user,
            "property definition deleted",
            {"name": instance.name, "type": instance.get_type_display()},
            team=self.team,
            request=request,
        )

        log_activity(
            organization_id=cast(UUIDT, self.organization_id),
            team_id=self.team_id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(self.request),
            item_id=instance_id,
            scope="PropertyDefinition",
            activity="deleted",
            detail=Detail(
                name=cast(str, instance.name),
                type=PropertyDefinition.Type(instance.type).label,
                changes=None,
            ),
        )
        return response.Response(status=status.HTTP_204_NO_CONTENT)
