"""HTTP entrypoints for the auth.md `anonymous` identity type. The logic lives in `posthog.agent_registration`."""

import ipaddress
from typing import Any, cast

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views import View

import structlog
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from posthog.agent_registration import tokens
from posthog.agent_registration.authentication import AgentRegistrationAuthentication, AgentRegistrationPrincipal
from posthog.agent_registration.availability import registration_enabled
from posthog.agent_registration.capabilities import POST_CLAIM_SCOPES, PRE_CLAIM_SCOPES, capability_list
from posthog.agent_registration.registration import (
    CLAIM_POLL_INTERVAL_SECONDS,
    PRIVACY_POLICY_URL,
    TERMS_OF_SERVICE_URL,
    AgentAuthError,
    CloudRegion,
    approve_claim,
    claim_verification_uri,
    current_region,
    exchange_identity_assertion,
    poll_claim,
    register_anonymous,
    registration_for_claim_attempt,
    registration_status,
    start_claim,
)
from posthog.api.id_jag import JWT_BEARER_GRANT_TYPE
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.cloud_utils import get_api_host
from posthog.helpers.impersonation import is_impersonated
from posthog.models.agent_registration import AgentRegistration
from posthog.models.user import User
from posthog.rate_limit import IPThrottle
from posthog.schema_enums import ProductKey
from posthog.utils import get_trusted_client_ip

logger = structlog.get_logger(__name__)

# A response that carries a token or a user code must not be cached (RFC 6749 section 5.1, RFC 8628 section 3.2).
NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def client_address(request: HttpRequest) -> str | None:
    """The address that the registration limits count against.

    A forwarded address counts only when every hop is a trusted proxy, so a caller can't pick its own bucket. An
    IPv6 client counts as its /64 network, because one subscriber usually holds a whole /64.
    """
    try:
        address = ipaddress.ip_address(get_trusted_client_ip(request) or request.META.get("REMOTE_ADDR") or "")
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


class AgentClientAddressThrottle(IPThrottle):
    def get_cache_key(self, request: Request, view: APIView) -> str:
        return self.cache_format % {"scope": self.scope, "ident": client_address(request) or "unknown"}


class AgentRegistrationStatusThrottle(SimpleRateThrottle):
    scope = "agent_registration_status"
    rate = "30/minute"

    def get_cache_key(self, request: Request, view: APIView) -> str:
        # Keyed on the registration, because the agent can mint a new access token whenever it wants one.
        principal = cast(AgentRegistrationPrincipal, request.user)
        return self.cache_format % {"scope": self.scope, "ident": principal.registration.id}


class AgentAuthErrorSerializer(serializers.Serializer):
    error = serializers.CharField(help_text="A machine-readable error code, such as `capability_requires_claim`.")
    error_description = serializers.CharField(help_text="What went wrong and what to do next.")


class AgentCapabilitySerializer(serializers.Serializer):
    capability = serializers.CharField(help_text="The product key this capability turns on, such as `error_tracking`.")
    granted = serializers.BooleanField(help_text="Whether the agent can turn this product on before the claim.")
    reason = serializers.CharField(
        required=False,
        help_text="Why the capability isn't granted. `capability_requires_claim` means a person must claim first.",
    )


class AgentProjectDetailsSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="The project ID.")
    name = serializers.CharField(help_text="The project name.")
    api_token = serializers.CharField(help_text="The project token (`phc_`) that SDKs send events with.")
    api_host = serializers.CharField(help_text="The host SDKs send events to.")


class AgentEventsSerializer(serializers.Serializer):
    since = serializers.DateTimeField(help_text="The count covers events PostHog received after this time.")
    count = serializers.IntegerField(help_text="The number of events PostHog received.")
    recent_event_names = serializers.ListField(
        child=serializers.CharField(),
        help_text="Up to 20 distinct event names among those events, so the agent can check its custom events.",
    )


class AgentRegistrationStatusSerializer(serializers.Serializer):
    registration_id = serializers.CharField(help_text="The registration ID, `reg_` followed by a UUID.")
    status = serializers.ChoiceField(choices=AgentRegistration.Status.choices, help_text="The registration status.")
    claim_state = serializers.CharField(help_text="`pending` while a claim link and code are live, `none` otherwise.")
    expires_at = serializers.DateTimeField(help_text="When the project and its data are deleted unless claimed.")
    region = serializers.CharField(allow_null=True, help_text="The PostHog Cloud region of the project, or null.")
    project = AgentProjectDetailsSerializer(help_text="The project the agent registered.")
    events = AgentEventsSerializer(help_text="The events PostHog received for the project since registration.")
    capabilities = AgentCapabilitySerializer(many=True, help_text="Which products need a claim first.")


@extend_schema(tags=["agent_registration"], extensions={"x-product": "core", "x-internal": True})
class AgentRegistrationViewSet(viewsets.ViewSet):
    """The one API call an agent can make before a person claims its project. Only a pre-claim access token
    reaches it."""

    authentication_classes = [AgentRegistrationAuthentication]
    permission_classes = [IsAuthenticated]
    throttle_classes = [AgentRegistrationStatusThrottle]

    @extend_schema(responses={200: AgentRegistrationStatusSerializer})
    @action(methods=["GET"], detail=False)
    def status(self, request: Request) -> Response:
        """The event count, a sample of event names, the expiry and the claim state of the registered project."""
        principal = cast(AgentRegistrationPrincipal, request.user)
        if "project:read" not in principal.scopes:
            return Response(
                {"error": "insufficient_scope", "error_description": "The access token doesn't hold `project:read`."},
                status=status.HTTP_403_FORBIDDEN,
            )
        current = registration_status(principal.registration)
        registration = current.registration
        team = registration.team
        return Response(
            AgentRegistrationStatusSerializer(
                {
                    "registration_id": registration.registration_id,
                    "status": registration.status,
                    "claim_state": current.claim_state,
                    "expires_at": registration.expires_at,
                    "region": current_region(),
                    "project": {
                        "id": team.id,
                        "name": team.name,
                        "api_token": team.api_token,
                        "api_host": get_api_host(),
                    },
                    "events": {
                        "since": current.events_since,
                        "count": current.event_count,
                        "recent_event_names": current.recent_event_names,
                    },
                    "capabilities": capability_list(),
                }
            ).data
        )


class AgentClaimStartRequestSerializer(serializers.Serializer):
    claim_token = serializers.CharField(help_text="The `clm_` claim token the registration returned.")
    email = serializers.EmailField(
        required=False,
        allow_blank=True,
        help_text="The email of the person who should claim the project. When set, only that account can claim it.",
    )


class AgentClaimAttemptSerializer(serializers.Serializer):
    user_code = serializers.CharField(help_text="The code the person types on the claim page.")
    expires_in = serializers.IntegerField(help_text="Seconds until the code and the link expire.")
    verification_uri = serializers.CharField(help_text="The claim page the person opens.")
    interval = serializers.IntegerField(help_text="Seconds the agent waits between polls of the token endpoint.")


class AgentClaimStartResponseSerializer(serializers.Serializer):
    registration_id = serializers.CharField(help_text="The registration ID.")
    status = serializers.CharField(help_text="The claim attempt status, `initiated`.")
    expires_at = serializers.DateTimeField(help_text="When the claim attempt expires.")
    claim_attempt = AgentClaimAttemptSerializer(help_text="What to show the person, and how to poll.")


class AgentClaimThrottle(AgentClientAddressThrottle):
    scope = "agent_registration_claim"
    rate = "20/hour"


@extend_schema(tags=["agent_registration"], extensions={"x-product": "core", "x-internal": True})
class AgentClaimViewSet(viewsets.ViewSet):
    """The auth.md claim endpoint. The claim token is the only credential, so the request needs no other one."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [AgentClaimThrottle]

    @validated_request(
        AgentClaimStartRequestSerializer,
        responses={
            200: OpenApiResponse(response=AgentClaimStartResponseSerializer),
            404: OpenApiResponse(response=AgentAuthErrorSerializer),
            409: OpenApiResponse(response=AgentAuthErrorSerializer),
            410: OpenApiResponse(response=AgentAuthErrorSerializer),
        },
    )
    def create(self, request: ValidatedRequest) -> Response:
        """Start a claim. Show the person the code and the link, then poll the token endpoint with the claim grant."""
        try:
            attempt = start_claim(request.validated_data["claim_token"], request.validated_data.get("email") or None)
        except AgentAuthError as e:
            return Response(e.body(), status=e.http_status)
        expires_in = max(0, int((attempt.expires_at - timezone.now()).total_seconds()))
        return Response(
            AgentClaimStartResponseSerializer(
                {
                    "registration_id": attempt.registration.registration_id,
                    "status": "initiated",
                    "expires_at": attempt.expires_at,
                    "claim_attempt": {
                        "user_code": attempt.user_code,
                        "expires_in": expires_in,
                        "verification_uri": claim_verification_uri(attempt.attempt_token),
                        "interval": CLAIM_POLL_INTERVAL_SECONDS,
                    },
                }
            ).data,
            headers=NO_STORE_HEADERS,
        )


class AgentRegistrationIPThrottle(AgentClientAddressThrottle):
    scope = "agent_registration"
    rate = "5/hour"


class AgentRegistrationGlobalThrottle(SimpleRateThrottle):
    scope = "agent_registration_global"

    def get_rate(self) -> str:
        return f"{settings.AGENT_REGISTRATION_GLOBAL_HOURLY_LIMIT}/hour"

    def get_cache_key(self, request: Request, view: APIView) -> str:
        return self.cache_format % {"scope": self.scope, "ident": "all"}


def _no_store(body: dict[str, Any], http_status: int = status.HTTP_200_OK) -> JsonResponse:
    return JsonResponse(body, status=http_status, headers=NO_STORE_HEADERS)


def _invalid_registration_request(description: str) -> JsonResponse:
    return JsonResponse(
        {"error": "invalid_request", "error_description": description}, status=status.HTTP_400_BAD_REQUEST
    )


class AnonymousRegistrationSerializer(serializers.Serializer):
    products = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Space-separated products to turn on, like the `scope` parameter at this endpoint.",
    )
    terms_accepted = serializers.BooleanField(
        default=False,
        help_text="Whether the operator of the agent accepts PostHog's terms of service and privacy policy.",
    )
    region = serializers.ChoiceField(
        choices=CloudRegion.choices, required=False, help_text="The PostHog Cloud region for the project."
    )

    def validate_products(self, value: str) -> list[ProductKey]:
        names = value.replace(",", " ").split()
        known = {product.value for product in ProductKey}
        unknown = [name for name in names if name not in known]
        if unknown:
            raise serializers.ValidationError(f"Unknown products: {', '.join(unknown)}.")
        return [ProductKey(name) for name in names]


def handle_anonymous_registration(request: HttpRequest, view: View) -> JsonResponse:
    """The identity endpoint for `{"type": "anonymous"}`. PostHog advertises its token endpoint as the identity
    endpoint, so the token view hands this request over."""
    if request.headers.get("Origin"):
        return _invalid_registration_request("Agents register from their own process, not from a web page.")
    drf_request = cast(Request, request)
    for throttle_class in (AgentRegistrationIPThrottle, AgentRegistrationGlobalThrottle):
        throttle = throttle_class()
        # The throttles read only `request.META` and ignore the view, so a Django view serves as well.
        if not throttle.allow_request(drf_request, cast(APIView, view)):
            wait = throttle.wait()
            return JsonResponse(
                {"error": "rate_limited", "error_description": "Too many registrations. Try again later."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(int(wait or 60))},
            )
    serializer = AnonymousRegistrationSerializer(data=request.POST)
    if not serializer.is_valid():
        return _invalid_registration_request(str(next(iter(serializer.errors.values()))[0]))
    address = client_address(request)
    if address is None:
        return _invalid_registration_request("PostHog couldn't read the address this request came from.")
    try:
        registered = register_anonymous(
            products=serializer.validated_data.get("products", []),
            operator_accepted_terms=serializer.validated_data["terms_accepted"],
            region=serializer.validated_data.get("region"),
            client_address=address,
        )
    except AgentAuthError as e:
        return JsonResponse(e.body(), status=e.http_status)

    registration = registered.registration
    team = registration.team
    return _no_store(
        {
            "registration_id": registration.registration_id,
            "registration_type": "anonymous",
            "identity_assertion": registered.identity_assertion.token,
            "assertion_expires": registered.identity_assertion.expires_at.isoformat(),
            "pre_claim_scopes": list(PRE_CLAIM_SCOPES),
            "post_claim_scopes": list(POST_CLAIM_SCOPES),
            "claim_url": f"{settings.SITE_URL.rstrip('/')}/oauth/agent-claim/",
            "claim_token": registered.claim_token,
            "claim_token_expires": registration.expires_at.isoformat(),
            "region": current_region(),
            "project": {
                "id": team.id,
                "api_token": team.api_token,
                "api_host": get_api_host(),
                "expires_at": registration.expires_at.isoformat(),
            },
            "products": [{"product": outcome.product, "status": outcome.status} for outcome in registered.products],
            "terms_of_service": TERMS_OF_SERVICE_URL,
            "privacy_policy": PRIVACY_POLICY_URL,
        },
        status.HTTP_201_CREATED,
    )


def handle_registration_assertion(request: HttpRequest) -> JsonResponse:
    """The jwt-bearer grant for an identity assertion this deployment issued. Unlike an ID-JAG, the assertion
    is the agent's only credential, so the grant takes no client authentication."""
    try:
        issued = exchange_identity_assertion(request.POST.get("assertion") or "", request.POST.get("scope"))
    except AgentAuthError as e:
        return JsonResponse(e.body(), status=e.http_status)
    return _no_store(
        {
            "access_token": issued.access_token,
            "token_type": "Bearer",
            "expires_in": issued.expires_in_seconds,
            "scope": " ".join(issued.scopes),
        }
    )


def handle_claim_grant(request: HttpRequest) -> JsonResponse:
    try:
        claimed = poll_claim(request.POST.get("claim_token") or "")
    except AgentAuthError as e:
        return JsonResponse(e.body(), status=e.http_status)
    return _no_store(
        {
            "access_token": claimed.access_token.access_token,
            "token_type": "Bearer",
            "expires_in": claimed.access_token.expires_in_seconds,
            "scope": " ".join(claimed.access_token.scopes),
            "identity_assertion": claimed.identity_assertion.token,
            "assertion_expires": claimed.identity_assertion.expires_at.isoformat(),
        }
    )


def token_endpoint_response(request: HttpRequest, view: View) -> JsonResponse | None:
    """The token endpoint's answer to an auth.md anonymous-registration request, or None for any other request."""
    if not registration_enabled():
        return None
    grant_type = request.POST.get("grant_type")
    if grant_type == JWT_BEARER_GRANT_TYPE and tokens.is_registration_assertion(request.POST.get("assertion") or ""):
        return handle_registration_assertion(request)
    if grant_type == tokens.CLAIM_GRANT_TYPE:
        return handle_claim_grant(request)
    # Agent metadata names this endpoint as the identity endpoint, where a registration has a type and no grant.
    if grant_type is None and request.POST.get("type") == "anonymous":
        return handle_anonymous_registration(request, view)
    return None


class AgentClaimPageView(LoginRequiredMixin, View):
    """The page where a person claims a project an agent created. A signed-out person goes through login or
    signup and comes back here, because the login redirect keeps this URL in `next`."""

    template_name = "agent_claim.html"

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if not registration_enabled():
            raise Http404()
        return super().dispatch(request, *args, **kwargs)

    def get(self, request: HttpRequest) -> HttpResponse:
        attempt_token = request.GET.get("claim_attempt_token", "")
        return self._render_claim_form(request, attempt_token)

    def post(self, request: HttpRequest) -> HttpResponse:
        attempt_token = request.POST.get("claim_attempt_token", "")
        # Claiming hands the agent tokens that act as this person, which an impersonating staff member must not do.
        if is_impersonated(request):
            return self._render_claim_form(
                request, attempt_token, "You can't claim a project while you impersonate someone.", 403
            )
        try:
            claimed = approve_claim(
                attempt_token,
                request.POST.get("user_code", ""),
                cast(User, request.user),
                terms_accepted=request.POST.get("terms_accepted") == "on",
            )
        except AgentAuthError as e:
            return self._render_claim_form(request, attempt_token, e.description, e.http_status)
        return render(
            request,
            self.template_name,
            {
                "claimed": True,
                "organization_name": claimed.team.organization.name,
                "project_url": f"/project/{claimed.team_id}",
                "move_url": f"/project/{claimed.team_id}/settings/project-danger-zone#project-move",
            },
        )

    def _render_claim_form(
        self, request: HttpRequest, attempt_token: str, error: str | None = None, http_status: int = 200
    ) -> HttpResponse:
        registration = registration_for_claim_attempt(attempt_token)
        context: dict[str, Any] = {"error": error}
        if registration is not None:
            context.update(
                {
                    "registration": registration,
                    "claim_attempt_token": attempt_token,
                    "project_name": registration.team.name,
                    "organization_name": registration.team.organization.name,
                    "expires_at": registration.expires_at,
                    "terms_of_service_url": TERMS_OF_SERVICE_URL,
                    "privacy_policy_url": PRIVACY_POLICY_URL,
                }
            )
        return render(request, self.template_name, context, status=http_status)
