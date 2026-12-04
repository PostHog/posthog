"""
The AI gateway's reservation calls.

The AI gateway asks billing to set AI credit aside in a reservation, reports what it spends against the
reservation, and closes it. It posts each signed call to one of these routes with the `AI_GATEWAY_INTERNAL_TOKEN`
bearer, as it does for a reload. PostHog checks the token, the body's type, the organization and the reservation
ID. It posts the envelope unchanged to billing's route of the same name with its licensed client. PostHog holds no
signing key, so billing checks the signature. Billing signs its answer, and PostHog passes the answer's bytes back
unchanged, because the gateway checks billing's signature over the exact body string.
Mounted under /api/internal/, which the public ingress doesn't expose. The billing client lives in `ee/billing/`,
so the view imports it when a call arrives.
"""

import uuid
from typing import ClassVar, Literal

from django.http import HttpResponse
from django.http.response import HttpResponseBase

import requests
import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.api.ai_gateway_reload import AIGatewayEnvelopeSerializer, sent_the_gateway_token
from posthog.cloud_utils import get_cached_instance_license
from posthog.llm.gateway_internal_client import MalformedSignedMessage, read_signed_message
from posthog.models import Organization

logger = structlog.get_logger(__name__)

RETRY = {"detail": "Billing couldn't answer the call. Ask again with the same operation ID."}
# PostHog's own words for each answer of billing's that the gateway acts on. Billing's body stays in PostHog's log.
BILLING_REFUSALS = {
    status.HTTP_400_BAD_REQUEST: "Billing couldn't read the call. Sending it again fails the same way.",
    status.HTTP_401_UNAUTHORIZED: "Billing doesn't take the key ID or the signature. Sign with a key that billing takes.",
    status.HTTP_403_FORBIDDEN: "This organization doesn't buy AI credits",
    status.HTTP_404_NOT_FOUND: "Billing doesn't know the reservation for this organization",
    status.HTTP_409_CONFLICT: "Billing refused the call. Sending it again fails the same way.",
}


class AIGatewayReservationCallSerializer(AIGatewayEnvelopeSerializer):
    body = serializers.CharField(
        trim_whitespace=False,
        help_text=(
            "The message that you signed, as the exact JSON string that you signed. Set `type` to the route's type: "
            "`ai_reserve_requested`, `ai_consume_requested`, `ai_settle_requested` or `ai_continue_requested`. Set "
            "`organization_id` to the organization whose credit the call is about. Set a new `operation_id` for each "
            "call, and send the same ID to ask again. For consume, settle and continue, set `reservation_id` to the "
            "reservation that the path names."
        ),
    )


class _AIGatewayReservationCallView(APIView):
    """
    Pass the gateway's signed call to billing's route of the same name, and billing's signed answer back.

    Send the envelope as the JSON body. Answers:

    - 200 with billing's signed envelope, byte for byte, when billing answers the call.
    - 400 when PostHog can't read the envelope, the body's type isn't the route's, or the path's reservation ID
      differs from the body's. Also when billing answers 400. Sending it again fails the same way.
    - 401 when the bearer token isn't the gateway's, or billing doesn't take the key ID or the signature.
    - 403 when billing refuses a reserve because the organization doesn't buy AI credits.
    - 404 when PostHog doesn't know the organization, or billing doesn't know the reservation for it.
    - 409 when billing refuses the call. Sending it again fails the same way.
    - 503 when billing gives any other answer, or none. Ask again with the same operation ID.
    """

    # The view checks the gateway's token itself, so DRF authenticates nobody.
    authentication_classes = []
    permission_classes = []
    # The API's rate limits count a call with no user by its address. The gateway calls for every organization from
    # a few addresses, so those limits would refuse its calls.
    throttle_classes = []
    # A form body has no single string for each field, so PostHog couldn't send it on unchanged.
    parser_classes = [JSONParser]

    message_type: ClassVar[str]
    # The segment after the reservation ID on billing's route. A reserve names no reservation.
    step: ClassVar[Literal["consume", "settle", "continue"] | None] = None

    def _relay(self, request: Request, path_reservation_id: str | None) -> HttpResponseBase:
        if not sent_the_gateway_token(request):
            return Response({"detail": "Invalid service credential"}, status=status.HTTP_401_UNAUTHORIZED)
        AIGatewayReservationCallSerializer(data=request.data).is_valid(raise_exception=True)
        try:
            message = read_signed_message(request.data)
        except MalformedSignedMessage as error:
            return Response({"detail": f"Send a readable envelope: {error}"}, status=status.HTTP_400_BAD_REQUEST)
        if message.type != self.message_type:
            return Response(
                {"detail": f"Send a body whose type is {self.message_type}"}, status=status.HTTP_400_BAD_REQUEST
            )
        organization = Organization.objects.filter(id=message.organization_id).first()
        if organization is None:
            return Response({"detail": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)
        billing_path = "reservations"
        if self.step is not None:
            reservation_id = _reservation_id(path_reservation_id, message.body.get("reservation_id"))
            if reservation_id is None:
                return Response(
                    {"detail": "Send the body's reservation_id as the reservation that the path names"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            billing_path = f"reservations/{reservation_id}/{self.step}"

        from ee.billing.billing_manager import BillingManager, BillingServiceResponseError  # noqa: PLC0415

        context = {"organization_id": str(organization.id), "message_type": message.type}
        try:
            answer = BillingManager(get_cached_instance_license()).send_ai_reservation_call(
                organization, billing_path, message.envelope
            )
        except BillingServiceResponseError as error:
            detail = BILLING_REFUSALS.get(error.status_code)
            log = logger.warning if detail else logger.error
            log("ai_gateway_reservation_billing_refused", **context, status=error.status_code, body=error.body)
            if detail:
                return Response({"detail": detail}, status=error.status_code)
            return Response(RETRY, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except requests.RequestException:
            logger.exception("ai_gateway_reservation_billing_unreachable", **context)
            return Response(RETRY, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except Exception:
            # Whatever else the call raises stays in PostHog, and the gateway asks again with the same operation ID.
            logger.exception("ai_gateway_reservation_failed", **context)
            return Response(RETRY, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return HttpResponse(answer, content_type="application/json", status=status.HTTP_200_OK)


class AIGatewayReserveView(_AIGatewayReservationCallView):
    """POST /api/internal/ai_gateway/reservations: set aside AI credit for the gateway to spend."""

    message_type = "ai_reserve_requested"

    @extend_schema(request=AIGatewayReservationCallSerializer, responses={200: OpenApiTypes.OBJECT})
    def post(self, request: Request) -> HttpResponseBase:
        return self._relay(request, path_reservation_id=None)


class _AIGatewayReservationStepView(_AIGatewayReservationCallView):
    @extend_schema(request=AIGatewayReservationCallSerializer, responses={200: OpenApiTypes.OBJECT})
    def post(self, request: Request, reservation_id: str) -> HttpResponseBase:
        return self._relay(request, path_reservation_id=reservation_id)


class AIGatewayConsumeView(_AIGatewayReservationStepView):
    """POST /api/internal/ai_gateway/reservations/<reservation_id>/consume: report the spend so far."""

    message_type = "ai_consume_requested"
    step = "consume"


class AIGatewaySettleView(_AIGatewayReservationStepView):
    """POST /api/internal/ai_gateway/reservations/<reservation_id>/settle: close the reservation."""

    message_type = "ai_settle_requested"
    step = "settle"


class AIGatewayContinueView(_AIGatewayReservationStepView):
    """POST /api/internal/ai_gateway/reservations/<reservation_id>/continue: close it and open the next one."""

    message_type = "ai_continue_requested"
    step = "continue"


def _reservation_id(path_reservation_id: str | None, body_reservation_id: object) -> uuid.UUID | None:
    """The reservation that both the path and the body name, or None when they name different ones or none."""
    if path_reservation_id is None or not isinstance(body_reservation_id, str):
        return None
    try:
        from_path, from_body = uuid.UUID(path_reservation_id), uuid.UUID(body_reservation_id)
    except ValueError:
        return None
    return from_path if from_path == from_body else None
