import json
import urllib.parse
from typing import Any, cast

import requests
import structlog
from rest_framework import serializers, status, viewsets
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.egress.vercel import vercel_request
from posthog.exceptions_capture import capture_exception
from posthog.models.organization_integration import OrganizationIntegration

from ee.api.authentication import BillingServiceAuthentication, BillingServiceUser
from ee.api.vercel.vercel_region_proxy_mixin import invalidate_installation_cache
from ee.vercel.client import InstallationTokenError, get_installation_access_token
from ee.vercel.integration import PENDING_FINALIZATION_CONFIG_KEY

logger = structlog.get_logger(__name__)

FINALIZE_INSTALLATION_PATH = "/billing/finalize"

ALLOWED_VERCEL_PATHS = frozenset(
    [
        "/billing",
        "/billing/invoices",
        "/billing/usage",
        FINALIZE_INSTALLATION_PATH,
    ]
)

INSTALLATION_GONE_STATUS_CODES = frozenset({401, 403, 404, 410})


class InstallationGoneError(Exception):
    pass


def is_installation_gone(error: InstallationTokenError) -> bool:
    # Vercel refuses the grant once it has finalized or removed the installation. Other refusals, such as a
    # wrong client secret, come from our configuration and say nothing about the installation.
    return not error.is_transient and error.code == "invalid_grant"


def installation_gone_response() -> Response:
    return Response({"error": "Vercel installation is finalized"}, status=status.HTTP_410_GONE)


ALLOWED_VERCEL_PATH_PREFIXES = (
    "/billing/invoices/",  # GET /billing/invoices/{invoiceId}
)

VERCEL_API_BASE_URL = "https://api.vercel.com"
REQUEST_TIMEOUT_SECONDS = 30


class VercelProxyRequestSerializer(serializers.Serializer):
    path = serializers.CharField(help_text="The Vercel API path to call (e.g., '/billing/invoices')")
    method = serializers.ChoiceField(
        choices=["GET", "POST", "PUT", "PATCH", "DELETE"],
        help_text="HTTP method to use",
    )
    body = serializers.JSONField(required=False, default=dict, help_text="Request body to send to Vercel")

    def validate_path(self, value: str) -> str:
        normalized = urllib.parse.unquote(value)

        if not normalized.startswith("/"):
            raise serializers.ValidationError("Path must start with '/'")

        if ".." in normalized:
            raise serializers.ValidationError("Path traversal not allowed")

        is_allowed = normalized in ALLOWED_VERCEL_PATHS or any(
            normalized.startswith(prefix) for prefix in ALLOWED_VERCEL_PATH_PREFIXES
        )
        if not is_allowed:
            raise serializers.ValidationError(
                f"Path '{normalized}' is not in the allowlist of permitted Vercel API paths"
            )

        return normalized


def proxy_endpoint_label(path: str) -> str:
    if path in ALLOWED_VERCEL_PATHS:
        return f"/v1/installations/{{id}}{path}"
    # The billing service chooses the path after an allowlisted prefix, so only the prefix goes into the label.
    prefix = next((prefix for prefix in ALLOWED_VERCEL_PATH_PREFIXES if path.startswith(prefix)), "/")
    return f"/v1/installations/{{id}}{prefix}{{id}}/*"


def forward_to_vercel(config_id: str, access_token: str, path: str, method: str, body: dict) -> requests.Response:
    url = f"{VERCEL_API_BASE_URL}/v1/installations/{config_id}{path}"

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    return vercel_request(
        method,
        url,
        source="billing_proxy",
        installation_id=config_id,
        endpoint=proxy_endpoint_label(path),
        headers=headers,
        data=json.dumps(body) if body else None,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )


class VercelProxyViewSet(viewsets.ViewSet):
    """
    Proxy endpoint for the billing service to call Vercel APIs.

    The billing service sends requests here with the Vercel API path and body.
    PostHog validates the JWT, looks up the Vercel token from OrganizationIntegration,
    and forwards the request to Vercel.

    """

    authentication_classes = [BillingServiceAuthentication]
    permission_classes = [AllowAny]

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = VercelProxyRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        path = serializer.validated_data["path"]
        method = serializer.validated_data["method"]
        body = serializer.validated_data.get("body", {})

        user = cast(BillingServiceUser, request.user)
        organization_id = user.organization_id

        integration = self._get_integration(organization_id)
        if not integration:
            return Response(
                {"error": "No Vercel integration found for this organization"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if path == FINALIZE_INSTALLATION_PATH:
            return self._finalize_installation(integration, organization_id)

        try:
            access_token = self._get_access_token(integration, organization_id)
        except InstallationGoneError:
            return installation_gone_response()
        if not access_token:
            return Response(
                {"error": "Failed to retrieve Vercel credentials"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return self._call_vercel(integration.integration_id, access_token, path, method, body)

    def _finalize_installation(self, integration: OrganizationIntegration, organization_id: str) -> Response:
        """Tell Vercel billing has sent the uninstall's last invoice, then delete the installation.

        Only an installation an uninstall left pending can be finalized. Vercel removes it once finalized and its
        tokens stop working, so it's deleted here too, including when Vercel already finalized it, for example
        after its 24-hour wait. Either way billing gets 204 or 410, never Vercel's own 401 or 403, which billing
        could not tell apart from a failed proxy login.
        """
        if not integration.config.get(PENDING_FINALIZATION_CONFIG_KEY):
            return Response({"error": "No uninstall is waiting to be finalized"}, status=status.HTTP_409_CONFLICT)
        config_id = integration.integration_id
        try:
            access_token = self._get_access_token(integration, organization_id)
        except InstallationGoneError:
            response = installation_gone_response()
        else:
            if not access_token:
                return Response(
                    {"error": "Failed to retrieve Vercel credentials"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            response = self._call_vercel(config_id, access_token, FINALIZE_INSTALLATION_PATH, "POST", {})
            if response.status_code in INSTALLATION_GONE_STATUS_CODES:
                response = installation_gone_response()
            elif not status.is_success(response.status_code):
                return response

        logger.info("Vercel installation finalized", organization_id=organization_id, config_id=config_id)
        integration.delete()
        if config_id:
            invalidate_installation_cache(config_id)
        return response

    def _get_integration(self, organization_id: str) -> OrganizationIntegration | None:
        try:
            integration = OrganizationIntegration.objects.get(
                organization_id=organization_id,
                kind=OrganizationIntegration.OrganizationIntegrationKind.VERCEL,
            )
            if not integration.integration_id:
                capture_exception(
                    ValueError("Vercel integration missing integration_id"),
                    {"organization_id": organization_id},
                )
                logger.error("Vercel integration missing integration_id", organization_id=organization_id)
                return None
            return integration
        except OrganizationIntegration.DoesNotExist:
            logger.warning("Vercel integration not found locally", organization_id=organization_id)
            return None

    def _get_access_token(self, integration: OrganizationIntegration, organization_id: str) -> str | None:
        if not integration.integration_id:
            return None
        try:
            return get_installation_access_token(integration.integration_id)
        except InstallationTokenError as e:
            if is_installation_gone(e):
                raise InstallationGoneError from e
            capture_exception(e, {"organization_id": organization_id, "config_id": integration.integration_id})
            logger.exception(
                "Failed to get Vercel access token",
                organization_id=organization_id,
                config_id=integration.integration_id,
            )
            return None

    def _call_vercel(self, config_id: str | None, access_token: str, path: str, method: str, body: dict) -> Response:
        if not config_id:
            capture_exception(ValueError("Vercel integration has no config_id"), {"path": path, "method": method})
            logger.error("Vercel integration missing config_id")
            return Response(
                {"error": "Invalid Vercel integration configuration"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        logger.info("Vercel API proxy request", config_id=config_id, path=path, method=method)

        try:
            vercel_response = forward_to_vercel(
                config_id=config_id,
                access_token=access_token,
                path=path,
                method=method,
                body=body,
            )
        except requests.RequestException as e:
            capture_exception(e, {"config_id": config_id, "path": path, "method": method})
            logger.exception("Vercel API proxy request failed", config_id=config_id, path=path)
            return Response(
                {"error": "Failed to reach Vercel API"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        self._log_vercel_response(vercel_response, config_id, path)

        if vercel_response.status_code == status.HTTP_204_NO_CONTENT:
            return Response(status=status.HTTP_204_NO_CONTENT)

        try:
            response_data = vercel_response.json()
        except requests.JSONDecodeError:
            response_data = {"raw_response": vercel_response.text}

        return Response(response_data, status=vercel_response.status_code)

    def _log_vercel_response(self, response: requests.Response, config_id: str, path: str) -> None:
        if response.ok:
            logger.info(
                "Vercel API proxy request succeeded",
                config_id=config_id,
                path=path,
                status_code=response.status_code,
            )
        else:
            capture_exception(
                ValueError("Vercel API request failed"),
                {"config_id": config_id, "path": path, "status_code": response.status_code},
            )
            logger.error(
                "Vercel API proxy request failed",
                config_id=config_id,
                path=path,
                status_code=response.status_code,
                response_text=response.text[:500],
            )
