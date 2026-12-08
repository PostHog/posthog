from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import CharField, Count, Exists, OuterRef, Q, QuerySet, Subquery, Sum
from django.db.models.functions import Cast
from django.http import Http404, HttpResponseRedirect
from django.utils import timezone

import structlog
import posthoganalytics
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
    extend_schema_field,
    extend_schema_view,
)
from rest_framework import (
    serializers,
    status as drf_status,
    viewsets,
)
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, MethodNotAllowed, NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.pagination import BoundedLimitOffsetPagination
from posthog.api.person import get_person_name
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.tagged_item import (
    TAG_NAME_MAX_LENGTH,
    BulkUpdateTagsAction,
    BulkUpdateTagsUUIDRequestSerializer,
    BulkUpdateTagsUUIDResponseSerializer,
    TaggedItemSerializerMixin,
    TaggedItemViewSetMixin,
    apply_bulk_tag_changes,
    current_tag_names,
    normalize_tag_names,
    set_tags_on_object,
)
from posthog.api.uploaded_media import conversations_reply_images_enabled
from posthog.auth import SessionAuthentication
from posthog.dataclasses import frozen
from posthog.event_usage import groups, report_user_action
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.models import OrganizationMembership, Tag
from posthog.models.activity_logging.activity_log import Change, Detail, Trigger, log_activity
from posthog.models.comment import Comment
from posthog.models.person.person import Person
from posthog.models.person.util import get_person_by_distinct_id, get_persons_by_distinct_ids
from posthog.models.uploaded_media import (
    MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT,
    is_inline_safe_content_type,
)
from posthog.permissions import (
    APIScopePermission,
    filter_visible_project_objects,
    is_scout_sandbox_request,
    is_service_auth,
    request_subject,
    scopes_caller_lacks,
)
from posthog.personhog_client.caller_tag import personhog_caller_tag
from posthog.rate_limit import (
    ComposeTicketBurstThrottle,
    ComposeTicketSustainedThrottle,
    TicketAiRerunBurstThrottle,
    TicketAiRerunSustainedThrottle,
    TicketNoteBurstThrottle,
    TicketNoteSustainedThrottle,
    TicketTagsBurstThrottle,
    TicketTagsSustainedThrottle,
)

from products.access_control.backend.models.role import Role
from products.access_control.backend.presentation.access_control import (
    AccessControlViewSetMixin,
    UserAccessControlSerializerMixin,
)
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.authorization.backend.presentation.resources import resource_for_object
from products.conversations.backend.ai.evidence import citations_for_ticket, hydrate_ai_sources
from products.conversations.backend.ai.handoff import (
    HANDOFF_STATUSES,
    AiHandoffReason,
    filter_ai_handoffs,
    handoff_reason,
    latest_ai_note_previews,
    reason_q,
)
from products.conversations.backend.ai.human_outcome import AiDraftHumanOutcome, record_human_outcome
from products.conversations.backend.ai.rerun import ManualRerunRefused, start_manual_rerun
from products.conversations.backend.api.serializers import TicketAssignmentSerializer
from products.conversations.backend.api.ticket_external_references import TicketExternalReferenceActionsMixin
from products.conversations.backend.api.ticket_filters import (
    AI_TRIAGE_FILTER_VALUES,
    apply_ticket_filters,
    is_ticket_number_search,
    parse_stored_view_filters,
    query_params_to_view_filters,
)
from products.conversations.backend.cache import (
    get_cached_ai_handoff_counts,
    get_cached_unread_count,
    invalidate_identity_tickets_cache,
    invalidate_tickets_cache,
    invalidate_unread_count_cache,
    set_cached_ai_handoff_counts,
    set_cached_unread_count,
)
from products.conversations.backend.events import (
    capture_ticket_assigned,
    capture_ticket_priority_changed,
    capture_ticket_status_changed,
    has_unverified_relayed_identity,
)
from products.conversations.backend.metrics import TICKET_SEARCH_DURATION_SECONDS
from products.conversations.backend.models import (
    EmailChannel,
    EmailChannelKind,
    EmailMessageMapping,
    Ticket,
    TicketAssignment,
    TicketView,
)
from products.conversations.backend.models.constants import (
    WORKFLOW_AUTHOR_TYPE,
    AiFeedbackReason,
    Channel,
    ChannelDetail,
    LastMessageFrom,
    Status,
    TicketMessageType,
)
from products.conversations.backend.person_lookup import _get_persons_by_email
from products.conversations.backend.services.attachments import (
    CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE,
    CONVERSATIONS_MAX_IMAGE_BYTES,
    find_disallowed_image_sources,
    resolve_attachment_content_type,
    sanitize_attachment_filename,
    save_uploaded_media,
)
from products.conversations.backend.services.delivery import cancel_open_deliveries_for_ticket
from products.conversations.backend.services.messages import (
    TICKET_MESSAGE_SCOPE,
    public_ticket_message_context,
    ticket_message_type,
)
from products.conversations.backend.services.setup_test_ticket import (
    DEFAULT_SETUP_TEST_MESSAGE,
    create_setup_test_ticket,
)
from products.conversations.backend.services.team_attachments import (
    TEAM_DOWNLOAD_URL_SECONDS,
    download_url,
    get_ticket_team_attachment,
    team_attachment_url,
)
from products.conversations.backend.tasks.email import cancel_pending_email_replies_for_ticket

from .. import reply_dedupe

if TYPE_CHECKING:
    from posthog.models import Organization, User

logger = structlog.get_logger(__name__)


class UserTicketAssignee(TypedDict):
    id: int
    type: Literal["user"]


class RoleTicketAssignee(TypedDict):
    id: str
    type: Literal["role"]


TicketAssignee = UserTicketAssignee | RoleTicketAssignee


class TicketErrorSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Human-readable error message.")
    error_type = serializers.CharField(required=False, help_text="Machine-readable error code.")


class TicketMessageSerializer(serializers.Serializer):
    """A single message in a ticket thread (output-only)."""

    id = serializers.UUIDField(read_only=True, help_text="Message (comment) UUID.")
    message_type = serializers.ChoiceField(
        choices=TicketMessageType.choices,
        read_only=True,
        help_text=(
            "What the message is, and whether it was sent to the customer. "
            "customer_message: written by the customer. "
            "sent_reply: a reply sent to the customer by a teammate, a workflow or the AI. "
            "It does not confirm that the customer received it, because delivery can fail. "
            "internal_note: a note for the team only. It was never sent to the customer. "
            "ai_draft: a reply or question the AI wrote for a teammate to review. It was never sent to the customer."
        ),
    )
    content = serializers.CharField(read_only=True, help_text="Plain-text message body.")
    rich_content = serializers.JSONField(read_only=True, allow_null=True, help_text="TipTap rich content JSON, if any.")
    author_type = serializers.CharField(read_only=True, help_text="One of: customer, support, AI.")
    author_name = serializers.CharField(read_only=True, help_text="Display name of the author.")
    author_email = serializers.EmailField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Email of the authoring PostHog user, when the message was written by one "
            "(support replies and internal notes). Null for customer and AI messages."
        ),
    )
    is_private = serializers.BooleanField(
        read_only=True, help_text="True for internal notes not visible to the customer."
    )
    has_full_email_content = serializers.BooleanField(
        read_only=True, help_text="True when the complete inbound email body can be retrieved."
    )
    version = serializers.IntegerField(read_only=True, help_text="Edit count. 0 means never edited.")
    created_at = serializers.DateTimeField(read_only=True)


class TicketFullEmailSerializer(serializers.Serializer):
    content = serializers.CharField(read_only=True, help_text="Full inbound email body in Markdown.")


class TicketNoteUpdateRequestSerializer(serializers.Serializer):
    """Payload for updating a private note on a ticket."""

    message = serializers.CharField(
        max_length=5000,
        help_text="Updated note content in markdown.",
    )
    rich_content = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional TipTap rich content JSON. Omit or pass null to clear previous rich content "
            "so the thread falls back to the markdown message. Each image src must be the url of an image "
            "uploaded to this project."
        ),
    )

    def validate_message(self, value: str) -> str:
        if not value or not value.strip():
            raise serializers.ValidationError("Message content is required.")
        return value.strip()

    def validate_rich_content(self, value: object) -> object:
        if value is None:
            return value
        try:
            serialized = json.dumps(value)
        except (TypeError, ValueError) as e:
            raise serializers.ValidationError("Rich content must be JSON-serializable.") from e
        if len(serialized) > 100_000:
            raise serializers.ValidationError("Rich content too large (max 100KB).")
        return value


class TicketNoteCreateRequestSerializer(TicketNoteUpdateRequestSerializer):
    """Payload for adding a private note to a ticket. It has no privacy field: the note is always private."""

    message = serializers.CharField(
        max_length=5000,
        help_text="Note content in markdown. The note is visible to your team only and is never sent to the customer.",
    )
    rich_content = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional TipTap rich content JSON for the note. Omit it to show the markdown message. Each image "
            "src must be the url of an image uploaded to this project."
        ),
    )


class TicketReplyRequestSerializer(serializers.Serializer):
    """Payload for posting a reply or internal note to a ticket."""

    message = serializers.CharField(
        max_length=5000,
        help_text="Reply content in markdown.",
    )
    is_private = serializers.BooleanField(
        default=False,
        help_text=(
            "If true, store as an internal note (not sent to the customer). "
            "If false, the reply is delivered to the customer over the ticket's channel."
        ),
    )
    rich_content = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional TipTap rich content JSON for formatted messages. When set, channels deliver this "
            'instead of message. Images need it: add a node {"type": "image", "attrs": {"src": <url>, '
            '"alt": <text>}} to the "doc" content. Each src must be the url of an image uploaded to '
            "this project, or the request fails with a 400."
        ),
    )

    def validate_message(self, value: str) -> str:
        if not value or not value.strip():
            raise serializers.ValidationError("Message content is required.")
        return value.strip()

    def validate_rich_content(self, value: object) -> object:
        if value is None:
            return value
        try:
            serialized = json.dumps(value)
        except (TypeError, ValueError) as e:
            raise serializers.ValidationError("Rich content must be JSON-serializable.") from e
        if len(serialized) > 100_000:
            raise serializers.ValidationError("Rich content too large (max 100KB).")
        return value


class TicketAttachmentUploadRequestSerializer(serializers.Serializer):
    file = serializers.FileField(allow_empty_file=False, help_text="File to attach.")

    def validate_file(self, value: UploadedFile) -> UploadedFile:
        if value.size is None or value.size > CONVERSATIONS_MAX_IMAGE_BYTES:
            raise serializers.ValidationError(
                f"Attachments must be under {CONVERSATIONS_MAX_IMAGE_BYTES // (1024 * 1024)} MiB.",
                code="file_too_large",
            )
        return value


class TicketAttachmentSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID of the stored file.")
    url = serializers.CharField(
        help_text="Download URL of the stored file. A document on a widget ticket needs a signed-in team member."
    )
    name = serializers.CharField(help_text="Sanitized file name.")
    content_type = serializers.CharField(
        help_text="Stored content type. Inline-safe images come back as their decoded image type."
    )


class AiFeedbackRequestSerializer(serializers.Serializer):
    """Payload for recording reviewer feedback on an AI reply."""

    message_id = serializers.CharField(max_length=200, help_text="ID of the AI message being rated.")
    rating = serializers.ChoiceField(choices=["good", "bad"], help_text="Reviewer rating: good or bad.")
    feedback_text = serializers.CharField(
        required=False, allow_blank=True, max_length=2000, help_text="Optional text explaining a bad rating."
    )
    reasons = serializers.ListField(
        child=serializers.ChoiceField(choices=AiFeedbackReason.choices),
        required=False,
        allow_empty=True,
        max_length=len(AiFeedbackReason.choices),
        help_text="Optional reasons for a bad rating. Ignored for a good rating.",
    )


class AiRerunResponseSerializer(serializers.Serializer):
    """Returned when a Support AI run was started for a ticket."""

    workflow_id = serializers.CharField(help_text="ID of the Support AI run that was started.")


class AiHumanOutcomeRequestSerializer(serializers.Serializer):
    """Payload for recording whether a human adopted an AI draft."""

    message_id = serializers.CharField(max_length=200, help_text="ID of the private AI draft being adopted.")
    outcome = serializers.ChoiceField(
        choices=AiDraftHumanOutcome.choices,
        help_text="used when the human inserts the draft as-is; edited after they change it in the composer.",
    )


class ComposeTicketSerializer(serializers.Serializer):
    recipient_email = serializers.EmailField(
        help_text="Recipient email address.",
    )
    recipient_distinct_id = serializers.CharField(
        required=False,
        max_length=400,
        help_text="PostHog distinct_id to link the ticket to a person. Falls back to recipient_email.",
    )
    email_subject = serializers.CharField(
        required=False,
        max_length=500,
        help_text="Email subject line.",
    )
    email_config_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="ID of the support email channel to send from. Omit it to send from the team's default support channel.",
    )
    message = serializers.CharField(
        max_length=5000,
        help_text="Message content in markdown.",
    )
    rich_content = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "TipTap rich content JSON for formatted messages. Each image src must be the url of an image "
            "uploaded to this project."
        ),
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        default=list,
        max_length=100,
        help_text="Tags to apply to the new ticket, e.g. to mark its source. Each is normalized (lowercased, trimmed). Up to 100.",
    )

    def validate_message(self, value: str) -> str:
        if not value or not value.strip():
            raise serializers.ValidationError("Message content is required.")
        return value.strip()

    def validate_rich_content(self, value: object) -> object:
        if value is None:
            return value
        try:
            serialized = json.dumps(value)
        except (TypeError, ValueError) as e:
            raise serializers.ValidationError("Rich content must be JSON-serializable.") from e
        if len(serialized) > 100_000:
            raise serializers.ValidationError("Rich content too large (max 100KB).")
        return value


class ComposeTicketResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Created ticket UUID.")
    ticket_number = serializers.IntegerField(help_text="Human-readable ticket number.")


class SetupTestTicketSerializer(serializers.Serializer):
    message = serializers.CharField(
        required=False,
        max_length=5000,
        default=DEFAULT_SETUP_TEST_MESSAGE,
        help_text="First customer message of the test ticket. Defaults to a short sample message.",
    )

    def validate_message(self, value: str) -> str:
        if not value.strip():
            raise serializers.ValidationError("Message content is required.")
        return value.strip()


BULK_UPDATE_STATUS_MAX_IDS = 500


class BulkUpdateStatusRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        max_length=BULK_UPDATE_STATUS_MAX_IDS,
        help_text="List of ticket UUIDs to update.",
    )
    status = serializers.ChoiceField(
        choices=Status.choices,
        help_text="New status to apply to all selected tickets: new, open, pending, on_hold, or resolved.",
    )


class BulkUpdateStatusResponseSerializer(serializers.Serializer):
    updated = serializers.IntegerField(help_text="Number of tickets whose status actually changed.")
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="UUIDs of the tickets whose status changed.",
    )


class TicketPagination(BoundedLimitOffsetPagination):
    default_limit = 100
    max_limit = 1000


class TicketMessagePagination(BoundedLimitOffsetPagination):
    default_limit = 50
    max_limit = 200


class TicketPersonSerializer(serializers.Serializer):
    """Minimal person serializer for embedding in ticket responses."""

    id = serializers.UUIDField(source="uuid", read_only=True)
    name = serializers.SerializerMethodField()
    distinct_ids = serializers.ListField(child=serializers.CharField(), read_only=True)
    properties = serializers.DictField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    is_identified = serializers.BooleanField(read_only=True)

    def get_name(self, person: Person) -> str:
        team = self.context.get("team")
        if team is None:
            return ""
        return get_person_name(team, person)


# An open map: the widget sends whatever it captured, and the sanitiser bounds the size and the
# value types rather than the key set. The two keys the ticket scene reads are named so a client
# knows they are the ones to expect, and `additionalProperties` keeps the rest honest.
_TICKET_SESSION_CONTEXT_SCHEMA = {
    "type": "object",
    "description": (
        "Context captured with the ticket. Values are strings, numbers or booleans. Keys are whatever "
        "the widget sent, commonly current_url, replay_url, browser, os and sdk_version."
    ),
    "additionalProperties": True,
    "properties": {
        "current_url": {"type": "string", "description": "Page the reporter was on."},
        "replay_url": {"type": "string", "description": "Replay of the session the ticket came from."},
    },
}


@extend_schema_field(_TICKET_SESSION_CONTEXT_SCHEMA)
class TicketSessionContextField(serializers.JSONField):
    pass


class TicketSerializer(UserAccessControlSerializerMixin, TaggedItemSerializerMixin, serializers.ModelSerializer):
    assignee = TicketAssignmentSerializer(source="assignment", read_only=True)
    person = TicketPersonSerializer(read_only=True, allow_null=True)
    email_to = serializers.SerializerMethodField()
    session_context = TicketSessionContextField(read_only=True)
    last_message_from = serializers.SerializerMethodField(
        help_text=(
            "Who wrote the latest customer-visible message: customer, teammate, ai, or workflow. "
            "Private notes are skipped. Null when the ticket has no public messages."
        )
    )
    last_message_author_id = serializers.SerializerMethodField(
        help_text="User ID of the teammate who wrote the latest customer-visible message. Null otherwise."
    )
    ai_handoff_reason = serializers.SerializerMethodField(
        help_text=(
            "What the finished AI run asks of a teammate: reply_ready (a drafted reply to review and send), "
            "question_ready (a drafted clarifying question), or needs_answer (the AI could not draft a reply). "
            "Null when the AI has not finished, or when its reply went to the customer."
        )
    )
    ai_note_preview = serializers.SerializerMethodField(
        help_text=(
            "First characters of the latest private AI note on the ticket. "
            "Only set on list requests that pass `ai_handoff`. Null otherwise."
        )
    )

    class Meta:
        model = Ticket
        fields = [
            "id",
            "ticket_number",
            "channel_source",
            "channel_detail",
            "distinct_id",
            "status",
            "priority",
            "assignee",
            "anonymous_traits",
            "identity_verified",
            "ai_resolved",
            "escalation_reason",
            "ai_triage",
            "created_at",
            "updated_at",
            "message_count",
            "last_message_at",
            "last_message_text",
            "last_message_from",
            "last_message_author_id",
            "ai_handoff_reason",
            "ai_note_preview",
            "unread_team_count",
            "unread_customer_count",
            "session_id",
            "session_context",
            "sla_due_at",
            "snoozed_until",
            "slack_channel_id",
            "slack_thread_ts",
            "slack_team_id",
            "email_subject",
            "email_from",
            "email_to",
            "cc_participants",
            "github_repo",
            "github_issue_number",
            "zendesk_ticket_id",
            "intercom_conversation_id",
            "pylon_issue_id",
            "organization_id",
            "organization_id_source",
            "person",
            "tags",
            "user_access_level",
        ]
        read_only_fields = [
            "id",
            "ticket_number",
            "channel_source",
            "channel_detail",
            "distinct_id",
            "created_at",
            "message_count",
            "last_message_at",
            "last_message_text",
            "unread_team_count",
            "unread_customer_count",
            "assignee",
            "session_id",
            "session_context",
            "slack_channel_id",
            "slack_thread_ts",
            "slack_team_id",
            "email_subject",
            "email_from",
            "email_to",
            "cc_participants",
            "github_repo",
            "github_issue_number",
            "zendesk_ticket_id",
            "intercom_conversation_id",
            "pylon_issue_id",
            "organization_id",
            "organization_id_source",
            "person",
            "ai_triage",
            "identity_verified",
        ]
        extra_kwargs = {
            "identity_verified": {
                "help_text": (
                    "Trust signal indicating whether the ticket's claimed identity was attested by the server "
                    "(widget HMAC, SPF-authenticated email, or a signature-validated platform webhook). "
                    "True when verified, false when assessed but not attested, null when unknown "
                    "(e.g. created before this signal existed)."
                )
            },
            "status": {"help_text": "Ticket status: new, open, pending, on_hold, or resolved"},
            "priority": {"help_text": "Ticket priority: low, medium, high, or critical. Null if unset."},
            "sla_due_at": {"help_text": "SLA deadline set via workflows. Null means no SLA."},
            "anonymous_traits": {"help_text": "Customer-provided traits such as name and email"},
            "intercom_conversation_id": {
                "help_text": "Intercom conversation id when the ticket was imported from Intercom. Null otherwise."
            },
            "pylon_issue_id": {"help_text": "Pylon issue id when the ticket was imported from Pylon. Null otherwise."},
            "organization_id": {
                "help_text": "Customer's PostHog organization group key, resolved at ticket creation. Null when unknown."
            },
            "organization_id_source": {
                "help_text": "How organization_id was resolved: 'person' (from the requester's identity) or "
                "'slack_channel_account' (inferred from the customer analytics account linked to the ticket's Slack channel). "
                "Null when organization_id is unset."
            },
            "ai_triage": {
                "help_text": (
                    "AI support pipeline triage and outcome (status, result, ticket_type, confidence, "
                    "attempts, verdict, blocker, sources). Retrieve hydrates sources from citations."
                )
            },
        }

    def to_representation(self, instance: Ticket) -> dict[str, Any]:
        data = super().to_representation(instance)
        view = self.context.get("view")
        if getattr(view, "action", None) != "retrieve":
            return data
        triage = dict(data.get("ai_triage") or {})
        citations = citations_for_ticket(instance, triage)
        if citations:
            triage["sources"] = [
                source.to_dict() for source in hydrate_ai_sources(team_id=instance.team_id, citations=citations)
            ]
            data["ai_triage"] = triage
        return data

    @extend_schema_field(serializers.ChoiceField(choices=LastMessageFrom.choices, allow_null=True))
    def get_last_message_from(self, obj: Ticket) -> str | None:
        return getattr(obj, "last_message_from", None)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_last_message_author_id(self, obj: Ticket) -> int | None:
        return getattr(obj, "last_message_author_id", None)

    @extend_schema_field(serializers.ChoiceField(choices=AiHandoffReason.choices, allow_null=True))
    def get_ai_handoff_reason(self, obj: Ticket) -> str | None:
        return handoff_reason(obj.ai_triage)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_ai_note_preview(self, obj: Ticket) -> str | None:
        return getattr(obj, "ai_note_preview", None)

    def get_email_to(self, obj: Ticket) -> str | None:
        config = getattr(obj, "email_config", None)
        if config is not None:
            return config.from_email
        return None


class UserTicketAssigneeRequestSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Assign the ticket to a user.")
    id = serializers.IntegerField(help_text="User ID.")


class RoleTicketAssigneeRequestSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Assign the ticket to a role.")
    id = serializers.UUIDField(help_text="Role ID.")


_TICKET_ASSIGNEE_REQUEST_SCHEMA = PolymorphicProxySerializer(
    component_name="TicketAssigneeRequest",
    serializers={
        "user": UserTicketAssigneeRequestSerializer,
        "role": RoleTicketAssigneeRequestSerializer,
    },
    resource_type_field_name="type",
)


@extend_schema_field(_TICKET_ASSIGNEE_REQUEST_SCHEMA)
class TicketAssigneeRequestField(serializers.Field):
    def to_internal_value(self, data: object) -> TicketAssignee | None:
        try:
            return validate_assignee(data)
        except serializers.ValidationError as error:
            if isinstance(error.detail, dict) and "assignee" in error.detail:
                raise serializers.ValidationError(error.detail["assignee"]) from error
            raise


MAX_TAGS_ADDED_PER_UPDATE = 100
# Inbound email sets these traits, and they keep unverified relayed or forwarded mail private and unattributed.
INBOUND_EMAIL_TRAIT_KEYS = frozenset({"email_relayed", "email_forwarded"})


class TicketUpdateRequestSerializer(TaggedItemSerializerMixin, serializers.ModelSerializer):
    """Fields accepted when updating a ticket."""

    assignee = TicketAssigneeRequestField(
        required=False,
        allow_null=True,
        write_only=True,
        help_text="User or role to assign. Pass null to remove the current assignee.",
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=TAG_NAME_MAX_LENGTH),
        required=False,
        help_text=(
            f"Tag names to apply to the ticket, each up to {TAG_NAME_MAX_LENGTH} characters. "
            "By default the list replaces the ticket's current tags; "
            f"see tags_mode. A request can add up to {MAX_TAGS_ADDED_PER_UPDATE} new tags."
        ),
    )
    tags_mode = serializers.ChoiceField(
        choices=BulkUpdateTagsAction.choices,
        required=False,
        default=BulkUpdateTagsAction.SET,
        write_only=True,
        help_text=(
            "How tags apply: 'set' replaces the ticket's current tags, 'add' keeps them and adds these, "
            "'remove' deletes only these. Defaults to 'set'."
        ),
    )

    class Meta:
        model = Ticket
        fields = [
            "status",
            "priority",
            "assignee",
            "anonymous_traits",
            "ai_resolved",
            "escalation_reason",
            "sla_due_at",
            "snoozed_until",
            "tags",
            "tags_mode",
        ]
        extra_kwargs = {
            "status": {"help_text": "Ticket status: new, open, pending, on_hold, or resolved."},
            "priority": {"help_text": "Ticket priority: low, medium, high, or critical. Pass null to clear it."},
            "anonymous_traits": {"help_text": "Customer details such as name and email."},
            "ai_resolved": {"help_text": "Whether AI resolved the ticket."},
            "escalation_reason": {"help_text": "Reason the ticket was escalated. Pass null to clear it."},
            "sla_due_at": {"help_text": "SLA deadline. Pass null to clear it."},
            "snoozed_until": {"help_text": "Time to reopen the ticket. Pass null to reopen it now."},
        }

    def validate_anonymous_traits(self, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise serializers.ValidationError(
                "Send customer details as an object of fields, such as name and email.", code="invalid"
            )
        return value

    def validate_tags(self, value: list[str]) -> list[str]:
        # The cap counts new tags only. A client sends the whole list on every save, so a cap on
        # its length would reject every update of a ticket that already has more tags than the cap.
        current = current_tag_names(self.instance) if self.instance else set()
        if len(normalize_tag_names(value) - current) > MAX_TAGS_ADDED_PER_UPDATE:
            raise serializers.ValidationError(
                f"A request can add up to {MAX_TAGS_ADDED_PER_UPDATE} new tags. Add the rest in another request.",
                code="max_new_tags",
            )
        return value

    def update(self, instance: Ticket, validated_data: dict[str, Any]) -> Ticket:
        validated_data.pop("assignee", None)
        tags = validated_data.pop("tags", None)
        validated_data.pop("tags_mode", None)
        traits = validated_data.get("anonymous_traits")
        if isinstance(traits, dict):
            existing = instance.anonymous_traits if isinstance(instance.anonymous_traits, dict) else {}
            kept = {key: value for key, value in existing.items() if key in INBOUND_EMAIL_TRAIT_KEYS}
            validated_data["anonymous_traits"] = {**traits, **kept}
        for field, value in validated_data.items():
            setattr(instance, field, value)
        # Only the submitted columns. A full save writes back every column this request
        # loaded, so a delete that commits in between would be undone.
        instance.save(update_fields=[*validated_data, "updated_at"])
        self._attempt_set_tags(tags, instance)
        return instance

    def _attempt_set_tags(self, tags, obj):
        tags_mode = self.validated_data.get("tags_mode", BulkUpdateTagsAction.SET)
        if tags is None or tags_mode == BulkUpdateTagsAction.SET:
            super()._attempt_set_tags(tags, obj)
            return
        # Resolved from the tags read under the tag lock, not the ones loaded with the ticket,
        # so a tag another request added in between survives.
        apply_bulk_tag_changes([obj], tags_mode, tags)
        # That read is left on the ticket; drop it so the response reads the new tags.
        del obj.prefetched_tags


class TicketUnreadCountResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        min_value=0, help_text="Unread messages across the non-resolved tickets the caller can see."
    )


_AI_HANDOFF_COUNT_KEYS = ("total", *AiHandoffReason.values, "in_progress")
# The handoffs tab filters, other than the reason. The reason is what the counts break down by.
_AI_HANDOFF_COUNT_FILTER_KEYS = frozenset({"assignee", "channel", "priority", "search"})


class TicketAiHandoffCountsResponseSerializer(serializers.Serializer):
    total = serializers.IntegerField(
        min_value=0, help_text="Tickets the AI agent has handed to a teammate and that nobody has replied to since."
    )
    reply_ready = serializers.IntegerField(min_value=0, help_text="Handoffs with a drafted reply to review and send.")
    question_ready = serializers.IntegerField(
        min_value=0, help_text="Handoffs with a drafted clarifying question to review and send."
    )
    needs_answer = serializers.IntegerField(
        min_value=0, help_text="Handoffs where the AI agent could not draft a reply."
    )
    in_progress = serializers.IntegerField(
        min_value=0, help_text="New or open tickets the AI agent is still working on."
    )


class TicketTagSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Tag name, as it appears on tickets.")


PRIORITY_FILTER_PARAM = OpenApiParameter(
    "priority",
    OpenApiTypes.STR,
    location=OpenApiParameter.QUERY,
    description=(
        "Filter by priority. Accepts a single value or a comma-separated list "
        "(e.g. `medium,high`). Valid values: `low`, `medium`, `high`, `critical`."
    ),
)

CHANNEL_SOURCE_FILTER_PARAM = OpenApiParameter(
    "channel_source",
    OpenApiTypes.STR,
    location=OpenApiParameter.QUERY,
    enum=[c.value for c in Channel],
    description="Filter by the channel the ticket originated from.",
)

ASSIGNEE_FILTER_PARAM = OpenApiParameter(
    "assignee",
    OpenApiTypes.STR,
    location=OpenApiParameter.QUERY,
    description=(
        "Filter by assignee. Accepts a single value or a comma-separated list "
        "(matches any, max 100 entries). Each entry is `unassigned` (no assignee), "
        "`me` (the requesting user), `user:<user_id>`, or `role:<role_uuid>`, "
        "e.g. `assignee=unassigned,user:123`."
    ),
)

SEARCH_FILTER_PARAM = OpenApiParameter(
    "search",
    OpenApiTypes.STR,
    location=OpenApiParameter.QUERY,
    description=(
        "Free-text search. A numeric value (optionally prefixed with `#`) matches a ticket number "
        "exactly; otherwise matches against the customer's name or email, the email subject, or "
        "message content (case-insensitive, partial match)."
    ),
)

TICKET_ID_PARAM = OpenApiParameter(
    name="id",
    type=OpenApiTypes.STR,
    location=OpenApiParameter.PATH,
    description="The ticket's UUID or its numeric ticket number.",
)

NOTE_MESSAGE_ID_PARAM = OpenApiParameter(
    name="message_id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description="The UUID of the private note (comment) to edit or delete.",
)

TICKET_MESSAGE_ID_PARAM = OpenApiParameter(
    name="message_id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description="The UUID of the ticket message.",
)


def _status_implied_by_snooze(before: datetime | None, after: datetime | None) -> str | None:
    """Return the status a snooze change implies, or None when it implies no status change.

    Snoozing a ticket puts it on hold, and unsnoozing reopens it. Moving a snooze to a
    different time leaves the status alone.
    """
    if before is None and after is not None:
        return Status.ON_HOLD
    if before is not None and after is None:
        return Status.OPEN
    return None


def _activity_value(value: Any) -> Any:
    """Render a field value for the activity log. Datetimes go in as ISO strings."""
    return value.isoformat() if isinstance(value, datetime) else value


def _ticket_action_properties(ticket: Ticket) -> dict[str, Any]:
    return {
        "channel_source": ticket.channel_source,
        "ticket_status": ticket.status,
        "is_assigned": getattr(ticket, "assignment", None) is not None,
        "ai_triage_result": (ticket.ai_triage or {}).get("result"),
    }


@frozen
class _TicketFields:
    """The ticket fields a single-ticket update compares before and after saving."""

    status: str
    priority: str | None
    sla_due_at: datetime | None
    snoozed_until: datetime | None

    @classmethod
    def read_from(cls, ticket: Ticket) -> _TicketFields:
        return cls(
            status=ticket.status,
            priority=ticket.priority,
            sla_due_at=ticket.sla_due_at,
            snoozed_until=ticket.snoozed_until,
        )


@frozen
class _TicketUpdateDiff:
    """What a single-ticket update changed, and therefore which side effects run."""

    before: _TicketFields
    after: _TicketFields
    # True when the request carried an assignee, which is not the same as the assignment
    # having changed. assign_ticket() decides that, and stays silent when it did not.
    assignee_submitted: bool

    @property
    def status_changed(self) -> bool:
        return self.before.status != self.after.status

    @property
    def priority_changed(self) -> bool:
        return self.before.priority != self.after.priority

    @property
    def crosses_resolved(self) -> bool:
        return self.status_changed and Status.RESOLVED in (self.before.status, self.after.status)

    @property
    def has_changes(self) -> bool:
        return self.assignee_submitted or self.before != self.after

    def activity_changes(self) -> list[Change]:
        """Build the activity-log entries for every field this update touched."""
        fields: list[tuple[str, Any, Any]] = [
            ("status", self.before.status, self.after.status),
            ("priority", self.before.priority, self.after.priority),
            ("sla_due_at", self.before.sla_due_at, self.after.sla_due_at),
            ("snoozed_until", self.before.snoozed_until, self.after.snoozed_until),
        ]
        # Compare the raw values, so two datetimes for the same instant in different
        # timezones do not register as a change, then render for the log.
        return [
            Change(
                type="Ticket",
                field=field,
                before=_activity_value(before),
                after=_activity_value(after),
                action="changed",
            )
            for field, before, after in fields
            if before != after
        ]


@extend_schema_view(
    retrieve=extend_schema(parameters=[TICKET_ID_PARAM]),
    update=extend_schema(
        parameters=[TICKET_ID_PARAM], request=TicketUpdateRequestSerializer, responses=TicketSerializer
    ),
    partial_update=extend_schema(
        parameters=[TICKET_ID_PARAM], request=TicketUpdateRequestSerializer, responses=TicketSerializer
    ),
    destroy=extend_schema(parameters=[TICKET_ID_PARAM], responses={204: None}),
    # The mixin action's default schema documents integer ids; tickets are keyed by UUID.
    bulk_update_tags=extend_schema(
        request=BulkUpdateTagsUUIDRequestSerializer,
        responses={200: BulkUpdateTagsUUIDResponseSerializer},
    ),
)
class TicketViewSet(
    TaggedItemViewSetMixin,
    TeamAndOrgViewSetMixin,
    # Before AccessControlViewSetMixin, whose required-scopes hook it extends.
    TicketExternalReferenceActionsMixin,
    AccessControlViewSetMixin,
    viewsets.ModelViewSet,
):
    scope_object = "ticket"
    scope_object_read_actions = [
        "list",
        "retrieve",
        "unread_count",
        "ai_handoff_counts",
        "tags",
        "messages",
        "full_email",
        "external_references",
        "external_issue_search",
    ]
    # "create" stays listed so a ticket:write token reaches the create() override below and
    # gets a clear 405 (pointing to the SDK), rather than a misleading "not supported" 403.
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "compose",
        "send_test",
        "reply",
        "attachments",
        "ai_feedback",
        "ai_human_outcome",
        "ai_rerun",
        "note",
        "delete_note",
        "create_note",
        "destroy",
        "create_external_reference",
        "delete_external_reference",
    ]
    queryset = Ticket.objects.all()
    serializer_class = TicketSerializer
    permission_classes = [IsAuthenticated, APIScopePermission]
    pagination_class = TicketPagination
    # ``bulk_tag_activity_scope`` stays unset: TaggedItem changes are already mirrored onto the
    # ticket's activity stream (RELATED_OBJECT_ACTIVITY_LOGGERS), so a bulk entry would double-log.
    bulk_update_tags_request_serializer_class = BulkUpdateTagsUUIDRequestSerializer

    # Which search branch safely_get_queryset applied, for the latency histogram.
    _search_path: str | None = None

    def check_permissions(self, request: Request) -> None:
        super().check_permissions(request)
        if is_scout_sandbox_request(request):
            if self.action in {"compose", "note", "delete_note", "attachments"}:
                raise PermissionDenied(
                    "Scouts can add private notes but cannot compose emails, upload files or change existing notes."
                )
            if self.action == "ai_rerun":
                raise PermissionDenied("Scouts cannot start Support AI runs.")
            if self.action == "send_test":
                raise PermissionDenied("Scouts cannot create test tickets.")
            if self.action in {"create_external_reference", "delete_external_reference"}:
                raise PermissionDenied("Scouts cannot create, link or unlink tracker issues.")
            if self.action in {"update", "partial_update"} and "anonymous_traits" in request.data:
                raise PermissionDenied("Scouts cannot change customer identity fields.")

    def _require_editor_access_to_all_tickets(self, request: Request) -> None:
        # The viewset permission also admits a person whose only editor grant is on one existing
        # ticket. A new ticket belongs to no such grant, so creating one needs editor access to all tickets.
        if not is_service_auth(request) and not authorization.check(
            resource=Resource(type=ResourceType.TICKET, project_id=self.team_id),
            action=Action.CREATE,
            subject=request_subject(request),
        ):
            raise PermissionDenied("You do not have editor access to tickets.")

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        """Filter tickets by team."""
        queryset = queryset.filter(team_id=self.team_id)
        queryset = queryset.select_related("assignment", "assignment__user", "assignment__role", "email_config")

        filters: dict[str, Any] = {}
        view_short_id = self.request.query_params.get("view")
        if view_short_id:
            filters = self._get_view_filters(view_short_id)
        # Explicit query params override the saved view's values, so a caller can apply
        # a view and still narrow it further.
        filters.update(query_params_to_view_filters(self.request.query_params))

        channel_detail = self.request.query_params.get("channel_detail")
        if channel_detail and channel_detail in [d.value for d in ChannelDetail]:
            queryset = queryset.filter(channel_detail=channel_detail)

        # Related-ticket matching: a ticket belongs to the same customer if it shares one of the
        # person's merged distinct_ids OR the same email address. Email widens the match to tickets
        # whose distinct_id was never merged into the person (a separate anonymous session, or an
        # email-only ticket). The two params OR together when both are supplied.
        match_q = Q()

        distinct_ids_param = self.request.query_params.get("distinct_ids")
        if distinct_ids_param:
            ids = [id.strip() for id in distinct_ids_param.split(",") if id.strip()][:100]
            if ids:
                match_q |= Q(distinct_id__in=ids)

        emails_param = self.request.query_params.get("emails")
        if emails_param:
            emails = [e.strip() for e in emails_param.split(",") if e.strip()][:100]
            email_q = Q()
            for email in emails:
                email_q |= Q(email_from__iexact=email)
            if email_q:
                match_q |= email_q

        if match_q:
            queryset = queryset.filter(match_q)

        snoozed_param = self.request.query_params.get("snoozed")
        if snoozed_param is not None:
            if snoozed_param.lower() == "true":
                queryset = queryset.filter(snoozed_until__isnull=False)
            elif snoozed_param.lower() == "false":
                queryset = queryset.filter(snoozed_until__isnull=True)

        search = filters.get("search")
        if search:
            self._search_path = "ticket_number" if is_ticket_number_search(search) else "text"

        # Hide tickets the user has been explicitly denied object-level access to (list action only).
        queryset = self._filter_queryset_by_access_level(queryset)

        user = cast("User", self.request.user) if self.request.user and self.request.user.is_authenticated else None
        return apply_ticket_filters(queryset, filters, team=self.team, user=user)

    def _get_view_filters(self, short_id: str) -> dict[str, Any]:
        """Resolve a saved ticket view into the canonical filter shape for apply_ticket_filters."""
        try:
            view = TicketView.objects.get(team_id=self.team_id, short_id=short_id)
        except TicketView.DoesNotExist:
            raise ValidationError({"view": "No saved ticket view matches this short_id."})
        return parse_stored_view_filters(view.filters)

    def safely_get_object(self, queryset):
        """
        Support looking up tickets by either UUID or ticket_number.
        This allows URLs like /tickets/123/ (ticket_number) alongside /tickets/<uuid>/ for backward compatibility.
        """
        lookup_value: str | None = self.kwargs.get("pk")

        if not lookup_value:
            raise Http404("Ticket not found")

        # Try to parse as UUID first
        try:
            uuid.UUID(lookup_value)
            # It's a valid UUID - look up by id
            try:
                return queryset.get(id=lookup_value)
            except Ticket.DoesNotExist:
                raise Http404("Ticket not found")
        except (ValueError, AttributeError):
            # Not a UUID - try as ticket_number (integer)
            try:
                ticket_num = int(lookup_value)
                try:
                    return queryset.get(ticket_number=ticket_num)
                except Ticket.DoesNotExist:
                    raise Http404("Ticket not found")
            except (ValueError, TypeError):
                # Neither UUID nor integer
                raise Http404("Ticket not found")

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["team"] = self.team
        return context

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Soft-delete a ticket. A daily sweeper hard-deletes it after the grace window."""
        ticket = self.get_object()
        access = self.user_access_control
        # Without the access-control add-on there is no manager role to grant, so a
        # team member who can edit tickets can delete them. With it, only a manager
        # or an organization admin can.
        if access.access_controls_supported:
            is_manager = access.check_access_level_for_object(ticket, required_level="manager")
            if not is_manager and not authorization.check(
                resource=Resource.organization(self.team.organization_id),
                action=Action.EDIT,
                subject=request_subject(request),
            ):
                raise PermissionDenied("You need manager access to delete this ticket.")

        with transaction.atomic():
            # Conditional update, so a second concurrent delete cannot move the purge date or the actor.
            now = timezone.now()
            deleted = Ticket.objects.filter(team_id=self.team_id, id=ticket.id).update(
                deleted_at=now, deleted_by=request.user, updated_at=now
            )
            if not deleted:
                raise Http404("Ticket not found")
            ticket.deleted_at = now
            ticket.deleted_by = request.user
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=cast("User", request.user),
                was_impersonated=is_impersonated(request),
                item_id=str(ticket.id),
                scope="Ticket",
                activity="deleted",
                detail=Detail(name=f"Ticket #{ticket.ticket_number}"),
            )

        ticket_id = ticket.id
        team_id = self.team_id
        widget_session_id = ticket.widget_session_id

        def _after_delete() -> None:
            # The delete has committed. One failed step must not skip the others or fail the response.
            steps: list[Callable[[], object]] = [
                lambda: cancel_open_deliveries_for_ticket(team_id=team_id, ticket_id=ticket_id),
                lambda: cancel_pending_email_replies_for_ticket(team_id=team_id, ticket_id=ticket_id),
                lambda: invalidate_unread_count_cache(team_id),
                lambda: invalidate_identity_tickets_cache(team_id),
                lambda: report_user_action(
                    request.user,
                    "support ticket deleted",
                    _ticket_action_properties(ticket),
                    team=self.team,
                    request=request,
                ),
            ]
            if widget_session_id:
                steps.append(lambda: invalidate_tickets_cache(team_id, widget_session_id))
            for step in steps:
                try:
                    step()
                except Exception as e:
                    capture_exception(e, {"ticket_id": str(ticket_id)})

        transaction.on_commit(_after_delete)
        return Response(status=drf_status.HTTP_204_NO_CONTENT)

    @extend_schema(exclude=True)
    def create(self, *args, **kwargs):
        # Tickets are created through their channel (widget, email, Slack, etc.) or the
        # `compose` action, all of which assign team + ticket_number. The bare collection
        # POST can't set those and is not a supported intake path — reject it explicitly
        # instead of 500ing on the NOT NULL violation.
        raise MethodNotAllowed(
            method="POST",
            detail="Creating tickets via this endpoint is not supported. "
            "Use posthog.conversations.sendMessage() from the JavaScript SDK. "
            "See https://posthog.com/docs/support/javascript-api for details.",
        )

    def _attach_last_message_authors(self, tickets: Sequence[Ticket]) -> None:
        """Batch-fetch who wrote each ticket's latest customer-visible message, so the list can show who replied."""
        if not tickets:
            return
        # One indexed LIMIT 1 per ticket, so the cost stays flat as threads grow.
        latest_public_message = (
            Comment.objects.filter(
                team_id=self.team_id,
                scope=TICKET_MESSAGE_SCOPE,
                item_id=Cast(OuterRef("id"), output_field=CharField()),
                deleted=False,
            )
            .filter(public_ticket_message_context())
            .order_by("-created_at")[:1]
        )
        latest_messages = (
            Ticket.objects.filter(team_id=self.team_id, id__in=[ticket.id for ticket in tickets])
            .annotate(
                latest_message_id=Subquery(latest_public_message.values("id")),
                latest_created_by_id=Subquery(latest_public_message.values("created_by_id")),
                latest_item_context=Subquery(latest_public_message.values("item_context")),
            )
            .filter(latest_message_id__isnull=False)
            .values("id", "latest_created_by_id", "latest_item_context")
        )
        by_ticket_id = {
            str(row["id"]): {"created_by_id": row["latest_created_by_id"], "item_context": row["latest_item_context"]}
            for row in latest_messages
        }
        for ticket in tickets:
            row = by_ticket_id.get(str(ticket.id))
            if row is None:
                continue
            context = row["item_context"] if isinstance(row["item_context"], dict) else {}
            author_type = context.get("author_type")
            # Messages without an author type are customer messages, as the widget reads them.
            if author_type == "customer" or (author_type is None and row["created_by_id"] is None):
                ticket.last_message_from = LastMessageFrom.CUSTOMER
            elif author_type == "AI":
                ticket.last_message_from = LastMessageFrom.AI
            elif author_type == WORKFLOW_AUTHOR_TYPE:
                ticket.last_message_from = LastMessageFrom.WORKFLOW
            else:
                ticket.last_message_from = LastMessageFrom.TEAMMATE
                ticket.last_message_author_id = row["created_by_id"]

    def _attach_ai_note_previews(self, tickets: Sequence[Ticket]) -> None:
        if not tickets or not self.request.query_params.get("ai_handoff"):
            return
        previews = latest_ai_note_previews(team_id=self.team_id, ticket_ids=[str(ticket.id) for ticket in tickets])
        for ticket in tickets:
            ticket.ai_note_preview = previews.get(str(ticket.id))

    def _attach_persons_to_tickets(self, tickets: Sequence[Ticket]) -> None:
        """Batch-fetch persons by distinct_id and attach to tickets."""
        distinct_ids = sorted([t.distinct_id for t in tickets if t.distinct_id])
        if not distinct_ids:
            return

        with personhog_caller_tag("conversations/ticket-attach-persons"):
            persons = get_persons_by_distinct_ids(self.team_id, distinct_ids)

        distinct_id_to_person: dict[str, Person] = {}
        distinct_ids_set = set(distinct_ids)
        for person in persons:
            for did in person.distinct_ids:
                if did in distinct_ids_set:
                    distinct_id_to_person[did] = person

        # Attach person to each ticket (dynamic attribute for serialization)
        for ticket in tickets:
            if ticket.distinct_id:
                ticket.person = distinct_id_to_person.get(ticket.distinct_id)

        # Fallback: for email-channel tickets with no person match,
        # try matching on properties.email (handles cases where the
        # person's distinct_id differs from their email address).
        # An unverified relayed email can carry any sender address, so it gets no email match.
        unmatched = [
            t
            for t in tickets
            if t.distinct_id
            and not getattr(t, "person", None)
            and t.channel_source == Channel.EMAIL
            and t.email_from
            and not has_unverified_relayed_identity(t)
        ]
        if unmatched:
            emails = [t.email_from for t in unmatched if t.email_from]
            email_to_person = _get_persons_by_email(self.team, emails)
            for ticket in unmatched:
                if ticket.email_from:
                    found = email_to_person.get(ticket.email_from.lower())
                    if found is not None:
                        ticket.person = found

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "view",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Apply a saved ticket view's filters by its `short_id` (list views via the "
                    "`conversations/views` endpoint). Any filter param passed explicitly overrides "
                    "the view's saved value for that dimension. Returns 400 if no view matches."
                ),
            ),
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Filter by status. Accepts a single value or a comma-separated list "
                    "(e.g. `new,open,pending`). Valid values: `new`, `open`, `pending`, `on_hold`, `resolved`."
                ),
            ),
            PRIORITY_FILTER_PARAM,
            CHANNEL_SOURCE_FILTER_PARAM,
            OpenApiParameter(
                "channel_detail",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                enum=[d.value for d in ChannelDetail],
                description="Filter by the channel sub-type (e.g. `widget_embedded`, `slack_bot_mention`).",
            ),
            ASSIGNEE_FILTER_PARAM,
            OpenApiParameter(
                "date_from",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Only include tickets updated on or after this date. Accepts absolute dates (`2026-01-01`) "
                    "or relative ones (`-7d`, `-1mStart`). Pass `all` to disable the filter."
                ),
            ),
            OpenApiParameter(
                "date_to",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Only include tickets updated on or before this date. Same format as `date_from`.",
            ),
            OpenApiParameter(
                "distinct_ids",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Comma-separated list of person `distinct_id`s to filter by (max 100).",
            ),
            OpenApiParameter(
                "emails",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Comma-separated list of email addresses to filter by, matched case-insensitively "
                    "against `email_from` (max 100). When combined with `distinct_ids`, tickets matching "
                    "either the distinct_ids or the emails are returned (OR)."
                ),
            ),
            SEARCH_FILTER_PARAM,
            OpenApiParameter(
                "sla",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                enum=["breached", "at-risk", "on-track"],
                description=(
                    "Filter by SLA state. `breached` = past `sla_due_at`, `at-risk` = due within the next hour, "
                    "`on-track` = more than an hour remaining."
                ),
            ),
            OpenApiParameter(
                "tags",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description='JSON-encoded array of tag names; returns tickets with ANY of them (OR), e.g. `["billing","urgent"]`.',
            ),
            OpenApiParameter(
                "tags_all",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description='JSON-encoded array of tag names; returns tickets that have ALL of them (AND), e.g. `["billing","urgent"]`.',
            ),
            OpenApiParameter(
                "tags_exclude",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description='JSON-encoded array of tag names; returns tickets that have NONE of them (NOT), e.g. `["escalated"]`.',
            ),
            OpenApiParameter(
                "ai_triage_result",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Filter by AI triage outcome. Accepts a single value or a comma-separated list. "
                    f"Valid values: {', '.join(f'`{v}`' for v in AI_TRIAGE_FILTER_VALUES)}."
                ),
            ),
            OpenApiParameter(
                "ai_handoff",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only tickets the AI agent has handed to a teammate: the AI run is finished, the "
                    "ticket is new or open, and no teammate has replied publicly since the run. Accepts a single "
                    "reason or a comma-separated list. "
                    f"Valid values: {', '.join(f'`{v}`' for v in AiHandoffReason.values)}."
                ),
            ),
            OpenApiParameter(
                "snoozed",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Filter by snooze state: `true` returns only snoozed tickets, `false` only non-snoozed.",
            ),
            OpenApiParameter(
                "order_by",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                enum=[
                    "updated_at",
                    "-updated_at",
                    "sla_due_at",
                    "-sla_due_at",
                    "created_at",
                    "-created_at",
                    "ticket_number",
                    "-ticket_number",
                ],
                description="Sort order. Prefix with `-` for descending. Defaults to `-updated_at`.",
            ),
        ],
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """List tickets with person data attached."""
        # _search_path starts as the class default (None) on each request's fresh
        # viewset instance; filter_queryset sets it when a search filter is applied.
        start = time.perf_counter()
        try:
            queryset = self.filter_queryset(self.get_queryset())
            page = self.paginate_queryset(queryset)

            if page is not None:
                self._attach_persons_to_tickets(page)
                self._attach_last_message_authors(page)
                self._attach_ai_note_previews(page)
                serializer = self.get_serializer(page, many=True)
                return self.get_paginated_response(serializer.data)

            tickets = list(queryset)
            self._attach_persons_to_tickets(tickets)
            self._attach_last_message_authors(tickets)
            self._attach_ai_note_previews(tickets)
            serializer = self.get_serializer(tickets, many=True)
            return Response(serializer.data)
        finally:
            if self._search_path is not None:
                TICKET_SEARCH_DURATION_SECONDS.labels(search_path=self._search_path).observe(
                    time.perf_counter() - start
                )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Get single ticket and mark as read by team."""
        instance = self.get_object()
        # Marking as read is a write to shared team state - gate it by editor access so a
        # viewer can't clear the team's unread indicator just by opening a ticket.
        if (
            instance.unread_team_count > 0
            and not scopes_caller_lacks(request, ["ticket:write"])
            and authorization.check(
                resource=resource_for_object(instance, team=self.team),
                action=Action.EDIT,
                subject=request_subject(request),
            )
        ):
            instance.unread_team_count = 0
            instance.save(update_fields=["unread_team_count"])
            # Invalidate cache since unread count changed
            invalidate_unread_count_cache(self.team_id)

        # Attach person data
        self._attach_persons_to_tickets([instance])
        self._attach_last_message_authors([instance])

        # Track internal analytics
        try:
            report_user_action(
                request.user,
                "support ticket viewed",
                _ticket_action_properties(instance),
                team=self.team,
                request=request,
            )
        except Exception as e:
            capture_exception(e, {"ticket_id": str(instance.id)})

        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Handle ticket updates including assignee changes."""
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        before = _TicketFields.read_from(instance)

        serializer = TicketUpdateRequestSerializer(
            instance,
            data=request.data,
            partial=partial,
            context=self.get_serializer_context(),
        )
        serializer.is_valid(raise_exception=True)

        assignee_submitted = "assignee" in serializer.validated_data
        validated_assignee = serializer.validated_data.get("assignee")
        if assignee_submitted:
            validate_assignee_membership(validated_assignee, self.organization)

        self._save_ticket_fields(
            serializer,
            instance,
            before,
            explicit_status="status" in serializer.validated_data,
        )

        if assignee_submitted:
            _assign_ticket(
                instance,
                validated_assignee,
                self.organization,
                cast("User", request.user),
                self.team_id,
                is_impersonated(request),
            )
            instance.refresh_from_db()

        diff = _TicketUpdateDiff(
            before=before,
            after=_TicketFields.read_from(instance),
            assignee_submitted=assignee_submitted,
        )
        self._emit_update_side_effects(request, instance, diff)

        # Re-serialize to include updated assignee
        self._attach_last_message_authors([instance])
        response_serializer = self.get_serializer(instance)
        return Response(response_serializer.data)

    def _save_ticket_fields(
        self,
        serializer: serializers.BaseSerializer,
        instance: Ticket,
        before: _TicketFields,
        *,
        explicit_status: bool,
    ) -> None:
        """Persist the submitted fields, then apply the status a snooze change implies.

        A status in the same request wins over the implied one, so a caller can snooze a
        ticket and keep it pending.
        """
        with transaction.atomic():
            # Lock the live row, so a delete waits for this write, or this write sees the delete.
            live = (
                Ticket.objects.select_for_update()
                .filter(team_id=self.team_id, id=instance.id)
                .values_list("id", flat=True)
                .first()
            )
            if live is None:
                raise Http404("Ticket not found")
            self.perform_update(serializer)

            implied_status = _status_implied_by_snooze(before.snoozed_until, instance.snoozed_until)
            if implied_status is not None and not explicit_status:
                instance.status = implied_status
                instance.save(update_fields=["status"])

    def _emit_update_side_effects(self, request, instance: Ticket, diff: _TicketUpdateDiff) -> None:
        if diff.crosses_resolved:
            invalidate_unread_count_cache(self.team_id)

        self._capture_update_events(request, instance, diff)
        self._log_update_activity(request, instance, diff)

        if diff.has_changes:
            self._report_ticket_updated(request, instance)

    def _capture_update_events(self, request, instance: Ticket, diff: _TicketUpdateDiff) -> None:
        """Emit the analytics events that workflow triggers listen for."""
        try:
            if diff.status_changed:
                capture_ticket_status_changed(
                    instance, diff.before.status, diff.after.status, actor=request.user, actor_type="user"
                )

            if diff.priority_changed:
                capture_ticket_priority_changed(
                    instance, diff.before.priority, diff.after.priority, actor=request.user, actor_type="user"
                )
        except Exception as e:
            capture_exception(e, {"ticket_id": str(instance.id)})

    def _log_update_activity(self, request, instance: Ticket, diff: _TicketUpdateDiff) -> None:
        changes = diff.activity_changes()
        if not changes:
            return

        try:
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=request.user,
                was_impersonated=is_impersonated(request),
                item_id=str(instance.id),
                scope="Ticket",
                activity="updated",
                detail=Detail(
                    name=f"Ticket #{instance.ticket_number}",
                    changes=changes,
                ),
            )
        except Exception as e:
            capture_exception(e, {"ticket_id": str(instance.id)})

    def _report_ticket_updated(self, request, instance: Ticket) -> None:
        try:
            report_user_action(
                request.user,
                "support ticket updated",
                _ticket_action_properties(instance),
                team=self.team,
                request=request,
            )
        except Exception as e:
            capture_exception(e, {"ticket_id": str(instance.id)})

    def _emit_status_change_side_effects(self, request, ticket: Ticket, old_status: str, new_status: str) -> None:
        """Emit analytics + activity log for a single ticket status change.

        Used by ``bulk_update_status()``. Single-ticket updates log every changed
        field in one entry, so they build their own activity log entry instead.
        """
        try:
            capture_ticket_status_changed(ticket, old_status, new_status, actor=request.user, actor_type="user")
        except Exception as e:
            capture_exception(e, {"ticket_id": str(ticket.id)})

        try:
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=request.user,
                was_impersonated=is_impersonated(request),
                item_id=str(ticket.id),
                scope="Ticket",
                activity="updated",
                detail=Detail(
                    name=f"Ticket #{ticket.ticket_number}",
                    changes=[
                        Change(
                            type="Ticket",
                            field="status",
                            before=old_status,
                            after=new_status,
                            action="changed",
                        )
                    ],
                ),
            )
        except Exception as e:
            capture_exception(e, {"ticket_id": str(ticket.id)})

    @extend_schema(
        request=BulkUpdateStatusRequestSerializer,
        responses={200: OpenApiResponse(response=BulkUpdateStatusResponseSerializer)},
    )
    @action(detail=False, methods=["POST"])
    def bulk_update_status(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Update the status of multiple tickets in a single request.

        Only tickets belonging to the current team are affected; other-team UUIDs
        are silently ignored. Tickets the caller lacks editor-level access to (denied
        or view-only via object-level access control) are silently skipped too, the
        same way single-ticket updates enforce object-level access via get_object().
        Tickets already in the requested status are skipped.
        """
        serializer = BulkUpdateStatusRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ticket_ids: list[uuid.UUID] = serializer.validated_data["ids"]
        new_status: str = serializer.validated_data["status"]

        changed: list[tuple[Ticket, str]] = []
        with transaction.atomic():
            tickets = list(self.get_queryset().filter(id__in=ticket_ids).select_for_update(of=("self",)))
            subject = request_subject(request)
            with authorization.authorization_session(fresh=True):
                can_access_project, *can_edit = authorization.check(
                    [
                        CheckRequest(resource=Resource.project(self.team_id), action=Action.VIEW, subject=subject),
                        *(
                            CheckRequest(
                                resource=resource_for_object(ticket, team=self.team),
                                action=Action.EDIT,
                                subject=subject,
                            )
                            for ticket in tickets
                        ),
                    ]
                )
            tickets = [
                ticket for ticket, allowed in zip(tickets, can_edit, strict=True) if can_access_project and allowed
            ]
            for ticket in tickets:
                old_status = ticket.status
                if old_status == new_status:
                    continue
                ticket.status = new_status
                ticket.save(update_fields=["status", "updated_at"])
                changed.append((ticket, old_status))

        def _emit_bulk_side_effects() -> None:
            if any(old == "resolved" or new_status == "resolved" for _, old in changed):
                invalidate_unread_count_cache(self.team_id)

            for ticket, old_status in changed:
                self._emit_status_change_side_effects(request, ticket, old_status, new_status)

            if changed:
                try:
                    report_user_action(
                        request.user,
                        "support tickets bulk status updated",
                        {"count": len(changed), "ticket_status": new_status},
                        team=self.team,
                        request=request,
                    )
                except Exception as e:
                    capture_exception(e, {"team_id": self.team_id})

        transaction.on_commit(_emit_bulk_side_effects)

        return Response({"updated": len(changed), "ids": [str(t.id) for t, _ in changed]})

    @extend_schema(
        summary="Count AI handoffs",
        parameters=[
            ASSIGNEE_FILTER_PARAM,
            CHANNEL_SOURCE_FILTER_PARAM,
            PRIORITY_FILTER_PARAM,
            SEARCH_FILTER_PARAM,
        ],
        responses={200: TicketAiHandoffCountsResponseSerializer},
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def ai_handoff_counts(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """
        Count the tickets the AI agent has handed to a teammate, by what each one needs.

        Counts only tickets the caller can see. The filter params narrow every count, so the
        counts match a list request that passes the same params. Returns zeros when support is
        turned off.
        """
        if not self.team.conversations_enabled:
            return Response(TicketAiHandoffCountsResponseSerializer(dict.fromkeys(_AI_HANDOFF_COUNT_KEYS, 0)).data)

        filters = {
            key: value
            for key, value in query_params_to_view_filters(request.query_params).items()
            if key in _AI_HANDOFF_COUNT_FILTER_KEYS
        }

        # The tab polls this action, and each call scans the project's open tickets. A short cache
        # per user absorbs repeated calls from several tabs. Service credentials have no user id.
        # Only the unfiltered counts are cached, because the cache key does not carry the filters.
        user = cast("User", request.user) if request.user.is_authenticated else None
        user_id = user.pk if user is not None and not filters else None
        if user_id is not None:
            cached = get_cached_ai_handoff_counts(self.team_id, user_id)
            if cached is not None:
                return Response(TicketAiHandoffCountsResponseSerializer(cached).data)

        # `_filter_queryset_by_access_level` only filters the list action, so this aggregate filters
        # explicitly. Without it the counts include tickets the caller is denied.
        visible = filter_queryset(
            Ticket.objects.filter(team_id=self.team_id),
            resource=Resource(type=ResourceType.TICKET, project_id=self.team_id),
        )
        if filters:
            visible = apply_ticket_filters(visible, filters, team=self.team, user=user)
        counts = filter_ai_handoffs(visible, team=self.team).aggregate(
            total=Count("id"),
            **{reason.value: Count("id", filter=reason_q(reason)) for reason in AiHandoffReason},
        )
        counts["in_progress"] = visible.filter(status__in=HANDOFF_STATUSES, ai_triage__status="in_progress").count()
        if user_id is not None:
            set_cached_ai_handoff_counts(self.team_id, user_id, counts)
        return Response(TicketAiHandoffCountsResponseSerializer(counts).data)

    @extend_schema(
        summary="Count unread tickets",
        responses={200: TicketUnreadCountResponseSerializer},
    )
    @action(detail=False, methods=["get"])
    def unread_count(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """
        Get total unread ticket count for the team.

        Returns the sum of unread_team_count for all non-resolved tickets visible to the
        caller. The team-wide Redis cache (30s TTL, invalidated on changes) is only used for
        callers without object-level ticket restrictions, since it holds one unscoped total
        per team - serving it to a restricted member would leak counts for tickets they can't
        see.
        """
        team_id = self.team_id

        # Check if support is enabled
        if not self.team.conversations_enabled:
            return Response({"count": 0})

        resource = Resource(type=ResourceType.TICKET, project_id=team_id)
        subject = request_subject(request)
        visibility = authorization.list_objects(resource=resource, action=Action.QUERY, subject=subject)
        is_restricted = visibility.restricts

        if not is_restricted:
            cached_count = get_cached_unread_count(team_id)
            if cached_count is not None:
                return Response({"count": cached_count})

        # Query database - only non-resolved tickets with unread messages
        queryset = Ticket.objects.filter(team_id=team_id).exclude(status="resolved").filter(unread_team_count__gt=0)
        if is_restricted:
            queryset = filter_queryset(queryset, resource=resource, subject=subject)

        count = queryset.aggregate(total=Sum("unread_team_count"))["total"] or 0

        if not is_restricted:
            set_cached_unread_count(team_id, count)

        return Response({"count": count})

    @extend_schema(
        summary="List ticket tags",
        parameters=[
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Only return tags whose name contains this text (case-insensitive).",
            ),
        ],
        responses={200: TicketTagSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], throttle_classes=[TicketTagsBurstThrottle, TicketTagsSustainedThrottle])
    def tags(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """List the names of the tags on the team's tickets, in alphabetical order.

        A tag counts when at least one ticket the caller can see carries it. Tags used only on
        other resources, such as insights or dashboards, are left out.
        """
        tickets = Ticket.objects.filter(team_id=self.team_id)
        # The ticket list's access filter, so a tag only on tickets the caller can't open stays
        # hidden. As in the list, service credentials are gated by their scopes alone.
        if not is_service_auth(request):
            tickets = filter_visible_project_objects(tickets, team_id=self.team_id, include_all_if_admin=False)

        # Tags belong to the project's root team, which every environment's tickets share,
        # so the EXISTS keeps the tags this team's own tickets carry.
        names = (
            Tag.objects.filter(team_id=self.team_id)
            .filter(Exists(tickets.filter(tagged_items__tag=OuterRef("pk"))))
            .order_by("name")
            .values_list("name", flat=True)
        )
        search = request.query_params.get("search")
        if search:
            names = names.filter(name__icontains=search)

        page = self.paginate_queryset(names)
        return self.get_paginated_response([{"name": name} for name in page])

    @extend_schema(
        parameters=[TICKET_ID_PARAM],
        responses={200: TicketMessageSerializer(many=True)},
    )
    @action(detail=True, methods=["get"], pagination_class=TicketMessagePagination)
    def messages(self, request, *args, **kwargs):
        """Return the message thread for a ticket, ordered chronologically (paginated)."""
        ticket = self.get_object()

        comments = (
            Comment.objects.filter(
                team_id=self.team_id,
                scope="conversations_ticket",
                item_id=str(ticket.id),
                deleted=False,
            )
            .select_related("created_by")
            # id breaks ties so separate page queries agree on the order of
            # messages that share a created_at.
            .order_by("created_at", "id")
        )

        page = self.paginate_queryset(comments)
        comments_to_serialize = page if page is not None else list(comments)

        message_list = [self._serialize_message(comment, ticket) for comment in comments_to_serialize]
        data = TicketMessageSerializer(message_list, many=True).data

        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)

    @extend_schema(
        parameters=[TICKET_ID_PARAM, TICKET_MESSAGE_ID_PARAM],
        responses={
            200: TicketFullEmailSerializer,
            404: OpenApiResponse(response=TicketErrorSerializer),
        },
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"messages/(?P<message_id>[^/.]+)/full_email",
        pagination_class=None,
    )
    def full_email(self, request: Request, message_id: str | None = None, *args: Any, **kwargs: Any) -> Response:
        """Return the full inbound email body in Markdown."""
        ticket = self.get_object()
        try:
            message_uuid = uuid.UUID(message_id or "")
        except ValueError:
            return Response(
                {"detail": "Full email not found.", "error_type": "full_email_not_found"},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        full_body_plain = (
            EmailMessageMapping.objects.filter(
                team_id=self.team_id,
                ticket=ticket,
                comment_id=message_uuid,
                comment__team_id=self.team_id,
                comment__scope="conversations_ticket",
                comment__item_id=str(ticket.id),
                comment__deleted=False,
            )
            .values_list("full_body_plain", flat=True)
            .first()
        )
        if full_body_plain is None:
            return Response(
                {"detail": "Full email not found.", "error_type": "full_email_not_found"},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        return Response(TicketFullEmailSerializer({"content": full_body_plain}).data)

    def _serialize_message(self, comment: Comment, ticket: Ticket) -> dict:
        item_context = comment.item_context or {}
        author_type = item_context.get("author_type", "customer")

        # Per-message author identity (Slack/Teams/Zendesk store each comment's own
        # author) takes precedence over the ticket-level requester, so a thread reply
        # from a second participant doesn't show as the ticket owner.
        context_author_name = (
            item_context.get("author_name")
            or item_context.get("author_email")
            or item_context.get("slack_author_name")
            or item_context.get("teams_author_name")
            or item_context.get("teams_author_email")
            or item_context.get("github_login")
            or item_context.get("email_from_name")
        )

        if comment.created_by:
            author_name = (
                f"{comment.created_by.first_name} {comment.created_by.last_name}".strip() or comment.created_by.email
            )
        elif author_type == "AI":
            author_name = "PostHog Assistant"
        elif context_author_name:
            author_name = context_author_name
        elif author_type == "customer":
            traits = ticket.anonymous_traits or {}
            author_name = traits.get("name") or traits.get("email") or "Customer"
        else:
            author_name = "Support"

        return {
            "id": comment.id,
            "message_type": ticket_message_type(item_context, comment.created_by_id),
            "content": comment.content,
            "rich_content": comment.rich_content,
            "author_type": author_type,
            "author_name": author_name,
            "author_email": comment.created_by.email if comment.created_by else None,
            "is_private": item_context.get("is_private") is True,
            "has_full_email_content": item_context.get("has_full_email_content") is True,
            "version": comment.version,
            "created_at": comment.created_at,
        }

    def _get_editable_private_note(
        self, ticket: Ticket, message_id: str, *, action: str
    ) -> tuple[Comment | None, Response | None]:
        """Look up a private note the caller may edit/delete, or return an error response.

        `action` is the present-tense verb ("edit" / "delete") used in author-facing errors.
        """
        action_participle = {"edit": "edited", "delete": "deleted"}[action]

        try:
            uuid.UUID(str(message_id))
        except (ValueError, TypeError, AttributeError):
            return None, Response(
                {"detail": "Note not found.", "error_type": "note_not_found"},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        try:
            comment = Comment.objects.get(
                id=message_id,
                team_id=self.team_id,
                scope="conversations_ticket",
                item_id=str(ticket.id),
                deleted=False,
            )
        except Comment.DoesNotExist:
            return None, Response(
                {"detail": "Note not found.", "error_type": "note_not_found"},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        item_context = comment.item_context or {}
        if item_context.get("is_private") is not True:
            return None, Response(
                {"detail": f"Only private notes can be {action_participle}.", "error_type": "not_private_note"},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )

        if comment.created_by_id != self.request.user.id:
            return None, Response(
                {
                    "detail": f"You can only {action} your own private notes.",
                    "error_type": "not_note_author",
                },
                status=drf_status.HTTP_403_FORBIDDEN,
            )

        return comment, None

    @extend_schema(
        parameters=[TICKET_ID_PARAM],
        request=TicketReplyRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TicketMessageSerializer,
                description=(
                    "An identical message was already posted by a recent request. The original "
                    "message is returned and nothing new is written."
                ),
            ),
            201: OpenApiResponse(response=TicketMessageSerializer),
            400: OpenApiResponse(response=TicketErrorSerializer),
            409: OpenApiResponse(
                response=TicketErrorSerializer,
                description="An identical message is still being created by another request.",
            ),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        pagination_class=None,
        throttle_classes=[ComposeTicketBurstThrottle, ComposeTicketSustainedThrottle],
    )
    def reply(self, request, *args, **kwargs):
        """Post a reply or internal note to a ticket.

        With is_private=false, the reply is delivered to the customer via the
        ticket's channel (email, Slack, Teams, GitHub). With is_private=true,
        the message is stored as an internal note only visible to team members.

        Retrying an identical message from the same author within a short window returns the
        original message with a 200 rather than posting it twice, and a 409 while a concurrent
        request is still creating it.
        """
        ticket = self.get_object()

        if not self.team.conversations_enabled:
            return Response(
                {"detail": "Support is not enabled."},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )

        serializer = TicketReplyRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return self._create_message(
            ticket,
            message=data["message"],
            rich_content=data.get("rich_content"),
            is_private=data["is_private"],
        )

    def _validate_rich_content_images(self, rich_content: object) -> None:
        # The in-app editor can paste external images, as it always could. The check covers API and MCP callers.
        if isinstance(self.request.successful_authenticator, SessionAuthentication):
            return
        # API callers such as hogdesk may still send external images, so the check waits for the rollout.
        if not conversations_reply_images_enabled(self.request.user, self.team):
            return
        disallowed = find_disallowed_image_sources(self.team_id, rich_content)
        if disallowed:
            raise ValidationError(
                {
                    "rich_content": [
                        "Each image must be uploaded to this project first. Upload it and use the url the upload "
                        f"returns. Not accepted: {', '.join(disallowed[:5])}"
                    ]
                }
            )

    def _create_message(self, ticket: Ticket, *, message: str, rich_content: object, is_private: bool) -> Response:
        request = self.request
        self._validate_rich_content_images(rich_content)
        if is_scout_sandbox_request(request) and not is_private:
            raise PermissionDenied("Scouts can only add private notes. Set is_private to true.")

        item_context = {"author_type": "support", "is_private": is_private}

        def create_comment() -> Comment:
            # ATOMIC_REQUESTS is off, so wrap the comment insert with the email-outbox write.
            with transaction.atomic():
                return Comment.objects.create(
                    team=self.team,
                    created_by=cast("User", request.user),
                    scope="conversations_ticket",
                    item_id=str(ticket.id),
                    content=message,
                    rich_content=rich_content,
                    item_context=item_context,
                )

        fingerprint = reply_dedupe.ReplyFingerprint.build(
            team_id=self.team_id,
            created_by_id=request.user.id,
            scope="conversations_ticket",
            item_id=str(ticket.id),
            content=message,
            rich_content=rich_content,
            item_context=item_context,
        )
        if fingerprint is None:
            return self._reply_response(create_comment(), ticket, created=True)

        guarded = reply_dedupe.create_deduplicated(fingerprint, create_comment)
        if guarded.outcome is reply_dedupe.CreateOutcome.CONFLICT:
            return Response(
                {
                    "detail": reply_dedupe.REPLY_IN_PROGRESS_DETAIL,
                    "error_type": reply_dedupe.REPLY_IN_PROGRESS_ERROR_TYPE,
                },
                status=drf_status.HTTP_409_CONFLICT,
            )
        return self._reply_response(
            cast(Comment, guarded.comment), ticket, created=guarded.outcome is reply_dedupe.CreateOutcome.CREATED
        )

    def _reply_response(self, comment: Comment, ticket: Ticket, *, created: bool) -> Response:
        return Response(
            TicketMessageSerializer(self._serialize_message(comment, ticket)).data,
            status=drf_status.HTTP_201_CREATED if created else drf_status.HTTP_200_OK,
        )

    @extend_schema(
        parameters=[TICKET_ID_PARAM],
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": "File to attach. Must be under 20 MiB.",
                    },
                },
                "required": ["file"],
            }
        },
        responses={
            201: OpenApiResponse(response=TicketAttachmentSerializer),
            400: OpenApiResponse(response=TicketErrorSerializer),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        pagination_class=None,
        parser_classes=[MultiPartParser],
        throttle_classes=[ComposeTicketBurstThrottle, ComposeTicketSustainedThrottle],
    )
    def attachments(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Upload a file to put in a reply to this ticket.

        Images are validated and shown inline. Other files are stored as they are and
        served as a download. A document on a widget ticket is private: its URL needs a signed-in
        team member, and the widget gives the customer a short-lived link.
        """
        ticket = self.get_object()

        if not self.team.conversations_enabled:
            raise ValidationError(code="support_disabled", detail="Support is not enabled.")
        if not settings.OBJECT_STORAGE_ENABLED:
            raise ValidationError(
                code="object_storage_required", detail="Object storage must be available to attach files."
            )

        serializer = TicketAttachmentUploadRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        file = serializer.validated_data["file"]

        content = file.read()
        # Validate before saving, so a disguised image gets a clear 400 rather than a storage error.
        content_type = resolve_attachment_content_type(content, file.content_type or "application/octet-stream")
        if content_type is None:
            raise ValidationError(code="invalid_image", detail="The file is not a valid image.")

        # A widget customer has no login, so a public link would be the only protection of the document.
        is_private = ticket.channel_source == Channel.WIDGET and not is_inline_safe_content_type(content_type)
        uploaded_media = save_uploaded_media(
            self.team,
            sanitize_attachment_filename(file.name),
            content_type,
            content,
            validate_images=False,
            purpose=MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT
            if is_private
            else CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE,
            # A ticket serves a private document only from a message that its uploader wrote.
            created_by_id=request.user.id if is_private else None,
        )
        if uploaded_media is None:
            raise APIException("Could not store the file.")

        return Response(
            TicketAttachmentSerializer(
                {
                    "id": uploaded_media.id,
                    "url": team_attachment_url(self.team_id, str(ticket.id), str(uploaded_media.id))
                    if is_private
                    else uploaded_media.get_absolute_url(),
                    "name": uploaded_media.file_name,
                    "content_type": uploaded_media.content_type,
                }
            ).data,
            status=drf_status.HTTP_201_CREATED,
        )

    @extend_schema(
        parameters=[
            TICKET_ID_PARAM,
            OpenApiParameter(
                name="media_id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="ID of a private document that a message on this ticket links to.",
            ),
        ],
        request=None,
        responses={
            302: OpenApiResponse(description="Redirect to a download URL that expires after a short time."),
            404: OpenApiResponse(response=TicketErrorSerializer),
        },
    )
    @action(
        detail=True,
        methods=["get"],
        pagination_class=None,
        url_path=r"attachments/(?P<media_id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    )
    def attachment_download(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseRedirect:
        """Download a private document from this ticket.

        A document is served only while a message on this ticket links it, and only when the
        author of that message uploaded it.
        """
        ticket = self.get_object()
        media = get_ticket_team_attachment(self.team_id, str(ticket.id), kwargs["media_id"])
        url = download_url(media, seconds=TEAM_DOWNLOAD_URL_SECONDS) if media else None
        if url is None:
            raise NotFound("Attachment not found.")
        response = HttpResponseRedirect(url)
        response["Cache-Control"] = "no-store"
        return response

    @extend_schema(
        parameters=[TICKET_ID_PARAM],
        request=TicketNoteCreateRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TicketMessageSerializer,
                description=(
                    "An identical note was already posted by a recent request. The original "
                    "note is returned and nothing new is written."
                ),
            ),
            201: OpenApiResponse(response=TicketMessageSerializer),
            400: OpenApiResponse(response=TicketErrorSerializer),
            409: OpenApiResponse(
                response=TicketErrorSerializer,
                description="An identical note is still being created by another request.",
            ),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="notes",
        pagination_class=None,
        throttle_classes=[TicketNoteBurstThrottle, TicketNoteSustainedThrottle],
    )
    def create_note(self, request, *args, **kwargs):
        """Add a private note to a ticket.

        The note is visible to your team only. The request has no privacy field, so this
        endpoint never sends anything to the customer.
        """
        ticket = self.get_object()

        if not self.team.conversations_enabled:
            return Response(
                {"detail": "Support is not enabled."},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )

        serializer = TicketNoteCreateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return self._create_message(
            ticket,
            message=data["message"],
            rich_content=data.get("rich_content"),
            is_private=True,
        )

    @extend_schema(
        parameters=[TICKET_ID_PARAM, NOTE_MESSAGE_ID_PARAM],
        request=TicketNoteUpdateRequestSerializer,
        responses={
            200: OpenApiResponse(response=TicketMessageSerializer),
            400: OpenApiResponse(response=TicketErrorSerializer),
            403: OpenApiResponse(response=TicketErrorSerializer),
            404: OpenApiResponse(response=TicketErrorSerializer),
        },
    )
    @action(
        detail=True,
        methods=["patch"],
        url_path=r"notes/(?P<message_id>[^/.]+)",
        pagination_class=None,
    )
    def note(self, request, message_id: str | None = None, *args, **kwargs):
        """Update a private note on a ticket.

        Only the note's author can edit it. Customer-facing replies cannot be
        edited (outbound delivery only runs on create).
        """
        ticket = self.get_object()
        comment, error = self._get_editable_private_note(ticket, message_id or "", action="edit")
        if error is not None:
            return error
        assert comment is not None

        serializer = TicketNoteUpdateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        self._validate_rich_content_images(data.get("rich_content"))

        with transaction.atomic():
            locked = Comment.objects.select_for_update().get(pk=comment.pk)
            if locked.deleted:
                return Response(
                    {"detail": "Note not found.", "error_type": "note_not_found"},
                    status=drf_status.HTTP_404_NOT_FOUND,
                )
            if locked.created_by_id != request.user.id:
                return Response(
                    {
                        "detail": "You can only edit your own private notes.",
                        "error_type": "not_note_author",
                    },
                    status=drf_status.HTTP_403_FORBIDDEN,
                )
            locked.content = data["message"]
            # Always write rich_content: omitting it clears stale TipTap JSON so markdown-only
            # MCP/API edits don't keep rendering the previous note body.
            locked.rich_content = data.get("rich_content")
            locked.version = locked.version + 1
            locked.save(update_fields=["content", "rich_content", "version"])

        return Response(TicketMessageSerializer(self._serialize_message(locked, ticket)).data)

    @extend_schema(
        parameters=[TICKET_ID_PARAM, NOTE_MESSAGE_ID_PARAM],
        responses={
            204: OpenApiResponse(description="Note soft-deleted."),
            400: OpenApiResponse(response=TicketErrorSerializer),
            403: OpenApiResponse(response=TicketErrorSerializer),
            404: OpenApiResponse(response=TicketErrorSerializer),
        },
    )
    @note.mapping.delete
    def delete_note(self, request, message_id: str | None = None, *args, **kwargs):
        """Soft-delete a private note on a ticket.

        Only the note's author can delete it. Customer-facing replies cannot be
        deleted via this endpoint.
        """
        ticket = self.get_object()
        comment, error = self._get_editable_private_note(ticket, message_id or "", action="delete")
        if error is not None:
            return error
        assert comment is not None

        with transaction.atomic():
            locked = Comment.objects.select_for_update().get(pk=comment.pk)
            if locked.deleted:
                return Response(
                    {"detail": "Note not found.", "error_type": "note_not_found"},
                    status=drf_status.HTTP_404_NOT_FOUND,
                )
            if locked.created_by_id != request.user.id:
                return Response(
                    {
                        "detail": "You can only delete your own private notes.",
                        "error_type": "not_note_author",
                    },
                    status=drf_status.HTTP_403_FORBIDDEN,
                )
            locked.deleted = True
            locked.save(update_fields=["deleted"])

        return Response(status=drf_status.HTTP_204_NO_CONTENT)

    @extend_schema(
        parameters=[TICKET_ID_PARAM],
        request=AiFeedbackRequestSerializer,
        responses={202: None},
    )
    @action(detail=True, methods=["post"])
    def ai_feedback(self, request, *args, **kwargs):
        """Record reviewer feedback on an AI reply, captured to the internal analytics project."""
        ticket = self.get_object()
        serializer = AiFeedbackRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            message_id = uuid.UUID(data["message_id"])
        except ValueError:
            message_id = None
        if (
            message_id
            and Comment.objects.filter(
                id=message_id,
                team_id=self.team_id,
                scope="conversations_ticket",
                item_id=str(ticket.id),
                item_context__automated_update_key__isnull=False,
            ).exists()
        ):
            raise ValidationError({"message_id": "Automated updates cannot receive AI feedback."})

        ai_triage = ticket.ai_triage or {}
        trace_id = ai_triage.get("ai_trace_id")
        distinct_id = f"reviewer:{request.user.distinct_id}"

        feedback_text = data.get("feedback_text", "").strip()
        reasons = sorted(set(data.get("reasons") or []))
        event_groups = groups(team=self.team)

        if (feedback_text or reasons) and data["rating"] == "bad":
            feedback_properties: dict[str, Any] = {
                "$ai_feedback_text": feedback_text,
                "feedback_reasons": reasons,
                "ai_product": "conversations",
                "ticket_id": str(ticket.id),
                "message_id": data["message_id"],
                "ai_triage_result": ai_triage.get("result"),
                "confidence": ai_triage.get("confidence"),
            }
            if trace_id:
                feedback_properties["$ai_trace_id"] = trace_id
            posthoganalytics.capture_ai(
                distinct_id=distinct_id, event="$ai_feedback", properties=feedback_properties, groups=event_groups
            )
        else:
            properties: dict[str, Any] = {
                "$ai_metric_name": "reviewer_quality",
                "$ai_metric_value": 1 if data["rating"] == "good" else 0,
                "ai_product": "conversations",
                "ticket_id": str(ticket.id),
                "message_id": data["message_id"],
                "ai_triage_result": ai_triage.get("result"),
                "confidence": ai_triage.get("confidence"),
            }
            if trace_id:
                properties["$ai_trace_id"] = trace_id
            posthoganalytics.capture_ai(
                distinct_id=distinct_id, event="$ai_metric", properties=properties, groups=event_groups
            )

        return Response(status=drf_status.HTTP_202_ACCEPTED)

    @extend_schema(
        parameters=[TICKET_ID_PARAM],
        request=AiHumanOutcomeRequestSerializer,
        responses={
            202: AiHumanOutcomeRequestSerializer,
            409: OpenApiResponse(response=TicketErrorSerializer),
        },
    )
    @action(detail=True, methods=["post"])
    def ai_human_outcome(self, request, *args, **kwargs):
        """Record that a human used or edited the latest AI draft."""
        ticket = self.get_object()
        serializer = AiHumanOutcomeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        outcome = serializer.validated_data["outcome"]
        recorded = record_human_outcome(
            team_id=self.team_id,
            ticket_id=str(ticket.id),
            draft_message_id=serializer.validated_data["message_id"],
            outcome=outcome,
        )
        if not recorded:
            return Response(
                {
                    "detail": "The AI draft is no longer current or its outcome is already recorded.",
                    "error_type": "ai_draft_outcome_conflict",
                },
                status=drf_status.HTTP_409_CONFLICT,
            )
        return Response(serializer.data, status=drf_status.HTTP_202_ACCEPTED)

    @extend_schema(
        parameters=[TICKET_ID_PARAM],
        request=None,
        responses={
            202: AiRerunResponseSerializer,
            400: OpenApiResponse(response=TicketErrorSerializer),
            409: OpenApiResponse(response=TicketErrorSerializer),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        # Each accepted request starts LLM and sandbox work, and one person can reach many tickets.
        throttle_classes=[TicketAiRerunBurstThrottle, TicketAiRerunSustainedThrottle],
    )
    def ai_rerun(self, request, *args, **kwargs):
        """Start a new Support AI run on this ticket. Its output is a private note and is never sent to the customer."""
        ticket = self.get_object()
        properties = {**_ticket_action_properties(ticket), "ticket_id": str(ticket.id)}
        try:
            workflow_id = start_manual_rerun(ticket, self.team)
        except ManualRerunRefused as refusal:
            report_user_action(
                request.user,
                "support ai rerun refused",
                {**properties, "reason": refusal.error_type},
                team=self.team,
                request=request,
            )
            return Response(
                TicketErrorSerializer({"detail": refusal.detail, "error_type": refusal.error_type}).data,
                status=drf_status.HTTP_409_CONFLICT if refusal.conflict else drf_status.HTTP_400_BAD_REQUEST,
            )
        report_user_action(request.user, "support ai rerun requested", properties, team=self.team, request=request)
        return Response(
            AiRerunResponseSerializer({"workflow_id": workflow_id}).data, status=drf_status.HTTP_202_ACCEPTED
        )

    @extend_schema(
        request=ComposeTicketSerializer,
        responses={
            201: OpenApiResponse(response=ComposeTicketResponseSerializer, description="Ticket created."),
            200: OpenApiResponse(
                response=ComposeTicketResponseSerializer,
                description="An identical compose was already handled; the existing ticket is returned.",
            ),
            400: OpenApiResponse(response=TicketErrorSerializer),
            409: OpenApiResponse(
                response=TicketErrorSerializer,
                description="An identical compose is still being created by another request.",
            ),
        },
    )
    @action(
        detail=False,
        methods=["POST"],
        pagination_class=None,
        throttle_classes=[ComposeTicketBurstThrottle, ComposeTicketSustainedThrottle],
    )
    def compose(self, request, *args, **kwargs):
        """Create a new outbound ticket and send the first message to the customer.

        Idempotent within a short window: an identical compose retried while the first is still
        in flight returns 409, and one retried after it committed returns the same ticket with a
        200. Only a genuinely new request creates a ticket and emails the customer.
        """
        serializer = ComposeTicketSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        self._validate_rich_content_images(data.get("rich_content"))
        team = self.team
        self._require_editor_access_to_all_tickets(request)

        if not team.conversations_enabled:
            return Response(
                {"detail": "Support is not enabled."},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )

        settings = team.conversations_settings or {}

        if not settings.get("email_enabled"):
            return Response(
                {"detail": "Email channel is not enabled."},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )

        email_configs = EmailChannel.objects.filter(team=team, kind=EmailChannelKind.SUPPORT, domain_verified=True)
        if data.get("email_config_id"):
            email_config = email_configs.filter(id=data["email_config_id"]).first()
        else:
            email_config = email_configs.filter(is_default=True).first()
        if not email_config:
            return Response(
                {
                    "detail": "Email configuration not found or domain not verified."
                    if data.get("email_config_id")
                    else "No default support email channel with a verified domain. Pass email_config_id."
                },
                status=drf_status.HTTP_400_BAD_REQUEST,
            )

        recipient_email = data["recipient_email"]
        distinct_id = data.get("recipient_distinct_id", "") or recipient_email

        person: Person | None = None
        if distinct_id != recipient_email:
            # Only person.properties is read for this lookup, so skip the distinct-id fetch.
            with personhog_caller_tag("conversations/ticket-recipient-lookup"):
                person = get_person_by_distinct_id(team.id, distinct_id, distinct_id_limit=0)

        if person is None:
            person = _get_persons_by_email(team, [recipient_email]).get(recipient_email.lower())
            if person is not None and person.distinct_ids:
                distinct_id = person.distinct_ids[0]

        if data.get("recipient_distinct_id") and person is not None:
            person_email = (person.properties or {}).get("email", "")
            if person_email and person_email.lower() != recipient_email.lower():
                return Response(
                    {"detail": "Recipient email does not match the person's email on file."},
                    status=drf_status.HTTP_400_BAD_REQUEST,
                )

        def create_ticket() -> Ticket:
            with transaction.atomic():
                ticket = Ticket.objects.create_with_number(
                    team=team,
                    channel_source=Channel.EMAIL,
                    distinct_id=distinct_id,
                    status=Status.OPEN,
                    widget_session_id=str(uuid.uuid4()),
                    email_config=email_config,
                    email_from=recipient_email,
                    email_subject=data.get("email_subject", ""),
                    # Ticket search, the person display and restore-by-email all read the
                    # customer's address from traits, so outbound tickets must carry it too.
                    anonymous_traits={"email": recipient_email},
                    # The recipient hasn't proven control of this address — a team member just typed it —
                    # so leave identity unknown. It's promoted to verified if/when they reply and authenticate.
                    identity_verified=None,
                )

                Comment.objects.create(
                    team=team,
                    created_by=request.user,
                    scope="conversations_ticket",
                    item_id=str(ticket.id),
                    content=data["message"],
                    rich_content=data.get("rich_content"),
                    item_context={"author_type": "human", "is_private": False},
                )

                if data.get("tags"):
                    set_tags_on_object(data["tags"], ticket)
            return ticket

        # message, recipient_email, and email_config are all validated above, so build never
        # returns None here.
        fingerprint = reply_dedupe.ComposeFingerprint.build(
            team_id=team.id,
            email_config_id=str(email_config.id),
            recipient_email=recipient_email,
            email_subject=data.get("email_subject", ""),
            message=data["message"],
            rich_content=data.get("rich_content"),
            distinct_id=distinct_id,
            creator_id=request.user.id if request.user and request.user.is_authenticated else None,
        )
        assert fingerprint is not None
        guarded = reply_dedupe.create_ticket_deduplicated(fingerprint, create_ticket)
        if guarded.outcome is reply_dedupe.CreateOutcome.CONFLICT:
            return Response(
                {
                    "detail": reply_dedupe.COMPOSE_IN_PROGRESS_DETAIL,
                    "error_type": reply_dedupe.COMPOSE_IN_PROGRESS_ERROR_TYPE,
                },
                status=drf_status.HTTP_409_CONFLICT,
            )
        ticket = cast(Ticket, guarded.ticket)
        created = guarded.outcome is reply_dedupe.CreateOutcome.CREATED

        # A replay already reported this action and already emailed the customer, so only a genuine
        # create repeats either.
        if created:
            try:
                report_user_action(
                    request.user,
                    "support ticket composed",
                    {"channel_source": Channel.EMAIL},
                    team=team,
                    request=request,
                )
            except Exception as e:
                capture_exception(e, {"ticket_id": str(ticket.id)})

        return Response(
            ComposeTicketResponseSerializer(ticket).data,
            status=drf_status.HTTP_201_CREATED if created else drf_status.HTTP_200_OK,
        )

    @extend_schema(
        request=SetupTestTicketSerializer,
        responses={
            201: OpenApiResponse(response=ComposeTicketResponseSerializer, description="Test ticket created."),
            400: OpenApiResponse(response=TicketErrorSerializer),
        },
    )
    @action(
        detail=False,
        methods=["POST"],
        pagination_class=None,
        throttle_classes=[ComposeTicketBurstThrottle, ComposeTicketSustainedThrottle],
    )
    def send_test(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Create a test ticket from the requesting team member, so a new team can see a ticket before a customer writes in.

        The ticket arrives on the widget channel with the tag "test". A reply to it is stored and is not delivered anywhere.
        """
        serializer = SetupTestTicketSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        team = self.team

        self._require_editor_access_to_all_tickets(request)

        if not team.conversations_enabled:
            return Response({"detail": "Support is not enabled."}, status=drf_status.HTTP_400_BAD_REQUEST)

        ticket = create_setup_test_ticket(
            team=team, user=cast("User", request.user), message=serializer.validated_data["message"]
        )

        # The first message is stored as a customer message with no author, so this entry is the
        # record of which team member created the ticket.
        try:
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=cast("User", request.user),
                was_impersonated=is_impersonated(request),
                item_id=str(ticket.id),
                scope="Ticket",
                activity="created",
                detail=Detail(name=f"Ticket #{ticket.ticket_number}"),
            )
        except Exception as e:
            capture_exception(e, {"ticket_id": str(ticket.id)})

        try:
            report_user_action(
                request.user,
                "support test ticket created",
                {"ticket_number": ticket.ticket_number},
                team=team,
                request=request,
            )
        except Exception as e:
            capture_exception(e, {"ticket_id": str(ticket.id)})

        return Response(ComposeTicketResponseSerializer(ticket).data, status=drf_status.HTTP_201_CREATED)


def validate_assignee(assignee: object) -> TicketAssignee | None:
    """Validate assignee payload structure."""
    if assignee is None:
        return None
    if not isinstance(assignee, dict):
        raise serializers.ValidationError({"assignee": "must be an object"})
    if "type" not in assignee or "id" not in assignee:
        raise serializers.ValidationError({"assignee": "must have 'type' and 'id'"})
    if assignee["type"] not in ("user", "role"):
        raise serializers.ValidationError({"assignee": "type must be 'user' or 'role'"})

    if assignee["type"] == "user":
        if not isinstance(assignee["id"], int):
            raise serializers.ValidationError({"assignee": "user id must be an integer"})
    elif assignee["type"] == "role":
        try:
            uuid.UUID(str(assignee["id"]))
        except (ValueError, AttributeError):
            raise serializers.ValidationError({"assignee": "role id must be a valid UUID"})

    return cast(TicketAssignee, assignee)


def validate_assignee_membership(assignee: TicketAssignee | None, organization: Organization) -> None:
    """Validate that the assignee belongs to the organization."""
    if assignee is None:
        return

    if assignee["type"] == "user":
        if not OrganizationMembership.objects.filter(organization=organization, user_id=assignee["id"]).exists():
            raise serializers.ValidationError({"assignee": "user is not a member of this organization"})
    elif assignee["type"] == "role":
        if not Role.objects.filter(id=assignee["id"], organization=organization).exists():
            raise serializers.ValidationError({"assignee": "role does not belong to this organization"})


def assign_ticket(
    ticket: Ticket,
    assignee: object,
    organization: Organization,
    user: User | None,
    team_id: int,
    was_impersonated: bool,
    trigger: Trigger | None = None,
) -> None:
    """
    Assign a ticket to a user or role.

    Args:
        ticket: The ticket to assign
        assignee: Dict with 'type' ('user' or 'role') and 'id', or None to unassign
        organization: The organization
        user: The user making the change
        team_id: The team ID
        was_impersonated: Whether the session is impersonated
        trigger: Optional Trigger identifying an automated source (e.g. a workflow) that made the change
    """
    validated_assignee = validate_assignee(assignee)
    validate_assignee_membership(validated_assignee, organization)
    _assign_ticket(ticket, validated_assignee, organization, user, team_id, was_impersonated, trigger)


def _assign_ticket(
    ticket: Ticket,
    assignee: TicketAssignee | None,
    organization: Organization,
    user: User | None,
    team_id: int,
    was_impersonated: bool,
    trigger: Trigger | None = None,
) -> None:
    with transaction.atomic():
        # Lock the ticket to prevent concurrent modifications
        Ticket.objects.select_for_update().get(id=ticket.id, team_id=team_id)
        assignment_before = TicketAssignment.objects.filter(ticket_id=ticket.id).first()
        serialized_assignment_before = TicketAssignmentSerializer(assignment_before).data if assignment_before else None

        if assignee:
            assignment_after, _ = TicketAssignment.objects.update_or_create(
                ticket_id=ticket.id,
                defaults={
                    "user_id": None if assignee["type"] != "user" else assignee["id"],
                    "role_id": None if assignee["type"] != "role" else assignee["id"],
                },
            )
            serialized_assignment_after = TicketAssignmentSerializer(assignment_after).data
        else:
            if assignment_before:
                assignment_before.delete()
            serialized_assignment_after = None

        # Callers pass the assignee whenever it's present in the payload (the ticket UI always
        # sends the full form), so skip logging and the assignment event when nothing changed —
        # otherwise every save writes "assigned to unassigned" and fires assignment-triggered
        # workflows.
        if serialized_assignment_before == serialized_assignment_after:
            return

        log_activity(
            organization_id=organization.id,
            team_id=team_id,
            user=user,
            was_impersonated=was_impersonated,
            item_id=str(ticket.id),
            scope="Ticket",
            activity="assigned",
            detail=Detail(
                name=f"Ticket #{ticket.ticket_number}",
                changes=[
                    Change(
                        type="Ticket",
                        field="assignee",
                        before=serialized_assignment_before,
                        after=serialized_assignment_after,
                        action="changed",
                    )
                ],
                trigger=trigger,
            ),
        )

        # Emit analytics event for workflow triggers
        try:
            if assignee:
                assignee_type = assignee["type"]
                assignee_id = str(assignee["id"])
            else:
                assignee_type = None
                assignee_id = None
            capture_ticket_assigned(ticket, assignee_type, assignee_id, actor=user, actor_type="user")
        except Exception as e:
            capture_exception(e, {"ticket_id": str(ticket.id)})
