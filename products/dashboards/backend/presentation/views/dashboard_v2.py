import re
import json
from typing import Any, cast

from django.conf import settings
from django.http.response import HttpResponseBase

from drf_spectacular.utils import OpenApiResponse, extend_schema_field
from opentelemetry import trace
from rest_framework import exceptions, serializers, viewsets
from rest_framework.parsers import JSONParser

from posthog.schema import PropertyOperator

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.monitoring import Feature, monitor
from posthog.api.query import required_scopes_for_query_payload
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.streaming import streaming_response
from posthog.api.utils import action
from posthog.auth import SessionAuthentication
from posthog.models.user import User
from posthog.permissions import dashboard_v2_enabled

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.dashboards.backend.facade.api import (
    MAX_QUERIES_PER_BATCH,
    DashboardNotFound,
    DashboardNotViewable,
    QueryBatchBusy,
    query_batch_stream,
    viewable_dashboard_id,
)
from products.dashboards.backend.facade.contracts import QueryBatchInput, QueryBatchTarget
from products.dashboards.backend.facade.enums import (
    QueryBatchEngine,
    QueryBatchLanguage,
    QueryBatchPropertyType,
    QueryBatchTargetFormat,
    ResultFormat,
)

# W3C trace context, version 00: https://www.w3.org/TR/trace-context/#traceparent-header
_TRACEPARENT = re.compile(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}")


@extend_schema_field({"type": "object", "additionalProperties": True})
class _JSONObjectField(serializers.JSONField):
    def to_internal_value(self, data: Any) -> Any:
        if not isinstance(data, dict):
            raise serializers.ValidationError("Expected a JSON object.")
        return super().to_internal_value(data)


class QueryBatchTargetSerializer(serializers.Serializer):
    refId = serializers.CharField(max_length=200, help_text="The panel's ID for this query. Not used for caching.")
    language = serializers.ChoiceField(
        choices=QueryBatchLanguage.choices,
        help_text=(
            "'query': `query` is a PostHog query node as JSON, bare or as `{query: <query node>, filters?, "
            "variables?}`, as a PostHog dashboard sends to `/query`. 'insight' is a deprecated name for 'query'. "
            "'hogql': `query` is SQL that reads the time range through `{filters}`. 'promql' and 'logql': `query` "
            "is the expression, run as a range query over the panel's time range."
        ),
    )
    query = serializers.CharField(max_length=200_000, help_text="The query text, read according to `language`.")
    legend = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        max_length=1000,
        help_text="The series name template the panel draws. Returned unchanged on the target's line.",
    )
    format = serializers.ChoiceField(
        required=False,
        choices=QueryBatchTargetFormat.choices,
        help_text="How the panel draws the result. Returned unchanged on the target's line.",
    )
    engine = serializers.ChoiceField(
        required=False,
        choices=QueryBatchEngine.choices,
        help_text=(
            "For query and hogql targets: 'new' runs on the new events schema and materialized views. "
            "'classic', the default, runs as `/query` does."
        ),
    )


class QueryBatchTimeSerializer(serializers.Serializer):
    # `from` is a Python keyword, so the field is declared under another name and renamed in get_fields.
    from_ = serializers.CharField(max_length=100, help_text="Start of the range: `now-7d`, `now-30m`, or ISO 8601.")
    to = serializers.CharField(max_length=100, help_text="End of the range: `now`, `now-1h`, or ISO 8601.")

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        fields["from"] = fields.pop("from_")
        return fields


class QueryBatchPropertySerializer(serializers.Serializer):
    key = serializers.CharField(
        max_length=400, help_text="The property's name, such as `$browser`. `id` for a cohort filter."
    )
    type = serializers.ChoiceField(
        choices=QueryBatchPropertyType.choices,
        help_text=(
            "What `key` reads: an event, person, session or group property, or `cohort` to keep people in a cohort."
        ),
    )
    group_type_index = serializers.IntegerField(
        min_value=0,
        max_value=4,
        required=False,
        help_text="The group type a `group` property belongs to. Required for `group`, and ignored otherwise.",
    )
    operator = serializers.CharField(
        max_length=40, help_text="A PostHog property operator, such as `exact`, `is_not` or `icontains`."
    )
    value = serializers.ListField(
        # A property value is matched exactly, so surrounding spaces and an empty string are kept as sent.
        child=serializers.CharField(max_length=1000, trim_whitespace=False, allow_blank=True),
        required=False,
        max_length=100,
        help_text="The values the operator compares against. Left out for `is_set` and `is_not_set`.",
    )

    def validate_operator(self, value: str) -> str:
        if value not in {operator.value for operator in PropertyOperator}:
            raise serializers.ValidationError(f"Unknown property operator: {value!r}.")
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        kind = attrs["type"]
        if kind == QueryBatchPropertyType.GROUP:
            if "group_type_index" not in attrs:
                raise serializers.ValidationError({"group_type_index": "A group property needs its group type."})
            return attrs
        attrs.pop("group_type_index", None)
        if kind != QueryBatchPropertyType.COHORT:
            return attrs
        values = attrs.get("value") or []
        if (
            attrs["key"] != "id"
            or attrs["operator"] not in (PropertyOperator.IN_, PropertyOperator.NOT_IN)
            or len(values) != 1
            or not values[0].isdigit()
        ):
            raise serializers.ValidationError(
                "A cohort filter has key `id`, operator `in` or `not_in`, and one cohort id as its value."
            )
        # Cohort filters compare a cohort id, which HogQL reads as a number rather than a list of strings.
        return {**attrs, "value": int(values[0])}


class QueryBatchQuerySerializer(serializers.Serializer):
    target = QueryBatchTargetSerializer(help_text="What to run.")
    time = QueryBatchTimeSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "The panel's time range. Relative expressions keep the cache key the same across reloads. Left out, a "
            "query node runs over its own saved range, SQL has no date filter, and PromQL or LogQL covers the last hour."
        ),
    )
    variables = _JSONObjectField(
        required=False,
        allow_null=True,
        help_text=(
            "Dashboard variables by name, as `{name: {values: [...], all?: true}}`. PromQL fills in `$name`, SQL reads `{variables.name}` as a value, and a query "
            "node sets each SQL variable it declares with that `code_name`. Entries keyed by SQL variable ID, as "
            "`/query` takes in `variables_override`, pass through as they are."
        ),
    )
    interval = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=20,
        help_text=(
            "For insight targets that have an interval: minute, hour, day, week, month, quarter or year. For "
            "promql and logql targets, the smallest step, as a duration such as 1m or 5m."
        ),
    )
    maxDataPoints = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=10_000,
        help_text="For promql and logql targets: the most points per series. Sets the step with `interval`.",
    )
    swr = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Serve a stale cached result at once and recompute it in the background for the next read.",
    )
    cacheOnly = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Answer from the cache only, stale or not. Never runs or refreshes the query.",
    )
    tile = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=64,
        help_text="The tile this target belongs to. Only labels the query's run in the query log.",
    )
    properties = serializers.ListField(
        child=QueryBatchPropertySerializer(),
        required=False,
        max_length=50,
        help_text=(
            "Property filters around the panel, such as a dashboard's. They apply to query targets as dashboard "
            "filters do, and to hogql targets through `{filters}`. Ignored by promql and logql targets."
        ),
    )


class QueryBatchRequestSerializer(serializers.Serializer):
    queries = serializers.ListField(
        child=QueryBatchQuerySerializer(),
        allow_empty=False,
        max_length=MAX_QUERIES_PER_BATCH,
        help_text=f"The panels' queries, at most {MAX_QUERIES_PER_BATCH}.",
    )
    format = serializers.ChoiceField(
        choices=ResultFormat.choices,
        required=False,
        default=ResultFormat.RESULT,
        help_text=(
            "`result` returns each runner's own result. `frames` returns chart-ready frames for trends, metrics, "
            "PromQL, HogQL and LogQL targets, and the runner's result for kinds without frames, such as funnels."
        ),
    )
    dashboard = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text=(
            "The dashboard these panels sit on. Its queries then run as that dashboard's tiles, under the "
            "dashboard query limits. Never read for anything else."
        ),
    )


class DashboardV2ViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    """Reads for `dashboard-v2` boards whose panels hold their queries inline."""

    scope_object = "query"

    def dangerously_get_required_scopes(self, request, view) -> list[str] | None:
        if getattr(view, "action", None) != "query_batch":
            return None
        queries = request.data.get("queries") if isinstance(request.data, dict) else None
        if not isinstance(queries, list):
            return ["query:read"]
        scopes = {"query:read"}
        for item in queries:
            target = item.get("target") if isinstance(item, dict) else None
            if isinstance(target, dict) and target.get("language") == QueryBatchLanguage.LOGQL:
                scopes.add("logs:read")
            elif isinstance(target, dict):
                scopes.update(required_scopes_for_query_payload(_scoped_node(target)) or [])
        return sorted(scopes)

    @validated_request(
        request_serializer=QueryBatchRequestSerializer,
        responses={
            200: OpenApiResponse(
                description=(
                    "An `application/x-ndjson` stream with one JSON line per query, in the order each finishes: "
                    "`{i, refId, legend?, format?, result: {result | frames, format?, warnings?, canonical, "
                    "cache: {key, fetchedAt, stale, hit}, provenance: {mode, timeline}}, truncated?}` or "
                    "`{i, refId, legend?, format?, error}`, where `i` is the query's index. With the request's "
                    "`format` set to `frames`, `result.format` says whether the line holds `frames` "
                    "(`{name, labels, fields, meta: {interval, date_from, date_to, end}, hash}`) or the runner's "
                    "`result`. A `frames` line keeps the runner's `warnings`. `canonical` is the query text that ran. `truncated` is true when the result stopped "
                    "at its row limit. Blank lines are keep-alives."
                )
            )
        },
        description=(
            "Run many panels' queries in one request and stream each result back as it is ready. Every query is "
            "read as the requesting user, keyed by its content, and cached hits come first."
        ),
    )
    # JSON only: the scope check reads the raw body, so it must parse it the way the serializer does.
    @action(methods=["POST"], detail=False, parser_classes=[JSONParser])
    @monitor(feature=Feature.QUERY, endpoint="dashboard_v2_query_batch", method="POST")
    def query_batch(self, request: ValidatedRequest, **kwargs: Any) -> HttpResponseBase:
        if request.user.is_anonymous:
            raise exceptions.NotFound()
        # One request runs up to hundreds of queries, which no per-request API throttle accounts for.
        if not isinstance(request.successful_authenticator, SessionAuthentication):
            raise exceptions.PermissionDenied(
                "This endpoint is available only in the web app. Use /query with an API key."
            )
        user = cast(User, request.user)
        if not dashboard_v2_enabled(self.team, user):
            raise exceptions.NotFound()
        dashboard_id = request.validated_data.get("dashboard")
        if dashboard_id is not None:
            try:
                viewable_dashboard_id(
                    team_id=self.team.pk,
                    dashboard_id=dashboard_id,
                    user_access_control=UserAccessControl(user=user, team=self.team),
                )
            except (DashboardNotFound, DashboardNotViewable):
                # The same answer for both, so the endpoint does not reveal which dashboards exist.
                raise exceptions.NotFound("Dashboard not found.")
        inputs = [
            QueryBatchInput(
                target=QueryBatchTarget(
                    ref_id=item["target"]["refId"],
                    language=_language(item["target"]["language"]),
                    query=item["target"]["query"],
                    legend=item["target"].get("legend"),
                    format=QueryBatchTargetFormat(item["target"]["format"]) if "format" in item["target"] else None,
                    engine=QueryBatchEngine(item["target"]["engine"]) if "engine" in item["target"] else None,
                ),
                date_from=item["time"]["from"] if item.get("time") else None,
                date_to=item["time"]["to"] if item.get("time") else None,
                variables=item.get("variables"),
                interval=item.get("interval"),
                swr=item["swr"],
                cache_only=item["cacheOnly"],
                max_data_points=item.get("maxDataPoints"),
                tile=item.get("tile"),
                properties=[dict(prop) for prop in item.get("properties", [])] or None,
            )
            for item in request.validated_data["queries"]
        ]
        server_traceparent = _server_traceparent()
        try:
            stream = query_batch_stream(
                team=self.team,
                user=user,
                inputs=inputs,
                dashboard_id=dashboard_id,
                client_query_id=f"dashboard-v2-batch-{dashboard_id if dashboard_id is not None else 'none'}",
                asynchronous=settings.SERVER_GATEWAY_INTERFACE == "ASGI",
                traceparent=server_traceparent or _traceparent(request.headers.get("traceparent")),
                result_format=ResultFormat(request.validated_data["format"]),
            )
        except QueryBatchBusy:
            raise exceptions.Throttled(wait=5, detail="Too many dashboards are loading at once. Try again shortly.")
        return streaming_response(
            stream,
            content_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                # The ingress strips an inbound `traceparent`, so the browser learns the server's trace from this.
                **({"traceresponse": server_traceparent} if server_traceparent else {}),
            },
        )


def _language(value: str) -> QueryBatchLanguage:
    language = QueryBatchLanguage(value)
    return QueryBatchLanguage.QUERY if language == QueryBatchLanguage.INSIGHT else language


def _traceparent(header: str | None) -> str | None:
    # Only a well-formed header reaches the query tags, so a client cannot write arbitrary text into query_log.
    return header if header is not None and _TRACEPARENT.fullmatch(header) else None


def _server_traceparent() -> str | None:
    # https://www.w3.org/TR/trace-context-2/#traceresponse-header uses the traceparent format.
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None
    return f"00-{context.trace_id:032x}-{context.span_id:016x}-{context.trace_flags:02x}"


def _scoped_node(target: dict[str, Any]) -> object:
    if target.get("language") == QueryBatchLanguage.HOGQL:
        return {"kind": "HogQLQuery"}
    if target.get("language") == QueryBatchLanguage.PROMQL:
        return {"kind": "MetricsQuery"}
    text = target.get("query")
    if not isinstance(text, str):
        return None
    try:
        # Stripped as the serializer's CharField strips it, so the scope check sees the query that runs.
        parsed = json.loads(text.strip())
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed if isinstance(parsed.get("kind"), str) else parsed.get("query")
