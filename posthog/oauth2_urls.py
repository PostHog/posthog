from django.urls import path, re_path
from django.views.generic.base import RedirectView

from posthog.api.agent_registration import AgentClaimViewSet
from posthog.api.oauth import (
    DynamicClientRegistrationView,
    OAuthAuthorizationServerMetadataView,
    OAuthAuthorizationView,
    OAuthConnectDiscoveryInfoView,
    OAuthDeviceAuthorizationView,
    OAuthIntrospectTokenView,
    OAuthJwksInfoView,
    OAuthProtectedResourceMetadataView,
    OAuthRevokeTokenView,
    OAuthTokenView,
    OAuthUserInfoView,
)
from posthog.api.oauth.cimd_verification_check import CIMDVerificationCheckView
from posthog.api.oauth.ema_issuer import EmaTrustedIssuerView
from posthog.api.oauth.metadata import AGENT_AUTH_SKILL_URL
from posthog.api.oauth.scope_reference import OAuthScopeReferenceView
from posthog.utils import opt_slash_path

app_name = "oauth2_provider"  # We need this to match the namepace of django-oauth-toolkit for reverse lookups within their views to work

urlpatterns = [
    opt_slash_path("oauth/authorize", OAuthAuthorizationView.as_view(), name="authorize"),
    opt_slash_path("oauth/token", OAuthTokenView.as_view(), name="token"),
    opt_slash_path("oauth/revoke", OAuthRevokeTokenView.as_view(), name="revoke"),
    opt_slash_path("oauth/introspect", OAuthIntrospectTokenView.as_view(), name="introspect"),
    opt_slash_path("oauth/device-authorization", OAuthDeviceAuthorizationView.as_view(), name="device-authorization"),
    opt_slash_path("oauth/agent-claim", AgentClaimViewSet.as_view({"post": "create"}), name="agent-claim"),
    re_path(
        r"^\.well-known/openid-configuration/?$",
        OAuthConnectDiscoveryInfoView.as_view(),
        name="oidc-connect-discovery-info",
    ),
    re_path(
        r"^\.well-known/oauth-authorization-server/?$",
        OAuthAuthorizationServerMetadataView.as_view(),
        name="oauth-authorization-server-metadata",
    ),
    re_path(
        r"^\.well-known/oauth-protected-resource/?$",
        OAuthProtectedResourceMetadataView.as_view(),
        name="oauth-protected-resource-metadata",
    ),
    # Agents that look for the manifest at the service root, the auth.md convention, reach the shared copy.
    path("auth.md", RedirectView.as_view(url=AGENT_AUTH_SKILL_URL, permanent=True), name="auth-md-manifest"),
    path(".well-known/jwks.json", OAuthJwksInfoView.as_view(), name="jwks-info"),
    opt_slash_path("oauth/userinfo", OAuthUserInfoView.as_view(), name="user-info"),
    opt_slash_path("oauth/register", DynamicClientRegistrationView.as_view(), name="register"),
    opt_slash_path("oauth/scopes", OAuthScopeReferenceView.as_view(), name="scopes"),
    opt_slash_path(
        "oauth/cimd/verification-token-check",
        CIMDVerificationCheckView.as_view(),
        name="cimd-verification-token-check",
    ),
    opt_slash_path("oauth/ema/trusted-issuer", EmaTrustedIssuerView.as_view(), name="ema-trusted-issuer"),
]
