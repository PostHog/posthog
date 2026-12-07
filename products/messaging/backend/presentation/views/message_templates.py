import re
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import fields as dataclass_fields
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from django.core.cache import cache
from django.core.exceptions import (
    RequestDataTooBig,
    ValidationError as DjangoValidationError,
)
from django.core.validators import validate_email
from django.db import models, transaction
from django.utils import timezone
from django.utils.datastructures import MultiValueDict

import structlog
import posthoganalytics
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_field,
    extend_schema_serializer,
    extend_schema_view,
)
from rest_framework import exceptions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ErrorDetail, NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle

from posthog.api.cdp_permissions import CDPPropertyAccessPermission
from posthog.api.fields import OmittableBooleanField
from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.mixins import ResponseDeclaration, ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.auth import (
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    ProjectSecretAPIKeyAuthentication,
    ProjectSecretAPIKeyUser,
    SessionAuthentication,
    WorkloadAccessTokenAuthentication,
)
from posthog.event_usage import get_event_source, get_mcp_properties, groups, report_user_action, sanitize_header_value
from posthog.exceptions import InsufficientScope
from posthog.exceptions_capture import capture_exception
from posthog.integrations import IntegrationManager, IntegrationNotFound
from posthog.models import ProjectSecretAPIKey, User
from posthog.models.tag import tagify
from posthog.permissions import (
    get_authenticator_scopes,
    is_authenticated_via_project_secret_api_key,
    legacy_scope_object_used,
    scopes_caller_lacks,
    scopes_missing_after_legacy_fallback,
)
from posthog.rate_limit import (
    RATE_LIMIT_EXCEEDED_COUNTER,
    get_route_from_path,
    is_rate_limit_enabled,
    team_is_allowed_to_bypass_throttle,
)
from posthog.token_bucket import BucketUnavailable, Budget, consume

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.cdp.backend.presentation.hog_functions import build_html_wrap_design, html_wrap_design_needs_refresh
from products.messaging.backend.facade.api import (
    UnlayerNotConfiguredError,
    UnlayerRenderError,
    apply_design_operations,
    render_design_html,
    validate_design,
)
from products.messaging.backend.facade.templates import (
    MessageCategoryNotInTeam,
    MessageTemplateBasicRow,
    MessageTemplateListFilter,
    MessageTemplateMissing,
    MessageTemplateRow,
    create_template,
    drop_stale_email_document,
    edit_template_content,
    get_template,
    list_basic_templates,
    list_templates,
    save_template_draft,
    team_category_id,
    update_template,
)
from products.messaging.backend.facade.transactional_email import (
    SENDER_ADDRESS_MAX_LENGTH,
    SENDER_ADDRESS_PATTERN,
    AttachmentNotUploaded,
    BatchTooLarge,
    CodeEmail,
    DeliveryUnavailable,
    EmailAttachment,
    EmailTracking,
    FieldNotAccepted,
    MessageTooLarge,
    PushBusy,
    QueuedEmail,
    QueuedEmailStatus,
    SendWarningCode,
    TemplateChanged,
    TransactionalEmailError,
    TransactionalEmailStage,
    check_push_batch,
    check_transactional_update,
    lock_transactional_workflow_id,
    make_transactional,
    observe_transactional_email_stage,
    push_digest,
    report_first_code_send,
    require_code_email_access,
    send_code_email,
    send_transactional_email,
    send_transactional_push,
    send_transactional_push_batch,
    sender_address_error,
    sync_transactional_workflow,
    transactional_email_django_overhead,
    transactional_email_stage,
)
from products.messaging.backend.presentation.views.batch_outcome import batch_outcome
from products.messaging.backend.presentation.views.code_send_fields import (
    CODE_SEND_EXTRA_FIELDS,
    MESSAGE_LIMIT,
    UPLOAD_ROUTE,
    AddressListField,
    AttachmentListField,
    CustomHeadersField,
    EmailTagsField,
    EmailTrackingField,
    NullableOmittableBooleanField,
    attachment_size,
    field_not_accepted_refusal,
    refused_attachment,
    template_send_refusal,
    validate_pipeline_address,
    with_code_send_reason,
)
from products.messaging.backend.presentation.views.docs_order import MessagingDocsOrder
from products.messaging.backend.presentation.views.push_batch import (
    PUSH_BATCH_BODY_MAX_BYTES,
    PUSH_BATCH_RESPONSES,
    SendPushBatchSerializer,
    push_batch_recipients,
    push_batch_response,
    push_batch_too_large,
    unconfirmed_push_batch,
)
from products.messaging.backend.presentation.views.push_throttles import TransactionalPushSendThrottle
from products.messaging.backend.presentation.views.refusals import (
    ExplainedRefusal,
    RequestBodyCapMixin,
    email_body_too_large,
)
from products.messaging.backend.presentation.views.serializers import DesignOperationSerializer
from products.notifications.backend.facade.api import publish_resource_edited
from products.workflows.backend.facade.api import (
    WorkflowAccessDenied,
    WorkflowNotFound,
    get_email_sending_tier_limits,
    get_enforced_email_sending_daily_cap,
    max_email_sending_tier,
)
from products.workflows.backend.facade.workflows import get_workflow_ref

if TYPE_CHECKING:
    from rest_framework.views import APIView

    from products.access_control.backend.facade.user_access_control import UserAccessControl

logger = structlog.get_logger(__name__)


# Shallow skeleton of the Unlayer design document — enough structure for API callers
# (and the LLMs behind MCP tools) to author against; the full row/column/content
# shape is documented in the designing-email-templates skill.
@extend_schema_field(
    {
        "type": "object",
        "additionalProperties": True,
        "properties": {
            "counters": {
                "type": "object",
                "description": 'Highest htmlID suffix per element type, e.g. {"u_row": 1, "u_content_text": 2}.',
            },
            "schemaVersion": {"type": "integer", "description": "Design schema version, e.g. 16."},
            "body": {
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "id": {"type": "string", "description": "Any unique string."},
                    "rows": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Rows of {id, cells, columns[{id, contents[{id, type, values}], values}], values}.",
                    },
                    "headers": {"type": "array", "items": {"type": "object"}},
                    "footers": {"type": "array", "items": {"type": "object"}},
                    "values": {
                        "type": "object",
                        "description": "Body-level settings: backgroundColor, contentWidth ('600px'), fontFamily, textColor.",
                    },
                },
                "required": ["rows"],
            },
        },
        "required": ["body", "schemaVersion"],
    }
)
class UnlayerDesignField(serializers.JSONField):
    pass


class EmailTemplateSenderSerializer(serializers.Serializer):
    email = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=SENDER_ADDRESS_MAX_LENGTH,
        help_text="Address to send from instead of the sender's own. Must be on the sender's verified domain. "
        "Supports Liquid templating. Leave out or empty to use the sender's address.",
    )
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Sender name shown in the inbox instead of the sender's own. Supports Liquid templating. "
        "Leave out or empty to use the sender's name.",
    )

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        # Keys match the workflow email step, which a transactional template's sender is copied into.
        fields["integrationId"] = serializers.IntegerField(
            help_text="ID of the project's email sender integration that sends this email. Transactional sends "
            "need a verified sender."
        )
        return fields

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        # A partial update doesn't enforce required nested fields, so the sender is checked here.
        integration_id = data.get("integrationId")
        if integration_id is None:
            raise serializers.ValidationError({"integrationId": "Choose an email sender."})
        try:
            IntegrationManager.email.credentials.get(self.context["team_id"], integration_id)
        except IntegrationNotFound:
            raise serializers.ValidationError(
                {"integrationId": "No email sender with this ID in this project."}
            ) from None
        return data


def _without_legacy_sender(email: Any, *, reading: bool) -> Any:
    # Only a transactional template stores a sender object. A blank template, a template saved before senders
    # existed, and one saved from a destination's email editor hold a string or an empty object instead.
    if not isinstance(email, dict) or "from" not in email:
        return email
    sender = email["from"]
    # A write that names a sender but no integration is rejected later, so only reads drop it.
    is_legacy = not isinstance(sender, dict) or not (sender.get("integrationId") if reading else any(sender.values()))
    return {key: value for key, value in email.items() if key != "from"} if is_legacy else email


class EmailTemplateSerializer(serializers.Serializer):
    subject = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Email subject line. Supports Liquid templating. Required in `content` for email-type templates. "
        "A `draft_content` may leave it blank until it is published.",
    )
    text = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Plain-text fallback body for clients that can't render the email.",
    )
    preheader = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Preview text that most inboxes show after the subject. Supports Liquid templating.",
    )
    html = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Rendered email body — derived from the design at save time. "
        "The visual editor's save path supplies it directly; omit it otherwise.",
    )
    design = UnlayerDesignField(
        required=False,
        help_text="Design JSON for PostHog's visual email editor — the authoring surface and source of "
        "truth. The server renders the sent email from it, and it opens as editable blocks in the editor. "
        "Full schema in the designing-email-templates skill.",
    )

    def to_internal_value(self, data: Any) -> Any:
        return super().to_internal_value(_without_legacy_sender(data, reading=False))

    def to_representation(self, instance: Any) -> Any:
        return super().to_representation(_without_legacy_sender(instance, reading=True))

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        fields["from"] = EmailTemplateSenderSerializer(
            required=False,
            help_text="The sender a transactional template sends from. A template made transactional without "
            "one gets the sender it was made transactional with.",
        )
        fields["replyTo"] = serializers.CharField(
            required=False,
            allow_blank=True,
            help_text="Reply-to address for a transactional template. Separate several addresses with commas. "
            "Supports Liquid templating. Leave empty to use the sender's default reply-to.",
        )
        return fields


PUSH_DATA_MAX_KEYS = 50
TEMPLATE_TYPES = ("email", "push")


class PushTemplateSerializer(serializers.Serializer):
    title = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=1000,
        help_text="Notification title. Supports Liquid templating, such as {{ variables.name }}. Required in "
        "`content` for push-type templates.",
    )
    body = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=4000,
        help_text="Notification body text. Supports Liquid templating. Required in `content` for push-type templates.",
    )
    image = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=2000,
        help_text="URL of an image to show in the notification. Supports Liquid templating.",
    )
    link = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=2000,
        help_text="Where a tap should take the person, such as myapp://orders/123 or a web URL. Sent to the app "
        'as the "link" key in the custom data. Supports Liquid templating.',
    )
    channels = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        max_length=20,
        help_text="IDs of the project's Firebase and APNs integrations to send through. Each person gets the "
        "notification on every device they registered with one of these apps.",
    )

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        # `data` is a Serializer property, so the field is declared here.
        fields["data"] = serializers.DictField(
            child=serializers.CharField(allow_blank=True, max_length=4000),
            required=False,
            help_text="Custom key-value data delivered to the app. Values are strings and support Liquid templating.",
        )
        return fields

    def validate_data(self, value: dict[str, str]) -> dict[str, str]:
        if len(value) > PUSH_DATA_MAX_KEYS:
            raise serializers.ValidationError(f"Use at most {PUSH_DATA_MAX_KEYS} keys.")
        return value

    def validate_channels(self, value: list[int]) -> list[int]:
        value = list(dict.fromkeys(value))
        found = IntegrationManager.kinds("firebase", "apns").get_many(self.context["team_id"], value)
        if missing := [channel for channel in value if channel not in found]:
            raise serializers.ValidationError(f"No Firebase or APNs integration with ID {missing[0]} in this project.")
        return value


class MessageTemplateContentSerializer(serializers.Serializer):
    templating = serializers.ChoiceField(
        choices=["liquid"],
        default="liquid",
        help_text="Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.",
    )
    email = EmailTemplateSerializer(
        required=False,
        allow_null=True,
        help_text="Email message content. Replaced as a whole on update — send the complete object.",
    )
    push = PushTemplateSerializer(
        required=False,
        allow_null=True,
        help_text="Push notification content, for push-type templates. Replaced as a whole on update — send the "
        "complete object.",
    )

    def to_representation(self, instance: Any) -> Any:
        data = super().to_representation(instance)
        # Only push templates have push content, so email templates read back as they did before push existed.
        if data.get("push") is None:
            data.pop("push", None)
        return data


@extend_schema_field(OpenApiTypes.UUID)
class MessageTemplateCategoryField(serializers.Field):
    """A category id that must belong to the template's team. Errors match a primary key related field."""

    default_error_messages = serializers.PrimaryKeyRelatedField.default_error_messages

    def run_validation(self, data: Any = serializers.empty) -> Any:
        # A DRF related field reads an empty string as null, and clients send "" to clear the category.
        if data == "":
            data = None
        return super().run_validation(data)

    def to_internal_value(self, data: Any) -> Any:
        if isinstance(data, bool):
            self.fail("incorrect_type", data_type=type(data).__name__)
        try:
            return team_category_id(self.context["team_id"], data)
        except MessageCategoryNotInTeam:
            self.fail("does_not_exist", pk_value=data)
        except (TypeError, ValueError):
            self.fail("incorrect_type", data_type=type(data).__name__)

    def to_representation(self, value: Any) -> Any:
        return value


# Each tag costs get_or_create round trips in set_tags_on_object, so cap the list.
_MAX_TEMPLATE_TAGS = 10
_MAX_TAG_LENGTH = 255  # Tag.name column limit.


class MessageTemplateSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(max_length=400, help_text="Human-readable template name shown in the library.")
    description = serializers.CharField(
        allow_blank=True,
        required=False,
        style={"base_template": "textarea.html"},
        help_text="What the template is for and when to use it.",
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=_MAX_TAG_LENGTH),
        required=False,
        max_length=_MAX_TEMPLATE_TAGS,
        help_text=(
            "Tags for organizing templates, for example by team or use case. Tags are shared with the rest of "
            "the project. Omit to keep the current tags, send an empty list to remove them all."
        ),
    )
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)
    content = MessageTemplateContentSerializer(
        required=False,
        help_text="Template content keyed by channel. Replaced as a whole on update, not merged.",
    )
    created_by = UserBasicSerializer(read_only=True)
    type = serializers.CharField(
        max_length=24,
        allow_blank=True,
        required=False,
        help_text="Message channel of the template: 'email' (the default) or 'push'.",
    )
    message_category = MessageTemplateCategoryField(
        required=False,
        allow_null=True,
        help_text="Message category ID to file the template under. Must belong to the same project.",
    )
    deleted = serializers.BooleanField(
        required=False, help_text="Soft-delete flag. Set true to remove the template from the library."
    )
    sensitive = OmittableBooleanField(
        required=False,
        help_text="For emails that carry login codes, reset links or other secrets. PostHog keeps no copy of each sent "
        "email's body or filled-in subject, turns click tracking off by default, and records only the site address "
        "when click tracking is on. With click tracking and the project's workflow link tagging on, a link to the "
        "sender's domain without a query can also get the workflow run tag, so its clicks can count as sessions. "
        "PostHog adds no run tag to a link with a query. Can change at any time.",
    )
    click_tracking_enabled = NullableOmittableBooleanField(
        required=False,
        help_text="Whether links in emails sent from this template are rewritten to count clicks. Null uses the "
        "default: off when `sensitive` is true, on when `sensitive` is false. Set true to opt a sensitive template "
        "into click tracking, or false to turn click tracking off. Changing `sensitive` resets this to null unless "
        "`click_tracking_enabled` is sent in the same request.",
    )
    transactional_hog_flow_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text="The workflow that sends this template over the transactional email or push API. Null until the "
        "template is made transactional. Each content save writes a new version of it.",
    )
    draft_content = MessageTemplateContentSerializer(
        required=False,
        allow_null=True,
        help_text="Unpublished edits to a transactional template's content. Sends keep using `content`. Saving "
        "`content` publishes it and clears the draft. Set null to discard the draft.",
    )
    has_draft = serializers.BooleanField(
        read_only=True, help_text="Whether the template has unpublished edits in `draft_content`."
    )

    def validate_tags(self, tags: list[str]) -> list[str]:
        # The stored name is the tagified one, and lowercasing can lengthen a string: "\u0130" becomes two
        # code points. Checking the submitted length alone lets an over-long name reach Tag.name.
        if any(len(tagify(tag)) > _MAX_TAG_LENGTH for tag in tags):
            raise serializers.ValidationError(f"A tag may be at most {_MAX_TAG_LENGTH} characters once lowercased.")
        return tags

    def validate_type(self, value: str) -> str:
        if value and value not in TEMPLATE_TYPES:
            raise serializers.ValidationError(f"Use one of: {', '.join(TEMPLATE_TYPES)}.")
        return value

    def validate(self, data: Any) -> Any:
        template_type = data.get("type", self.instance.type if self.instance else None)
        push = data.get("content", {}).get("push") if data.get("content") else None
        # Only published content needs a title and body. A draft may still be missing them.
        if template_type == "push" and push is not None:
            for field in ("title", "body"):
                if not (push.get(field) or "").strip():
                    raise serializers.ValidationError(
                        {"content": {"push": {field: f"A {field} is required for push templates."}}}
                    )
        email = data.get("content", {}).get("email") if data.get("content") else None
        # Only published content needs a subject. A draft may still be missing one.
        if email and (template_type == "email" or "subject" in email) and not email.get("subject"):
            raise serializers.ValidationError(
                {"content": {"email": {"subject": "Subject is required for email templates."}}}
            )
        # Checked on publish only, so a draft still saves while someone types the address.
        if email and email.get("from") and (error := sender_address_error(self.context["team_id"], email["from"])):
            raise serializers.ValidationError({"content": {"email": {"from": {"email": error}}}})
        if email and email.get("design"):
            stored_email = (getattr(self.instance, "content", None) or {}).get("email")
            previous_email = stored_email if isinstance(stored_email, dict) else None
            drop_stale_email_document(email, previous_email)
        # Programmatically authored templates often supply html without a design, which the
        # visual editor can't open. Wrap the html in a single custom HTML block; the stored
        # html stays untouched, so nothing about the sent email changes.
        if email and email.get("html") and html_wrap_design_needs_refresh(email["html"], email.get("design")):
            email["design"] = build_html_wrap_design(email["html"])
        # Design-only saves get their html rendered server-side (the send path uses html
        # verbatim). A submitted html is trusted as-is — that's the visual editor's own export.
        if email and email.get("design") and not email.get("html"):
            try:
                email["html"] = render_design_html(email["design"])
            except UnlayerNotConfiguredError:
                raise serializers.ValidationError(
                    {
                        "content": {
                            "email": {
                                "design": "Design rendering is not configured on this instance — an administrator "
                                "must set UNLAYER_API_KEY to enable saving design-authored templates."
                            }
                        }
                    }
                )
            except UnlayerRenderError as e:
                raise serializers.ValidationError(
                    {"content": {"email": {"design": f"Rendering the design to HTML failed: {e}"}}}
                )
        return data


class MessageTemplateBasicSerializer(MessageTemplateSerializer):
    content = None  # type: ignore[assignment]
    draft_content = None  # type: ignore[assignment]


class MessageTemplateListType(models.TextChoices):
    EMAIL = "email"
    PUSH = "push"


class MessageTemplateListQuerySerializer(serializers.Serializer):
    transactional = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text="With true, list only templates sent over the transactional email API. With false, only the "
        "others. Leave out to list all templates.",
    )
    basic = serializers.BooleanField(
        required=False,
        default=False,
        help_text="With true, leave out `content` and `draft_content` from each template, for lists that show "
        "names and metadata only. `has_draft` still says whether a draft exists.",
    )
    search = serializers.CharField(
        required=False,
        default="",
        allow_blank=True,
        max_length=400,
        help_text="List only templates whose name, description or a tag contains this text, ignoring case.",
    )
    created_by = serializers.IntegerField(
        required=False,
        default=None,
        help_text="List only templates created by the user with this ID.",
    )
    type = serializers.ChoiceField(
        choices=MessageTemplateListType.choices,
        required=False,
        allow_null=True,
        default=None,
        help_text="List only templates of this type. Leave out to list every type.",
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        default=list,
        max_length=500,
        help_text="List only templates that carry at least one of these tags. Repeat the parameter for each tag.",
    )


class DesignPatchSerializer(serializers.Serializer):
    operations = serializers.ListField(
        child=DesignOperationSerializer(),
        allow_empty=False,
        help_text=(
            "Ordered edits applied atomically to a template's Unlayer design: the stored design is read, the ops "
            "are applied in order, the result is validated and re-rendered to HTML, and it's saved only if valid — "
            "otherwise the template is unchanged. Reference blocks by id so you never resend the whole design."
        ),
    )


TEMPLATE_ID_PARAMETER = OpenApiParameter(
    name="id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description="A UUID string identifying this message template.",
)

IDEMPOTENCY_KEY_PARAMETER = OpenApiParameter(
    name="Idempotency-Key",
    type=OpenApiTypes.STR,
    location=OpenApiParameter.HEADER,
    required=False,
    description="A unique key for this email, 1 to 255 visible ASCII characters. Retrying with the same key and "
    "the same request within 7 days sends nothing new and returns the first send's `message_id`. Reusing a key "
    "for a different request returns a 422.",
)


TRANSACTIONAL_PUSH_API_FLAG = "workflows-transactional-push-api"
EMAIL_SCHEDULED_SENDS_FLAG = "workflows-email-scheduled-sends"
SCHEDULED_SEND_MAX_LEAD = timedelta(days=7)
EMAIL_IMPACT_FLAG = "workflows-email-impact"
EMAIL_BATCH_FLAG = "workflows-email-batch-sends"
FIRST_CODE_SEND_EVENT = "email first code send"
INTEGRATION_MARKER = re.compile(r"([a-z0-9-]{1,40})/[0-9A-Za-z.+-]{1,40}", re.ASCII)
USER_AGENT_PRODUCT = re.compile(r"([!#$%&'*+.^_`|~0-9A-Za-z-]+)(?:/|\s|\Z)", re.ASCII)


DISTINCT_ID_HELP_TEXT = (
    "Distinct ID the email's engagement events (sent, delivered, opened, clicked, bounced) are captured under. "
    "Defaults to the recipient's email address. The events join the person who has this ID, or start a new person "
    "when nobody has it. No events are captured when the project's engagement events setting is off, or when "
    "`tracking` or `capture_engagement` turns engagement off for a send with `template_key`. The template can't read "
    "the person's properties, so pass everything it needs in `message_data`."
)


class TransactionalEmailIdentifiersSerializer(serializers.Serializer):
    distinct_id = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=400, help_text=DISTINCT_ID_HELP_TEXT
    )


class TransactionalEmailMessageSerializer(serializers.Serializer):
    to = serializers.EmailField(validators=[validate_pipeline_address], help_text="Email address of the recipient.")
    message_data = serializers.DictField(
        child=serializers.JSONField(allow_null=True),
        required=False,
        default=dict,
        help_text="Data for the template's Liquid placeholders, available as `variables`. "
        'For example `{"reset_link": "https://..."}` fills `{{ variables.reset_link }}`.',
    )


class SendTransactionalEmailSerializer(TransactionalEmailMessageSerializer):
    identifiers = TransactionalEmailIdentifiersSerializer(
        required=False, help_text="Who the email is for, used to attribute engagement events."
    )

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, MultiValueDict) and len(data.getlist("scheduled_at")) > 1:
            raise serializers.ValidationError(
                {"scheduled_at": ErrorDetail(str(ScheduledAtField.default_error_messages["repeated"]), code="repeated")}
            )
        if isinstance(data, Mapping) and data.get("scheduled_at") is not None:
            team = self.context.get("team")
            if team is not None and _flag_enabled(team, EMAIL_SCHEDULED_SENDS_FLAG):
                route = f"/api/projects/{team.id}/messaging/send/email/"
                fix = f"To schedule it, send it with `template_id` on `{route}`, or leave out"
            else:
                fix = "Leave out"
            raise serializers.ValidationError(
                {
                    "scheduled_at": "This route doesn't schedule emails, so PostHog didn't send this one. "
                    f"{fix} `scheduled_at` to send it now."
                }
            )
        return super().to_internal_value(data)


# Django's parser also takes week dates, offsets with seconds and digits past the microsecond, and reads some of
# them as an earlier time than the caller wrote. Only this shape reaches it, the same syntax the generated clients'
# `date-time` validator checks.
SCHEDULED_AT_SHAPE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.(?P<fraction>\d+))?)?(?:Z|[+-]\d{2}:(?P<offset_minutes>\d{2}))?",
    re.ASCII,
)


class ScheduledAtField(serializers.DateTimeField):
    default_error_messages = {
        "no_offset": "Add a UTC offset to the time, such as `Z` or `+01:00`, so PostHog knows when to send it.",
        "invalid_offset": "Use a UTC offset whose minutes run from 00 to 59, such as `+01:30`.",
        "invalid_format": "Use a time like `YYYY-MM-DDThh:mm:ss.sss` followed by a UTC offset, such as "
        "`2026-11-20T09:00:00Z` or `2026-11-20T10:00:00+01:00`. Seconds and their fraction are optional.",
        "repeated": "Send `scheduled_at` once, so PostHog knows which time to send the email at.",
        "too_early": "Use a time from `0001-01-01T00:00:00Z` on.",
    }

    def get_value(self, dictionary: Mapping[str, Any]) -> Any:
        # A form body has no null, and DRF reads a blank there as one, which would send the email now. DRF also
        # keeps only the last of repeated values, which can be an earlier time than the one before it.
        if isinstance(dictionary, MultiValueDict):
            values = dictionary.getlist(self.field_name)
            if len(values) > 1:
                return _Repeated(values)
            if values == [""]:
                return ""
        return super().get_value(dictionary)

    def enforce_timezone(self, value: datetime) -> datetime:
        if timezone.is_naive(value):
            self.fail("no_offset")
        try:
            value.astimezone(UTC)
        except OverflowError:
            # In UTC this falls outside the datetimes Python holds. Clamped, the seven-day check refuses a late one.
            # An early one is refused here, since clamping would give distinct times one idempotency fingerprint.
            if value.year != datetime.max.year:
                self.fail("too_early")
            return datetime.max.replace(tzinfo=UTC)
        return super().enforce_timezone(value)

    def to_internal_value(self, value: Any) -> datetime:
        if isinstance(value, _Repeated):
            self.fail("repeated")
        if not isinstance(value, str | datetime):
            self.fail("invalid_format")
        shape = SCHEDULED_AT_SHAPE.fullmatch(value) if isinstance(value, str) else None
        if isinstance(value, str) and shape is None:
            self.fail("invalid_format")
        if shape and int(shape["offset_minutes"] or 0) > 59:
            self.fail("invalid_offset")
        scheduled_at = super().to_internal_value(value)
        past_a_microsecond = bool(shape and (shape["fraction"] or "")[6:].strip("0"))
        below_a_millisecond = scheduled_at.microsecond % 1000
        if below_a_millisecond or past_a_microsecond:
            try:
                scheduled_at += timedelta(microseconds=1000 - below_a_millisecond)
            except OverflowError:
                return datetime.max.replace(tzinfo=UTC)
        return scheduled_at


class _Repeated(list):
    pass


CODE_SEND_FIELDS = (
    "template_key",
    "subject",
    "html",
    "text",
    "from",
    "reply_to",
    "capture_engagement",
    "tracking",
    "sensitive",
    *CODE_SEND_EXTRA_FIELDS,
)
CODE_BODY_MAX_BYTES = 5 * 1024 * 1024
SES_TAG_VALUE_MAX_LENGTH = 256


@extend_schema_serializer(deprecate_fields=["capture_engagement"])
class SendEmailSerializer(TransactionalEmailMessageSerializer):
    template_id = serializers.UUIDField(
        required=False,
        help_text="ID of the email template to send. The template must be made transactional first. Send either "
        "`template_id` or `template_key`.",
    )
    template_key = serializers.RegexField(
        r"^[a-zA-Z0-9_-]+$",
        max_length=SES_TAG_VALUE_MAX_LENGTH,
        required=False,
        help_text="Names an email whose content your code rendered, such as `order-shipped`, so its metrics, logs "
        "and status group under it. Letters, numbers, hyphens (-) and underscores (_) only, at most "
        f"{SES_TAG_VALUE_MAX_LENGTH} characters. Send it with `subject` and `html` or `text`. PostHog sends the "
        "content as is and never stores it as a template.",
    )
    distinct_id = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=400, help_text=DISTINCT_ID_HELP_TEXT
    )
    subject = serializers.CharField(
        required=False, trim_whitespace=False, help_text="Subject of the email your code rendered."
    )
    html = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        help_text="HTML body of the email your code rendered, at most 5 MiB as UTF-8.",
    )
    text = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        help_text="Plain text body of the email your code rendered, at most 5 MiB as UTF-8. Without it, PostHog "
        "derives the text from `html`.",
    )
    from_address = serializers.CharField(
        required=False,
        # parseaddr() is quadratic on group addresses, so the raw value is bounded before validate_from parses it.
        max_length=1024,
        help_text="Sender of the email your code rendered, as `security@example.com` or "
        "`Example <security@example.com>`, on a verified domain of the project. Without it, the email goes out from "
        "the project's default sender, or from its only verified sender when it has no default. A project with no "
        "verified sending domain can send from the PostHog test sender only when PostHog offers that sender to its "
        "organization, and then only to members of the organization. That sender ignores this field and says so in "
        "the response's `warnings`.",
    )
    reply_to = serializers.ListField(
        child=serializers.EmailField(validators=[validate_pipeline_address]),
        required=False,
        allow_empty=False,
        max_length=10,
        help_text="Addresses replies to the email your code rendered go to. The PostHog test sender ignores them and "
        "says so in the response's `warnings`.",
    )
    cc = AddressListField(
        required=False,
        allow_null=True,
        help_text="Addresses that get a visible copy of the email your code rendered: one address, or a list of up "
        "to 10. Each is a bare address such as `jane@example.com`, with no name. Doesn't apply to a send with "
        "`template_id`, which refuses any address here.",
    )
    bcc = AddressListField(
        required=False,
        allow_null=True,
        help_text="Addresses that get a hidden copy of the email your code rendered: one address, or a list of up "
        "to 10. Each is a bare address such as `jane@example.com`, with no name. Doesn't apply to a send with "
        "`template_id`, which refuses any address here.",
    )
    attachments = AttachmentListField(
        required=False,
        allow_null=True,
        help_text="Files attached to the email your code rendered: up to 10, each uploaded first through "
        f"`{UPLOAD_ROUTE}` and named here by its SHA-256. The whole email can be at most {MESSAGE_LIMIT}. File "
        "types mailbox providers block, such as `.exe`, are refused. Doesn't apply to a send with `template_id`, "
        "which refuses any file here.",
    )
    capture_engagement = OmittableBooleanField(
        required=False,
        help_text="Deprecated: use `tracking.engagement`. Whether the engagement events (sent, delivered, opened, "
        "clicked, bounced) of the email your code rendered are captured as analytics events of the recipient. "
        "Defaults to true. A send with `tracking` can't also carry this field. A project whose admin turned "
        "engagement capture off captures nothing, whatever the send says.",
    )
    tracking = EmailTrackingField(
        required=False,
        help_text="What PostHog tracks for the email your code rendered. `true` tracks opens and clicks and captures "
        "engagement events. `false` turns off all of it, now and for any kind of tracking added later. An object "
        "sets each kind on its own, and a kind it leaves out keeps its default. Without `clicks`, PostHog follows "
        "the matched template's `click_tracking_enabled` setting (unless the send marks `sensitive: true` on a "
        "non-sensitive template), and otherwise tracks clicks only when the email is not sensitive. Pass "
        "`tracking: true` or `tracking: { clicks: true }` to opt a sensitive email into click tracking, or "
        "`tracking: { clicks: false }` to keep links direct even if its matched template opted in. Click tracking "
        "on a sensitive email, with the project's workflow link tagging on, can also put the workflow run tag on its "
        "links to the sender's domain without a query. A link with "
        "`data-ph-no-track` keeps its own address, so an app link still opens the app. Click tracking needs open "
        "tracking. A project whose admin turned engagement capture off captures nothing, whatever the send "
        "says. The object form needs a JSON body.",
    )
    headers = CustomHeadersField(
        required=False,
        allow_null=True,
        help_text="Extra headers for the email your code rendered, as an object of name and value: up to 8 of "
        "`In-Reply-To`, `References`, `List-Unsubscribe`, `List-Unsubscribe-Post`, `List-Id` and your own `X-` "
        "headers. `X-PostHog-` and `X-SES-` are reserved. A header PostHog sets itself keeps PostHog's value.",
    )
    tags = EmailTagsField(
        required=False,
        allow_null=True,
        help_text="Tags for the email your code rendered, as an object of name and value, such as "
        '`{"plan": "pro"}`: up to 10, each a name of 1 to 64 and a value of 1 to 256 letters, numbers, `_` and `-`, '
        "with the name starting with a letter or digit. Needs a JSON body. PostHog adds them as `$email_tags` to "
        "the email's sent, delivered, opened, clicked and bounced events. Break down by one with "
        "`properties.$email_tags.plan`.",
    )
    scheduled_at = ScheduledAtField(
        required=False,
        allow_null=True,
        help_text="When to send the email, as `YYYY-MM-DDThh:mm:ss.sss` followed by a UTC offset, such as "
        "`2026-11-20T09:00:00Z` or `2026-11-20T10:00:00+01:00`. Seconds and their fraction are optional. PostHog holds the email until then, at most 7 days after the request, and "
        "rounds a finer time up to the next millisecond. A time that has passed sends the email now. Leave it out "
        "or send null to send now. Send it once: a JSON body that repeats it keeps the last value, and a form body "
        "that repeats it gets a 400. Scheduling is on only in some projects so far, and a project without it "
        "refuses a time with a 400.",
    )
    sensitive = OmittableBooleanField(
        required=False,
        help_text="Mark the email as sensitive when it carries login links, reset tokens, or codes. Sensitive emails "
        "leave the subject off engagement events, turn click tracking off by default (unless the matched sensitive "
        "template opted in or `tracking` enables clicks), record only the site address of a clicked link when click "
        "tracking is on, and keep the content out of logs. With click tracking and the project's workflow link "
        "tagging on, a link to the sender's domain without a query can also get the workflow run tag, so its clicks "
        "can count as sessions, and PostHog adds no run tag to a link with a query. Pass `tracking: { clicks: false }` to keep "
        "links direct "
        "even on a sensitive template that opted in. Defaults to the matched template's setting, or true when no "
        "template matches. It can't be false when the matched template is sensitive.",
    )

    def to_internal_value(self, data: Any) -> Any:
        # posthog-node 5.61.0 and posthog 7.81.0 send `template.id` and `identifiers.distinct_id`, so that shape
        # stays accepted. It is left out of the schema so that new callers use the flat fields.
        if isinstance(data, Mapping):
            template, identifiers = data.get("template"), data.get("identifiers")
            if "template_id" not in data and isinstance(template, Mapping):
                data = {**data, "template_id": template.get("id")}
            if "distinct_id" not in data and isinstance(identifiers, Mapping):
                data = {**data, "distinct_id": identifiers.get("distinct_id")}
        return super().to_internal_value(data)

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        fields["from"] = fields.pop("from_address")
        return fields

    def validate_html(self, value: str) -> str:
        return _within_body_limit(value, "The HTML body")

    def validate_text(self, value: str) -> str:
        return _within_body_limit(value, "The plain text body")

    def validate_from(self, value: str) -> str:
        try:
            _name, address = parseaddr(value)
        except RecursionError:
            address = ""
        if not _is_sender_address(address):
            raise serializers.ValidationError("Enter an address, such as `Example <security@example.com>`.")
        return value

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        sent = _sent_fields(self.initial_data)
        if ("template_id" in data) == ("template_key" in data):
            raise serializers.ValidationError({"template_id": "Send either `template_id` or `template_key`."})
        if "template_id" in data:
            if extra_field := next((field for field in CODE_SEND_EXTRA_FIELDS if data.get(field)), None):
                raise template_send_refusal(extra_field)
            for field in CODE_SEND_EXTRA_FIELDS:
                data.pop(field, None)
            if code_field := next(
                (field for field in CODE_SEND_FIELDS if field in sent and field not in CODE_SEND_EXTRA_FIELDS), None
            ):
                raise serializers.ValidationError({code_field: "Only a send with `template_key` takes this field."})
            return data
        unknown = next((field for field in sorted(sent) if field not in self.fields), None)
        if unknown is not None:
            raise serializers.ValidationError(
                {unknown: "PostHog doesn't take this field, so it doesn't send the email without it."}
            )
        if "tracking" in sent and "capture_engagement" in sent:
            raise serializers.ValidationError(
                {
                    "tracking": "Send either `tracking` or `capture_engagement`. `capture_engagement` is deprecated, "
                    "so set `tracking.engagement` instead."
                }
            )
        if "message_data" in sent:
            raise serializers.ValidationError(
                {"message_data": "A send with `template_key` carries content your code rendered, not `message_data`."}
            )
        if not data.get("subject"):
            raise serializers.ValidationError({"subject": "A send with `template_key` needs a subject."})
        if not (data.get("html") or data.get("text")):
            raise serializers.ValidationError({"html": "A send with `template_key` needs `html`, `text` or both."})
        return data


def _sent_fields(initial_data: Any) -> set[str]:
    if not isinstance(initial_data, Mapping):
        return set()
    return {field for field in initial_data if not (field == "scheduled_at" and initial_data[field] is None)}


def _within_body_limit(value: str, body: str) -> str:
    if len(value.encode()) > CODE_BODY_MAX_BYTES:
        raise serializers.ValidationError(
            f"{body} can be at most 5 MiB as UTF-8. Link to large images and files instead of embedding them."
        )
    return value


def _is_sender_address(address: str) -> bool:
    if len(address) > SENDER_ADDRESS_MAX_LENGTH or not SENDER_ADDRESS_PATTERN.match(address):
        return False
    try:
        validate_email(address)
    except DjangoValidationError:
        return False
    return True


class ExpectedType(models.TextChoices):
    # Named and labelled to keep the generated ExpectedTypeEnum unchanged.
    EMAIL = "email", "email"
    PUSH = "push", "push"


class MakeTransactionalSerializer(serializers.Serializer):
    from_integration_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="ID of the verified email sender integration the email is sent from. Defaults to the project's "
        "default sender. Ignored for push templates.",
    )
    expected_type = serializers.ChoiceField(
        choices=ExpectedType.choices,
        required=False,
        help_text="The template type the caller means to make transactional. A template of another type is refused, "
        "so a push tool can't make an email template transactional, and the other way round.",
    )
    confirmed_digest = serializers.CharField(
        required=False,
        max_length=64,
        help_text="Digest of the push template that a person confirmed. The template is refused with the code "
        "`template_changed` when it has changed since, and nothing happens. Only for push templates.",
    )


class SendWarningSerializer(serializers.Serializer):
    code = serializers.ChoiceField(
        choices=SendWarningCode.choices,
        help_text="What the warning is about. `sandbox_sender`: the email goes out from the PostHog test sender "
        "because the project has no verified sending domain, so it only reaches members of the organization.",
    )
    message = serializers.CharField(help_text="What happened and what to do next, in words a person can read.")
    setup_url = serializers.CharField(
        help_text="Absolute URL of the page where the project verifies a sending domain: the page of its unverified "
        "sender when it has one, otherwise the page that adds a new one."
    )
    agent_action = serializers.CharField(
        help_text="The next step for an AI agent that made the send: what to tell the user, and which PostHog MCP "
        "tool starts the domain setup."
    )


class SendTransactionalEmailResponseSerializer(serializers.Serializer):
    message_id = serializers.CharField(
        help_text="ID of the queued send. Delivery and engagement are reported against the template asynchronously."
    )
    replayed = serializers.BooleanField(
        help_text="True when an earlier request with the same `Idempotency-Key` already queued this email. "
        "No new email was sent, and `message_id` is the earlier send's ID."
    )
    warnings = SendWarningSerializer(
        many=True,
        required=False,
        help_text="Things the caller should act on although the email was queued. Left out when there are none.",
    )
    status = serializers.ChoiceField(
        choices=QueuedEmailStatus.choices,
        required=False,
        help_text="Only in the answer to a request with `scheduled_at`. `scheduled`: the email waits for "
        "`scheduled_at`. `queued`: the time had passed, so the email goes out now.",
    )
    scheduled_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="Only in the answer to a request with `scheduled_at`. The time the email waits for, to the "
        "millisecond, or null when the time had passed and the email goes out now. A retry with the same "
        "`Idempotency-Key` answers the first request's time.",
    )

    def to_representation(self, instance: Any) -> dict[str, Any]:
        data = super().to_representation(instance)
        if not data.get("warnings"):
            data.pop("warnings", None)
        if not self.context.get("scheduled"):
            data.pop("status", None)
            data.pop("scheduled_at", None)
        return data


class SendPushSerializer(serializers.Serializer):
    template_id = serializers.UUIDField(
        help_text="ID of a push template made transactional, which holds the notification's title, body and push "
        "channels."
    )
    distinct_id = serializers.CharField(
        max_length=400,
        # A distinct ID is matched exactly, so " ada" and "ada" are two people.
        trim_whitespace=False,
        help_text="Distinct ID of the person to notify. The notification goes to every device this person "
        "registered for the template's push channels. A person with no registered device gets nothing, and the "
        "send shows as skipped in the template's sends. The template can't read the person's properties, so pass "
        "everything it needs in `message_data`.",
    )
    message_data = serializers.DictField(
        child=serializers.JSONField(allow_null=True),
        required=False,
        default=dict,
        help_text="Values for the template's {{ variables.* }} placeholders, keyed by variable name.",
    )
    confirmed_digest = serializers.CharField(
        required=False,
        max_length=64,
        help_text="Digest of the push template that a person reviewed before sending. The send is refused with the "
        "code `template_changed` when the template has changed since, and nothing is sent.",
    )


class SendTransactionalPushResponseSerializer(serializers.Serializer):
    message_id = serializers.CharField(
        help_text="ID of the queued send. Read whether it reached a device with GET "
        "/api/projects/{project_id}/messaging/pushes/{message_id}/."
    )
    replayed = serializers.BooleanField(
        help_text="True when an earlier request with the same `Idempotency-Key` already queued this notification. "
        "No new notification was sent, and `message_id` is the earlier send's ID."
    )


SEND_PUSH_RESPONSES: dict[int, ResponseDeclaration] = {
    202: OpenApiResponse(response=SendTransactionalPushResponseSerializer, description="Push notification queued"),
    400: OpenApiResponse(
        description="A field is invalid, the template isn't a transactional push template or its workflow is "
        "turned off, or the Idempotency-Key is invalid"
    ),
    404: OpenApiResponse(description="Template not found"),
    409: OpenApiResponse(description="A request with the same Idempotency-Key is still in progress"),
    422: OpenApiResponse(description="The Idempotency-Key was already used for a different request"),
    429: OpenApiResponse(description="Rate limited, or the project is over its quota"),
    503: OpenApiResponse(
        description="The push pipeline did not confirm the send. With the code `push_busy`, this request sent "
        "nothing because too many pushes are being sent at once"
    ),
}


class TransactionalPushUnavailable(exceptions.APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = (
        "The push pipeline did not confirm the send, so the notification may still go out. To retry, send it "
        "again within 24 hours with the same Idempotency-Key, so it goes out once."
    )
    default_code = "delivery_unavailable"


class TransactionalPushBusy(exceptions.APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = (
        "Too many push notifications are being sent at once, so this request sent nothing. Try again shortly, with "
        "the same idempotency key if you used one."
    )
    default_code = "push_busy"


class TransactionalEmailRejected(exceptions.ValidationError):
    STATUS_BY_CODE = {
        "quota_limited": 429,
        "idempotency_key_in_flight": 409,
        "idempotency_key_reused": 422,
        "sending_suspended": 422,
        "sending_paused": 422,
        "recipient_suppressed": 422,
        "recipient_unreachable": 422,
        "sandbox_recipient_not_member": 422,
        "sandbox_sender_unavailable": 403,
        "batch_unavailable": 409,
        "template_changed": 409,
    }
    # The caller has to change the request. Without this the error handler types it `validation_error`.
    default_type = "invalid_request"

    def __init__(self, error: TransactionalEmailError) -> None:
        self.status_code = self.STATUS_BY_CODE.get(error.code, status.HTTP_400_BAD_REQUEST)
        super().__init__(detail={error.attr: [str(error)]} if error.attr else str(error), code=error.code)


def transactional_email_rejected(error: TransactionalEmailError) -> exceptions.APIException:
    if error.explanation is None:
        return TransactionalEmailRejected(error)
    return ExplainedRefusal(
        str(error),
        code=error.code,
        attr=error.attr,
        why=error.explanation.why,
        fix=error.explanation.fix,
        docs_url=error.explanation.docs_url,
        status_code=TransactionalEmailRejected.STATUS_BY_CODE.get(error.code, status.HTTP_400_BAD_REQUEST),
    )


class TransactionalEmailUnavailable(exceptions.APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "The email pipeline is unavailable. Try again shortly."
    default_code = "delivery_unavailable"


def unconfirmed_email_send() -> ExplainedRefusal:
    return ExplainedRefusal(
        "The email pipeline did not confirm the send, so the email may still go out. To retry, send it again "
        "within 7 days with the same Idempotency-Key, so it goes out once. A retry without that key, or after "
        "that time, may send it twice.",
        code="delivery_unavailable",
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        why="PostHog's email pipeline or its file storage didn't confirm that the email was queued.",
        fix="Send it again within 7 days with the same `Idempotency-Key`, so it goes out once.",
    )


# The tier's daily cap divided down, but never below the limits every team had before tiers.
TRANSACTIONAL_EMAIL_SEND_FLOOR = Budget(burst=600, per_hour=20_000)


def transactional_email_send_budget(team_id: int) -> Budget:
    key = f"transactional_email_send_daily_cap:{team_id}"
    try:
        daily_cap = cache.get(key)
    except Exception as e:
        capture_exception(e)
        daily_cap = None
    if daily_cap is None:
        daily_cap = get_enforced_email_sending_daily_cap(team_id)
        if daily_cap is None:
            # A failed lookup gets the top tier, uncached: still bounded, and never smaller than the stored balance.
            return transactional_email_tier_budget(get_email_sending_tier_limits(max_email_sending_tier()).per_day)
        try:
            cache.add(key, daily_cap, 60)
        except Exception as e:
            capture_exception(e)
    return transactional_email_tier_budget(daily_cap)


def transactional_email_tier_budget(daily_cap: int) -> Budget:
    return Budget(
        burst=max(TRANSACTIONAL_EMAIL_SEND_FLOOR.burst, daily_cap // 100),
        per_hour=max(TRANSACTIONAL_EMAIL_SEND_FLOOR.per_hour, daily_cap // 10),
    )


class TransactionalEmailSendThrottle(BaseThrottle):
    """One bucket per team that both send routes spend from, sized from the team's email sending tier."""

    def __init__(self, team_id: int) -> None:
        self.team_id = team_id
        self.retry_after: int | None = None

    def allow_request(self, request: Request, view: Any) -> bool:
        # Only a person signed in to the app is exempt, so a new credential type is limited by default.
        if isinstance(request.successful_authenticator, SessionAuthentication):
            return True
        return self.allow_units(request, 1)

    def allow_units(self, request: Request, units: int) -> bool:
        if not is_rate_limit_enabled(round(time.time() / 60)):
            return True
        # One bucket per team, so a tier change keeps the spent balance and a demotion clips it.
        decision = consume(
            f"transactional_email_send:{self.team_id}", transactional_email_send_budget(self.team_id), cost=units
        )
        if isinstance(decision, BucketUnavailable) or decision.allowed:
            return True
        try:
            if team_is_allowed_to_bypass_throttle(self.team_id):
                return True
        except Exception as e:
            # Matches the other API throttles: a failed bypass lookup lets the send through.
            capture_exception(e)
            return True
        route = get_route_from_path(request.path)
        RATE_LIMIT_EXCEEDED_COUNTER.labels(
            team_id=self.team_id, scope="transactional_email_send", path=route, route=route
        ).inc()
        self.retry_after = decision.retry_after
        return False

    def wait(self) -> int | None:
        return self.retry_after


# LEGACY_SCOPE_FALLBACKS lets a `hog_flow` key satisfy the transactional email scopes too.
TRANSACTIONAL_EMAIL_SEND_SCOPE = "transactional_email:write"
TRANSACTIONAL_PUSH_SEND_SCOPE = "messaging:write"
# `messaging` only sends, so making a push template sendable is a workflow edit.
PUSH_MAKE_TRANSACTIONAL_SCOPE = "hog_flow:write"
TRANSACTIONAL_EMAIL_STATUS_SCOPE = "transactional_email:read"
TRANSACTIONAL_PUSH_STATUS_SCOPE = "messaging:read"


def transactional_email_authorized_by(request: Any, required_scope: str) -> str:
    return legacy_scope_object_used(request, required_scope) or "transactional_email"


def require_email_batch_sends(team: Any) -> None:
    _require_flag(team, EMAIL_BATCH_FLAG)


def require_transactional_push_api(team: Any) -> None:
    _require_flag(team, TRANSACTIONAL_PUSH_API_FLAG)


def require_email_impact(team: Any) -> None:
    _require_flag(team, EMAIL_IMPACT_FLAG)


def _require_flag(team: Any, flag: str) -> None:
    if not _flag_enabled(team, flag):
        raise NotFound()


def _flag_enabled(team: Any, flag: str) -> bool:
    return bool(
        posthoganalytics.feature_enabled(
            flag,
            str(team.uuid),
            groups={"organization": str(team.organization_id)},
            group_properties={"organization": {"id": str(team.organization_id)}},
            send_feature_flag_events=False,
        )
    )


SEND_RESPONSES: dict[int, ResponseDeclaration] = {
    202: OpenApiResponse(response=SendTransactionalEmailResponseSerializer, description="Email queued"),
    400: OpenApiResponse(
        description="A field is invalid, the template isn't transactional or its email is paused, the sender isn't "
        "verified, the recipient can't be used, the Idempotency-Key is invalid, the email is too large to send, or "
        "the project has reached its limit of template keys and the `template_key` is new. When a code send from a "
        "project with no verified sending domain would go out from the PostHog test sender, that sender refuses "
        "`cc`, `bcc` and `attachments`. For a paused email or a sender that isn't verified, the body also has "
        "`why`, `fix` with the PostHog page that fixes it, and `docs_url`"
    ),
    403: OpenApiResponse(
        description="The project has no verified sending domain, and the PostHog test sender isn't available for its "
        "organization"
    ),
    404: OpenApiResponse(description="Template not found"),
    409: OpenApiResponse(description="A request with the same Idempotency-Key is still in progress"),
    422: OpenApiResponse(
        description="The email can't go out: the recipient is suppressed or can't receive email, sending is "
        "suspended for the project or paused for this transactional email, or the Idempotency-Key was already "
        "used for a different request, or the email would go out from the PostHog test sender to someone outside the "
        "organization. For a suppressed or unreachable recipient, or one outside the organization, the body also has "
        "`why`, `fix` and `docs_url`"
    ),
    429: OpenApiResponse(description="Rate limited, or the project is over its email quota"),
    503: OpenApiResponse(description="The email pipeline did not confirm the send"),
}


def require_workflow_editor(team_id: int, hog_flow_id: Any, user_access_control: "UserAccessControl") -> None:
    try:
        get_workflow_ref(
            team_id=team_id,
            workflow_id=str(hog_flow_id),
            user_access_control=user_access_control,
            required_level="editor",
        )
    except WorkflowAccessDenied:
        raise exceptions.PermissionDenied(
            "You need editor access to this template's transactional email workflow."
        ) from None
    except WorkflowNotFound:
        return


# The send path shared by the template-scoped route and the single send route. A comment, not a docstring:
# drf-spectacular would publish a docstring as the description of every operation on both viewsets.
class TransactionalEmailSendMixin(RequestBodyCapMixin):
    request: Any
    team: Any
    team_id: int
    organization: Any
    user_access_control: Any
    # The actions of the viewset that send an email. Only these record stage durations.
    transactional_email_send_actions: tuple[str, ...] = ()
    transactional_email_route: str
    _validation_started_at: float | None = None
    _send_reported: bool = False
    _scheduled_lead: timedelta | None = None
    _batch_properties: Mapping[str, Any] = MappingProxyType({})

    def _is_transactional_email_send(self) -> bool:
        return getattr(self, "action", None) in self.transactional_email_send_actions

    def _send_stage(self, stage: TransactionalEmailStage) -> AbstractContextManager[None]:
        return transactional_email_stage(stage) if self._is_transactional_email_send() else nullcontext()

    def dispatch(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        started_at = time.monotonic()
        with transactional_email_django_overhead():
            try:
                return cast(Any, super()).dispatch(request, *args, **kwargs)
            finally:
                # A body that fails validation never reaches the action, so its validation time is recorded here.
                self._end_request_validation()
                if self._is_transactional_email_send():
                    observe_transactional_email_stage("total", time.monotonic() - started_at)

    def perform_authentication(self, request: Any) -> None:
        with self._send_stage("auth"):
            cast(Any, super()).perform_authentication(request)

    def check_permissions(self, request: Any) -> None:
        with self._send_stage("permissions"):
            cast(Any, super()).check_permissions(request)

    def check_throttles(self, request: Any) -> None:
        with self._send_stage("throttle"):
            cast(Any, super()).check_throttles(request)

    def initial(self, request: Any, *args: Any, **kwargs: Any) -> None:
        cast(Any, super()).initial(request, *args, **kwargs)
        # @validated_request parses and validates the body after initial() returns and before the action body runs.
        self._validation_started_at = time.monotonic()

    def handle_exception(self, exc: Exception) -> Response:
        body_read = True
        if self._is_transactional_email_send() and isinstance(exc, RequestDataTooBig):
            exc, body_read = self.refuse_body_over_the_cap(), False
        response = cast(Any, super()).handle_exception(exc)
        if isinstance(exc, ExplainedRefusal):
            exc.explain(response)
        # A body the serializer refuses never reaches the action, so its refusal is reported here.
        if (
            self._is_transactional_email_send()
            and not self._send_reported
            and isinstance(exc, exceptions.ValidationError | ExplainedRefusal)
        ):
            self._report_refused_request(response, body_read=body_read)
        return response

    def body_too_large(self) -> ExplainedRefusal:
        return email_body_too_large()

    def _check_scheduled_at(self, scheduled_at: datetime | None) -> None:
        if scheduled_at is None:
            return
        scheduled_sends_on = _flag_enabled(self.team, EMAIL_SCHEDULED_SENDS_FLAG)
        self._scheduled_lead = lead = scheduled_at - timezone.now()
        if not scheduled_sends_on:
            raise serializers.ValidationError(
                {
                    "scheduled_at": "Scheduled sends are off for this project, so PostHog didn't send this request's "
                    "email. An email PostHog already scheduled still goes out at its time. To send this one now, leave "
                    "out `scheduled_at`."
                }
            )
        if lead > SCHEDULED_SEND_MAX_LEAD:
            raise ExplainedRefusal(
                "`scheduled_at` is more than 7 days away, so PostHog didn't send the email.",
                code="scheduled_too_far",
                attr="scheduled_at",
                why="PostHog holds a scheduled email for at most 7 days after the request.",
                fix="Pick a time within 7 days, or send the email closer to the time.",
            )

    def _report_refused_request(self, response: Response, *, body_read: bool) -> None:
        self._report_transactional_email_send(
            self.request,
            {
                **({} if body_read else {"attachment_count": None, "attachment_bytes": None}),
                **({} if self._scheduled_lead is None else {"scheduled_lead_hours": _lead_hours(self._scheduled_lead)}),
                "outcome": "rejected",
                "error_code": response.data.get("code") if isinstance(response.data, dict) else None,
            },
        )

    def _takes_code_sends(self) -> bool:
        return self.transactional_email_route == "send_email"

    def _body_properties(self, request: Any) -> dict[str, Any]:
        # Only the single send route takes content your code rendered, so only its body names a key and carries files.
        if not self._takes_code_sends():
            return {"attachment_count": 0, "attachment_bytes": 0}
        body = request.validated_data if hasattr(request, "validated_data") else request.data
        size = attachment_size(body)
        names_a_key = isinstance(body, Mapping) and bool(body.get("template_key"))
        return {
            **({"addressed_by": "template_key"} if names_a_key else {}),
            "attachment_count": size.count,
            "attachment_bytes": size.bytes,
        }

    def _end_request_validation(self) -> None:
        if self._validation_started_at is not None and self._is_transactional_email_send():
            observe_transactional_email_stage("validation", time.monotonic() - self._validation_started_at)
        self._validation_started_at = None

    def _queue_transactional_email(self, request: Any, template: MessageTemplateRow) -> Response:
        with transactional_email_stage("workflow_access"):
            if template.transactional_hog_flow_id:
                self._require_workflow_editor(template.transactional_hog_flow_id)
        data = request.validated_data
        return self._queue_send(
            request,
            lambda idempotency_key: send_transactional_email(
                self.team,
                template,
                to=data["to"],
                distinct_id=_distinct_id(data),
                message_data=data["message_data"],
                idempotency_key=idempotency_key,
                scheduled_at=data.get("scheduled_at"),
            ),
            usage_properties={"template_id": str(template.id)},
        )

    def _queue_send(
        self,
        request: Any,
        send: Callable[[str | None], QueuedEmail],
        *,
        usage_properties: Mapping[str, Any],
        unavailable: Callable[[], exceptions.APIException] = TransactionalEmailUnavailable,
    ) -> Response:
        idempotency_key = request.headers.get("Idempotency-Key")
        attachments = request.validated_data.get("attachments") or []
        scheduled_at = request.validated_data.get("scheduled_at")
        outcome: dict[str, Any] = {"outcome": "error"}
        scheduled_by_cdp = replayed = False
        asked_at = timezone.now()
        try:
            queued = send(idempotency_key)
            scheduled_by_cdp, replayed = queued.status == QueuedEmailStatus.SCHEDULED, queued.replayed
            outcome["outcome"] = "replayed" if queued.replayed else "queued"
            outcome["sender_kind"] = "sandbox" if queued.sent_from_sandbox else "own_domain"
            if queued.warnings:
                outcome["warning_codes"] = [warning.code for warning in queued.warnings]
            if attachments:
                outcome["attachment_bytes"] = queued.attachment_bytes
        except FieldNotAccepted as e:
            outcome.update({"outcome": "rejected", "error_code": e.code})
            raise field_not_accepted_refusal(e.field) from None
        except TransactionalEmailError as e:
            outcome.update({"outcome": "rejected", "error_code": e.code})
            if attachments:
                outcome["attachment_bytes"] = e.attachment_bytes
            if isinstance(e, AttachmentNotUploaded | MessageTooLarge):
                raise refused_attachment(e, attachments) from None
            raise transactional_email_rejected(e)
        except DeliveryUnavailable:
            outcome["outcome"] = "unavailable"
            raise unavailable() from None
        finally:
            with transactional_email_stage("usage_event"):
                schedule = _scheduled_send_properties(scheduled_at, asked_at, scheduled_by_cdp, replayed)
                self._report_transactional_email_send(request, {**usage_properties, **schedule, **outcome})
        if not queued.replayed:
            self._report_first_code_send_after_commit(request, usage_properties.get("addressed_by", "template_id"))
        return Response(
            SendTransactionalEmailResponseSerializer(queued, context={"scheduled": scheduled_at is not None}).data,
            status=status.HTTP_202_ACCEPTED,
        )

    def _require_workflow_editor(self, hog_flow_id: Any) -> None:
        # A project secret API key has no user to check. Its scope limits it to sending and to setting recipient
        # topic preferences.
        if is_authenticated_via_project_secret_api_key(self.request):
            return
        self._require_workflow_property_access()
        require_workflow_editor(self.team_id, hog_flow_id, self.user_access_control)

    def _require_workflow_property_access(self) -> None:
        permission = CDPPropertyAccessPermission()
        if not permission.has_permission(self.request, cast("APIView", self)):
            raise exceptions.PermissionDenied(permission.message)

    def _require_workflow_create(self) -> None:
        if is_authenticated_via_project_secret_api_key(self.request):
            return
        self._require_workflow_property_access()
        if not authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id), action=Action.EDIT
        ):
            raise exceptions.PermissionDenied("You need editor access to workflows to send under a new key.")

    def _report_first_code_send_after_commit(self, request: Any, addressed_by: str) -> None:
        if not self._takes_code_sends() or not isinstance(request.user, ProjectSecretAPIKeyUser):
            return
        key = request.user.project_secret_api_key
        if key.created_by_id is None:
            return
        transaction.on_commit(lambda: self._report_first_code_send(key, addressed_by))

    def _report_first_code_send(self, key: ProjectSecretAPIKey, addressed_by: str) -> None:
        try:
            report_first_code_send(self.team_id, lambda: self._capture_first_code_send(key, addressed_by))
        except Exception as e:
            logger.warning("Failed to capture the first code send", team_id=self.team_id, error=str(e))

    def _capture_first_code_send(self, key: ProjectSecretAPIKey, addressed_by: str) -> bool:
        key_creator = User.objects.filter(created_project_secret_api_keys__id=key.pk).first()
        if key_creator is None:
            return False
        # A key made in an environment sends for its project, and the project holds the claim.
        project = self.team.parent_team or self.team
        queued = posthoganalytics.capture(
            distinct_id=key_creator.distinct_id,
            event=FIRST_CODE_SEND_EVENT,
            properties={"team_id": project.id, "addressed_by": addressed_by},
            groups=groups(self.organization, project),
        )
        return queued is not None

    def _report_transactional_email_send(self, request: Any, properties: dict[str, Any]) -> None:
        self._send_reported = True
        try:
            posthoganalytics.capture(
                distinct_id=request.user.distinct_id,
                event="transactional email api send",
                properties={
                    "source": get_event_source(request),
                    **get_mcp_properties(request),
                    "migrated_from": sanitize_header_value(request.headers.get("X-PostHog-Migrated-From")),
                    "team_id": self.team_id,
                    "auth_method": "project_secret_api_key"
                    if is_authenticated_via_project_secret_api_key(request)
                    else "user",
                    "authorized_by": transactional_email_authorized_by(request, TRANSACTIONAL_EMAIL_SEND_SCOPE),
                    "route": self.transactional_email_route,
                    "has_idempotency_key": request.headers.get("Idempotency-Key") is not None,
                    "client": _sending_client(request.headers),
                    **self._body_properties(request),
                    **self._batch_properties,
                    **properties,
                },
                groups=groups(self.organization, self.team),
            )
        except Exception as e:
            logger.warning("Failed to capture transactional email usage event", error=str(e))


@extend_schema(extensions={"x-swagger-tag": "email_templates"})
@extend_schema_view(
    retrieve=extend_schema(parameters=[TEMPLATE_ID_PARAMETER]),
    update=extend_schema(parameters=[TEMPLATE_ID_PARAMETER]),
    partial_update=extend_schema(parameters=[TEMPLATE_ID_PARAMETER]),
    destroy=extend_schema(parameters=[TEMPLATE_ID_PARAMETER]),
)
class MessageTemplatesViewSet(
    TransactionalEmailSendMixin,
    TeamAndOrgViewSetMixin,
    ForbidDestroyModel,
    viewsets.ModelViewSet,
):
    scope_object = "hog_flow"
    permission_classes = [IsAuthenticated]
    # `design` is a custom write action; list it so programmatic callers (MCP/personal API key) get hog_flow:write
    # checked instead of being rejected as an action with no declared scope.
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "destroy",
        "design",
    ]
    authentication_classes = [ProjectSecretAPIKeyAuthentication]
    # A project secret API key can only send. Template CRUD stays session/personal API key/OAuth only.
    psak_allowed_actions = ["send"]
    transactional_email_send_actions = ("send",)
    transactional_email_route = "template"
    # Access rules on hog_flow name workflow ids, never template ids, so no rule names one template.
    records_have_object_access_rules = False

    serializer_class = MessageTemplateSerializer

    # An email template needs the email send scope and a push template needs `hog_flow:write`, so a key for
    # email can't open push.
    request_dependent_scope_actions = frozenset({"make_transactional"})

    def dangerously_get_required_scopes(self, request: Any, view: Any) -> list[str] | None:
        if self.action != "make_transactional":
            return None
        # Scopes are checked before project membership, so this can't depend on the template. The action checks
        # the scope of the template's own type.
        if scopes_caller_lacks(request, [TRANSACTIONAL_EMAIL_SEND_SCOPE]) and not scopes_caller_lacks(
            request, [PUSH_MAKE_TRANSACTIONAL_SCOPE]
        ):
            return [PUSH_MAKE_TRANSACTIONAL_SCOPE]
        return [TRANSACTIONAL_EMAIL_SEND_SCOPE]

    def _require_send_scope(self, scope: str) -> None:
        held_scopes = get_authenticator_scopes(self.request.successful_authenticator)
        if held_scopes is None or "*" in held_scopes:
            return
        missing_scopes = scopes_missing_after_legacy_fallback(self.request, self, held_scopes, [scope])
        if not missing_scopes:
            return
        # A token type can answer with its own error, such as the policy link a workload token gets.
        authenticator = self.request.successful_authenticator
        insufficient_scope_error = getattr(type(authenticator), "insufficient_scope_error", None)
        if insufficient_scope_error is not None:
            raise insufficient_scope_error(authenticator, self, [scope], missing_scopes)
        raise InsufficientScope([scope])

    def get_throttles(self):
        if self.action == "send":
            return [TransactionalEmailSendThrottle(self.team_id)]
        return super().get_throttles()

    def read_object(self) -> MessageTemplateRow | None:
        # Team scoping happens in the facade lookup, because the view has no queryset to filter.
        # DRF's detail OPTIONS metadata also calls get_object(), so the lookup must live here.
        try:
            # A send never reads the tags, so it skips their queries.
            return get_template(self.team_id, self.kwargs["pk"], with_tags=self.action != "send")
        except MessageTemplateMissing:
            return None

    def _with_creators(
        self, templates: Sequence[MessageTemplateRow] | Sequence[MessageTemplateBasicRow]
    ) -> list[SimpleNamespace]:
        creator_ids = {template.created_by_id for template in templates if template.created_by_id}
        creators = {user.id: user for user in User.objects.filter(id__in=creator_ids)} if creator_ids else {}
        return [
            SimpleNamespace(
                **{field.name: getattr(template, field.name) for field in dataclass_fields(template)}
                | {
                    "has_draft": template.has_draft,
                    "created_by": creators.get(template.created_by_id) if template.created_by_id else None,
                    "message_category": template.message_category_id,
                }
            )
            for template in templates
        ]

    def _serialize(self, template: MessageTemplateRow) -> Any:
        return self.get_serializer(self._with_creators([template])[0]).data

    @validated_request(
        query_serializer=MessageTemplateListQuerySerializer,
        responses={200: OpenApiResponse(response=MessageTemplateSerializer)},
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query = cast(ValidatedRequest, request).validated_query_data
        basic = query["basic"]
        filters = MessageTemplateListFilter(
            transactional=query["transactional"],
            search=query["search"],
            created_by_id=query["created_by"],
            tags=tuple(query["tags"]),
            template_type=query["type"],
        )
        templates: Sequence[MessageTemplateRow] | Sequence[MessageTemplateBasicRow] = (
            list_basic_templates(self.team_id, filters) if basic else list_templates(self.team_id, filters)
        )
        serializer_class = MessageTemplateBasicSerializer if basic else MessageTemplateSerializer
        context = self.get_serializer_context()
        page = self.paginate_queryset(templates)
        if page is not None:
            return self.get_paginated_response(
                serializer_class(self._with_creators(page), many=True, context=context).data
            )
        return Response(serializer_class(self._with_creators(templates), many=True, context=context).data)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(self._serialize(self.get_object()))

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        template = create_template(self.team_id, request.user.id, serializer.validated_data)
        # report_user_action injects source and MCP-client properties from the request, so a create from the
        # visual editor and one from the agent count in the same metric. Capture must never break the request.
        try:
            report_user_action(
                self.request.user,
                "message_template_created",
                {
                    "template_id": str(template.id),
                    "team_id": str(self.team_id),
                    "organization_id": str(self.organization_id),
                },
                team=self.team,
                # Without this the event groups by the person's current organization, which can differ
                # from the route's when they belong to more than one.
                organization=self.organization,
                request=self.request,
            )
        except Exception as e:
            logger.warning("Failed to capture message template usage event", error=str(e))
        data = self._serialize(template)
        return Response(data, status=status.HTTP_201_CREATED, headers=self.get_success_headers(data))

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        partial = kwargs.pop("partial", False)
        template = self.get_object()
        serializer = self.get_serializer(self._with_creators([template])[0], data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        fields = serializer.validated_data
        if fields.keys() == {"draft_content"}:
            # Sends never read the draft, so it skips the sendability check and the workflow sync. It is still an edit
            # of the transactional email, so it needs the same workflow access as a publish.
            if template.transactional_hog_flow_id:
                self._require_workflow_editor(template.transactional_hog_flow_id)
            updated = save_template_draft(self.team_id, template.id, fields["draft_content"])
            self._emit_resource_edited(updated)
            return Response(self._serialize(updated))
        if fields.keys() == {"tags"}:
            # Tags are library metadata. Sends never read them, so a tag edit skips the sendability check
            # and must not write a new version of the template's transactional workflow.
            updated = update_template(self.team_id, template.id, fields)
            self._emit_resource_edited(updated)
            return Response(self._serialize(updated))
        if "content" in fields:
            fields["draft_content"] = None
        # Sends use the workflow's copy, so the template and its new workflow version are saved together,
        # under a row lock that keeps a concurrent make_transactional from slipping in between.
        with transaction.atomic():
            hog_flow_id = lock_transactional_workflow_id(self.team_id, template.id)
            if hog_flow_id:
                self._require_workflow_editor(hog_flow_id)
                try:
                    check_transactional_update(template.id, self.team_id, fields)
                except TransactionalEmailError as e:
                    raise transactional_email_rejected(e) from None
            updated = update_template(self.team_id, template.id, fields)
            if hog_flow_id and not updated.deleted:
                self._sync_transactional_workflow(template.id)
                # The sync unlinks the template when its workflow was deleted.
                updated = get_template(self.team_id, template.id)
        self._emit_resource_edited(updated)
        return Response(self._serialize(updated))

    def _sync_transactional_workflow(self, template_id: Any) -> None:
        # Raising rolls back the template save, so the template and its workflow never disagree.
        try:
            sync_transactional_workflow(self.team_id, template_id, user_id=self._actor_id())
        except TransactionalEmailError as e:
            raise transactional_email_rejected(e) from None

    def _actor_id(self) -> int | None:
        return self.request.user.id if self.request.user.is_authenticated else None

    def _emit_resource_edited(self, instance: MessageTemplateRow) -> None:
        # Realtime "edited elsewhere" signal so an open editor can refresh instead of overwriting a write
        # from another channel (UI/MCP/API). Fires for every channel; the frontend drops its own echo by
        # comparing updated_at. Transient, so no inbox notification. The write is already committed when
        # this runs, so a publish failure must not turn a saved template into an error response.
        try:
            publish_resource_edited(
                team=self.team,
                resource_type="MessageTemplate",
                resource_id=str(instance.id),
                updated_at=instance.updated_at.isoformat(),
                actor_user_id=getattr(self.request.user, "id", None),
                ac_resource_type=self.scope_object,
            )
        except Exception as e:
            logger.warning("Failed to publish message template edited event", error=str(e))

    @extend_schema(
        request=DesignPatchSerializer, responses={200: MessageTemplateSerializer}, parameters=[TEMPLATE_ID_PARAMETER]
    )
    @action(detail=True, methods=["PATCH"])
    def design(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # Surgical design editing: apply a small, id-addressed op list to the stored Unlayer design instead
        # of re-transmitting the whole design JSON. Reads, applies, validates, re-renders, and saves
        # atomically so a rejected batch leaves the template untouched (and concurrent visual-editor saves
        # can't interleave).
        op_serializer = DesignPatchSerializer(data=request.data)
        op_serializer.is_valid(raise_exception=True)
        operations = op_serializer.validated_data["operations"]

        # Authorize + team-scope via the normal lookup, then re-read FOR UPDATE inside the transaction.
        template = self.get_object()

        def apply_operations(content: dict[str, Any]) -> dict[str, Any]:
            email = content.get("email") or {}
            design = email.get("design")
            if not isinstance(design, dict):
                raise serializers.ValidationError(
                    {
                        "design": "This template has no editable design JSON to patch. Set content.email.design "
                        "with a full update first, then use surgical operations."
                    }
                )

            new_design = apply_design_operations(design, operations)
            for warning in validate_design(new_design):
                logger.info("email_template_design_warning", warning=warning, template_id=str(template.id))

            email["design"] = new_design
            # Drop html so the serializer re-renders it from the patched design (its design->html path).
            email.pop("html", None)
            content["email"] = email

            serializer = self.get_serializer(
                self._with_creators([template])[0], data={"content": content}, partial=True
            )
            serializer.is_valid(raise_exception=True)
            return serializer.validated_data["content"]

        with transaction.atomic():
            # Checked under the row lock, so a template made transactional meanwhile is checked too.
            hog_flow_id = lock_transactional_workflow_id(self.team_id, template.id)
            if hog_flow_id:
                self._require_workflow_editor(hog_flow_id)
            locked = edit_template_content(self.team_id, template.id, apply_operations)
            if hog_flow_id:
                self._sync_transactional_workflow(template.id)
                # The sync unlinks the template when its workflow was deleted.
                locked = get_template(self.team_id, template.id)

        self._emit_resource_edited(locked)
        return Response(self._serialize(locked))

    @validated_request(
        SendTransactionalEmailSerializer,
        include_serializer_context=True,
        responses=SEND_RESPONSES,
        summary="Send a transactional email",
        description=(
            "Send one transactional email from this template to one recipient. The template must be made "
            "transactional first. `message_data` fills the template's `{{ variables.* }}` placeholders. "
            "Transactional emails skip opt-outs and frequency caps. Send an `Idempotency-Key` header to retry "
            "safely without sending the email twice. Needs the `transactional_email:write` scope. A key with "
            "`hog_flow:write` also works, but that scope reaches the rest of Workflows too."
        ),
        parameters=[TEMPLATE_ID_PARAMETER, IDEMPOTENCY_KEY_PARAMETER],
    )
    @action(detail=True, methods=["POST"], pagination_class=None, required_scopes=[TRANSACTIONAL_EMAIL_SEND_SCOPE])
    def send(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        self._end_request_validation()
        with transactional_email_stage("template_lookup"):
            template = self.get_object()
        return self._queue_transactional_email(request, template)

    @validated_request(
        MakeTransactionalSerializer,
        responses={
            200: OpenApiResponse(response=MessageTemplateSerializer, description="The transactional template"),
            400: OpenApiResponse(description="The template can't be sent, or there is no verified sender"),
            404: OpenApiResponse(description="Template not found"),
        },
        summary="Make a template transactional",
        description=(
            "Make this template sendable over the transactional email API, or the transactional push API for a push "
            "template. This creates the workflow that sends it, "
            "with its own metrics, run history and versions. This can't be undone: the template stays transactional. "
            "Transactional sends ignore marketing opt-outs. Calling it again on a transactional template changes "
            "nothing. An email template needs `transactional_email:write`, and a push template needs "
            "`hog_flow:write`. A key with `hog_flow:write` also works for an email template, but that scope "
            "reaches the rest of Workflows too. Without `hog_flow:read`, "
            "the response leaves out `content` and `draft_content`."
        ),
        parameters=[TEMPLATE_ID_PARAMETER],
    )
    @action(
        detail=True,
        methods=["POST"],
        pagination_class=None,
        permission_classes=[IsAuthenticated, CDPPropertyAccessPermission],
    )
    def make_transactional(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        template = self.get_object()
        try:
            self._require_send_scope(
                PUSH_MAKE_TRANSACTIONAL_SCOPE if template.type == "push" else TRANSACTIONAL_EMAIL_SEND_SCOPE
            )
        except exceptions.PermissionDenied:
            # Answered like a missing template, so a key for one type can't learn which IDs are templates of the other.
            raise exceptions.NotFound() from None
        expected_type = request.validated_data.get("expected_type")
        if expected_type and template.type != expected_type:
            names = {"email": "an email", "push": "a push"}
            raise exceptions.ValidationError(
                f"This is {names.get(template.type, f'a {template.type}')} template, not {names[expected_type]} template.",
                code="template_type_mismatch",
            )
        if template.type == "push":
            require_transactional_push_api(self.team)
        was_transactional = template.transactional_hog_flow_id is not None
        # Access to one workflow lets a member through the viewset's checks, but this can create a new one, also
        # when the linked workflow was deleted.
        if not authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id), action=Action.EDIT
        ):
            raise exceptions.PermissionDenied("You need editor access to workflows to make a template transactional.")
        try:
            make_transactional(
                self.team_id,
                template.id,
                user_id=self._actor_id(),
                from_integration_id=request.validated_data.get("from_integration_id"),
                template_type=template.type,
                confirmed_digest=request.validated_data.get("confirmed_digest"),
            )
        except TransactionalEmailError as e:
            raise transactional_email_rejected(e) from None
        updated = self.get_object()
        if not was_transactional:
            self._emit_resource_edited(updated)
            try:
                report_user_action(
                    self.request.user,
                    "message template made transactional",
                    {"template_id": str(template.id), "team_id": str(self.team_id)},
                    team=self.team,
                    organization=self.organization,
                    request=self.request,
                )
            except Exception as e:
                logger.warning("Failed to capture message template usage event", error=str(e))
        data = self._serialize(updated)
        # A send-scoped key can't read templates, so converting one must not hand it their content.
        if scopes_caller_lacks(request, ["hog_flow:read"]):
            data.pop("content", None)
            data.pop("draft_content", None)
        return Response(data)


@extend_schema(extensions={"x-swagger-tag": "transactional_email"})
class MessagingSendViewSet(TransactionalEmailSendMixin, TeamAndOrgViewSetMixin, viewsets.ViewSet):
    schema_docs_order = MessagingDocsOrder.SEND
    scope_object = "hog_flow"
    permission_classes = [IsAuthenticated]
    authentication_classes = [ProjectSecretAPIKeyAuthentication]
    psak_allowed_actions = ["email", "push", "push_batch"]
    transactional_email_send_actions: tuple[str, ...] = ("email",)
    transactional_email_route = "send_email"
    # Access rules on hog_flow name workflow ids, never template ids, so no rule names one template.
    records_have_object_access_rules = False

    def get_throttles(self):
        if self.action in ("push", "push_batch"):
            return [TransactionalPushSendThrottle(self.team_id)]
        return [TransactionalEmailSendThrottle(self.team_id)]

    def initial(self, request: Any, *args: Any, **kwargs: Any) -> None:
        # Before authentication, which reads the body to look for a token.
        if self.action == "push_batch" and int(request.META.get("CONTENT_LENGTH") or 0) > PUSH_BATCH_BODY_MAX_BYTES:
            raise push_batch_too_large()
        super().initial(request, *args, **kwargs)

    def read_object(self) -> MessageTemplateRow | None:
        # The `email`, `push` and `push_batch` actions name their template in the request body, not in the URL.
        try:
            template = get_template(self.team_id, self.request.validated_data["template_id"], with_tags=False)
        except MessageTemplateMissing:
            return None
        # A push key must not learn which IDs are email templates, so one answers like a missing template.
        if self.action in ("push", "push_batch") and template.type != "push":
            return None
        return template

    def handle_exception(self, exc: Exception) -> Response:
        response = super().handle_exception(exc)
        if isinstance(response.data, dict):
            response.data = with_code_send_reason(response.data)
        return response

    @validated_request(
        SendEmailSerializer,
        responses=SEND_RESPONSES,
        summary="Send a transactional email",
        description=(
            "Send one transactional email to one recipient. Name a template made transactional in `template_id`, "
            "and `message_data` fills its `{{ variables.* }}` placeholders. Or send content your code rendered with "
            "a `template_key`, a `subject` and `html` or `text`: PostHog sends it as is, and its metrics and run "
            "history group under the key. Transactional emails skip opt-outs and frequency caps. Send an "
            "`Idempotency-Key` header to retry safely without sending the email twice. Needs the "
            "`transactional_email:write` scope. A key with `hog_flow:write` also works, but that scope reaches the "
            "rest of Workflows too."
        ),
        parameters=[IDEMPOTENCY_KEY_PARAMETER],
    )
    @action(detail=False, methods=["POST"], required_scopes=[TRANSACTIONAL_EMAIL_SEND_SCOPE])
    def email(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        self._end_request_validation()
        if "template_key" in request.validated_data:
            return self._send_code_email(request)
        with transactional_email_stage("feature_flag"):
            self._check_scheduled_at(request.validated_data.get("scheduled_at"))
        with transactional_email_stage("template_lookup"):
            template = self.get_object()
        return self._queue_transactional_email(request, template)

    @validated_request(
        SendPushSerializer,
        responses=SEND_PUSH_RESPONSES,
        summary="Send a transactional push notification",
        description=(
            "Send one push notification from a push template made transactional to every device of one person. "
            "`message_data` fills the template's `{{ variables.* }}` placeholders. Transactional push "
            "notifications skip opt-outs and frequency caps. Send an `Idempotency-Key` header to retry safely "
            "without sending the notification twice. Needs the `messaging:write` scope."
        ),
        parameters=[IDEMPOTENCY_KEY_PARAMETER],
    )
    @action(detail=False, methods=["POST"], required_scopes=[TRANSACTIONAL_PUSH_SEND_SCOPE])
    def push(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        require_transactional_push_api(self.team)
        template = self.get_object()
        if template.transactional_hog_flow_id:
            self._require_workflow_editor(template.transactional_hog_flow_id)
        data = request.validated_data
        outcome: dict[str, Any] = {"outcome": "error"}
        try:
            confirmed_digest = data.get("confirmed_digest")
            if confirmed_digest is not None and confirmed_digest != push_digest(template):
                raise TemplateChanged("The push changed after it was reviewed, so it wasn't sent. Check it again.")
            queued = send_transactional_push(
                self.team,
                template,
                distinct_id=data["distinct_id"],
                message_data=data["message_data"],
                idempotency_key=request.headers.get("Idempotency-Key"),
            )
            outcome["outcome"] = "replayed" if queued.replayed else "queued"
        except TransactionalEmailError as e:
            outcome.update({"outcome": "rejected", "error_code": e.code})
            raise TransactionalEmailRejected(e)
        except PushBusy:
            outcome.update({"outcome": "rejected", "error_code": TransactionalPushBusy.default_code})
            raise TransactionalPushBusy() from None
        except DeliveryUnavailable:
            outcome["outcome"] = "unavailable"
            raise TransactionalPushUnavailable() from None
        finally:
            self._report_transactional_push_send(request, template.id, outcome)
        return Response(SendTransactionalPushResponseSerializer(queued).data, status=status.HTTP_202_ACCEPTED)

    @validated_request(
        SendPushBatchSerializer,
        responses=PUSH_BATCH_RESPONSES,
        summary="Send a transactional push notification to a batch of people",
        description=(
            "Send one push notification from a push template made transactional to up to 100 people in one "
            "request. Each person gets their own notification on every device they registered, with its own "
            "`message_id` and `idempotency_key`, the same notification a single send to that person makes. Each "
            "recipient's `message_data` is merged over the shared `message_data`. The response holds one result per "
            "recipient, in the order of the request: a recipient can fail while the others are queued. A refusal of "
            "the whole batch, such as a turned-off workflow or an exhausted quota, answers with an error and no "
            "`results`. Each recipient counts against the send rate limit. Needs the `messaging:write` "
            "scope."
        ),
    )
    @action(detail=False, methods=["POST"], required_scopes=[TRANSACTIONAL_PUSH_SEND_SCOPE])
    def push_batch(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        require_transactional_push_api(self.team)
        try:
            check_push_batch(
                request.validated_data["message_data"],
                [recipient["message_data"] for recipient in request.validated_data["recipients"]],
            )
        except TransactionalEmailError as e:
            raise TransactionalEmailRejected(e) from None
        except BatchTooLarge:
            raise push_batch_too_large() from None
        recipients = push_batch_recipients(request.validated_data)
        template = self.get_object()
        if template.transactional_hog_flow_id:
            self._require_workflow_editor(template.transactional_hog_flow_id)
        # The request already spent one send. The rest are charged only once the caller may send this template.
        throttle = TransactionalPushSendThrottle(self.team_id)
        if len(recipients) > 1 and not throttle.allow_units(request, len(recipients) - 1):
            # A retry also spends the token check_throttles takes, and one second refills at least that.
            raise exceptions.Throttled(wait=(throttle.wait() or 0) + 1)
        batch = {"batch_id": str(uuid4()), "batch_size": len(recipients), "has_idempotency_key": True}
        try:
            results = send_transactional_push_batch(
                self.team, template, recipients, shared_message_data=request.validated_data["message_data"]
            )
        except TransactionalEmailError as e:
            self._report_transactional_push_send(
                request, template.id, {**batch, "outcome": "rejected", "error_code": e.code}
            )
            raise TransactionalEmailRejected(e) from None
        except PushBusy:
            self._report_transactional_push_send(
                request, template.id, {**batch, "outcome": "rejected", "error_code": TransactionalPushBusy.default_code}
            )
            raise TransactionalPushBusy() from None
        except DeliveryUnavailable:
            self._report_transactional_push_send(request, template.id, {**batch, "outcome": "unavailable"})
            raise unconfirmed_push_batch() from None
        for result in results:
            self._report_transactional_push_send(request, template.id, {**batch, **batch_outcome(result)})
        return Response(push_batch_response(results), status=status.HTTP_200_OK)

    def _report_transactional_push_send(self, request: Any, template_id: Any, properties: dict[str, Any]) -> None:
        # report_user_action drops the synthetic user behind a project secret API key, so capture directly.
        try:
            posthoganalytics.capture(
                distinct_id=request.user.distinct_id,
                event="transactional push api send",
                properties={
                    "team_id": self.team_id,
                    "template_id": str(template_id),
                    "auth_method": _push_auth_method(request),
                    "authorized_by": "messaging",
                    "has_idempotency_key": request.headers.get("Idempotency-Key") is not None,
                    **properties,
                },
                groups=groups(self.organization, self.team),
            )
        except Exception as e:
            logger.warning("Failed to capture transactional push usage event", error=str(e))

    def _send_code_email(self, request: Any) -> Response:
        with transactional_email_stage("feature_flag"):
            self._check_scheduled_at(request.validated_data.get("scheduled_at"))
        data = request.validated_data
        self._require_code_email_access(data["template_key"])
        email = code_email(data)
        return self._queue_send(
            request,
            lambda idempotency_key: send_code_email(
                self.team,
                email,
                to=data["to"],
                distinct_id=_distinct_id(data),
                idempotency_key=idempotency_key,
                scheduled_at=data.get("scheduled_at"),
            ),
            usage_properties=code_email_usage_properties(email),
            unavailable=unconfirmed_email_send,
        )

    def _require_code_email_access(self, key: str) -> None:
        with transactional_email_stage("workflow_access"):
            require_code_email_access(
                self.team_id,
                key,
                require_workflow_editor=self._require_workflow_editor,
                require_workflow_create=self._require_workflow_create,
            )


def code_email(data: Mapping[str, Any]) -> CodeEmail:
    return CodeEmail(
        key=data["template_key"],
        subject=data["subject"],
        html=data.get("html", ""),
        text=data.get("text", ""),
        sender=data.get("from"),
        reply_to=tuple(data.get("reply_to", ())),
        tracking=data["tracking"]
        if "tracking" in data
        else EmailTracking(engagement=data.get("capture_engagement", True)),
        sensitive=data.get("sensitive"),
        cc=tuple(data.get("cc") or ()),
        bcc=tuple(data.get("bcc") or ()),
        attachments=tuple(EmailAttachment(**attachment) for attachment in data.get("attachments") or ()),
        headers=tuple((data.get("headers") or {}).items()),
        tags=tuple((data.get("tags") or {}).items()),
    )


def code_email_usage_properties(email: CodeEmail) -> dict[str, Any]:
    return {
        "addressed_by": "template_key",
        "tracking_opens": email.tracking.opens,
        "tracking_clicks": email.tracking.clicks,
        "tracking_engagement": email.tracking.engagement,
    }


def _scheduled_send_properties(
    scheduled_at: datetime | None, asked_at: datetime, scheduled: bool, replayed: bool
) -> dict[str, Any]:
    if scheduled_at is None or not scheduled:
        return {"scheduled": False, "scheduled_lead_bucket": None, "scheduled_lead_hours": None}
    # A replay schedules nothing new, and its lead from now says nothing about the lead the first send had.
    if replayed:
        return {"scheduled": True, "scheduled_lead_bucket": None, "scheduled_lead_hours": None}
    lead = scheduled_at - asked_at
    bucket = "<1h" if lead < timedelta(hours=1) else "<1d" if lead < timedelta(days=1) else "<7d"
    return {"scheduled": True, "scheduled_lead_bucket": bucket, "scheduled_lead_hours": _lead_hours(lead)}


def _lead_hours(lead: timedelta) -> float:
    return lead / timedelta(hours=1)


def _distinct_id(data: Mapping[str, Any]) -> str | None:
    return data.get("distinct_id") or (data.get("identifiers") or {}).get("distinct_id") or None


def _sending_client(headers: Mapping[str, str]) -> str:
    marker = INTEGRATION_MARKER.fullmatch(headers.get("X-PostHog-Integration", ""))
    if marker:
        return marker.group(1)
    product = USER_AGENT_PRODUCT.match(headers.get("User-Agent", ""))
    return product.group(1).lower() if product else "unknown"


# Ordered so a subclass, such as a delegated personal key, matches before its base.
_PUSH_AUTH_METHODS: tuple[tuple[type, str], ...] = (
    (ProjectSecretAPIKeyAuthentication, "project_secret_api_key"),
    (PersonalAPIKeyAuthentication, "personal_api_key"),
    (OAuthAccessTokenAuthentication, "oauth"),
    (WorkloadAccessTokenAuthentication, "workload_token"),
    (SessionAuthentication, "session"),
)


def _push_auth_method(request: Any) -> str:
    authenticator = getattr(request, "successful_authenticator", None)
    return next((name for kind, name in _PUSH_AUTH_METHODS if isinstance(authenticator, kind)), "other")
