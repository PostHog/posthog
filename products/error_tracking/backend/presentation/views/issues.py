from dataclasses import asdict
from typing import cast
from uuid import UUID

from django.db import models
from django.http import JsonResponse

import structlog
import posthoganalytics
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse
from rest_framework import request, serializers, status, viewsets
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.response import Response

from posthog.api.documentation import extend_schema, extend_schema_field
from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import FacadeLimitOffsetPagination, facade_page_response
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import action
from posthog.event_usage import report_user_action
from posthog.helpers.impersonation import is_impersonated
from posthog.models.activity_logging.activity_log import load_activity
from posthog.models.activity_logging.activity_page import activity_page_response, parse_activity_page_params
from posthog.models.user import User

from products.error_tracking.backend.facade import (
    api as facade_api,
    contracts,
    issues as issues_facade,
    summaries as summaries_facade,
)
from products.error_tracking.backend.presentation.views.external_references import (
    ErrorTrackingExternalReferenceResultSerializer,
)
from products.error_tracking.backend.presentation.views.issue_tag_rules import COLOR_HELP_TEXT

IssueNotFoundError = facade_api.IssueNotFoundError

logger = structlog.get_logger(__name__)

# Statuses a client may set. Deprecated archived/pending_release values are rejected
# by being absent from the choices; reads of legacy rows still pass through.
WRITABLE_ISSUE_STATUSES = ["active", "resolved", "suppressed"]


@extend_schema_field(
    {"type": "string", "enum": list(contracts.ERROR_TRACKING_ISSUE_SEVERITIES)},
    component_name="ErrorTrackingIssueSeverity",
)
class ErrorTrackingIssueSeverityField(serializers.ChoiceField):
    pass


class ErrorTrackingIssueAssigneeReadSerializer(serializers.Serializer):
    # User assignees carry an integer id, role assignees a UUID string. `CharField` would
    # coerce the user id to a string, which the frontend assignee resolver compares with
    # `===` against the numeric member id — failing to resolve and rendering "Unassigned".
    id = serializers.SerializerMethodField()
    type = serializers.CharField()

    @extend_schema_field({"oneOf": [{"type": "integer"}, {"type": "string"}], "nullable": True})
    def get_id(self, obj) -> int | str | None:
        return obj.id


class ErrorTrackingIssueCohortReadSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class ErrorTrackingIssueTagDefinitionSerializer(serializers.Serializer):
    key = serializers.CharField(
        help_text=(
            "Key of the tag. To filter the issue list, put it in `issueTags.has` to keep the issues that have the tag, "
            "or in `issueTags.hasNot` to keep the issues that do not."
        )
    )
    label = serializers.CharField(help_text="Short name of the tag.")  # type: ignore[assignment]  # shadows DRF Field.label  # ty: ignore[invalid-assignment]
    description = serializers.CharField(help_text="What the tag means, for a tooltip.")
    color = serializers.ChoiceField(choices=contracts.IssueTagColor.choices, allow_null=True, help_text=COLOR_HELP_TEXT)


class ErrorTrackingIssueTagReadSerializer(ErrorTrackingIssueTagDefinitionSerializer):
    source = serializers.CharField(  # type: ignore[assignment]  # shadows DRF Field.source  # ty: ignore[invalid-assignment]
        help_text="The tagger that applied the tag: `jev` for AI, `manual` for a person."
    )


class ErrorTrackingIssueTagCorrectionSerializer(ErrorTrackingIssueTagReadSerializer):
    applied = serializers.BooleanField(help_text="Whether the tag is applied to the issue after the change.")


class ErrorTrackingIssueTagWriteSerializer(serializers.Serializer):
    key = serializers.CharField(
        max_length=64,
        help_text="Key of the tag to apply or remove. The tag definitions endpoint lists the tags enabled for the project.",
    )
    applied = serializers.BooleanField(
        help_text="True applies the tag. False removes it and stops automatic taggers from applying it again."
    )


class ErrorTrackingIssueTagDefinitionsResponseSerializer(serializers.Serializer):
    results = ErrorTrackingIssueTagDefinitionSerializer(
        many=True, help_text="The tags enabled for the project. Empty while issue tags are off for the project."
    )


class ErrorTrackingIssueReleaseReadSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID of the release.")
    version = serializers.CharField(help_text="Version of the release, as the build reported it.")
    project = serializers.CharField(help_text="Project the release belongs to.")
    created_at = serializers.DateTimeField(help_text="When the release was created. Releases are ordered by it.")


class ErrorTrackingIssueReadSerializer(serializers.Serializer):
    """Read-only serializer for issue contract types returned by the facade."""

    id = serializers.UUIDField()
    status = serializers.CharField()
    severity = ErrorTrackingIssueSeverityField(
        choices=contracts.ERROR_TRACKING_ISSUE_SEVERITIES,
        allow_null=True,
        help_text="Issue severity, or null when no severity is assigned.",
    )
    name = serializers.CharField(allow_null=True)
    description = serializers.CharField(allow_null=True)
    first_seen = serializers.DateTimeField(allow_null=True)
    assignee = ErrorTrackingIssueAssigneeReadSerializer(allow_null=True)
    external_issues = ErrorTrackingExternalReferenceResultSerializer(many=True)
    cohort = ErrorTrackingIssueCohortReadSerializer(allow_null=True)
    tags = ErrorTrackingIssueTagReadSerializer(
        many=True,
        required=False,
        help_text=(
            "The enabled tags that are applied to the issue. Only issue detail returns it, "
            "and only while the project has an enabled tag."
        ),
    )
    resolved_at = serializers.DateTimeField(
        allow_null=True,
        help_text=(
            "When the issue was resolved. Null unless the status is resolved, and for issues resolved before this "
            "was recorded."
        ),
    )
    resolved_until = serializers.ChoiceField(
        choices=contracts.IssueResolvedUntil.choices,
        allow_null=True,
        help_text=(
            "What reopens the issue while it is resolved. next_occurrence: any new exception. new_release: only an "
            "exception from a release newer than latest_release, or an exception without a release. Null unless the "
            "status is resolved. A resolved issue with null reopens on the next exception."
        ),
    )
    latest_release = ErrorTrackingIssueReleaseReadSerializer(
        allow_null=True,
        help_text=(
            "The newest release, by creation time, that an exception of this issue came from. An issue resolved until "
            "a new release stays resolved for exceptions from this release or older ones. Null when no exception of "
            "the issue had a release."
        ),
    )

    def to_representation(self, instance: contracts.ErrorTrackingIssue) -> dict[str, object]:
        data = super().to_representation(instance)
        if instance.tags is None:
            data.pop("tags")
        return data


@extend_schema_field(
    {"oneOf": [{"type": "integer"}, {"type": "string"}]},
    component_name="ErrorTrackingIssueAssigneeId",
)
class ErrorTrackingIssueAssigneeIdField(serializers.Field):
    def to_internal_value(self, data: object) -> int | str:
        if isinstance(data, bool) or not isinstance(data, int | str):
            raise serializers.ValidationError("Expected a user ID or role UUID.")
        return data

    def to_representation(self, value: object) -> int | str:
        return value if isinstance(value, int | str) else str(value)


# The labels repeat the values because the published OpenAPI enum lists these exact pairs.
class AssigneeType(models.TextChoices):
    USER = "user", "user"
    ROLE = "role", "role"


class ErrorTrackingIssueAssigneeWriteSerializer(serializers.Serializer):
    id = ErrorTrackingIssueAssigneeIdField(help_text="User ID or role UUID to assign the issue to.")
    type = serializers.ChoiceField(
        choices=AssigneeType.choices,
        help_text="Assignment target type: user or role.",
    )

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        assignee_id = attrs["id"]
        if attrs["type"] == "user":
            try:
                attrs["id"] = int(str(assignee_id))
            except (TypeError, ValueError):
                raise serializers.ValidationError({"id": "Provide a numeric user ID."})
        else:
            try:
                attrs["id"] = str(UUID(str(assignee_id)))
            except ValueError:
                raise serializers.ValidationError({"id": "Provide a valid role UUID."})
        return attrs


class ErrorTrackingIssueAssignRequestSerializer(serializers.Serializer):
    assignee = ErrorTrackingIssueAssigneeWriteSerializer(
        required=False,
        allow_null=True,
        default=None,
        help_text="Assignment target. Set to null or omit to remove the current assignment.",
    )


class ErrorTrackingIssueAssignResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether the assignment update completed successfully.")


class ErrorTrackingIssueWriteSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=WRITABLE_ISSUE_STATUSES,
        required=False,
        help_text="Issue status to set. Deprecated archived and pending_release values are rejected.",
    )
    severity = ErrorTrackingIssueSeverityField(
        choices=contracts.ERROR_TRACKING_ISSUE_SEVERITIES,
        required=False,
        allow_null=True,
        help_text="Issue severity to set, or null to remove the assigned severity.",
    )
    name = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Optional issue display name.",
    )
    description = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Optional issue description.",
    )
    resolved_until = serializers.ChoiceField(
        choices=contracts.IssueResolvedUntil.choices,
        required=False,
        allow_null=True,
        help_text=(
            "What reopens the issue while it is resolved. next_occurrence reopens it on any new exception. "
            "new_release reopens it only on an exception from a newer release than any it was seen in, or on an "
            "exception without a release. Send it together with status resolved. When omitted or null, an issue "
            "that becomes resolved gets next_occurrence, and an issue that is already resolved keeps its value."
        ),
    )

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        # Null counts as omitted, so a client can write back an issue it read, which carries null unless resolved.
        if attrs.get("resolved_until") is None:
            attrs.pop("resolved_until", None)
        if "resolved_until" in attrs and attrs.get("status") != "resolved":
            raise serializers.ValidationError({"resolved_until": "Send it together with status resolved."})
        return attrs


class ErrorTrackingIssueBulkRequestSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=["set_status", "assign"],
        help_text="Which mutation to apply to every listed issue.",
    )
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        help_text="IDs of the issues to update.",
    )
    status = serializers.ChoiceField(
        choices=WRITABLE_ISSUE_STATUSES,
        required=False,
        help_text="Status to set. Required when action is set_status.",
    )
    assignee = ErrorTrackingIssueAssigneeWriteSerializer(
        required=False,
        allow_null=True,
        help_text="Assignment target. Required when action is assign; null unassigns.",
    )
    resolved_until = serializers.ChoiceField(
        choices=contracts.IssueResolvedUntil.choices,
        required=False,
        allow_null=True,
        help_text=(
            "What reopens the issues while they are resolved, as on a single issue update. Only valid when action is "
            "set_status and status is resolved. When omitted or null, issues that become resolved get "
            "next_occurrence, and issues that are already resolved keep their value."
        ),
    )


class ErrorTrackingIssueCohortRequestSerializer(serializers.Serializer):
    cohortId = serializers.IntegerField(help_text="ID of the cohort to attach to the issue.")


class ErrorTrackingIssueRedirectResponseSerializer(serializers.Serializer):
    issue_id = serializers.UUIDField(help_text="Issue the requested fingerprint now belongs to.")


class ErrorTrackingIssueSuccessResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether the update completed successfully.")


class ErrorTrackingIssueExistsResponseSerializer(serializers.Serializer):
    exists = serializers.BooleanField(help_text="Whether the project has recorded any issue at all.")


class ErrorTrackingIssueValueSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="One distinct value of the requested property.")


class ErrorTrackingIssueValuesResponseSerializer(serializers.Serializer):
    results = ErrorTrackingIssueValueSerializer(many=True, help_text="Distinct values, for the taxonomic filter.")
    refreshing = serializers.BooleanField(help_text="Always false. Kept for the taxonomic filter's shared shape.")


class ErrorTrackingIssueMergeRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        help_text="IDs of the issues to merge into the current issue.",
    )


class ErrorTrackingIssueMergeResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether the merge completed successfully.")


class ErrorTrackingIssueSplitFingerprintSerializer(serializers.Serializer):
    fingerprint = serializers.CharField(help_text="Fingerprint to split into a new issue.")
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional name for the new issue created from this fingerprint.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional description for the new issue created from this fingerprint.",
    )


class ErrorTrackingIssueSplitRequestSerializer(serializers.Serializer):
    fingerprints = serializers.ListField(
        child=ErrorTrackingIssueSplitFingerprintSerializer(),
        required=False,
        default=list,
        help_text="Fingerprints to split into new issues. Each fingerprint becomes its own new issue.",
    )


class ErrorTrackingIssueSplitResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether the split completed successfully.")
    new_issue_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="IDs of the new issues created by the split.",
    )


class ErrorTrackingStoredIssueSummarySerializer(serializers.Serializer):
    what_happened = serializers.CharField(help_text="What the exception is and where it happens.")
    likely_cause = serializers.CharField(
        help_text="The model's hypothesis about the cause. Not a confirmed finding. Can be empty."
    )
    who_is_affected = serializers.CharField(help_text="Which users, sessions or environments see the issue.")
    suggested_next_step = serializers.CharField(help_text="One concrete step to investigate or fix the issue.")
    model = serializers.CharField(help_text="Model that wrote the summary.")
    generated_at = serializers.DateTimeField(help_text="When the summary was written.")
    checked_at = serializers.DateTimeField(help_text="When generation last wrote the summary.")


class ErrorTrackingIssueSummaryResponseSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=contracts.IssueSummaryStatus.choices,
        help_text=(
            "ready: `summary` holds the stored summary. "
            "not_generated: no summary is stored for this issue. A summary is written when an issue is created, and "
            "when a person asks for one with the summarize action. "
            "unavailable: no summary can be shown. `reason` says why."
        ),
    )
    summary = ErrorTrackingStoredIssueSummarySerializer(
        allow_null=True, help_text="The stored summary, or null when the status is not ready."
    )
    reason = serializers.ChoiceField(
        choices=contracts.IssueSummaryUnavailableReason.choices,
        allow_null=True,
        help_text=(
            "Why the status is unavailable, else null. restricted: the user may not read a property that the summary "
            "is written from. disabled: summaries are off for the project. ai_not_approved: the organization has not "
            "approved AI data processing. setting_off: the project has not turned summaries on, and no summary is "
            "stored."
        ),
    )


class ErrorTrackingIssueSummarizeErrorSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="The error category, such as invalid_request or throttled_error.")
    code = serializers.ChoiceField(
        choices=contracts.IssueSummarizeOutcome.choices,
        help_text=(
            "Why no summary was written. restricted, setting_off and ai_not_approved answer 403. out_of_credits "
            "answers 402. rate_limited answers 429. in_progress answers 409. no_exception answers 422. failed "
            "answers 503."
        ),
    )
    detail = serializers.CharField(help_text="What happened and what to do next.")
    attr = serializers.CharField(allow_null=True, help_text="Always null for this endpoint.")


class ErrorTrackingIssueSummarizeError(APIException):
    """A summarize request that wrote no summary. The error code is the outcome, so a client can tell the cases apart."""

    def __init__(self, outcome: contracts.IssueSummarizeOutcome) -> None:
        self.status_code, self.exception_type, detail = SUMMARIZE_ERRORS[outcome]
        super().__init__(detail=detail, code=outcome.value)


# Each row is the status, the error type and the detail. The exception handler reads the type from the exception,
# because it reports a plain APIException as a server error whatever its status.
SUMMARIZE_ERRORS: dict[contracts.IssueSummarizeOutcome, tuple[int, str, str]] = {
    contracts.IssueSummarizeOutcome.RESTRICTED: (
        status.HTTP_403_FORBIDDEN,
        "authentication_error",
        "You can't summarize this issue, because summaries use event data you don't have access to.",
    ),
    contracts.IssueSummarizeOutcome.SETTING_OFF: (
        status.HTTP_403_FORBIDDEN,
        "authentication_error",
        "Issue summaries are off for this project. Turn them on in the error tracking settings.",
    ),
    contracts.IssueSummarizeOutcome.AI_NOT_APPROVED: (
        status.HTTP_403_FORBIDDEN,
        "authentication_error",
        "AI features are off for your organization. An organization admin can turn them on in organization settings.",
    ),
    contracts.IssueSummarizeOutcome.OUT_OF_CREDITS: (
        status.HTTP_402_PAYMENT_REQUIRED,
        "invalid_request",
        "Your organization reached its AI credits limit. Increase the limit in billing settings, or ask an "
        "organization admin to do so.",
    ),
    contracts.IssueSummarizeOutcome.RATE_LIMITED: (
        status.HTTP_429_TOO_MANY_REQUESTS,
        "throttled_error",
        "This project asked for too many summaries. Try again in a few minutes.",
    ),
    contracts.IssueSummarizeOutcome.IN_PROGRESS: (
        status.HTTP_409_CONFLICT,
        "invalid_request",
        "A summary of this issue is being written. Load the summary again in a minute.",
    ),
    contracts.IssueSummarizeOutcome.NO_EXCEPTION: (
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "invalid_request",
        "This issue has no exception event with a stack trace to summarize.",
    ),
    contracts.IssueSummarizeOutcome.FAILED: (
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "server_error",
        "Couldn't write the summary. Try again.",
    ),
}


def _summary_payload(
    summary_status: contracts.IssueSummaryStatus,
    summary: contracts.ErrorTrackingIssueSummary | None,
    reason: contracts.IssueSummaryUnavailableReason | None,
) -> dict[str, object]:
    return {
        "status": summary_status,
        "summary": ErrorTrackingStoredIssueSummarySerializer(summary).data if summary is not None else None,
        "reason": reason,
    }


def issue_summary_response(team_id: int, issue_id: UUID, *, user: User) -> dict[str, object]:
    read = summaries_facade.read_issue_summary(team_id, issue_id, user=user)
    return _summary_payload(read.status, read.summary, read.reason)


class ErrorTrackingIssueViewSet(TeamAndOrgViewSetMixin, ForbidDestroyModel, viewsets.GenericViewSet):
    scope_object = "error_tracking"
    # These override the base defaults, so keep the standard DRF actions too.
    scope_object_read_actions = ["list", "retrieve", "values", "exists", "summary", "tag_definitions"]
    scope_object_write_actions = [
        "update",
        "partial_update",
        "patch",
        "destroy",
        "merge",
        "split",
        "assign",
        "tag",
        "cohort",
        "bulk",
        "summarize",
    ]
    serializer_class = ErrorTrackingIssueReadSerializer
    pagination_class = FacadeLimitOffsetPagination

    def _report_issue_change(self, request: request.Request, action: str, properties: dict[str, object]) -> None:
        # Captured server-side because the frontend issue events only see the web app.
        # This event also counts changes made through MCP, PostHog AI, Slack and the API.
        report_user_action(
            cast(User, request.user),
            "error_tracking_issue_changed",
            {"action": action, **properties},
            team=self.team,
            request=request,
        )

    def _parse_issue_id(self, pk: object) -> UUID:
        try:
            return UUID(str(pk))
        except ValueError:
            raise NotFound("Issue not found")

    def _parse_issue_ids(self, ids: object) -> list[UUID]:
        error = ValidationError({"ids": "Provide a list of valid issue UUIDs."})
        if not isinstance(ids, list):
            raise error
        try:
            return [UUID(str(issue_id)) for issue_id in ids]
        except ValueError:
            raise error

    def list(self, request: request.Request, *args: object, **kwargs: object) -> Response:
        return facade_page_response(self, lambda page: facade_api.list_issues_detailed(self.team.id, page=page))

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="fingerprint",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Resolve the issue that currently owns this fingerprint first.",
            )
        ],
        responses={
            200: ErrorTrackingIssueReadSerializer,
            308: OpenApiResponse(
                response=ErrorTrackingIssueRedirectResponseSerializer,
                description="The fingerprint belongs to a different issue now.",
            ),
        },
    )
    def retrieve(self, request: request.Request, *args: object, **kwargs: object) -> Response | JsonResponse:
        issue_id = self._parse_issue_id(kwargs["pk"])
        fingerprint = self.request.GET.get("fingerprint")

        if fingerprint:
            resolved_id = facade_api.get_issue_id_for_fingerprint(team_id=self.team.id, fingerprint=fingerprint)
            if resolved_id and resolved_id != issue_id:
                return JsonResponse({"issue_id": resolved_id}, status=status.HTTP_308_PERMANENT_REDIRECT)

        try:
            issue = facade_api.get_issue(
                issue_id=issue_id, team_id=self.team.id, with_tags_for=cast(User, request.user)
            )
        except IssueNotFoundError:
            raise NotFound("Issue not found")

        return Response(ErrorTrackingIssueReadSerializer(issue).data)

    @extend_schema(request=ErrorTrackingIssueWriteSerializer, responses={200: ErrorTrackingIssueReadSerializer})
    def update(self, request: request.Request, *args: object, **kwargs: object) -> Response:
        return self._update_issue(request, kwargs["pk"])

    @extend_schema(request=ErrorTrackingIssueWriteSerializer, responses={200: ErrorTrackingIssueReadSerializer})
    def partial_update(self, request: request.Request, *args: object, **kwargs: object) -> Response:
        return self._update_issue(request, kwargs["pk"])

    def _update_issue(self, request: request.Request, pk: object) -> Response:
        request_serializer = ErrorTrackingIssueWriteSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        try:
            update = issues_facade.update_issue(
                self.team.id,
                self._parse_issue_id(pk),
                fields=dict(request_serializer.validated_data),
                user=request.user,
                was_impersonated=is_impersonated(request),
            )
        except IssueNotFoundError:
            raise NotFound("Issue not found")
        if update.changed_fields:
            self._report_issue_change(
                request,
                "update",
                {
                    "issue_id": str(pk),
                    "updated_fields": sorted(update.changed_fields),
                    **{
                        key: getattr(update.issue, key)
                        for key in ("status", "severity", "resolved_until")
                        if key in update.changed_fields
                    },
                },
            )
        return Response(ErrorTrackingIssueReadSerializer(update.issue).data)

    @extend_schema(responses={200: ErrorTrackingIssueExistsResponseSerializer})
    @action(methods=["GET"], detail=False)
    def exists(self, request: request.Request, **kwargs: object) -> Response:
        return Response({"exists": facade_api.issue_exists(self.team.id)})

    @extend_schema(responses={200: ErrorTrackingIssueTagDefinitionsResponseSerializer})
    @action(methods=["GET"], detail=False)
    def tag_definitions(self, request: request.Request, **kwargs: object) -> Response:
        definitions = facade_api.list_issue_tag_definitions(self.team.id, cast(User, request.user))
        return Response(ErrorTrackingIssueTagDefinitionsResponseSerializer({"results": definitions}).data)

    @validated_request(
        request_serializer=ErrorTrackingIssueMergeRequestSerializer,
        responses={200: OpenApiResponse(response=ErrorTrackingIssueMergeResponseSerializer)},
    )
    @action(methods=["POST"], detail=True)
    def merge(self, request: ValidatedRequest, *args: object, pk: object = None, **kwargs: object) -> Response:
        ids = [str(issue_id) for issue_id in request.validated_data["ids"]]
        try:
            merge = issues_facade.merge_issues(
                self.team.id,
                self._parse_issue_id(pk),
                ids,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
            )
        except IssueNotFoundError:
            raise NotFound("Issue not found")
        if merge.result == "stale_issues":
            raise NotFound("Issue not found")
        if merge.result == "stale_fingerprints":
            raise ValidationError("Issue fingerprints changed before merge. Please retry.")
        merged = merge.result == "merged"
        if merged:
            self._report_issue_change(
                request, "merge", {"issue_id": str(pk), "merged_issue_count": merge.merged_issue_count}
            )
        return Response({"success": merged})

    @validated_request(
        request_serializer=ErrorTrackingIssueSplitRequestSerializer,
        responses={200: OpenApiResponse(response=ErrorTrackingIssueSplitResponseSerializer)},
    )
    @action(methods=["POST"], detail=True)
    def split(self, request: ValidatedRequest, *args: object, pk: object = None, **kwargs: object) -> Response:
        fingerprints = request.validated_data["fingerprints"]
        try:
            new_issue_ids = issues_facade.split_issue(
                self.team.id,
                self._parse_issue_id(pk),
                fingerprints,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
            )
        except IssueNotFoundError:
            raise NotFound("Issue not found")
        self._report_issue_change(
            request,
            "split",
            {"issue_id": str(pk), "fingerprint_count": len(fingerprints), "new_issue_count": len(new_issue_ids)},
        )
        return Response({"success": True, "new_issue_ids": [str(i) for i in new_issue_ids]})

    @validated_request(
        request_serializer=ErrorTrackingIssueAssignRequestSerializer,
        responses={200: OpenApiResponse(response=ErrorTrackingIssueAssignResponseSerializer)},
    )
    @action(methods=["PATCH"], detail=True)
    def assign(self, request: ValidatedRequest, *args: object, pk: object = None, **kwargs: object) -> Response:
        assignee = request.validated_data["assignee"]
        try:
            assigned = issues_facade.assign_issue(
                self.team.id,
                self._parse_issue_id(pk),
                assignee,
                user=request.user,
                was_impersonated=is_impersonated(request),
            )
        except IssueNotFoundError:
            raise NotFound("Issue not found")
        except issues_facade.AssigneeValidationError as err:
            raise ValidationError(str(err))
        if assigned:
            self._report_issue_change(
                request, "assign", {"issue_id": str(pk), "assignee_type": assignee["type"] if assignee else None}
            )
        return Response({"success": True})

    @validated_request(
        request_serializer=ErrorTrackingIssueTagWriteSerializer,
        responses={200: OpenApiResponse(response=ErrorTrackingIssueTagCorrectionSerializer)},
    )
    @action(methods=["PATCH"], detail=True)
    def tag(self, request: ValidatedRequest, *args: object, pk: object = None, **kwargs: object) -> Response:
        issue_id = self._parse_issue_id(pk)
        key = request.validated_data["key"]
        applied = request.validated_data["applied"]
        try:
            correction = issues_facade.correct_issue_tag(
                self.team.id,
                issue_id,
                key,
                applied,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
            )
        except issues_facade.IssueTagsDisabledError:
            raise NotFound("Issue tags are off for this project.")
        except issues_facade.UnknownIssueTagError:
            raise ValidationError({"key": "This project has no enabled tag with this key."})
        except IssueNotFoundError:
            raise NotFound("Issue not found")
        if correction.changed:
            self._report_issue_change(
                request,
                "tag",
                {
                    "issue_id": str(issue_id),
                    "tag_key": key,
                    "previous_tag_source": correction.previous_source,
                    "previous_tag_probability": correction.previous_probability,
                    "previous_tag_applied": correction.previous_applied,
                    "tag_applied": applied,
                },
            )
        return Response(ErrorTrackingIssueTagCorrectionSerializer({**asdict(correction.tag), "applied": applied}).data)

    @extend_schema(
        request=ErrorTrackingIssueCohortRequestSerializer,
        responses={200: ErrorTrackingIssueSuccessResponseSerializer},
    )
    @action(methods=["PUT"], detail=True)
    def cohort(self, request: request.Request, *args: object, pk: object = None, **kwargs: object) -> Response:
        cohort_id = request.data.get("cohortId", None)
        if cohort_id is None:
            raise ValidationError("Please provide a cohort id")
        issue_id = self._parse_issue_id(pk)

        try:
            issues_facade.set_issue_cohort(self.team.id, issue_id, cohort_id)
        except IssueNotFoundError:
            raise NotFound("Issue not found")
        except issues_facade.CohortNotFoundError:
            raise NotFound("Cohort not found")
        except Exception as e:
            posthoganalytics.capture_exception(
                e, distinct_id=self.request.user.pk, properties={"issue_id": str(pk), "cohort_id": cohort_id}
            )
            raise ValidationError("An error occurred while assigning this cohort")

        self._report_issue_change(request, "set_cohort", {"issue_id": str(pk)})
        return Response({"success": True})

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="key",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Issue property to list values for.",
            ),
            OpenApiParameter(
                name="value",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Substring the returned values must contain.",
            ),
        ],
        responses={200: ErrorTrackingIssueValuesResponseSerializer},
    )
    @action(methods=["GET"], detail=False)
    def values(self, request: request.Request, **kwargs: object) -> Response:
        value = request.GET.get("value", None)
        key = request.GET.get("key")
        issue_values = facade_api.get_issue_values(self.team.id, key, value)
        return Response({"results": [{"name": value} for value in issue_values], "refreshing": False})

    @extend_schema(
        request=ErrorTrackingIssueBulkRequestSerializer,
        responses={200: ErrorTrackingIssueSuccessResponseSerializer},
    )
    @action(methods=["POST"], detail=False)
    def bulk(self, request: request.Request, **kwargs: object) -> Response:
        issue_ids = self._parse_issue_ids(request.data.get("ids", []))
        bulk_action = request.data.get("action")
        bulk_status = request.data.get("status")
        bulk_resolved_until = request.data.get("resolved_until")
        if bulk_resolved_until is not None:
            if bulk_resolved_until not in contracts.IssueResolvedUntil.values:
                raise ValidationError("Invalid resolved_until")
            if bulk_action != "set_status" or bulk_status != "resolved":
                raise ValidationError("Send resolved_until only with action set_status and status resolved.")
        try:
            changed_issue_count = issues_facade.bulk_update_issues(
                self.team.id,
                issue_ids,
                action=bulk_action,
                status=bulk_status,
                assignee=request.data.get("assignee", None),
                user=request.user,
                was_impersonated=is_impersonated(request),
                resolved_until=contracts.IssueResolvedUntil(bulk_resolved_until) if bulk_resolved_until else None,
            )
        except issues_facade.InvalidIssueStatusError:
            raise ValidationError("Invalid status")
        except issues_facade.AssigneeValidationError as err:
            raise ValidationError(str(err))
        if changed_issue_count:
            self._report_issue_change(
                request,
                f"bulk_{bulk_action}",
                {
                    "issue_count": changed_issue_count,
                    **({"status": bulk_status} if bulk_action == "set_status" else {}),
                    **({"resolved_until": bulk_resolved_until} if bulk_resolved_until else {}),
                },
            )
        return Response({"success": True})

    @extend_schema(responses={200: ErrorTrackingIssueSummaryResponseSerializer})
    @action(methods=["GET"], detail=True)
    def summary(self, request: request.Request, *args: object, pk: object = None, **kwargs: object) -> Response:
        issue_id = self._parse_issue_id(pk)
        if not facade_api.issue_exists_by_id(self.team_id, issue_id):
            raise NotFound("Issue not found")
        return Response(issue_summary_response(self.team_id, issue_id, user=cast(User, request.user)))

    @extend_schema(
        request=None,
        responses={
            200: ErrorTrackingIssueSummaryResponseSerializer,
            402: ErrorTrackingIssueSummarizeErrorSerializer,
            403: ErrorTrackingIssueSummarizeErrorSerializer,
            404: OpenApiResponse(description="The issue does not exist, or summaries are not available."),
            409: ErrorTrackingIssueSummarizeErrorSerializer,
            422: ErrorTrackingIssueSummarizeErrorSerializer,
            429: ErrorTrackingIssueSummarizeErrorSerializer,
            503: ErrorTrackingIssueSummarizeErrorSerializer,
        },
    )
    @action(methods=["POST"], detail=True)
    def summarize(self, request: request.Request, *args: object, pk: object = None, **kwargs: object) -> Response:
        """Write an AI summary of an issue that has none. Each summary uses the organization's AI credits."""
        result = summaries_facade.summarize_issue(self.team_id, str(pk), user=cast(User, request.user))
        match result.outcome:
            case contracts.IssueSummarizeOutcome.DISABLED:
                # A team outside the flag gets the answer that the API gives for a route that does not exist.
                raise NotFound("Endpoint not found.")
            case contracts.IssueSummarizeOutcome.ISSUE_MISSING:
                raise NotFound("Issue not found")
            case contracts.IssueSummarizeOutcome.READY if result.summary is not None:
                return Response(_summary_payload(contracts.IssueSummaryStatus.READY, result.summary, None))
        raise ErrorTrackingIssueSummarizeError(result.outcome)

    @extend_schema(operation_id="error_tracking_issues_all_activity_retrieve")
    @action(methods=["GET"], url_path="activity", detail=False, required_scopes=["activity_log:read"])
    def all_activity(self, request: request.Request, **kwargs: object) -> Response:
        page_params = parse_activity_page_params(request)

        activity_page = load_activity(
            scope="ErrorTrackingIssue", team_id=self.team_id, limit=page_params.limit, page=page_params.page
        )
        return activity_page_response(activity_page, page_params.limit, page_params.page, request)

    @action(methods=["GET"], detail=True, required_scopes=["activity_log:read"])
    def activity(self, request: request.Request, *args: object, pk: object = None, **kwargs: object) -> Response:
        page_params = parse_activity_page_params(request)
        issue_id = self._parse_issue_id(pk)

        if not facade_api.issue_exists_by_id(self.team_id, issue_id):
            return Response(status=status.HTTP_404_NOT_FOUND)

        activity_page = load_activity(
            scope="ErrorTrackingIssue",
            team_id=self.team_id,
            item_ids=[str(pk)],
            limit=page_params.limit,
            page=page_params.page,
        )
        return activity_page_response(activity_page, page_params.limit, page_params.page, request)
