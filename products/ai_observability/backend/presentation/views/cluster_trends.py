from typing import Any

from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from posthog.api.documentation import _FallbackSerializer
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin

from ...facade import clustering, clustering_contracts
from .trace_resource import TraceResourceSchema, request_user


class ClusterTrendsViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    scope_object = "ai_observability_clusters"
    requires_resource_level_access = True
    serializer_class = _FallbackSerializer
    schema = TraceResourceSchema()

    @validated_request(
        responses={200: clustering_contracts.ClusterTrendHistory},
        operation_id="ai_observability_cluster_trends_retrieve",
    )
    def list(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        """Daily cluster shares and changes for the project's enrolled clustering jobs."""
        try:
            history = clustering.get_cluster_trend_history(self.team, request_user(request))
        except clustering.ClustersAccessDeniedError as error:
            raise PermissionDenied("You do not have viewer access to this resource.") from error
        return Response(history.model_dump(mode="json", by_alias=True))
