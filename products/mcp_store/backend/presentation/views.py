import re
import json
import time
import uuid
import hashlib
import secrets
from collections import Counter
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, cast
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import DomainNameValidator
from django.db import IntegrityError, models, transaction
from django.db.models import Count, Q, QuerySet
from django.http import HttpResponse
from django.http.response import HttpResponseBase
from django.utils import timezone

import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_field
from rest_framework import mixins, renderers, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.mixins import validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import SessionAuthentication
from posthog.cloud_utils import is_dev_mode
from posthog.event_usage import report_user_action
from posthog.ip_restrictions import enforce_ip_restrictions
from posthog.models import User
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.permissions import DenyMCPBuiltInAgentOAuth, DenyWorkloadAccessToken, get_authenticator_scopes
from posthog.rate_limit import (
    MCPOAuthBurstThrottle,
    MCPOAuthRedirectBurstThrottle,
    MCPOAuthRedirectSustainedThrottle,
    MCPOAuthSustainedThrottle,
    MCPProxyBurstThrottle,
    MCPProxySustainedThrottle,
)
from posthog.security.url_validation import has_ambiguous_authority

from products.cdp.backend.presentation.icons import CDPIconsService

from ..agents import credential_owner_eligible, eligible_credential_owners, sync_built_in_agents
from ..facade.api import check_mcp_url_policy, mcp_url_origin, resolve_member_tool_states
from ..gateway import (
    is_project_admin,
    link_installation_to_gateway,
    mcp_url_for_viewer,
    members_can_manage_agent_access,
    server_disabled_reason,
)
from ..models import (
    AGENT_GRANT_SCOPE_CHOICES,
    APPROVAL_STATES,
    MCPGatewayServer,
    MCPMemberAutoConnectOptOut,
    MCPMemberServerRevocation,
    MCPOAuthState,
    MCPServerInstallation,
    MCPServerInstallationTool,
    MCPServerTemplate,
    MCPServiceAccountServerAccess,
    MCPToolPolicy,
    SensitiveConfig,
    TeamMCPGatewayConfig,
)
from ..oauth import (
    DcrClientRegistration,
    DCRRegistrationRejectedError,
    OAuthAuthorizeURLError,
    OAuthMetadataValidationError,
    OAuthTokenExchangeError,
    discover_oauth_metadata,
    exchange_oauth_token,
    generate_pkce,
    oauth_resource,
    oauth_response_issuer_problem,
    provider_authorize_params,
    register_dcr_client,
    requested_oauth_scopes,
    resolve_template_oauth_credentials,
    select_token_endpoint_auth_method,
)
from ..policy import GatewayCaller, PolicyContext, ResolvedPolicy, is_policy_state_allowed
from ..proxy import (
    READ_ONLY_TOKEN_DETAIL,
    borrowed_refusal_detail,
    is_posthog_installation,
    is_read_only_tool,
    proxy_mcp_request,
    record_tool_call_audit,
    resolve_call_decision,
    validate_installation_auth,
)
from ..tasks import sync_installation_tools_task
from ..tools import ToolCallError, ToolsFetchError, call_upstream_tool, sync_installation_tools
from .run_scope import request_run_installation_allowlist


class MCPProxyRenderer(renderers.BaseRenderer):
    """Accepts any content type so DRF content negotiation doesn't reject MCP requests."""

    media_type = "*/*"
    format = "mcp"

    def render(
        self,
        data: bytes,
        accepted_media_type: str | None = None,
        renderer_context: Mapping[str, Any] | None = None,
    ) -> bytes:
        return data


logger = structlog.get_logger(__name__)

OAUTH_STATE_MAX_AGE_SECONDS = 600  # 10 minutes


class DCRNotSupportedError(Exception):
    """Raised when an MCP server does not support Dynamic Client Registration."""


class DCRRegistrationFailedError(Exception):
    """Raised when Dynamic Client Registration fails.

    `detail` holds a short, user-safe message from the provider when one exists.
    """

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail or "")
        self.detail = detail


def _dcr_failed_detail(error: "DCRRegistrationFailedError") -> str:
    if error.detail:
        return f"OAuth registration failed. {error.detail}"
    return "OAuth registration failed."


def _oauth_discovery_failed_detail(error: Exception) -> str:
    # Other discovery errors can carry upstream URLs or response bodies, so only validation messages reach the user.
    if isinstance(error, OAuthMetadataValidationError):
        return f"OAuth discovery failed. {error}"
    return "OAuth discovery failed."


def _hash_oauth_state_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_valid_web_return_path(path: str) -> bool:
    """Same-app relative path only — rejects protocol-relative and absolute URLs (open-redirect guard)."""
    return path.startswith("/") and not path.startswith("//") and ":" not in path.split("?")[0]


def _is_https(url: str) -> bool:
    """Check that a URL uses HTTPS. Returns True in dev mode to allow http://localhost."""
    if is_dev_mode():
        return True
    return urlparse(url).scheme == "https"


def _is_valid_posthog_code_callback_url(url: str) -> bool:
    """Validate that a PostHog Desktop callback URL is safe to redirect to (prevents open redirect)."""
    parsed = urlparse(url)
    if parsed.scheme in ("array", "posthog-code"):
        return True
    if is_dev_mode() and parsed.scheme == "http" and parsed.hostname == "localhost":
        return True
    return False


def _get_oauth_redirect_uri() -> str:
    """Get the global OAuth redirect URI."""
    return f"{settings.SITE_URL}/api/mcp_store/oauth_redirect/"


def _oauth_authorize_response(authorize_url: str, install_source: str) -> HttpResponse:
    if install_source == "posthog-code":
        return Response({"redirect_url": authorize_url}, status=status.HTTP_200_OK)

    response = HttpResponse(status=302)
    response["Location"] = authorize_url
    return response


def _template_uses_dcr(template: MCPServerTemplate) -> bool:
    """Is this template configured for per-user Dynamic Client Registration?

    DCR templates intentionally have no shared ``oauth_credentials.client_id``:
    every user who installs the template mints their own client against the
    provider (same quarantine property as custom OAuth installs). The backend
    detects this implicitly — the user-facing ``auth_type`` stays ``"oauth"``
    so neither the API nor the UI needs to know about DCR as a concept.

    A catalog credential source also identifies a shared client without copying
    its secret into the template row.
    """
    if template.auth_type != "oauth":
        return False
    credentials = template.oauth_credentials or {}
    return not template.oauth_credentials_source and not credentials.get("client_id")


def _template_shared_client_id(template: MCPServerTemplate) -> str:
    credentials = resolve_template_oauth_credentials(template)
    client_id = credentials.get("client_id", "")
    if not client_id:
        raise ValueError("Template OAuth client is not configured")
    return client_id


# The domain becomes a path segment of img.logo.dev/{domain} and part of the icon cache key.
# Django's validator enforces real hostname grammar (label lengths, total length cap, no
# schemes/paths/query junk), so the endpoint can't be steered off the logo host and callers
# can't mint oversized cache keys.
_ICON_DOMAIN_VALIDATOR = DomainNameValidator(accept_idna=False)


class MCPServerTemplateSerializer(serializers.ModelSerializer):
    icon_domain = serializers.CharField(
        read_only=True,
        help_text="The vendor's brand domain (e.g. 'linear.app'), resolved to an icon at render time "
        "via the logo.dev proxy endpoint. Empty when no brand icon is known.",
    )
    # Kept until PostHog Desktop stops reading it; drop together with the model column.
    icon_key = serializers.CharField(
        read_only=True,
        help_text="Deprecated: use icon_domain instead. Lowercase key for clients that still "
        "render bundled icon assets.",
    )

    class Meta:
        model = MCPServerTemplate
        fields = ["id", "name", "url", "docs_url", "description", "auth_type", "icon_key", "icon_domain", "category"]


class MCPServerViewSet(TeamAndOrgViewSetMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """Lists curated MCP server templates that users can install with one click.

    Templates are seeded by PostHog operators and carry shared, encrypted
    OAuth client credentials. Inactive templates are hidden from the catalog.
    """

    scope_object = "project"
    serializer_class = MCPServerTemplateSerializer
    permission_classes = [IsAuthenticated, DenyMCPBuiltInAgentOAuth]

    @validated_request(
        responses={200: OpenApiResponse(response=MCPServerTemplateSerializer(many=True))},
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        queryset = MCPServerTemplate.available_for_team(self.team_id).order_by("name")
        serializer = MCPServerTemplateSerializer(queryset, many=True)
        return Response({"results": serializer.data})

    # Image bytes for <img src>; deliberately outside the typed client surface.
    @extend_schema(exclude=True)
    @action(methods=["GET"], detail=False, required_scopes=["project:read"])
    def icon(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        # Canonicalized (lowercase, no FQDN trailing dot) before validation so case variants
        # share one cache entry downstream.
        domain = request.GET.get("domain", "").strip().lower().rstrip(".")
        try:
            _ICON_DOMAIN_VALIDATOR(domain)
        except DjangoValidationError:
            raise serializers.ValidationError("domain must be a bare hostname, e.g. linear.app")
        theme = request.GET.get("theme")
        return CDPIconsService().get_icon_http_response(
            domain,
            # The theme becomes part of the icon cache key, so only known values pass through —
            # arbitrary strings would let one client mint unbounded cache entries.
            theme=theme if theme in ("light", "dark") else None,
            # ServerIcon renders its own generic fallback glyph on 404 instead of logo.dev's monogram.
            fallback="404",
            team_id=self.team_id,
        )


class MCPServerInstallationSerializer(serializers.ModelSerializer):
    template_id = serializers.UUIDField(source="template.id", read_only=True, allow_null=True, default=None)
    gateway_server_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text="ID of the MCP server this connection belongs to. The MCP server page takes this ID, "
        "not the connection id. Null for older connections that are not linked to a server yet.",
    )
    needs_reauth = serializers.SerializerMethodField()
    pending_oauth = serializers.SerializerMethodField()
    name = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField(
        help_text="Installation description, falling back to the linked template description."
    )
    icon_domain = serializers.CharField(
        source="template.icon_domain",
        read_only=True,
        default="",
        help_text="Brand domain from the linked template, rendered via the logo.dev icon proxy. "
        "Empty if custom install (no template).",
    )
    # Kept until PostHog Desktop stops reading it; drop together with the model column.
    icon_key = serializers.CharField(
        source="template.icon_key",
        read_only=True,
        default="",
        help_text="Deprecated: use icon_domain instead. Lowercase key from the linked template for "
        "clients that still render bundled icon assets. Empty if custom install (no template).",
    )
    url = serializers.SerializerMethodField(
        help_text="URL of the MCP server. Only the installation owner and project admins get the full URL, "
        "which can carry a credential. Everyone else gets its origin (scheme and host). "
        "Match an installation to its server by gateway_server_id or template_id, not by URL."
    )
    proxy_url = serializers.SerializerMethodField()
    tool_count = serializers.SerializerMethodField(
        help_text="Number of live (non-removed) tools exposed by this installation."
    )
    is_owner = serializers.SerializerMethodField(
        help_text="True when the requesting user owns this installation. Lets clients gate owner-only controls instead of surfacing 403s."
    )

    class Meta:
        model = MCPServerInstallation
        fields = [
            "id",
            "template_id",
            "gateway_server_id",
            "name",
            "icon_key",
            "icon_domain",
            "display_name",
            "url",
            "description",
            "auth_type",
            "is_enabled",
            "scope",
            "is_owner",
            "needs_reauth",
            "pending_oauth",
            "proxy_url",
            "tool_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "template_id",
            "gateway_server_id",
            "created_at",
            "updated_at",
            "tool_count",
            "scope",
            "is_owner",
        ]

    def get_tool_count(self, obj: MCPServerInstallation) -> int:
        # Prefer the annotation to avoid N+1 on list; fall back to a direct
        # query for single-object endpoints (install/get_or_create paths).
        annotated = getattr(obj, "tool_count_annotated", None)
        if annotated is not None:
            return annotated
        return obj.tools.filter(removed_at__isnull=True).count()

    @extend_schema_field(serializers.CharField())
    def get_url(self, obj: MCPServerInstallation) -> str:
        return mcp_url_for_viewer(
            obj.url,
            may_see_full_url=obj.template_id is not None
            or bool(self.context.get("is_admin"))
            or (self.get_is_owner(obj) and not obj.url_hidden_from_owner),
        )

    def get_name(self, obj: MCPServerInstallation) -> str:
        if obj.display_name:
            return obj.display_name
        if obj.template:
            return obj.template.name
        return ""

    def get_description(self, obj: MCPServerInstallation) -> str:
        if obj.description:
            return obj.description
        if obj.template:
            return obj.template.description
        return ""

    def get_needs_reauth(self, obj: MCPServerInstallation) -> bool:
        if obj.auth_type != "oauth":
            return False
        sensitive = obj.sensitive_configuration or {}
        return bool(sensitive.get("needs_reauth"))

    def get_pending_oauth(self, obj: MCPServerInstallation) -> bool:
        if obj.auth_type != "oauth":
            return False
        return not obj.upstream_access_token()

    def get_proxy_url(self, obj: MCPServerInstallation) -> str:
        request = self.context.get("request")
        if request:
            return request.build_absolute_uri(
                f"/api/environments/{obj.team_id}/mcp_server_installations/{obj.id}/proxy/"
            )
        return ""

    def get_is_owner(self, obj: MCPServerInstallation) -> bool:
        request = self.context.get("request")
        if not request or not getattr(request, "user", None):
            return False
        return request.user.id == obj.user_id


class MCPInstallationScope(models.TextChoices):
    PERSONAL = "personal", "personal"
    SHARED = "shared", "shared"


class InstallCustomSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=200)
    url = serializers.URLField(
        max_length=2048,
        required=False,
        help_text="URL of the MCP server to add or connect to. Send either url or gateway_server_id.",
    )
    gateway_server_id = serializers.UUIDField(
        required=False,
        write_only=True,
        help_text=(
            "ID of a server already registered in this project's gateway, to connect to it without its URL. "
            "Send either url or gateway_server_id."
        ),
    )
    auth_type = serializers.ChoiceField(choices=["api_key", "oauth"])
    api_key = serializers.CharField(required=False, allow_blank=True, default="")
    description = serializers.CharField(required=False, allow_blank=True, default="")
    # Optional user-supplied OAuth client credentials. When omitted and auth_type=oauth,
    # we fall back to per-user Dynamic Client Registration.
    client_id = serializers.CharField(required=False, allow_blank=True, default="")
    client_secret = serializers.CharField(required=False, allow_blank=True, default="")
    install_source = serializers.ChoiceField(choices=["posthog", "posthog-code"], required=False, default="posthog")
    posthog_code_callback_url = serializers.CharField(required=False, allow_blank=True, default="")
    scope = serializers.ChoiceField(
        choices=MCPInstallationScope.choices,
        required=False,
        default="personal",
        help_text=(
            "'personal' is per-user; 'shared' makes the credential available to project members. "
            "PostHog agents get access to the connection automatically; see agent_scope."
        ),
    )
    # Team-wide install options remain admin-only. Agent grants follow the
    # team's allow_member_agent_access setting.
    team_enabled = serializers.BooleanField(
        required=False,
        default=True,
        help_text="Whether the server starts enabled for the whole team. Non-default values are admin-only.",
    )
    agent_scope = serializers.ChoiceField(
        choices=AGENT_GRANT_SCOPE_CHOICES,
        required=False,
        help_text=(
            "How far the automatic agent grants for this connection reach. 'personal' (the default) lets "
            "PostHog agents use it only on runs for you; 'team' lets every agent run in the project use it. "
            "Grants are created when the caller may manage agent access: project admins always, members "
            "when team settings allow it. Sending a value without that permission is rejected."
        ),
    )
    return_path = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="In-app path to land back on after the OAuth round-trip. Must be a same-app relative path.",
    )

    def validate_url(self, value: str) -> str:
        team = self.context.get("team")
        allowed, error = check_mcp_url_policy(value, getattr(team, "id", None))
        if not allowed:
            raise serializers.ValidationError(f"URL not allowed: {error}")
        return value

    def validate_posthog_code_callback_url(self, value: str) -> str:
        if value and not _is_valid_posthog_code_callback_url(value):
            raise serializers.ValidationError("Invalid callback URL")
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        gateway_server_id = attrs.pop("gateway_server_id", None)
        if ("url" in attrs) == (gateway_server_id is not None):
            raise serializers.ValidationError("Send either url or gateway_server_id.")
        if gateway_server_id is not None:
            team = self.context["team"]
            server = (
                MCPGatewayServer.objects.for_team(team.id)
                .filter(id=gateway_server_id)
                .only("url", "created_by_id")
                .first()
            )
            if server is None:
                raise serializers.ValidationError({"gateway_server_id": "No server with this ID in this project."})
            try:
                attrs["url"] = self.validate_url(server.url)
            except serializers.ValidationError as error:
                raise serializers.ValidationError({"gateway_server_id": error.detail})
            attrs["gateway_server"] = server
        return attrs


class InstallTemplateSerializer(serializers.Serializer):
    template_id = serializers.UUIDField(required=True)
    api_key = serializers.CharField(required=False, allow_blank=True, default="")
    install_source = serializers.ChoiceField(choices=["posthog", "posthog-code"], required=False, default="posthog")
    posthog_code_callback_url = serializers.CharField(required=False, allow_blank=True, default="")
    scope = serializers.ChoiceField(
        choices=MCPInstallationScope.choices,
        required=False,
        default="personal",
        help_text=(
            "'personal' is per-user; 'shared' makes the credential available to project members. "
            "PostHog agents get access to the connection automatically; see agent_scope."
        ),
    )
    # Team-wide install options remain admin-only. Agent grants follow the
    # team's allow_member_agent_access setting.
    team_enabled = serializers.BooleanField(
        required=False,
        default=True,
        help_text="Whether the server starts enabled for the whole team. Non-default values are admin-only.",
    )
    agent_scope = serializers.ChoiceField(
        choices=AGENT_GRANT_SCOPE_CHOICES,
        required=False,
        help_text=(
            "How far the automatic agent grants for this connection reach. 'personal' (the default) lets "
            "PostHog agents use it only on runs for you; 'team' lets every agent run in the project use it. "
            "Grants are created when the caller may manage agent access: project admins always, members "
            "when team settings allow it. Sending a value without that permission is rejected."
        ),
    )
    return_path = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="In-app path to land back on after the OAuth round-trip. Must be a same-app relative path.",
    )

    def validate_posthog_code_callback_url(self, value: str) -> str:
        if value and not _is_valid_posthog_code_callback_url(value):
            raise serializers.ValidationError("Invalid callback URL")
        return value


class AuthorizeQuerySerializer(serializers.Serializer):
    # Exactly one of template_id / installation_id must be provided.
    template_id = serializers.UUIDField(required=False)
    installation_id = serializers.UUIDField(required=False)
    install_source = serializers.ChoiceField(choices=["posthog", "posthog-code"], required=False, default="posthog")
    posthog_code_callback_url = serializers.CharField(required=False, allow_blank=True, default="")
    return_path = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="In-app path to land back on after the OAuth round-trip. Must be a same-app relative path.",
    )

    def validate(self, attrs: dict) -> dict:
        if bool(attrs.get("template_id")) == bool(attrs.get("installation_id")):
            raise serializers.ValidationError("Pass exactly one of template_id or installation_id")
        return attrs


class MCPServerInstallationUpdateSerializer(serializers.Serializer):
    display_name = serializers.CharField(required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    is_enabled = serializers.BooleanField(required=False)


class OAuthRedirectResponseSerializer(serializers.Serializer):
    redirect_url = serializers.URLField()


class MCPServerInstallationToolSerializer(serializers.ModelSerializer):
    approval_state = serializers.SerializerMethodField(help_text="Effective state after applying the team ceiling.")
    team_state = serializers.SerializerMethodField(
        help_text="Team-admin ceiling for this tool. Null when the team imposes no ceiling."
    )
    locked = serializers.SerializerMethodField(
        help_text="True when a rule or Blocked team ceiling leaves no editable state."
    )
    decided_by = serializers.SerializerMethodField(help_text="Policy layer that decided the effective state.")

    class Meta:
        model = MCPServerInstallationTool
        fields = [
            "id",
            "tool_name",
            "display_name",
            "description",
            "input_schema",
            "approval_state",
            "team_state",
            "locked",
            "decided_by",
            "last_seen_at",
            "removed_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "tool_name",
            "display_name",
            "description",
            "input_schema",
            "last_seen_at",
            "removed_at",
            "created_at",
            "updated_at",
        ]

    def _resolved_policy(self, obj: MCPServerInstallationTool) -> ResolvedPolicy | None:
        context = cast(PolicyContext | None, self.context.get("policy_context"))
        if context is None:
            return None
        return context.resolve(obj.tool_name, obj.annotations)

    @extend_schema_field(serializers.ChoiceField(choices=APPROVAL_STATES))
    def get_approval_state(self, obj: MCPServerInstallationTool) -> str:
        resolved = self._resolved_policy(obj)
        return resolved.state if resolved is not None else obj.approval_state

    @extend_schema_field(serializers.ChoiceField(choices=APPROVAL_STATES, allow_null=True))
    def get_team_state(self, obj: MCPServerInstallationTool) -> str | None:
        resolved = self._resolved_policy(obj)
        return resolved.team_state if resolved is not None else None

    @extend_schema_field(serializers.BooleanField())
    def get_locked(self, obj: MCPServerInstallationTool) -> bool:
        resolved = self._resolved_policy(obj)
        if resolved is None:
            return False
        return resolved.locked or resolved.team_state == "do_not_use"

    @extend_schema_field(serializers.CharField())
    def get_decided_by(self, obj: MCPServerInstallationTool) -> str:
        resolved = self._resolved_policy(obj)
        return resolved.decided_by if resolved is not None else "legacy"


class ToolApprovalUpdateSerializer(serializers.Serializer):
    approval_state = serializers.ChoiceField(choices=["approved", "needs_approval", "do_not_use"])


def _installation_display_name(installation: MCPServerInstallation) -> str:
    if installation.display_name:
        return installation.display_name
    if installation.template and installation.template.name:
        return installation.template.name
    return mcp_url_origin(installation.url)


def _server_slug_base(name: str, url: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not base:
        base = re.sub(r"[^a-z0-9]+", "-", (urlparse(url).hostname or "server").lower()).strip("-")
    return base or "server"


def _disambiguated_server_slug(base: str, installation_id: uuid.UUID) -> str:
    """Suffix a slug with a stable fragment of its installation id.

    Two connections can legitimately share a display name — a personal and a shared
    install of one server. Numbering them by position (`linear`, `linear-2`) would
    reshuffle whenever one becomes unavailable, so a tool name an agent read from
    `search` could resolve to a *different* connection on a later command. Keying the
    suffix to the installation makes a namespaced name mean one connection for good.

    The `--` separator keeps a disambiguated slug from ever colliding with a bare base:
    `_server_slug_base` collapses every run of non-alphanumerics to a single `-`, so no
    base can contain `--`. Without that, a connection named to match a generated slug
    (say `linear--abcdef`) would produce that exact bare slug and route another user's
    gateway call — resolved by first match — to the wrong server.

    The fragment comes from the tail of the id, not the head: ids are UUIDv7, whose
    leading hex is a millisecond timestamp shared by every install created in the same
    ~4.6h window. Two same-named connections would collide on `hex[:6]`; the trailing
    hex is the random component that actually tells them apart.
    """
    return f"{base}--{installation_id.hex[-6:]}"


@extend_schema_field(OpenApiTypes.OBJECT)
class MCPJSONObjectField(serializers.JSONField):
    """A free-form JSON object whose shape the upstream MCP server owns — tool
    input schemas, tool arguments, MCP content blocks."""


class CallToolRequestSerializer(serializers.Serializer):
    tool_name = serializers.CharField(
        max_length=200,
        help_text="Name of the tool to invoke, exactly as the upstream server reports it.",
    )
    arguments = MCPJSONObjectField(
        required=False,
        default=dict,
        help_text="Arguments object passed straight to the tool, matching its input schema.",
    )


class CallToolResponseSerializer(serializers.Serializer):
    content = serializers.ListField(
        child=MCPJSONObjectField(),
        help_text="MCP content blocks the tool returned, in upstream order.",
    )
    is_error = serializers.BooleanField(
        help_text="True when the tool itself reported failure (for example bad arguments). "
        "The call reached the server; read `content` for the reason."
    )
    structured_content = MCPJSONObjectField(
        required=False,
        allow_null=True,
        help_text="Structured result the tool returned alongside `content`, when it provides one.",
    )


class CallToolBlockedSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Why the call was refused, phrased for the calling agent.")
    reason = serializers.ChoiceField(
        choices=["needs_approval", "disabled", "removed", "upstream_error"],
        help_text="Machine-readable refusal cause, so callers can prompt for approval instead of retrying.",
    )


# Phrased for the agent reading the refusal: say what happened and where the human
# fixes it, since approval lives in PostHog and not inline in the conversation.
def _token_may_run_write_tools(request: Request) -> bool:
    """A read-scoped token can call only the tools an upstream server marks read-only."""
    scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
    return scopes is None or "*" in scopes or "project:write" in scopes


_BLOCKED_CALL_DETAIL = {
    "needs_approval": "Tool '{tool_name}' needs approval before it can run. "
    "Ask the user to approve it in PostHog under Settings → MCP servers.",
    "disabled": "Tool '{tool_name}' is turned off by team policy. An admin controls this in PostHog.",
    "removed": "Tool '{tool_name}' is no longer available on the upstream server.",
}


class AvailableToolSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Tool name as the upstream server reports it.")
    description = serializers.CharField(help_text="Upstream tool description.", allow_blank=True)
    input_schema = MCPJSONObjectField(help_text="JSON Schema for the tool's arguments.")
    annotations = MCPJSONObjectField(
        help_text="MCP tool annotations the upstream server declared (destructiveHint, readOnlyHint, ...). "
        "Advisory only — policy may escalate them, never loosen them."
    )
    approval_state = serializers.ChoiceField(
        choices=APPROVAL_STATES,
        help_text="Effective gateway state. `needs_approval` tools are listed so callers can explain "
        "why a call would fail rather than pretending the capability is missing.",
    )


class AvailableServerSerializer(serializers.Serializer):
    installation_id = serializers.UUIDField(help_text="Installation to send `call_tool` requests to.")
    name = serializers.CharField(help_text="Human-readable server name.")
    slug = serializers.CharField(help_text="Stable lowercase identifier used to namespace tool names.")
    tools = AvailableToolSerializer(many=True, help_text="Callable tools on this server.")


class AvailableToolsResponseSerializer(serializers.Serializer):
    servers = AvailableServerSerializer(many=True, help_text="Connected servers the caller can reach.")


RUN_INSTALL_DENIED = "This run can only use the connections it selected, so it cannot install or reconnect one."


class MCPServerInstallationViewSet(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    scope_object = "project"
    # An action in neither list derives no scope, and APIScopePermission rejects
    # personal-API-key and OAuth callers outright for those — so an agent surface would
    # get a 403 that session-authenticated tests never see.
    scope_object_read_actions = ["list", "retrieve", "authorize", "list_tools", "available_tools"]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "destroy",
        "install_custom",
        "install_template",
        "update_tool_approval",
        "refresh_tools",
        "share",
        "unshare",
    ]
    queryset = MCPServerInstallation.objects.all()
    serializer_class = MCPServerInstallationSerializer
    lookup_field = "id"
    permission_classes = [IsAuthenticated, DenyMCPBuiltInAgentOAuth, DenyWorkloadAccessToken]

    # Mutations restricted to the credential owner (installer) on shared rows.
    # Tool approval is included: it gates which tools autonomous runs may execute
    # under the owner's credential, so a non-owner must not be able to flip it.
    _OWNER_ONLY_ACTIONS = {"destroy", "partial_update", "refresh_tools", "update_tool_approval"}
    # These look installations up directly rather than through the queryset, so the run allowlist cannot filter them.
    # A run that selected its connections has nothing to install or reconnect, so it may not call them at all.
    _INSTALL_ACTIONS = {"authorize", "install_template", "install_custom"}

    def _run_installation_allowlist(self) -> list[str] | None:
        """The installations a sandbox run's token may reach: the ones its run selected at dispatch. None for every other
        caller, and for a run that selected none, which keeps the person's own connections.

        Mounting decides which servers the sandbox is told about. This applies the same selection to the API the token
        calls, so the two agree."""
        return request_run_installation_allowlist(self.request)

    def _within_run_allowlist(self, queryset: QuerySet) -> QuerySet:
        allowlist = self._run_installation_allowlist()
        return queryset if allowlist is None else queryset.filter(id__in=allowlist)

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        return (
            self._within_run_allowlist(queryset.filter(team_id=self.team_id))
            .filter(Q(scope="shared") | Q(user=self.request.user))
            .select_related("template", "gateway_server", "linked_user_integration")
            .annotate(tool_count_annotated=Count("tools", filter=Q(tools__removed_at__isnull=True)))
            .order_by("-created_at")
        )

    def _tool_serializer_context(self, installation: MCPServerInstallation) -> dict[str, Any]:
        if not installation.gateway_server_id:
            return {}
        gateway_server = installation.gateway_server
        if gateway_server is None:
            return {}
        policy_context = PolicyContext(
            team_id=self.team_id,
            caller=GatewayCaller(kind="member", user_id=cast(User, self.request.user).id),
            gateway_server=gateway_server,
            installation=installation,
        )
        return {"policy_context": policy_context}

    def check_permissions(self, request: Request) -> None:
        super().check_permissions(request)
        if self.action in self._INSTALL_ACTIONS and self._run_installation_allowlist() is not None:
            raise PermissionDenied(RUN_INSTALL_DENIED)

    def check_object_permissions(self, request: Request, obj: Any) -> None:
        # Enforce owner-only mutation of shared rows centrally so every action in
        # _OWNER_ONLY_ACTIONS is guarded via get_object() — a new owner-only action
        # only needs to be added to the set, not to re-implement the check inline.
        super().check_object_permissions(request, obj)
        if (
            self.action in self._OWNER_ONLY_ACTIONS
            and isinstance(obj, MCPServerInstallation)
            and obj.scope == "shared"
            and obj.user_id != request.user.id
        ):
            # destroy differs from the other owner-only actions: a project admin may
            # delete another member's shared installation, so shared credentials
            # don't become orphaned and unremovable when the owner leaves the team.
            # partial_update / refresh_tools / update_tool_approval reconfigure how
            # the owner's credential is used, so they stay strictly owner-only.
            if self.action == "destroy" and self._is_project_admin():
                return
            raise PermissionDenied("Only the credential owner can modify a shared server.")

    def _assert_shared_mutation_allowed(self, installation: MCPServerInstallation) -> None:
        """Owner guard for get_or_create-based install/reinstall flows.

        These don't pass through get_object()/check_object_permissions, and a
        shared row keyed on (team, url) can belong to another member. Without
        this, any member could re-post the same shared server and overwrite the
        owner's credentials/OAuth state that agents and the proxy rely on.
        """
        if installation.scope == "shared" and installation.user_id != self.request.user.id:
            raise PermissionDenied("Only the credential owner can modify a shared server.")

    def _reset_recycled_installation(self, installation: MCPServerInstallation, *, auth_type: str = "") -> None:
        """Freshen a row that get_or_create matched instead of creating.

        Installs are keyed on (team, url, scope), so removing a server and
        adding it back reuses the original row. Removing a gateway server
        disables its installations rather than deleting them, so without this
        the re-added server comes back switched off. An explicit install means
        the user wants it on.
        """
        update_fields = []
        if auth_type and installation.auth_type != auth_type:
            installation.auth_type = auth_type
            update_fields.append("auth_type")
        if not installation.is_enabled:
            installation.is_enabled = True
            update_fields.append("is_enabled")
        if update_fields:
            installation.save(update_fields=[*update_fields, "updated_at"])

    def _is_project_admin(self) -> bool:
        return is_project_admin(cast(User, self.request.user).id, self.team_id)

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        if not getattr(self, "swagger_fake_view", False):
            context["is_admin"] = self._is_project_admin()
        return context

    def _require_admin_for_shared_scope(self, scope: str) -> None:
        """Creating a team-wide shared MCP server is admin-only.

        A shared install exposes the installer's credential to project members,
        and admins may separately grant it to built-in agents. Any action taken
        through it is attributed to the credential owner (e.g. a member could
        write to Linear as the owner). Gating creation to admins keeps a regular
        member from standing up a shared server that others act through.
        """
        if scope != "shared":
            return
        if not self._is_project_admin():
            raise PermissionDenied("Only project admins can create shared MCP servers.")

    def _require_server_enabled_for_team(self, url: str, allow_admin_posture_override: bool = False) -> None:
        """Connect-time gate: refuse installs and OAuth starts against a server
        the team disabled (explicitly, or via the catalog default posture). The
        proxy enforces the same rule at call time; this keeps members from even
        connecting or handing tokens to a disabled server.

        Custom-server installs pass allow_admin_posture_override: an admin
        adding a custom server under a disabled default posture is itself the
        allowlisting act (the install materializes an explicitly enabled row),
        and there is no per-URL pre-enable action they could use instead. An
        explicit row disable stays authoritative for everyone."""
        reason = server_disabled_reason(self.team_id, url)
        if reason is None:
            return
        if allow_admin_posture_override and reason == "default_disabled" and self._is_project_admin():
            return
        report_user_action(
            cast(User, self.request.user),
            "mcp_store install blocked",
            properties={"server_url": mcp_url_origin(url), "reason": reason},
            team=self.team,
            request=self.request,
        )
        raise PermissionDenied("This server is disabled for your team.")

    def _require_custom_servers_allowed(self) -> None:
        """Admins can always add custom servers; members only while the team
        gateway setting allows it."""
        if self._is_project_admin():
            return
        config = TeamMCPGatewayConfig.objects.filter(team_id=self.team_id).first()
        if config is not None and not config.allow_custom_servers:
            raise PermissionDenied("Custom MCP servers are limited to project admins in this project.")

    @staticmethod
    def _wants_team_gateway_options(data: dict) -> bool:
        return not data.get("team_enabled", True)

    def _can_manage_agent_access(self) -> bool:
        return self._is_project_admin() or members_can_manage_agent_access(self.team_id)

    def _validate_gateway_options(self, data: dict) -> None:
        """Validate team-level options and the agent grant scope before creating rows."""
        if self._wants_team_gateway_options(data) and not self._is_project_admin():
            raise PermissionDenied("Only project admins can set team availability.")
        if data.get("agent_scope") is not None and not self._can_manage_agent_access():
            raise PermissionDenied("Only project admins can share servers with agents in this project.")

    def _apply_gateway_options(self, installation: MCPServerInstallation, data: dict) -> None:
        """Register the installation with the gateway and apply install-time
        team options (enablement, agent shares).

        Called only once the install is persisted for good; `_validate_gateway_options`
        has already gated team options and the agent scope.
        """
        user = cast(User, self.request.user)
        server = link_installation_to_gateway(installation, created_by=user)

        if self._wants_team_gateway_options(data):
            team_enabled = data.get("team_enabled", True)
            if server.is_team_enabled != team_enabled:
                server.is_team_enabled = team_enabled
                server.save(update_fields=["is_team_enabled", "updated_at"])

        # A grant lends the granter's own connection, so a shared install that
        # reused another member's row lends nothing.
        if installation.user_id == user.id and self._can_manage_agent_access():
            self._grant_built_in_agents(installation, server, user, data.get("agent_scope"))

    def _grant_built_in_agents(
        self,
        installation: MCPServerInstallation,
        server: MCPGatewayServer,
        user: User,
        agent_scope: str | None,
    ) -> None:
        """Share the connection with every built-in agent. A connection is shared
        with agents by default; the scope decides how far that share reaches.

        Reconnecting binds the fresh credential to grants that already exist,
        because deleting a connection nulls their installation rather than
        removing them. Such a grant keeps its scope unless the request names one,
        so a reconnect that omits `agent_scope` never demotes a team share.
        """
        for account in sync_built_in_agents(self.team):
            access, created = MCPServiceAccountServerAccess.objects.for_team(self.team_id).get_or_create(
                service_account=account,
                gateway_server=server,
                user=user,
                defaults={
                    "team_id": self.team_id,
                    "installation": installation,
                    "granted_by": user,
                    "scope": agent_scope or "personal",
                },
            )
            if created:
                continue
            update_fields: list[str] = []
            if access.installation_id != installation.id:
                access.installation = installation
                update_fields.append("installation")
            if agent_scope is not None and access.scope != agent_scope:
                access.scope = agent_scope
                update_fields.append("scope")
            if update_fields:
                access.save(update_fields=update_fields)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # PUT is disabled: all edits go through partial_update (PATCH), which restricts
        # writable fields to display_name/description/is_enabled and enforces shared-row
        # ownership. The default PUT would bypass both (full serializer + no ownership check).
        return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        installation = self.get_object()
        report_user_action(
            request.user,
            "mcp_store server uninstalled",
            properties={
                "server_name": _installation_name(installation),
                "server_url": mcp_url_origin(installation.url),
                "auth_type": installation.auth_type,
            },
            team=self.team,
            request=request,
        )
        # A member who removes a server that came with their account link opts out of it, so a relink does not
        # connect it again. The row outlives the link, which an unlink deletes.
        if installation.connected_from_link_at is not None:
            MCPMemberAutoConnectOptOut.objects.for_team(installation.team_id).get_or_create(
                team_id=installation.team_id, user_id=installation.user_id, url=installation.url
            )
        installation.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _validate_mcp_url_or_error_response(self, mcp_url: str) -> Response | None:
        allowed, reason = check_mcp_url_policy(mcp_url, self.team_id)
        if not allowed:
            logger.warning("SSRF blocked MCP server URL", url=mcp_url_origin(mcp_url), reason=reason)
            return Response({"detail": "Server URL blocked by security policy"}, status=status.HTTP_400_BAD_REQUEST)
        return None

    def _register_dcr_client_or_raise(
        self,
        metadata: dict,
        redirect_uri: str,
        *,
        server_url: str = "",
        scope_allowlist: list[str] | tuple[str, ...] | None = None,
    ) -> DcrClientRegistration:
        log_context = {"error": ""} if not server_url else {"server_url": mcp_url_origin(server_url), "error": ""}
        try:
            return register_dcr_client(metadata, redirect_uri, scope_allowlist)
        except ValueError as e:
            log_context["error"] = str(e)
            logger.warning("DCR not supported", **log_context)
            raise DCRNotSupportedError from e
        except DCRRegistrationRejectedError as e:
            log_context["error"] = str(e)
            logger.warning("DCR registration rejected by provider", **log_context)
            raise DCRRegistrationFailedError(e.provider_message) from e
        except Exception as e:
            log_context["error"] = str(e)
            logger.exception("DCR registration failed", **log_context)
            raise DCRRegistrationFailedError from e

    def _build_authorize_url_from_metadata(
        self,
        *,
        metadata: dict,
        client_id: str,
        redirect_uri: str,
        state_token: str,
        code_challenge: str,
        scope_allowlist: list[str] | tuple[str, ...] | None = None,
    ) -> str:
        query_params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state_token,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            **provider_authorize_params(metadata),
        }
        try:
            scopes = requested_oauth_scopes(metadata, scope_allowlist)
        except ValueError as exc:
            raise OAuthAuthorizeURLError(str(exc)) from exc
        if scopes:
            query_params["scope"] = " ".join(scopes)
        if resource := oauth_resource(metadata):
            query_params["resource"] = resource

        auth_endpoint = metadata.get("authorization_endpoint", "")
        if not auth_endpoint:
            raise OAuthAuthorizeURLError("Authorization endpoint missing from metadata")
        if not _is_https(auth_endpoint):
            raise OAuthAuthorizeURLError("Authorization endpoint must use HTTPS")
        if has_ambiguous_authority(auth_endpoint) or urlsplit(auth_endpoint).username is not None:
            raise OAuthAuthorizeURLError("Authorization endpoint has an invalid host")

        # Some authorization servers (e.g. Railway) advertise authorization_endpoint
        # with an existing query string. Appending another "?" would bury params like
        # client_id inside the prior value, so merge instead.
        parts = urlsplit(auth_endpoint)
        existing = parse_qsl(parts.query, keep_blank_values=True)
        merged = [(key, value) for key, value in existing if key not in query_params]
        merged.extend(query_params.items())
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(merged), parts.fragment))

    def _start_oauth_authorization(
        self,
        request: Request,
        installation: MCPServerInstallation,
        *,
        metadata: dict,
        client_id: str,
        redirect_uri: str,
        install_source: str,
        posthog_code_callback_url: str,
        web_return_path: str,
        template: MCPServerTemplate | None = None,
    ) -> str:
        token_endpoint = metadata.get("token_endpoint")
        if not isinstance(token_endpoint, str) or not token_endpoint.strip():
            raise OAuthAuthorizeURLError("Token endpoint missing from metadata")

        pkce = generate_pkce()
        token = secrets.token_urlsafe(32)
        authorize_url = self._build_authorize_url_from_metadata(
            metadata=metadata,
            client_id=client_id,
            redirect_uri=redirect_uri,
            state_token=token,
            code_challenge=pkce.code_challenge,
            scope_allowlist=template.oauth_scope_allowlist if template else None,
        )
        # Ties the state to the initiating user. Only that user can consume it; prevents OAuth CSRF/session fixation.
        MCPOAuthState.objects.create(
            token_hash=_hash_oauth_state_token(token),
            installation=installation,
            team=installation.team,
            template=template,
            install_source=install_source,
            posthog_code_callback_url=posthog_code_callback_url,
            web_return_path=web_return_path,
            pkce_verifier=pkce.code_verifier,
            expected_oauth_issuer=metadata.get("issuer") or "",
            oauth_response_issuer_required=metadata.get("authorization_response_iss_parameter_supported") is True,
            expected_token_endpoint=token_endpoint,
            expires_at=timezone.now() + timedelta(seconds=OAUTH_STATE_MAX_AGE_SECONDS),
            created_by=cast(User, request.user),
        )
        return authorize_url

    @validated_request(
        MCPServerInstallationUpdateSerializer,
        responses={200: OpenApiResponse(response=MCPServerInstallationSerializer)},
    )
    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        installation = self.get_object()
        data = request.validated_data

        if "is_enabled" in data:
            report_user_action(
                request.user,
                "mcp_store server toggled",
                properties={
                    "server_name": _installation_name(installation),
                    "server_url": mcp_url_origin(installation.url),
                    "auth_type": installation.auth_type,
                    "is_enabled": data["is_enabled"],
                },
                team=self.team,
                request=request,
            )

        for field, value in data.items():
            setattr(installation, field, value)
        installation.save()

        serializer = self.get_serializer(installation)
        return Response(serializer.data)

    @extend_schema(request=None, responses={200: OpenApiResponse(response=MCPServerInstallationSerializer)})
    @action(detail=True, methods=["post"], url_path="share")
    def share(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Escalate a personal installation to a team-wide shared one.

        Owner-only AND admin-only: sharing exposes the owner's credential to
        project members, so it carries the same gate as creating a shared
        install outright. Agents require separate explicit grants.
        """
        installation = self.get_object()
        if installation.scope != "personal":
            return Response(
                {"detail": "Only personal installations can be shared."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if installation.connected_from_link_at is not None:
            return Response(
                {
                    "detail": "A connection made from your Slack account link can't be shared. "
                    "Connect Slack from the MCP store to share it with the project."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if installation.user_id != request.user.id:
            raise PermissionDenied("Only the installation owner can share it with the project.")
        if not self._is_project_admin():
            raise PermissionDenied("Only project admins can share MCP servers with the project.")

        try:
            with transaction.atomic():
                if MCPServerInstallation.objects.filter(
                    team_id=self.team_id, url=installation.url, scope="shared"
                ).exists():
                    return Response(
                        {"detail": "A shared connection for this server already exists in this project."},
                        status=status.HTTP_409_CONFLICT,
                    )
                installation.scope = "shared"
                installation.save(update_fields=["scope", "updated_at"])
        except IntegrityError:
            return Response(
                {"detail": "A shared connection for this server already exists in this project."},
                status=status.HTTP_409_CONFLICT,
            )

        link_installation_to_gateway(installation, created_by=cast(User, request.user))

        report_user_action(
            request.user,
            "mcp_store server shared",
            properties={
                "server_name": _installation_name(installation),
                "server_url": mcp_url_origin(installation.url),
                "auth_type": installation.auth_type,
            },
            team=self.team,
            request=request,
        )
        return Response(self.get_serializer(installation).data)

    @extend_schema(request=None, responses={200: OpenApiResponse(response=MCPServerInstallationSerializer)})
    @action(detail=True, methods=["post"], url_path="unshare")
    def unshare(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """De-escalate a shared installation back to personal.

        Allowed for the credential owner OR a project admin (the reclaim path
        for shared credentials). The row always stays owned by the ORIGINAL
        owner — an admin unsharing someone else's install must not capture
        their credential.
        """
        installation = self.get_object()
        if installation.scope != "shared":
            return Response(
                {"detail": "Only shared installations can be unshared."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if installation.user_id != request.user.id and not self._is_project_admin():
            raise PermissionDenied("Only the credential owner or a project admin can unshare a shared server.")

        try:
            with transaction.atomic():
                if MCPServerInstallation.objects.filter(
                    team_id=self.team_id, user_id=installation.user_id, url=installation.url, scope="personal"
                ).exists():
                    return Response(
                        {"detail": "The owner already has a personal installation for this server."},
                        status=status.HTTP_409_CONFLICT,
                    )
                installation.scope = "personal"
                installation.save(update_fields=["scope", "updated_at"])
        except IntegrityError:
            return Response(
                {"detail": "The owner already has a personal installation for this server."},
                status=status.HTTP_409_CONFLICT,
            )

        report_user_action(
            request.user,
            "mcp_store server unshared",
            properties={
                "server_name": _installation_name(installation),
                "server_url": mcp_url_origin(installation.url),
                "auth_type": installation.auth_type,
            },
            team=self.team,
            request=request,
        )
        return Response(self.get_serializer(installation).data)

    def _gateway_preflight(self, installation: MCPServerInstallation, request: Request) -> HttpResponse | None:
        """Gate a call on the admin kill switch, member revocation and credential
        health. Returns an error response to send back, or None to proceed.
        Shared by `proxy` and `call_tool` so the two cannot drift apart."""
        gateway_server = installation.gateway_server
        if gateway_server is not None:
            if not gateway_server.is_team_enabled:
                return HttpResponse(
                    '{"error": "Server is disabled for this team"}',
                    content_type="application/json",
                    status=403,
                )
            if MCPMemberServerRevocation.objects.filter(
                gateway_server=gateway_server, user=cast(User, request.user)
            ).exists():
                return HttpResponse(
                    '{"error": "Your access to this server has been turned off by an admin"}',
                    content_type="application/json",
                    status=403,
                )

        borrowed = installation.user_id != request.user.id
        if (
            installation.scope == "shared"
            and borrowed
            and not credential_owner_eligible(installation.user_id, installation.team_id)
        ):
            return HttpResponse(
                '{"error": "The person who shared this server no longer has access to this project. Ask a project admin to remove it and share a new connection."}',
                content_type="application/json",
                status=403,
            )
        if borrowed_refusal_detail(installation, borrowed=borrowed) is not None:
            # The call is refused further on, so the owner's token is not refreshed on this caller's behalf.
            return None
        ok, error_response = validate_installation_auth(installation)
        if not ok and error_response is not None:
            return error_response
        return None

    @action(
        detail=True,
        methods=["post"],
        url_path="proxy",
        throttle_classes=[MCPProxyBurstThrottle, MCPProxySustainedThrottle],
        required_scopes=["project:read"],
        renderer_classes=[MCPProxyRenderer],
    )
    def proxy(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseBase:
        installation = self.get_object()

        # Basic audit trail for who exercises which installation (especially
        # shared credentials). Metadata only — never request/response bodies
        # or headers.
        logger.info(
            "mcp_store proxy request",
            team_id=self.team_id,
            installation_id=str(installation.id),
            scope=installation.scope,
            user_id=request.user.id,
        )

        preflight_error = self._gateway_preflight(installation, request)
        if preflight_error is not None:
            return preflight_error

        gateway_server = installation.gateway_server
        caller = GatewayCaller(kind="member", user_id=request.user.id)
        return proxy_mcp_request(
            request,
            installation,
            caller=caller,
            gateway_server=gateway_server,
            actor_label=cast(User, request.user).email or "",
            may_run_write_tools=_token_may_run_write_tools(request),
        )

    @validated_request(
        CallToolRequestSerializer,
        responses={
            200: OpenApiResponse(response=CallToolResponseSerializer),
            403: OpenApiResponse(response=CallToolBlockedSerializer),
            404: OpenApiResponse(response=CallToolBlockedSerializer),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="call_tool",
        throttle_classes=[MCPProxyBurstThrottle, MCPProxySustainedThrottle],
        required_scopes=["project:read"],
    )
    def call_tool(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Invoke one tool on a connected MCP server.

        The request/response shape is plain REST rather than the JSON-RPC envelope
        `proxy` speaks, because the caller here is an agent surface (the PostHog MCP's
        `exec`) that wants one tool result, not an MCP transport of its own.
        """
        installation = self.get_object()
        data = request.validated_data
        tool_name = data["tool_name"]
        arguments = data.get("arguments") or {}

        preflight_error = self._gateway_preflight(installation, request)
        if preflight_error is not None:
            # Reuse the proxy's bodies verbatim so both surfaces explain a disabled
            # server or revoked member the same way.
            return Response(
                {"detail": json.loads(preflight_error.content)["error"], "reason": "disabled"},
                status=preflight_error.status_code,
            )

        tool = installation.tools.filter(tool_name=tool_name).first()
        if tool is None:
            return Response(
                {
                    "detail": f"Tool '{tool_name}' is not registered for this connection. "
                    "Refresh the connection's tools if you expect it to exist.",
                    "reason": "removed",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        borrowed = installation.user_id != request.user.id
        refusal_detail = borrowed_refusal_detail(installation, borrowed=borrowed)

        gateway_server = installation.gateway_server
        policy_context = (
            PolicyContext(
                team_id=installation.team_id,
                caller=GatewayCaller(kind="member", user_id=request.user.id),
                gateway_server=gateway_server,
                installation=installation,
            )
            if gateway_server is not None
            else None
        )
        decision, block_reason = resolve_call_decision(
            tool, policy_context, caller_owns_installation=installation.user_id == request.user.id
        )
        read_only_token_refused = not _token_may_run_write_tools(request) and not is_read_only_tool(tool)

        if gateway_server is not None:
            record_tool_call_audit(
                installation,
                gateway_server,
                GatewayCaller(kind="member", user_id=request.user.id),
                cast(User, request.user).email or "",
                tool_name,
                "blocked" if refusal_detail is not None or read_only_token_refused else decision,
            )

        if refusal_detail is not None:
            return Response({"detail": refusal_detail, "reason": "disabled"}, status=status.HTTP_403_FORBIDDEN)
        if read_only_token_refused:
            return Response(
                {"detail": READ_ONLY_TOKEN_DETAIL.format(tool_name=tool_name), "reason": "disabled"},
                status=status.HTTP_403_FORBIDDEN,
            )
        if block_reason is not None:
            return Response(
                {"detail": _BLOCKED_CALL_DETAIL[block_reason].format(tool_name=tool_name), "reason": block_reason},
                status=status.HTTP_404_NOT_FOUND if block_reason == "removed" else status.HTTP_403_FORBIDDEN,
            )

        try:
            result = call_upstream_tool(installation, tool_name, arguments, borrowed=borrowed)
        except (ToolCallError, ToolsFetchError) as exc:
            logger.warning(
                "mcp_store call_tool failed",
                team_id=self.team_id,
                installation_id=str(installation.id),
                tool_name=tool_name,
                error=str(exc),
            )
            return Response(
                {"detail": f"The upstream MCP server could not run '{tool_name}': {exc}", "reason": "upstream_error"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # The upstream server is untrusted input — `content` isn't guaranteed to be a list,
        # so a malformed response degrades to an empty content array instead of raising.
        content = result.get("content")
        content_blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []

        return Response(
            CallToolResponseSerializer(
                {
                    "content": content_blocks,
                    "is_error": bool(result.get("isError")),
                    "structured_content": result.get("structuredContent"),
                }
            ).data
        )

    @validated_request(
        InstallTemplateSerializer,
        responses={
            200: OpenApiResponse(response=OAuthRedirectResponseSerializer),
            201: OpenApiResponse(response=MCPServerInstallationSerializer),
        },
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="install_template",
        throttle_classes=[MCPOAuthBurstThrottle, MCPOAuthSustainedThrottle],
    )
    def install_template(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        data = request.validated_data
        template_id = data["template_id"]
        install_source = data.get("install_source", "posthog")
        posthog_code_callback_url = data.get("posthog_code_callback_url", "")
        scope = data.get("scope", "personal")
        self._require_admin_for_shared_scope(scope)
        self._validate_gateway_options(data)

        try:
            template = MCPServerTemplate.available_for_team(self.team_id).get(id=template_id)
        except MCPServerTemplate.DoesNotExist:
            return Response({"detail": "Template not found"}, status=status.HTTP_404_NOT_FOUND)
        self._require_server_enabled_for_team(template.url)

        lookup = {"team_id": self.team_id, "url": template.url, "scope": scope}
        if scope == "personal":
            lookup["user"] = request.user
        installation, created = MCPServerInstallation.objects.get_or_create(
            **lookup,
            defaults={
                **({"user": request.user} if scope == "shared" else {}),
                "template": template,
                "display_name": template.name,
                "description": template.description,
                "auth_type": template.auth_type,
            },
        )
        # A pre-existing shared row may belong to another member; block hijacking its creds.
        if not created:
            self._assert_shared_mutation_allowed(installation)
            self._reset_recycled_installation(installation)
        # Re-link in case a previous install pointed elsewhere (e.g. post-migration reconnect).
        if installation.template_id != template.id:
            installation.template = template
            installation.display_name = installation.display_name or template.name
            installation.auth_type = template.auth_type
            installation.save(update_fields=["template", "display_name", "auth_type", "updated_at"])

        if template.auth_type == "api_key":
            api_key = data.get("api_key") or ""
            if not api_key:
                if created:
                    installation.delete()
                return Response({"detail": "api_key is required"}, status=status.HTTP_400_BAD_REQUEST)
            installation.sensitive_configuration = {"api_key": api_key}
            installation.save(update_fields=["sensitive_configuration", "updated_at"])

            self._apply_gateway_options(installation, data)

            # Tool sync runs in the background so a slow upstream can't block the install request.
            transaction.on_commit(lambda: sync_installation_tools_task.delay(str(installation.id)))

            report_user_action(
                request.user,
                "mcp_store server installed",
                properties={
                    "server_name": template.name,
                    "template_id": str(template.id),
                    "server_url": template.url,
                    "auth_type": "api_key",
                    "install_source": install_source,
                    "source": "template",
                },
                team=self.team,
                request=request,
            )
            result = MCPServerInstallationSerializer(installation, context=self.get_serializer_context())
            return Response(result.data, status=status.HTTP_201_CREATED)

        # OAuth template install — resolve metadata and client credentials.
        # Shared-creds templates require admin-seeded metadata and a shared
        # client_id. DCR templates require neither: we discover metadata
        # fresh at install time (same as custom installs) and mint a per-user
        # client against the provider. Never written back to the template —
        # the install-flow discovery result lives only on this installation,
        # so a first-installer can't poison template state for other users.
        redirect_uri = _get_oauth_redirect_uri()
        if _template_uses_dcr(template):
            try:
                metadata = discover_oauth_metadata(template.url)
            except Exception as e:
                logger.exception(
                    "OAuth discovery failed for DCR template",
                    template_id=str(template.id),
                    server_url=template.url,
                    error=str(e),
                )
                if created:
                    installation.delete()
                return Response({"detail": _oauth_discovery_failed_detail(e)}, status=status.HTTP_400_BAD_REQUEST)

            try:
                registration = self._register_dcr_client_or_raise(
                    metadata,
                    redirect_uri,
                    server_url=template.url,
                    scope_allowlist=template.oauth_scope_allowlist,
                )
            except DCRNotSupportedError:
                if created:
                    installation.delete()
                return Response(
                    {"detail": "This MCP server does not support Dynamic Client Registration (DCR)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except DCRRegistrationFailedError as e:
                if created:
                    installation.delete()
                return Response({"detail": _dcr_failed_detail(e)}, status=status.HTTP_400_BAD_REQUEST)
            client_id = registration.client_id

            # Cache the discovered metadata and minted per-user client on the
            # installation so reconnect/refresh can reuse them. Nothing is
            # written back to the template.
            sensitive = dict(installation.sensitive_configuration or {})
            sensitive["dcr_client_id"] = client_id
            sensitive["dcr_is_user_provided"] = False
            sensitive["dcr_token_endpoint_auth_method"] = registration.token_endpoint_auth_method
            if registration.client_secret:
                sensitive["dcr_client_secret"] = registration.client_secret
            else:
                sensitive.pop("dcr_client_secret", None)
            installation.oauth_metadata = metadata
            installation.sensitive_configuration = sensitive
            installation.save(update_fields=["oauth_metadata", "sensitive_configuration", "updated_at"])
            logger.info(
                "DCR client registered for template install",
                installation_id=str(installation.id),
                template_id=str(template.id),
                team_id=self.team_id,
            )
        else:
            # Shared-creds template: trusted metadata + shared client_id.
            if not template.oauth_metadata:
                if created:
                    installation.delete()
                return Response(
                    {"detail": "Template is missing OAuth metadata"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            metadata = template.oauth_metadata
            try:
                client_id = _template_shared_client_id(template)
            except ValueError:
                if created:
                    installation.delete()
                return Response(
                    {"detail": "Template OAuth client is not configured"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            authorize_url = self._start_oauth_authorization(
                request,
                installation,
                metadata=metadata,
                client_id=client_id,
                redirect_uri=redirect_uri,
                install_source=install_source,
                posthog_code_callback_url=posthog_code_callback_url,
                web_return_path=data.get("return_path", ""),
                template=template,
            )
        except OAuthAuthorizeURLError as exc:
            logger.warning(
                "OAuth authorize URL build failed",
                template_id=str(template.id),
                error=str(exc),
            )
            if created:
                installation.delete()
            return Response({"detail": "Could not build OAuth authorize URL"}, status=status.HTTP_400_BAD_REQUEST)

        self._apply_gateway_options(installation, data)

        report_user_action(
            request.user,
            "mcp_store oauth started",
            properties={
                "server_name": template.name,
                "template_id": str(template.id),
                "install_source": install_source,
            },
            team=self.team,
            request=request,
        )
        return Response({"redirect_url": authorize_url}, status=status.HTTP_200_OK)

    @validated_request(
        InstallCustomSerializer,
        include_serializer_context=True,
        responses={
            200: OpenApiResponse(response=OAuthRedirectResponseSerializer),
            201: OpenApiResponse(response=MCPServerInstallationSerializer),
        },
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="install_custom",
        throttle_classes=[MCPOAuthBurstThrottle, MCPOAuthSustainedThrottle],
    )
    def install_custom(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        data = request.validated_data

        name = data["name"]
        url = data["url"]
        auth_type = data["auth_type"]
        api_key = data.get("api_key", "")
        description = data.get("description", "")
        user_client_id = (data.get("client_id") or "").strip()
        user_client_secret = (data.get("client_secret") or "").strip()
        scope = data.get("scope", "personal")
        self._require_admin_for_shared_scope(scope)
        # Connecting to a server a teammate already registered is not adding
        # one, so the team's custom-server setting does not apply.
        if not MCPGatewayServer.objects.for_team(self.team_id).filter(url=url).exists():
            self._require_custom_servers_allowed()
        self._validate_gateway_options(data)

        install_source = data.get("install_source", "posthog")
        posthog_code_callback_url = data.get("posthog_code_callback_url", "")
        # Linked from creation, so the row is never visible unlinked while OAuth discovery runs.
        server = data.get("gateway_server")
        connection_defaults = (
            {"gateway_server": server, "url_hidden_from_owner": server.created_by_id != request.user.id}
            if server is not None
            else {}
        )

        if auth_type == "oauth":
            return self._authorize_for_custom(
                request,
                name=name,
                mcp_url=url,
                description=description,
                user_client_id=user_client_id,
                user_client_secret=user_client_secret,
                install_source=install_source,
                posthog_code_callback_url=posthog_code_callback_url,
                scope=scope,
                gateway_options=data,
                connection_defaults=connection_defaults,
            )
        if auth_type == "api_key":
            self._require_server_enabled_for_team(url, allow_admin_posture_override=True)
            sensitive_config: SensitiveConfig = {}
            if api_key:
                sensitive_config["api_key"] = api_key

            lookup: dict[str, Any] = {"team_id": self.team_id, "url": url, "scope": scope}
            if scope == "personal":
                lookup["user"] = request.user
            installation, created = MCPServerInstallation.objects.get_or_create(
                **lookup,
                defaults={
                    **({"user": request.user} if scope == "shared" else {}),
                    "display_name": name,
                    "description": description,
                    "auth_type": "api_key",
                    "sensitive_configuration": sensitive_config,
                    **connection_defaults,
                },
            )

            if not created:
                return Response({"detail": "This server URL is already installed."}, status=status.HTTP_400_BAD_REQUEST)

            self._apply_gateway_options(installation, data)

            transaction.on_commit(lambda: sync_installation_tools_task.delay(str(installation.id)))

            logger.info(
                "MCP server installed via API key",
                server_name=name,
                server_url=mcp_url_origin(url),
                install_source=install_source,
                team_id=self.team_id,
            )
            report_user_action(
                request.user,
                "mcp_store server installed",
                properties={
                    "server_name": name,
                    "installation_id": str(installation.id),
                    "gateway_server_id": str(installation.gateway_server_id)
                    if installation.gateway_server_id
                    else None,
                    "server_url": mcp_url_origin(url),
                    "auth_type": "api_key",
                    "install_source": install_source,
                    "source": "custom",
                },
                team=self.team,
                request=request,
            )

            result_serializer = MCPServerInstallationSerializer(installation, context=self.get_serializer_context())
            return Response(result_serializer.data, status=status.HTTP_201_CREATED)

        return Response(status=status.HTTP_400_BAD_REQUEST)

    def _authorize_for_custom(
        self,
        request: Request,
        *,
        name: str,
        mcp_url: str,
        description: str,
        user_client_id: str = "",
        user_client_secret: str = "",
        install_source: str = "posthog",
        posthog_code_callback_url: str = "",
        scope: str = "personal",
        gateway_options: dict | None = None,
        connection_defaults: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Kick off an OAuth flow for a user-added MCP server.

        If the user supplied a ``client_id``, we trust their credentials and
        skip DCR. Otherwise we run a per-user Dynamic Client Registration so
        every installation has its own client_id — the upstream provider can
        then quarantine a single abusive user without breaking everyone else.
        """
        if blocked_response := self._validate_mcp_url_or_error_response(mcp_url):
            return blocked_response
        self._require_server_enabled_for_team(mcp_url, allow_admin_posture_override=True)

        redirect_uri = _get_oauth_redirect_uri()

        lookup: dict[str, Any] = {"team_id": self.team_id, "url": mcp_url, "scope": scope}
        if scope == "personal":
            lookup["user"] = request.user
        installation, created = MCPServerInstallation.objects.get_or_create(
            **lookup,
            defaults={
                **({"user": request.user} if scope == "shared" else {}),
                "display_name": name,
                "description": description,
                "auth_type": "oauth",
                **(connection_defaults or {}),
            },
        )
        # A pre-existing shared row may belong to another member; block a non-owner
        # from swapping its DCR client / clearing its tokens via reinstall.
        if not created:
            self._assert_shared_mutation_allowed(installation)
            self._reset_recycled_installation(installation, auth_type="oauth")

        try:
            metadata = discover_oauth_metadata(mcp_url)
        except Exception as e:
            logger.exception("OAuth discovery failed", server_url=mcp_url_origin(mcp_url), error=str(e))
            if created:
                installation.delete()
            return Response({"detail": _oauth_discovery_failed_detail(e)}, status=status.HTTP_400_BAD_REQUEST)

        issuer_url = metadata.get("issuer", "")
        if not issuer_url:
            if created:
                installation.delete()
            return Response({"detail": "Could not determine OAuth issuer"}, status=status.HTTP_400_BAD_REQUEST)

        # Resolve per-installation client credentials: either user-supplied or fresh DCR.
        dcr_client_secret: str | None = None
        token_endpoint_auth_method = "none"
        if user_client_id:
            client_id = user_client_id
            dcr_is_user_provided = True
            try:
                token_endpoint_auth_method = select_token_endpoint_auth_method(
                    metadata, has_client_secret=bool(user_client_secret)
                )
            except ValueError as e:
                logger.warning(
                    "OAuth token endpoint auth method unsupported", server_url=mcp_url_origin(mcp_url), error=str(e)
                )
                if created:
                    installation.delete()
                return Response(
                    {"detail": "OAuth token endpoint auth method is not supported."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            try:
                registration = self._register_dcr_client_or_raise(metadata, redirect_uri, server_url=mcp_url)
            except DCRNotSupportedError:
                if created:
                    installation.delete()
                return Response(
                    {"detail": "This MCP server does not support Dynamic Client Registration (DCR)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except DCRRegistrationFailedError as e:
                if created:
                    installation.delete()
                return Response({"detail": _dcr_failed_detail(e)}, status=status.HTTP_400_BAD_REQUEST)
            client_id = registration.client_id
            dcr_client_secret = registration.client_secret
            token_endpoint_auth_method = registration.token_endpoint_auth_method
            dcr_is_user_provided = False

        # Cache the (non-secret) discovery metadata and the per-user creds on
        # the installation itself so refresh + reconnect don't re-run discovery.
        installation.oauth_issuer_url = issuer_url
        installation.oauth_metadata = metadata

        sensitive = dict(installation.sensitive_configuration or {})
        if not created:
            # Re-install replaces the per-user DCR client, which invalidates any
            # tokens that were minted against the old client. Drop them and flag
            # the installation as needing reauth until the new callback completes,
            # so the UI + agent see pending_oauth=True in the interim.
            for stale_key in ("access_token", "refresh_token", "token_retrieved_at", "expires_in"):
                sensitive.pop(stale_key, None)
            sensitive["needs_reauth"] = True
        sensitive["dcr_client_id"] = client_id
        sensitive["dcr_is_user_provided"] = dcr_is_user_provided
        sensitive["dcr_token_endpoint_auth_method"] = token_endpoint_auth_method
        # A user-supplied secret without a user-supplied client_id is discarded;
        # it would never pair with the DCR-minted client_id.
        effective_secret = user_client_secret if dcr_is_user_provided else dcr_client_secret
        if effective_secret:
            sensitive["dcr_client_secret"] = effective_secret
        else:
            sensitive.pop("dcr_client_secret", None)
        installation.sensitive_configuration = sensitive
        installation.save(
            update_fields=[
                "oauth_issuer_url",
                "oauth_metadata",
                "sensitive_configuration",
                "updated_at",
            ]
        )

        try:
            authorize_url = self._start_oauth_authorization(
                request,
                installation,
                metadata=metadata,
                client_id=client_id,
                redirect_uri=redirect_uri,
                install_source=install_source,
                posthog_code_callback_url=posthog_code_callback_url,
                web_return_path=(gateway_options or {}).get("return_path", ""),
            )
        except OAuthAuthorizeURLError as exc:
            if created:
                installation.delete()
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        self._apply_gateway_options(installation, gateway_options or {})

        return Response({"redirect_url": authorize_url}, status=status.HTTP_200_OK)

    @validated_request(query_serializer=AuthorizeQuerySerializer)
    @action(
        detail=False,
        methods=["get"],
        url_path="authorize",
        throttle_classes=[MCPOAuthBurstThrottle, MCPOAuthSustainedThrottle],
    )
    def authorize(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        """Start (or re-start) an OAuth flow.

        Pass ``template_id`` to (re)connect a catalog template, or
        ``installation_id`` to reconnect an existing custom install using its
        cached metadata and per-user DCR creds.
        """
        query = request.validated_query_data
        install_source = query.get("install_source", "posthog")
        posthog_code_callback_url = query.get("posthog_code_callback_url", "")
        web_return_path = query.get("return_path", "")

        if posthog_code_callback_url and not _is_valid_posthog_code_callback_url(posthog_code_callback_url):
            return Response({"detail": "Invalid callback URL"}, status=status.HTTP_400_BAD_REQUEST)

        if template_id := query.get("template_id"):
            return self._authorize_for_template(
                request,
                template_id=template_id,
                install_source=install_source,
                posthog_code_callback_url=posthog_code_callback_url,
                web_return_path=web_return_path,
            )

        installation_id = query.get("installation_id")
        return self._authorize_for_installation(
            request,
            installation_id=installation_id,
            install_source=install_source,
            posthog_code_callback_url=posthog_code_callback_url,
            web_return_path=web_return_path,
        )

    def _authorize_for_template(
        self,
        request: Request,
        *,
        template_id: Any,
        install_source: str,
        posthog_code_callback_url: str,
        installation: MCPServerInstallation | None = None,
        web_return_path: str = "",
    ) -> HttpResponse:
        try:
            template = MCPServerTemplate.available_for_team(self.team_id).get(id=template_id)
        except MCPServerTemplate.DoesNotExist:
            return Response({"detail": "Template not found"}, status=status.HTTP_404_NOT_FOUND)
        self._require_server_enabled_for_team(template.url)

        if installation is None:
            # Direct marketplace (re)connect keyed on template — always the
            # personal row. Scope must be in the lookup: a user can own both a
            # personal and a shared row for the same URL, so (team, user, url)
            # alone is no longer unique and would raise MultipleObjectsReturned.
            installation, _ = MCPServerInstallation.objects.get_or_create(
                team_id=self.team_id,
                user=cast(User, request.user),
                url=template.url,
                scope="personal",
                defaults={
                    "template": template,
                    "display_name": template.name,
                    "description": template.description,
                    "auth_type": template.auth_type,
                },
            )
        if installation.template_id != template.id:
            installation.template = template
            installation.save(update_fields=["template", "updated_at"])

        # Resolve the metadata + client_id the authorize URL needs.
        # Shared-creds templates: admin-seeded template fields.
        # DCR templates: per-installation state cached during install. If it's
        # missing (rare — implies an install was interrupted), discover fresh
        # from the MCP server URL rather than making the user reinstall.
        if _template_uses_dcr(template):
            sensitive = installation.sensitive_configuration or {}
            client_id = sensitive.get("dcr_client_id", "")
            if not client_id:
                return Response(
                    {"detail": "Installation is missing OAuth state — reinstall the server"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            metadata = installation.oauth_metadata or {}
            if not metadata:
                try:
                    metadata = discover_oauth_metadata(template.url)
                except Exception as e:
                    logger.exception(
                        "OAuth discovery failed during DCR template reconnect",
                        template_id=str(template.id),
                        server_url=template.url,
                        error=str(e),
                    )
                    return Response({"detail": _oauth_discovery_failed_detail(e)}, status=status.HTTP_400_BAD_REQUEST)
                installation.oauth_metadata = metadata
                installation.save(update_fields=["oauth_metadata", "updated_at"])
        else:
            if not template.oauth_metadata:
                return Response({"detail": "Template missing OAuth metadata"}, status=status.HTTP_400_BAD_REQUEST)
            metadata = template.oauth_metadata
            try:
                client_id = _template_shared_client_id(template)
            except ValueError:
                return Response(
                    {"detail": "Template OAuth client is not configured"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            authorize_url = self._start_oauth_authorization(
                request,
                installation,
                metadata=metadata,
                client_id=client_id,
                redirect_uri=_get_oauth_redirect_uri(),
                install_source=install_source,
                posthog_code_callback_url=posthog_code_callback_url,
                web_return_path=web_return_path,
                template=template,
            )
        except OAuthAuthorizeURLError as exc:
            logger.warning(
                "OAuth authorize URL build failed",
                template_id=str(template.id),
                error=str(exc),
            )
            return Response({"detail": "Could not build OAuth authorize URL"}, status=status.HTTP_400_BAD_REQUEST)

        link_installation_to_gateway(installation, created_by=cast(User, request.user))

        report_user_action(
            request.user,
            "mcp_store oauth started",
            properties={
                "server_name": template.name,
                "template_id": str(template.id),
                "install_source": install_source,
            },
            team=self.team,
            request=request,
        )

        return _oauth_authorize_response(authorize_url, install_source)

    def _authorize_for_installation(
        self,
        request: Request,
        *,
        installation_id: Any,
        install_source: str,
        posthog_code_callback_url: str,
        web_return_path: str = "",
    ) -> HttpResponse:
        """Reconnect an existing installation — typically for a custom (non-template) OAuth install.

        Uses the per-installation cached OAuth metadata and `sensitive_configuration["dcr_client_id"]`
        rather than re-running discovery/DCR. If the installation belongs to a template,
        we redirect through the template path so shared client creds are used.
        """
        try:
            installation = MCPServerInstallation.objects.get(
                id=installation_id, team_id=self.team_id, user=request.user.id
            )
        except MCPServerInstallation.DoesNotExist:
            return Response({"detail": "Installation not found"}, status=status.HTTP_404_NOT_FOUND)

        if installation.template_id:
            return self._authorize_for_template(
                request,
                template_id=installation.template_id,
                install_source=install_source,
                posthog_code_callback_url=posthog_code_callback_url,
                installation=installation,
                web_return_path=web_return_path,
            )

        if blocked_response := self._validate_mcp_url_or_error_response(installation.url):
            return blocked_response
        self._require_server_enabled_for_team(installation.url)

        metadata = installation.oauth_metadata or {}
        sensitive = installation.sensitive_configuration or {}
        client_id = sensitive.get("dcr_client_id", "")
        if not metadata or not client_id:
            return Response(
                {"detail": "Installation is missing OAuth state — reinstall the server"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            authorize_url = self._start_oauth_authorization(
                request,
                installation,
                metadata=metadata,
                client_id=client_id,
                redirect_uri=_get_oauth_redirect_uri(),
                install_source=install_source,
                posthog_code_callback_url=posthog_code_callback_url,
                web_return_path=web_return_path,
            )
        except OAuthAuthorizeURLError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        link_installation_to_gateway(installation, created_by=cast(User, request.user))

        return _oauth_authorize_response(authorize_url, install_source)

    @extend_schema(responses={200: OpenApiResponse(response=AvailableToolsResponseSerializer)})
    @action(detail=False, methods=["get"], url_path="available_tools", pagination_class=None)
    def available_tools(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Every tool the caller can currently reach, across all their connections.

        One request instead of one per connection: an agent surface resolving its
        tool list on each session cannot afford a fan-out. `do_not_use` and removed
        tools are omitted — an agent should not see what it cannot call — while
        `needs_approval` tools are listed with their state so the caller can explain
        the block rather than report the capability as missing.
        """
        user = cast(User, request.user)
        installations = (
            self._within_run_allowlist(MCPServerInstallation.objects.filter(team_id=self.team_id, is_enabled=True))
            .filter(Q(user=user) | Q(scope="shared"))
            .filter(Q(gateway_server__isnull=True) | Q(gateway_server__is_team_enabled=True))
            .exclude(gateway_server__member_revocations__user=user)
            .select_related("template", "gateway_server", "linked_user_integration")
            .prefetch_related("tools")
            .order_by("id")
        )

        # Decide slug ambiguity over every connection the caller can address, ignoring
        # whether each is reachable today. Availability changes constantly — a token
        # expires, an admin flips a server off — and if it fed this decision, a
        # namespaced tool name could point at a different connection after a refresh.
        # This set only moves when someone adds or removes a connection.
        namespace_rows = (
            MCPServerInstallation.objects.filter(team_id=self.team_id)
            .filter(Q(user=user) | Q(scope="shared"))
            .select_related("template")
        )
        base_slug_counts: Counter[str] = Counter(
            _server_slug_base(_installation_display_name(row), row.url) for row in namespace_rows
        )

        installation_rows = list(installations)
        eligible_sharer_ids = eligible_credential_owners(
            {row.user_id for row in installation_rows if row.scope == "shared" and row.user_id != user.id},
            self.team_id,
        )
        servers: list[dict[str, Any]] = []
        for installation in installation_rows:
            # The same credential checks `call_tool` runs, so the list can never
            # advertise a connection the call path would immediately reject.
            if (
                installation.scope == "shared"
                and installation.user_id != user.id
                and installation.user_id not in eligible_sharer_ids
            ):
                continue
            ok, _error = validate_installation_auth(installation)
            if not ok:
                continue
            if installation.user_id != user.id and is_posthog_installation(installation):
                continue

            states = resolve_member_tool_states(
                str(installation.id),
                installation.team_id,
                installation.gateway_server_id,
                user.id,
            )
            tools = [
                {
                    "name": tool.tool_name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                    "annotations": tool.annotations,
                    "approval_state": states.get(tool.tool_name, "needs_approval"),
                }
                for tool in installation.tools.all()
                if tool.removed_at is None and states.get(tool.tool_name, "needs_approval") != "do_not_use"
            ]
            if not tools:
                continue

            name = _installation_display_name(installation)
            base = _server_slug_base(name, installation.url)
            servers.append(
                {
                    "installation_id": installation.id,
                    "name": name,
                    "slug": _disambiguated_server_slug(base, installation.id) if base_slug_counts[base] > 1 else base,
                    "tools": sorted(tools, key=lambda t: t["name"]),
                }
            )

        return Response(AvailableToolsResponseSerializer({"servers": servers}).data)

    @extend_schema(responses={200: OpenApiResponse(response=MCPServerInstallationToolSerializer(many=True))})
    @action(detail=True, methods=["get"], url_path="tools")
    def list_tools(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        installation = self.get_object()
        include_removed = request.query_params.get("include_removed") == "1"
        queryset = installation.tools.order_by("tool_name")
        if not include_removed:
            queryset = queryset.filter(removed_at__isnull=True)
        serializer = MCPServerInstallationToolSerializer(
            queryset,
            many=True,
            context=self._tool_serializer_context(installation),
        )
        return Response({"results": serializer.data})

    @validated_request(
        ToolApprovalUpdateSerializer,
        responses={200: OpenApiResponse(response=MCPServerInstallationToolSerializer)},
    )
    @action(
        detail=True,
        methods=["patch"],
        url_path=r"tools/(?P<tool_name>[^/]+)",
    )
    def update_tool_approval(self, request: Request, tool_name: str, *args: Any, **kwargs: Any) -> Response:
        installation = self.get_object()
        try:
            tool = installation.tools.get(tool_name=tool_name)
        except MCPServerInstallationTool.DoesNotExist:
            return Response({"detail": "Tool not found"}, status=status.HTTP_404_NOT_FOUND)

        new_state = request.validated_data["approval_state"]
        if installation.gateway_server_id:
            policy_context = PolicyContext(
                team_id=self.team_id,
                caller=GatewayCaller(kind="member", user_id=cast(User, request.user).id),
                gateway_server=installation.gateway_server,
                installation=installation,
            )
            team_state = policy_context.team_state(tool.tool_name, tool.annotations)
            if not is_policy_state_allowed(new_state, team_state):
                raise serializers.ValidationError(
                    {
                        "approval_state": (
                            "A team admin set a stricter ceiling for this tool. "
                            "Choose the ceiling or a more restrictive state."
                        )
                    }
                )
        if tool.approval_state != new_state:
            tool.approval_state = new_state
            tool.save(update_fields=["approval_state", "updated_at"])
            self._mirror_tool_approval_to_gateway(installation, tool.tool_name, new_state)
            report_user_action(
                request.user,
                "mcp_store tool approval changed",
                properties={
                    "server_name": _installation_name(installation),
                    "server_url": mcp_url_origin(installation.url),
                    "tool_name": tool.tool_name,
                    "approval_state": new_state,
                },
                team=self.team,
                request=request,
            )

        return Response(
            MCPServerInstallationToolSerializer(
                tool,
                context=self._tool_serializer_context(installation),
            ).data
        )

    def _mirror_tool_approval_to_gateway(
        self, installation: MCPServerInstallation, tool_name: str, new_state: str
    ) -> None:
        """Keep the gateway policy row in sync with the legacy per-installation
        approval toggle: an installation's states are the owner's member scope."""
        if not installation.gateway_server_id:
            return
        policy_team_id = resolve_effective_team_id(installation.team_id)
        MCPToolPolicy.objects.for_team(policy_team_id, canonical=True).update_or_create(
            team_id=policy_team_id,
            gateway_server_id=installation.gateway_server_id,
            tool_name=tool_name,
            scope_type="member",
            scope_user=installation.user,
            scope_service_account=None,
            defaults={"state": new_state},
        )

    @extend_schema(responses={200: OpenApiResponse(response=MCPServerInstallationToolSerializer(many=True))})
    @action(
        detail=True,
        methods=["post"],
        url_path="tools/refresh",
        throttle_classes=[MCPOAuthBurstThrottle, MCPOAuthSustainedThrottle],
    )
    def refresh_tools(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        installation = self.get_object()
        if not installation.is_enabled:
            return Response({"detail": "Installation is disabled"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            sync_installation_tools(installation)
        except ToolsFetchError as exc:
            logger.warning(
                "Tools refresh failed",
                installation_id=str(installation.id),
                error=str(exc),
            )
            return Response(
                {"detail": "Could not refresh tools from the upstream MCP server"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        queryset = installation.tools.filter(removed_at__isnull=True).order_by("tool_name")
        serializer = MCPServerInstallationToolSerializer(
            queryset,
            many=True,
            context=self._tool_serializer_context(installation),
        )
        return Response({"results": serializer.data})


def _installation_name(installation: MCPServerInstallation) -> str:
    if installation.display_name:
        return installation.display_name
    if installation.template:
        return installation.template.name
    return mcp_url_origin(installation.url)


class MCPOAuthRedirectViewSet(viewsets.ViewSet):
    """Team-agnostic public OAuth callback endpoint.

    OAuth providers redirect here after authorization. This endpoint
    validates the state token, exchanges the code for tokens, and
    redirects to the originating client (PostHog web or PostHog Desktop).
    """

    # Use SessionAuthentication; leave permission_classes empty for uniform 400s, not 401s
    permission_classes: list = []
    authentication_classes = [SessionAuthentication]
    throttle_classes = [MCPOAuthRedirectBurstThrottle, MCPOAuthRedirectSustainedThrottle]
    _ip_restrictions_use_view_scope = True

    def list(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        state_token = request.query_params.get("state")
        if not state_token:
            return Response({"detail": "Missing state parameter"}, status=status.HTTP_400_BAD_REQUEST)

        oauth_state = self._consume_oauth_state(request, state_token)
        if not oauth_state:
            return Response({"detail": "Invalid or expired OAuth state"}, status=status.HTTP_400_BAD_REQUEST)

        installation = oauth_state.installation
        install_source = oauth_state.install_source
        posthog_code_callback_url = oauth_state.posthog_code_callback_url
        web_return_path = oauth_state.web_return_path
        template = oauth_state.template
        server_name = template.name if template else _installation_name(installation)
        server_identifier = str(template.id) if template else str(installation.id)

        enforce_issuer = settings.MCP_STORE_ENFORCE_OAUTH_RESPONSE_ISSUER
        issuer_problem = oauth_response_issuer_problem(
            oauth_state.expected_oauth_issuer,
            oauth_state.oauth_response_issuer_required,
            request.query_params.getlist("iss"),
        )
        if issuer_problem:
            logger.warning(
                "mcp_oauth_response_issuer_invalid",
                reason=issuer_problem,
                enforced=enforce_issuer,
                installation_id=installation.id,
                template_id=template.id if template else None,
            )
            if enforce_issuer:
                return self._build_oauth_redirect(
                    install_source,
                    installation,
                    error="Could not verify the OAuth response. Reconnect the server and try again.",
                    posthog_code_callback_url=posthog_code_callback_url,
                    web_return_path=web_return_path,
                )

        error = request.query_params.get("error")
        if error:
            logger.warning("OAuth redirect: provider error", error=error)
            error_msg = "cancelled" if error == "access_denied" else error
            report_user_action(
                installation.user,
                "mcp_store oauth failed",
                properties={
                    "server_name": server_name,
                    "template_id": str(template.id) if template else "",
                    "installation_id": str(installation.id),
                    "error": error_msg,
                    "install_source": install_source,
                },
                team=installation.team,
                request=request,
            )
            return self._build_oauth_redirect(
                install_source,
                installation,
                error=error_msg,
                posthog_code_callback_url=posthog_code_callback_url,
                web_return_path=web_return_path,
            )

        code = request.query_params.get("code")
        if not code:
            logger.warning(
                "OAuth redirect: missing authorization code",
                server_url=mcp_url_origin(installation.url),
                install_source=install_source,
            )
            return self._build_oauth_redirect(
                install_source,
                installation,
                error="Missing authorization code",
                posthog_code_callback_url=posthog_code_callback_url,
                web_return_path=web_return_path,
            )

        try:
            self._exchange_and_store_tokens(
                installation,
                code,
                oauth_state.pkce_verifier,
                expected_token_endpoint=oauth_state.expected_token_endpoint,
            )
        except OAuthTokenExchangeError:
            logger.exception(
                "OAuth redirect: token exchange failed",
                server_url=mcp_url_origin(installation.url),
                installation_id=str(installation.id),
            )
            report_user_action(
                installation.user,
                "mcp_store oauth failed",
                properties={
                    "server_name": server_name,
                    "template_id": str(template.id) if template else "",
                    "installation_id": server_identifier,
                    "error": "token_exchange_failed",
                    "install_source": install_source,
                },
                team=installation.team,
                request=request,
            )
            return self._build_oauth_redirect(
                install_source,
                installation,
                error="token_exchange_failed",
                posthog_code_callback_url=posthog_code_callback_url,
                web_return_path=web_return_path,
            )

        # Tool sync runs in the background so a slow upstream can't block the OAuth redirect.
        transaction.on_commit(lambda: sync_installation_tools_task.delay(str(installation.id)))

        logger.info(
            "MCP server installed via OAuth",
            server_name=server_name,
            server_url=mcp_url_origin(installation.url),
            install_source=install_source,
            team_id=installation.team_id,
        )
        report_user_action(
            installation.user,
            "mcp_store server installed",
            properties={
                "server_name": server_name,
                "template_id": str(template.id) if template else "",
                "installation_id": str(installation.id),
                "gateway_server_id": str(installation.gateway_server_id) if installation.gateway_server_id else None,
                "server_url": mcp_url_origin(installation.url),
                "auth_type": "oauth",
                "install_source": install_source,
                "source": "template" if template else "custom",
            },
            team=installation.team,
            request=request,
        )

        return self._build_oauth_redirect(
            install_source,
            installation,
            posthog_code_callback_url=posthog_code_callback_url,
            web_return_path=web_return_path,
        )

    def _consume_oauth_state(self, request: Request, state_token: str) -> MCPOAuthState | None:
        # Only allow the user who created the state to redeem it. Prevents CSRF or session fixation.
        dev_mode = is_dev_mode()
        is_authenticated = bool(request.user and request.user.is_authenticated)
        if not is_authenticated and not dev_mode:
            logger.warning("OAuth redirect: unauthenticated callback")
            return None

        token_hash = _hash_oauth_state_token(state_token)
        now = timezone.now()
        state_filters: dict[str, Any] = {
            "token_hash": token_hash,
            "consumed_at__isnull": True,
        }
        if dev_mode:
            ownership_filter = Q(install_source="posthog-code", created_by__isnull=False)
            if is_authenticated:
                ownership_filter |= Q(created_by=request.user)
        else:
            ownership_filter = Q(created_by=request.user)

        with transaction.atomic():
            # Lock only the oauth_state row. `template` is nullable, so the
            # select_related join is a LEFT OUTER JOIN — Postgres rejects
            # FOR UPDATE on the nullable side of an outer join, so scope the lock with `of=`.
            oauth_state = (
                MCPOAuthState.objects.select_for_update(of=("self",))
                .select_related("installation__team", "installation__user", "template")
                .filter(ownership_filter, **state_filters)
                .first()
            )
            if not oauth_state or oauth_state.expires_at <= now:
                logger.warning("OAuth redirect: state missing, expired, or owned by a different user")
                return None

            request_user_id = getattr(request.user, "id", None)
            if (
                dev_mode
                and oauth_state.install_source == "posthog-code"
                and oauth_state.created_by_id != request_user_id
            ):
                # Code's dev callback crosses into the system browser, which
                # does not share the API client's local PostHog session.
                logger.info("OAuth redirect: allowing PostHog Code callback without user binding in dev mode")

            enforce_ip_restrictions(
                request,
                request.user if is_authenticated else oauth_state.installation.user,
                organization_id=str(oauth_state.installation.team.organization_id),
            )
            oauth_state.consumed_at = now
            oauth_state.save(update_fields=["consumed_at", "updated_at"])
            return oauth_state

    @staticmethod
    def _exchange_and_store_tokens(
        installation: MCPServerInstallation,
        code: str,
        pkce_verifier: str,
        *,
        expected_token_endpoint: str,
    ) -> None:
        redirect_uri = _get_oauth_redirect_uri()
        token_data = exchange_oauth_token(
            installation=installation,
            code=code,
            pkce_verifier=pkce_verifier,
            redirect_uri=redirect_uri,
            is_https=_is_https,
            expected_token_endpoint=expected_token_endpoint,
        )

        access_token = token_data.get("access_token")
        if not access_token:
            raise OAuthTokenExchangeError("No access token in response")

        # Preserve non-token state (DCR creds, api_key leftovers, etc.); reset
        # needs_reauth on successful reconnect.
        sensitive: dict = dict(installation.sensitive_configuration or {})
        sensitive.pop("needs_reauth", None)
        sensitive["access_token"] = access_token
        sensitive["token_retrieved_at"] = int(time.time())
        if refresh_token := token_data.get("refresh_token"):
            sensitive["refresh_token"] = refresh_token
        if expires_in := token_data.get("expires_in"):
            sensitive["expires_in"] = expires_in

        installation.sensitive_configuration = sensitive
        # The member's own token replaces the account link, so the installation is theirs to share.
        installation.linked_user_integration = None
        installation.connected_from_link_at = None
        installation.save(
            update_fields=["sensitive_configuration", "linked_user_integration", "connected_from_link_at", "updated_at"]
        )

    @staticmethod
    def _build_oauth_redirect(
        install_source: str,
        installation: MCPServerInstallation,
        *,
        team_id: int | None = None,
        error: str | None = None,
        posthog_code_callback_url: str = "",
        web_return_path: str = "",
    ) -> HttpResponse:
        if install_source == "posthog-code" and posthog_code_callback_url:
            params = {"status": "error", "error": error} if error else {"status": "success"}
            separator = "&" if "?" in posthog_code_callback_url else "?"
            redirect_url = f"{posthog_code_callback_url}{separator}{urlencode(params)}"
        else:
            result_param = "oauth_error=true" if error else "oauth_complete=true"
            if web_return_path and _is_valid_web_return_path(web_return_path):
                parsed_return_path = urlsplit(web_return_path)
                callback_key = "oauth_error" if error else "oauth_complete"
                query = [
                    (key, value)
                    for key, value in parse_qsl(parsed_return_path.query, keep_blank_values=True)
                    if key not in {"oauth_complete", "oauth_error"}
                ]
                query.append((callback_key, "true"))
                return_path = urlunsplit(
                    ("", "", parsed_return_path.path, urlencode(query), parsed_return_path.fragment)
                )
                redirect_url = f"{settings.SITE_URL}{return_path}"
            else:
                fallback_team_id = installation.team_id if installation else team_id
                redirect_url = f"{settings.SITE_URL}/project/{fallback_team_id}/settings/mcp-servers?{result_param}"

        response = HttpResponse(status=302)
        response["Location"] = redirect_url
        return response
