from typing import Any

from drf_spectacular.utils import OpenApiResponse
from rest_framework import serializers
from rest_framework.response import Response

from posthog.api.mixins import ValidatedRequest, validated_request

from ...facade import diagnostics
from ...facade.diagnostics_contracts import ToolTraceCallList
from .diagnostics_resource import RANGE_TOO_LONG_RESPONSE, SCOPE_RESPONSE, DiagnosticsViewSet
from .list_filters import MAX_SCOPE_TEXT_LENGTH
from .tools import ToolSelectionQuerySerializer
from .trace_resource import THROTTLED_RESPONSE


class ToolTraceCallsRequestSerializer(serializers.Serializer):
    key = serializers.CharField(
        trim_whitespace=False,
        max_length=MAX_SCOPE_TEXT_LENGTH,
        help_text="The tool's key, as the tools list hands it out.",
    )
    trace_ids = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False, max_length=MAX_SCOPE_TEXT_LENGTH),
        min_length=1,
        max_length=diagnostics.TOOL_TRACE_CALLS_MAX_TRACES,
        help_text=f"Up to {diagnostics.TOOL_TRACE_CALLS_MAX_TRACES} trace ids, as the traces list hands them out.",
    )


class ToolTraceCallsViewSet(DiagnosticsViewSet):
    scope_object_read_actions = ["create"]

    @validated_request(
        query_serializer=ToolSelectionQuerySerializer,
        request_serializer=ToolTraceCallsRequestSerializer,
        responses={
            200: OpenApiResponse(response=ToolTraceCallList),
            400: OpenApiResponse(description="The key, a parameter, the date range or a property filter is invalid."),
            403: SCOPE_RESPONSE,
            422: RANGE_TOO_LONG_RESPONSE,
            429: THROTTLED_RESPONSE,
        },
        operation_id="ai_observability_tools_trace_calls_create",
    )
    def create(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        """A read that writes nothing: how many times each trace called the tool in the date range and failed, with
        the latest of each. It takes the trace ids in the body because a page of them does not fit in a query string.
        Send the filters of the list the tool came from."""
        selection = self._selection(request)
        data = request.validated_data
        calls = self._read(
            request,
            lambda user: diagnostics.load_tool_trace_calls_list(
                self.team, user, selection, data["key"], data["trace_ids"]
            ),
        )
        return Response(calls.model_dump(mode="json", by_alias=True))
