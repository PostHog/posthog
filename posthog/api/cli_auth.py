"""
DEPRECATED: posthog-cli only. Do not add new clients to this flow.

New clients, hog included, log in with the OAuth device authorization grant instead
(`/oauth/device-authorization`, see `posthog/api/oauth/device.py`). That grant issues
short-lived OAuth tokens scoped to one project. This flow mints a personal API key that never
expires, and its codes live in the cache, not in the OAuth server. It stays only while PostHog
supports the legacy posthog-cli. Remove it by July 1, 2027: move posthog-cli off this flow, or
stop supporting posthog-cli, before then.

CLI Authentication API, shaped like the device authorization flow (RFC 8628) but not built on
the OAuth server. Users can authenticate without copying/pasting API keys.

Flow:
1. CLI requests device code
2. User opens browser and authorizes
3. CLI polls for completion
4. Returns Personal API Key
"""

import string
import secrets
from datetime import datetime
from typing import cast

from django.utils import timezone

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.accessible_teams import AccessibleTeams, CredentialScopeDenied
from posthog.api.personal_api_key import validate_personal_api_key_scopes
from posthog.auth import SessionAuthentication
from posthog.caching.plain_data_cache import plain_data_cache as cache
from posthog.helpers.impersonation import is_impersonated
from posthog.helpers.two_factor_session import enforce_credential_two_factor
from posthog.models import PersonalAPIKey, Team, User
from posthog.permissions import TimeSensitiveActionPermission
from posthog.personal_api_key_minting import mint_personal_api_key
from posthog.scopes.catalog import translate_renamed_scopes
from posthog.scopes.exposure import UNPRIVILEGED_SCOPES

# Device code lives for 10 minutes
DEVICE_CODE_EXPIRY_SECONDS = 600

# CLI polling interval (5 seconds)
CLI_POLL_INTERVAL_SECONDS = 5

# How long an approved key stays retrievable after the first poll that returns it, so a client
# whose response was lost can poll again. Also the floor when a code is approved just before it expires.
AUTHORIZED_RETRIEVAL_SECONDS = 60

# Scopes granted to CLI
CLI_SCOPES = [
    "event_definition:read",
    "property_definition:read",
    "error_tracking:write",
]


def generate_user_code() -> str:
    """Generate a human-readable code like 'ABCD-1234'"""
    letters = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
    numbers = "".join(secrets.choice(string.digits) for _ in range(4))
    return f"{letters}-{numbers}"


def generate_device_code() -> str:
    """Generate a secure random device code"""
    return secrets.token_urlsafe(32)


def get_device_cache_key(device_code: str) -> str:
    """Get cache key for device code"""
    return f"cli_device:{device_code}"


def get_user_code_cache_key(user_code: str) -> str:
    """Get cache key for user code"""
    return f"cli_user_code:{user_code}"


def remaining_device_code_seconds(device_data: dict) -> int:
    created_at = device_data.get("created_at")
    if not created_at:
        return AUTHORIZED_RETRIEVAL_SECONDS
    elapsed = (timezone.now() - datetime.fromisoformat(created_at)).total_seconds()
    return max(int(DEVICE_CODE_EXPIRY_SECONDS - elapsed), AUTHORIZED_RETRIEVAL_SECONDS)


def get_validation_error_description(error: serializers.ValidationError) -> str:
    detail = error.detail
    if isinstance(detail, list) and detail:
        return str(detail[0])
    return str(detail)


class DeviceCodeResponseSerializer(serializers.Serializer):
    """Response containing device and user codes"""

    device_code = serializers.CharField(help_text="Code for CLI to poll with")
    user_code = serializers.CharField(help_text="Code for user to enter in browser")
    verification_uri = serializers.CharField(help_text="URL for user to visit")
    verification_uri_complete = serializers.CharField(help_text="URL with code pre-filled")
    expires_in = serializers.IntegerField(help_text="Seconds until code expires")
    interval = serializers.IntegerField(help_text="Polling interval in seconds")


class DeviceAuthorizationSerializer(serializers.Serializer):
    """User authorizes the device code"""

    user_code = serializers.CharField(max_length=9, help_text="The user code displayed in CLI")
    project_id = serializers.IntegerField(help_text="The project to authorize CLI access for")
    scopes = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Scopes to grant to the CLI (defaults to CLI_SCOPES)",
    )


class DevicePollSerializer(serializers.Serializer):
    """CLI polls for authorization status"""

    device_code = serializers.CharField(help_text="Device code from initial request")


class DevicePollResponseSerializer(serializers.Serializer):
    """Response to poll request"""

    status = serializers.ChoiceField(choices=["pending", "authorized", "expired"])
    personal_api_key = serializers.CharField(required=False, help_text="The API key (only if authorized)")
    label = serializers.CharField(required=False, help_text="Label of the created key")  # type: ignore[assignment]
    project_id = serializers.CharField(required=False, help_text="The project ID (only if authorized)")
    scopes = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Scopes granted to the created API key (only if authorized)",
    )


@extend_schema(extensions={"x-product": "core"})
class CLIAuthViewSet(viewsets.ViewSet):
    """
    OAuth2 Device Authorization Flow for CLI authentication

    Endpoints:
    - POST /api/cli-auth/device-code/  (no auth required)
    - POST /api/cli-auth/authorize/    (session auth required)
    - POST /api/cli-auth/poll/         (no auth required)
    """

    _ip_restrictions_use_view_scope = True

    def get_permissions(self):
        """Authorize endpoint requires auth, others don't"""
        if getattr(self, "action", None) == "authorize":
            # The key never expires, so minting one needs a recent sign-in.
            return [IsAuthenticated(), TimeSensitiveActionPermission()]
        return [AllowAny()]

    def get_authenticators(self):
        """Only use session auth for browser-based authorization"""
        action = getattr(self, "action", None)

        # Check both action and URL path since action might not be set yet
        if action == "authorize" or (hasattr(self, "request") and "authorize" in self.request.path):
            return [SessionAuthentication()]

        return []

    @extend_schema(request=None, responses={200: DeviceCodeResponseSerializer})
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(methods=["POST"], detail=False, url_path="device-code")
    def device_code(self, request):
        """
        Step 1: CLI requests device code

        Returns device code for polling and user code for browser authorization.
        """
        device_code = generate_device_code()
        user_code = generate_user_code()

        # Store in cache with expiry
        device_cache_key = get_device_cache_key(device_code)
        cache.set(
            device_cache_key,
            {
                "user_code": user_code,
                "status": "pending",
                "created_at": timezone.now().isoformat(),
            },
            timeout=DEVICE_CODE_EXPIRY_SECONDS,
        )

        # Also create reverse lookup (user_code -> device_code) for authorization
        user_code_cache_key = get_user_code_cache_key(user_code)
        cache.set(user_code_cache_key, device_code, timeout=DEVICE_CODE_EXPIRY_SECONDS)

        # Get the base URL for verification
        # In production this would be the actual domain
        base_url = request.build_absolute_uri("/").rstrip("/")

        response_data = {
            "device_code": device_code,
            "user_code": user_code,
            "verification_uri": f"{base_url}/cli/authorize",
            "verification_uri_complete": f"{base_url}/cli/authorize?code={user_code}",
            "expires_in": DEVICE_CODE_EXPIRY_SECONDS,
            "interval": CLI_POLL_INTERVAL_SECONDS,
        }

        serializer = DeviceCodeResponseSerializer(response_data)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=DeviceAuthorizationSerializer)
    @action(methods=["POST"], detail=False, url_path="authorize")
    def authorize(self, request: Request) -> Response:
        """
        Step 2: User authorizes in browser

        Requires authenticated session. Creates a Personal API Key and marks
        the device code as authorized.
        """
        # The key never expires and outlives the session, so staff must not mint one as the user.
        if is_impersonated(request):
            return Response(
                {"error": "access_denied", "error_description": "You can't authorize the CLI while impersonating."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = DeviceAuthorizationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user_code = serializer.validated_data["user_code"]
        project_id = serializer.validated_data["project_id"]
        scopes = translate_renamed_scopes(serializer.validated_data.get("scopes", CLI_SCOPES))
        user = cast(User, request.user)

        # Validate that at least one scope is provided
        if not scopes:
            return Response(
                {"error": "invalid_request", "error_description": "At least one scope is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validate_personal_api_key_scopes(scopes, user, allowed_scopes=UNPRIVILEGED_SCOPES)
        except serializers.ValidationError as error:
            return Response(
                {"error": "invalid_scope", "error_description": get_validation_error_description(error)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Look up device code from user code
        user_code_cache_key = get_user_code_cache_key(user_code)
        device_code = cache.get(user_code_cache_key)
        if not device_code:
            return Response(
                {"error": "invalid_code", "error_description": "User code not found or expired"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Get device code data
        device_cache_key = get_device_cache_key(device_code)
        device_data = cache.get(device_cache_key)
        if not device_data:
            return Response(
                {"error": "expired", "error_description": "Device code expired"}, status=status.HTTP_400_BAD_REQUEST
            )

        # Prevent duplicate authorization (race condition)
        if device_data.get("status") == "authorized":
            return Response(
                {"error": "already_authorized", "error_description": "This code has already been authorized"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            team = Team.objects.get(id=project_id)
        except Team.DoesNotExist:
            return Response(
                {"error": "invalid_project", "error_description": "Project not found"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            teams = AccessibleTeams.for_request(request, [team.id])
        except CredentialScopeDenied:
            return Response(
                {"error": "access_denied", "error_description": "You do not have access to this project"},
                status=status.HTTP_403_FORBIDDEN,
            )
        enforce_credential_two_factor(request, None, [team.id])

        # Label max length is 40 chars, so truncate if needed
        timestamp = timezone.now().strftime("%Y-%m-%d %H:%M")
        max_team_name_len = 40 - len("CLI - ") - len(f" - {timestamp}")
        team_name_truncated = team.name[:max_team_name_len] if len(team.name) > max_team_name_len else team.name
        label = f"CLI - {team_name_truncated} - {timestamp}"

        had_prior_pat = PersonalAPIKey.objects.filter(user=user).exists()

        minted = mint_personal_api_key(user, label=label, scopes=scopes, teams=teams)

        # User explicitly authorized this CLI via SessionAuthentication (see
        # CLIAuthViewSet.get_authenticators - authorize is session-only). If they
        # had no prior PATs, treat the CLI key as already-acknowledged so the
        # review interstitial doesn't fire for the key they just minted. Skip
        # when prior PATs exist - those may be partner-issued and still warrant
        # the review.
        if not had_prior_pat and user.credentials_reviewed_at is None:
            user.credentials_reviewed_at = timezone.now()
            user.save(update_fields=["credentials_reviewed_at"])

        # Mark device as authorized and store the API key
        device_data["status"] = "authorized"
        device_data["personal_api_key"] = minted.value
        device_data["label"] = label
        device_data["project_id"] = str(project_id)
        device_data["scopes"] = scopes
        device_data["authorized_at"] = timezone.now().isoformat()
        device_data["user_id"] = user.id

        # A client can resume polling long after the person approves, so the key stays until the
        # code expires.
        cache.set(device_cache_key, device_data, timeout=remaining_device_code_seconds(device_data))

        return Response(
            {
                "status": "success",
                "label": label,
                "mask_value": minted.key.mask_value,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=DevicePollSerializer, responses={200: DevicePollResponseSerializer})
    @action(methods=["POST"], detail=False, url_path="poll")
    def poll(self, request):
        """
        Step 3: CLI polls for authorization status

        Returns:
        - 202: Still pending (keep polling)
        - 200: Authorized (includes API key)
        - 400: Expired or invalid
        """
        serializer = DevicePollSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        device_code = serializer.validated_data["device_code"]

        # Look up device code
        device_cache_key = get_device_cache_key(device_code)
        device_data = cache.get(device_cache_key)

        if not device_data:
            return Response(
                {"status": "expired", "error": "expired_token", "error_description": "Device code expired"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if device_data["status"] == "pending":
            # Still waiting for authorization
            return Response(
                {"status": "pending"},
                status=status.HTTP_202_ACCEPTED,  # Indicates to keep polling
            )

        if device_data["status"] == "authorized":
            # Success! Return the API key
            response_data = {
                "status": "authorized",
                "personal_api_key": device_data["personal_api_key"],
                "label": device_data["label"],
                "project_id": device_data["project_id"],
                "scopes": device_data.get("scopes", []),
            }

            if "retrieved_at" not in device_data:
                device_data["retrieved_at"] = timezone.now().isoformat()
                cache.set(device_cache_key, device_data, timeout=AUTHORIZED_RETRIEVAL_SECONDS)
                cache.delete(get_user_code_cache_key(device_data["user_code"]))

            response_serializer = DevicePollResponseSerializer(response_data)
            return Response(response_serializer.data, status=status.HTTP_200_OK)

        # Unknown status
        return Response(
            {"error": "invalid_request", "error_description": "Invalid device code status"},
            status=status.HTTP_400_BAD_REQUEST,
        )
