from typing import Any

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.documentation import PostHogAutoSchema
from posthog.api.routing import TeamAndOrgViewSetMixin

from products.replay_vision.backend.api.access import scanner_for_recording_derived_read
from products.replay_vision.backend.api.cloud_only import ReplayVisionCloudOnly
from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.scanner_access import accessible_observations
from products.replay_vision.backend.scanner_breakdown import scanner_breakdown_readout
from products.replay_vision.backend.scope.load import stored_scope


class TagShareSerializer(serializers.Serializer):
    tag = serializers.CharField(help_text="The tag, configured or freeform.")
    observations = serializers.IntegerField(help_text="Answers with this label that carried the tag.")


class BreakdownMixSerializer(serializers.Serializer):
    """The per-format aggregate. `kind` says which shape the rest of the object has.

    Only the keys of that kind are emitted, so a monitor's mix never carries a null `mean` that a
    reader could mistake for a scorer with no scores.
    """

    kind = serializers.CharField(help_text="monitor, classifier or scorer.")
    yes = serializers.IntegerField(required=False, help_text="Monitor: answers that said yes.")
    no = serializers.IntegerField(required=False, help_text="Monitor: answers that said no.")
    inconclusive = serializers.IntegerField(required=False, help_text="Monitor: answers that committed to neither.")
    other = serializers.IntegerField(
        required=False, help_text="Monitor: answers whose verdict is none of the three, so the parts reconcile."
    )
    observations = serializers.IntegerField(
        required=False, help_text="Classifier: answers with this label, the denominator of each tag's share."
    )
    tags = TagShareSerializer(many=True, required=False, help_text="Classifier: most-used tags first.")
    mean = serializers.FloatField(required=False, allow_null=True, help_text="Scorer: mean score.")
    minimum = serializers.FloatField(required=False, allow_null=True, help_text="Scorer: lowest score.")
    maximum = serializers.FloatField(required=False, allow_null=True, help_text="Scorer: highest score.")

    def to_representation(self, instance: Any) -> dict[str, Any]:
        full = super().to_representation(instance)
        return {key: value for key, value in full.items() if hasattr(instance, key)}


class BreakdownReadoutSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="The label the scope gave, such as an experiment variant key.")
    observations = serializers.IntegerField(help_text="Succeeded observations with this label.")
    distinct_people = serializers.IntegerField(help_text="Distinct people whose sessions carried this label.")
    mix = BreakdownMixSerializer(allow_null=True, help_text="The per-format aggregate; null when the format has none.")


class BreakdownWindowSerializer(serializers.Serializer):
    total_observations = serializers.IntegerField(help_text="Succeeded observations across every label.")
    first_observation_at = serializers.DateTimeField(allow_null=True)
    last_observation_at = serializers.DateTimeField(allow_null=True)


class ScannerBreakdownReadoutSerializer(serializers.Serializer):
    kind = serializers.CharField(allow_null=True, help_text="The scope's kind, such as experiment.")
    output_kind = serializers.CharField(help_text="The scanner's answer format, which decides the shape of `mix`.")
    breakdowns = BreakdownReadoutSerializer(many=True)
    unattributed_count = serializers.IntegerField(help_text="Succeeded observations the scope gave no label.")
    window = BreakdownWindowSerializer()


class _ReadoutSchema(PostHogAutoSchema):
    """Keeps drf-spectacular from wrapping the ``list`` response in an array: the readout is one object."""

    def _is_list_view(self, serializer: object = None) -> bool:
        return False


class ReplayScannerBreakdownViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    """How a scanner's own answers differ across the labels its scope gives."""

    permission_classes = [ReplayVisionCloudOnly]
    schema = _ReadoutSchema()
    scope_object = "replay_scanner"
    required_scopes = ["replay_scanner:read", "session_recording:read"]

    @extend_schema(
        operation_id="vision_scanners_breakdown_list",
        responses={
            200: ScannerBreakdownReadoutSerializer,
            400: OpenApiResponse(description="The scanner has no scope, so its answers have nothing to break down by."),
        },
        description=(
            "Breakdown for a scanner whose scope labels the sessions it watches: observation counts and "
            "distinct people per label, plus the aggregate for the scanner's own answer format. A monitor reports "
            "its verdict mix, a classifier its tag shares, a scorer its score spread, and a summarizer none, "
            "because prose is compared by its scout rather than counted."
        ),
    )
    def list(self, request: Request, **kwargs: Any) -> Response:
        scanner = scanner_for_recording_derived_read(self)
        if not stored_scope(scanner):
            raise ValidationError("Only scanners with a scope have a breakdown.")
        rows = ReplayObservation.objects.filter(team_id=scanner.team_id, scanner=scanner)
        readout = scanner_breakdown_readout(
            scanner, accessible_observations(self.user_access_control, scanner.team_id, rows)
        )
        return Response(ScannerBreakdownReadoutSerializer(readout).data)
