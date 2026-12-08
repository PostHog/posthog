from typing import Any

from drf_spectacular.utils import OpenApiResponse
from rest_framework import status
from rest_framework.response import Response

from posthog.api.mixins import ValidatedRequest, validated_request

from ...facade import api, contracts
from .trace_ids import MalformedTraceIdSegmentError, decode_trace_id_segment
from .trace_resource import THROTTLED_RESPONSE, TRACE_ID_PARAMETER, TraceQuerySerializer, TraceResourceViewSet


class TraceDistributedTracesViewSet(TraceResourceViewSet):
    # The read checks which traces Tracing stores, so a key needs that product's scope as well.
    required_scopes = ["llm_analytics:read", "tracing:read"]

    @validated_request(
        query_serializer=TraceQuerySerializer,
        parameters=[TRACE_ID_PARAMETER],
        responses={
            200: OpenApiResponse(response=contracts.TraceDistributedTraces),
            400: OpenApiResponse(description="The timestamp hint or the encoded trace id is malformed."),
            403: OpenApiResponse(description="The API key lacks a scope."),
            429: THROTTLED_RESPONSE,
        },
        operation_id="ai_observability_traces_distributed_traces_retrieve",
    )
    def list(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        """The distributed traces in Tracing that the AI trace and its steps link to."""
        try:
            trace_id = decode_trace_id_segment(self.trace_segment)
        except MalformedTraceIdSegmentError:
            return Response({"detail": "Malformed encoded trace id."}, status=status.HTTP_400_BAD_REQUEST)
        links = self._read(
            request, lambda user, hint: api.get_trace_distributed_traces(self.team, user, trace_id, hint)
        )
        return Response(links.model_dump(mode="json", by_alias=True))
