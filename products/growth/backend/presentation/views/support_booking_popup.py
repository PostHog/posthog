from typing import cast

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.helpers.impersonation import is_impersonated
from posthog.models.user import User

from products.growth.backend.facade.support_booking_popup import (
    claim_support_booking_popup,
    support_booking_retry_after,
)


class SupportBookingPopupClaimSerializer(serializers.Serializer):
    claimed = serializers.BooleanField(help_text="Whether this request claimed the organization's one popup display.")
    retry_after = serializers.IntegerField(help_text="Seconds to wait for another reservation to expire, or zero.")


class SupportBookingPopupRequestSerializer(serializers.Serializer):
    reservation_id = serializers.UUIDField(help_text="Unique identifier for this browser tab's reservation.")
    shown = serializers.BooleanField(default=False, help_text="Confirm that the popup has been displayed.")


class SupportBookingPopupViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "INTERNAL"
    serializer_class = SupportBookingPopupClaimSerializer

    @extend_schema(
        description="Claim the one-time booking popup display for an eligible organization.",
        request=SupportBookingPopupRequestSerializer,
        responses=SupportBookingPopupClaimSerializer,
    )
    @action(detail=False, methods=["POST"])
    def claim(self, request: Request, **kwargs) -> Response:
        payload = SupportBookingPopupRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        claimed = not is_impersonated(request) and claim_support_booking_popup(
            cast(User, request.user),
            self.organization,
            payload.validated_data["reservation_id"],
            payload.validated_data["shown"],
        )
        retry_after = 0
        if not claimed and not payload.validated_data["shown"] and not is_impersonated(request):
            retry_after = support_booking_retry_after(self.organization)
        return Response(self.get_serializer(instance={"claimed": claimed, "retry_after": retry_after}).data)
