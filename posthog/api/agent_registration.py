"""HTTP entrypoints for the auth.md `anonymous` identity type. The logic lives in `posthog.agent_registration`."""

from datetime import datetime, timedelta
from typing import Any, cast

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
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

from posthog.hogql import ast
from posthog.hogql.query import execute_hogql_query

from posthog.agent_registration import tokens
from posthog.agent_registration.authentication import AgentRegistrationAuthentication, AgentRegistrationPrincipal
from posthog.agent_registration.capabilities import (
    ENABLEMENT_RECIPES,
    POST_CLAIM_SCOPES,
    PRE_CLAIM_SCOPES,
    ProductResult,
    capability_list,
    requires_claim,
)
from posthog.agent_registration.registration import (
    CLAIM_POLL_INTERVAL_SECONDS,
    AgentAuthError,
    approve_claim,
    claim_verification_uri,
    exchange_identity_assertion,
    poll_claim,
    register_anonymous,
    registration_enabled,
    registration_for_claim_attempt,
    start_claim,
)
from posthog.api.id_jag import JWT_BEARER_GRANT_TYPE
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.product_enablement import RECIPES
from posthog.clickhouse.workload import Workload
from posthog.cloud_utils import get_api_host
from posthog.helpers.impersonation import is_impersonated
from posthog.models.activity_logging.activity_log import Detail, dict_changes_between, log_activity
from posthog.models.agent_registration import AgentRegistration
from posthog.models.product_intent.product_intent import ProductIntent
from posthog.models.team import Team
from posthog.models.user import User
from posthog.rate_limit import IPThrottle
from posthog.schema_enums import ProductKey

logger = structlog.get_logger(__name__)


class AgentAuthErrorSerializer(serializers.Serializer):
    error = serializers.CharField(help_text="A machine-readable error code, such as `capability_requires_claim`.")
    error_description = serializers.CharField(help_text="What went wrong and what to do next.")


class AgentCapabilitySerializer(serializers.Serializer):
    capability = serializers.ChoiceField(choices=list(ProductKey), help_text="The product this capability turns on.")
    granted = serializers.BooleanField(help_text="Whether the agent can turn this product on before the claim.")
    reason = serializers.CharField(
        required=False, help_text="Why the capability isn't granted. `requires_claim` means a person must claim first."
    )


class AgentProjectDetailsSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="The project ID.")
    name = serializers.CharField(help_text="The project name.")
    api_token = serializers.CharField(help_text="The project token (`phc_`) that SDKs send events with.")
    api_host = serializers.CharField(help_text="The host SDKs send events to.")


class AgentRegistrationStatusSerializer(serializers.Serializer):
    registration_id = serializers.CharField(help_text="The registration ID, `reg_` followed by a UUID.")
    status = serializers.ChoiceField(choices=AgentRegistration.Status.choices, help_text="The registration status.")
    expires_at = serializers.DateTimeField(help_text="When the project and its data are deleted unless claimed.")
    project = AgentProjectDetailsSerializer(help_text="The project the agent registered.")
    pre_claim_scopes = serializers.ListField(
        child=serializers.CharField(), help_text="The scopes the agent holds before a person claims the project."
    )
    post_claim_scopes = serializers.ListField(
        child=serializers.CharField(), help_text="The scopes the agent gets after a person claims the project."
    )
    capabilities = AgentCapabilitySerializer(many=True, help_text="The products the agent can turn on now.")


class AgentProductsRequestSerializer(serializers.Serializer):
    products = serializers.ListField(
        child=serializers.ChoiceField(choices=list(ProductKey)),
        allow_empty=False,
        help_text="The products the agent picked. Products that need a claim fail with `capability_requires_claim`.",
    )


class AgentProductResultSerializer(serializers.Serializer):
    product = serializers.ChoiceField(choices=list(ProductKey), help_text="The product.")
    status = serializers.ChoiceField(
        choices=ProductResult.choices,
        help_text="`enabled` turned on a project setting, `intent_recorded` needed no setting.",
    )


class AgentProductsResponseSerializer(serializers.Serializer):
    results = AgentProductResultSerializer(many=True, help_text="One result for each requested product.")


class AgentEventsResponseSerializer(serializers.Serializer):
    since = serializers.DateTimeField(help_text="The count covers events PostHog received after this time.")
    count = serializers.IntegerField(help_text="The number of events PostHog received.")


def _scope_error(scope: str) -> Response:
    return Response(
        {"error": "insufficient_scope", "error_description": f"The access token doesn't hold `{scope}`."},
        status=status.HTTP_403_FORBIDDEN,
    )


@extend_schema(tags=["agent_registration"], extensions={"x-product": "core", "x-internal": True})
class AgentRegistrationViewSet(viewsets.ViewSet):
    """The API an agent can call before a person claims its project. Only a pre-claim access token reaches it."""

    authentication_classes = [AgentRegistrationAuthentication]
    permission_classes = [IsAuthenticated]

    def _principal(self, request: Request) -> AgentRegistrationPrincipal:
        return cast(AgentRegistrationPrincipal, request.user)

    @extend_schema(responses={200: AgentRegistrationStatusSerializer})
    @action(methods=["GET"], detail=False)
    def project(self, request: Request) -> Response:
        """The project token, the host to send events to, and what the agent can turn on before the claim."""
        principal = self._principal(request)
        if "project:read" not in principal.scopes:
            return _scope_error("project:read")
        registration = principal.registration
        team = registration.team
        return Response(
            AgentRegistrationStatusSerializer(
                {
                    "registration_id": registration.registration_id,
                    "status": registration.status,
                    "expires_at": registration.expires_at,
                    "project": {
                        "id": team.id,
                        "name": team.name,
                        "api_token": team.api_token,
                        "api_host": get_api_host(),
                    },
                    "pre_claim_scopes": list(PRE_CLAIM_SCOPES),
                    "post_claim_scopes": list(POST_CLAIM_SCOPES),
                    "capabilities": capability_list(),
                }
            ).data
        )

    @validated_request(
        AgentProductsRequestSerializer,
        responses={
            200: OpenApiResponse(response=AgentProductsResponseSerializer),
            403: OpenApiResponse(response=AgentAuthErrorSerializer),
        },
    )
    @action(methods=["POST"], detail=False)
    def products(self, request: ValidatedRequest) -> Response:
        """Record the products the agent picked and turn on the ones that need a project setting."""
        principal = self._principal(request)
        if "product_enablement:write" not in principal.scopes:
            return _scope_error("product_enablement:write")
        products = [ProductKey(product) for product in dict.fromkeys(request.validated_data["products"])]
        blocked = [product for product in products if requires_claim(product)]
        if blocked:
            return Response(
                {
                    "error": "capability_requires_claim",
                    "error_description": (
                        f"A person must claim this project before the agent can turn on {', '.join(blocked)}. "
                        "Nothing was changed."
                    ),
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        results = _turn_on_products(principal, products)
        return Response(AgentProductsResponseSerializer({"results": results}).data)

    @extend_schema(responses={200: AgentEventsResponseSerializer})
    @action(methods=["GET"], detail=False)
    def events(self, request: Request) -> Response:
        """Count the events PostHog received for the project since the agent registered it."""
        principal = self._principal(request)
        if "project:read" not in principal.scopes:
            return _scope_error("project:read")
        registration = principal.registration
        since: datetime = registration.created_at
        response = execute_hogql_query(
            # Counted by when PostHog received each event, because a client clock can run behind. The timestamp
            # bound only keeps the query on recent partitions.
            query="select count() from events where created_at >= {since} and timestamp >= {earliest_timestamp}",
            placeholders={
                "since": ast.Constant(value=since),
                "earliest_timestamp": ast.Constant(value=since - timedelta(days=1)),
            },
            team=registration.team,
            query_type="agent_registration_event_count",
            # An agent polls this, like an API key client, so no person waits on the result.
            workload=Workload.OFFLINE,
        )
        count = response.results[0][0] if response.results else 0
        return Response(AgentEventsResponseSerializer({"since": since, "count": count}).data)


def _turn_on_products(principal: AgentRegistrationPrincipal, products: list[ProductKey]) -> list[dict[str, str]]:
    registration = principal.registration
    results: list[dict[str, str]] = []
    with transaction.atomic():
        # nosemgrep: hot-parent-row-select-for-update -- the recipes write the team row itself
        team = Team.objects.select_for_update(no_key=True).get(pk=registration.team_id)
        before = team.__dict__.copy()
        touched: set[str] = set()
        for product in products:
            recipe = ENABLEMENT_RECIPES.get(product)
            outcome = RECIPES[recipe](team, touched) if recipe else ProductResult.INTENT_RECORDED
            results.append({"product": product, "status": outcome})
        if touched:
            team.save(update_fields=sorted(touched))
            log_activity(
                organization_id=team.organization_id,
                team_id=team.pk,
                user=None,
                was_impersonated=False,
                scope="Team",
                item_id=team.pk,
                activity="updated",
                detail=Detail(
                    name=str(team.name),
                    changes=dict_changes_between("Team", before, team.__dict__, use_field_exclusions=True),
                ),
            )
    for product in products:
        # `register` reports the intent only for a real user, so the principal is never used as one.
        ProductIntent.register(
            team=registration.team,
            product_type=product,
            context=None,
            user=cast(User, principal),
            metadata={"source": "agent registration"},
        )
    return results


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


class AgentClaimThrottle(IPThrottle):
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
            ).data
        )


class AgentRegistrationIPThrottle(IPThrottle):
    scope = "agent_registration"
    rate = "5/hour"


class AgentRegistrationGlobalThrottle(SimpleRateThrottle):
    scope = "agent_registration_global"

    def get_rate(self) -> str:
        return f"{settings.AGENT_REGISTRATION_GLOBAL_HOURLY_LIMIT}/hour"

    def get_cache_key(self, request: Request, view: APIView) -> str:
        return self.cache_format % {"scope": self.scope, "ident": "all"}


def _no_store(body: dict[str, Any], http_status: int = status.HTTP_200_OK) -> JsonResponse:
    # RFC 6749 section 5.1: a response that carries a token must not be cached.
    return JsonResponse(body, status=http_status, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


def handle_anonymous_registration(request: HttpRequest, view: View) -> JsonResponse:
    """The identity endpoint for `{"type": "anonymous"}`. PostHog advertises its token endpoint as the identity
    endpoint, so the token view hands this request over."""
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
    try:
        registered = register_anonymous()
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
            "project": {
                "id": team.id,
                "api_token": team.api_token,
                "api_host": get_api_host(),
                "expires_at": registration.expires_at.isoformat(),
            },
            "capabilities": capability_list(),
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
            claimed = approve_claim(attempt_token, request.POST.get("user_code", ""), cast(User, request.user))
        except AgentAuthError as e:
            return self._render_claim_form(request, attempt_token, e.description, e.http_status)
        return render(
            request,
            self.template_name,
            {
                "claimed": True,
                "organization_name": claimed.organization.name,
                "project_url": f"/project/{claimed.team_id}",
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
                    "organization_name": registration.organization.name,
                    "expires_at": registration.expires_at,
                    "post_claim_scopes": POST_CLAIM_SCOPES,
                }
            )
        return render(request, self.template_name, context, status=http_status)
