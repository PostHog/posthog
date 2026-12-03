"""Widget API endpoint for customer file uploads.

The endpoint is public: a widget token is its only credential. services/widget_attachments.py
holds the rules that keep an upload from becoming a public file by itself.
"""

from django.conf import settings

from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.auth import WidgetAuthentication
from posthog.models import Team
from posthog.rate_limit import WidgetUploadIPThrottle

from products.conversations.backend.api.serializers import WidgetAttachmentUploadSerializer, validate_origin
from products.conversations.backend.api.widget import (
    IdentityVerificationFailed,
    _request_identity_secrets,
    _verify_identity,
)
from products.conversations.backend.services.widget_attachments import (
    sniff_widget_attachment_content_type,
    stage_widget_attachment,
    take_widget_upload_budget,
    widget_uploader,
)


class WidgetAttachmentView(APIView):
    """
    POST /api/conversations/v1/widget/attachments
    Upload a file to send on a later widget message.

    The response holds an ID for the message's attachment_ids. It never holds the file's URL.
    """

    authentication_classes = [WidgetAuthentication]
    permission_classes = [AllowAny]
    throttle_classes = [WidgetUploadIPThrottle]
    parser_classes = [MultiPartParser]

    def post(self, request: Request) -> Response:
        team: Team | None = request.auth  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        if not team:
            return Response({"error": "Authentication required"}, status=status.HTTP_403_FORBIDDEN)

        if request.data.get("_hp"):
            return Response({"error": "Invalid request"}, status=status.HTTP_400_BAD_REQUEST)

        if not validate_origin(request, team):
            return Response({"error": "Origin not allowed"}, status=status.HTTP_403_FORBIDDEN)

        serializer = WidgetAttachmentUploadSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": "Invalid request data", "details": serializer.errors}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            identity_secrets = _request_identity_secrets(serializer.validated_data, team)
            verified_distinct_id = _verify_identity(serializer.validated_data, team, identity_secrets)
        except IdentityVerificationFailed as e:
            return Response({"error": e.public_error}, status=status.HTTP_403_FORBIDDEN)

        if verified_distinct_id is None and "widget_session_id" not in serializer.validated_data:
            return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        uploader = widget_uploader(
            widget_session_id=str(serializer.validated_data.get("widget_session_id", "")),
            verified_distinct_id=verified_distinct_id,
        )

        if not settings.OBJECT_STORAGE_ENABLED:
            return Response(
                {"error": "File uploads are not available on this instance."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if not take_widget_upload_budget(team, uploader):
            return Response({"error": "Too many uploads. Try again later."}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        file = serializer.validated_data["file"]
        content = file.read()
        content_type = sniff_widget_attachment_content_type(content)
        if content_type is None:
            return Response(
                {
                    "error": "This file type is not supported. Upload a PNG, JPEG, GIF, WebP, AVIF or BMP image, or a PDF."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        staged = stage_widget_attachment(team, uploader, file.name, content_type, content)
        if staged is None:
            return Response(
                {"error": "Could not store the file. Try again."}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        return Response(
            {"id": staged.id, "name": staged.name, "content_type": staged.content_type, "size": staged.size},
            status=status.HTTP_201_CREATED,
        )
