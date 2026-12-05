from typing import Any, cast

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.event_usage import report_user_action
from posthog.models import User
from posthog.permissions import request_subject

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.enums import Action
from products.authorization.backend.presentation.resources import resource_for_object
from products.replay_vision.backend.api.cloud_only import ReplayVisionCloudOnly
from products.replay_vision.backend.api.scout_permissions import ScoutDataAccessPermission
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerOrigin
from products.replay_vision.backend.scanner_access import scanner_for_recording_derived_read
from products.replay_vision.backend.scope.load import experiment_id_of
from products.replay_vision.backend.scout_source import SCOUT_SOURCE_PRODUCT
from products.replay_vision.backend.scout_template_sync import claim_template_scout
from products.replay_vision.backend.scout_templates import PLACEHOLDER_PATTERN, ScoutTemplateKey, scout_templates_for
from products.replay_vision.backend.variant_analysis import VARIANT_ANALYSIS_TAG, variant_analysis_config
from products.signals.backend.facade import api as signals_facade
from products.signals.backend.scout_harness.serializers import SignalScoutConfigSerializer, SignalScoutCreateSerializer
from products.signals.backend.scout_harness.views import scout_config_context


class ScannerScoutCreateSerializer(SignalScoutCreateSerializer):
    """A scout to stand up for this scanner. The scanner comes from the URL, never the body: it is
    what the caller's access is checked against, and what the scout is recorded as belonging to.

    Inherits the Signals scout definition so a scout created here clears the same name and prompt-size
    bars as one created through the generic endpoint.
    """

    variant_analysis = serializers.BooleanField(
        default=False,
        help_text=(
            "Make this the experiment scanner's variant analysis scout: its runs record a structured comparison "
            "of the variants, which the scanner's variants readout shows. Experiment scanners only."
        ),
    )

    template_key = serializers.ChoiceField(
        choices=ScoutTemplateKey.choices,
        required=False,
        help_text=(
            "The template the body came from. A body left exactly as the template rendered it keeps "
            "following later edits to that template; an edited body stays as written."
        ),
    )

    def validate_body(self, value: str) -> str:
        # A scout saved with its slots unfilled runs on a schedule with no idea what to report.
        placeholders = sorted(set(PLACEHOLDER_PATTERN.findall(value)))
        if placeholders:
            raise serializers.ValidationError(
                f"Replace these placeholders before creating the scout: {', '.join(placeholders)}"
            )
        return super().validate_body(value)

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        # Bundling files with a prompt is the generic endpoint's affordance; this one creates a scout
        # from a template in the Vision UI.
        fields.pop("files", None)
        # Scout suggestions are a Signals surface; a scanner scout never comes from one, so the
        # field would only be accepted here to be ignored.
        fields.pop("suggestion_id", None)
        return fields


class ScannerScoutCreateResponseSerializer(serializers.Serializer):
    """The scout that now watches this scanner."""

    created = serializers.BooleanField(
        help_text="False when a scout of this name already existed and the supplied config was applied to it."
    )
    config = SignalScoutConfigSerializer(help_text="The scout's config, including the source recorded for it.")


class ScannerScoutTemplateSerializer(serializers.Serializer):
    key = serializers.ChoiceField(choices=ScoutTemplateKey.choices, help_text="The template's id.")
    title = serializers.CharField(help_text="The template's name, as the template picker shows it.")
    description = serializers.CharField(help_text="What a scout made from this template does.")
    default_name = serializers.CharField(help_text="The name the create form starts with.")
    cron = serializers.CharField(help_text="The default run schedule, as a cron expression in the project timezone.")
    body = serializers.CharField(help_text="The scout's instructions, rendered for this scanner.")


class ScannerScoutViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    """Creating the scouts that watch one scanner.

    Scout creation lives here rather than going straight to the Signals scout endpoint because the
    scanner a scout belongs to is recorded on its config and later trusted: the reports endpoint
    serves a scanner's reports on the strength of that record. Signals cannot check whether a caller
    may act on a Replay Vision scanner, so the check, and the stamping, happen here.
    """

    # Scout rows canonicalize to the parent team on save, so a caller authorized against a child
    # environment would otherwise read and write another team's rows. Signals' own scout endpoints
    # carry this for the same reason.
    # Appended to the standard stack by `TeamAndOrgViewSetMixin.get_permissions`.
    permission_classes = [ReplayVisionCloudOnly, ScoutDataAccessPermission]
    scope_object = "replay_scanner"
    # Every object this touches: the scanner and the recordings behind it, the skill a scout is,
    # and the scout config itself.
    required_scopes = ["replay_scanner:write", "session_recording:read", "llm_skill:write", "signal_scout:write"]
    serializer_class = ScannerScoutCreateSerializer

    def _configured_scanner(self) -> ReplayScanner:
        scanner = scanner_for_recording_derived_read(self)
        # An inline scanner is never swept, listed or edited, so a scout on it would spend credits on a frozen result nobody can manage.
        if scanner.origin != ScannerOrigin.CONFIGURED:
            raise NotFound()
        return scanner

    def _scanner_for_writing(self) -> ReplayScanner:
        scanner = self._configured_scanner()
        # Creating a scout points an agent at this scanner's observations on a schedule and spends
        # credits doing it, so it takes the same editor access as changing the scanner itself.
        if not authorization.check(
            resource=resource_for_object(scanner, team=self.team),
            action=Action.EDIT,
            subject=request_subject(self.request),
        ):
            raise PermissionDenied("Creating a scout for this scanner requires editor access to it.")
        return scanner

    @extend_schema(
        responses={
            200: ScannerScoutTemplateSerializer(many=True),
            404: OpenApiResponse(description="No saved scanner with this id; one-off scan scanners have no scouts."),
        },
        description="The scout templates this scanner offers, rendered for it, in the order the picker shows them.",
    )
    @action(detail=False, methods=["get"], required_scopes=["replay_scanner:read", "session_recording:read"])
    def templates(self, request: Any, **kwargs: Any) -> Response:
        scanner = self._configured_scanner()
        templates = scout_templates_for(
            str(scanner.id),
            scanner.scanner_type,
            scanner.name or "",
            watches_experiment=experiment_id_of(scanner) is not None,
        )
        return Response(ScannerScoutTemplateSerializer(templates, many=True).data)

    @extend_schema(
        request=ScannerScoutCreateSerializer,
        responses={
            201: OpenApiResponse(
                response=ScannerScoutCreateResponseSerializer, description="The scout and its config were created."
            ),
            200: OpenApiResponse(
                response=ScannerScoutCreateResponseSerializer,
                description="The scout already existed; the supplied config was applied.",
            ),
            403: OpenApiResponse(description="The caller may not edit this scanner."),
            404: OpenApiResponse(description="No saved scanner with this id; one-off scan scanners have no scouts."),
        },
        description="Create a scout that watches this scanner, recorded as belonging to it.",
    )
    def create(self, request: Any, **kwargs: Any) -> Response:
        scanner = self._scanner_for_writing()
        # Scouts live on the canonical team, so the skill-authoring bar is checked against that team
        # rather than the URL's: `create_scout_for_source` runs it on whichever team it is given.
        canonical_team = self.team.parent_team or self.team
        # The nested config checks a Slack destination against the project's integrations and the
        # model pin against the team's flag, so the body serializer needs the context the facade gets.
        serializer_context = {"project_id": self.team.project_id, "team": canonical_team, "request": request}
        payload = ScannerScoutCreateSerializer(data=request.data, context=serializer_context)
        payload.is_valid(raise_exception=True)
        validated = payload.validated_data
        config_options = dict(validated.get("config", {}))
        if validated["variant_analysis"]:
            # On the experiment it watches, not the type it is: a scope puts any answer format on an
            # experiment, and those variants have a readout to analyse like any other.
            if experiment_id_of(scanner) is None:
                raise ValidationError(
                    {"variant_analysis": "Variant analysis needs a scanner that watches an experiment."}
                )
            existing = signals_facade.scouts_for_source(
                scanner.team_id, SCOUT_SOURCE_PRODUCT, str(scanner.id), tag=VARIANT_ANALYSIS_TAG
            )
            # One per scanner, paused ones included: the variants readout shows one scout's records.
            # The same name again adopts that scout (a retried create), so it isn't a second one.
            if any(scout.skill_name != validated.get("name") for scout in existing):
                raise ValidationError(
                    {
                        "variant_analysis": (
                            "This scanner already has a variant analysis scout. "
                            "Turn that one back on or edit it instead."
                        )
                    }
                )
            # Attached here, not taken from the body, so the record the readout reads always has the
            # shape it expects.
            config_options = variant_analysis_config(config_options)

        result = signals_facade.create_scout_for_source(
            team=canonical_team,
            user=request.user,
            name=validated.get("name"),
            display_name=validated.get("display_name", ""),
            description=validated["description"],
            body=validated["body"],
            files=[],
            config_options=config_options,
            request=request,
            serializer_context=serializer_context,
            # From the URL the caller's access was checked against, never from the body.
            source_product=SCOUT_SOURCE_PRODUCT,
            source_id=str(scanner.id),
        )
        if result.created:
            claim_template_scout(
                team_id=canonical_team.id,
                skill_name=result.config.skill_name,
                template_key=validated.get("template_key"),
                body=validated["body"],
                scanner=scanner,
            )
        report_user_action(
            cast(User, request.user),
            "replay_vision_scanner_scout_created",
            {
                "scanner_id": str(scanner.id),
                "scanner_type": scanner.scanner_type,
                "variant_analysis": validated["variant_analysis"],
                "template_key": validated.get("template_key"),
                "created": result.created,
            },
            team=self.team,
            request=request,
        )
        return Response(
            ScannerScoutCreateResponseSerializer(
                {"created": result.created, "config": result.config},
                # The config serializer reads the scout's skill for its description, origin, and
                # owners; without this the response would describe the scout it just created as
                # nameless, custom, and unowned.
                context=scout_config_context(canonical_team, [result.config.skill_name], request),
            ).data,
            status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
        )
