from typing import cast

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.helpers.impersonation import is_impersonated
from posthog.models.user import User

from products.growth.backend.facade.support_booking_popup import claim_support_booking_popup


class SupportBookingPopupClaimSerializer(serializers.Serializer):
    claimed = serializers.BooleanField(help_text="Whether this request claimed the organization's one popup display.")


class SupportBookingPopupViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "INTERNAL"
    serializer_class = SupportBookingPopupClaimSerializer

    @extend_schema(
        description="Claim the one-time booking popup display for an eligible organization.",
        request=None,
        responses=SupportBookingPopupClaimSerializer,
    )
    @action(detail=False, methods=["POST"])
    def claim(self, request: Request, **kwargs) -> Response:
        claimed = not is_impersonated(request) and claim_support_booking_popup(
            cast(User, request.user), self.organization
        )
        return Response(self.get_serializer(instance={"claimed": claimed}).data)
