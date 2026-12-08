"""Serializers for Conversations API."""

from typing import Any
from urllib.parse import urlparse

from django.core.files.uploadedfile import UploadedFile

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from posthog.api.utils import on_permitted_recording_domain
from posthog.models import Team
from posthog.security.url_validation import has_ambiguous_authority

from products.conversations.backend.models import TicketAssignment
from products.conversations.backend.models.constants import Status
from products.conversations.backend.services.widget_attachments import (
    WIDGET_ATTACHMENT_MAX_BYTES,
    WIDGET_MAX_ATTACHMENTS_PER_MESSAGE,
)


class TicketAssignmentSerializer(serializers.ModelSerializer):
    """Serializer for ticket assignment (user or role)."""

    id = serializers.SerializerMethodField()
    type = serializers.SerializerMethodField()
    user = serializers.SerializerMethodField()
    role = serializers.SerializerMethodField()

    class Meta:
        model = TicketAssignment
        fields = ["id", "type", "user", "role"]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_id(self, obj):
        return obj.user_id if obj.user_id else str(obj.role_id) if obj.role_id else None

    @extend_schema_field(serializers.CharField())
    def get_type(self, obj):
        return "role" if obj.role_id else "user"

    @extend_schema_field(serializers.DictField(child=serializers.CharField(), allow_null=True))
    def get_user(self, obj):
        if obj.user_id and obj.user:
            return {"email": obj.user.email}
        return None

    @extend_schema_field(serializers.DictField(child=serializers.CharField(), allow_null=True))
    def get_role(self, obj):
        if obj.role_id and obj.role:
            return {"name": obj.role.name}
        return None


class WidgetAuthSerializer(serializers.Serializer):
    """Shared auth fields: request must carry widget_session_id or HMAC identity fields."""

    widget_session_id = serializers.UUIDField(required=False, help_text="Random UUID for access control")
    identity_distinct_id = serializers.CharField(
        required=False, max_length=400, help_text="Verified distinct_id (requires identity_hash)"
    )
    # Hex charset enforced here, not just the length: hmac.compare_digest raises TypeError
    # on non-ASCII str, which would surface as a 500 instead of a rejected request.
    identity_hash = serializers.RegexField(
        r"^[0-9a-f]{64}$",
        required=False,
        help_text="HMAC-SHA256 of identity_distinct_id using the team's signing secret",
    )
    # EmailField bounds the value before SQL matching. The hash binds its identity and expiry.
    identity_email = serializers.EmailField(
        required=False,
        max_length=254,
        help_text="Verified email claim (requires identity_hash_email)",
    )
    identity_hash_email = serializers.RegexField(
        r"^[0-9a-f]{64}$",
        required=False,
        help_text="HMAC-SHA256 email claim bound to identity_distinct_id and identity_exp_email",
    )
    identity_exp_email = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Unix timestamp when the signed email claim expires",
    )

    def validate(self, data):
        has_session = "widget_session_id" in data
        has_identity = "identity_distinct_id" in data and "identity_hash" in data
        if not has_session and not has_identity:
            raise serializers.ValidationError(
                "Either widget_session_id or both identity_distinct_id and identity_hash are required"
            )
        has_email = "identity_email" in data
        has_email_hash = "identity_hash_email" in data
        has_email_expiry = "identity_exp_email" in data
        if has_email != has_email_hash:
            raise serializers.ValidationError("Send identity_email and identity_hash_email together.")
        if has_email_expiry and (not has_email or not has_identity):
            raise serializers.ValidationError("Send identity_exp_email with the email claim and base identity fields.")
        return data


def _sanitize_context(
    value: dict[str, Any],
    *,
    max_entries: int,
    max_key_length: int,
    max_value_length: int,
    coerce_to_string: bool = False,
) -> dict[str, Any]:
    """Bound widget-attached context by truncating and skipping rather than raising.

    The widget attaches this context itself, so the person filing a ticket can't shorten the
    page URL it captured: a validation error here costs them the ticket rather than prompting
    them to fix anything. Over-long values are therefore sliced to the cap, matching how
    posthog-js handles over-long string properties, and unusable keys and excess entries are
    skipped for the same reason.

    Entries past max_entries are skipped in iteration order, so a client sending more than
    that keeps whichever entries it serialized first.
    """
    sanitized: dict[str, Any] = {}
    for key, val in value.items():
        if len(sanitized) >= max_entries:
            break

        if not isinstance(key, str) or len(key) > max_key_length:
            continue

        # Simple types only for MVP
        if not isinstance(val, str | int | float | bool | type(None)):
            continue

        if coerce_to_string and val is not None:
            val = str(val)

        if isinstance(val, str):
            val = val[:max_value_length]

        sanitized[key] = val

    return sanitized


class WidgetMessageSerializer(WidgetAuthSerializer):
    """Serializer for incoming widget messages."""

    distinct_id = serializers.CharField(required=False, max_length=400, help_text="PostHog distinct_id")
    message = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=10000,
        help_text="Message content. Optional when the message has attachments.",
    )
    attachment_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=WIDGET_MAX_ATTACHMENTS_PER_MESSAGE,
        help_text="IDs of files uploaded to the widget attachments endpoint by this same session or identity. "
        "Each ID can go on one message only.",
    )
    traits = serializers.DictField(required=False, default=dict, help_text="Customer traits")
    session_id = serializers.CharField(required=False, max_length=64, allow_null=True, help_text="PostHog session ID")
    session_context = serializers.DictField(
        required=False, default=dict, help_text="Session context (replay URL, current URL, etc.)"
    )

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        data = super().validate(data)
        has_session = "widget_session_id" in data
        has_identity = "identity_distinct_id" in data and "identity_hash" in data
        if has_identity and "distinct_id" not in data:
            data["distinct_id"] = data["identity_distinct_id"]
        elif has_session and not has_identity and "distinct_id" not in data:
            raise serializers.ValidationError("distinct_id is required when using widget_session_id")
        if not data.get("message") and not data.get("attachment_ids"):
            raise serializers.ValidationError({"message": "Message content is required"})
        return data

    def validate_message(self, value: str) -> str:
        return value.strip()

    def validate_attachment_ids(self, value: list[Any]) -> list[str]:
        attachment_ids = [str(attachment_id) for attachment_id in value]
        if len(set(attachment_ids)) != len(attachment_ids):
            raise serializers.ValidationError("Each attachment ID can appear only once.")
        return attachment_ids

    def validate_traits(self, value: dict[str, Any]) -> dict[str, Any]:
        return _sanitize_context(
            value,
            max_entries=50,
            max_key_length=200,
            max_value_length=500,
            coerce_to_string=True,
        )

    def validate_session_context(self, value: dict[str, Any]) -> dict[str, Any]:
        return _sanitize_context(
            value,
            max_entries=20,
            max_key_length=100,
            max_value_length=2000,  # URLs can be long
        )


class WidgetAttachmentUploadSerializer(WidgetAuthSerializer):
    """Serializer for a file a customer uploads before sending it on a message."""

    file = serializers.FileField(allow_empty_file=False, help_text="The file to attach. An image or a PDF.")

    def validate_file(self, value: UploadedFile) -> UploadedFile:
        if value.size is not None and value.size > WIDGET_ATTACHMENT_MAX_BYTES:
            raise serializers.ValidationError(
                f"Attachments must be under {WIDGET_ATTACHMENT_MAX_BYTES // (1024 * 1024)} MiB.",
                code="file_too_large",
            )
        return value


class WidgetAttachmentSerializer(serializers.Serializer):
    """An uploaded file that waits for a message. It has no URL, because the file is not served yet."""

    id = serializers.CharField(help_text="ID to send in a message's attachment_ids. It expires after one hour.")
    name = serializers.CharField(help_text="File name with unsafe characters removed.")
    content_type = serializers.CharField(help_text="Content type read from the file's bytes.")
    size = serializers.IntegerField(help_text="File size in bytes.")


class WidgetMessagesQuerySerializer(WidgetAuthSerializer):
    """Serializer for fetching messages from a ticket."""

    after = serializers.DateTimeField(required=False, allow_null=True)
    limit = serializers.IntegerField(required=False, default=500, min_value=1, max_value=500)


WIDGET_TICKETS_DEFAULT_LIMIT = 100


class WidgetTicketsQuerySerializer(WidgetAuthSerializer):
    """Serializer for fetching tickets for a widget session."""

    status = serializers.ChoiceField(
        choices=[s.value for s in Status],
        required=False,
        allow_null=True,
        help_text="Filter by ticket status",
    )
    limit = serializers.IntegerField(required=False, default=WIDGET_TICKETS_DEFAULT_LIMIT, min_value=1, max_value=500)
    offset = serializers.IntegerField(required=False, default=0, min_value=0)


class WidgetMarkReadSerializer(WidgetAuthSerializer):
    """Serializer for marking a ticket as read."""

    pass


def validate_origin(request, team: Team) -> bool:
    """
    Validate request origin to prevent token reuse on unauthorized domains.
    Checks against team.conversations_settings.widget_domains if configured.
    Empty list = allow all domains.
    """
    settings = team.conversations_settings or {}
    domains = settings.get("widget_domains") or []

    if not domains:
        return True

    return on_permitted_recording_domain(domains, request._request)


def validate_url_domain(url: str, team: Team) -> bool:
    """
    Validate that a URL's domain is in the team's widget_domains allowlist.

    Fails closed: if no allowlist is configured, returns False. This prevents an
    attacker with the public widget token from injecting an attacker-controlled
    request_url in the restore flow and having the live token emailed to it.
    """
    settings = team.conversations_settings or {}
    domains = settings.get("widget_domains") or []

    if not domains:
        return False

    # The restore link is emailed with this authority intact, so it has to be unambiguous
    # rather than merely parseable.
    if has_ambiguous_authority(url):
        return False

    parsed = urlparse(url)
    url_host = (parsed.hostname or parsed.netloc).lower()
    if not url_host:
        return False

    for domain in domains:
        domain = domain.lower().strip()
        # Accept either bare hostnames ("example.com") or full URLs
        # ("https://example.com") for consistency with validate_origin.
        if "://" in domain:
            domain = urlparse(domain).hostname or ""
        if domain.startswith("*."):
            # Wildcard: *.example.com matches sub.example.com and example.com
            base = domain[2:]
            if url_host == base or url_host.endswith("." + base):
                return True
        elif domain and url_host == domain:
            return True

    return False


def validate_url_matches_request_origin(request, url: str) -> bool:
    """
    Require `url`'s host to equal the request's Origin (or Referer) host.

    The Origin/Referer header is browser-attested and cannot be forged cross-site,
    so this binds caller-supplied URLs (e.g. the restore request_url) to the page
    that actually issued the request. Defense-in-depth on top of widget_domains:
    even if the allowlist is permissive, an attacker embedding the widget on their
    own page can't smuggle another allowed domain into request_url.

    Compares hostnames (not netlocs) so port and userinfo segments don't matter
    and can't be used to smuggle a different destination via
    `https://victim.com@attacker.example`-style URLs.
    """

    origin = request.headers.get("Origin") or request.headers.get("Referer") or ""

    if has_ambiguous_authority(url):
        return False

    parsed_url = urlparse(url)

    # Restrict request_url scheme — exotic schemes (javascript:, data:, file:) have
    # no business in an emailed restore link.
    if parsed_url.scheme not in ("http", "https"):
        return False

    origin_host = (urlparse(origin).hostname or "").lower()
    url_host = (parsed_url.hostname or "").lower()
    if not origin_host or not url_host:
        return False
    return origin_host == url_host
