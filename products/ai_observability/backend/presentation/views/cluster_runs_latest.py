from typing import Any

from drf_spectacular.utils import OpenApiResponse
from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from posthog.api.documentation import _FallbackSerializer
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.clickhouse.query_tagging import Feature, tag_queries

from ...facade import clustering, clustering_contracts
from ..query_concurrency import query_concurrency_slots
from .trace_resource import THROTTLED_RESPONSE, TraceResourceSchema, request_user


class ClusterRunsLatestViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    scope_object = "ai_observability_clusters"
    scope_object_read_actions = ["list"]
    scope_object_write_actions: list[str] = []
    # Clusters are project-wide data, so only access to the whole resource opens them.
    requires_resource_level_access = True
    serializer_class = _FallbackSerializer
    schema = TraceResourceSchema()

    @validated_request(
        responses={
            200: OpenApiResponse(response=clustering_contracts.LatestClusterRun),
            403: OpenApiResponse(description="The user may not read the project's clusters, or the key lacks a scope."),
            429: THROTTLED_RESPONSE,
        },
        operation_id="ai_observability_cluster_runs_latest_retrieve",
    )
    def list(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        """The newest scheduled run of the project's preferred enabled traces clustering job, with its largest
        clusters, or why there is none."""
        tag_queries(feature=Feature.QUERY)
        user = request_user(request)
        try:
            with query_concurrency_slots(self.team):
                latest = clustering.get_latest_cluster_run(self.team, user)
        except clustering.ClustersAccessDeniedError as error:
            raise PermissionDenied("You do not have viewer access to this resource.") from error
        return Response(latest.model_dump(mode="json", by_alias=True))
