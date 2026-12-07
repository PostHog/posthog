import uuid
from datetime import datetime, timedelta
from typing import Any

from django.utils.timezone import now

from drf_spectacular.utils import extend_schema, extend_schema_serializer, extend_schema_view
from rest_framework import serializers, viewsets
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.rate_limit import ReplayVisionClustersBurstRateThrottle, ReplayVisionClustersSustainedRateThrottle

from products.replay_vision.backend.api.cloud_only import ReplayVisionCloudOnly
from products.replay_vision.backend.api.filters import CsvField, DateBoundField
from products.replay_vision.backend.experiment_variants import UNATTRIBUTED_VARIANT
from products.replay_vision.backend.scanner_access import readable_scanner_ids_in_scope
from products.replay_vision.backend.semantic_clusters import (
    EXAMPLES_PER_CLUSTER,
    ClusterKind,
    ClusterOrder,
    ClusterPage,
    ClusterScope,
    ClusterStatus,
    ClusterWindow,
    cluster_scanner_id,
    summarize_clusters,
)

DEFAULT_CLUSTER_WINDOW = timedelta(days=30)
# Clusters with no member for this long are pruned, so a longer window would undercount.
MAX_CLUSTER_WINDOW = timedelta(days=90)
# Counted live across every scanner, so a window past this reads too many rows for one request.
MAX_CROSS_SCANNER_WINDOW = timedelta(days=30)
MAX_CLUSTER_LIMIT = 100


class ClusterQuerySerializer(serializers.Serializer):
    scanner_id = serializers.UUIDField(
        required=False,
        help_text="Only this scanner's clusters. Defaults to every scanner you can read.",
    )
    date_from = DateBoundField(
        end_of_range=False,
        required=False,
        help_text=(
            "Count members from this time: ISO 8601 or relative like `-7d`. Defaults to `-30d`. "
            "The window spans at most 90 days with `scanner_id`, and at most 30 days without it."
        ),
    )
    date_to = DateBoundField(
        end_of_range=True,
        required=False,
        help_text="Count members up to this time: ISO 8601, relative, or `now`. Defaults to now.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        current: datetime = self.context["now"]
        date_to = attrs.get("date_to") or current.astimezone(self.context["timezone_info"])
        date_from = attrs.get("date_from") or date_to - DEFAULT_CLUSTER_WINDOW
        if date_from >= date_to:
            raise serializers.ValidationError({"date_from": "Must be before `date_to`."})
        # Three calendar months can run to 92 days, so the cap leaves room for `-3m`.
        if date_to - date_from > MAX_CLUSTER_WINDOW + timedelta(days=3):
            raise serializers.ValidationError(
                {"date_from": f"The window can span at most {MAX_CLUSTER_WINDOW.days} days."}
            )
        # A single cluster lives on one scanner, so only a list without `scanner_id` reads across scanners.
        cross_scanner = attrs.get("scanner_id") is None and not self.context.get("one_cluster", False)
        if cross_scanner and date_to - date_from > MAX_CROSS_SCANNER_WINDOW + timedelta(days=1):
            raise serializers.ValidationError(
                {
                    "date_from": f"Without `scanner_id`, the window can span at most {MAX_CROSS_SCANNER_WINDOW.days} days."
                }
            )
        return {**attrs, "window": ClusterWindow(date_from=date_from, date_to=date_to)}


class GroupQuerySerializer(ClusterQuerySerializer):
    include_routine = serializers.BooleanField(
        default=False,
        help_text=(
            "Also count routine observations, so groups describe ordinary behavior and not only issues. "
            "Use it for experiment scanners, where the question is how each variant's users behave."
        ),
    )
    variant = CsvField(
        required=False,
        help_text=(
            "Experiment scanners only: count only members attributed to these variant keys (comma-separated). "
            f"`{UNATTRIBUTED_VARIANT}` matches members with no attributed variant."
        ),
    )
    by_variant = serializers.BooleanField(
        default=False,
        help_text="Split each group's window counts by experiment variant in `variants`. Use it on experiment scanners.",
    )


class _PageQueryFields(serializers.Serializer):
    order = serializers.ChoiceField(
        choices=ClusterOrder.choices,
        default=ClusterOrder.PEOPLE.value,
        help_text=(
            "`people` (distinct people affected), `observations` (member count), `growth` (members gained over "
            "the same-length window before `date_from`), or `recent` (newest member first)."
        ),
    )
    limit = serializers.IntegerField(default=20, min_value=1, max_value=MAX_CLUSTER_LIMIT, help_text="Page size.")
    offset = serializers.IntegerField(default=0, min_value=0, help_text="Rows to skip, for the next page.")


class ClusterListQuerySerializer(ClusterQuerySerializer, _PageQueryFields):
    pass


class GroupListQuerySerializer(GroupQuerySerializer, _PageQueryFields):
    pass


class VariantCountSerializer(serializers.Serializer):
    key = serializers.CharField(help_text=f"The variant key, or `{UNATTRIBUTED_VARIANT}` for members with none.")
    observation_count = serializers.IntegerField(help_text="The group's members in this variant in the window.")
    people_count = serializers.IntegerField(help_text="Distinct people among them.")


class ClusterSerializer(serializers.Serializer):
    id = serializers.UUIDField(
        help_text="The cluster id. Pass it as `theme` or `group` to `vision-scanners-observations-list` to read members."
    )
    scanner_id = serializers.UUIDField(help_text="The scanner whose observations the cluster groups.")
    scanner_name = serializers.CharField(help_text="The scanner's name.")
    name = serializers.CharField(
        allow_null=True,
        help_text=(
            "A short model-written search phrase for a theme. Null for a group, and for a theme too small to be "
            "named; `example_summary` stands in."
        ),
    )
    status = serializers.ChoiceField(
        choices=ClusterStatus.choices,
        help_text=(
            "Where the cluster stands, from its members: `emerging` (first member this week), `active`, `fading` "
            "(last week under half of the week before) or `dormant` (no member for two weeks)."
        ),
    )
    observation_count = serializers.IntegerField(
        help_text="Readable observations in the window: issue observations, plus routine ones with `include_routine`."
    )
    people_count = serializers.IntegerField(
        help_text="Distinct people among them; a session without an identified person counts as one."
    )
    previous_observation_count = serializers.IntegerField(
        help_text="Members in the same-length window just before `date_from`, to compare the trend against."
    )
    first_seen = serializers.DateTimeField(help_text="When the window's oldest member was observed.")
    last_seen = serializers.DateTimeField(help_text="When the window's newest member was observed.")
    example_observation_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text=f"Up to {EXAMPLES_PER_CLUSTER} of the window's highest-ranked members, best first.",
    )
    example_summary = serializers.CharField(
        help_text="One-line summary of the best example; the readable label for a group, which has no name."
    )
    variants = VariantCountSerializer(
        many=True,
        help_text=(
            "The window's members split by experiment variant, largest first. Empty unless `by_variant` is set. "
            "Compare each variant's share of the group with its share of the scanner's sessions, since variants "
            "are sampled at different rates."
        ),
    )


@extend_schema_serializer(many=False)
class ClusterListSerializer(serializers.Serializer):
    results = ClusterSerializer(many=True, help_text="Clusters with at least one member in the window.")
    has_more = serializers.BooleanField(help_text="Whether another page follows at `offset + limit`.")


class _ClusterViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    """Read-only summaries of one kind of cluster over the scanners the caller may read."""

    kind: ClusterKind
    query_serializer: type[ClusterQuerySerializer] = ClusterQuerySerializer
    list_query_serializer: type[ClusterQuerySerializer] = ClusterListQuerySerializer
    scope_object = "replay_scanner"
    required_scopes = ["replay_scanner:read", "session_recording:read"]
    scope_object_read_actions = ["list", "retrieve"]
    permission_classes = [ReplayVisionCloudOnly]
    throttle_classes = [ReplayVisionClustersBurstRateThrottle, ReplayVisionClustersSustainedRateThrottle]

    def _params(
        self, serializer_class: type[ClusterQuerySerializer], request: Request, *, one_cluster: bool
    ) -> dict[str, Any]:
        context = {"timezone_info": self.team.timezone_info, "now": now(), "one_cluster": one_cluster}
        params = serializer_class(data=request.query_params, context=context)
        params.is_valid(raise_exception=True)
        return {**params.validated_data, "now": context["now"]}

    def _summarize(
        self, params: dict[str, Any], scanner_id: uuid.UUID | None, cluster_id: uuid.UUID | None = None
    ) -> ClusterPage:
        return summarize_clusters(
            kind=self.kind,
            team_id=self.team_id,
            access=self.user_access_control,
            scanner_ids=readable_scanner_ids_in_scope(self.user_access_control, self.team_id, scanner_id),
            window=params["window"],
            order=ClusterOrder(params.get("order", ClusterOrder.PEOPLE)),
            limit=params.get("limit", 1),
            offset=params.get("offset", 0),
            cluster_id=cluster_id,
            scope=ClusterScope(
                include_routine=params.get("include_routine", False),
                variants=tuple(params.get("variant", ())),
            ),
            by_variant=params.get("by_variant", False),
            now=params["now"],
        )

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        params = self._params(self.list_query_serializer, request, one_cluster=False)
        page = self._summarize(params, params.get("scanner_id"))
        return Response(ClusterListSerializer({"results": page.results, "has_more": page.has_more}).data)

    def retrieve(self, request: Request, *args: Any, pk: str, **kwargs: Any) -> Response:
        params = self._params(self.query_serializer, request, one_cluster=True)
        try:
            cluster_id = uuid.UUID(pk)
        except ValueError:
            raise NotFound()
        # A cluster lives on one scanner, so reading only that scanner keeps a 90-day window cheap.
        scanner_id = cluster_scanner_id(self.kind, self.team_id, cluster_id)
        asked = params.get("scanner_id")
        if scanner_id is None or (asked is not None and asked != scanner_id):
            raise NotFound()
        page = self._summarize(params, scanner_id, cluster_id=cluster_id)
        # Not-found also covers a cluster with no readable member in the window.
        if not page.results:
            raise NotFound()
        return Response(ClusterSerializer(page.results[0]).data)


@extend_schema_view(
    list=extend_schema(
        description=(
            "Recurring kinds of issue in replay observations, each a broad cluster of one scanner's issue "
            "observations with a short model-written name. Use it to see what comes up often and what is growing."
        ),
        parameters=[ClusterListQuerySerializer],
        responses={200: ClusterListSerializer},
    ),
    retrieve=extend_schema(
        description="One search theme's counts and examples over the window.",
        parameters=[ClusterQuerySerializer],
        responses={200: ClusterSerializer},
    ),
)
class VisionThemeViewSet(_ClusterViewSet):
    kind = ClusterKind.THEME


@extend_schema_view(
    list=extend_schema(
        description=(
            "Groups of near-duplicate issue observations, each one scanner's sessions that tell the same story, "
            "such as one bug many people hit. Narrower than themes. Use it to find the issues that reach the most "
            "people."
        ),
        parameters=[GroupListQuerySerializer],
        responses={200: ClusterListSerializer},
    ),
    retrieve=extend_schema(
        description="One group's counts and examples over the window.",
        parameters=[GroupQuerySerializer],
        responses={200: ClusterSerializer},
    ),
)
class VisionGroupViewSet(_ClusterViewSet):
    kind = ClusterKind.GROUP
    query_serializer = GroupQuerySerializer
    list_query_serializer = GroupListQuerySerializer
