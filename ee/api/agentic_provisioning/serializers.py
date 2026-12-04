"""Request serializers for the agentic provisioning endpoints.

Error codes, messages, and check order are part of the partner wire contract
(documented at posthog.com/docs/integrate/provisioning), not DRF's default
error shape, so validators raise :class:`ProvisioningError` (rendered by the
view in its envelope) instead of DRF ``ValidationError``.
"""

from __future__ import annotations

from typing import Any, cast

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from rest_framework import serializers

from posthog.api.oauth.client_assertion import CLIENT_ASSERTION_TYPE_JWT_BEARER
from posthog.models.team.team import Team
from posthog.scopes.catalog import translate_renamed_scopes

from ee.api.agentic_provisioning.analytics import capture_provisioning_event
from ee.api.agentic_provisioning.credentials import validate_label_prefix
from ee.api.agentic_provisioning.exceptions import ProvisioningError

PROJECT_NAME_MAX_LENGTH: int = cast(int, Team._meta.get_field("name").max_length)
INVALID_PROJECT_NAME_MESSAGE = f"project_name must be a string of 1 to {PROJECT_NAME_MAX_LENGTH} characters"


def first_error_message(errors: Any) -> str:
    """Flatten DRF field errors into a single wire-compatible message."""
    if isinstance(errors, dict):
        for field, messages in errors.items():
            nested = first_error_message(messages)
            return f"{field}: {nested}" if nested else str(field)
    if isinstance(errors, list) and errors:
        return first_error_message(errors[0])
    return str(errors)


class AccountRequestSerializer(serializers.Serializer):
    """POST /provisioning/account_requests body."""

    # Optional fields carry allow_null=True: an explicit null is treated the
    # same as an omitted field (coerced to the declared default in validate)
    # rather than rejected with a 400.
    id = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        help_text="Partner-side account request id, echoed back for idempotency.",
    )
    email = serializers.EmailField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        max_length=254,
        help_text="Email of the account to create or link. Required. An ASCII domain is stored in lowercase.",
    )
    name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default="", help_text="Display name of the end user."
    )
    scopes = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
        default=list,
        help_text="OAuth scopes requested for the eventual access token. Defaults to the app's grantable set.",
    )
    expires_at = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        help_text="ISO-8601 expiry of the account request; expired requests are rejected.",
    )
    configuration = serializers.JSONField(
        required=False,
        allow_null=True,
        default=dict,
        help_text=(
            "Partner configuration: region (US/EU), organization_name, and test_organization (true or false). "
            "test_organization marks a new user's organization as a test organization, which PostHog never bills "
            "to the partner. It needs a capability that PostHog staff grant. A request that sets it for an email "
            "address with an existing account gets a 400."
        ),
    )
    code_challenge = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        help_text="PKCE code challenge (S256, base64url).",
    )
    code_challenge_method = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="S256",
        help_text="PKCE challenge method; only S256 is supported.",
    )

    def validate_email(self, value: str | None) -> str | None:
        # Radar matches the domain as sent, so an uppercase domain must not present a blocked
        # domain in a form Radar does not match. A non-ASCII domain stays as given, because
        # account lookups fold only A-Z case and an encoded form would not match the stored email.
        if not value:
            return value
        local_part, _, domain = value.rpartition("@")
        return f"{local_part}@{domain.lower()}" if domain.isascii() else value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # Treat explicit null on optional fields as absent, so downstream code
        # sees the declared default rather than None.
        attrs["id"] = attrs.get("id") or ""
        attrs["scopes"] = translate_renamed_scopes(attrs.get("scopes") or [])
        attrs["code_challenge"] = attrs.get("code_challenge") or ""
        attrs["code_challenge_method"] = attrs.get("code_challenge_method") or "S256"

        if not attrs.get("email"):
            capture_provisioning_event("account_request", "error", error_code="missing_email")
            raise ProvisioningError("invalid_request", "email is required")

        expires_at_str = attrs.get("expires_at") or ""
        if expires_at_str:
            # parse_datetime returns None for non-ISO-8601 input but raises
            # ValueError for well-formed yet invalid values (e.g. month 13);
            # both count as unparseable and are ignored, matching the historic
            # "reject only when parseable and in the past" behavior.
            try:
                expires_at = parse_datetime(expires_at_str)
            except ValueError:
                expires_at = None
            if expires_at and expires_at < timezone.now():
                capture_provisioning_event("account_request", "error", error_code="expired")
                raise ProvisioningError("expired", "Account request has expired")

        if not isinstance(attrs.get("configuration"), dict):
            attrs["configuration"] = {}

        test_organization = attrs["configuration"].get("test_organization")
        if test_organization is not None and not isinstance(test_organization, bool):
            raise serializers.ValidationError({"configuration": "test_organization must be true or false"})

        return attrs


class ResourceCreateSerializer(serializers.Serializer):
    """POST /provisioning/resources body."""

    project_id = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        help_text="Partner-side project id; idempotency key for the provisioned project.",
    )
    configuration = serializers.JSONField(
        required=False, allow_null=True, default=dict, help_text="Partner configuration: project_name."
    )
    label_prefix = serializers.JSONField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Optional prefix for the label of the provisioned personal API key (max 25 chars).",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        try:
            attrs["label_prefix"] = validate_label_prefix(attrs.get("label_prefix"))
        except ProvisioningError:
            capture_provisioning_event(
                "resource_created", "error", partner=self.context.get("partner"), error_code="invalid_label_prefix"
            )
            raise

        attrs["project_id"] = attrs.get("project_id") or ""
        if not isinstance(attrs.get("configuration"), dict):
            attrs["configuration"] = {}

        project_name = attrs["configuration"].get("project_name")
        # Postgres cannot store a NUL character in a text column.
        if "project_name" in attrs["configuration"] and (
            not isinstance(project_name, str)
            or not 0 < len(project_name) <= PROJECT_NAME_MAX_LENGTH
            or "\x00" in project_name
        ):
            raise serializers.ValidationError({"configuration": INVALID_PROJECT_NAME_MESSAGE})

        return attrs


class RotateCredentialsSerializer(serializers.Serializer):
    """POST /provisioning/resources/:id/rotate_credentials body."""

    label_prefix = serializers.JSONField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Optional prefix for the label of the re-issued personal API key (max 25 chars).",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        try:
            attrs["label_prefix"] = validate_label_prefix(attrs.get("label_prefix"))
        except ProvisioningError as exc:
            capture_provisioning_event("credential_rotation", "error", error_code="invalid_label_prefix")
            exc.resource_id = self.context.get("resource_id", "")
            raise

        return attrs


class DeepLinkSerializer(serializers.Serializer):
    """POST /provisioning/deep_links body."""

    purpose = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="dashboard",
        help_text="Free-form label retained for analytics (e.g. dashboard).",
    )
    path = serializers.JSONField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Relative in-app path the user lands on after login; must start with a single '/'.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs["purpose"] = attrs.get("purpose") or "dashboard"
        return attrs


class ClientRegistrationSerializer(serializers.Serializer):
    """POST /provisioning/client_registration body."""

    client_id = serializers.CharField(
        help_text=(
            "The client_id to register and diagnose. For a CIMD client this is the https URL of "
            "its own metadata document, which is what gets fetched."
        ),
    )
    client_assertion = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        help_text=(
            "Optional private_key_jwt assertion to verify end to end, so a partner can confirm "
            "its signing setup before relying on it. Verifying consumes the assertion's jti, so "
            "send one minted for this check rather than reusing it afterwards."
        ),
    )
    client_assertion_type = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        help_text=("Must be urn:ietf:params:oauth:client-assertion-type:jwt-bearer when client_assertion is sent."),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs["client_assertion"] = attrs.get("client_assertion") or ""
        attrs["client_assertion_type"] = attrs.get("client_assertion_type") or ""
        if attrs["client_assertion"] and attrs["client_assertion_type"] != CLIENT_ASSERTION_TYPE_JWT_BEARER:
            raise ProvisioningError(
                "invalid_request",
                f"client_assertion_type must be {CLIENT_ASSERTION_TYPE_JWT_BEARER}",
            )
        return attrs
