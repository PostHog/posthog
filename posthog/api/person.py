import re
import json
import uuid
import builtins
import dataclasses
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Optional, Union, cast  # noqa: UP035

from django.conf import settings
from django.db.models import TextChoices

import structlog
from dateutil.parser import parse as parse_datetime
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    extend_schema,
    extend_schema_field,
    extend_schema_serializer,
    extend_schema_view,
)
from opentelemetry import trace
from prometheus_client import Counter
from rest_framework import request, response, serializers, viewsets
from rest_framework.exceptions import APIException, MethodNotAllowed, NotFound, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import BaseRenderer
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework_csv import renderers as csvrenderers

from posthog.schema import ActionsNode, ActorsQuery, EventsNode, InsightActorsQuery, ProductKey, TrendsQuery

from posthog.hogql.constants import CSV_EXPORT_LIMIT
from posthog.hogql.errors import ExposedHogQLError

from posthog.api.capture import CaptureInternalError, capture_internal
from posthog.api.cdp_permissions import CDPPropertyAccessPermission
from posthog.api.documentation import PersonPropertiesSerializer
from posthog.api.fields import CoercedStringListField
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import BoundedLimitOffsetPagination
from posthog.api.property_value_metrics import PROPERTY_VALUES_DURATION
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import action, paging_params, parse_actor_property_filters, require_query_read_for_hogql_filters
from posthog.auth import PersonalAPIKeyAuthentication, ProjectSecretAPIKeyAuthentication
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.query_tagging import Feature, tag_queries
from posthog.errors import ExposedCHQueryError, QueryErrorCategory, classify_query_error
from posthog.event_usage import get_request_analytics_properties
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.hogql_queries.actor_strategies import PERSON_EMAIL_PROPERTY_KEYS, person_email_property_keys
from posthog.hogql_queries.properties_timeline import PropertiesTimeline
from posthog.hogql_queries.serialized_actors import SerializedPerson, get_serialized_people
from posthog.metrics import LABEL_TEAM_ID
from posthog.models import Person, Team, User
from posthog.models.activity_logging.activity_log import Change, Detail, load_activity, log_activity
from posthog.models.activity_logging.activity_page import activity_page_response, parse_activity_page_params
from posthog.models.async_deletion import AsyncDeletion, DeletionType
from posthog.models.person.bulk_delete import (
    DeletionRun,
    delete_persons_profile,
    queue_event_deletion_by_uuid,
    queue_person_event_deletion,
    queue_person_recording_deletion,
    queue_recording_deletion_by_distinct_id,
    resolve_persons_for_deletion,
)
from posthog.models.person.deletion import (
    find_orphaned_ch_persons,
    plan_orphan_data_erasure,
    tombstone_orphaned_ch_persons,
)
from posthog.models.person.missing_person import MissingPerson
from posthog.models.person.util import (
    get_distinct_ids_for_persons,
    get_person_by_distinct_id,
    get_person_by_pk_or_uuid,
    get_person_by_uuid,
    get_persons_by_uuids,
    get_persons_mapped_by_distinct_id,
)
from posthog.permissions import is_authenticated_via_project_secret_api_key, request_subject, scopes_caller_lacks
from posthog.personhog_client.caller_tag import personhog_caller_tag
from posthog.rate_limit import (
    ClickHouseBurstRateThrottle,
    PersonalOrProjectSecretApiKeyRateThrottle,
    ProjectSecretApiKeyTeamRateThrottle,
    UserOrEmailRateThrottle,
)
from posthog.renderers import SafeJSONRenderer
from posthog.schema_migrations.upgrade import upgrade
from posthog.slo.context import JsonValue, SloSpec, slo_operation
from posthog.slo.types import SloArea, SloOperation
from posthog.tasks.delete_persons import queue_person_deletion
from posthog.tasks.split_person import split_person
from posthog.utils import (
    format_query_params_absolute_url,
    is_anonymous_id,
    refresh_requested_by_client,
    relative_date_parse_with_delta_mapping,
    str_to_bool,
)
from posthog.uuidt import UUIDT

from products.access_control.backend.facade.api import property_key_overlaps_restriction, redact_restricted_properties
from products.ai_training.backend.facade.api import queue_person_training_deletion
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import get_all_cohort_ids_by_person_uuid
from products.messaging.backend.facade.transactional_email_log import hold_query_slots, transactional_emails_in_log
from products.workflows.backend.facade.api import get_workflow_names, get_workflow_view_access
from products.workflows.backend.facade.contracts import TRANSACTIONAL_EMAIL_ACTION_ID, MessageAsset
from products.workflows.backend.facade.message_assets import fetch_message_assets_for_person
from products.workflows.backend.presentation.views.message_assets import (
    MessageAssetSerializer,
    PersonEmailSerializer,
    PersonMessageAssetsRequestSerializer,
)

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)

DEFAULT_PAGE_LIMIT = 100

# The id reaches the ClickHouse query id and every query_log row for the request, so bound it.
# Cancelling matches on `query_id LIKE '<team_id>_<client_query_id>%'`, which makes an id holding
# `%` or `_` reach the team's other queries. The cancel endpoint takes any id with or without this
# param, so restricting the charset here would buy nothing and would reject ids like `req_1`.
CLIENT_QUERY_ID_MAX_LENGTH = 128

# Nginx's "Client Closed Request". Django and DRF have no name for it.
HTTP_CLIENT_CLOSED_REQUEST = 499


def tag_client_query_id(client_query_id: str | None) -> None:
    """Name this request's ClickHouse queries so the caller can cancel them by that id."""
    if not client_query_id:
        return
    if len(client_query_id) > CLIENT_QUERY_ID_MAX_LENGTH:
        raise ValidationError({"client_query_id": f"Must be at most {CLIENT_QUERY_ID_MAX_LENGTH} characters."})
    tag_queries(client_query_id=client_query_id)


# Sync with .../lib/constants.tsx and .../cdp/utils.ts
# It's almost certainly wrong to add more properties to this list, instead convince the user to send data to use with
# these properties, or use e.g. a CDP transformation to rewrite their events.
#
# If you do want to add new columns
# * add it to the places linked above
# * ensure it is materialized on US and EU prod
# * ensure the materialized columns have case-insensitive skip indexes
# * ensure that the text box search in the Persons scene is searching this column (using the Actors query)

PERSON_DEFAULT_DISPLAY_NAME_PROPERTIES = [
    "email",
    "name",
    "username",
]

API_PERSON_LIST_BYTES_READ_FROM_POSTGRES_COUNTER = Counter(
    "api_person_list_bytes_read_from_postgres",
    "An estimate of how many bytes we've read from postgres to return the person endpoint.",
    labelnames=[LABEL_TEAM_ID],
)

API_PERSON_LIST_SEARCH_COUNTER = Counter(
    "api_person_list_search_total",
    "Person list searches, by what answered them: an exact identifier, ClickHouse, or both.",
    labelnames=["answered_by"],
)


class PersonLimitOffsetPagination(BoundedLimitOffsetPagination):
    def get_paginated_response_schema(self, schema):
        return {
            "type": "object",
            "properties": {
                "next": {
                    "type": "string",
                    "nullable": True,
                    "format": "uri",
                    "example": "https://app.posthog.com/api/projects/{project_id}/accounts/?offset=400&limit=100",
                },
                "previous": {
                    "type": "string",
                    "nullable": True,
                    "format": "uri",
                    "example": "https://app.posthog.com/api/projects/{project_id}/accounts/?offset=400&limit=100",
                },
                "count": {"type": "integer", "example": 400},
                "results": schema,
            },
        }


def get_person_name(team: Team, person: Person) -> str:
    return get_person_name_helper(person.pk, person.properties, person.distinct_ids, team)


def get_person_name_helper(
    person_pk: int | str | uuid.UUID, person_properties: dict[str, str], distinct_ids: list[str], team: Team
) -> str:
    display_name = None
    for property in team.person_display_name_properties or PERSON_DEFAULT_DISPLAY_NAME_PROPERTIES:
        if person_properties and person_properties.get(property):
            display_name = person_properties.get(property)
            break
    if display_name:
        return display_name
    if len(distinct_ids) > 0:
        # Prefer non-UUID distinct IDs (presumably from user identification) over UUIDs
        return sorted(distinct_ids, key=is_anonymous_id)[0]
    return str(person_pk)


class PersonsWebBurstThrottle(UserOrEmailRateThrottle):
    scope = "persons_burst"
    rate = "180/minute"


class PersonsWebSustainedThrottle(UserOrEmailRateThrottle):
    scope = "persons_sustained"
    rate = "1200/hour"


class PersonsDeleteBurstThrottle(PersonalOrProjectSecretApiKeyRateThrottle):
    scope = "persons_delete_burst"
    rate = "480/minute"


class PersonsDeleteSustainedThrottle(PersonalOrProjectSecretApiKeyRateThrottle):
    scope = "persons_delete_sustained"
    rate = "4800/hour"


class PersonsDeleteTeamBurstThrottle(ProjectSecretApiKeyTeamRateThrottle):
    scope = "persons_delete_burst"
    rate = PersonsDeleteBurstThrottle.rate


class PersonsDeleteTeamSustainedThrottle(ProjectSecretApiKeyTeamRateThrottle):
    scope = "persons_delete_sustained"
    rate = PersonsDeleteSustainedThrottle.rate


class PersonUpdatePropertyRequestSerializer(serializers.Serializer):
    key = serializers.CharField(
        required=False, help_text="The property key to set. Pair it with 'value' to set one property."
    )
    value = serializers.JSONField(
        required=False, help_text="The property value. Can be a string, number, boolean, or object."
    )
    properties = serializers.DictField(
        required=False,
        child=serializers.JSONField(),
        help_text=(
            "Property keys and values to set together, instead of 'key' and 'value'. "
            "One request sets up to 1000 properties and emits a single $set event."
        ),
    )


# Matches the cap on the persons bulk-delete endpoint.
MAX_PROPERTY_KEYS_PER_REQUEST = 1000

# Capture refuses an event over the ~1 MB Kafka message limit, and _set_properties
# discards that failure, so an oversized request would answer 202 having written
# nothing. The headroom covers the event envelope around the properties.
MAX_PROPERTIES_PAYLOAD_BYTES = 900_000


@extend_schema_field(
    {
        "oneOf": [
            {"type": "string", "minLength": 1},
            {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
                "maxItems": MAX_PROPERTY_KEYS_PER_REQUEST,
            },
        ]
    }
)
class UnsetPropertyKeysField(CoercedStringListField):
    default_error_messages = {
        "invalid": "Provide '$unset' as a property key or a non-empty list of property keys.",
    }


class PersonDeletePropertyRequestSerializer(serializers.Serializer):
    def get_fields(self):
        fields = super().get_fields()
        # The handler reads validated_data["$unset"], so the field name must include the $ prefix.
        fields["$unset"] = UnsetPropertyKeysField(
            max_items=MAX_PROPERTY_KEYS_PER_REQUEST,
            help_text="A property key, or a list of property keys, to remove from this person.",
        )
        return fields


class PersonBulkDeleteRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="A list of PostHog person UUIDs to delete (max 1000).",
    )
    distinct_ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="A list of distinct IDs whose associated persons will be deleted (max 1000).",
    )
    delete_events = serializers.BooleanField(
        required=False,
        default=False,
        help_text="If true, queue deletion of all events associated with these persons.",
    )
    delete_recordings = serializers.BooleanField(
        required=False,
        default=False,
        help_text="If true, queue deletion of all recordings associated with these persons.",
    )
    keep_person = serializers.BooleanField(
        required=False,
        default=False,
        help_text="If true, keep the person records but delete their events and recordings.",
    )


class PersonBulkDeleteResponseSerializer(serializers.Serializer):
    persons_found = serializers.IntegerField(help_text="Number of persons matched by the provided IDs or distinct IDs.")
    persons_deleted = serializers.IntegerField(
        help_text="Number of person records deleted from the database during this request. "
        "0 if keep_person was true or if the deletion was queued (see persons_queued_for_deletion)."
    )
    persons_queued_for_deletion = serializers.IntegerField(
        help_text="Number of persons queued for deletion in the background. Their person records and "
        "distinct IDs are removed shortly after the request completes. 0 if keep_person was true."
    )
    events_queued_for_deletion = serializers.BooleanField(
        help_text="Whether event deletion was requested for the matched persons. "
        "If a deletion was already queued for a person, it will not be duplicated."
    )
    recordings_queued_for_deletion = serializers.BooleanField(
        help_text="Whether recording deletion was requested for the matched persons. "
        "If a deletion was already queued for a person, it will not be duplicated."
    )
    deletion_errors = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        help_text="Persons whose deletion did not fully complete in this request. Each entry contains 'person_uuid' "
        "and 'step', the deletion step that failed for that person. Failures are reported here rather than as an "
        "error status, so a 202 with entries means those persons were not deleted and the request should be "
        "retried for them. Two steps are exceptions, and retrying won't find these persons. For 'log_activity', "
        "the person was deleted, but the activity log entry was not written. For 'publish_clickhouse_tombstone', "
        "the person was deleted, but it can still show in analytics until a weekly cleanup job removes it. "
        "Always empty when the deletion was queued (see persons_queued_for_deletion). "
        "Contact support if this persists.",
    )


class PersonDeletionFailed(APIException):
    status_code = 503
    default_code = "person_deletion_failed"
    default_detail = "Couldn't delete this person. Try again, and if it keeps happening contact support."


def _no_person_deleted(summary: dict[str, Any]) -> bool:
    """True when persons matched, a delete was attempted, and none of them left the database.

    A ``log_activity`` failure never triggers this: the person is gone by then, and a retry would
    only find nothing to delete.
    """
    return summary["persons_found"] > 0 and summary["persons_deleted"] == 0 and bool(summary["deletion_errors"])


class PersonSplitRequestSerializer(serializers.Serializer):
    main_distinct_id = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "The distinct_id to **keep** on this person; every *other* distinct_id is moved "
            "to its own new single-id person. If omitted, the first distinct_id on the person "
            "is kept. The original person always retains its properties; to clear individual "
            "properties afterward, use the delete_property endpoint. "
            "To surgically *remove* one or more distinct_ids while leaving the merge intact, "
            "use `distinct_ids_to_split` instead — these parameters are inverses of each other "
            "and cannot be combined."
        ),
    )
    distinct_ids_to_split = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
        help_text=(
            "List of distinct_ids to **move off** this person onto new single-id persons. "
            "The original person keeps every other distinct_id and its properties. New persons "
            "are created with deterministic UUIDs derived from `(team_id, distinct_id)`. "
            "Cannot be combined with `main_distinct_id`."
        ),
    )


class PersonSplitResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(
        help_text=(
            "Always `true` when the split task was enqueued. The split itself runs "
            "asynchronously — a 201 response means the task was accepted, not that the "
            "merge state has already been updated."
        )
    )


class AsyncDeletionStatusSerializer(serializers.Serializer):
    person_uuid = serializers.CharField(
        source="key", help_text="The UUID of the person whose events are queued for deletion."
    )
    created_at = serializers.DateTimeField(help_text="When the deletion was requested.")
    status = serializers.SerializerMethodField(help_text="Current status: 'pending' or 'completed'.")
    delete_verified_at = serializers.DateTimeField(
        help_text="When the deletion was verified complete. Null if still pending.", allow_null=True
    )

    def get_status(self, obj: AsyncDeletion) -> str:
        return "completed" if obj.delete_verified_at else "pending"


class DeletionStatusQueryParamsSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=["pending", "completed", "all"],
        default="all",
        required=False,
    )
    person_uuid = serializers.UUIDField(required=False)


class DeletionStatusPagination(BoundedLimitOffsetPagination):
    default_limit = 100


# Keep in sync with `PersonStrategy.filter_conditions` and `TAG_BY_FIELD` in `PersonSearchMatchTags.tsx`.
class PersonSearchMatchField(TextChoices):
    DISTINCT_ID = "distinct_id", "Distinct ID"
    EMAIL = "email", "Email"
    NAME = "name", "Name"
    ID = "id", "Person ID"


@extend_schema_serializer(component_name="PersonRecord")
class PersonSerializer(serializers.HyperlinkedModelSerializer):
    name = serializers.SerializerMethodField(
        help_text="Display name derived from person properties (email, name, or username)."
    )

    class Meta:
        model = Person
        fields = [
            "id",
            "name",
            "distinct_ids",
            "properties",
            "created_at",
            "uuid",
            "last_seen_at",
        ]
        read_only_fields = ("id", "name", "distinct_ids", "created_at", "uuid", "last_seen_at")
        extra_kwargs = {
            "id": {"help_text": "Numeric person ID."},
            "uuid": {"help_text": "Unique identifier (UUID) for this person."},
            "properties": {"help_text": "Key-value map of person properties set via $set and $set_once operations."},
            "created_at": {"help_text": "When this person was first seen (ISO 8601)."},
            "last_seen_at": {"help_text": "Timestamp of the last event from this person, or null."},
        }

    def get_name(self, person: Person) -> str:
        team = self.context["get_team"]()
        return get_person_name(team, person)

    def to_representation(self, instance: Union[Person, MissingPerson]) -> dict[str, Any]:
        if isinstance(instance, Person):
            representation = super().to_representation(instance)
            representation["distinct_ids"] = sorted(representation["distinct_ids"], key=is_anonymous_id)
            restricted = self.context.get("restricted_person_properties")
            if restricted and representation.get("properties"):
                representation["properties"] = redact_restricted_properties(representation["properties"], restricted)
                representation["name"] = get_person_name_helper(
                    instance.pk,
                    representation["properties"],
                    representation["distinct_ids"],
                    self.context["get_team"](),
                )
            return representation
        elif isinstance(instance, MissingPerson):
            return {
                "id": None,
                "name": None,
                "distinct_ids": [instance.distinct_id],
                "properties": instance.properties,
                "created_at": None,
                "uuid": instance.uuid,
                "last_seen_at": None,
            }


# Schema only, since the list builds its rows as dicts. `matched_fields` is not read-only because
# the schema marks read-only fields as required.
@extend_schema_serializer(component_name="PersonListRecord")
class PersonListRecordSerializer(PersonSerializer):
    matched_fields = serializers.ListField(
        child=serializers.ChoiceField(choices=PersonSearchMatchField.choices),
        required=False,
        help_text="Only on a search result with `include_matched_fields`: the searched fields the term was found in.",
    )

    class Meta(PersonSerializer.Meta):
        fields = [*PersonSerializer.Meta.fields, "matched_fields"]


# person distinct ids can grow to be a very large list
# in the UI we don't need all of them, so we can limit the number of distinct ids we return
@extend_schema_serializer(component_name="MinimalPerson")
class MinimalPersonSerializer(PersonSerializer):
    distinct_ids = serializers.SerializerMethodField()

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_distinct_ids(self, person):
        return person.distinct_ids[:10]


class PersonPropertiesAtTimeMetadataSerializer(serializers.Serializer):
    """Serializer for the point-in-time query metadata."""

    queried_timestamp = serializers.CharField(help_text="The timestamp that was queried in ISO format")
    include_set_once = serializers.BooleanField(help_text="Whether $set_once operations were included")
    distinct_id_used = serializers.CharField(allow_null=True, help_text="The distinct_id parameter used in the request")
    person_id_used = serializers.CharField(allow_null=True, help_text="The person_id parameter used in the request")
    query_mode = serializers.CharField(help_text="Whether the query used 'distinct_id' or 'person_id' mode")
    distinct_ids_queried = serializers.ListField(
        child=serializers.CharField(), help_text="All distinct_ids that were queried for this person"
    )
    distinct_ids_count = serializers.IntegerField(help_text="Number of distinct_ids associated with this person")


class PersonPropertiesAtTimeResponseSerializer(serializers.Serializer):
    """Serializer for the point-in-time person properties response."""

    # Base PersonSerializer fields
    id = serializers.IntegerField(help_text="The person ID")
    name = serializers.CharField(help_text="The person's display name")
    distinct_ids = serializers.ListField(
        child=serializers.CharField(), help_text="All distinct IDs associated with this person"
    )
    properties = serializers.DictField(
        child=serializers.CharField(allow_blank=True, allow_null=True),
        help_text="Person properties as they existed at the specified time",
    )
    created_at = serializers.DateTimeField(help_text="When the person was first created")
    uuid = serializers.UUIDField(help_text="The person's UUID")
    last_seen_at = serializers.DateTimeField(help_text="When the person was last seen", allow_null=True)

    # Additional fields for point-in-time response
    point_in_time_metadata = PersonPropertiesAtTimeMetadataSerializer(
        help_text="Metadata about the point-in-time query"
    )


def _is_date_string(day: str | int) -> bool:
    if not isinstance(day, str):
        return False
    # The trends actors query parses the day with dateutil, so the same parse checks it here.
    try:
        parse_datetime(day)
    except (ValueError, OverflowError):
        return False
    return True


@extend_schema_field(InsightActorsQuery)  # type: ignore[arg-type]  # Supported by the Pydantic schema extension.
class InsightActorsQueryField(serializers.JSONField):
    """Types the field as an `InsightActorsQuery` in the OpenAPI schema. `validate_query` parses it."""


class PropertiesTimelineRequestSerializer(serializers.Serializer):
    query = InsightActorsQueryField(
        help_text=(
            "The actors query of the insight data point, as the persons modal sends it. The timeline reads the "
            "person's events in the data point's time window, and tracks the person properties that the series, "
            "the insight's filters and its breakdown use. The source must be a Trends query, and the selected "
            "series must be an events or actions series."
        )
    )

    def validate_query(self, value: Any) -> InsightActorsQuery:
        try:
            query = InsightActorsQuery.model_validate(upgrade(value) if isinstance(value, dict) else value)
        except (ValueError, TypeError):
            raise serializers.ValidationError("Provide a valid insight actors query.")
        if not isinstance(query.source, TrendsQuery):
            raise serializers.ValidationError("The properties timeline supports Trends insights only.")
        series_index = query.series or 0
        if not 0 <= series_index < len(query.source.series):
            raise serializers.ValidationError("The query's series index is out of range.")
        if not isinstance(query.source.series[series_index], EventsNode | ActionsNode):
            raise serializers.ValidationError("The properties timeline supports events and actions series only.")
        if query.source.aggregation_group_type_index is not None:
            # The actor is a person, so a group-aggregated source would read the group's properties.
            raise serializers.ValidationError("The properties timeline supports person aggregation only.")
        if query.day is not None and not _is_date_string(query.day):
            raise serializers.ValidationError("A Trends data point's day must be a date string.")
        return query


class PropertiesTimelinePointSerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField(
        help_text="The time of the first event in the window that has this combination of key property values."
    )
    properties = serializers.DictField(
        child=serializers.JSONField(), help_text="The person's properties as that event recorded them."
    )
    relevant_event_count = serializers.IntegerField(
        help_text="The number of the person's events in the window from this point until the next point."
    )


class PropertiesTimelineResponseSerializer(serializers.Serializer):
    points = PropertiesTimelinePointSerializer(
        many=True, help_text="One point for each change of the key property values, oldest first."
    )
    crucial_property_keys = serializers.ListField(
        child=serializers.CharField(),
        help_text="The key person properties: those the insight's query uses. Empty when it uses none.",
    )
    effective_date_from = serializers.DateTimeField(help_text="The start of the window, in the project's time zone.")
    effective_date_to = serializers.DateTimeField(help_text="The end of the window, in the project's time zone.")


# Not in `posthog/api/cohort.py` because that module cannot be imported here at module level: it
# reaches back into this one through `posthog/hogql_queries/actors_query_runner.py`.
class CohortMinimalSerializer(serializers.ModelSerializer):
    """Minimal serializer for cohort references, read by the person cohorts endpoint."""

    class Meta:
        model = Cohort
        fields = ["id", "name", "count"]


class PersonCohortsResponseSerializer(serializers.Serializer):
    results = CohortMinimalSerializer(many=True, help_text="Cohorts the person currently belongs to.")


_PERSON_ID_PARAMETER = OpenApiParameter(
    "id",
    OpenApiTypes.STR,
    location=OpenApiParameter.PATH,
    description="A unique value identifying this person. Accepts both numeric ID and UUID.",
)

_id_schema = extend_schema(parameters=[_PERSON_ID_PARAMETER])


# A send with no person attached is matched to a person by its distinct ID. The cap keeps the query small
# for a person with thousands of distinct IDs.
_MESSAGE_ASSET_DISTINCT_ID_LIMIT = 100

# Per-action distinct-id fetch caps for the person loaded by ``safely_get_object``. Listed actions
# read only one distinct_id (property updates) or none (``destroy``/``activity`` use the uuid/pk;
# ``properties_timeline``/``delete_events`` don't read distinct_ids), so the fetch is capped here.
# Any action not listed falls back to an unbounded fetch — the same default as the underlying client
# — which is what the full-set actions (``retrieve``, ``split``, ``delete_recordings``) need.
_GET_OBJECT_DISTINCT_ID_LIMITS: dict[str, int] = {
    "destroy": 0,
    "activity": 0,
    "properties_timeline": 0,
    "delete_events": 0,
    "update": 1,
    "partial_update": 1,
    "update_property": 1,
}


# A term shaped like a full email address or a UUID names one person, so an exact identifier
# hit answers the search. Shorter terms stay fuzzy: a partial numeric or alphanumeric ID often
# matches one person exactly while the user is still typing, and short-circuiting there would
# hide the other matches.
_COMPLETE_EMAIL_TERM = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _is_canonical_uuid(value: str) -> bool:
    # Only the dashed form counts, so the fast path answers the same terms the fuzzy search
    # matches. UUID() also accepts braced and undashed input, which no stored ID string carries.
    try:
        return str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _exact_identifier_hits(team_id: int, search: str) -> dict[str, list[str]]:
    """Resolve a search term as a person UUID or distinct ID, with the fields it matched; empty when it matches neither.

    Fuzzy person search reads every person row and distinct ID of the team, which is what times
    out on large projects. Identifiers resolve over personhog in milliseconds and hold no
    ClickHouse query slot, and pasted emails and IDs are most of what people search for.
    """
    term_is_uuid = _is_canonical_uuid(search)
    if not term_is_uuid and not _COMPLETE_EMAIL_TERM.match(search):
        return {}

    hits: dict[str, list[str]] = {}
    with personhog_caller_tag("persons/list-exact-identifier"):
        # A UUID term can be a person's own ID or an anonymous distinct ID, so try both.
        if term_is_uuid:
            by_uuid = get_person_by_uuid(team_id, search, distinct_id_limit=0)
            if by_uuid is not None:
                hits[str(by_uuid.uuid)] = [PersonSearchMatchField.ID.value]
        by_distinct_id = get_person_by_distinct_id(team_id, search, distinct_id_limit=0)
        if by_distinct_id is not None:
            hits.setdefault(str(by_distinct_id.uuid), []).append(PersonSearchMatchField.DISTINCT_ID.value)
    return hits


def _search_match_fields(search: str, person: SerializedPerson, known_fields: Collection[str] = ()) -> list[str]:
    # `known_fields` covers a matched distinct ID past the hydration cap.
    needle = search.lower()
    properties = person["properties"]
    checks = (
        (PersonSearchMatchField.DISTINCT_ID, any(needle in did.lower() for did in person["distinct_ids"])),
        (
            PersonSearchMatchField.EMAIL,
            any(needle in str(properties.get(key) or "").lower() for key in PERSON_EMAIL_PROPERTY_KEYS),
        ),
        (PersonSearchMatchField.NAME, needle in str(properties.get("name") or "").lower()),
        (PersonSearchMatchField.ID, needle in str(person["id"]).lower()),
    )
    return [field.value for field, holds_term in checks if holds_term or field.value in known_fields]


@extend_schema(extensions={"x-product": ProductKey.PERSONS})
@extend_schema_view(
    retrieve=_id_schema,
    update=_id_schema,
    partial_update=_id_schema,
    destroy=_id_schema,
)
class PersonViewSet(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    """
    This endpoint is meant for reading and deleting persons. To create or update persons, we recommend using the [capture API](https://posthog.com/docs/api/capture), the `$set` and `$unset` [properties](https://posthog.com/docs/product-analytics/user-properties), or one of our SDKs.
    """

    scope_object = "person"
    authentication_classes = [ProjectSecretAPIKeyAuthentication]
    psak_allowed_actions = ["bulk_delete"]
    renderer_classes = cast(
        tuple[type[BaseRenderer], ...],
        (*tuple(api_settings.DEFAULT_RENDERER_CLASSES), csvrenderers.PaginatedCSVRenderer),
    )
    parser_classes = [JSONParser]
    queryset = Person.objects.none()
    serializer_class = PersonSerializer
    pagination_class = PersonLimitOffsetPagination

    def get_throttles(self):
        if is_authenticated_via_project_secret_api_key(self.request):
            return [
                PersonsDeleteBurstThrottle(),
                PersonsDeleteSustainedThrottle(),
                PersonsDeleteTeamBurstThrottle(),
                PersonsDeleteTeamSustainedThrottle(),
            ]
        # API is commonly used for data deletion, so we want to throttle that less aggressively
        if isinstance(self.request.successful_authenticator, PersonalAPIKeyAuthentication):
            if self.action in ("destroy", "bulk_delete", "delete_events", "delete_recordings"):
                return [PersonsDeleteBurstThrottle(), PersonsDeleteSustainedThrottle()]
            else:
                return [ClickHouseBurstRateThrottle()]

        # We have seen issues in the past with the app hammering the API so for app authenticated requests
        # we still want some throttle protection
        return [
            PersonsWebBurstThrottle(),
            PersonsWebSustainedThrottle(),
        ]

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        from products.access_control.backend.property_access_control import get_restricted_property_names
        from products.event_definitions.backend.models import PropertyDefinition

        user = self.request.user if self.request.user.is_authenticated else None
        context["restricted_person_properties"] = get_restricted_property_names(
            team_id=self.team_id,
            user=user,
            property_type=PropertyDefinition.Type.PERSON,
        )
        return context

    def safely_get_object(self, queryset):
        person_id = self.kwargs[self.lookup_field]

        try:
            uuid.UUID(str(person_id))
        except ValueError:
            try:
                int(person_id)
            except (ValueError, TypeError):
                raise ValidationError(
                    f"The ID provided does not look like a personID. If you are using a distinctId, please use /persons?distinct_id={person_id} instead."
                )

        with personhog_caller_tag(f"persons/{self.action.replace('_', '-')}"):
            person = get_person_by_pk_or_uuid(
                self.team_id, str(person_id), distinct_id_limit=_GET_OBJECT_DISTINCT_ID_LIMITS.get(self.action)
            )
        if person is None:
            raise NotFound(detail="Person not found.")
        return person

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "email",
                OpenApiTypes.STR,
                description="Filter persons by email (exact match)",
                examples=[OpenApiExample(name="email", value="test@test.com")],
            ),
            OpenApiParameter(
                "distinct_id",
                OpenApiTypes.STR,
                description="Filter list by distinct id.",
            ),
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                description=(
                    "Search persons by email, name, person ID, or distinct ID. Partial values match. "
                    "When the term is a complete email address or UUID that exactly matches a distinct ID "
                    "or person ID, only that person is returned."
                ),
            ),
            OpenApiParameter(
                "include_matched_fields",
                OpenApiTypes.BOOL,
                description=(
                    "Tag each search result with `matched_fields`, the searched fields the term was found in. "
                    "A complete email address that exactly matches a distinct ID then returns that person first, "
                    "followed by every person whose email or name property contains the address."
                ),
            ),
            OpenApiParameter(
                "client_query_id",
                OpenApiTypes.STR,
                description=(
                    "Names the ClickHouse query this request runs. Send the same id to "
                    "`DELETE /api/projects/:project_id/query/:client_query_id/` to stop a search that is still "
                    "running. Up to 128 characters."
                ),
            ),
            PersonPropertiesSerializer(required=False),
        ],
        responses=PersonListRecordSerializer,
    )
    def list(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        tag_queries(product=ProductKey.PERSONS, feature=Feature.QUERY)
        client_query_id = request.GET.get("client_query_id")
        tag_client_query_id(client_query_id)
        team = self.team
        assert request.user.is_authenticated

        paging = paging_params(request)
        limit = paging.limit
        offset = paging.offset

        is_csv_request = self.request.accepted_renderer.format == "csv"
        if is_csv_request:
            limit, offset = CSV_EXPORT_LIMIT, 0
        elif not limit:
            limit = DEFAULT_PAGE_LIMIT
        else:
            # The view reads `limit` itself, so it applies the cap that the paginator states in the schema.
            limit = min(limit, PersonLimitOffsetPagination.max_limit)

        from posthog.hogql import ast  # noqa: PLC0415 — deferred to avoid a circular import at module load
        from posthog.hogql.query import execute_hogql_query  # noqa: PLC0415

        from posthog.hogql_queries.actors_query_runner import ActorsQueryRunner  # noqa: PLC0415

        person_properties: list[dict] = parse_actor_property_filters(request.GET.get("properties"))
        # The filters the handler adds itself (email, distinct_id) are not caller-supplied and need no extra scope.
        require_query_read_for_hogql_filters(request, person_properties)
        if request.GET.get("email"):
            person_properties.append(
                {"type": "person", "key": "email", "value": request.GET.get("email"), "operator": "exact"}
            )

        include_total = "include_total" in request.GET
        include_matched_fields = str_to_bool(request.GET.get("include_matched_fields"))
        search = (request.GET.get("search") or "").strip()
        tag_term = search if include_matched_fields else None
        # Nothing else narrows the result set, so an identifier that resolves over personhog is
        # already the whole first page, and a ClickHouse scan would add nothing. A tagged search
        # needs the hit on every page, because it leads the tagged sequence.
        can_answer_from_identifier = not person_properties and (offset == 0 or include_matched_fields)

        # This endpoint bypasses `QueryRunner.run()`, so nothing else measures how long it takes.
        # The search path is the slow one, so the shape of the request is recorded alongside the
        # duration. The search term itself is never recorded - it is user data.
        slo_properties: dict[str, JsonValue] = {
            "query_type": "ActorsQuery",
            "has_search": bool(request.GET.get("search")),
            "has_properties": bool(person_properties),
            "has_distinct_id": bool(request.GET.get("distinct_id")),
            # Only a caller that can cancel sends an id, which is what separates the command
            # palette's searches from the persons page's on the dashboard.
            "has_client_query_id": bool(client_query_id),
            "include_total": include_total,
            "is_csv": is_csv_request,
            "limit": limit,
            "offset": offset,
        }
        # The block wraps the identifier fast paths too, not just the ClickHouse one. Measuring
        # only the slow path would drop every fast answer out of the sample, so the endpoint would
        # look slower the more requests it answers without ClickHouse. `answered_by` separates them.
        with slo_operation(
            spec=SloSpec(
                # `User.distinct_id` is nullable, so fall back to the team like the query service does.
                distinct_id=request.user.distinct_id or str(team.uuid),
                area=SloArea.ANALYTIC_PLATFORM,
                operation=SloOperation.PERSONS_LIST,
                team_id=team.pk,
                sample_rate=settings.PERSONS_LIST_SLO_SAMPLE_RATE,
            ),
            properties=slo_properties,
        ) as slo:
            exact_hits: dict[str, list[str]] = {}
            email_property_search = False
            properties: list[dict] | dict[str, Any] = person_properties
            order_by = ["created_at DESC", "id DESC"]
            answered_by = "clickhouse"
            exact_distinct_id = request.GET.get("distinct_id")
            if exact_distinct_id:
                # Exact match on any of the person's distinct IDs; no matching person => no results.
                matched = get_person_by_distinct_id(team.pk, exact_distinct_id, distinct_id_limit=0)
                if matched is None:
                    # Return early: a constant-false predicate can't be pushed into the persons
                    # lazy table, so ClickHouse would still aggregate every person row for the
                    # team before filtering everything out.
                    slo.tag(answered_by="exact_identifier", result_count=0)
                    return self._person_list_response(
                        request, [], limit, offset, total_count=0 if include_total else None
                    )
                if can_answer_from_identifier and not search:
                    page = [str(matched.uuid)][offset : offset + limit]
                    slo.tag(answered_by="exact_identifier", result_count=len(page))
                    return self._person_list_response(
                        request,
                        page,
                        limit,
                        offset,
                        total_count=1 if include_total else None,
                        has_next=False,
                    )
                person_properties.append({"type": "hogql", "key": f"id = toUUID('{matched.uuid}')"})
            elif search:
                exact_hits = _exact_identifier_hits(team.pk, search) if can_answer_from_identifier else {}
                # An email can also sit in other persons' properties, which only ClickHouse searches.
                email_property_search = (
                    include_matched_fields and bool(exact_hits) and _COMPLETE_EMAIL_TERM.match(search) is not None
                )
                if exact_hits and not email_property_search:
                    API_PERSON_LIST_SEARCH_COUNTER.labels(answered_by="exact_identifier").inc()
                    page = list(exact_hits)[offset : offset + limit]
                    slo.tag(answered_by="exact_identifier", result_count=len(page))
                    return self._person_list_response(
                        request,
                        page,
                        limit,
                        offset,
                        total_count=len(exact_hits) if include_total else None,
                        has_next=len(exact_hits) > offset + limit,
                        tag_term=tag_term,
                        exact_hits=exact_hits,
                    )
                if email_property_search:
                    # The fuzzy search's property arms, without its slow distinct ID scan.
                    identifier_hit = " or ".join(f"id = toUUID('{person_uuid}')" for person_uuid in exact_hits)
                    properties = {
                        "type": "OR",
                        "values": [
                            {"type": "hogql", "key": identifier_hit},
                            *(
                                {"type": "person", "key": key, "value": search, "operator": "icontains"}
                                for key in (*person_email_property_keys(team), "name")
                            ),
                        ],
                    }
                    order_by = [f"({identifier_hit}) DESC", *order_by]
                    answered_by = "exact_identifier_and_email"
                API_PERSON_LIST_SEARCH_COUNTER.labels(answered_by=answered_by).inc()

            actors_query = ActorsQuery(
                select=["id"],
                properties=properties,
                search=None if email_property_search else search or None,
                orderBy=order_by,
                limit=limit,
                offset=offset,
            )
            # Use .calculate() (not .run()) — it applies the limit/offset paginator but skips the
            # insight-caching wrapper. With an id-only select there's no actor-column hydration, so
            # we still hydrate the person objects ourselves via get_serialized_people.
            user = cast(User, request.user)
            actors_runner = ActorsQueryRunner(team=team, query=actors_query, user=user)
            # ClickHouse can lag behind personhog or fail, so the hit leads the first page regardless.
            hit_leads_page = email_property_search and offset == 0
            actor_ids: list[Any] = []
            total_count: Optional[int] = None
            # A cancel kills every ClickHouse query the request has in flight, so both queries below
            # sit inside one handler.
            try:
                actor_ids = [row[0] for row in actors_runner.calculate().results]

                # If the undocumented include_total param is set to true, we'll return the total count of people
                # This is extra time and DB load, so we only do this when necessary, which is in PostHog 3000 navigation
                # TODO: Use a more scalable solution before PostHog 3000 navigation is released, and remove this param
                if include_total:
                    count_inner = actors_runner.to_query()
                    count_inner.limit = None
                    count_inner.offset = None
                    count_query = ast.SelectQuery(
                        select=[ast.Call(name="count", args=[])],
                        select_from=ast.JoinExpr(table=count_inner),
                    )
                    total_count = execute_hogql_query(count_query, team=team, user=user).results[0][0]
            except Exception as err:
                if classify_query_error(err) is QueryErrorCategory.CANCELLED:
                    # The caller killed this search, so there is no body to return and nothing went
                    # wrong. Raising would report a server error for every cancelled search.
                    #
                    # Returning also leaves the SLO block without an exception, so it records a
                    # success with however long the kill took. A cancel is not a failure, so the
                    # outcome stays as it is and this tag is what keeps an abandoned search from
                    # reading as a fast one in the latency percentiles.
                    slo.tag(cancelled=True)
                    return Response(status=HTTP_CLIENT_CLOSED_REQUEST)
                if not hit_leads_page:
                    raise
                # Degrade to the personhog hit instead of failing the request.
                capture_exception(err)
                slo.fail(error_type=type(err).__name__)
            finally:
                if email_property_search:
                    # The runner tags `has_search=False` because this query has no `search` field.
                    slo.tag(has_search=True)

            if hit_leads_page:
                listed = {str(actor_id) for actor_id in actor_ids}
                actor_ids = [*(hit for hit in exact_hits if hit not in listed), *actor_ids]

            slo.tag(answered_by=answered_by, result_count=len(actor_ids))
            return self._person_list_response(
                request, actor_ids, limit, offset, total_count=total_count, tag_term=tag_term, exact_hits=exact_hits
            )

    def _person_list_response(
        self,
        request: request.Request,
        person_uuids: builtins.list[Any],
        limit: int,
        offset: int,
        total_count: Optional[int] = None,
        has_next: Optional[bool] = None,
        tag_term: Optional[str] = None,
        exact_hits: Optional[Mapping[str, Collection[str]]] = None,
    ) -> Response:
        team = self.team
        exact_hits = exact_hits or {}
        with personhog_caller_tag("persons/list"):
            serialized_actors = get_serialized_people(team, person_uuids) if person_uuids else []

        restricted_person_properties = self.get_serializer_context().get("restricted_person_properties")
        if restricted_person_properties:
            for person_dict in serialized_actors:
                properties = person_dict.get("properties")
                if isinstance(properties, dict):
                    person_dict["properties"] = redact_restricted_properties(properties, restricted_person_properties)
                    person_dict["name"] = get_person_name_helper(
                        person_dict["id"], person_dict["properties"], person_dict["distinct_ids"], team
                    )

        # After the restriction, so no tag reveals a hidden property. CSV would turn the list into
        # per-row columns.
        if tag_term and self.request.accepted_renderer.format != "csv":
            for person_dict in serialized_actors:
                known_fields = exact_hits.get(str(person_dict["id"]), ())
                person_dict["matched_fields"] = _search_match_fields(tag_term, person_dict, known_fields)
        if exact_hits:
            # Hydration sorts by creation date.
            serialized_actors.sort(key=lambda person_dict: str(person_dict["id"]) not in exact_hits)

        # A full page means there may be more behind it. Callers that know the whole result set up
        # front say so instead, so a page that happens to fill the limit does not advertise an
        # empty page after it.
        _should_paginate = len(person_uuids) >= limit if has_next is None else has_next

        next_url = format_query_params_absolute_url(request, offset + limit) if _should_paginate else None
        previous_url = format_query_params_absolute_url(request, offset - limit) if offset - limit >= 0 else None

        # TEMPORARY: Work out usage patterns of this endpoint
        renderer = SafeJSONRenderer()
        size = len(renderer.render(serialized_actors))
        API_PERSON_LIST_BYTES_READ_FROM_POSTGRES_COUNTER.labels(team_id=team.pk).inc(size)

        return Response(
            {
                "results": serialized_actors,
                "next": next_url,
                "previous": previous_url,
                **({"count": total_count} if total_count is not None else {}),
            }
        )

    @extend_schema(
        exclude=True,  # NOTE: We exclude as we want to push people to use the more powerful bulk_delete endpoint
        parameters=[
            OpenApiParameter(
                "delete_events",
                OpenApiTypes.BOOL,
                description="If true, queue a task to delete all events for this person. The task does not run right away. It is batched with other deletions and runs weekly.",
                default=False,
            ),
        ],
    )
    def destroy(self, request: request.Request, pk=None, **kwargs):
        """
        Use this endpoint to delete individual persons. For bulk deletion, use the bulk_delete endpoint instead.
        """
        delete_events = "delete_events" in request.GET
        delete_recordings = "delete_recordings" in request.GET
        keep_person = "keep_person" in request.GET
        try:
            person = self.get_object()
        except NotFound:
            if keep_person or not self._delete_clickhouse_only_person(
                request, delete_events=delete_events, delete_recordings=delete_recordings
            ):
                raise
            return response.Response(status=202)

        try:
            # Convert query params to request data format expected by bulk_delete. This path stays
            # synchronous under the queued-deletion flag: the app deletes one person here and reloads
            # the list at once, so the person has to be gone when the response returns.
            summary = self._bulk_delete_persons(
                request=request,
                ids=[str(person.uuid)],
                delete_events=delete_events,
                delete_recordings=delete_recordings,
                keep_person=keep_person,
                allow_queued=False,
            )
            if _no_person_deleted(summary):
                step = summary["deletion_errors"][0]["step"]
                raise PersonDeletionFailed(
                    f"Couldn't delete this person. The {step} step failed. "
                    "Try again, and if it keeps happening contact support."
                )
            return response.Response(status=202)

        except Person.DoesNotExist:
            raise NotFound(detail="Person not found.")

    def _delete_clickhouse_only_person(
        self, request: request.Request, *, delete_events: bool, delete_recordings: bool
    ) -> bool:
        """Delete a person that ClickHouse still lists but the persons DB no longer holds as live.

        The persons list reads ClickHouse, so a person whose ClickHouse tombstone never landed stays visible
        while every persons-DB lookup misses. This writes the missing tombstone, the same repair as the
        fix_orphaned_ch_persons command, and returns False when ClickHouse has no live row for the id either.
        """
        try:
            person_uuid = str(uuid.UUID(str(self.kwargs[self.lookup_field])))
        except ValueError:
            return False
        orphans = find_orphaned_ch_persons(self.team_id, [person_uuid])
        if not orphans:
            return False

        result = tombstone_orphaned_ch_persons(self.team_id, orphans, dry_run=False)
        if result.skipped_live_persons:
            # A lagging replica missed a live person. The primary still holds it, so a retry deletes it normally.
            raise PersonDeletionFailed()
        logger.info("person_delete.clickhouse_only_person_tombstoned", team_id=self.team_id)

        actor = None if is_authenticated_via_project_secret_api_key(request) else cast(User, request.user)
        if delete_events:
            queue_event_deletion_by_uuid(self.team_id, [person_uuid], actor=actor)
        if delete_recordings:
            erasure = plan_orphan_data_erasure(self.team_id, [person_uuid])
            queue_recording_deletion_by_distinct_id(
                self.team_id,
                erasure.recording_distinct_ids,
                deleted_by=getattr(actor, "email", None) or "system",
                reason="person deletion",
            )
        return True

    @extend_schema(
        request=PersonBulkDeleteRequestSerializer,
        responses={202: PersonBulkDeleteResponseSerializer},
    )
    @action(methods=["POST"], detail=False, required_scopes=["person:write"])
    def bulk_delete(self, request: request.Request, pk=None, **kwargs):
        """
        This endpoint allows you to bulk delete persons, either by the PostHog person IDs or by distinct IDs. You can pass in a maximum of 1000 IDs per call. Only events captured before the request will be deleted.

        Person records are removed in the background shortly after the request returns, so a successful response reports them in `persons_queued_for_deletion` and `persons_deleted` is 0.
        """

        delete_events = bool(request.data.get("delete_events"))
        delete_recordings = bool(request.data.get("delete_recordings"))
        keep_person = bool(request.data.get("keep_person"))

        summary = self._bulk_delete_persons(
            request=request,
            distinct_ids=request.data.get("distinct_ids"),
            ids=request.data.get("ids"),
            delete_events=delete_events,
            delete_recordings=delete_recordings,
            keep_person=keep_person,
        )

        return response.Response(data=summary, status=202)

    def _bulk_delete_persons(
        self,
        request: request.Request,
        distinct_ids: builtins.list[str] | None = None,
        ids: builtins.list[str] | None = None,
        delete_events: bool = False,
        delete_recordings: bool = False,
        keep_person: bool = False,
        allow_queued: bool = True,
    ) -> dict[str, Any]:
        if distinct_ids and ids:
            raise ValidationError("You must provide either distinct_ids or ids, not both")
        if distinct_ids and len(distinct_ids) > 1000:
            raise ValidationError("You can only pass 1000 distinct_ids in one call")
        if ids and len(ids) > 1000:
            raise ValidationError("You can only pass 1000 ids in one call")
        if not distinct_ids and not ids:
            raise ValidationError("You need to specify either distinct_ids or ids")

        if is_authenticated_via_project_secret_api_key(request):
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=None,
                item_id=None,
                scope="Person",
                activity="bulk_delete_requested",
                detail=Detail(),
                was_impersonated=False,
            )

        if allow_queued and settings.PERSON_BULK_DELETE_ASYNC:
            return self._queue_bulk_delete_persons(
                request,
                distinct_ids=distinct_ids,
                ids=ids,
                delete_events=delete_events,
                delete_recordings=delete_recordings,
                keep_person=keep_person,
            )

        actor = None if is_authenticated_via_project_secret_api_key(request) else cast(User, request.user)
        persons = resolve_persons_for_deletion(self.team_id, ids, distinct_ids)
        if not keep_person or delete_recordings:
            queue_person_training_deletion(
                self.team_id,
                [*(distinct_ids or []), *(value for person in persons for value in person.distinct_ids)],
            )

        persons_deleted = 0
        errors: builtins.list[dict[str, str]] = []
        if not keep_person:
            # This path holds a web worker, so each saga call gets the request-path deadline.
            result = delete_persons_profile(
                self.team_id,
                persons,
                actor=actor,
                request=request,
                organization_id=self.organization.id,
                queue_ai_training_deletion=False,
                run=DeletionRun.fresh(rpc_timeout=settings.PERSON_DELETE_LIFECYCLE_REQUEST_TIMEOUT_MS / 1000),
            )
            persons_deleted = result.deleted_count
            errors = [
                {"person_uuid": str(failure.person_uuid), "step": failure.step.value}
                for failure in result.failures
                if failure.person_uuid is not None
            ]

        if delete_events:
            queue_person_event_deletion(self.team_id, persons, actor=actor)
        if delete_recordings:
            queue_person_recording_deletion(self.team_id, persons, actor=actor, queue_ai_training_deletion=False)

        return {
            "persons_found": len(persons),
            "persons_deleted": persons_deleted,
            "persons_queued_for_deletion": 0,
            "events_queued_for_deletion": delete_events and len(persons) > 0,
            "recordings_queued_for_deletion": delete_recordings and len(persons) > 0,
            "deletion_errors": errors,
        }

    def _queue_bulk_delete_persons(
        self,
        request: request.Request,
        *,
        distinct_ids: builtins.list[str] | None,
        ids: builtins.list[str] | None,
        delete_events: bool,
        delete_recordings: bool,
        keep_person: bool,
    ) -> dict[str, Any]:
        """Resolve persons without their distinct IDs and hand every distinct-ID-dependent step to Celery."""
        actor = None if is_authenticated_via_project_secret_api_key(request) else cast(User, request.user)
        persons = resolve_persons_for_deletion(self.team_id, ids, distinct_ids, with_distinct_ids=False)
        # A requested distinct ID with no person row can still own replay sessions. The task covers
        # every distinct ID of each resolved person, so only those unmatched IDs are handed over.
        matched = {distinct_id for person in persons for distinct_id in person.distinct_ids}
        unmatched = [distinct_id for distinct_id in distinct_ids or [] if distinct_id not in matched]
        if delete_events:
            queue_person_event_deletion(self.team_id, persons, actor=actor)
        persons_queued = queue_person_deletion(
            self.team_id,
            persons,
            delete_profile=not keep_person,
            delete_recordings=delete_recordings,
            actor=actor,
            request=request,
            organization_id=self.organization.id,
            unmatched_distinct_ids=unmatched,
        )
        return {
            "persons_found": len(persons),
            "persons_deleted": 0,
            "persons_queued_for_deletion": persons_queued if not keep_person else 0,
            "events_queued_for_deletion": delete_events and len(persons) > 0,
            "recordings_queued_for_deletion": delete_recordings and len(persons) > 0,
            "deletion_errors": [],
        }

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                description="Filter by deletion status: 'pending', 'completed', or 'all'.",
                required=False,
                enum=["pending", "completed", "all"],
            ),
            OpenApiParameter(
                "person_uuid",
                OpenApiTypes.UUID,
                description="Filter by a specific person UUID.",
                required=False,
            ),
        ],
        responses={200: AsyncDeletionStatusSerializer(many=True)},
    )
    @action(methods=["GET"], detail=False, required_scopes=["person:read"])
    def deletion_status(self, request: request.Request, **kwargs):
        """
        List the status of queued event deletions for persons. When you delete a person with `delete_events=true`, an async deletion is queued. Use this endpoint to check whether those deletions are still pending or have been completed.
        """
        params = DeletionStatusQueryParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)

        queryset = AsyncDeletion.objects.filter(
            team_id=self.team_id,
            deletion_type=DeletionType.Person,
        ).order_by("-created_at")

        status_filter = params.validated_data.get("status", "all")
        if status_filter == "pending":
            queryset = queryset.filter(delete_verified_at__isnull=True)
        elif status_filter == "completed":
            queryset = queryset.filter(delete_verified_at__isnull=False)

        person_uuid = params.validated_data.get("person_uuid")
        if person_uuid:
            queryset = queryset.filter(key=str(person_uuid))

        paginator = DeletionStatusPagination()
        page = paginator.paginate_queryset(queryset, request)
        serializer = AsyncDeletionStatusSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "key",
                OpenApiTypes.STR,
                description="The person property key to get values for (e.g., 'email', 'plan', 'role').",
                required=True,
            ),
            OpenApiParameter(
                "value",
                OpenApiTypes.STR,
                description="Optional search string to filter values (case-insensitive substring match).",
                required=False,
            ),
        ]
    )
    @action(methods=["GET"], detail=False, required_scopes=["person:read"])
    def values(self, request: request.Request, **kwargs) -> response.Response:
        from posthog.hogql_queries.property_values_query_runner import (
            CachedPropertyValuesQueryResponse,
            PropertyType,
            PropertyValuesQuery,
            PropertyValuesQueryResponse,
            PropertyValuesQueryRunner,
        )
        from posthog.hogql_queries.query_runner import ExecutionMode, execution_mode_from_refresh

        tag_queries(product=ProductKey.PERSONS, feature=Feature.QUERY)
        with (
            PROPERTY_VALUES_DURATION.labels(endpoint_type="person").time(),
            tracer.start_as_current_span("person_api_property_values") as span,
        ):
            key = request.GET.get("key")
            value = request.GET.get("value")

            span.set_attribute("team_id", self.team.pk)
            span.set_attribute("property_key", key or "")
            span.set_attribute("has_value_filter", value is not None)

            if not key or key.startswith("$virt"):
                span.set_attribute("result_count", 0)
                resp = response.Response({"results": [], "refreshing": False})
                resp["Cache-Control"] = "max-age=10"
                return resp

            tag_queries(product=ProductKey.PRODUCT_ANALYTICS, feature=Feature.QUERY)
            # Check field-level access control: return empty results for restricted properties
            from products.access_control.backend.property_access_control import get_restricted_property_names
            from products.event_definitions.backend.models import PropertyDefinition

            user = request.user if request.user.is_authenticated else None
            restricted = get_restricted_property_names(
                team_id=self.team.pk,
                user=user,
                property_type=PropertyDefinition.Type.PERSON,
            )
            if property_key_overlaps_restriction(key, restricted):
                span.set_attribute("result_count", 0)
                resp = response.Response({"results": [], "refreshing": False})
                resp["Cache-Control"] = "max-age=10"
                return resp

            refresh = refresh_requested_by_client(request)
            # The user rides along so HogQL property masking resolves their explicit
            # grants instead of the team-default rules, matching /api/query.
            runner = PropertyValuesQueryRunner(
                team=self.team,
                query=PropertyValuesQuery(
                    property_type=PropertyType.PERSON,
                    property_key=key,
                    search_value=value,
                ),
                user=user,
            )
            execution_mode = execution_mode_from_refresh(refresh)
            if execution_mode == ExecutionMode.CACHE_ONLY_NEVER_CALCULATE and not refresh:
                execution_mode = ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS
            # Convert here rather than in the runner, so QueryRunner.run() sees the original
            # ClickHouse error and can classify it and record it in the failure cache.
            # The failure cache serves remembered failures as APIException subclasses with
            # their own status codes, so they pass through uncaught. Matches /api/query.
            try:
                result = runner.run(
                    execution_mode, user=user, analytics_props=get_request_analytics_properties(request)
                )
            except ExposedCHQueryError as e:
                raise ValidationError(str(e), e.code_name)
            assert isinstance(result, (PropertyValuesQueryResponse, CachedPropertyValuesQueryResponse))
            is_refreshing = (
                isinstance(result, CachedPropertyValuesQueryResponse)
                and result.query_status is not None
                and not result.query_status.complete
            )
            results = [item.model_dump(exclude_none=True) for item in result.results]
            span.set_attribute("result_count", len(results))
            span.set_attribute("is_refreshing", is_refreshing)
            resp = response.Response({"results": results, "refreshing": is_refreshing})
            resp["Cache-Control"] = "max-age=10"
            return resp

    @extend_schema(
        description=(
            "Split distinct_ids off a merged person. Two mutually exclusive modes:\n\n"
            "- **`distinct_ids_to_split`** (recommended for surgical edits): moves only the "
            "listed distinct_ids off this person onto new single-id persons. The original "
            "person keeps every other distinct_id and its properties.\n"
            "- **`main_distinct_id`**: keeps only the specified distinct_id "
            "on this person; moves every *other* distinct_id off onto its own new person. If "
            "omitted, the first distinct_id is kept.\n\n"
            "The original person always retains its properties. To clear individual "
            "properties afterward, use the `delete_property` endpoint.\n\n"
            "The split runs asynchronously: a 201 response means the task was enqueued. "
            "A split-off person usually gets a UUID derived from `(team_id, distinct_id)`, "
            "but gets a random UUID when another person already holds that UUID, so do not "
            "compute it client-side. To find or delete a split-off person, look it up by its "
            "distinct_id once the task completes. Until then the distinct_id still resolves "
            "to the original person."
        ),
        request=PersonSplitRequestSerializer,
        responses={201: PersonSplitResponseSerializer},
        parameters=[_PERSON_ID_PARAMETER],
    )
    @action(methods=["POST"], detail=True, required_scopes=["person:write"])
    def split(self, request: request.Request, pk=None, **kwargs) -> response.Response:
        person: Person = self.get_object()
        distinct_ids = person.distinct_ids

        main_distinct_id = request.data.get("main_distinct_id")
        distinct_ids_to_split = request.data.get("distinct_ids_to_split")

        if distinct_ids_to_split is not None:
            if not isinstance(distinct_ids_to_split, list) or not all(
                isinstance(did, str) for did in distinct_ids_to_split
            ):
                raise ValidationError({"distinct_ids_to_split": "must be a list of strings"})
            if not distinct_ids_to_split:
                raise ValidationError({"distinct_ids_to_split": "must not be empty"})
            if main_distinct_id is not None:
                raise ValidationError("main_distinct_id cannot be combined with distinct_ids_to_split")
            unknown = set(distinct_ids_to_split) - set(distinct_ids)
            if unknown:
                raise ValidationError({"distinct_ids_to_split": f"not on this person: {sorted(unknown)}"})
            if set(distinct_ids) <= set(distinct_ids_to_split):
                raise ValidationError({"distinct_ids_to_split": "must leave at least one distinct ID on this person"})
        elif main_distinct_id and main_distinct_id not in distinct_ids:
            # An unknown main ID would split off every distinct ID and leave the person unreachable.
            raise ValidationError({"main_distinct_id": "not on this person"})

        split_person.delay(
            person.id,
            person.team_id,
            main_distinct_id,
            None,
            distinct_ids_to_split=distinct_ids_to_split,
        )

        activity_after: dict = {"distinct_ids": distinct_ids}
        if distinct_ids_to_split is not None:
            activity_after["distinct_ids_to_split"] = list(distinct_ids_to_split)

        log_activity(
            organization_id=self.organization.id,
            team_id=self.team.id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=person.id,
            scope="Person",
            activity="split_person",
            detail=Detail(
                name=str(person.uuid),
                changes=[
                    Change(
                        type="Person",
                        action="split",
                        after=activity_after,
                    )
                ],
            ),
        )

        return response.Response({"success": True}, status=201)

    @extend_schema(request=PersonUpdatePropertyRequestSerializer, parameters=[_PERSON_ID_PARAMETER])
    @action(methods=["POST"], detail=True, required_scopes=["person:write"])
    def update_property(self, request: request.Request, pk=None, **kwargs) -> response.Response:
        properties = request.data.get("properties")
        if properties is None:
            if "value" not in request.data:
                return Response(
                    {
                        "attr": "value",
                        "code": "This field is required.",
                        "detail": "required",
                        "type": "validation_error",
                    },
                    status=400,
                )
            if request.data.get("key") is None:
                return Response(
                    {
                        "attr": "key",
                        "code": "This field is required.",
                        "detail": "required",
                        "type": "validation_error",
                    },
                    status=400,
                )
            properties = {request.data["key"]: request.data["value"]}
        elif not isinstance(properties, dict) or not properties:
            raise ValidationError(
                {"properties": "Provide 'properties' as a non-empty object of property keys to values."}
            )
        elif len(properties) > MAX_PROPERTY_KEYS_PER_REQUEST:
            raise ValidationError(
                {"properties": f"Set at most {MAX_PROPERTY_KEYS_PER_REQUEST} properties in one request."}
            )

        payload_size = len(json.dumps(properties, default=str).encode())
        if payload_size > MAX_PROPERTIES_PAYLOAD_BYTES:
            raise ValidationError(
                {
                    "properties": f"Property values total {payload_size} bytes, over the "
                    f"{MAX_PROPERTIES_PAYLOAD_BYTES} byte limit for one request. Send them in smaller batches."
                }
            )

        non_writable = self._get_non_writable_person_properties(request)
        for key in properties:
            if key in non_writable:
                raise ValidationError(f'You do not have write access to the property "{key}".')
        self._set_properties(properties, request.user)
        return Response(status=202)

    @validated_request(PersonDeletePropertyRequestSerializer, parameters=[_PERSON_ID_PARAMETER])
    @action(methods=["POST"], detail=True, required_scopes=["person:write"])
    def delete_property(self, request: ValidatedRequest, pk=None, **kwargs) -> response.Response:
        # Only distinct_ids[0] is used (to attribute the property-update event), so bound the fetch to one.
        with personhog_caller_tag("persons/delete-property"):
            person = get_person_by_pk_or_uuid(self.team_id, pk, distinct_id_limit=1)
        if person is None:
            raise Person.DoesNotExist

        keys = request.validated_data["$unset"]

        non_writable = self._get_non_writable_person_properties(request)
        forbidden = sorted(set(keys) & non_writable)
        if forbidden:
            raise ValidationError(f"You do not have write access to the following properties: {', '.join(forbidden)}.")

        # distinct_ids can be empty for a person orphaned by a merge, or when a concurrent
        # merge lands between the person fetch and the distinct-id fetch (two separate RPCs).
        if not person.distinct_ids:
            raise ValidationError("This person has no distinct IDs, so its properties can't be removed.")

        event_name = "$delete_person_property"
        distinct_id = person.distinct_ids[0]
        timestamp = datetime.now(UTC)
        properties = {
            "$unset": keys,
        }

        try:
            result = capture_internal(
                token=self.team.api_token,
                event_name=event_name,
                event_source="person_viewset",
                distinct_id=distinct_id,
                timestamp=timestamp,
                properties=properties,
                process_person_profile=True,
            )
            result.raise_for_status()

        except CaptureInternalError as cre:
            logger.warning(
                "delete_person_property.capture_http_error",
                team_id=self.team_id,
                person_uuid=str(person.uuid),
                property_key=request.data.get("$unset"),
                status_code=cre.status_code,
            )
            return response.Response(
                {
                    "success": False,
                    "detail": "Unable to delete property",
                },
                status=cre.status_code or 502,
            )

        except Exception:
            logger.exception(
                "delete_person_property.capture_error",
                team_id=self.team_id,
                person_uuid=str(person.uuid),
                property_key=request.data.get("$unset"),
            )
            return response.Response(
                {
                    "success": False,
                    "detail": "Unable to delete property",
                },
                status=400,
            )

        log_activity(
            organization_id=self.organization.id,
            team_id=self.team.id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=person.id,
            scope="Person",
            activity="delete_property",
            detail=Detail(name=str(person.uuid), changes=[Change(type="Person", action="changed")]),
        )

        return response.Response({"success": True}, status=201)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "person_id",
                OpenApiTypes.STR,
                description="The person ID or UUID to get cohorts for.",
                required=True,
            ),
        ],
        responses={200: PersonCohortsResponseSerializer},
    )
    @action(methods=["GET"], detail=False, required_scopes=["person:read", "cohort:read"])
    def cohorts(self, request: request.Request, **kwargs) -> response.Response:
        # Only person.uuid is used below, so skip the distinct-id fetch entirely.
        with personhog_caller_tag("persons/cohorts"):
            person = get_person_by_pk_or_uuid(self.team_id, request.GET["person_id"], distinct_id_limit=0)
        if person is None:
            raise NotFound()
        cohort_ids = get_all_cohort_ids_by_person_uuid(str(person.uuid), self.team)

        # nosemgrep: idor-lookup-without-team, idor-taint-user-input-to-model-get (IDs from team-scoped ClickHouse query)
        cohorts = Cohort.objects.filter(pk__in=cohort_ids, deleted=False)

        return response.Response({"results": CohortMinimalSerializer(cohorts, many=True).data})

    @extend_schema(operation_id="persons_all_activity_retrieve")
    @action(methods=["GET"], url_path="activity", detail=False, required_scopes=["activity_log:read"])
    def all_activity(self, request: request.Request, **kwargs):
        page_params = parse_activity_page_params(request)

        activity_page = load_activity(
            scope="Person", team_id=self.team_id, limit=page_params.limit, page=page_params.page
        )
        return activity_page_response(activity_page, page_params.limit, page_params.page, request)

    @action(methods=["GET"], detail=True, required_scopes=["activity_log:read"])
    def activity(self, request: request.Request, pk=None, **kwargs):
        page_params = parse_activity_page_params(request)
        item_id = None
        if pk:
            person = self.get_object()
            item_id = person.pk

        activity_page = load_activity(
            scope="Person",
            team_id=self.team_id,
            item_ids=[item_id] if item_id else None,
            limit=page_params.limit,
            page=page_params.page,
        )
        return activity_page_response(activity_page, page_params.limit, page_params.page, request)

    def update(self, request, *args, **kwargs):
        """
        Only for setting properties on the person. "properties" from the request data will be updated via a "$set" event.
        This means that only the properties listed will be updated, but other properties won't be removed nor updated.
        If you would like to remove a property use the `delete_property` endpoint.
        """
        if request.data.get("properties") is None:
            return Response(
                {
                    "attr": "properties",
                    "code": "This field is required.",
                    "detail": "required",
                    "type": "validation_error",
                },
                status=400,
            )
        non_writable = self._get_non_writable_person_properties(request)
        if non_writable:
            blocked_keys = set(request.data["properties"].keys()) & non_writable
            if blocked_keys:
                raise ValidationError(
                    f"You do not have write access to the following properties: {', '.join(sorted(blocked_keys))}."
                )
        self._set_properties(request.data["properties"], request.user)
        return Response(status=202)

    @extend_schema(exclude=True)
    def create(self, *args, **kwargs):
        raise MethodNotAllowed(
            method="POST",
            detail="Creating persons via this API is not allowed. Please create persons by sending an $identify event. See https://posthog.com/docs/product-analytics/identify for details.",
        )

    def _get_non_writable_person_properties(self, request: request.Request) -> set[str]:
        from products.access_control.backend.property_access_control import get_non_writable_property_names
        from products.event_definitions.backend.models import PropertyDefinition

        user = request.user if request.user.is_authenticated else None
        return get_non_writable_property_names(
            team_id=self.team_id,
            user=user,
            property_type=PropertyDefinition.Type.PERSON,
        )

    def _set_properties(self, properties, user):
        instance = self.get_object()
        distinct_id = instance.distinct_ids[0]
        event_name = "$set"
        timestamp = datetime.now(UTC)
        properties = {
            "$set": properties,
        }

        try:
            result = capture_internal(
                token=self.team.api_token,
                event_name=event_name,
                event_source="person_viewset",
                distinct_id=distinct_id,
                timestamp=timestamp,
                properties=properties,
                process_person_profile=True,
            )
            result.raise_for_status()

        # Failures in this codepath are ignored
        except Exception:
            pass

        if self.organization.id:  # should always be true, but mypy...
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team.id,
                user=user,
                was_impersonated=is_impersonated(self.request),
                item_id=instance.pk,
                scope="Person",
                activity="updated",
                detail=Detail(changes=[Change(type="Person", action="changed", field="properties")]),
            )

    # PRAGMA: Methods for getting Persons via clickhouse queries
    @validated_request(
        request_serializer=PropertiesTimelineRequestSerializer,
        parameters=[_PERSON_ID_PARAMETER],
        responses={200: PropertiesTimelineResponseSerializer},
        summary="Get a person's properties timeline for an insight data point",
        description=(
            "Shows how the person's key properties changed within the time window of a Trends data point. The key "
            "properties are the person properties that the insight's query uses."
        ),
    )
    @action(methods=["POST"], detail=True, required_scopes=["person:read"])
    def properties_timeline(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        if request.user.is_anonymous or not self.team:
            return response.Response(data=[])

        person = self.get_object()
        tag_queries(product=ProductKey.PERSONS, feature=Feature.QUERY)
        try:
            properties_timeline = PropertiesTimeline().run(request.validated_data["query"], self.team, person)
        except ExposedHogQLError as error:
            # Covers both `QueryError` and the `SyntaxError` a malformed HogQL filter parses into.
            raise ValidationError({"query": [str(error)]})

        return response.Response(data=properties_timeline)

    @extend_schema(
        parameters=[PersonMessageAssetsRequestSerializer],
        responses=PersonEmailSerializer(many=True),
    )
    @action(
        methods=["GET"],
        detail=True,
        required_scopes=["person:read"],
        pagination_class=None,
        filter_backends=[],
        permission_classes=[CDPPropertyAccessPermission],
    )
    def emails(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        return self._message_assets_response(request, kind="email")

    @extend_schema(
        parameters=[PersonMessageAssetsRequestSerializer],
        responses=MessageAssetSerializer(many=True),
    )
    @action(
        methods=["GET"],
        detail=True,
        required_scopes=["person:read"],
        pagination_class=None,
        filter_backends=[],
        permission_classes=[CDPPropertyAccessPermission],
    )
    def push_notifications(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        return self._message_assets_response(request, kind="push")

    def _person_email(self, person: Person) -> Optional[str]:
        # Person properties come from ClickHouse, not from the personhog lookup that loaded the person.
        from posthog.hogql import ast  # noqa: PLC0415 — deferred to avoid a circular import at module load
        from posthog.hogql.parser import parse_select  # noqa: PLC0415
        from posthog.hogql.query import execute_hogql_query  # noqa: PLC0415

        results = execute_hogql_query(
            parse_select(
                "SELECT properties.email FROM persons WHERE id = {person_id} LIMIT 1",
                placeholders={"person_id": ast.Constant(value=str(person.uuid))},
            ),
            team=self.team,
            # A property rule can hide the email from this user. Without the user, only the team-wide rules apply.
            user=self.request.user,
            query_type="person_message_assets_email",
        ).results
        email = results[0][0] if results else None
        return email if isinstance(email, str) and email.strip() else None

    def _message_assets_response(self, request: request.Request, kind: str) -> response.Response:
        person = self.get_object()
        param_serializer = PersonMessageAssetsRequestSerializer(data=request.query_params)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        tag_queries(product=ProductKey.PERSONS, feature=Feature.QUERY)

        after_date, _, _ = relative_date_parse_with_delta_mapping(params["after"], self.team.timezone_info)
        before_date = None
        if params.get("before"):
            before_date, _, _ = relative_date_parse_with_delta_mapping(params["before"], self.team.timezone_info)

        data = fetch_message_assets_for_person(
            team_id=self.team_id,
            person_id=str(person.uuid),
            limit=params["limit"],
            offset=params["offset"],
            after=after_date,
            before=before_date,
            kind=kind,
            distinct_ids=person.distinct_ids[:_MESSAGE_ASSET_DISTINCT_ID_LIMIT],
            email=self._person_email(person) if kind == "email" else None,
        )
        # Single lookup for every workflow referenced by this page of rows so the tab shows
        # human-readable names instead of raw UUIDs. Deleted workflows drop out of the map
        # and the row's `function_name` stays empty — the frontend falls back to `function_id`.
        # HogFlow.id is a UUID column; ClickHouse function_id is a plain string, so the names come
        # back keyed by the string id.
        name_by_id = get_workflow_names(team_id=self.team_id, workflow_ids={row.function_id for row in data})
        enriched = [dataclasses.replace(row, function_name=name_by_id.get(row.function_id, "")) for row in data]
        if kind != "email":
            return response.Response(MessageAssetSerializer(enriched, many=True).data)
        return response.Response(PersonEmailSerializer(self._with_transactional_log(enriched), many=True).data)

    def _reads_workflows(self) -> bool:
        # The log's endpoints admit a reader of workflows as a whole, or of at least one workflow by a grant on it.
        workflows = Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id)
        subject = request_subject(self.request)
        if authorization.check(resource=workflows, action=Action.VIEW, subject=subject):
            return True
        granted = authorization.list_objects(resource=workflows, action=Action.VIEW, subject=subject)
        return granted.complete and not granted.excluded and bool(granted.ids)

    def _with_transactional_log(self, rows: Sequence[MessageAsset]) -> Sequence[MessageAsset]:
        sends = {
            row.invocation_id: row.function_id
            for row in rows
            if row.action_id == TRANSACTIONAL_EMAIL_ACTION_ID and UUIDT.is_valid_uuid(row.invocation_id)
        }
        # The log's own endpoints need hog_flow:read, so a token without it learns nothing of what the log keeps.
        if not sends or scopes_caller_lacks(self.request, ["hog_flow:read"]):
            return rows
        try:
            if not self._reads_workflows():
                return rows
            access = get_workflow_view_access(
                team_id=self.team_id, subject=request_subject(self.request), workflow_ids=set(sends.values())
            )
            with hold_query_slots(self.team):
                kept = transactional_emails_in_log(
                    self.team_id,
                    [(uuid.UUID(message_id), workflow_id) for message_id, workflow_id in sends.items()],
                    access=access,
                )
        except ConcurrencyLimitExceeded:
            # The log answers 429 while its slots are full, so the rows leave the field unset rather than report it.
            return rows
        except Exception as error:
            capture_exception(error)
            return rows
        return [
            dataclasses.replace(row, in_transactional_email_log=uuid.UUID(row.invocation_id) in kept)
            if row.action_id == TRANSACTIONAL_EMAIL_ACTION_ID and row.invocation_id in sends
            else row
            for row in rows
        ]

    @extend_schema(
        exclude=True,  # NOTE: We exclude as we want to push people to use the more powerful bulk_delete endpoint
        description="Queue deletion of all recordings associated with this person.",
    )
    @action(methods=["POST"], detail=True, required_scopes=["person:write"])
    def delete_recordings(self, request: request.Request, pk=None, **kwargs) -> response.Response:
        """
        [DEPRECATED] Queue deletion of all recordings for a person without deleting the person record itself.
        """
        try:
            person = self.get_object()
            queue_person_recording_deletion(self.team_id, [person], actor=cast(User, request.user))
            return response.Response(status=202)
        except Person.DoesNotExist:
            raise NotFound(detail="Person not found.")

    @extend_schema(
        exclude=True,  # NOTE: We exclude as we want to push people to use the more powerful bulk_delete endpoint
        description="Queue deletion of all events associated with this person. The task runs during non-peak hours.",
    )
    @action(methods=["POST"], detail=True, required_scopes=["person:write"])
    def delete_events(self, request: request.Request, pk=None, **kwargs) -> response.Response:
        """
        [DEPRECATED] Queue deletion of all events for a person without deleting the person record itself.
        The deletion task runs during non-peak hours.
        """
        try:
            person = self.get_object()
            queue_person_event_deletion(self.team_id, [person], actor=cast(User, request.user))
            return response.Response(status=202)
        except Person.DoesNotExist:
            raise NotFound(detail="Person not found.")

    @action(methods=["POST"], detail=False, url_path="batch_by_distinct_ids", required_scopes=["person:read"])
    def batch_by_distinct_ids(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        distinct_ids = request.data.get("distinct_ids", [])

        if not isinstance(distinct_ids, list) or len(distinct_ids) == 0:
            return response.Response({"results": {}})

        MAX_BATCH_SIZE = 200
        distinct_ids = distinct_ids[:MAX_BATCH_SIZE]

        with personhog_caller_tag("persons/batch-by-distinct-ids"):
            persons_by_distinct_id = get_persons_mapped_by_distinct_id(self.team_id, distinct_ids)

        # The mapped lookup carries only the matched distinct_id; fetch up to 10
        # per person with a bounded follow-up for display, rather than the
        # unbounded fetch get_persons_by_distinct_ids would do. A person may appear
        # under several requested ids, so update every copy.
        persons_by_id: dict[int, list[Person]] = {}
        for person in persons_by_distinct_id.values():
            persons_by_id.setdefault(person.id, []).append(person)
        if persons_by_id:
            with personhog_caller_tag("persons/batch-by-distinct-ids"):
                distinct_ids_by_person = get_distinct_ids_for_persons(
                    self.team_id, list(persons_by_id.keys()), limit_per_person=10
                )
            for person_id, persons in persons_by_id.items():
                ids = distinct_ids_by_person.get(person_id)
                if ids is not None:
                    for person in persons:
                        person._distinct_ids = ids

        serializer_context = {**self.get_serializer_context(), "get_team": lambda: self.team}
        results: dict[str, Any] = {
            distinct_id: MinimalPersonSerializer(person, context=serializer_context).data
            for distinct_id, person in persons_by_distinct_id.items()
        }
        return response.Response({"results": results})

    @action(methods=["POST"], detail=False, url_path="batch_by_uuids", required_scopes=["person:read"])
    def batch_by_uuids(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        uuids = request.data.get("uuids", [])

        if not isinstance(uuids, list) or len(uuids) == 0:
            return response.Response({"results": {}})

        MAX_BATCH_SIZE = 200
        uuids = uuids[:MAX_BATCH_SIZE]

        try:
            uuids = [str(uuid.UUID(u)) for u in uuids]
        except (ValueError, AttributeError):
            raise ValidationError("One or more UUIDs are invalid.")

        # MinimalPersonSerializer only renders 10 distinct_ids, so bound the fetch to match.
        with personhog_caller_tag("persons/batch-by-uuids"):
            persons = get_persons_by_uuids(self.team_id, uuids, distinct_id_limit=10)

        serializer_context = {**self.get_serializer_context(), "get_team": lambda: self.team}
        results: dict[str, Any] = {}
        for person in persons:
            results[str(person.uuid)] = MinimalPersonSerializer(person, context=serializer_context).data

        return response.Response({"results": results})

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="distinct_id",
                type=str,
                location=OpenApiParameter.QUERY,
                description="The distinct_id of the person (mutually exclusive with person_id)",
                required=False,
            ),
            OpenApiParameter(
                name="person_id",
                type=str,
                location=OpenApiParameter.QUERY,
                description="The person_id (UUID) to build properties for (mutually exclusive with distinct_id)",
                required=False,
            ),
            OpenApiParameter(
                name="timestamp",
                type=str,
                location=OpenApiParameter.QUERY,
                description="ISO datetime string for the point in time (e.g., '2023-06-15T14:30:00Z')",
                required=True,
            ),
            OpenApiParameter(
                name="include_set_once",
                type=bool,
                location=OpenApiParameter.QUERY,
                description="Whether to handle $set_once operations (default: false)",
                required=False,
            ),
        ],
        responses={
            200: PersonPropertiesAtTimeResponseSerializer,
            400: {"description": "Bad request - invalid parameters"},
            404: {"description": "Person not found"},
            500: {"description": "Internal server error"},
        },
        tags=["persons"],
    )
    @action(methods=["GET"], detail=False, required_scopes=["person:read"])
    def properties_at_time(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        """
        Get person properties as they existed at a specific point in time.

        This endpoint reconstructs person properties by querying ClickHouse events
        for $set and $set_once operations up to the specified timestamp.

        Query parameters:
        - distinct_id: The distinct_id of the person
        - timestamp: ISO datetime string for the point in time (e.g., "2023-06-15T14:30:00Z")
        - include_set_once: Whether to handle $set_once operations (default: false)
        """
        from posthog.models.person.point_in_time_properties import (
            build_person_properties_at_time,
            get_person_and_distinct_ids_for_identifier,
        )

        distinct_id = request.GET.get("distinct_id")
        person_id = request.GET.get("person_id")
        timestamp_str = request.GET.get("timestamp")
        include_set_once = request.GET.get("include_set_once", "false").lower() == "true"

        # Validate parameters
        if distinct_id and person_id:
            return response.Response(
                {"error": "Cannot provide both distinct_id and person_id - choose one"},
                status=400,
            )

        if not distinct_id and not person_id:
            return response.Response(
                {"error": "Must provide either distinct_id or person_id parameter"},
                status=400,
            )

        if not timestamp_str:
            return response.Response(
                {"error": "timestamp parameter is required (ISO format: 2023-06-15T14:30:00Z)"},
                status=400,
            )

        try:
            # Parse timestamp - support both with and without timezone
            if timestamp_str.endswith("Z"):
                timestamp = datetime.fromisoformat(timestamp_str[:-1]).replace(tzinfo=UTC)
            elif "+" in timestamp_str or timestamp_str.count("-") > 2:
                timestamp = datetime.fromisoformat(timestamp_str)
            else:
                timestamp = datetime.fromisoformat(timestamp_str).replace(tzinfo=UTC)
        except ValueError as e:
            identifier = distinct_id or person_id
            logger.warning(
                "Invalid timestamp format for %s %s: %s", "distinct_id" if distinct_id else "person_id", identifier, e
            )
            return response.Response(
                {"error": "Invalid timestamp format. Use ISO format like 2023-06-15T14:30:00Z"},
                status=400,
            )

        try:
            # Get person object and all distinct_ids in a single query
            person, distinct_ids_queried = get_person_and_distinct_ids_for_identifier(
                team_id=self.team_id,
                distinct_id=distinct_id,
                person_id=person_id,
            )

            if not person or not distinct_ids_queried:
                identifier = distinct_id or person_id
                identifier_type = "distinct_id" if distinct_id else "person_id"
                return response.Response(
                    {"error": f"Person with {identifier_type} '{identifier}' not found"},
                    status=404,
                )

            # Build point-in-time properties using the pre-fetched distinct_ids
            tag_queries(product=ProductKey.PERSONS, feature=Feature.QUERY, team_id=self.team_id)
            point_in_time_properties = build_person_properties_at_time(
                team=self.team,
                timestamp=timestamp,
                distinct_ids=distinct_ids_queried,
                include_set_once=include_set_once,
                user=cast(User, request.user),
            )

            serializer_context = {**self.get_serializer_context(), "get_team": lambda: self.team}
            person_data = PersonSerializer(person, context=serializer_context).data

            # The serializer only filtered the current properties, not these reconstructed ones.
            person_data["properties"] = redact_restricted_properties(
                point_in_time_properties, serializer_context.get("restricted_person_properties") or set()
            )

            # Add metadata about the point-in-time query
            person_data["point_in_time_metadata"] = {
                "queried_timestamp": timestamp.isoformat(),
                "include_set_once": include_set_once,
                "distinct_id_used": distinct_id,
                "person_id_used": person_id,
                "query_mode": "distinct_id" if distinct_id else "person_id",
                "distinct_ids_queried": distinct_ids_queried,
                "distinct_ids_count": len(distinct_ids_queried),
            }

            return response.Response(person_data)

        except Exception:
            identifier = distinct_id or person_id
            identifier_type = "distinct_id" if distinct_id else "person_id"
            logger.exception(
                "Failed to build person properties at time for %s %s",
                identifier_type,
                identifier,
                distinct_id=distinct_id,
                person_id=person_id,
                timestamp=timestamp_str,
            )
            return response.Response(
                {"error": f"Failed to retrieve person properties for {identifier_type} '{identifier}'"},
                status=500,
            )


class LegacyPersonViewSet(PersonViewSet):
    param_derived_from_user_current_team = "team_id"
