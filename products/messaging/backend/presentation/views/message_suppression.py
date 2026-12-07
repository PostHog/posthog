from typing import Any

from django.db import models

from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.documentation import _FallbackSerializer
from posthog.api.fields import JSONTolerantListField
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import BoundedPageNumberPagination
from posthog.api.routing import TeamAndOrgViewSetMixin

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.messaging.backend.facade.suppression import (
    SUPPRESSION_SOURCE_CHOICES,
    BulkSuppressionRequest,
    ComplaintConfirmationRequired,
    RemovedSuppressions,
    Suppression,
    add_manual_suppression,
    bulk_add_suppressions,
    list_active_suppressions,
    remove_suppressions,
)

MAX_BULK_SUPPRESSION_ENTRIES = 1000
MAX_LOOKUP_IDENTIFIERS = 50
MAX_IDENTIFIER_LENGTH = 512
IDENTIFIERS_HELP_TEXT = (
    f"Only these email addresses, at most {MAX_LOOKUP_IDENTIFIERS}, repeated once per address, such as "
    "`identifiers=a@example.com&identifiers=b@example.com`. Matched exactly, without regard to case."
)
# Generated clients repeat an array's key only when the spec marks it exploded, and the query serializer's own
# parameter carries no explode, so the view adds this one after it.
IDENTIFIERS_PARAMETER = OpenApiParameter(
    name="identifiers",
    type={
        "type": "array",
        "items": {"type": "string", "maxLength": MAX_IDENTIFIER_LENGTH},
        "maxItems": MAX_LOOKUP_IDENTIFIERS,
    },
    location=OpenApiParameter.QUERY,
    required=False,
    explode=True,
    description=IDENTIFIERS_HELP_TEXT,
)


class SuppressionPagination(BoundedPageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class MessageSuppressionSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Server-assigned UUID for this suppression entry.")
    identifier = serializers.CharField(
        read_only=True,
        help_text="Normalized recipient email address. Suppression is keyed on this value, per team.",
    )
    source = serializers.ChoiceField(  # type: ignore[assignment]  # field named `source` shadows DRF Field.source
        choices=SUPPRESSION_SOURCE_CHOICES,
        read_only=True,
        help_text="How the entry landed on the list: `BOUNCE` for automatic (bounce-driven), `COMPLAINT` for automatic (the recipient reported a message as spam), `MANUAL` for user-added via the UI/API.",
    )
    reason = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Human-readable reason for the suppression (e.g. 'Auto-suppressed after 5 consecutive soft bounces').",
    )
    transient_bounce_count = serializers.IntegerField(
        read_only=True,
        help_text="Rolling count of consecutive soft bounces with no successful delivery in between. Reset to 0 on any successful delivery. Ignored for MANUAL entries.",
    )
    last_bounce_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Timestamp of the most recent bounce, if any."
    )
    last_bounce_diagnostic = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="SMTP diagnostic string from the most recent bounce (e.g. '550 5.1.1 user unknown'), kept for visibility.",
    )
    suppressed = serializers.BooleanField(
        read_only=True,
        help_text="Whether the address is actively suppressed. A BOUNCE row can exist while still only counting bounces (suppressed=false) before it crosses the threshold.",
    )
    suppressed_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Timestamp when the address was first suppressed."
    )
    created_at = serializers.DateTimeField(
        read_only=True, help_text="When the row was first created (first bounce or manual add)."
    )
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the row was last touched by any write.")


class PaginatedMessageSuppressionSerializer(serializers.Serializer):
    """OpenAPI shape for the paginated suppressions response. Declared so drf-spectacular emits
    the {count, next, previous, results} envelope on the generated client, rather than a bare
    array — which the frontend actually receives at runtime."""

    count = serializers.IntegerField(help_text="Total number of suppressed recipients for the team.")
    next = serializers.URLField(allow_null=True, help_text="URL for the next page, or null on the last page.")
    previous = serializers.URLField(allow_null=True, help_text="URL for the previous page, or null on the first page.")
    results = MessageSuppressionSerializer(many=True)


class SuppressionsListQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=512,
        help_text="Case-insensitive substring match on the recipient email address.",
    )
    identifiers = JSONTolerantListField(
        child=serializers.CharField(max_length=MAX_IDENTIFIER_LENGTH),
        required=False,
        max_length=MAX_LOOKUP_IDENTIFIERS,
        help_text=IDENTIFIERS_HELP_TEXT,
    )


class AddSuppressionRequestSerializer(serializers.Serializer):
    identifier = serializers.CharField(
        max_length=512,
        help_text="The email address to suppress. Will not receive any messages until removed.",
    )


class BulkSuppressionReason(models.TextChoices):
    BOUNCE = "bounce"
    COMPLAINT = "complaint"
    MANUAL = "manual"


class BulkSuppressionEntrySerializer(serializers.Serializer):
    identifier = serializers.CharField(
        max_length=512,
        help_text="The email address to suppress. Matched case-insensitively.",
    )
    reason = serializers.ChoiceField(
        choices=BulkSuppressionReason.choices,
        required=False,
        default=BulkSuppressionReason.MANUAL,
        help_text="Why the address is suppressed. `bounce` blocks every email, transactional included, because the address can't receive mail. `complaint` (the recipient reported spam) and `manual` block marketing email only. Defaults to `manual`.",
    )


class BulkAddSuppressionsRequestSerializer(serializers.Serializer):
    suppressions = BulkSuppressionEntrySerializer(
        many=True,
        allow_empty=False,
        max_length=MAX_BULK_SUPPRESSION_ENTRIES,  # type: ignore[call-arg]
        help_text=f"Addresses to suppress, at most {MAX_BULK_SUPPRESSION_ENTRIES} per request.",
    )


class BulkAddSuppressionsResultSerializer(serializers.Serializer):
    total = serializers.IntegerField(help_text="Number of distinct addresses received, after lowercasing.")
    created = serializers.IntegerField(help_text="Number of addresses added to the suppression list.")
    already_present = serializers.IntegerField(
        help_text="Number of addresses that already had an entry. A manual entry or a spam complaint keeps its reason. A `bounce` also makes an entry block transactional email, unless someone removed it from the list."
    )


CONFIRM_COMPLAINTS_HELP_TEXT = (
    "Set to true to remove addresses that are suppressed because the recipient reported a message as spam. "
    "Mailing them again can hurt your sender reputation. Without it, a request that includes one removes nothing "
    "and returns 400."
)

MAX_BULK_REMOVE = 100


class RemoveSuppressionRequestSerializer(serializers.Serializer):
    identifier = serializers.CharField(max_length=512, help_text="The email address to remove.")
    confirm_complaints = serializers.BooleanField(required=False, default=False, help_text=CONFIRM_COMPLAINTS_HELP_TEXT)


class BulkRemoveSuppressionsRequestSerializer(serializers.Serializer):
    identifiers = serializers.ListField(
        child=serializers.CharField(max_length=512),
        min_length=1,
        max_length=MAX_BULK_REMOVE,
        help_text=f"The email addresses to remove, at most {MAX_BULK_REMOVE} per request.",
    )
    confirm_complaints = serializers.BooleanField(required=False, default=False, help_text=CONFIRM_COMPLAINTS_HELP_TEXT)


class BulkRemoveSuppressionsResponseSerializer(serializers.Serializer):
    removed = serializers.ListField(
        child=serializers.CharField(), help_text="Addresses removed from the suppression list."
    )
    not_found = serializers.ListField(
        child=serializers.CharField(), help_text="Addresses that were not on the suppression list."
    )


def _normalized(identifier: str) -> str:
    return identifier.strip().lower()


@extend_schema(extensions={"x-swagger-tag": "email_subscriptions"})
class MessageSuppressionViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    """
    Per-team email suppression list. Addresses here are skipped before send.

    Entries are added automatically after an address repeatedly soft-bounces, or manually by a
    user. This viewset lets users see and edit the list for full visibility.
    """

    scope_object = "hog_flow"
    # Custom actions must declare their write status so TeamAndOrgViewSetMixin's AccessControlPermission
    # checks hog_flow:write on the mutating endpoints. `suppressions` and the removals also need person:read in their
    # `required_scopes`, because their responses tell which addresses are on the list and which reported spam.
    scope_object_write_actions = [
        "add_suppression",
        "bulk_add_suppressions",
        "remove_suppression",
        "bulk_remove_suppressions",
    ]
    serializer_class = _FallbackSerializer

    @extend_schema(parameters=[IDENTIFIERS_PARAMETER])
    @validated_request(
        query_serializer=SuppressionsListQuerySerializer,
        parameters=[
            OpenApiParameter(name="page", type=int, location=OpenApiParameter.QUERY, required=False),
            OpenApiParameter(name="page_size", type=int, location=OpenApiParameter.QUERY, required=False),
        ],
        responses={200: OpenApiResponse(response=PaginatedMessageSuppressionSerializer)},
        summary="List suppressed email addresses for the team",
    )
    # The rows carry recipient email addresses and their SMTP diagnostics, so reading them is
    # person-data access on top of workflow read — same rationale as the `assets` and
    # `user_blast_radius` actions on HogFlowViewSet. Without `person:read` a workflow-only token
    # could enumerate who a team emails, and probe whether a given address is known by paging for
    # it. The UI uses session auth, which skips scope checks, so the suppression list is unaffected.
    @action(detail=False, methods=["get"], required_scopes=["hog_flow:read", "person:read"])
    def suppressions(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        """List suppressed recipients for the team, most recently updated first."""
        # Resource-level check: `AccessControlPermission` only guarantees the caller has some
        # hog_flow object access. Since this endpoint returns team-wide data (every suppressed
        # recipient + their SMTP diagnostics) with no per-workflow object, require project-wide
        # hog_flow viewer access — otherwise a member granted access to a single workflow could
        # read the entire team's suppression list.
        if not authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id), action=Action.VIEW
        ):
            raise PermissionDenied("You need hog_flow viewer access to view the suppression list.")

        suppressions = list_active_suppressions(
            self.team_id,
            request.validated_query_data.get("search"),
            request.validated_query_data.get("identifiers"),
        )

        paginator = SuppressionPagination()
        # The paginator only needs len() and slicing, which the facade's sequence provides.
        page: list[Suppression] | None = paginator.paginate_queryset(suppressions, request)  # type: ignore[arg-type]
        if page is not None:
            serializer = MessageSuppressionSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        serializer = MessageSuppressionSerializer(suppressions, many=True)
        return Response(serializer.data)

    @extend_schema(
        request=AddSuppressionRequestSerializer,
        responses={201: MessageSuppressionSerializer},
        summary="Manually add an email address to the suppression list",
    )
    @action(detail=False, methods=["post"])
    def add_suppression(self, request: Request, **kwargs: Any) -> Response:
        """Manually suppress an email address so no workflow sends to it."""
        self._require_editor_access()
        serializer = AddSuppressionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        added = add_manual_suppression(
            self.team_id, _normalized(serializer.validated_data["identifier"]), request.user.id
        )

        response_status = status.HTTP_201_CREATED if added.created else status.HTTP_200_OK
        return Response(MessageSuppressionSerializer(added.suppression).data, status=response_status)

    @extend_schema(
        request=BulkAddSuppressionsRequestSerializer,
        responses={200: BulkAddSuppressionsResultSerializer},
        summary="Add multiple email addresses to the suppression list",
    )
    @action(detail=False, methods=["post"])
    def bulk_add_suppressions(self, request: Request, **kwargs: Any) -> Response:
        """Suppress every address in the list. An address that already has an entry keeps it, and a `bounce` also makes that entry block transactional email. Repeating a call is safe."""
        self._require_editor_access()
        serializer = BulkAddSuppressionsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        requests = [
            BulkSuppressionRequest(identifier=_normalized(entry["identifier"]), source=entry["reason"].upper())
            for entry in serializer.validated_data["suppressions"]
        ]
        result = bulk_add_suppressions(self.team_id, requests, request.user.id)

        return Response(BulkAddSuppressionsResultSerializer(result).data, status=status.HTTP_200_OK)

    @extend_schema(
        request=RemoveSuppressionRequestSerializer,
        responses={204: None},
        summary="Remove an email address from the suppression list",
    )
    @action(detail=False, methods=["post"], required_scopes=["hog_flow:write", "person:read"])
    def remove_suppression(self, request: Request, **kwargs: Any) -> Response:
        """Remove an address from the suppression list so it can receive messages again."""
        self._require_editor_access()
        serializer = RemoveSuppressionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        result = self._remove(
            [_normalized(serializer.validated_data["identifier"])], serializer.validated_data["confirm_complaints"]
        )
        if not result.removed:
            return Response({"error": "Suppression not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=BulkRemoveSuppressionsRequestSerializer,
        responses={200: BulkRemoveSuppressionsResponseSerializer},
        summary="Remove several email addresses from the suppression list",
    )
    @action(detail=False, methods=["post"], required_scopes=["hog_flow:write", "person:read"])
    def bulk_remove_suppressions(self, request: Request, **kwargs: Any) -> Response:
        """Remove up to 100 addresses from the suppression list so they can receive messages again."""
        self._require_editor_access()
        serializer = BulkRemoveSuppressionsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        identifiers = list({_normalized(identifier) for identifier in serializer.validated_data["identifiers"]})
        result = self._remove(identifiers, serializer.validated_data["confirm_complaints"])
        return Response(BulkRemoveSuppressionsResponseSerializer(result).data)

    def _require_editor_access(self) -> None:
        # Team-wide mutation with no per-workflow object — require project-wide hog_flow editor
        # access. Otherwise an editor grant on one workflow could add arbitrary addresses to the
        # team's suppression list, blocking unrelated (including transactional) delivery.
        if not authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id), action=Action.EDIT
        ):
            raise PermissionDenied("You need hog_flow editor access to modify the suppression list.")

    def _remove(self, identifiers: list[str], confirm_complaints: bool) -> RemovedSuppressions:
        try:
            return remove_suppressions(self.team_id, identifiers, confirm_complaints)
        except ComplaintConfirmationRequired as error:
            raise ValidationError(
                {
                    "confirm_complaints": (
                        "These addresses are suppressed because the recipient reported a message as spam: "
                        f"{', '.join(error.identifiers)}. Set confirm_complaints to true to remove them."
                    )
                },
                code="complaint_confirmation_required",
            )
