import os
import re
import json
import time
import uuid
import posixpath
from collections.abc import Callable
from contextlib import nullcontext, suppress
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache, partial
from ipaddress import ip_address, ip_network
from typing import Any, Optional, cast
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib import auth
from django.contrib.auth import BACKEND_SESSION_KEY, logout
from django.contrib.auth.middleware import AuthenticationMiddleware as DjangoAuthenticationMiddleware
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import MiddlewareNotUsed
from django.db import (
    connection,
    connections as db_connections,
)
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseNotFound, JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve
from django.utils.cache import add_never_cache_headers
from django.utils.deprecation import MiddlewareMixin
from django.utils.functional import SimpleLazyObject
from django.utils.http import escape_leading_slashes, http_date, url_has_allowed_host_and_scheme

import requests
import structlog
import posthoganalytics
from django_prometheus.middleware import Metrics
from loginas.utils import is_impersonated_session
from opentelemetry import trace
from prometheus_client import Counter, Histogram
from rest_framework.exceptions import PermissionDenied, ValidationError
from social_core.backends.utils import load_backends
from social_core.exceptions import AuthCanceled, AuthException, AuthFailed, AuthStateForbidden, AuthStateMissing
from statshog.defaults.django import statsd

from posthog.api.current_alias_deprecation import add_current_alias_deprecation_headers, successor_url
from posthog.api.current_alias_usage import record_scope_usage
from posthog.api.shared import UserBasicSerializer
from posthog.clickhouse.client.execute import clickhouse_query_counter
from posthog.clickhouse.query_tagging import QueryCounter, get_query_tag_value, reset_query_tags, tag_queries
from posthog.cloud_utils import is_cloud, is_dev_mode, is_hobby
from posthog.constants import AUTH_BACKEND_KEYS
from posthog.event_usage import get_event_source, get_mcp_properties, sanitize_header_value
from posthog.geoip import get_geoip_properties
from posthog.helpers.impersonation import (
    end_impersonation,
    get_original_user_from_session,
    get_original_user_id_from_session,
    record_impersonation_block,
)
from posthog.helpers.sso import (
    IMPERSONATED_SOCIAL_LINK_ERROR,
    account_link_failure_redirect_url,
    sso_failure_redirect_url,
)
from posthog.helpers.user_devices import set_known_device_cookie
from posthog.ingress.verify.schemes import hmac_sha256_signature, signatures_match
from posthog.ip_restrictions import enforce_ip_restrictions, get_restriction_client_ip
from posthog.models import Organization, Team, User
from posthog.models.activity_logging.utils import (
    ACTIVITY_LOG_CLIENT_HEADER,
    ACTIVITY_LOG_INTENT_HEADER,
    ActivityCredential,
    activity_storage,
    client_from_header,
    record_agent_intent,
)
from posthog.models.event.new_events_schema import (
    NEW_EVENTS_SCHEMA_COOKIE,
    NEW_EVENTS_SCHEMA_HEADER,
    new_events_schema_for_request,
)
from posthog.request_log_signal_handlers import CREDENTIAL_QUERY_PARAMS, REQUEST_CREDENTIAL_RESOLVER_ATTR
from posthog.session.activity import session_activity_credential
from posthog.settings import PROJECT_SWITCHING_TOKEN_ALLOWLIST, SITE_URL
from posthog.utils import get_ip_address, get_trusted_client_ip

from products.actions.backend.facade.api import find_action_team_id
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import (
    Action as AuthorizationAction,
    ResourceType,
)
from products.cohorts.backend.models.cohort import Cohort
from products.dashboards.backend.facade.api import find_dashboard_team_id
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.facade.mcp_intents import buffer_mcp_intent

from .auth import PersonalAPIKeyAuthentication

logger = structlog.get_logger(__name__)
oidc_logger = structlog.get_logger("posthog.auth.oidc")

# A finished request that grew the worker's RSS by at least this many MiB is logged as
# `request_memory_growth`. Tunable via env so the threshold can be tightened/relaxed in
# prod without a worker restart / code change. Set to 0 to log every request's growth
# (noisy — debugging only). Parsed defensively: a malformed value must never crash the
# module at import (which would take the worker down before it serves a request) — fall
# back to the default instead.
try:
    REQUEST_RSS_GROWTH_LOG_MB = float(os.getenv("WEB_REQUEST_RSS_GROWTH_LOG_MB", "100"))
except ValueError:
    REQUEST_RSS_GROWTH_LOG_MB = 100.0

# Page size is invariant for the lifetime of the process — hoist it so current_rss_mb()
# doesn't pay the sysconf syscall on every call. Fall back to 4096 (the common default)
# if sysconf is unavailable on the host (e.g. an exotic OS).
try:
    _PAGE_SIZE_BYTES: int = os.sysconf("SC_PAGE_SIZE")
except (OSError, ValueError):
    _PAGE_SIZE_BYTES = 4096


def current_rss_mb() -> float | None:
    """Resident set size of the current worker process in MiB, read from
    /proc/self/statm (field 2 = resident pages). Returns None when unavailable,
    e.g. on non-Linux dev machines where /proc is absent."""
    try:
        with open("/proc/self/statm") as statm:
            resident_pages = int(statm.read().split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return resident_pages * _PAGE_SIZE_BYTES / (1024 * 1024)


ALWAYS_ALLOWED_ENDPOINTS = [
    "static",
    "_health",
    "flags",
    "messaging-preferences",
    "i",
]

default_cookie_options = {
    "max_age": 365 * 24 * 60 * 60,  # one year
    "expires": None,
    "path": "/",
    "domain": "posthog.com",
    "secure": True,
    "samesite": "Strict",
}

cookie_api_paths_to_ignore = {"api", "flags", "scim"}

# Both regions share the `posthog.com` domain, so a browser signed in to both carries both of
# these, which is what lets the OAuth region picker tell one live region apart from two. The
# `ph_*` cookies above cannot: they are one slot, last writer wins.
REGION_AUTHENTICATED_COOKIES = {"US": "ph_authenticated_us", "EU": "ph_authenticated_eu"}


def region_authenticated_cookie_name() -> str | None:
    return REGION_AUTHENTICATED_COOKIES.get((settings.CLOUD_DEPLOYMENT or "").upper())


def session_age_for_user(user: User) -> int:
    org_id = user.current_organization_id
    if org_id:
        org_session_age = cache.get(f"org_session_age:{org_id}")
        if org_session_age is not None:
            return org_session_age
    return settings.SESSION_COOKIE_AGE


SIGNED_CLIENT_IP_MAX_AGE_SECONDS = 60
SIGNED_CLIENT_IP_MAX_CLOCK_SKEW_SECONDS = 5


class SignedClientIPOutcome(StrEnum):
    VALID = "valid"
    # The instance holds no signing key, which is the normal state outside PostHog Cloud.
    NOT_CONFIGURED = "not_configured"
    TIMESTAMP_OUT_OF_WINDOW = "timestamp_out_of_window"
    INVALID_INPUT = "invalid_input"
    BAD_SIGNATURE = "bad_signature"


# Alert on `valid` falling to zero while managed proxy traffic continues. Do not alert on the
# failure outcomes, because anyone can raise those by sending forged headers to the origin.
MANAGED_PROXY_CLIENT_IP_VERIFICATIONS = Counter(
    "posthog_managed_proxy_client_ip_verifications",
    "Verifications of the client IP that the managed reverse proxy signs, by outcome.",
    ["outcome"],
)

MCP_CLIENT_IP_VERIFICATIONS = Counter(
    "posthog_mcp_client_ip_verifications",
    "Verifications of the end user IP that the MCP server signs, by outcome.",
    ["outcome"],
)

MCP_CLIENT_IP_META_KEY = "HTTP_X_POSTHOG_MCP_CLIENT_IP"
MCP_CLIENT_IP_TIMESTAMP_META_KEY = "HTTP_X_POSTHOG_MCP_CLIENT_IP_TIMESTAMP"
MCP_CLIENT_IP_SIGNATURE_META_KEY = "HTTP_X_POSTHOG_MCP_CLIENT_IP_SIGNATURE"


def verify_signed_client_ip(
    ip: str | None, timestamp: str | None, signature: str | None, signing_keys: list[str]
) -> SignedClientIPOutcome:
    """Report whether the holder of one of `signing_keys` signed this client IP.

    The signer sends hex(HMAC-SHA256(key, f"{ip}:{timestamp}")) with the timestamp in unix seconds.
    The managed proxy Worker and the MCP server both sign in this format. A change to it must also go
    to them, or Django ignores the signed IP on every request.
    """
    keys = [key for key in signing_keys if key]
    if not keys:
        return SignedClientIPOutcome.NOT_CONFIGURED
    if not ip or not timestamp or not signature:
        return SignedClientIPOutcome.INVALID_INPUT
    # int() raises ValueError on very long digit strings, so check the length first.
    if len(timestamp) > 12 or not (timestamp.isascii() and timestamp.isdigit()):
        return SignedClientIPOutcome.INVALID_INPUT
    try:
        ip_address(ip)
    except ValueError:
        return SignedClientIPOutcome.INVALID_INPUT
    age_seconds = time.time() - int(timestamp)
    if not -SIGNED_CLIENT_IP_MAX_CLOCK_SKEW_SECONDS <= age_seconds <= SIGNED_CLIENT_IP_MAX_AGE_SECONDS:
        return SignedClientIPOutcome.TIMESTAMP_OUT_OF_WINDOW

    message = f"{ip}:{timestamp}".encode()
    provided = signature.lower()
    for key in keys:
        if signatures_match(hmac_sha256_signature(key, message), provided):
            return SignedClientIPOutcome.VALID
    return SignedClientIPOutcome.BAD_SIGNATURE


def pop_mcp_client_ip(request: HttpRequest) -> str | None:
    """Remove the MCP server's signed end user IP from the request, and return it when it verifies.

    The MCP server calls the API from inside the cluster, so REMOTE_ADDR is the MCP pod. The signed
    IP is the one the MCP server received from its own edge. Only the activity log uses it, so the
    request's X-Forwarded-For does not change.
    """
    ip = request.META.pop(MCP_CLIENT_IP_META_KEY, None)
    timestamp = request.META.pop(MCP_CLIENT_IP_TIMESTAMP_META_KEY, None)
    signature = request.META.pop(MCP_CLIENT_IP_SIGNATURE_META_KEY, None)
    if ip is None and timestamp is None and signature is None:
        return None
    # request.headers caches a copy of META on first access, and the pops above changed META.
    # Drop the cache so that a later reader cannot see the unverified values.
    request.__dict__.pop("headers", None)

    outcome = verify_signed_client_ip(ip, timestamp, signature, settings.MCP_CLIENT_IP_SIGNING_KEYS)
    MCP_CLIENT_IP_VERIFICATIONS.labels(outcome=outcome.value).inc()
    if outcome is SignedClientIPOutcome.VALID:
        # Keep the verified end-user IP on the request for the IP restriction checks, which run
        # after this middleware but still need to judge the MCP caller rather than the pod address.
        setattr(request, "verified_mcp_client_ip", ip)  # noqa: B010 — dynamic attr the stubs don't know
        return ip
    return None


class ManagedProxyClientIPMiddleware:
    """Use the client IP that the managed reverse proxy signed as the request's client IP.

    Envoy sets X-Forwarded-For to its peer, which is a Cloudflare edge for managed proxy traffic.
    Only a shared secret can recover the real client, because a Cloudflare edge range identifies
    Cloudflare and not PostHog's Worker: any Cloudflare tenant can point a zone at this origin.
    The ingress must therefore keep overwriting X-Forwarded-For rather than appending to it.

    After a valid signature, X-Forwarded-For holds only the signed IP, so get_ip_address,
    get_trusted_client_ip, axes, DRF throttles and the request log all see the real client.
    The rewrite goes into request.META because axes/ipware and the DRF throttles read
    HTTP_X_FORWARDED_FOR from META directly, which a request attribute would not reach.

    REMOTE_ADDR stays the transport peer. get_trusted_client_ip then returns the signed IP only
    when that peer is in TRUSTED_PROXIES, or when TRUST_ALL_PROXIES is set.

    Any other outcome keeps the edge IP and lets the request through. The edge IP comes from Envoy
    rather than from the client, so the fallback costs precision and not safety. A rejection would
    instead turn a key or Worker mistake into failed requests on a path that carries event capture.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        # Remove the headers on every request, so that no later code can read an unverified value.
        ip = request.META.pop("HTTP_X_POSTHOG_CLIENT_IP", None)
        timestamp = request.META.pop("HTTP_X_POSTHOG_CLIENT_IP_TIMESTAMP", None)
        signature = request.META.pop("HTTP_X_POSTHOG_CLIENT_IP_SIGNATURE", None)
        if ip is None and timestamp is None and signature is None:
            return self.get_response(request)

        outcome = verify_signed_client_ip(ip, timestamp, signature, settings.MANAGED_PROXY_SIGNING_KEYS)
        MANAGED_PROXY_CLIENT_IP_VERIFICATIONS.labels(outcome=outcome.value).inc()
        if outcome is SignedClientIPOutcome.VALID:
            request.META["HTTP_X_FORWARDED_FOR"] = ip
        # request.headers caches a copy of META on first access, and the pops above changed META.
        # Drop the cache so that a later reader sees the change.
        request.__dict__.pop("headers", None)
        return self.get_response(request)


class AllowIPMiddleware:
    def __init__(self, get_response):
        if not settings.ALLOWED_IP_BLOCKS and not settings.BLOCKED_GEOIP_REGIONS:
            # this will make Django skip this middleware for all future requests
            raise MiddlewareNotUsed()
        self.ip_blocks = settings.ALLOWED_IP_BLOCKS
        self.get_response = get_response

    def extract_client_ip(self, request: HttpRequest) -> str | None:
        return get_trusted_client_ip(request)

    def __call__(self, request: HttpRequest):
        response: HttpResponse = self.get_response(request)
        if request.path.split("/")[1] in ALWAYS_ALLOWED_ENDPOINTS:
            return response
        ip = self.extract_client_ip(request)
        if ip:
            if settings.ALLOWED_IP_BLOCKS:
                if any(ip_address(ip) in ip_network(block, strict=False) for block in self.ip_blocks):
                    return response
            elif settings.BLOCKED_GEOIP_REGIONS:
                if get_geoip_properties(ip).get("$geoip_country_code", None) not in settings.BLOCKED_GEOIP_REGIONS:
                    return response
        return HttpResponse(
            "PostHog is not available in your region. If you think this is in error, please contact tim@posthog.com.",
            status=403,
        )


_OAUTH_CORS_PATHS = frozenset(
    {
        "/oauth/token",
        "/oauth/token/",
        "/toolbar_oauth/check",
        "/toolbar_oauth/check/",
    }
)


class OAuthCorsPreflightMiddleware:
    """Echo back all requested headers for OAuth CORS preflights.

    The toolbar runs inside the customer's page and calls ``window.fetch``.
    Customer code may monkey-patch ``fetch`` to inject custom headers
    (e.g. ``x-app-version``).  If those headers aren't in our CORS
    ``Access-Control-Allow-Headers``, the browser blocks the request.

    For OAuth endpoints we simply echo back whatever
    ``Access-Control-Request-Headers`` the browser asks for.
    This is safe because the endpoints are auth-protected via Bearer
    tokens (not cookies), so no credentials header is needed.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        origin = request.headers.get("Origin")
        if request.method == "OPTIONS" and origin and request.path in _OAUTH_CORS_PATHS:
            response = HttpResponse(status=200)
            response["Access-Control-Allow-Origin"] = origin
            response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            requested_headers = request.headers.get("Access-Control-Request-Headers", "")
            if requested_headers:
                response["Access-Control-Allow-Headers"] = requested_headers
            response["Access-Control-Max-Age"] = "86400"
            response["Vary"] = "Origin"
            return response

        return self.get_response(request)


class CsrfOrKeyViewMiddleware(CsrfViewMiddleware):
    """Middleware accepting requests that either contain a valid CSRF token or a personal API key."""

    def process_view(self, request, callback, callback_args, callback_kwargs):
        result = super().process_view(request, callback, callback_args, callback_kwargs)  # None if request accepted
        # Admin pages authenticate by session only, so a personal API key never stands in for their CSRF token.
        if request.path.startswith("/admin/"):
            return result
        # if super().process_view did not find a valid CSRF token, try looking for a personal API key
        if result is not None and PersonalAPIKeyAuthentication.find_key_with_source(request) is not None:
            return self._accept(request)
        return result

    def _accept(self, request):
        request.csrf_processing_done = True
        return None


# Work around cloudflare by default caching csv files
class CsvNeverCacheMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.endswith("csv"):
            add_never_cache_headers(response)
        return response


class AutoProjectMiddleware:
    """Automatic switching of the user's current project to that of the item being accessed if possible.

    Sometimes you get sent a link to PostHog that points to an item from a different project than the one you currently
    are in. With this middleware, if you have access to the target project, you are seamlessly switched to it,
    instead of seeing a 404 eror.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.token_allowlist = PROJECT_SWITCHING_TOKEN_ALLOWLIST

    def __call__(self, request: HttpRequest):
        # Skip project switching for CLI authorization page and account social-link confirmation scene
        if request.path.startswith("/cli/authorize") or request.path.startswith("/account-connected"):
            return self.get_response(request)

        if request.user.is_authenticated:
            path_parts = request.path.strip("/").split("/")
            project_id_in_url = None
            user = cast(User, request.user)

            if (
                len(path_parts) >= 2
                and path_parts[0] == "project"
                and (path_parts[1].startswith("phc_") or path_parts[1] in self.token_allowlist)
            ):
                new_team = Team.objects.filter(api_token=path_parts[1]).first()

                if new_team is not None and self.switch_team_if_allowed(new_team, request):
                    path_parts[1] = str(new_team.pk)
                    new_path = "/".join(path_parts)
                    search_params = request.GET.urlencode()
                    return redirect(f"/{new_path}?{search_params}" if search_params else f"/{new_path}")

                # The token names no project the person can open. The address keeps the token,
                # which tells them nothing about the project behind it.
                if user.team:
                    request.project_access_denied = path_parts[1]  # type: ignore

            if len(path_parts) >= 2 and path_parts[0] == "project" and path_parts[1].isdigit():
                project_id_in_url = int(path_parts[1])

            elif (
                len(path_parts) >= 3
                and path_parts[0] == "api"
                and path_parts[1] == "project"
                and path_parts[2].isdigit()
            ):
                project_id_in_url = int(path_parts[2])

            if project_id_in_url and user.team and user.team.pk != project_id_in_url:
                switched = False
                try:
                    new_team = Team.objects.get(pk=project_id_in_url)
                    switched = self.switch_team_if_allowed(new_team, request)
                except Team.DoesNotExist:
                    pass
                if not switched and path_parts[0] == "project":
                    # We keep serving the user's own team here, so the app must say so instead of
                    # rendering that team under another project's address.
                    request.project_access_denied = path_parts[1]  # type: ignore
                return self.get_response(request)

            target_queryset = self.get_target_queryset(request)
            if target_queryset is not None:
                self.switch_team_if_needed_and_allowed(request, target_queryset)
            else:
                target_team_id = self.get_target_team_id(request)
                if target_team_id is not None:
                    self.switch_to_team_id_if_needed_and_allowed(request, target_team_id)
        return self.get_response(request)

    def get_target_queryset(self, request: HttpRequest) -> Optional[QuerySet]:
        # TODO: Remove this method, as all relevant links now have `project_id_in_url``

        path_parts = request.path.strip("/").split("/")
        # Sync the paths with urls.ts!
        if len(path_parts) >= 2:
            if path_parts[0] == "insights":
                insight_short_id = path_parts[1]
                return Insight.objects.filter(deleted=False, short_id=insight_short_id)
            elif path_parts[0] == "notebooks":
                notebook_short_id = path_parts[1]
                return Notebook.objects.filter(deleted=False, short_id=notebook_short_id)
            elif path_parts[0] in ("feature_flags", "feature-flags"):
                feature_flag_id = path_parts[1]
                if feature_flag_id.isnumeric():
                    # nosemgrep: idor-lookup-without-team (permission check via middleware prevents access)
                    return FeatureFlag.objects.filter(id=feature_flag_id)
            elif path_parts[0] == "cohorts":
                cohort_id = path_parts[1]
                if cohort_id.isnumeric():
                    # nosemgrep: idor-lookup-without-team (permission check via middleware prevents access)
                    return Cohort.objects.filter(deleted=False, id=cohort_id)
        return None

    def get_target_team_id(self, request: HttpRequest) -> Optional[int]:
        """The team owning the object a legacy app path names, for objects read through a product facade."""
        path_parts = request.path.strip("/").split("/")
        # Sync the paths with urls.ts!
        if len(path_parts) >= 2 and path_parts[0] == "action" and path_parts[1].isnumeric():
            # The permission check in switch_team_if_allowed guards the switch, so the lookup is unscoped.
            return find_action_team_id(action_id=int(path_parts[1]), include_deleted=False)
        if len(path_parts) >= 2 and path_parts[0] == "dashboard" and path_parts[1].isnumeric():
            return find_dashboard_team_id(dashboard_id=int(path_parts[1]))
        return None

    def switch_to_team_id_if_needed_and_allowed(self, request: HttpRequest, target_team_id: int) -> None:
        user = cast(User, request.user)
        current_team = user.team
        if current_team is not None and current_team.pk != target_team_id:
            target_team = Team.objects.filter(pk=target_team_id).first()
            if target_team is not None:
                self.switch_team_if_allowed(target_team, request)

    def switch_team_if_needed_and_allowed(self, request: HttpRequest, target_queryset: QuerySet):
        user = cast(User, request.user)
        current_team = user.team
        if current_team is not None and not target_queryset.filter(team=current_team).exists():
            if not user.is_staff:
                # A short_id is unique per team only, and no index starts with short_id, so a lookup across all
                # teams reads the whole table. Staff keep the lookup across all teams, because can_switch_to_team
                # suggests users to log in as when a staff user opens an object in a team they cannot access.
                target_queryset = target_queryset.filter(team__in=user.teams)
            actual_item = target_queryset.only("team").select_related("team").first()
            if actual_item is not None:
                self.switch_team_if_allowed(actual_item.team, request)

    def switch_team_if_allowed(self, new_team: Team, request: HttpRequest) -> bool:
        user = cast(User, request.user)

        if not self.can_switch_to_team(new_team, request):
            return False

        old_team_id = user.current_team_id
        user.team = new_team
        user.current_team = new_team
        user.current_organization_id = new_team.organization_id
        user.save()
        # Information for POSTHOG_APP_CONTEXT
        request.switched_team = old_team_id  # type: ignore
        return True

    def can_switch_to_team(self, new_team: Team, request: HttpRequest):
        user = cast(User, request.user)

        if not authorization.check(
            resource=Resource(type=ResourceType.PROJECT, id=str(new_team.pk)),
            action=AuthorizationAction.VIEW,
            subject=Subject(user_id=user.pk),
        ):
            if user.is_staff:
                # Staff users get a popup with suggested users to log in as, facilating support
                request.suggested_users_with_access = UserBasicSerializer(  # type: ignore
                    new_team.all_users_with_access().order_by("first_name", "last_name", "id"), many=True
                ).data
            return False

        return True


UNMATCHED_ROUTE = "unmatched"
_PATH_CONVERTER = re.compile(r"<(?:\w+:)?(\w+)>")
_REGEX_LEFTOVER = re.compile(r"[()\[\]*+|]")


def _closing_paren(pattern: str, start: int) -> int:
    depth = 0
    in_class = False
    i = start
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            i += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(pattern)


@lru_cache(maxsize=8192)
def route_template(route: str) -> str:
    """Turn a resolver route into a readable, id-free template.

    `^api/projects/(?P<parent_lookup_project_id>[^/.]+)/feature_flags/(?P<pk>[^/.]+)/?$`
    becomes `api/projects/{project_id}/feature_flags/{pk}/`. The input comes from the URLconf,
    never the request path, so the set of outputs is bounded by the number of URL patterns.
    """
    out: list[str] = []
    i = 0
    while i < len(route):
        char = route[i]
        if route.startswith("(?P<", i):
            name = route[i + 4 : route.index(">", i)]
            out.append("{" + name.removeprefix("parent_lookup_") + "}")
            i = _closing_paren(route, i) + 1
        elif route.startswith("(?:", i) and route[(end := _closing_paren(route, i)) + 1 : end + 2] == "?":
            # Optional suffixes such as opt_slash_path's `(?:[?#].*)?` share the base route's label.
            i = end + 2
        elif char == "\\" and i + 1 < len(route):
            out.append(route[i + 1])
            i += 2
        elif char in "^$" or (char == "?" and out and out[-1] == "/"):
            i += 1
        else:
            out.append(char)
            i += 1
    template = _PATH_CONVERTER.sub(r"{\1}", "".join(out))
    # DRF registers a `.json`-style format-suffix twin of every route; fold it into the base route.
    template = template.replace(".{format}", "").replace("//", "/")
    if not template or _REGEX_LEFTOVER.search(template):
        return UNMATCHED_ROUTE
    return template


def request_route(request: HttpRequest) -> str:
    match = getattr(request, "resolver_match", None)
    if match is None or not match.route:
        return UNMATCHED_ROUTE
    return route_template(match.route)


API_REQUESTS_LATENCY_SECONDS = Histogram(
    "posthog_api_requests_latency_seconds",
    "Latency of api/ requests, labelled to expose agent vs browser traffic.",
    # `status_class` is "2xx" / "3xx" / "4xx" / "5xx" on a returned response,
    # or "error" when the view raised before producing one — keeps error-path
    # latency from polluting success buckets while still recording it.
    labelnames=["view", "route", "method", "source", "access_method", "status_class"],
    # Same buckets as django_prometheus' default so we line up with
    # django_http_requests_latency_seconds_by_view_method.
    buckets=(
        0.01,
        0.025,
        0.05,
        0.075,
        0.1,
        0.25,
        0.5,
        0.75,
        1.0,
        2.5,
        5.0,
        7.5,
        10.0,
        25.0,
        50.0,
        75.0,
        float("inf"),
    ),
)


class CHQueries:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        """Install monkey-patch on demand.
        If monkey-patch has not been run in for this process (assuming multiple preforked processes),
        then do it now.
        """
        is_api_request = "api/" in request.path and "capture" not in request.path

        user = cast(User, request.user)

        http_request_id: uuid.UUID | None = None
        with suppress(ValueError):
            if isinstance(request_id := structlog.contextvars.get_contextvars().get("request_id"), str):
                http_request_id = uuid.UUID(request_id)

        tag_queries(
            http_request_id=http_request_id,
            user_id=user.pk,
            kind="request",
            id=request.path,
            is_impersonated=is_impersonated_session(request) if user.is_authenticated else None,
            client_query_id=self._get_param(request, "client_query_id"),
            session_id=self._get_param(request, "session_id"),
            # The query string can carry filter values a user picked, such as an email.
            http_referer=(request.headers.get("referer") or "").split("?", 1)[0] or None,
            http_user_agent=request.headers.get("user-agent"),
            source=get_event_source(request),
            **get_mcp_properties(request),
        )

        start = time.perf_counter()
        # Stays "error" if get_response raises — observed in the finally below.
        status_class = "error"
        drf_request: object | None = None

        try:
            response: HttpResponse = self.get_response(request)
            status_class = f"{response.status_code // 100}xx"
            # A DRF response keeps the view's request, which knows the authenticator and the parsed body.
            drf_request = (getattr(response, "renderer_context", None) or {}).get("request")
            if get_query_tag_value("is_scout_experiment") is True:
                response["X-PostHog-Suppress-Analytics"] = "true"
            # Lets the frontend put the id on its failure analytics, which then join to this request's logs.
            if is_api_request and http_request_id and "X-Request-ID" not in response:
                response["X-Request-ID"] = str(http_request_id)
            if is_api_request:
                add_current_alias_deprecation_headers(request, response)

            if is_api_request and (route := request.resolver_match) is not None:
                statsd.incr(
                    "http_api_request_response",
                    tags={"id": f"{route.route} ({route.func.__name__})", "status_code": response.status_code},
                )

            return response
        finally:
            if is_api_request and (route := request.resolver_match) is not None:
                api_route = request_route(request)
                API_REQUESTS_LATENCY_SECONDS.labels(
                    # DRF viewset name (api:viewset-action) when set, view function name
                    # otherwise. (Django builds view_name from url_name, so url_name as a
                    # middle fallback would be unreachable.) Bounded by URLconf — safe cardinality.
                    view=route.view_name or route.func.__name__,
                    route=api_route,
                    method=request.method or "",
                    # Read after get_response so view code that calls tag_queries(source=...)
                    # wins — matches access_method semantics, where DRF auth tags during dispatch.
                    source=get_query_tag_value("source") or "",
                    access_method=get_query_tag_value("access_method") or "",
                    status_class=status_class,
                ).observe(time.perf_counter() - start)
                record_scope_usage(request, route=api_route, status_class=status_class, drf_request=drf_request)
            reset_query_tags()

    def process_view(
        self,
        request: HttpRequest,
        view_func: Callable[..., HttpResponse],
        view_args: tuple[Any, ...],
        view_kwargs: dict[str, Any],
    ) -> None:
        if request.resolver_match is not None:
            tag_queries(route_id=request.resolver_match.route)

    def _get_param(self, request: HttpRequest, name: str) -> str | None:
        if name in request.GET:
            return request.GET[name]
        # This runs on every request before URL resolution, so it reads only the urlencoded form, which
        # DATA_UPLOAD_MAX_MEMORY_SIZE bounds. Reading a multipart form would parse every part and spool its
        # files to disk for any URL, and no client sends these tags in a multipart body.
        if request.content_type != "application/x-www-form-urlencoded":
            return None
        try:
            if name in request.POST:
                return request.POST[name]
        except (ValueError, RuntimeError):
            # Django 5 ASGI: request stream may be closed when accessing POST
            pass
        return None


class QueryTimeCountingMiddleware:
    ALLOW_LIST_ROUTES = [
        "dashboard",
        "insight",
        "property_definitions",
        "properties",
        "person",
    ]
    LABELLED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        add_server_timing = settings.CAPTURE_TIME_TO_SEE_DATA and self._should_instrument(request)
        record_pg_queries = request.path.startswith("/api/")
        if not add_server_timing and not record_pg_queries:
            return self.get_response(request)

        pg_query_counter, ch_query_counter = QueryCounter(), QueryCounter()
        start_time = time.perf_counter()
        with (
            connection.execute_wrapper(pg_query_counter),
            clickhouse_query_counter(ch_query_counter) if add_server_timing else nullcontext(),
        ):
            response: HttpResponse = self.get_response(request)

        if record_pg_queries:
            self._record_pg_queries(request, response, pg_query_counter.count)
        if not add_server_timing:
            return response

        server_timing = self._construct_header(
            durations_ms={
                "django": (time.perf_counter() - start_time) * 1000,
                "pg": pg_query_counter.query_time_ms,
                "pg_max": pg_query_counter.max_query_time_ms,
                "ch": ch_query_counter.query_time_ms,
                "ch_max": ch_query_counter.max_query_time_ms,
            },
            counts={
                "pg_count": pg_query_counter.count,
                "pg_slow": pg_query_counter.slow_count,
                "ch_count": ch_query_counter.count,
                "ch_slow": ch_query_counter.slow_count,
            },
        )
        if existing_server_timing := response.headers.get("Server-Timing"):
            server_timing = f"{existing_server_timing}, {server_timing}"
        response.headers["Server-Timing"] = server_timing
        return response

    def _record_pg_queries(self, request: HttpRequest, response: HttpResponse, query_count: int) -> None:
        match = request.resolver_match
        client = posthoganalytics.default_client
        if match is None or client is None:
            return
        method = request.method or ""
        client.metrics.histogram(
            "api.request.pg_queries",
            query_count,
            unit="{query}",
            attributes={
                # The URLconf bounds view_name. The raw path carries ids, so it must never be a label.
                "route": match.view_name,
                # A client can send any method token, so unknown methods share one label.
                "method": method if method in self.LABELLED_METHODS else "other",
                "status_class": f"{response.status_code // 100}xx",
                # Set by views that want the query count sliced further; other routes keep the base labels.
                **(getattr(request, "_pg_queries_labels", None) or {}),
            },
        )

    def _construct_header(self, durations_ms: dict[str, float], counts: dict[str, int]) -> str:
        parts = [f"{key};dur={round(value)}" for key, value in durations_ms.items()]
        parts += [f'{key};desc="{value}"' for key, value in counts.items()]
        return ", ".join(parts)

    def _should_instrument(self, request: HttpRequest) -> bool:
        path = request.path
        if "api" in path and any(key in path for key in self.ALLOW_LIST_ROUTES):
            return True
        try:
            # Frontend page loads resolve to either the `home` view (unauthenticated routes)
            # or its `home_with_region_redirect` wrapper (the authenticated catch-all).
            return resolve(path).func.__name__ in ("home", "home_with_region_redirect")
        except Exception:
            return False


def shortcircuitmiddleware(f):
    """view decorator, the sole purpose to is 'rename' the function
    '_shortcircuitmiddleware'"""

    def _shortcircuitmiddleware(*args, **kwargs):
        return f(*args, **kwargs)

    return _shortcircuitmiddleware


class ShortCircuitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        response: HttpResponse = self.get_response(request)
        return response


ENVIRONMENTS_PREFIX_REQUESTS = Counter(
    "posthog_environments_prefix_requests",
    "Requests to the legacy /api/environments/* prefix, by how the middleware served them: "
    "`rewritten` to /api/projects, or `env_only` (no projects counterpart, served on the legacy "
    "route and NOT routed to /api/projects).",
    ["outcome"],
)


class EnvironmentsRewriteMiddleware:
    """Serves /api/environments/* through the canonical /api/projects/* viewsets.

    /api/projects/ is a backwards-compatible superset of /api/environments/ (a Project
    and its primary Team share the same numeric id, so the id segment — including
    @current — carries over unchanged). The request path is rewritten in place to
    /api/projects/* and re-routed to the projects viewset, so the client gets a normal
    200 on the original URL. This is deliberately NOT a 307/308: many API clients (httpx,
    Guzzle, …) don't follow redirects by default, so a redirect silently breaks them — an
    in-process rewrite is transparent to every client and keeps method, body, query
    string, and auth on the same request.

    Only paths whose rewritten /api/projects/* form resolves to a registered route are
    rewritten — the few environment-only paths with no projects counterpart pass through
    untouched. Rewritable /api/environments/* responses carry `Deprecation`, `Sunset`, and
    `Link` headers announcing the successor path to integrators.
    """

    ENVIRONMENTS_PREFIX = "/api/environments"
    PROJECTS_PREFIX = "/api/projects"

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        path = request.path
        if path != self.ENVIRONMENTS_PREFIX and not path.startswith(self.ENVIRONMENTS_PREFIX + "/"):
            return self.get_response(request)

        target_path = self.PROJECTS_PREFIX + path[len(self.ENVIRONMENTS_PREFIX) :]
        if not self._projects_route_exists(target_path):
            # No /api/projects counterpart — served on the legacy route, never routed to projects.
            ENVIRONMENTS_PREFIX_REQUESTS.labels(outcome="env_only").inc()
            return self.get_response(request)

        successor = successor_url(target_path, request.GET)

        # Re-route URL resolution to the projects viewset with no client-visible
        # redirect; method, body, query string, and auth stay on the same request.
        request.path = target_path
        request.path_info = target_path
        request.META["PATH_INFO"] = target_path
        ENVIRONMENTS_PREFIX_REQUESTS.labels(outcome="rewritten").inc()

        response = self.get_response(request)

        # A view that names a more specific deprecation or successor, such as @current resolved to an id, keeps it.
        response.setdefault("Deprecation", "true")
        response.setdefault("Link", f'<{successor}>; rel="successor-version"')
        sunset = self._sunset_http_date()
        if sunset:
            response.setdefault("Sunset", sunset)
        return response

    @staticmethod
    def _projects_route_exists(target_path: str) -> bool:
        # urls.py ends with catch-all routes (api_not_found, SPA fallback), so resolve()
        # matches any path — require the match to be an actual /api/projects route.
        try:
            match = resolve(target_path)
        except Resolver404:
            return False
        return match.route.replace("^", "").startswith("api/projects")

    @staticmethod
    def _sunset_http_date() -> Optional[str]:
        if not settings.API_ENVIRONMENTS_SUNSET_DATE:
            return None
        try:
            sunset_at = datetime.fromisoformat(settings.API_ENVIRONMENTS_SUNSET_DATE)
        except ValueError:
            return None
        if sunset_at.tzinfo is None:
            sunset_at = sunset_at.replace(tzinfo=UTC)
        return http_date(sunset_at.timestamp())


def per_request_logging_context_middleware(
    get_response: Callable[[HttpRequest], HttpResponse],
) -> Callable[[HttpRequest], HttpResponse]:
    """
    We get some default logging context from the django-structlog middleware,
    see
    https://django-structlog.readthedocs.io/en/latest/getting_started.html#extending-request-log-metadata
    for details. They include e.g. request_id, user_id. In some cases e.g. we
    add the team_id to the context like the get_events endpoint.

    This middleware adds some additional context at the beginning of the
    request. Feel free to add anything that's relevant for the request here.
    """

    def middleware(request: HttpRequest) -> HttpResponse:
        # Add in the host header, and the x-forwarded-for header if it exists.
        # We add these such that we can see if there are any requests on cloud
        # that do not use Host header app.posthog.com. This is important as we
        # roll out CloudFront in front of app.posthog.com. We can get the host
        # header from NGINX, but we really want to have a way to get to the
        # team_id given a host header, and we can't do that with NGINX.
        # Capture the worker's RSS at the start of the request and bind it to the
        # logging context, so it rides along on `request_started`/`request_finished`.
        # A worker OOM-killed mid-request (SIGKILL, uncatchable) never logs
        # `request_finished` — but its `request_started` line carries `rss_mb` and the
        # `worker_pid`, so the request in flight when a worker died is identifiable
        # after the fact. See `request_memory_growth` below for the finished-request view.
        rss_mb_start = current_rss_mb()
        structlog.contextvars.bind_contextvars(
            host=request.headers.get("host", ""),
            container_hostname=settings.CONTAINER_HOSTNAME,
            x_forwarded_for=request.headers.get("x-forwarded-for", ""),
            worker_pid=os.getpid(),
            rss_mb=round(rss_mb_start, 1) if rss_mb_start is not None else None,
        )

        # Forwarded by the PostHog MCP server (services/mcp) on every API call.
        # Binding here lets backend log lines and OTLP spans correlate with the
        # same MCP context that's stamped on events.
        #
        # These headers are caller-asserted on a public API surface — anyone can
        # set them on a request, so treat the resulting fields in logs/traces
        # as correlation hints, not authoritative identifiers.
        #
        # The OTLP span tagging below depends on `DjangoInstrumentor` having
        # already pushed a request span into the OTel context. The
        # instrumentation library installs itself at MIDDLEWARE position 0 by
        # default (see `posthog/otel_instrumentation.py`), so the span is in
        # scope here. If that invariant ever changes, `set_attribute` becomes a
        # silent no-op on the non-recording span.
        mcp_session_id = sanitize_header_value(request.headers.get("X-Posthog-Mcp-Session-Id"))
        mcp_conversation_id = sanitize_header_value(request.headers.get("X-Posthog-Mcp-Conversation-Id"))
        mcp_context_bindings = {
            k: v
            for k, v in (
                ("mcp_session_id", mcp_session_id),
                ("mcp_conversation_id", mcp_conversation_id),
            )
            if v
        }
        if mcp_context_bindings:
            structlog.contextvars.bind_contextvars(**mcp_context_bindings)
            span = trace.get_current_span()
            if mcp_session_id:
                span.set_attribute("mcp.session_id", mcp_session_id)
            if mcp_conversation_id:
                span.set_attribute("mcp.conversation_id", mcp_conversation_id)

        # posthog-js `tracing_headers` sends the browser session on app API calls. The key is
        # `sessionId` because the Logs and Tracing session links look for that key by default,
        # and the PostHog SDKs use it on their own spans. Caller-asserted, like the MCP headers.
        frontend_session_id = sanitize_header_value(request.headers.get("X-Posthog-Session-Id"))
        if frontend_session_id:
            structlog.contextvars.bind_contextvars(sessionId=frontend_session_id)
            trace.get_current_span().set_attribute("sessionId", frontend_session_id)

        response: HttpResponse | None = None
        try:
            response = get_response(request)
        finally:
            # Flag requests that materially grew this worker's footprint. Steady
            # accumulation of these on a pod is the in-app fingerprint of the request
            # mix that walks RSS up to the cgroup limit and triggers the OOM kill.
            # This runs even when get_response raises — exception paths (large error
            # payloads, failed serialisation) are exactly the requests most likely to
            # spike RSS. worker_pid is added explicitly because django_structlog's
            # RequestMiddleware clears contextvars before this finally block fires.
            rss_mb_end = current_rss_mb()
            if (
                rss_mb_start is not None
                and rss_mb_end is not None
                and rss_mb_end - rss_mb_start >= REQUEST_RSS_GROWTH_LOG_MB
            ):
                logger.warning(
                    "request_memory_growth",
                    rss_mb_start=round(rss_mb_start, 1),
                    rss_mb_end=round(rss_mb_end, 1),
                    rss_mb_delta=round(rss_mb_end - rss_mb_start, 1),
                    request_path=request.path,
                    method=request.method,
                    worker_pid=os.getpid(),
                )
            # Detect streaming responses that are holding DB connections open.
            # Under ASGI, a StreamingHttpResponse keeps the request alive until
            # the stream ends — any connection still open at this point stays
            # pinned to a pgbouncer slot for the entire stream duration, which
            # can be minutes for SSE endpoints (AI chat, dashboard tiles, etc.).
            # Endpoints that use sse_streaming_response() release connections
            # before returning, so this only fires for ones that don't.
            if response is not None and getattr(response, "streaming", False):
                held = [
                    conn.alias
                    for conn in db_connections.all(initialized_only=True)
                    if conn.connection is not None and not conn.in_atomic_block
                ]
                if held:
                    _user = getattr(request, "user", None)
                    logger.warning(
                        "stream_with_held_connections",
                        held_connections=len(held),
                        aliases=held,
                        request_path=request.path,
                        method=request.method,
                        worker_pid=os.getpid(),
                        team_id=_user.current_team_id if _user is not None and _user.is_authenticated else None,
                    )

        return response

    return middleware


def user_logging_context_middleware(
    get_response: Callable[[HttpRequest], HttpResponse],
) -> Callable[[HttpRequest], HttpResponse]:
    """
    This middleware adds the team_id and the user's distinct_id to the logging
    context if they exist, and the distinct_id to the request span. Note that
    this should be added after we have performed authentication, as we need
    the user to be authenticated to get them.
    """

    def middleware(request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            structlog.contextvars.bind_contextvars(team_id=request.user.current_team_id)
            # `posthogDistinctId` is the key that the Logs and Tracing person links look for by default.
            # The span gets no team_id here, because current_team_id can differ from the team in the URL.
            # TeamAndOrgViewSetMixin tags the span with the team that the view resolves.
            if distinct_id := request.user.distinct_id:
                structlog.contextvars.bind_contextvars(posthogDistinctId=distinct_id)
                trace.get_current_span().set_attribute("posthogDistinctId", distinct_id)

        return get_response(request)

    return middleware


PROMETHEUS_EXTENDED_METRICS = [
    "django_http_requests_total_by_view_transport_method",
    "django_http_responses_total_by_status_view_method",
    "django_http_requests_latency_seconds_by_view_method",
]


class CustomPrometheusMetrics(Metrics):
    def register_metric(self, metric_cls, name, documentation, labelnames=(), **kwargs):
        return super().register_metric(metric_cls, name, documentation, labelnames=labelnames, **kwargs)


class PostHogTokenCookieMiddleware(MiddlewareMixin):
    """
    Adds secure cookies that let the website auto-fill the current project token / login method on docs.

    Note: this used to subclass SessionMiddleware, which had the side effect of running a second
    SessionMiddleware.process_request mid-chain — replacing request.session with a fresh, unloaded
    SessionStore. That caused two real problems: (1) downstream gates relying on request.session.accessed
    became asymmetric across sync vs ASGI auth (Django keeps separate _cached_user / _acached_user),
    and (2) any later code that read a session key (e.g. BACKEND_SESSION_KEY) paid a redundant DB load
    against the fresh store, which N+1 query-count tests would catch. The session is already saved by
    the SessionMiddleware higher in the stack; this middleware only needs to set response cookies.
    """

    def process_response(self, request, response):
        if settings.TEST:
            pass
        elif is_dev_mode():
            # for local development
            default_cookie_options["domain"] = None
            default_cookie_options["secure"] = False
        elif not is_cloud():
            # skip adding cookies for self-hosted instance
            return response

        # skip adding the cookie on API requests
        split_request_path = request.path.split("/")
        if len(split_request_path) and split_request_path[1] in cookie_api_paths_to_ignore:
            return response

        if request.path.startswith("/logout"):
            # clears the cookies that were previously set, except for ph_current_instance as that is used for the website login button
            response.delete_cookie("ph_current_project_token", domain=default_cookie_options["domain"])
            response.delete_cookie("ph_current_project_name", domain=default_cookie_options["domain"])
            # Unlike the two above, leaving this one behind would redirect the picker into a
            # region the visitor just left.
            region_cookie = region_authenticated_cookie_name()
            if region_cookie:
                response.delete_cookie(region_cookie, domain=default_cookie_options["domain"])
        if request.user and request.user.is_authenticated:
            if request.user.team:
                # nosemgrep: python.django.security.audit.secure-cookies.django-secure-set-cookie (httponly=False intentional, read by JS)
                response.set_cookie(
                    key="ph_current_project_token",
                    value=request.user.team.api_token,
                    max_age=default_cookie_options["max_age"],
                    expires=default_cookie_options["expires"],
                    path=default_cookie_options["path"],
                    domain=default_cookie_options["domain"],
                    secure=default_cookie_options["secure"],
                    samesite=default_cookie_options["samesite"],
                )

                # nosemgrep: python.django.security.audit.secure-cookies.django-secure-set-cookie (httponly=False intentional, read by JS)
                response.set_cookie(
                    key="ph_current_project_name",  # clarify which project is active (orgs can have multiple projects)
                    value=request.user.team.name.encode("utf-8").decode("latin-1"),
                    max_age=default_cookie_options["max_age"],
                    expires=default_cookie_options["expires"],
                    path=default_cookie_options["path"],
                    domain=default_cookie_options["domain"],
                    secure=default_cookie_options["secure"],
                    samesite=default_cookie_options["samesite"],
                )

                # nosemgrep: python.django.security.audit.secure-cookies.django-secure-set-cookie (httponly=False intentional, read by JS)
                response.set_cookie(
                    key="ph_current_instance",
                    value=SITE_URL,
                    max_age=default_cookie_options["max_age"],
                    expires=default_cookie_options["expires"],
                    path=default_cookie_options["path"],
                    domain=default_cookie_options["domain"],
                    secure=default_cookie_options["secure"],
                    samesite=default_cookie_options["samesite"],
                )

            region_cookie = region_authenticated_cookie_name()
            session_created_at = request.session.get(settings.SESSION_COOKIE_CREATED_AT_KEY)
            if region_cookie and session_created_at:
                # SessionAgeMiddleware ages a session from creation and never slides that
                # deadline, so count down to the same instant rather than renew a window here.
                remaining = int(session_created_at + session_age_for_user(request.user) - time.time())
                if remaining > 0:
                    response.set_cookie(
                        key=region_cookie,
                        value="1",
                        max_age=remaining,
                        expires=None,
                        path=default_cookie_options["path"],
                        domain=default_cookie_options["domain"],
                        secure=default_cookie_options["secure"],
                        # The oauth.posthog.com worker reads this from the request Cookie header,
                        # so nothing in the browser needs it. HttpOnly keeps a script on any
                        # sibling posthog.com origin from reading or overwriting it.
                        httponly=True,
                        # Strict, used above, is withheld on the cross-site top-level navigation
                        # an OAuth client sends the visitor to oauth.posthog.com by.
                        samesite="Lax",
                    )

            auth_backend = request.session.get("_auth_user_backend")
            login_method = AUTH_BACKEND_KEYS.get(auth_backend)
            if login_method:
                # nosemgrep: python.django.security.audit.secure-cookies.django-secure-set-cookie (httponly=False intentional, read by JS)
                response.set_cookie(
                    key="ph_last_login_method",
                    value=login_method,
                    max_age=default_cookie_options["max_age"],
                    expires=default_cookie_options["expires"],
                    path=default_cookie_options["path"],
                    domain=default_cookie_options["domain"],
                    secure=default_cookie_options["secure"],
                    samesite=default_cookie_options["samesite"],
                )

        return response


def get_or_set_session_cookie_created_at(request: HttpRequest) -> float:
    return request.session.setdefault(settings.SESSION_COOKIE_CREATED_AT_KEY, time.time())


SESSION_EXPIRED_MESSAGE = "Your session has expired. Please log in again."
# `next` lands in the `/login` URL, which analytics and the request log record, so a credential in the query gets none.
# A path token is kept: returning to a share or preferences link outweighs it reaching the instance's own analytics.
_NO_RETURN_QUERY_PARAMS = CREDENTIAL_QUERY_PARAMS | {"code"}


def session_expired_login_url(request: HttpRequest) -> str:
    params = {"message": SESSION_EXPIRED_MESSAGE}
    next_url = request.get_full_path()
    holds_credential = any(name.lower() in _NO_RETURN_QUERY_PARAMS for name in request.GET)
    if request.method == "GET" and next_url != "/" and not holds_credential:
        params["next"] = next_url
    return settings.LOGIN_URL + "?" + urlencode(params, safe="/", quote_via=quote)


class SessionAgeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        # Anonymous requests have no session-auth context — skipping avoids materializing a session
        # row for every public/API-key-authenticated request. Previously this ran unconditionally,
        # but the modifications were silently dropped by PostHogTokenCookieMiddleware's session
        # reset; once that reset is removed, those modifications would persist and cause spurious
        # session inserts on every anonymous request.
        if not request.user.is_authenticated:
            return self.get_response(request)

        # NOTE: This should be covered by the post_login signal, but we add it here as a fallback
        get_or_set_session_cookie_created_at(request=request)

        # Get session creation time
        session_created_at = request.session.get(settings.SESSION_COOKIE_CREATED_AT_KEY)
        if session_created_at:
            session_age = session_age_for_user(request.user)

            current_time = time.time()
            if current_time - session_created_at > session_age:
                logout(request)
                return redirect(session_expired_login_url(request))

        response = self.get_response(request)
        return response


class KnownLoginDeviceCookieMiddleware:
    """(Re)issues the known-device cookie on every session-authenticated response"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        response = self.get_response(request)
        # Gate on `BACKEND_SESSION_KEY` (set by `auth.login()`, removed by `auth.logout()`) rather than
        # `request.session.accessed` — the latter flips True whenever any upstream middleware reads the
        # session, which makes the gate dependent on middleware ordering and async/sync execution mode.
        if (
            isinstance(request.user, User)
            and BACKEND_SESSION_KEY in request.session
            and not is_impersonated_session(request)
        ):
            set_known_device_cookie(response, request.user)
        return response


def get_impersonated_session_expires_at(request: HttpRequest) -> Optional[datetime]:
    if not is_impersonated_session(request):
        return None

    init_time = get_or_set_session_cookie_created_at(request=request)

    last_activity_time = request.session.get(settings.IMPERSONATION_COOKIE_LAST_ACTIVITY_KEY, init_time)

    # If the last activity time is less than the idle timeout, we extend the session
    if time.time() - last_activity_time < settings.IMPERSONATION_IDLE_TIMEOUT_SECONDS:
        last_activity_time = request.session[settings.IMPERSONATION_COOKIE_LAST_ACTIVITY_KEY] = time.time()
        request.session.modified = True

    idle_expiry_time = datetime.fromtimestamp(last_activity_time) + timedelta(
        seconds=settings.IMPERSONATION_IDLE_TIMEOUT_SECONDS
    )
    total_expiry_time = datetime.fromtimestamp(init_time) + timedelta(seconds=settings.IMPERSONATION_TIMEOUT_SECONDS)

    return min(idle_expiry_time, total_expiry_time)


def _human_or_anonymous(user: Any) -> Any:
    if isinstance(user, User) and not user.is_human:
        return AnonymousUser()
    return user


def _get_session_user(request: HttpRequest) -> Any:
    if not hasattr(request, "_cached_user"):
        with User.objects.joining_current_organization():
            setattr(request, "_cached_user", _human_or_anonymous(auth.get_user(request)))  # noqa: B010
    return getattr(request, "_cached_user")  # noqa: B009


async def _aget_session_user(request: HttpRequest) -> Any:
    if not hasattr(request, "_acached_user"):
        with User.objects.joining_current_organization():
            setattr(request, "_acached_user", _human_or_anonymous(await auth.aget_user(request)))  # noqa: B010
    return getattr(request, "_acached_user")  # noqa: B009


class AuthenticationMiddleware(DjangoAuthenticationMiddleware):
    """Load the session user with its current organization in one query.

    The 2FA and verified-domain checks in `SessionAuthentication` read `user.organization` on every
    session request, so a separate lazy load costs one query each time.
    """

    def process_request(self, request: HttpRequest) -> None:
        super().process_request(request)
        # The attribute names match Django's middleware, because AdminImpersonationMiddleware writes `_cached_user`.
        setattr(request, "user", SimpleLazyObject(lambda: _get_session_user(request)))  # noqa: B010
        setattr(request, "auser", partial(_aget_session_user, request))  # noqa: B010


class AdminImpersonationMiddleware:
    """
    During impersonation, allow the original (staff) user to keep using the admin panel.

    Without this, an impersonated session swaps `request.user` to the customer being
    impersonated — who is not staff — locking the admin out of the admin panel and
    every staff-only command. This middleware swaps `request.user` back to the
    original staff user for `/admin/` routes so admin views, model permissions, and
    `staff_member_required` decorators all see the real operator. The impersonation
    session itself is left intact (the loginas session flag stays set), so
    `is_impersonated_session` keeps returning True and `get_impersonated_user` still
    returns the customer (looked up from the session).
    """

    # Endpoints that need to see the impersonated user as `request.user`.
    EXEMPT_PATHS: tuple[str, ...] = (
        # impersonated_session_logout reads request.user.pk to redirect back to the
        # impersonated user's admin change page after restoring the original login.
        "/admin/logout/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        if self._should_swap_user(request):
            original_user = get_original_user_from_session(request)
            if original_user and original_user.is_active and original_user.is_staff and original_user.is_human:
                request.user = original_user
                # Keep the lazy auth-middleware cache in sync with the swapped user.
                request._cached_user = original_user  # type: ignore[attr-defined]
        return self.get_response(request)

    def _should_swap_user(self, request: HttpRequest) -> bool:
        if not request.path.startswith("/admin/"):
            return False
        if request.path in self.EXEMPT_PATHS:
            return False
        return is_impersonated_session(request)


class AutoLogoutImpersonateMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        impersonated_session_expires_at = get_impersonated_session_expires_at(request)

        if not impersonated_session_expires_at:
            return self.get_response(request)

        session_is_expired = impersonated_session_expires_at < datetime.now()

        if session_is_expired:
            # TRICKY: We need to handle different cases here:
            # 1. For /api requests we want to respond with a code that will force the UI to redirect to the logout page (401)
            # 2. For /admin requests we want to restore the original login and continue to the intended page
            # 3. For any other endpoint we want to restore the original login and redirect to /admin/

            if request.path.startswith("/static/"):
                # Skip static files
                pass
            elif request.path.startswith("/api/"):
                return HttpResponse(
                    "Impersonation session has expired. Please log in again.",
                    status=401,
                )
            else:
                end_impersonation(request)
                if request.path.startswith("/admin/"):
                    # Redirect to the intended admin page
                    return redirect(request.get_full_path())
                else:
                    return redirect("/admin/")

        return self.get_response(request)


class NewEventsSchemaCookieMiddleware:
    """A staff person's requests read the events table their browser tab or their browser chose.

    The switch is per person, so one person can check a project on events_json, an impersonated one included,
    without switching the project for everyone. An impersonated session counts as staff because only staff can
    start one. The tab's header wins over the browser's cookie, so two tabs can compare the two tables.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        requested = request.headers.get(NEW_EVENTS_SCHEMA_HEADER) or request.COOKIES.get(NEW_EVENTS_SCHEMA_COOKIE)
        if requested not in ("0", "1"):
            return self.get_response(request)
        user = cast(User, request.user)
        if not (user.is_staff or is_impersonated_session(request)):
            return self.get_response(request)
        with new_events_schema_for_request(requested == "1"):
            return self.get_response(request)


class UnversionedStaticPathMiddleware:
    """Serves /static/<version>/<file> as /static/<file>.

    A posthog-js client with `strict_script_versioning` asks for its extension scripts under
    a version folder. Cloud serves those from a versioned CDN bucket. A self-hosted instance
    holds one build of each script, so any version gets that build, as an unversioned request
    does. Only self-hosted instances rewrite, so a request on cloud never changes.
    """

    VERSIONED_STATIC_PATH = re.compile(r"^/static/\d+\.\d+\.\d+(?:-[\w.]+)?/")

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if is_hobby():
            request.path_info = self.VERSIONED_STATIC_PATH.sub("/static/", request.path_info, count=1)
        return self.get_response(request)


class MissingStaticFileMiddleware:
    """Answers 404 for a /static/ path that WhiteNoise did not serve.

    Without it the request goes on to the login middleware and to the frontend
    catch-all route, so each missing file costs a database connection. A browser with developer
    tools open asks for the source map of every chunk, and the production image ships no source
    maps, so one page load can open more connections than Postgres allows.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.path_info.startswith(settings.STATIC_URL):
            return HttpResponseNotFound(content_type="text/plain")
        return self.get_response(request)


class Fix204Middleware:
    """
    Remove the 'Content-Type', 'Content-Length' and 'X-Content-Type-Options: nosniff' headers and set content to empty string for HTTP 204 response (and only those).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        if response.status_code == 204:
            response.content = b""
            # Envoy rejects a 204 that has a non-zero Content-Length, then retries the request.
            for h in ["Content-Type", "Content-Length", "X-Content-Type-Options"]:
                response.headers.pop(h, None)

        return response


class OAuthCoopMiddleware:
    """
    Override Cross-Origin-Opener-Policy for OAuth pages that need cross-origin communication.

    Django's SecurityMiddleware sets COOP to "same-origin" by default. This severs
    window.opener when a cross-origin popup navigates to our pages — breaking
    popup-based OAuth flows that rely on the opener reference to detect completion.

    We set COOP to "unsafe-none" on OAuth paths, and on the social-auth and signup
    pages that an OAuth flow passes through, so the opener reference is preserved.
    """

    OAUTH_PATH_PREFIXES = (
        "/toolbar_oauth/",
        "/oauth/",
        "/connect/vercel/",
        "/login/vercel/",
        "/api/agentic/authorize",
        "/api/agentic/oauth/",
    )

    SIGNUP_AND_LOGIN_PATHS = (
        "/login",
        "/login/",
        "/signup",
        "/signup/",
        "/organization/confirm-creation",
    )

    SIGNUP_PATH_PREFIXES = ("/verify_email/",)

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _matches_oauth_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
        for prefix in prefixes:
            if path.startswith(prefix) or path.rstrip("/") + "/" == prefix:
                return True
        return False

    @staticmethod
    def _is_social_auth_path(path: str) -> bool:
        parts = path.strip("/").split("/")
        if len(parts) != 2 or parts[0] not in ("login", "complete"):
            return False
        return parts[1] in load_backends(settings.AUTHENTICATION_BACKENDS)

    def _targets_oauth_flow(self, next_url: str) -> bool:
        if not next_url:
            return False
        normalized = posixpath.normpath(next_url) if next_url.startswith("/") else next_url
        return self._matches_oauth_prefix(normalized, self.OAUTH_PATH_PREFIXES)

    def _needs_opener_reference(self, request) -> bool:
        path = request.path
        if self._matches_oauth_prefix(path, self.OAUTH_PATH_PREFIXES):
            return True
        if self._is_social_auth_path(path):
            # The provider redirects back to /complete/ without a next parameter, so read the destination
            # that social-auth stored in the session at /login/.
            session = getattr(request, "session", None)
            session_next = session.get("next", "") if session is not None else ""
            return self._targets_oauth_flow(request.GET.get("next", "")) or self._targets_oauth_flow(session_next)
        if path in self.SIGNUP_AND_LOGIN_PATHS or self._matches_oauth_prefix(path, self.SIGNUP_PATH_PREFIXES):
            return self._targets_oauth_flow(request.GET.get("next", ""))
        return False

    def __call__(self, request):
        response = self.get_response(request)
        if self._needs_opener_reference(request):
            response["Cross-Origin-Opener-Policy"] = "unsafe-none"
        return response


def _session_credential(request: HttpRequest, session_user_pk: object) -> ActivityCredential | None:
    """The session credential for a row written now, or None when the session did not authenticate
    the request.

    DRF writes the principal of the authentication class that succeeded back onto `request.user`.
    An authentication class that records its own credential replaces this resolver. Another
    principal here means that a class authenticated the request without recording a credential,
    so the row must not name the session cookie.
    The check compares primary keys, not objects, because later middleware such as django-otp's
    wraps the same user in a new object.
    """
    if getattr(request.user, "pk", None) != session_user_pk:
        return None
    return session_activity_credential(request, get_original_user_id_from_session(request))


def _session_key(request: HttpRequest) -> str | None:
    return getattr(getattr(request, "session", None), "session_key", None)


# Credentials a person holds. A server-minted sandbox token is OAuth too, but it binds a task.
_MCP_INTENT_CREDENTIAL_TYPES = frozenset({"oauth", "personal_api_key"})


def _resolved_team_id(response: HttpResponse) -> int | None:
    """The team that a DRF view resolved for the request, read without a query.

    Reads only the cached values, because a view that never resolved a team has no team to report.
    """
    renderer_context = getattr(response, "renderer_context", None) or {}
    cached = getattr(renderer_context.get("view"), "__dict__", {})
    team = cached.get("team")
    if isinstance(team, Team):
        return team.id
    team_id = cached.get("team_id")
    return team_id if isinstance(team_id, int) else None


def _buffer_mcp_intent(request: HttpRequest, response: HttpResponse) -> None:
    """Keep the intent of an MCP read for the activity summary, which sees only the calls that write.

    Runs after the view, because bearer authentication sets the user inside it. The buffer is
    optional context, so a failure here must not fail the request.
    """
    if not settings.ACTIVITY_SUMMARY_MCP_BUFFER_ENABLED:
        return
    try:
        if request.headers.get(ACTIVITY_LOG_CLIENT_HEADER, "").strip().lower() != "mcp" or response.status_code >= 400:
            return
        intent = request.headers.get(ACTIVITY_LOG_INTENT_HEADER, "").strip()
        if not intent:
            return
        credential = activity_storage.get_credential()
        if (
            credential is None
            or credential.type not in _MCP_INTENT_CREDENTIAL_TYPES
            or credential.impersonated_by_id is not None
            or activity_storage.get_agent_task_id() is not None
        ):
            return
        user = activity_storage.get_user()
        team_id = _resolved_team_id(response)
        if user is None or team_id is None:
            return
        resolver_match = request.resolver_match
        buffer_mcp_intent(
            team_id=team_id,
            user_id=user.pk,
            session_id=sanitize_header_value(request.headers.get("X-Posthog-Mcp-Session-Id"))
            or sanitize_header_value(request.headers.get("X-Posthog-Mcp-Conversation-Id")),
            route_name=resolver_match.view_name if resolver_match else None,
            intent=intent,
        )
    except Exception:
        logger.warning("activity_summary.mcp_intent_buffer_failed", exc_info=True)


class ActivityLoggingMiddleware:
    """
    Middleware that sets the current user and impersonation status in activity storage
    for use by the activity logging system.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        # Lets bearer-auth code (which runs later, inside the view) attribute activity safely,
        # knowing the finally block below will clean up.
        activity_storage.mark_request_scoped()

        # Set user in activity storage if authenticated
        if request.user.is_authenticated:
            session_user_pk = request.user.pk
            activity_storage.set_user(request.user)
            activity_storage.set_was_impersonated(is_impersonated_session(request))
            activity_storage.set_credential_resolver(lambda: _session_credential(request, session_user_pk))
            record_agent_intent(request)

        client_header = request.headers.get(ACTIVITY_LOG_CLIENT_HEADER)
        if client_header:
            activity_storage.set_client(client_from_header(client_header))

        activity_storage.set_ip_address(pop_mcp_client_ip(request) or get_ip_address(request) or None)

        session_key = _session_key(request)
        entry_resolver = activity_storage.get_credential_resolver()
        entry_credential = activity_storage.get_credential()

        def request_credential() -> ActivityCredential | None:
            # The session resolver reads the session key when it is called. Logout and a password change replace
            # the key but keep the resolver, so return the credential read at entry, which names the session that
            # authenticated the request. A login or a bearer authentication class sets a new resolver.
            if activity_storage.get_credential_resolver() is entry_resolver and _session_key(request) != session_key:
                return entry_credential
            return activity_storage.get_credential()

        setattr(request, REQUEST_CREDENTIAL_RESOLVER_ATTR, request_credential)
        try:
            response = self.get_response(request)
            _buffer_mcp_intent(request, response)
        finally:
            # django-structlog's RequestMiddleware wraps this one, so it logs request_finished after clear_all()
            # below. request_failed fires inside the view, so it calls the live resolver set above instead.
            credential = request_credential()
            if credential is not None and credential.type == "session" and credential.id is None:
                # A login over another user's session flushes it, so the new session has no key yet.
                # SessionMiddleware saves it with a key before django-structlog writes request_finished.
                impersonated_by_id = credential.impersonated_by_id
                setattr(
                    request,
                    REQUEST_CREDENTIAL_RESOLVER_ATTR,
                    lambda: session_activity_credential(request, impersonated_by_id),
                )
            else:
                setattr(request, REQUEST_CREDENTIAL_RESOLVER_ATTR, lambda: credential)
            # Clean up activity storage after request
            activity_storage.clear_all()

        return response


class SocialAuthExceptionMiddleware:
    """
    Middleware to handle custom social auth exceptions.
    """

    _AUTH_FAILED_PREFIX = "Authentication failed: "

    # `OrganizationInvite.validate()` codes mapped to login page error codes.
    _INVITE_ERROR_CODES = {
        "expired": "invalid_invite",
        "invalid_recipient": "invite_email_mismatch",
        "user_already_member": "invite_already_member",
        "existing_email_address": "invite_email_taken",
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request: HttpRequest, exception: Exception) -> HttpResponse | None:
        # Only handle exceptions on OAuth callback URLs
        if not request.path.startswith("/complete/") and not request.path.startswith("/login/"):
            return None

        if request.path == "/complete/oidc/" and isinstance(
            exception, (AuthException, ValidationError, requests.RequestException)
        ):
            oidc_logger.info(
                "oidc_callback_failed",
                failure_type=type(exception).__name__,
                identity_provider_config_id=request.session.get("oidc_config_id"),
                organization_id=request.session.get("oidc_organization_id"),
            )

        # Handle AuthCanceled (user cancelled OAuth flow)
        if isinstance(exception, AuthCanceled):
            return redirect(sso_failure_redirect_url(request, "oauth_cancelled"))

        # Handle AuthFailed with specific error codes that have dedicated frontend messages
        if isinstance(exception, AuthFailed) and len(exception.args) >= 1:
            error = exception.args[0]
            if error in (
                "saml_sso_enforced",
                "google_sso_enforced",
                "github_sso_enforced",
                "gitlab_sso_enforced",
                "chatgpt_sso_enforced",
                "sso_enforced",
                "reauth_user_mismatch",
                "access_blocked",
            ):
                return redirect(sso_failure_redirect_url(request, error))

        # The OAuth `state` saved in the session when the flow started is gone or does not match the callback.
        # The library text gives the person no next step, so the login page shows its own copy for this code.
        if isinstance(exception, (AuthStateMissing, AuthStateForbidden)):
            return redirect(sso_failure_redirect_url(request, "oauth_state_invalid"))

        if isinstance(exception, AuthFailed) and exception.args[:1] == (IMPERSONATED_SOCIAL_LINK_ERROR,):
            link_failure_url = account_link_failure_redirect_url(
                request, "impersonation_blocked", IMPERSONATED_SOCIAL_LINK_ERROR
            )
            if link_failure_url:
                return redirect(link_failure_url)

        # Handle any other social auth exception by passing the error detail to the frontend
        if isinstance(exception, AuthException):
            error_detail = self._get_error_detail(exception)
            return redirect(sso_failure_redirect_url(request, "social_login_failure", error_detail=error_detail))

        # The social auth pipeline validates invites with DRF exceptions. The callback is a plain
        # Django view, so without this branch they render the 500 page.
        if isinstance(exception, ValidationError):
            error_code = self._INVITE_ERROR_CODES.get(self._error_code(exception), "social_login_failure")
            return redirect(sso_failure_redirect_url(request, error_code))

        # social-core wraps only ConnectionError from provider calls, so a read timeout or a provider 5xx
        # arrives here as a plain requests error. The detail holds the provider URL, so it stays out of the redirect.
        if isinstance(exception, requests.RequestException):
            return redirect(sso_failure_redirect_url(request, "social_login_failure"))

        return None

    def _error_code(self, exception: ValidationError) -> str:
        # `OrganizationInvite.validate()` raises ValidationError("message", code=...), which DRF stores
        # as a one-element list. Any other shape gets the generic login message.
        codes = exception.get_codes()
        first = codes[0] if isinstance(codes, list) and codes else None
        return first if isinstance(first, str) else "unknown"

    def _get_error_detail(self, exception: AuthException) -> str:
        error_detail = str(exception).strip()

        if isinstance(exception, AuthFailed):
            error_detail = self._strip_auth_failed_prefix(error_detail)

        return error_detail or "An unexpected error occurred during authentication."

    def _strip_auth_failed_prefix(self, error_detail: str) -> str:
        if error_detail.startswith(self._AUTH_FAILED_PREFIX):
            return error_detail[len(self._AUTH_FAILED_PREFIX) :].strip()
        return error_detail


# Page prefixes kept per block, keyed by the page that explains it. An invite targets the inviting
# organization, which this check never judges. Partner consent can target an organization that the
# partner pays for, which this check also never judges. Settling the balance is how a member lifts
# a deactivation; no payment restores a pending deletion. `organizationLogic` holds the same table.
ALLOWED_WHILE_BLOCKED: dict[str, tuple[str, ...]] = {
    "/organization-pending-deletion": (
        "/organization-pending-deletion",
        "/signup/",
        "/agentic/authorize",
        "/_app_context",
    ),
    "/organization-deactivated": (
        "/organization-deactivated",
        "/_app_context",
        "/signup/",
        "/agentic/authorize",
        "/organization/billing",
        "/billing/authorization_status",
    ),
}


def organization_block_page(organization: Organization) -> Optional[str]:
    """The page explaining why this organization is closed to its members, or None when it is open.

    Only an explicit `False` deactivates. `is_active` is nullable, but the migration that added it
    backfilled every row to `True` and operators write `False` explicitly, so a null means "never
    deactivated".
    """
    if organization.is_pending_deletion:
        return "/organization-pending-deletion"
    if organization.is_active is False:
        return "/organization-deactivated"
    return None


class IPRestrictionsMiddleware(MiddlewareMixin):
    """Block requests from an IP that the caller's organization does not allow.

    Runs after `AuthenticationMiddleware` for session requests. Routed viewsets defer to
    `IPRestrictionsPermission` so the check includes the view's team and organization overrides.
    Both use the cached organization restrictions and
    `get_restriction_client_ip`, which rejects a spoofed X-Forwarded-For and fails closed when no
    verified IP is available.
    """

    def process_view(
        self,
        request: HttpRequest,
        view_func: Callable[..., HttpResponse],
        view_args: tuple[object, ...],
        view_kwargs: dict[str, object],
    ) -> HttpResponse | None:
        if request.path in ("/logout", "/logout/"):
            return None
        try:
            enforce_ip_restrictions(request, getattr(request, "user", None))
        except PermissionDenied as error:
            if (
                request.method in ("GET", "HEAD")
                and not request.path_info.startswith("/api/")
                and "text/html" in request.headers.get("Accept", "")
            ):
                response = render(
                    request,
                    "ip_restricted.html",
                    {"detail": str(error.detail), "retry_url": escape_leading_slashes(request.get_full_path())},
                    status=403,
                )
                add_never_cache_headers(response)
                return response
            return JsonResponse(
                {
                    "type": "authentication_error",
                    "code": "ip_not_allowed",
                    "detail": str(error.detail),
                    "ip": get_restriction_client_ip(request),
                },
                status=403,
            )
        return None


class ActiveOrganizationMiddleware:
    """Keep members out of an organization that is deactivated or pending deletion.

    Runs after `AutoProjectMiddleware`, which switches the user into the organization a
    `/project/<id>` URL names, so this middleware needs no path parsing of its own.
    `test_middleware.py` pins the order.

    This is UX, not enforcement: every `/api` path is skipped, and `ActiveOrganizationPermission`
    is what holds the API.
    """

    _IGNORED_PATHS = ("/logout", "/api", "/admin")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        # Skip middleware for static assets, logout, and org switching endpoints
        if any(request.path.startswith(path) for path in self._IGNORED_PATHS):
            return self.get_response(request)

        if not request.user.is_authenticated or request.user.is_anonymous:
            return self.get_response(request)

        user = cast(User, request.user)
        organization = user.current_organization

        if organization is None:
            return self.get_response(request)

        block_page = organization_block_page(organization)

        if block_page is None:
            # A member sitting on a block page has been let back in.
            return redirect("/") if request.path in ALLOWED_WHILE_BLOCKED else self.get_response(request)

        if any(request.path.startswith(allowed) for allowed in ALLOWED_WHILE_BLOCKED[block_page]):
            return self.get_response(request)

        return redirect(block_page)


# Session key used to mark an impersonation session as read-only
IMPERSONATION_READ_ONLY_SESSION_KEY = "impersonation_read_only"

# Session key holding the reason the operator gave when impersonation started (or was
# up/downgraded). Persisted server-side so the reason survives both Django-admin and
# in-app starts and can be surfaced to the frontend and the activity log.
IMPERSONATION_REASON_SESSION_KEY = "impersonation_reason"


def is_read_only_impersonation(request: HttpRequest) -> bool:
    """Check if the current session is a read-only impersonation session."""
    return is_impersonated_session(request) and request.session.get(IMPERSONATION_READ_ONLY_SESSION_KEY, False)


# HTTP methods that are considered idempotent/safe and allowed during impersonation
IMPERSONATION_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

# Requests allowed despite using a non-idempotent method during read-only impersonation,
# as (method, path) pairs. These should be requests that are safe or necessary for the
# impersonated session to function. Each entry permits a single method so a path match
# can't authorize other mutating methods on overlapping routes (e.g. DELETE
# /api/.../query/<id>/ cancels a query and must stay blocked).
# Paths support both prefix strings and compiled regex patterns.
READ_ONLY_IMPERSONATION_ALLOWLISTED_PATHS: list[tuple[str, str | re.Pattern]] = [
    # These endpoints use POST but are read-only: the optional segment matches the
    # schema-upgrade action /query/upgrade/ and query-kind paths, which start uppercase
    # and may contain digits (e.g. PathsV2Query), mirroring the route in posthog/api/query.py
    (
        "POST",
        re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/query(?:/(?:upgrade|[A-Z][A-Za-z0-9]*))?/?$"),
    ),
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/insights/viewed/?$")),
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/metalytics/?$")),
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/endpoints/[^/]+/run/?$")),
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/endpoints/[^/]+/materialization_preview/?$")),
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/endpoints/last_execution_times/?$")),
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/persons/batch_by_distinct_ids/?$")),
    # POST but read-only: reads how the person's key properties changed within an insight data point's
    # time window. It takes the data point's actors query as the body, which is why it is not a GET. The
    # action is named exactly, because the same detail prefix hosts the mutating person actions
    # (delete_property, update_property, split).
    (
        "POST",
        re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/persons/[^/]+/properties_timeline/?$"),
    ),
    # POST but read-only: loads stack frame records (source context) for error tracking UI
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/error_tracking/stack_frames/batch_get/?$")),
    # POST but read-only: returns metadata about available incremental fields / columns
    # for a data warehouse schema. Validates external credentials and lists schemas
    # against the customer's source — no PostHog-side mutations.
    (
        "POST",
        re.compile(
            r"^/api/(environments|projects)/([0-9]+|@current)/external_data_schemas/[^/]+/incremental_fields/?$"
        ),
    ),
    # POST but read-only: parses the query's SQL to report whether it can be materialized
    # incrementally, and writes nothing. The editor calls it on every open of a model's
    # materialization panel, so blocking it hides the whole Refresh mode section with no error.
    # The action is named exactly, because the same prefix hosts the mutating saved-query
    # actions (materialize, run, cancel, resume).
    (
        "POST",
        re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/warehouse_saved_queries/check_incremental/?$"),
    ),
    # POST but read-only: reads the project facts that decide how to configure a new experiment, for
    # support on identity and bucketing tickets. The action is named exactly, because the same prefix
    # hosts the mutating experiment actions.
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/experiments/setup_context/?$")),
    # POST but read-only: kicks off insight/dashboard/session replay export renders (e.g. MP4)
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/exports/?$")),
    # POST but read-only: counts the persons a workflow audience matches. The action is named
    # exactly, because the same `hog_flows/` prefix hosts the writing actions (publish, run).
    ("POST", re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/hog_flows/user_blast_radius/?$")),
    # POST but read-only: the Logs product sends its queries as POST because the filter payload
    # is too large for a query string. Action names are enumerated rather than allowing the whole
    # `logs/` prefix, which also hosts writing CRUD viewsets (alerts, views, sampling_rules,
    # retention_rules, metric_rules, anomalies).
    (
        "POST",
        re.compile(
            r"^/api/(environments|projects)/([0-9]+|@current)/logs/"
            r"(query|sparkline|facet_values|count-ranges|count|services|patterns_diff|patterns|group-by)/?$"
        ),
    ),
    # POST but read-only: same reasoning for the Traces (tracing spans) product
    (
        "POST",
        re.compile(
            r"^/api/(environments|projects)/([0-9]+|@current)/tracing/spans/"
            r"(query|count|symbol-stats|sparkline|duration-histogram|latency-heatmap|latency_percentiles|aggregate|tree"
            r"|attribute-breakdown|trace/[a-zA-Z0-9]+)/?$"
        ),
    ),
    # POST but read-only: same reasoning for the Metrics product
    (
        "POST",
        re.compile(r"^/api/(environments|projects)/([0-9]+|@current)/metrics/(query|samples|characterize)/?$"),
    ),
    # Allow upgrading from read-only to read-write impersonation
    ("POST", "/admin/impersonation/upgrade/"),
    # Logout is POST in Django 5; the frontend submits to `/logout` (no trailing slash),
    # while Django's URL config accepts both via opt_slash_path — match both forms.
    ("POST", re.compile(r"^/logout/?$")),
    # OAuth consent submission and token exchange. Both run as POST during the OAuth flow.
    # Scopes minted while read-only impersonation is active are filtered through
    # `posthog.scopes.checks.downgrade_scopes_to_read_only` in `OAuthAuthorizationView` so the
    # resulting tokens can't grant write access. Tokens minted here are also tagged with
    # the impersonator and revoked when impersonation ends.
    ("POST", re.compile(r"^/oauth/authorize/?$")),
    ("POST", re.compile(r"^/oauth/token/?$")),
]


class ImpersonationReadOnlyMiddleware:
    """
    Restricts impersonated sessions to read-only (idempotent) HTTP methods.

    When a staff user is impersonating another user via django-loginas,
    this middleware blocks non-idempotent requests (POST, PUT, PATCH, DELETE)
    to prevent unintended modifications to the impersonated user's data.

    Safe methods (GET, HEAD, OPTIONS, TRACE) are always allowed.
    Specific paths can be allowlisted via READ_ONLY_IMPERSONATION_ALLOWLISTED_PATHS.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        if not is_read_only_impersonation(request):
            return self.get_response(request)

        # Admin paths run as the original staff user (see AdminImpersonationMiddleware),
        # so impersonation read-only restrictions don't apply there.
        if request.path.startswith("/admin/"):
            return self.get_response(request)

        if request.method in IMPERSONATION_SAFE_METHODS:
            return self.get_response(request)

        if self._is_request_allowlisted(request):
            return self.get_response(request)

        if self._is_allowed_users_request(request):
            return self.get_response(request)

        return JsonResponse(
            {
                "type": "authentication_error",
                "code": "impersonation_read_only",
                "detail": "This action is not allowed during read-only user impersonation.",
            },
            status=403,
        )

    def _is_request_allowlisted(self, request: HttpRequest) -> bool:
        for allowed_method, allowed_path in READ_ONLY_IMPERSONATION_ALLOWLISTED_PATHS:
            if request.method != allowed_method:
                continue
            if isinstance(allowed_path, re.Pattern):
                if allowed_path.match(request.path):
                    return True
            elif request.path.startswith(allowed_path):
                return True
        return False

    def _is_allowed_users_request(self, request: HttpRequest) -> bool:
        """
        Allow switching organizations.

        Switching occurs via a PATCH to /api/users/@me/ that only contains `set_current_organization`.
        """
        if request.method != "PATCH":
            return False

        if request.path not in ("/api/users/@me/", "/api/users/@me"):
            return False

        try:
            body = json.loads(request.body)
            return isinstance(body, dict) and set(body.keys()) == {"set_current_organization"}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return False


_FORMAT_SUFFIX = re.compile(r"\.[a-z0-9]+/?$")

IMPERSONATION_BLOCKED_PATHS: list[str] = [
    "/api/users/",
    "/api/personal_api_keys/",
    "/api/ai_gateway/dev_tokens/",
    "/api/webauthn/register/",
    "/api/webauthn/credentials/",
    "/disconnect/",
]


class ImpersonationBlockedPathsMiddleware:
    """
    Blocks non-idempotent requests to specific paths during any impersonation session.

    Paths in IMPERSONATION_BLOCKED_PATHS are restricted to read-only access
    when a staff user is impersonating another user.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        if not is_impersonated_session(request):
            return self.get_response(request)

        if request.method in IMPERSONATION_SAFE_METHODS:
            return self.get_response(request)

        # Django routes on path_info, which leaves out the mount prefix that request.path carries.
        blocked_path = self._blocked_path(request.path_info)
        if blocked_path is None:
            return self.get_response(request)

        if self._is_allowed_users_request(request):
            return self.get_response(request)

        record_impersonation_block(blocked_path)
        return JsonResponse(
            {
                "type": "authentication_error",
                "code": "impersonation_path_blocked",
                "detail": "This action is not allowed during impersonation.",
            },
            status=403,
        )

    def _blocked_path(self, path: str) -> str | None:
        # The router also routes paths with no trailing slash or with a format suffix (.json) to the same viewset.
        normalized_path = _FORMAT_SUFFIX.sub("", path)
        normalized_path = normalized_path if normalized_path.endswith("/") else f"{normalized_path}/"
        return next(
            (blocked_path for blocked_path in IMPERSONATION_BLOCKED_PATHS if normalized_path.startswith(blocked_path)),
            None,
        )

    def _is_allowed_users_request(self, request: HttpRequest) -> bool:
        """
        Allow switching organizations.

        Switching occurs via a PATCH to /api/users/@me/ that only contains `set_current_organization`.
        """
        if request.method != "PATCH":
            return False

        if request.path_info not in ("/api/users/@me/", "/api/users/@me"):
            return False

        try:
            body = json.loads(request.body)
            return isinstance(body, dict) and set(body.keys()) == {"set_current_organization"}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return False


def impersonated_session_logout(request: HttpRequest) -> HttpResponse:
    """
    Log out of an impersonated session. Redirects to a safe `next` target when
    provided (e.g. `/` to return to the PostHog app), otherwise back to the
    impersonated user's admin change page.
    """
    next_url = request.GET.get("next")
    safe_next = (
        next_url if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}) else None
    )

    if not is_impersonated_session(request):
        return redirect(safe_next or "/admin/")

    impersonated_user_pk = request.user.pk
    end_impersonation(request)
    return redirect(safe_next or f"/admin/posthog/user/{impersonated_user_pk}/change/")
