from uuid import UUID

from drf_spectacular.utils import OpenApiResponse
from rest_framework import serializers, viewsets
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework_dataclasses.serializers import DataclassSerializer

from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import FacadeLimitOffsetPagination, facade_page_response
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import action

from products.error_tracking.backend.facade import (
    api as error_tracking_api,
    contracts,
)

BATCH_GET_MAX_RAW_IDS = 1000


class ErrorTrackingStackFrameSerializer(DataclassSerializer):
    class Meta:
        dataclass = contracts.ErrorTrackingStackFrame


class ErrorTrackingStackFrameBatchGetRequestSerializer(serializers.Serializer):
    raw_ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Raw frame IDs in 'hash/part' format to resolve in a single request. "
            f"Send at most {BATCH_GET_MAX_RAW_IDS} distinct IDs per request. "
            "Required when symbol_set is not set."
        ),
    )
    symbol_set = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Symbol set reference to scope the lookup to a single symbol set. Required when raw_ids is not set."
        ),
    )

    def validate_raw_ids(self, value: list[str]) -> list[str]:
        # One stack trace repeats a frame many times under recursion, so the cap counts distinct IDs.
        distinct = list(dict.fromkeys(value))
        if len(distinct) > BATCH_GET_MAX_RAW_IDS:
            raise serializers.ValidationError(
                f"Send at most {BATCH_GET_MAX_RAW_IDS} distinct raw IDs per request.", code="max_length"
            )
        return distinct

    def validate_symbol_set(self, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return str(UUID(value))
        except ValueError:
            raise serializers.ValidationError("Provide a valid symbol set ID.", code="invalid")

    def validate(self, attrs: dict) -> dict:
        if not attrs.get("raw_ids") and not attrs.get("symbol_set"):
            raise serializers.ValidationError("Provide raw_ids or symbol_set.", code="required")
        return attrs


class ErrorTrackingStackFrameBatchGetResponseSerializer(serializers.Serializer):
    results = ErrorTrackingStackFrameSerializer(many=True, help_text="Resolved stack frames for the requested raw IDs.")


class ErrorTrackingStackFrameViewSet(TeamAndOrgViewSetMixin, ForbidDestroyModel, viewsets.GenericViewSet):
    scope_object = "error_tracking"
    scope_object_read_actions = ["list", "retrieve", "batch_get"]
    scope_object_write_actions: list = []
    serializer_class = ErrorTrackingStackFrameSerializer
    pagination_class = FacadeLimitOffsetPagination

    def list(self, request, *args, **kwargs):
        return facade_page_response(self, lambda page: error_tracking_api.list_stack_frames(self.team.id, page=page))

    def retrieve(self, request, *args, pk=None, **kwargs):
        frame = error_tracking_api.get_stack_frame(self.team.id, pk)
        if frame is None:
            raise NotFound()
        return Response(self.get_serializer(frame).data)

    @validated_request(
        request_serializer=ErrorTrackingStackFrameBatchGetRequestSerializer,
        responses={200: OpenApiResponse(response=ErrorTrackingStackFrameBatchGetResponseSerializer)},
    )
    @action(methods=["POST"], detail=False)
    def batch_get(self, request: ValidatedRequest, **kwargs) -> Response:
        raw_ids = request.validated_data.get("raw_ids", [])
        symbol_set = request.validated_data.get("symbol_set")
        frames = error_tracking_api.batch_get_stack_frames(self.team.id, raw_ids, symbol_set)
        return Response({"results": self.get_serializer(frames, many=True).data})
