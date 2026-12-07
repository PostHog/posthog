from __future__ import annotations

import uuid
import builtins
from collections import defaultdict
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Literal, Optional, cast

from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import QuerySet
from django.http import Http404
from django.utils import timezone

import orjson
import posthoganalytics
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_serializer
from prometheus_client import Counter
from rest_framework import exceptions, mixins, request, response, serializers, status, viewsets
from rest_framework.permissions import SAFE_METHODS
from rest_framework.settings import api_settings
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from posthog.accessible_teams import AccessibleTeams, CredentialScopeDenied
from posthog.api.event_definition_generators.base import EventDefinitionGenerator
from posthog.api.event_definition_generators.golang import GolangGenerator, GoSDK
from posthog.api.event_definition_generators.python import PythonGenerator
from posthog.api.event_definition_generators.typescript import (
    TypeScriptGenerator,
    TypeScriptSDK,
    TypeScriptTypesGenerator,
)
from posthog.api.object_media_preview import visible_previews, with_preview_media
from posthog.api.pagination import CappedCountLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import ResourceReferenceSerializer, UserBasicSerializer
from posthog.api.statement_timeout import statement_timeout
from posthog.api.tagged_item import (
    BULK_UPDATE_TAGS_MAX_IDS,
    BulkTagActivityContext,
    BulkUpdateTagsUUIDErrorSerializer,
    BulkUpdateTagsUUIDRequestSerializer,
    BulkUpdateTagsUUIDResponseSerializer,
    TaggedItemSerializerMixin,
    TaggedItemViewSetMixin,
    apply_bulk_tag_changes,
)
from posthog.api.utils import action
from posthog.clickhouse.client import sync_execute
from posthog.constants import EventDefinitionType
from posthog.event_usage import report_user_action
from posthog.filters import TermSearchFilterBackend, term_search_filter_sql
from posthog.helpers.impersonation import is_impersonated
from posthog.hogql_queries.utils.event_usage import EVENT_USAGE_APP_SOURCE, event_usage_instance_id
from posthog.models import ObjectMediaPreview, Team
from posthog.models.activity_logging.activity_log import (
    Detail,
    LogActivityEntry,
    bulk_log_activity,
    dict_changes_between,
    log_activity,
)
from posthog.models.event_filter_config import add_event_name_drop
from posthog.models.tagged_item_registry import content_type_for
from posthog.models.user import User
from posthog.models.utils import UUIDT
from posthog.permissions import is_scout_sandbox_request, is_service_auth, scopes_caller_lacks
from posthog.rate_limit import PersonalApiKeyOrUserRateThrottle
from posthog.settings import EE_AVAILABLE
from posthog.taxonomy.definition_listing import DEFINITION_LIST_STATEMENT_TIMEOUT_MS, DefinitionListTimedOut
from posthog.taxonomy.definition_metadata_view import METADATA_FIELDS, with_metadata
from posthog.taxonomy.definition_search import (
    LARGE_PROJECT_COUNT_CAP,
    NAME_ORDER_MIN_DEFINITIONS,
    PROJECT_SCAN_MAX_DEFINITIONS,
    bounded_count_sql,
    project_definition_scale,
)
from posthog.taxonomy.event_references import REFERENCE_CAP, REFERENCE_READ_SCOPES, find_event_references
from posthog.taxonomy.query_usage import (
    INCLUDE_PARAMETER,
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
from posthog.taxonomy.scout_writes import check_scout_event_definition_write
from posthog.taxonomy.taxonomy import CORE_EVENTS, STALE_EVENT_DAYS
from posthog.utils import get_safe_cache, relative_date_parse

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.event_definitions.backend.facade.api import (
    definition_list_columns,
    definition_list_db_alias,
    get_definition_metadata,
    lock_definition_for_delete,
    update_definition_metadata,
)
from products.event_definitions.backend.facade.contracts import DefinitionMetadata, DefinitionMetadataChange
from products.event_definitions.backend.models import EventDefinition, EventDefinitionMetadata
from products.event_definitions.backend.models.property_definition import effective_project_id_expr

EVENT_DEFINITIONS_TIMED_OUT_COUNTER = Counter(
    "event_definitions_list_timed_out_total",
    "Event definition list requests cancelled by the statement timeout.",
)

EVENT_DEFINITION_ORDERING_FIELDS = ("name", "last_seen_at", "last_seen_at::date", "created_at", "created_at::date")

# The members the list SQL implements. Nothing here reads the actions table, so `all` and
# `action_event` would return plain event definitions under a name that promises otherwise.
EVENT_DEFINITION_LIST_EVENT_TYPES = (
    EventDefinitionType.EVENT,
    EventDefinitionType.EVENT_CUSTOM,
    EventDefinitionType.EVENT_POSTHOG,
)

# `name` is NOT NULL, so a NULLS clause on it changes no row order but stops the planner from matching
# the unique index's default order (ASC NULLS LAST): the whole project then sorts before the page is cut.
_NOT_NULL_ORDER_EXPRESSIONS = frozenset({"name", "length(name)"})


class EventDefinitionsTimedOut(DefinitionListTimedOut):
    default_code = "event_definitions_timeout"
    default_detail = "Loading events took too long. Try a narrower search, or try again in a moment."


_LIST_REPLICA_OPT_IN = "EnterpriseEventDefinition"


def read_db_alias() -> str:
    return definition_list_db_alias("event", _LIST_REPLICA_OPT_IN if EE_AVAILABLE else None)


_METADATA_TABLE = EventDefinitionMetadata._meta.db_table


def _event_definitions_source_sql(
    event_type: EventDefinitionType,
    is_enterprise: bool,
    conditions: str,
) -> str:
    """FROM/JOIN/WHERE shared by the page fetch and the count that pages it."""
    # LEFT, not FULL OUTER. A metadata row can lack a base row, since its link has no constraint, but the scope
    # filter below reads base-table columns, so that row's `COALESCE(project_id, team_id)` would be
    # NULL and it would be filtered out regardless of join type.
    # The join type does change the plan. A full join can be neither a nested loop nor a filter
    # pushed into the scan, which leaves a sequential scan of the whole table available to the
    # planner — and it picked that plan in production once statistics shifted.
    metadata_join = (
        f"LEFT JOIN {_METADATA_TABLE} ON {_METADATA_TABLE}.event_definition_id = posthog_eventdefinition.id"
        if is_enterprise
        else ""
    )

    if event_type == EventDefinitionType.EVENT_CUSTOM:
        conditions += " AND posthog_eventdefinition.name NOT LIKE %(is_posthog_event)s"
    if event_type == EventDefinitionType.EVENT_POSTHOG:
        conditions += " AND posthog_eventdefinition.name LIKE %(is_posthog_event)s"

    # COALESCE(project_id, team_id) is the leading expression of the unique index
    # `event_definition_proj_uniq`, so the planner can seek that index for the project scope and
    # for any `name` equality in `conditions`. The equivalent form
    # `project_id = X OR (project_id IS NULL AND team_id = X)` matches no index at all.
    # The columns carry the table name because the metadata table has a `team_id` column too.
    return f"""
            FROM posthog_eventdefinition
            {metadata_join}
            WHERE COALESCE(posthog_eventdefinition.project_id, posthog_eventdefinition.team_id) = %(project_id)s
            {conditions}
        """


def create_event_definitions_count_sql(
    event_type: EventDefinitionType,
    is_enterprise: bool = False,
    conditions: str = "",
    bounded: bool = False,
) -> str:
    """Counts the rows `create_event_definitions_sql` pages over.

    Selecting no column lets Postgres drop the metadata join whenever `conditions` reads only
    base-table columns, so the common count is an index-only scan. A bounded count stops at
    %(count_cap)s rows, because an exact count over millions of definitions walks the project's whole
    index range on every page load.
    """
    source_sql = _event_definitions_source_sql(event_type, is_enterprise, conditions)
    if bounded:
        return bounded_count_sql(source_sql, "posthog_eventdefinition.name")
    return f"SELECT count(*) {source_sql}"


def create_event_definitions_sql(
    event_type: EventDefinitionType,
    is_enterprise: bool = False,
    conditions: str = "",
    order_expressions: Optional[list[tuple[str, Literal["ASC", "DESC"]]]] = None,
) -> str:
    if order_expressions is None:
        order_expressions = []

    # Django defers a model field that is missing from a raw result and loads it later with one query
    # per row, so the select keeps every field.
    selected_fields = (
        definition_list_columns("event", METADATA_FIELDS["event"])
        if is_enterprise
        else sorted(f'posthog_eventdefinition."{f.column}"' for f in EventDefinition._meta.concrete_fields)
    )

    additional_ordering = []
    for order_expression, order_direction in order_expressions:
        if not order_expression:
            continue
        if order_expression in _NOT_NULL_ORDER_EXPRESSIONS:
            additional_ordering.append(f"{order_expression} {order_direction}")
        else:
            additional_ordering.append(
                f"{order_expression} {order_direction} NULLS {'FIRST' if order_direction == 'ASC' else 'LAST'}"
            )

    # A `RawQuerySet` has no `count()`, so DRF's paginator counts it with `len()` and slices the
    # result in Python. Without this clause one page of 100 costs a read of every event definition
    # the project has, wide columns included.
    return f"""
            SELECT {",".join(selected_fields)}
            {_event_definitions_source_sql(event_type, is_enterprise, conditions)}
            ORDER BY {",".join(additional_ordering)}
            LIMIT %(limit)s OFFSET %(offset)s
        """


class PrimaryPropertiesResponseSerializer(serializers.Serializer):
    primary_properties = serializers.DictField(
        child=serializers.CharField(),
        help_text=(
            "Mapping from event name to the team-configured primary property for that event. "
            "Names without a configured primary property are omitted; callers should fall back "
            "to the core taxonomy defaults for those."
        ),
    )


@extend_schema_serializer(component_name="EventDefinitionRecord")
class EventDefinitionSerializer(QueryUsageFieldMixin, TaggedItemSerializerMixin, serializers.ModelSerializer):
    is_action = serializers.SerializerMethodField(read_only=True)
    action_id = serializers.IntegerField(read_only=True)
    created_by = UserBasicSerializer(read_only=True)
    is_calculating = serializers.BooleanField(read_only=True)
    last_calculated_at = serializers.DateTimeField(read_only=True)
    last_updated_at = serializers.DateTimeField(read_only=True)
    post_to_slack = serializers.BooleanField(default=False)
    primary_property = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=False,
        max_length=400,
        help_text=(
            "Name of a single property on this event that PostHog UIs should display alongside the event "
            "(for example `$pathname` on `$pageview`). When set, surfaces like the session replay inspector "
            "show the property's value next to the event name without the user having to open the event."
        ),
    )

    class Meta:
        model = EventDefinition
        fields = (
            "id",
            "name",
            "created_at",
            "last_seen_at",
            "last_updated_at",
            "tags",
            "enforcement_mode",
            "primary_property",
            # Action fields
            "is_action",
            "action_id",
            "is_calculating",
            "last_calculated_at",
            "created_by",
            "post_to_slack",
            "query_usage",
        )

    def validate_name(self, value):
        # For creation, check if event definition with this name already exists
        if not self.instance:  # Only for creation, not updates
            view = self.context.get("view")
            if view:
                existing = EventDefinition.objects.filter(team_id=view.team_id, name=value).exists()
                if existing:
                    raise serializers.ValidationError(f"Event definition with name '{value}' already exists")
        return value

    def validate(self, data):
        unsupported_metadata = {
            field: "This field is not supported by this deployment."
            for field in ("description", "verified", "hidden")
            if field in self.initial_data
        }
        if unsupported_metadata:
            raise serializers.ValidationError(unsupported_metadata)

        validated_data = super().validate(data)

        if "hidden" in validated_data and "verified" in validated_data:
            if validated_data["hidden"] and validated_data["verified"]:
                raise serializers.ValidationError("An event cannot be both hidden and verified")

        if validated_data.get("enforcement_mode") == "reject":
            request = self.context.get("request")
            if not request or not request.user:
                raise serializers.ValidationError(
                    'Setting schema enforcement mode to "reject" requires an authenticated request'
                )
            user = request.user
            org = self.context["get_organization"]()
            org_id = str(org.id) if org else ""
            flag_enabled = posthoganalytics.feature_enabled(
                "schema-enforcement-reject",
                str(user.distinct_id),
                groups={"organization": org_id},
                group_properties={"organization": {"id": org_id}},
                only_evaluate_locally=False,
            )
            if not flag_enabled:
                raise serializers.ValidationError(
                    'Setting schema enforcement mode to "reject" requires the schema-enforcement-reject feature flag'
                )

        return validated_data

    def create(self, validated_data: dict[str, Any]) -> EventDefinition:
        # Get viewset from context to access organization_id and team_id
        view = self.context.get("view")
        if not view:
            raise serializers.ValidationError("View context is required")

        # Type narrowing for mypy
        assert view is not None

        validated_data["team_id"] = view.team_id
        validated_data["project_id"] = view.project_id
        # Set timestamps to None - will be populated when first real event is ingested
        validated_data["created_at"] = None
        validated_data["last_seen_at"] = None

        # Remove fields that don't exist on the model
        validated_data.pop("post_to_slack", None)

        return super().create(validated_data)

    def get_is_action(self, obj) -> bool:
        return hasattr(obj, "action_id") and obj.action_id is not None


class EventDefinitionBulkUpdateVerifiedRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        max_length=BULK_UPDATE_TAGS_MAX_IDS,
        help_text="List of event definition UUIDs to update.",
    )
    verified = serializers.BooleanField(
        help_text=(
            "Target verified state to apply to every matched event. `true` marks the events as verified "
            "(and unhides them, since an event cannot be both hidden and verified); `false` unverifies them."
        ),
    )


class EventDefinitionBulkUpdateVerifiedItemSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="UUID of the event definition whose verified state changed.")
    verified = serializers.BooleanField(help_text="The event's verified state after the update.")


class EventDefinitionBulkUpdateVerifiedResponseSerializer(serializers.Serializer):
    updated = EventDefinitionBulkUpdateVerifiedItemSerializer(
        many=True, help_text="Events whose verified state was changed. Events already in the target state are omitted."
    )
    skipped = BulkUpdateTagsUUIDErrorSerializer(
        many=True, help_text="Events that were skipped (e.g. not found in this project), with a reason each."
    )


class EventDefinitionBulkUpdateHiddenRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        max_length=BULK_UPDATE_TAGS_MAX_IDS,
        help_text="List of event definition UUIDs to update.",
    )
    hidden = serializers.BooleanField(
        help_text=(
            "Target hidden state to apply to every matched event. `true` hides the events "
            "(and unverifies them, since an event cannot be both hidden and verified); `false` unhides them."
        ),
    )


class EventDefinitionBulkUpdateHiddenItemSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="UUID of the event definition whose hidden state changed.")
    hidden = serializers.BooleanField(help_text="The event's hidden state after the update.")


class EventDefinitionBulkUpdateHiddenResponseSerializer(serializers.Serializer):
    updated = EventDefinitionBulkUpdateHiddenItemSerializer(
        many=True, help_text="Events whose hidden state was changed. Events already in the target state are omitted."
    )
    skipped = BulkUpdateTagsUUIDErrorSerializer(
        many=True, help_text="Events that were skipped (e.g. not found in this project), with a reason each."
    )


# Postgres LIMIT and OFFSET take a bigint. DRF accepts arbitrary-size ints, and binding one past
# the bigint range makes Postgres answer with a 500, so clamp them.
POSTGRES_BIGINT_MAX = 2**63 - 1


class EventDefinitionQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        default=api_settings.PAGE_SIZE,
        help_text="Number of results to return per page.",
    )
    offset = serializers.IntegerField(
        required=False,
        min_value=0,
        default=0,
        help_text="The initial index from which to return the results.",
    )

    def validate_limit(self, value: int) -> int:
        return min(value, POSTGRES_BIGINT_MAX)

    def validate_offset(self, value: int) -> int:
        return min(value, POSTGRES_BIGINT_MAX)


class TypeScriptDefinitionsQuerySerializer(serializers.Serializer):
    sdk = serializers.ChoiceField(
        choices=TypeScriptSDK.choices,
        default=TypeScriptSDK.POSTHOG_JS,
        required=False,
        help_text=(
            "The SDK the module wraps. `posthog-js` exports a typed posthog-js instance. "
            "`none` exports only the event types, with no imports, for any other SDK."
        ),
    )


class GolangDefinitionsQuerySerializer(serializers.Serializer):
    sdk = serializers.ChoiceField(
        choices=GoSDK.choices,
        default=GoSDK.POSTHOG_GO,
        required=False,
        help_text=(
            "The posthog-go major the package imports. `posthog-go` imports `github.com/posthog/posthog-go` (1.x). "
            "`posthog-go-v2` imports `github.com/posthog/posthog-go/v2` (2.x). "
            "A package built for one major does not compile against the other."
        ),
    )


class GeneratedDefinitionsSerializer(serializers.Serializer):
    content = serializers.CharField(help_text="The generated module, ready to write to a file.")
    event_count = serializers.IntegerField(help_text="How many events the module types.")
    schema_hash = serializers.CharField(
        help_text="A hash of the event schemas and generator version. It changes when the module would change."
    )
    generator_version = serializers.CharField(help_text="The version of the generator that wrote the module.")
    sdk = serializers.ChoiceField(
        choices=TypeScriptSDK.choices,
        required=False,
        help_text="TypeScript only: the SDK the module wraps. Clients check it to detect a PostHog that ignores `sdk`.",
    )


class GeneratedGolangDefinitionsSerializer(GeneratedDefinitionsSerializer):
    sdk = serializers.ChoiceField(
        choices=GoSDK.choices,
        required=False,
        help_text="The posthog-go major the package imports. Clients check it to detect a PostHog that ignores `sdk`.",
    )


BULK_HIDE_FLAG = "event-definitions-bulk-hide"
# Gates the query usage sort and the `only_stale` filter on the list, and the references endpoint, as it gates
# their controls and the references list in the web app.
DEFINITION_USAGE_SECTION_FLAG = "definition-usage-section"


class BulkHideBurstRateThrottle(PersonalApiKeyOrUserRateThrottle):
    """Each bulk hide writes up to 500 rows and as many activity logs, so session callers get a budget too."""

    scope = "event_definition_bulk_hide_burst"
    rate = "30/minute"

    def get_cache_key(self, request: request.Request, view: APIView) -> str:
        return self.cache_format % {
            "scope": self.scope,
            "ident": f"{self.safely_get_team_id_from_view(view)}:{request.user.pk}",
        }


class BulkHideSustainedRateThrottle(BulkHideBurstRateThrottle):
    scope = "event_definition_bulk_hide_sustained"
    rate = "300/hour"


class EventDefinitionViewSet(
    TeamAndOrgViewSetMixin,
    TaggedItemViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "event_definition"
    # "bulk_update_tags"/"bulk_update_verified"/"bulk_update_hidden" must be opted in here so personal API keys with
    # event_definition:write can use them.
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "destroy",
        "bulk_update_tags",
        "bulk_update_verified",
        "bulk_update_hidden",
    ]
    serializer_class = EventDefinitionSerializer
    lookup_field = "id"
    filter_backends = [TermSearchFilterBackend]
    pagination_class = CappedCountLimitOffsetPagination
    queryset = EventDefinition.objects.all()

    search_fields = ["name"]
    ordering_fields = ["name", "last_seen_at", "created_at"]

    def dangerously_get_queryset(self):
        # Only `event_custom` and `event_posthog` change the rows, in `_event_definitions_source_sql`.
        event_type = self._requested_event_type()

        event_definition_queryset: QuerySet[EventDefinition] = self.queryset.using(read_db_alias())

        search = self.request.GET.get("search", None)
        has_search_terms = bool(search and search.strip())
        fuzzy_search = self.request.GET.get("fuzzy_search", "false").lower() == "true"
        exclude_stale = self.request.GET.get("exclude_stale", "false").lower() == "true"
        only_stale = self.request.GET.get("only_stale", "false").lower() == "true"
        usage_ordering = self._requested_usage_ordering()
        if (only_stale or usage_ordering is not None) and not self._definition_usage_section_enabled():
            # Without the flag the list answers as it did before these parameters existed, which ignored them.
            only_stale, usage_ordering = False, None
        verified_param = self.request.GET.get("verified") if EE_AVAILABLE else None
        names = [name for value in self.request.query_params.getlist("names") for name in value.split(",") if name]
        tags_list = self._tags_filter_from_request()

        # A filter that matches few rows makes `ORDER BY name LIMIT` walk most of the project in name order,
        # probing each row, before it fills a page or reaches the count cap. The recency sort and the exact
        # count read the project once with a parallel scan instead. So only the filters that leave most
        # rows matching take the name-ordered, bounded path on a large project. `only_stale` is one of them:
        # a project large enough for that path holds mostly definitions nobody has sent in a month.
        sparse_filter = (
            has_search_terms
            or exclude_stale
            or verified_param is not None
            or bool(names)
            or bool(tags_list)
            or event_type == EventDefinitionType.EVENT_POSTHOG
        )
        # The project's size picks the search index and the bounded path, so a request that neither searches
        # nor can take that path skips the size check and its cache round trip.
        scale = (
            project_definition_scale("posthog_eventdefinition", self.project_id, event_definition_queryset.db)
            if has_search_terms or not sparse_filter
            else None
        )
        large_project = scale is not None and scale.large
        # A small project is cheaper to search through its own index than through the global trigram index.
        search_query, search_kwargs = term_search_filter_sql(
            self.search_fields, search, avoid_trigram_index=not large_project
        )

        params = {
            "project_id": self.project_id,
            "is_posthog_event": "$%",
            "count_cap": LARGE_PROJECT_COUNT_CAP,
            **search_kwargs,
        }
        filter_query = ""

        exclude_hidden = self.request.GET.get("exclude_hidden", "false").lower() == "true"
        if exclude_hidden and EE_AVAILABLE:
            filter_query += f" AND ({_METADATA_TABLE}.hidden IS NULL OR {_METADATA_TABLE}.hidden = false)"

        if exclude_stale:
            # `last_seen_at` is not indexed: the predicate runs after the project-scoped
            # pre-filter in `create_event_definitions_sql` has already narrowed the row
            # set per tenant, and the response is paginated. Worth re-checking with
            # EXPLAIN if the largest tenants start showing this in slow-query logs.
            filter_query += (
                " AND (posthog_eventdefinition.last_seen_at IS NULL"
                + " OR posthog_eventdefinition.last_seen_at > NOW() - %(stale_interval)s::interval)"
            )
            params["stale_interval"] = f"{STALE_EVENT_DAYS} days"

        if only_stale:
            # The inverse of `exclude_stale`: only events seen before, but not in the stale window.
            filter_query += (
                " AND posthog_eventdefinition.last_seen_at IS NOT NULL"
                + " AND posthog_eventdefinition.last_seen_at <= NOW() - %(stale_interval)s::interval"
            )
            params["stale_interval"] = f"{STALE_EVENT_DAYS} days"

        if verified_param is not None:
            if verified_param.lower() == "true":
                filter_query += (
                    f" AND ({_METADATA_TABLE}.verified = true OR posthog_eventdefinition.name = ANY(%(core_events)s))"
                )
                params["core_events"] = CORE_EVENTS
            else:
                filter_query += (
                    f" AND ({_METADATA_TABLE}.verified IS NULL OR {_METADATA_TABLE}.verified = false)"
                    " AND NOT posthog_eventdefinition.name = ANY(%(core_events)s)"
                )
                params["core_events"] = CORE_EVENTS

        excluded_properties = self.request.GET.get("excluded_properties")

        if excluded_properties:
            excluded_list = list(set(orjson.loads(excluded_properties)))
            filter_query += " AND NOT name = ANY(%(excluded_list)s)"
            params["excluded_list"] = excluded_list

        if names:
            filter_query += " AND posthog_eventdefinition.name = ANY(%(names)s)"
            params["names"] = list(set(names))

        if tags_list:
            # EXISTS, not a join: it keeps one row per definition, so the page stays a page and
            # the count stays a count, with no DISTINCT over the whole result set.
            filter_query += (
                " AND EXISTS (SELECT 1 FROM posthog_taggeditem"
                + " JOIN posthog_tag ON posthog_tag.id = posthog_taggeditem.tag_id"
                + " WHERE posthog_taggeditem.content_type_id = %(tagged_content_type_id)s"
                + " AND posthog_taggeditem.object_uuid = posthog_eventdefinition.id"
                + " AND posthog_tag.name = ANY(%(tags)s))"
            )
            params["tags"] = tags_list
            params["tagged_content_type_id"] = content_type_for(EventDefinition).id

        bounded = large_project and not sparse_filter

        # Only a field the endpoint can order by counts as an explicit ordering. The events table sends
        # `ordering=event`, which nothing serves, and it must still get the large-project default.
        requested_ordering = self._requested_ordering()
        order_expressions: list[tuple[str, Literal["ASC", "DESC"]]]
        if bounded and scale is not None and scale.orders_by_name and not requested_ordering:
            # Nothing indexes `last_seen_at`, so the default recency order sorts every definition the
            # project has for each page. Name order pages straight from the unique index instead.
            order_expressions = [("name", "ASC")]
        else:
            order_expressions = self._stable_ordering(requested_ordering)

        # Any `ordering` parameter, served or not, keeps search results out of the shortest-name-first order.
        # The events table sends `ordering=event` with every search and expects its usual order.
        if has_search_terms and "ordering" not in self.request.GET:
            order_expressions = [("length(name)", "ASC"), *order_expressions]

        paginator = cast(CappedCountLimitOffsetPagination, self.paginator)
        query = EventDefinitionQuerySerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        # The paginator builds `next` from its capped limit, so the SQL page has to use the same cap.
        params["limit"] = min(query.validated_data["limit"], paginator.max_limit)
        params["offset"] = query.validated_data["offset"]

        conditions = search_query + filter_query
        # The count has to run on the connection the page fetch will use, or it describes a
        # different row set than the one it bounds.
        with connections[read_db_alias()].cursor() as cursor:
            count_sql = create_event_definitions_count_sql(
                event_type, is_enterprise=EE_AVAILABLE, conditions=conditions, bounded=bounded
            )
            cursor.execute(count_sql, params)
            definition_count = cursor.fetchone()[0]
            fuzzy_term = search.replace("\x00", "").strip() if search else ""
            if fuzzy_search and definition_count == 0 and 3 <= len(fuzzy_term) <= 200:
                params["fuzzy_search"] = fuzzy_term
                # `%` can use the global trigram index; the function form keeps a small project on its own index.
                fuzzy_predicate = (
                    "posthog_eventdefinition.name %% %(fuzzy_search)s"
                    if large_project
                    else "similarity(posthog_eventdefinition.name, %(fuzzy_search)s) >= show_limit()"
                )
                conditions = f" AND {fuzzy_predicate}" + filter_query
                count_sql = create_event_definitions_count_sql(
                    event_type, is_enterprise=EE_AVAILABLE, conditions=conditions
                )
                cursor.execute(count_sql, params)
                definition_count = cursor.fetchone()[0]
                if "ordering" not in self.request.GET:
                    order_expressions = [("similarity(name, %(fuzzy_search)s)", "DESC"), *order_expressions]
            # Only a count that reached the cap is a lower bound; a filtered large project can be under it.
            count_is_capped = bounded and definition_count >= LARGE_PROJECT_COUNT_CAP
            paginator.set_count(definition_count, is_capped=count_is_capped)

        if usage_ordering is not None:
            return self._usage_ordered_page(
                event_type,
                conditions,
                params,
                ordering=usage_ordering,
                total=None if count_is_capped else definition_count,
                queryset=event_definition_queryset,
            )

        sql = create_event_definitions_sql(
            event_type,
            is_enterprise=EE_AVAILABLE,
            conditions=conditions,
            order_expressions=order_expressions,
        )
        return event_definition_queryset.raw(sql, params=params)

    def _requested_usage_ordering(self) -> QueryUsageOrdering | None:
        orderings = [value for raw in self.request.GET.getlist("ordering") for value in raw.split(",")]
        return next((QueryUsageOrdering(value) for value in orderings if value in QueryUsageOrdering.values), None)

    def _usage_ordered_page(
        self,
        event_type: EventDefinitionType,
        conditions: str,
        params: dict[str, Any],
        *,
        ordering: QueryUsageOrdering,
        total: int | None,
        queryset: QuerySet[EventDefinition],
    ) -> list[EventDefinition]:
        """One page of the list sorted by query usage. Every statement applies the same filters as the count."""
        prefix = event_usage_instance_id("")
        totals = fetch_query_usage_totals(self.team, EVENT_USAGE_APP_SOURCE, prefix)
        if totals is None:
            raise QueryUsageUnavailable()
        usage_by_name = {instance_id.removeprefix(prefix): count for instance_id, count in totals.items()}
        params = {**params, "query_usage_names": list(usage_by_name)}

        used: list[UsedDefinition] = []
        if usage_by_name:
            used_conditions = conditions + " AND posthog_eventdefinition.name = ANY(%(query_usage_names)s)"
            with connections[read_db_alias()].cursor() as cursor:
                cursor.execute(
                    "SELECT posthog_eventdefinition.id, posthog_eventdefinition.name "
                    + _event_definitions_source_sql(event_type, EE_AVAILABLE, used_conditions),
                    params,
                )
                used = [
                    UsedDefinition(id=uuid.UUID(str(row_id)), name=name, count=usage_by_name[name])
                    for row_id, name in cursor.fetchall()
                ]
        plan = plan_usage_page(ordering, used, total, params["offset"], params["limit"])
        # NOT EXISTS over unnest() runs as a hash anti-join. `NOT (name = ANY(...))` compares every row against
        # the whole array, which is much slower on large projects.
        unused_conditions = (
            conditions
            + " AND NOT EXISTS (SELECT 1 FROM unnest(%(query_usage_names)s::text[]) AS used_event(name)"
            + " WHERE used_event.name = posthog_eventdefinition.name)"
        )

        unused_rows: list[EventDefinition] = []
        if plan.unused_limit:
            # nosemgrep: python.django.security.audit.custom-expression-as-sql.custom-expression-as-sql (all user input goes through params)
            unused_rows = list(
                queryset.raw(
                    create_event_definitions_sql(
                        event_type,
                        is_enterprise=EE_AVAILABLE,
                        conditions=unused_conditions,
                        order_expressions=[("name", "ASC")],
                    ),
                    params={**params, "limit": plan.unused_limit, "offset": plan.unused_offset},
                )
            )
        if total is None and plan.unused_first and len(unused_rows) < plan.unused_limit:
            # A capped count doesn't say where the definitions without queries end. A page that runs out of them
            # shows the end, and the rest of the list comes from the definitions with queries.
            offset = params["offset"]
            if unused_rows or not offset:
                unused_total = offset + len(unused_rows)
            else:
                with connections[read_db_alias()].cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM (SELECT 1 "
                        + _event_definitions_source_sql(event_type, EE_AVAILABLE, unused_conditions)
                        + " LIMIT %(offset)s) AS unused_before_page",
                        params,
                    )
                    unused_total = cursor.fetchone()[0]
            plan = plan_usage_page(ordering, used, unused_total + len(used), offset, params["limit"])

        used_rows: list[EventDefinition] = []
        if plan.used:
            # nosemgrep: python.django.security.audit.custom-expression-as-sql.custom-expression-as-sql (all user input goes through params)
            fetched = queryset.raw(
                create_event_definitions_sql(
                    event_type,
                    is_enterprise=EE_AVAILABLE,
                    conditions=conditions + " AND posthog_eventdefinition.id = ANY(%(query_usage_ids)s::uuid[])",
                    order_expressions=[("name", "ASC")],
                ),
                params={
                    **params,
                    "query_usage_ids": [str(row.id) for row in plan.used],
                    "limit": len(plan.used),
                    "offset": 0,
                },
            )
            by_id = {definition.id: definition for definition in fetched}
            used_rows = [by_id[row.id] for row in plan.used if row.id in by_id]
        return unused_rows + used_rows if plan.unused_first else used_rows + unused_rows

    def filter_queryset(self, queryset: Any) -> Any:
        if isinstance(queryset, list):
            # A page sorted by query usage. Its statements already applied the filters and the paging.
            return queryset
        return super().filter_queryset(queryset)

    def _tags_filter_from_request(self) -> list[str]:
        tags = self.request.GET.get("tags")
        if not tags:
            return []
        try:
            decoded = orjson.loads(tags)
        except orjson.JSONDecodeError:
            return []
        # Only a list of tag names disables pagination. A bare JSON scalar like `true` or `5`
        # is not iterable and would break the downstream `__in` filter, so ignore it.
        if not isinstance(decoded, list):
            return []
        return [tag for tag in decoded if isinstance(tag, str)]

    def _requested_event_type(self) -> EventDefinitionType:
        """The `?event_type=` filter. An unknown value raises out of the enum, which reads as a 500."""
        try:
            event_type = EventDefinitionType(self.request.GET.get("event_type", EventDefinitionType.EVENT))
        except ValueError:
            raise serializers.ValidationError(
                {"event_type": f"Not a valid event type. Use one of: {', '.join(EVENT_DEFINITION_LIST_EVENT_TYPES)}."}
            )
        # Neither ever returned actions, so both resolve to the rows they already gave.
        if event_type in (EventDefinitionType.ALL, EventDefinitionType.ACTION_EVENT):
            return EventDefinitionType.EVENT
        return event_type

    def _requested_ordering(self) -> list[tuple[str, Literal["ASC", "DESC"]]]:
        """The `?ordering=` fields this endpoint can serve, in request order. Unknown fields are dropped."""
        order_direction: Literal["ASC", "DESC"]

        results: list[tuple[str, Literal["ASC", "DESC"]]] = []

        # A client can send more than one ordering as repeated parameters or as one comma-joined value, which is
        # how the generated client serializes `ordering: string[]`.
        orderings = [value for raw in self.request.GET.getlist("ordering") for value in raw.split(",")]

        for ordering in orderings:
            if ordering and ordering.replace("-", "") in EVENT_DEFINITION_ORDERING_FIELDS:
                order = ordering.replace("-", "")
                if "-" in ordering:
                    order_direction = "DESC"
                else:
                    order_direction = "ASC"

                results.append((order, order_direction))

        return results

    @staticmethod
    def _stable_ordering(
        order_expressions: list[tuple[str, Literal["ASC", "DESC"]]],
    ) -> list[tuple[str, Literal["ASC", "DESC"]]]:
        if not order_expressions:
            order_expressions = [("last_seen_at::date", "DESC"), ("name", "ASC")]

        # `name` is unique per project, so it is the tiebreaker that keeps SQL LIMIT/OFFSET paging
        # stable. An explicit `?ordering=` without it can order tied rows differently per page, so a
        # row is paged twice or skipped.
        if not any(expression == "name" for expression, _ in order_expressions):
            order_expressions = [*order_expressions, ("name", "ASC")]

        return order_expressions

    @extend_schema(
        description=(
            "List the event definitions of a project. On projects with more than "
            f"{PROJECT_SCAN_MAX_DEFINITIONS} event definitions, `count` stops at {LARGE_PROJECT_COUNT_CAP} and "
            "`count_is_capped` is true, unless the request sets `search`, `exclude_stale`, `verified`, `names`, "
            f"`tags` or `event_type=event_posthog`. Projects with more than {NAME_ORDER_MIN_DEFINITIONS} event "
            "definitions also default to ordering by name under the same condition."
        ),
        parameters=[
            EventDefinitionQuerySerializer,
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Case-insensitive match on the event name. Every whitespace-separated term has to match.",
            ),
            OpenApiParameter(
                "fuzzy_search",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description="When true, find similar event names only if the filtered search has no matches.",
            ),
            OpenApiParameter(
                "event_type",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[event_type.value for event_type in EVENT_DEFINITION_LIST_EVENT_TYPES],
                description=(
                    "`event_custom` keeps only names without a `$` prefix and `event_posthog` only names with one. "
                    "Default `event`."
                ),
            ),
            OpenApiParameter(
                "ordering",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                many=True,
                enum=[
                    *EVENT_DEFINITION_ORDERING_FIELDS,
                    *(f"-{field}" for field in EVENT_DEFINITION_ORDERING_FIELDS),
                    *QueryUsageOrdering.values,
                ],
                description=(
                    "Sort keys, prefixed with `-` for descending. Default `-last_seen_at::date` then `name`. "
                    f"Projects with more than {NAME_ORDER_MIN_DEFINITIONS} event definitions default to `name`, "
                    "unless the request sets `search`, `exclude_stale`, `verified`, `names`, `tags` or "
                    "`event_type=event_posthog`. `-query_usage` and `query_usage` sort by query usage in the last "
                    "30 days, most or least queried first, and replace every other key."
                ),
            ),
            OpenApiParameter(
                "verified",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "When true, keep only verified events and core PostHog events. When false, keep the rest "
                    "(Enterprise only)."
                ),
            ),
            OpenApiParameter(
                "tags",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="JSON-encoded list of tag names. Keeps events that carry any of them.",
            ),
            OpenApiParameter(
                "exclude_stale",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    f"When true, omit events whose last ingested occurrence is older than {STALE_EVENT_DAYS} days. "
                    "Events that have never been seen (`last_seen_at` is null) are kept so newly-defined events "
                    "remain discoverable. Default false. If a search returns zero results with this filter on, "
                    "retry with `exclude_stale=false` and tell the user the matches are stale."
                ),
            ),
            OpenApiParameter(
                "only_stale",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    f"When true, keep only events last ingested more than {STALE_EVENT_DAYS} days ago. "
                    "Events never seen are left out. The inverse of `exclude_stale`."
                ),
            ),
            OpenApiParameter(
                "exclude_hidden",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description="When true, omit events that have been explicitly hidden by a team admin (Enterprise only).",
            ),
            OpenApiParameter(
                "names",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                many=True,
                description="Return exact matches for these event names. Pass names as repeated or comma-separated values.",
            ),
            OpenApiParameter(
                "excluded_properties",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "JSON-encoded list of event names to omit. The name matches the property definitions "
                    "endpoint that shares it."
                ),
            ),
            INCLUDE_PARAMETER,
        ],
        extensions={"x-product": "event_definitions"},
    )
    def list(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        with statement_timeout(
            read_db_alias(),
            DEFINITION_LIST_STATEMENT_TIMEOUT_MS,
            EventDefinitionsTimedOut,
            EVENT_DEFINITIONS_TIMED_OUT_COUNTER,
        ):
            queryset = self.filter_queryset(self.get_queryset())
            page = self.paginate_queryset(queryset)
            objects = page if page is not None else list(queryset)

            # Batch-fetch media preview URLs to avoid N+1 queries in the serializer
            event_ids = [obj.id for obj in objects]
            media_map: dict[str, list[str]] = defaultdict(list)
            if event_ids:
                previews = with_preview_media(
                    ObjectMediaPreview.objects.filter(event_definition_id__in=event_ids)
                ).order_by("-updated_at")
                for p in visible_previews(previews, self):
                    if p.media_url:
                        media_map[str(p.event_definition_id)].append(p.media_url)

            serializer = self.get_serializer(objects, many=True)
            serializer.context["media_preview_urls_map"] = media_map
            if DefinitionInclude.QUERY_USAGE in requested_includes(request):
                serializer.context[QUERY_USAGE_CONTEXT_KEY] = self._query_usage_by_id(objects, with_previous=False)

            if page is not None:
                return self.get_paginated_response(serializer.data)
            return response.Response(serializer.data)

    @extend_schema(parameters=[INCLUDE_PARAMETER], extensions={"x-product": "event_definitions"})
    def retrieve(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        if DefinitionInclude.QUERY_USAGE in requested_includes(request):
            serializer.context[QUERY_USAGE_CONTEXT_KEY] = self._query_usage_by_id([instance], with_previous=True)
        return response.Response(serializer.data)

    def _query_usage_by_id(
        self, definitions: Sequence[EventDefinition], *, with_previous: bool
    ) -> dict[str, QueryUsage]:
        return query_usage_by_definition_id(
            self.team,
            EVENT_USAGE_APP_SOURCE,
            {str(definition.id): event_usage_instance_id(definition.name) for definition in definitions},
            with_previous=with_previous,
        )

    def dangerously_get_object(self):
        # A non-UUID lookup (e.g. the literal "undefined" from a link built without a saved
        # definition id) would raise a ValueError deep in the ORM and surface as a 500. Return a
        # clean 404 instead.
        try:
            uuid.UUID(str(self.kwargs["id"]))
        except ValueError:
            raise Http404("Event definition not found.")
        return self._get_event_definition(id=self.kwargs["id"], team__project_id=self.project_id)

    def _get_event_definition(self, **filters) -> EventDefinition:
        definition = EventDefinition.objects.alias(effective_project_id=effective_project_id_expr()).get(**filters)
        if not EE_AVAILABLE or self.action == "destroy":
            return definition

        metadata = get_definition_metadata("event", [definition.id]).get(str(definition.id))
        return with_metadata("event", definition, metadata)

    def _bulk_hide_enabled(self, user: User) -> bool:
        team = self.team
        organization_id = str(team.organization_id)
        return bool(
            posthoganalytics.feature_enabled(
                BULK_HIDE_FLAG,
                str(user.distinct_id),
                groups={"organization": organization_id, "project": str(team.id)},
                group_properties={"organization": {"id": organization_id}, "project": {"id": str(team.id)}},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )

    def _definition_usage_section_enabled(self) -> bool:
        user = self.request.user
        if not isinstance(user, User):
            return False
        team = self.team
        organization_id = str(team.organization_id)
        # The flag targets projects by id, so local evaluation decides it and the list makes no network call.
        return bool(
            posthoganalytics.feature_enabled(
                DEFINITION_USAGE_SECTION_FLAG,
                str(user.distinct_id),
                groups={"organization": organization_id, "project": str(team.id)},
                group_properties={"organization": {"id": organization_id}, "project": {"id": str(team.id)}},
                only_evaluate_locally=True,
                send_feature_flag_events=False,
            )
        )

    # `builtins.list` because this class's own `list` action shadows the builtin in annotations
    def get_throttles(self) -> builtins.list[BaseThrottle]:
        throttles = super().get_throttles()
        if self.action == "bulk_update_hidden":
            return [BulkHideBurstRateThrottle(), BulkHideSustainedRateThrottle(), *throttles]
        return throttles

    def check_permissions(self, request: request.Request) -> None:
        super().check_permissions(request)
        if request.method not in SAFE_METHODS:
            check_scout_event_definition_write(is_scout_sandbox_request(request), action=self.action, data=request.data)

    def get_serializer_class(self) -> type[serializers.Serializer]:
        serializer_class: type[serializers.Serializer] = self.serializer_class
        if EE_AVAILABLE:
            from ee.api.ee_event_definition import EnterpriseEventDefinitionSerializer

            serializer_class = EnterpriseEventDefinitionSerializer
        return serializer_class

    @extend_schema(
        request=BulkUpdateTagsUUIDRequestSerializer,
        responses={200: BulkUpdateTagsUUIDResponseSerializer},
    )
    @action(methods=["POST"], detail=False)
    def bulk_update_tags(self, request, *args, **kwargs) -> response.Response:
        """Add, remove, or replace tags across multiple event definitions in one request.

        Overrides ``TaggedItemViewSetMixin.bulk_update_tags``, which assumes integer PKs and runs
        object-level access-control filtering. Event definitions use UUID PKs and are not an
        object-level access-controlled resource — project membership (enforced by the viewset) is
        the only boundary, matching the single-object update path — so this scopes by project and
        skips the per-object editor check. Tags live on the base ``EventDefinition`` row, so it
        operates there regardless of the enterprise extension.
        """
        serializer = BulkUpdateTagsUUIDRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        validated_ids = validated["ids"]

        objects = list(EventDefinition.objects.filter(id__in=validated_ids, team__project_id=self.project_id))

        found_ids = {obj.id for obj in objects}
        skipped = [{"id": obj_id, "reason": "Not found"} for obj_id in validated_ids if obj_id not in found_ids]

        activity_context = BulkTagActivityContext(
            scope="EventDefinition",
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            # The single-object event-definition update path logs under the "changed" verb.
            activity="changed",
        )
        updated = apply_bulk_tag_changes(
            objects,
            validated["action"],
            validated["tags"],
            activity_context=activity_context,
            validate=self.validate_bulk_tag_changes,
        )
        return response.Response({"updated": updated, "skipped": skipped})

    @staticmethod
    def _cancel_scheduled_deletions(definition_ids: Sequence[uuid.UUID]) -> None:
        """Clear the scheduled delete of these definitions in one statement, writing only the rows that have one."""
        EventDefinition.objects.filter(pk__in=definition_ids).exclude(scheduled_deletion_at=None).update(
            scheduled_deletion_at=None
        )

    def _log_bulk_state_change(
        self,
        definition_id: uuid.UUID,
        name: str,
        before: dict[str, bool | datetime | None],
        after: dict[str, bool | datetime | None],
        *,
        user: User,
        was_impersonated: bool,
    ) -> None:
        """Log a "changed" activity for one event of a bulk update, as the single-object path does."""
        log_activity(
            organization_id=None,
            team_id=self.team_id,
            user=user,
            item_id=str(definition_id),
            scope="EventDefinition",
            activity="changed",
            was_impersonated=was_impersonated,
            detail=Detail(
                name=name,
                changes=dict_changes_between("EventDefinition", before, after, use_field_exclusions=True),
            ),
        )

    @extend_schema(
        request=EventDefinitionBulkUpdateVerifiedRequestSerializer,
        responses={200: EventDefinitionBulkUpdateVerifiedResponseSerializer},
    )
    @action(methods=["POST"], detail=False)
    def bulk_update_verified(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Mark multiple event definitions as verified or unverified in one request.

        In the same vein as ``bulk_update_tags``, but ``verified`` lives in the definition's metadata
        rather than on the base row, so this action:
        - requires an enterprise license;
        - scopes by project (``team__project_id``) and relies on project membership — the same
          boundary the single-object update path uses — rather than object-level RBAC;
        - mirrors the single-object semantics: verifying stamps ``verified_by``/``verified_at`` and
          unhides the event (an event cannot be both hidden and verified); unverifying clears them;
        - logs a "changed" activity per event so the History tab matches the single-object path.

        Events already in the target state are skipped (not re-written, not logged).
        """
        # Gate on the enterprise build, mirroring the single-object verify path, which selects the
        # enterprise serializer under the same flag. `verified` isn't a separately-licensed feature,
        # so there's no stricter per-license check to make here without diverging from that path.
        if not EE_AVAILABLE:
            raise serializers.ValidationError("Verifying event definitions requires an enterprise license.")

        serializer = EventDefinitionBulkUpdateVerifiedRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # De-duplicate while preserving order, so a repeated id is written and logged once.
        validated_ids = list(dict.fromkeys(serializer.validated_data["ids"]))
        verified = serializer.validated_data["verified"]

        # Base rows are authoritative for existence and project scoping.
        definitions = {
            row["id"]: row
            for row in EventDefinition.objects.filter(id__in=validated_ids, team__project_id=self.project_id).values(
                "id", "name"
            )
        }
        skipped = [{"id": obj_id, "reason": "Not found"} for obj_id in validated_ids if obj_id not in definitions]

        # Skip events already in the target state without writing. A definition without metadata is
        # unverified. The write checks each row again under its lock.
        current = get_definition_metadata("event", list(definitions), using=DEFAULT_DB_ALIAS)
        to_change = [
            obj_id
            for obj_id in definitions
            if (current[str(obj_id)].verified if str(obj_id) in current else False) != verified
        ]

        user = cast(User, request.user)
        now = timezone.now()
        was_impersonated = is_impersonated(request)

        def change(metadata: DefinitionMetadata) -> DefinitionMetadataChange | None:
            if metadata.verified == verified:
                return None
            if not verified:
                return DefinitionMetadataChange(
                    metadata={"verified": False, "verified_by_id": None, "verified_at": None}
                )
            return DefinitionMetadataChange(
                metadata={"verified": True, "verified_by_id": user.pk, "verified_at": now, "hidden": False}
            )

        # One transaction for the whole batch: if any event fails part-way the write rolls back
        # entirely, so the caller never has to reason about a half-applied set. Activity logs are
        # transaction-aware and defer to commit, so they roll back with it too.
        with transaction.atomic():
            # Verifying unhides the event, which cancels its scheduled delete. The write locks the
            # definition rows for update, so no schedule can land between it and the cancel.
            written = update_definition_metadata(
                "event", to_change, change, updated_by_id=user.pk, update_definitions=verified
            )
            if verified:
                self._cancel_scheduled_deletions([write.after.definition_id for write in written])
            for write in written:
                before, after = write.before, write.after
                self._log_bulk_state_change(
                    before.definition_id,
                    str(definitions[before.definition_id]["name"]),
                    {"verified": before.verified, "hidden": bool(before.hidden)},
                    {"verified": after.verified, "hidden": bool(after.hidden)},
                    user=user,
                    was_impersonated=was_impersonated,
                )

        updated = [{"id": write.after.definition_id, "verified": verified} for write in written]
        return response.Response({"updated": updated, "skipped": skipped})

    @extend_schema(
        request=EventDefinitionBulkUpdateHiddenRequestSerializer,
        responses={200: EventDefinitionBulkUpdateHiddenResponseSerializer},
    )
    @action(methods=["POST"], detail=False)
    def bulk_update_hidden(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Hide or unhide multiple event definitions in one request.

        Mirrors ``bulk_update_verified``: ``hidden`` lives in the definition's metadata, so this
        requires an enterprise license, scopes by project, skips events already in the target state,
        and logs a "changed" activity per event.
        Mirrors the single-object semantics: hiding unverifies the event (an event cannot be both
        hidden and verified); unhiding cancels a scheduled delete.
        """
        if not EE_AVAILABLE:
            raise serializers.ValidationError("Hiding event definitions requires an enterprise license.")
        if not self._bulk_hide_enabled(cast(User, request.user)):
            raise exceptions.PermissionDenied(
                "Bulk hide isn't turned on for this project yet. Hide events one at a time from each event's page."
            )

        serializer = EventDefinitionBulkUpdateHiddenRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated_ids = list(dict.fromkeys(serializer.validated_data["ids"]))
        hidden = serializer.validated_data["hidden"]

        user = cast(User, request.user)
        was_impersonated = is_impersonated(request)
        log_entries: list[LogActivityEntry] = []

        def change(metadata: DefinitionMetadata) -> DefinitionMetadataChange | None:
            if bool(metadata.hidden) == hidden:
                return None
            if hidden:
                return DefinitionMetadataChange(
                    metadata={"hidden": True, "verified": False, "verified_by_id": None, "verified_at": None}
                )
            return DefinitionMetadataChange(metadata={"hidden": False})

        # Same batch semantics as bulk_update_verified: one transaction, so a failure rolls back the
        # whole set and its activity logs. The definition rows are locked first, in id order, as every
        # metadata write locks them, so the schedule read here is the one the write replaces.
        with transaction.atomic():
            definitions = {
                row.id: row
                for row in EventDefinition.objects.select_for_update(no_key=True, of=("self",))
                .filter(id__in=validated_ids, team__project_id=self.project_id)
                .order_by("id")
                .only("id", "name", "scheduled_deletion_at")
            }
            # A definition without metadata is visible and unverified
            current = get_definition_metadata("event", list(definitions), using=DEFAULT_DB_ALIAS)
            to_change = [
                obj_id
                for obj_id in definitions
                if bool(current[str(obj_id)].hidden if str(obj_id) in current else False) != hidden
            ]
            written = update_definition_metadata(
                "event", to_change, change, updated_by_id=user.pk, update_definitions=True
            )
            if not hidden:
                self._cancel_scheduled_deletions([write.after.definition_id for write in written])
            for write in written:
                before, after = write.before, write.after
                definition = definitions[before.definition_id]
                log_entries.append(
                    LogActivityEntry(
                        organization_id=None,
                        team_id=self.team_id,
                        user=user,
                        item_id=str(definition.id),
                        scope="EventDefinition",
                        activity="changed",
                        was_impersonated=was_impersonated,
                        detail=Detail(
                            name=str(definition.name),
                            changes=dict_changes_between(
                                "EventDefinition",
                                {
                                    "hidden": bool(before.hidden),
                                    "verified": before.verified,
                                    "scheduled_deletion_at": definition.scheduled_deletion_at,
                                },
                                {
                                    "hidden": hidden,
                                    "verified": after.verified,
                                    "scheduled_deletion_at": definition.scheduled_deletion_at if hidden else None,
                                },
                                use_field_exclusions=True,
                            ),
                        ),
                    )
                )
            bulk_log_activity(log_entries)

        updated = [{"id": write.after.definition_id, "hidden": hidden} for write in written]
        skipped = [{"id": obj_id, "reason": "Not found"} for obj_id in validated_ids if obj_id not in definitions]
        return response.Response({"updated": updated, "skipped": skipped})

    @extend_schema(request=None, responses={200: EventDefinitionSerializer})
    @action(
        methods=["POST"],
        detail=True,
        request=None,
        required_scopes=["event_definition:write", "event_filter:write"],
    )
    def stop_ingesting(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        """Drop new events with this name at ingestion, then hide the definition and schedule its delete.

        Adds an exact event name condition to the live event filter of each environment in the
        project, because the definition is shared by all of them. This never makes a team's own
        filter conditions live: if a filter is in dry run or turned off, or can't take one more
        condition, the request fails and nothing changes. Dropped events can't be recovered.
        """
        # `hidden` and `verified` live on the enterprise extension, as in bulk_update_verified.
        if not EE_AVAILABLE:
            raise serializers.ValidationError("Stopping ingestion of an event requires an enterprise license.")

        # EE_AVAILABLE is checked above, so get_object returns the definition with its metadata.
        instance = self.get_object()
        if instance.name.startswith("$"):
            raise serializers.ValidationError("PostHog events can't be dropped from here.")

        user = cast(User, request.user)
        teams = list(Team.objects.filter(project_id=self.project_id))
        self._check_event_filter_write_access(request, teams)
        try:
            # This commits before the hide, so ingestion loads the condition as early as possible.
            add_event_name_drop(teams, instance.name, user)
        except DjangoValidationError as error:
            raise serializers.ValidationError(" ".join(error.messages))

        from posthog.tasks.event_definitions import SCHEDULED_DELETION_DELAY

        before = {"hidden": bool(instance.hidden), "verified": bool(instance.verified)}
        stopped_at = timezone.now()
        written = update_definition_metadata(
            "event",
            [instance.id],
            lambda _current: DefinitionMetadataChange(
                # An event can't be both hidden and verified.
                metadata={"hidden": True, "verified": False, "verified_by_id": None, "verified_at": None},
                # A periodic task deletes the definition after this, if nothing recreates it meanwhile.
                definition={
                    "ingestion_stopped_at": stopped_at,
                    "scheduled_deletion_at": stopped_at + SCHEDULED_DELETION_DELAY,
                },
            ),
            updated_by_id=user.pk,
            update_definitions=True,
        )
        if not written:
            raise exceptions.NotFound("Event definition not found.")
        instance.ingestion_stopped_at = stopped_at
        instance.scheduled_deletion_at = stopped_at + SCHEDULED_DELETION_DELAY
        instance = with_metadata("event", instance, written[0].after)

        log_activity(
            organization_id=None,
            team_id=self.team_id,
            user=user,
            item_id=str(instance.id),
            scope="EventDefinition",
            # Its own activity, so the log tells this apart from a manual hide.
            activity="stopped_ingesting",
            was_impersonated=is_impersonated(request),
            detail=Detail(
                name=str(instance.name),
                changes=dict_changes_between(
                    "EventDefinition", before, {"hidden": True, "verified": False}, use_field_exclusions=True
                ),
            ),
        )
        report_user_action(
            user, "event definition ingestion stopped", {"name": instance.name}, team=self.team, request=request
        )
        return response.Response(self.get_serializer(instance).data)

    def _check_event_filter_write_access(self, request: request.Request, teams: Sequence[Team]) -> None:
        """Check the caller may write the event filter of each environment, as the event filter endpoint would.

        The permission classes only check the environment in the URL, but stop_ingesting writes them all.
        """
        denied = exceptions.PermissionDenied("You can't change the event filter of every environment in this project.")
        try:
            AccessibleTeams.for_request(request, [team.id for team in teams])
        except CredentialScopeDenied:
            raise denied
        # Service credentials skip resource access control, as in AccessControlPermission.
        if is_service_auth(request):
            return
        user = cast(User, request.user)
        for team in teams:
            if not UserAccessControl(user=user, team=team).check_access_level_for_resource(
                "event_filter", required_level="editor"
            ):
                raise denied

    def perform_create(self, serializer: serializers.BaseSerializer) -> None:
        """Handle context and side effects for event definition creation."""
        user = cast(User, self.request.user)

        save_kwargs: dict[str, Any] = {
            "team_id": self.team_id,
            "project_id": self.project_id,
            "created_at": None,  # Will be populated when first real event is ingested
            "last_seen_at": None,
        }

        if EE_AVAILABLE:
            save_kwargs["updated_by"] = user

        event_definition = serializer.save(**save_kwargs)

        # Log activity for audit trail
        log_activity(
            organization_id=cast(UUIDT, self.organization_id),
            team_id=self.team_id,
            user=user,
            was_impersonated=is_impersonated(self.request),
            item_id=str(event_definition.id),
            scope="EventDefinition",
            activity="created",
            detail=Detail(name=event_definition.name, changes=None),
        )
        # Report in the viewset, not in a serializer. With EE_AVAILABLE, get_serializer_class returns the
        # enterprise serializer, and its create does not call EventDefinitionSerializer.create.
        report_user_action(
            user,
            "event definition created",
            {"name": event_definition.name, "is_custom_event": not event_definition.name.startswith("$")},
            team=self.team,
            request=self.request,
        )

    def perform_update(self, serializer: serializers.BaseSerializer) -> None:
        """Handle context and side effects for event definition updates."""
        user = cast(User, self.request.user)
        instance = serializer.instance

        # Capture before state for activity logging
        before_state = {k: instance.__dict__[k] for k in serializer.validated_data.keys() if k in instance.__dict__}
        # Handle tags None -> [] to avoid spurious activity logs
        if "tags" not in before_state or before_state["tags"] is None:
            before_state["tags"] = []

        save_kwargs: dict[str, Any] = {}
        if EE_AVAILABLE:
            save_kwargs["updated_by"] = user

        event_definition = serializer.save(**save_kwargs)

        # Log activity for audit trail
        from posthog.models.activity_logging.activity_log import dict_changes_between

        changes = dict_changes_between("EventDefinition", before_state, serializer.validated_data, True)

        log_activity(
            organization_id=None,
            team_id=self.team_id,
            user=user,
            item_id=str(event_definition.id),
            scope="EventDefinition",
            activity="changed",
            was_impersonated=is_impersonated(self.request),
            detail=Detail(name=str(event_definition.name), changes=changes),
        )

    def destroy(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        instance: EventDefinition = self.get_object()
        instance_id: str = str(instance.id)
        # Without ee there are no ee rows and no metadata copies to wait for
        with lock_definition_for_delete("event", instance.id) if EE_AVAILABLE else nullcontext():
            self.perform_destroy(instance)
        report_user_action(
            request.user,
            "event definition deleted",
            {"name": instance.name},
            team=self.team,
            request=request,
        )
        user = cast(User, request.user)
        log_activity(
            organization_id=cast(UUIDT, self.organization_id),
            team_id=self.team_id,
            user=user,
            was_impersonated=is_impersonated(request),
            item_id=instance_id,
            scope="EventDefinition",
            activity="deleted",
            detail=Detail(name=cast(str, instance.name), changes=None),
        )
        return response.Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(parameters=[TypeScriptDefinitionsQuerySerializer], responses={200: GeneratedDefinitionsSerializer})
    @action(detail=False, methods=["GET"], url_path="typescript", required_scopes=["event_definition:read"])
    def typescript_definitions(self, *args, **kwargs):
        query = TypeScriptDefinitionsQuerySerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        sdk = query.validated_data["sdk"]
        generator = TypeScriptTypesGenerator() if sdk == TypeScriptSDK.NONE else TypeScriptGenerator()
        return self._generate_definitions(generator, extra={"sdk": sdk})

    @extend_schema(parameters=[GolangDefinitionsQuerySerializer], responses={200: GeneratedGolangDefinitionsSerializer})
    @action(detail=False, methods=["GET"], url_path="golang", required_scopes=["event_definition:read"])
    def golang_definitions(self, *args, **kwargs):
        query = GolangDefinitionsQuerySerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        sdk = GoSDK(query.validated_data["sdk"])
        return self._generate_definitions(GolangGenerator(sdk), extra={"sdk": sdk.value})

    @extend_schema(responses={200: GeneratedDefinitionsSerializer})
    @action(detail=False, methods=["GET"], url_path="python", required_scopes=["event_definition:read"])
    def python_definitions(self, *args, **kwargs):
        return self._generate_definitions(PythonGenerator())

    def _generate_definitions(
        self, generator: EventDefinitionGenerator, extra: dict[str, str] | None = None
    ) -> response.Response:
        event_definitions, schema_map = generator.fetch_event_definitions_and_schemas(self.project_id)

        schema_hash = generator.calculate_schema_hash(event_definitions, schema_map)
        content = generator.generate(event_definitions, schema_map)

        generator.record_report_generation(
            self.request.user,
            self.team_id,
            self.project_id,
            request=self.request,
        )

        return response.Response(
            {
                "content": content,
                "event_count": len(event_definitions),
                "schema_hash": schema_hash,
                "generator_version": generator.generator_version(),
                **(extra or {}),
            }
        )

    @action(detail=True, methods=["GET"], url_path="metrics")
    def metrics_totals(self, *args, **kwargs):
        instance: EventDefinition = self.get_object()

        query_usage_30_day = fetch_30day_event_queries(
            team=self.team,
            event_name=instance.name,
        )

        return response.Response(
            {
                "query_usage_30_day": query_usage_30_day,
            }
        )

    @extend_schema(
        description=(
            "The resources that use this event, directly or through an action that matches it: insights, experiments,"
            " shared metrics, actions, cohorts, hog functions, workflows and surveys."
            f" Lists {REFERENCE_CAP} at most, and leaves out deleted and archived resources and the ones you can't view."
            " An API token lists only the types its scopes can read."
        ),
        responses={200: ResourceReferenceSerializer(many=True)},
    )
    @action(
        detail=True,
        methods=["GET"],
        url_path="references",
        required_scopes=["event_definition:read"],
        pagination_class=None,
    )
    def references(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        if not self._definition_usage_section_enabled():
            raise exceptions.NotFound()
        instance: EventDefinition = self.get_object()
        # `event_definition:read` alone must not reveal the names and creators of insights, cohorts and the rest.
        readable = [
            reference_type
            for reference_type, scope in REFERENCE_READ_SCOPES.items()
            if not scopes_caller_lacks(request, [scope])
        ]
        refs = find_event_references(team=self.team, event=instance.name, types=readable)
        return response.Response(ResourceReferenceSerializer(refs, many=True).data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "name",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="The exact event name to look up",
            ),
        ],
        responses={200: EventDefinitionSerializer},
    )
    @action(detail=False, methods=["GET"], url_path="by_name", required_scopes=["event_definition:read"])
    def by_name(self, request, *args, **kwargs):
        """Get event definition by exact name"""
        event_name = request.query_params.get("name")

        if not event_name:
            return response.Response(
                {"detail": "Query parameter 'name' is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            event_def = self._get_event_definition(name=event_name, effective_project_id=self.project_id)
        except EventDefinition.DoesNotExist:
            event_def = None

        if not event_def:
            return response.Response(
                {"detail": f"Event definition with name '{event_name}' not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = self.get_serializer(event_def)
        return response.Response(serializer.data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "names",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                many=True,
                description=(
                    "Optional: restrict the response to these event names. "
                    "Repeat the parameter for multiple names (e.g. `?names=a&names=b`). "
                    "When omitted, returns every team-configured primary property."
                ),
            ),
        ],
        responses={200: PrimaryPropertiesResponseSerializer},
    )
    @action(detail=False, methods=["GET"], url_path="primary_properties", required_scopes=["event_definition:read"])
    def primary_properties(self, request, *args, **kwargs):
        """Resolve team-configured primary properties for event definitions.

        The response only contains entries where a non-null primary_property is set on the
        EventDefinition. Callers should fall back to the core taxonomy defaults client-side
        for names not present in the response.
        """
        queryset = (
            EventDefinition.objects.alias(effective_project_id=effective_project_id_expr())
            .filter(effective_project_id=self.project_id, primary_property__isnull=False)
            .exclude(primary_property="")
        )

        names = [name for name in request.query_params.getlist("names") if name]
        if names:
            queryset = queryset.filter(name__in=list(set(names)))

        rows = queryset.values_list("name", "primary_property")
        return response.Response({"primary_properties": dict(rows)})


def fetch_30day_event_queries(
    team: Team,
    event_name: str,
) -> int:
    """
    Calculate the total number of views for a specific event
    """
    cache_key = f"event_definition:event_views_total:{team.pk}:{event_name}"
    cached_result = get_safe_cache(cache_key)
    if cached_result is not None:
        return cached_result

    clickhouse_kwargs: dict[str, Any] = {
        "team_id": team.pk,
        "app_source": "event_usage",
        "metric_name": "viewed",
        "instance_id": f"event:{event_name}",
        "after": relative_date_parse("30d", team.timezone_info).strftime("%Y-%m-%dT%H:%M:%S"),
    }

    clickhouse_query = f"""
        SELECT
            sum(count) as count
        FROM app_metrics2
        WHERE team_id = %(team_id)s
        AND app_source = %(app_source)s
        AND timestamp >= toDateTime64(%(after)s, 6)
        AND instance_id = %(instance_id)s
        AND metric_name = %(metric_name)s
    """

    results = sync_execute(clickhouse_query, clickhouse_kwargs)

    if not isinstance(results, list):
        raise ValueError("Unexpected results from ClickHouse")

    total = results[0][0] if results else 0

    cache.set(cache_key, total, timeout=24 * 60 * 60)  # 24 hours

    return total
