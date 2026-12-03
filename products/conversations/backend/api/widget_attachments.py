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
from posthog.rate_limit import WidgetUploadIPThrottle
from posthog.utils import get_ip_address

from products.conversations.backend.api.serializers import WidgetAttachmentSerializer, WidgetAttachmentUploadSerializer
from products.conversations.backend.api.widget import _widget_sender, _widget_team
from products.conversations.backend.services.widget_attachments import (
    sniff_widget_attachment_content_type,
    stage_widget_attachment,
    strip_image_metadata,
    take_widget_upload_budget,
    widget_uploader,
)


def _unsupported_file_response() -> Response:
    return Response(
        {"error": "This file type is not supported. Upload a PNG, JPEG, GIF, WebP, AVIF or BMP image, or a PDF."},
        status=status.HTTP_400_BAD_REQUEST,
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
        team = _widget_team(request)
        if isinstance(team, Response):
            return team
        serializer = WidgetAttachmentUploadSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": "Invalid request data", "details": serializer.errors}, status=status.HTTP_400_BAD_REQUEST
            )

        sender = _widget_sender(serializer.validated_data, team)
        if isinstance(sender, Response):
            return sender
        uploader = widget_uploader(
            widget_session_id=sender.widget_session_id, verified_distinct_id=sender.verified_distinct_id
        )

        if not settings.OBJECT_STORAGE_ENABLED:
            return Response(
                {"error": "File uploads are not available on this instance."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        file = serializer.validated_data["file"]
        content = file.read()
        content_type = sniff_widget_attachment_content_type(content)
        if content_type is None:
            return _unsupported_file_response()

        # Taken after the type check, so a file that the endpoint refuses costs the uploader nothing
        # and cannot use up a budget that other customers share.
        if not take_widget_upload_budget(team, uploader, get_ip_address(request)):
            return Response({"error": "Too many uploads. Try again later."}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        stored_content = strip_image_metadata(content, content_type)
        if stored_content is None:
            return _unsupported_file_response()

        staged = stage_widget_attachment(team, uploader, file.name, content_type, stored_content)
        if staged is None:
            return Response(
                {"error": "Could not store the file. Try again."}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        return Response(WidgetAttachmentSerializer(instance=staged).data, status=status.HTTP_201_CREATED)
