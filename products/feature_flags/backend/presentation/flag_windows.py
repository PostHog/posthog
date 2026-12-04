"""The suspicious flag observation windows, for the flag rollback scout.

The scout lists the suspicious windows of its team and records a verdict on each. Only a scout sandbox token carries
`signal_scout_internal:write`. A session has no scopes to check, so the verdict endpoint also refuses every caller that
is not a scout.
"""

import uuid
from typing import cast

from django.utils import timezone

from drf_spectacular.utils import OpenApiResponse, extend_schema_serializer
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from posthog.schema import ProductKey

from posthog.api.documentation import FeatureFlagFiltersSchemaSerializer, extend_schema
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.exceptions import Conflict
from posthog.permissions import is_scout_sandbox_request, is_service_auth

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.feature_flags.backend.facade.api import (
    MAX_WINDOWS_PER_RUN,
    record_flag_window_verdict,
    suspicious_flag_windows,
)
from products.feature_flags.backend.facade.enums import FlagWindowReversibility, FlagWindowVerdict
from products.feature_flags.backend.facade.flag_windows import (
    FlagWindowNotFound,
    FlagWindowNotSuspicious,
    FlagWindowVerdictInput,
)


class FlagWindowConfigSerializer(serializers.Serializer):
    active = serializers.BooleanField(help_text="Whether the flag was enabled.")
    key = serializers.CharField(help_text="The flag key.")
    filters = FeatureFlagFiltersSchemaSerializer(allow_null=True, help_text="The release conditions of the flag.")
    bucketing_identifier = serializers.CharField(
        allow_null=True, help_text="What the flag hashes to assign a value, or null for the distinct ID."
    )
    ensure_experience_continuity = serializers.BooleanField(
        allow_null=True, help_text="Whether a person keeps their value when they log in."
    )
    deleted = serializers.BooleanField(help_text="Whether the flag was deleted.")


class FlagWindowSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="The window ID, to pass to `flag-windows-verdict-create`.")
    flag_id = serializers.IntegerField(help_text="The ID of the feature flag.")
    flag_key = serializers.CharField(help_text="The key of the feature flag.")
    activity_log_id = serializers.UUIDField(help_text="The activity log entry of the edit that the window watches.")
    edited_at = serializers.DateTimeField(help_text="When the edit happened. Errors before it are not its errors.")
    suspicious_at = serializers.DateTimeField(help_text="When the score found the errors suspicious.")
    score = serializers.FloatField(
        allow_null=True,
        help_text="The score of levels 2, 4 and 5 at the latest hour, or null when level 1 alone made it suspicious.",
    )
    config_before = FlagWindowConfigSerializer(help_text="The flag before the edit.")
    config_after = FlagWindowConfigSerializer(help_text="The flag after the edit.")


class FlagWindowListQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        min_value=1,
        max_value=20,
        default=MAX_WINDOWS_PER_RUN,
        help_text="The most windows to return, oldest first. Judge these, and leave the rest for a later run.",
    )


@extend_schema_serializer(many=False)
class FlagWindowListSerializer(serializers.Serializer):
    results = FlagWindowSerializer(many=True, help_text="The suspicious windows, oldest first.")


class FlagWindowVerdictSerializer(serializers.Serializer):
    verdict = serializers.ChoiceField(
        choices=FlagWindowVerdict.choices,
        help_text="`report` when the edit explains the errors, `dismiss` when something else does or nothing does.",
    )
    reason = serializers.CharField(
        max_length=4000, help_text="The evidence for the verdict, and the other changes in the period you checked."
    )
    reversibility = serializers.ChoiceField(
        choices=FlagWindowReversibility.choices,
        help_text="Whether turning the edit back undoes what the gated code did. `unknown` when in doubt.",
    )
    reversibility_reason = serializers.CharField(
        max_length=4000, help_text="The code paths you read, and what makes a revert safe or unsafe."
    )
    analyzed_commit = serializers.CharField(
        max_length=64,
        required=False,
        allow_null=True,
        default=None,
        help_text="The commit SHA of the code you read, or null when you read no code.",
    )


@extend_schema(extensions={"x-product": ProductKey.FEATURE_FLAGS})
class FlagWindowViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    scope_object = "feature_flag"

    @validated_request(
        query_serializer=FlagWindowListQuerySerializer,
        responses={200: OpenApiResponse(response=FlagWindowListSerializer)},
        summary="List suspicious flag windows",
        description="The flag edits whose errors look suspicious and wait for a verdict, oldest first.",
    )
    def list(self, request: ValidatedRequest, *args: object, **kwargs: object) -> Response:
        windows = suspicious_flag_windows(
            self.team_id,
            access_control=self._access_control(request),
            limit=cast(int, request.validated_query_data["limit"]),
        )
        return Response(FlagWindowListSerializer({"results": windows}).data)

    @validated_request(
        request_serializer=FlagWindowVerdictSerializer,
        responses={
            200: OpenApiResponse(response=FlagWindowSerializer),
            403: OpenApiResponse(description="Only the flag rollback scout records verdicts."),
            404: OpenApiResponse(description="No window with this ID in the project."),
            409: OpenApiResponse(description="The window is not waiting for a verdict."),
        },
        summary="Record the verdict on a suspicious flag window",
        description="Closes the suspicious window with your verdict and the reversibility of the edit.",
    )
    @action(detail=True, methods=["post"], url_path="record_verdict", required_scopes=["signal_scout_internal:write"])
    def record_verdict(self, request: ValidatedRequest, pk: str, *args: object, **kwargs: object) -> Response:
        if not is_scout_sandbox_request(request):
            raise PermissionDenied("Only the flag rollback scout records verdicts.")
        try:
            window_id = uuid.UUID(pk)
        except ValueError:
            raise ValidationError({"id": "Expected a window UUID."})
        data = request.validated_data
        verdict = FlagWindowVerdictInput(
            verdict=FlagWindowVerdict(data["verdict"]),
            reason=data["reason"],
            reversibility=FlagWindowReversibility(data["reversibility"]),
            reversibility_reason=data["reversibility_reason"],
            analyzed_commit=data["analyzed_commit"],
        )
        try:
            window = record_flag_window_verdict(
                self.team_id, window_id, verdict, timezone.now(), access_control=self._access_control(request)
            )
        except FlagWindowNotFound:
            raise NotFound("No window with this ID in the project.")
        except FlagWindowNotSuspicious as error:
            raise Conflict(str(error))
        return Response(FlagWindowSerializer(window).data)

    def _access_control(self, request: ValidatedRequest) -> UserAccessControl | None:
        # The mixin skips the same check for service credentials, because they authenticate as a synthetic user that
        # `UserAccessControl` cannot evaluate, and their scopes already grant access to the whole project.
        return None if is_service_auth(request) else self.user_access_control
