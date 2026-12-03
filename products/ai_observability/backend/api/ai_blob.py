from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.http import HttpResponse

from drf_spectacular.utils import extend_schema
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.storage import object_storage

from products.access_control.backend.facade.api import (
    get_restricted_properties_with_group_type_index_for_team,
    property_key_overlaps_restriction,
    split_restricted_property_names,
)
from products.ai_observability.backend.ai_blobs import blob_key
from products.ai_observability.backend.facade.limits import get_ai_event_limits

if TYPE_CHECKING:
    from posthog.models import User

SCRIPTABLE_IMAGE_MIMES = {"image/svg+xml"}


def _is_inline_image(content_type: str | None) -> bool:
    if content_type is None:
        return False
    return content_type.startswith("image/") and content_type not in SCRIPTABLE_IMAGE_MIMES


class AIBlobViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    # llm_analytics (not INTERNAL) so resource-level access controls apply to blob reads.
    # Deliberately no scope_object_read_actions: the custom action then rejects API keys,
    # keeping this endpoint session-only for v1.
    scope_object = "llm_analytics"
    # A blob can belong to any AI event, so a grant on one llm_analytics object must not open them all.
    requires_resource_level_access = True

    def _content_is_restricted(self, request: Request) -> bool:
        # A blob is content-addressed and shared across events and properties, so the endpoint
        # cannot tell which property a hash came from. Any restricted AI content property denies the read.
        restrictions = get_restricted_properties_with_group_type_index_for_team(
            user=cast("User", request.user), team_id=self.team_id
        )
        restricted_names = split_restricted_property_names(restrictions).event
        return any(
            property_key_overlaps_restriction(name, restricted_names) for name in get_ai_event_limits().heavy_properties
        )

    @extend_schema(exclude=True)
    @action(detail=False, methods=["GET"], url_path=r"v1/sha256/(?P<hash>[0-9a-f]{64})")
    def serve(self, request: Request, hash: str, **kwargs) -> HttpResponse:
        if self._content_is_restricted(request):
            raise PermissionDenied("You do not have access to AI content properties.")
        result = object_storage.read_object(
            blob_key(self.team_id, hash), bucket=settings.AI_BLOB_S3_BUCKET, missing_ok=True
        )
        if result is None:
            return HttpResponse(status=404)
        body, content_type = result
        if _is_inline_image(content_type):
            response = HttpResponse(body, content_type=content_type)
        else:
            response = HttpResponse(body, content_type="application/octet-stream")
            # Bare attachment: a filename here would override the frontend's `download` attribute.
            response["Content-Disposition"] = "attachment"
        response["Cache-Control"] = "private, max-age=86400, immutable"
        response["ETag"] = f'"{hash}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response
