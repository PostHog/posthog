import json
import uuid
from datetime import timedelta
from io import BytesIO

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from PIL import ExifTags, Image
from rest_framework import status
from rest_framework.test import APIClient

from posthog.models.comment import Comment
from posthog.models.uploaded_media import UploadedMedia
from posthog.redis import get_client
from posthog.token_bucket import Budget

from products.conversations.backend.models import SigningSecret, Ticket
from products.conversations.backend.services.attachments import CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE
from products.conversations.backend.services.identity import compute_identity_hash
from products.conversations.backend.services.widget_attachments import (
    WIDGET_ATTACHMENT_ABANDONED_AFTER,
    WIDGET_ATTACHMENTS_CONTEXT_KEY,
    WidgetAttachmentUnavailable,
    activate_staged_attachments,
    resolve_staged_attachments,
    sniff_widget_attachment_content_type,
    sweep_abandoned_widget_uploads,
    widget_message_body,
    widget_uploader,
)

UPLOAD_URL = "/api/conversations/v1/widget/attachments"
MESSAGE_URL = "/api/conversations/v1/widget/message"


def _png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (1, 1), color="red").save(buf, format="PNG")
    return buf.getvalue()


@override_settings(OBJECT_STORAGE_ENABLED=True)
@patch("products.conversations.backend.services.attachments.save_content_to_object_storage")
class TestWidgetAttachmentsAPI(BaseTest):
    def setUp(self):
        super().setUp()
        self.widget_token = "test_widget_token_attachments"
        self.secret = "test_secret_key_for_hmac"
        self.team.conversations_enabled = True
        self.team.conversations_settings = {"widget_public_token": self.widget_token}
        self.team.save()
        SigningSecret.objects.for_team(self.team.id).create(team=self.team, secret=self.secret)

        self.session = {"widget_session_id": str(uuid.uuid4()), "distinct_id": "anonymous-1"}
        self.identity = {
            "identity_distinct_id": "user_123",
            "identity_hash": compute_identity_hash("user_123", self.secret),
        }

        cache.clear()
        redis_client = get_client()
        for key in redis_client.scan_iter("conversations_widget_upload:*"):
            redis_client.delete(key)
        self.client = APIClient()
        self.headers = {"x-conversations-token": self.widget_token}

    def _upload(self, auth: dict[str, str], file: SimpleUploadedFile | None = None):
        file = file or SimpleUploadedFile("shot.png", _png_bytes(), "image/png")
        return self.client.post(UPLOAD_URL, {"file": file, **auth}, format="multipart", headers=self.headers)

    def _send(self, auth: dict[str, str], attachment_ids: list[str], message: str = "See the files"):
        return self.client.post(
            MESSAGE_URL,
            {"message": message, "attachment_ids": attachment_ids, **auth},
            format="json",
            headers=self.headers,
        )

    @parameterized.expand(
        [
            ("session_upload_session_viewer", False, False),
            ("verified_upload_verified_viewer", True, True),
            ("session_upload_on_a_verified_viewers_ticket", False, True),
        ]
    )
    def test_attachment_url_reaches_only_a_verified_viewer_of_a_verified_upload(
        self, _mock_save, _name, upload_verified, viewer_verified
    ):
        auth = (
            self.identity if upload_verified else {**self.session, "distinct_id": self.identity["identity_distinct_id"]}
        )
        ticket_ref: dict[str, str] = {}
        if viewer_verified and not upload_verified:
            # An anonymous session reaches a verified ticket only with the ticket's widget_session_id.
            auth["widget_session_id"] = str(uuid.UUID(self.identity["identity_hash"][:32]))
            opened = self._send(self.identity, [], "Hello")
            assert opened.status_code == status.HTTP_200_OK, opened.json()
            ticket_ref = {"ticket_id": opened.json()["ticket_id"]}
        viewer = self.identity if viewer_verified else auth

        image = self._upload(auth)
        pdf = self._upload(auth, SimpleUploadedFile("report.pdf", b"%PDF-1.7 body", "application/pdf"))
        assert image.status_code == status.HTTP_201_CREATED, image.json()
        assert pdf.status_code == status.HTTP_201_CREATED, pdf.json()
        media_ids = {str(media.id) for media in UploadedMedia.objects.filter(team=self.team)}
        assert len(media_ids) == 2
        assert not UploadedMedia.objects.filter(team=self.team, pending=False).exists()
        assert not media_ids & {image.json()["id"], pdf.json()["id"]}

        sent = self._send({**auth, **ticket_ref}, [image.json()["id"], pdf.json()["id"]])
        assert sent.status_code == status.HTTP_200_OK, sent.json()
        assert not UploadedMedia.objects.filter(team=self.team, pending=True).exists()
        ticket_id = sent.json()["ticket_id"]
        agent_view = json.dumps(Comment.objects.get(id=sent.json()["message_id"]).rich_content)
        assert all(media_id in agent_view for media_id in media_ids)

        query = {key: value for key, value in viewer.items() if key != "distinct_id"}
        messages = self.client.get(f"/api/conversations/v1/widget/messages/{ticket_id}", query, headers=self.headers)
        tickets = self.client.get("/api/conversations/v1/widget/tickets", query, headers=self.headers)
        assert messages.status_code == status.HTTP_200_OK, messages.json()
        assert tickets.status_code == status.HTTP_200_OK, tickets.json()

        attachments = messages.json()["messages"][-1]["attachments"]
        assert [attachment["name"] for attachment in attachments] == ["shot.png", "report.pdf"]
        assert [attachment["content_type"] for attachment in attachments] == ["image/png", "application/pdf"]
        widget_view = json.dumps([sent.json(), messages.json(), tickets.json()])
        if upload_verified and viewer_verified:
            assert {attachment["url"].rsplit("/", 1)[-1] for attachment in attachments} == media_ids
        else:
            assert not any(media_id in widget_view for media_id in media_ids)
            assert "uploaded_media" not in widget_view

    @parameterized.expand(
        [
            ("another_session", "other", False),
            ("unknown_id", "unknown", False),
            ("already_on_a_message", "reused", True),
        ]
    )
    def test_message_rejects_an_attachment_it_does_not_own(self, _mock_save, _name, case, uploader_has_ticket):
        attachment_id = self._upload(self.session).json()["id"]
        sender = self.session
        if case == "other":
            sender = {"widget_session_id": str(uuid.uuid4()), "distinct_id": "anonymous-2"}
        elif case == "unknown":
            attachment_id = str(uuid.uuid4())
        elif case == "reused":
            assert self._send(self.session, [attachment_id]).status_code == status.HTTP_200_OK

        response = self._send(sender, [attachment_id])

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert Ticket.objects.filter(team=self.team).count() == (1 if uploader_has_ticket else 0)
        assert Comment.objects.filter(team=self.team).count() == (1 if uploader_has_ticket else 0)

    def test_two_messages_that_resolve_the_same_upload_cannot_both_take_it(self, _mock_save):
        attachment_id = self._upload(self.session).json()["id"]
        uploader = widget_uploader(widget_session_id=self.session["widget_session_id"], verified_distinct_id=None)
        first = resolve_staged_attachments(self.team, uploader, [attachment_id])
        second = resolve_staged_attachments(self.team, uploader, [attachment_id])

        activate_staged_attachments(self.team, first)

        with self.assertRaises(WidgetAttachmentUnavailable):
            activate_staged_attachments(self.team, second)

    def test_cached_verified_response_is_not_served_to_the_session_viewer(self, _mock_save):
        attachment_id = self._upload(self.identity).json()["id"]
        ticket_id = self._send(self.identity, [attachment_id]).json()["ticket_id"]
        media_id = str(UploadedMedia.objects.get(team=self.team).id)
        url = f"/api/conversations/v1/widget/messages/{ticket_id}"
        ticket_session_id = Ticket.objects.get(id=ticket_id).widget_session_id

        verified = self.client.get(url, {"limit": "50", **self.identity}, headers=self.headers)
        unverified = self.client.get(url, {"limit": "50", "widget_session_id": ticket_session_id}, headers=self.headers)

        assert media_id in json.dumps(verified.json())
        assert unverified.status_code == status.HTTP_200_OK, unverified.json()
        assert media_id not in json.dumps(unverified.json())

    def test_upload_rejects_a_file_that_is_not_an_image_or_pdf(self, _mock_save):
        response = self._upload(
            self.session, SimpleUploadedFile("shot.png", b"<html><script>alert(1)</script></html>", "image/png")
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not UploadedMedia.objects.filter(team=self.team).exists()

    def test_unverified_uploads_cannot_use_up_a_verified_uploader_budget(self, _mock_save):
        with patch(
            "products.conversations.backend.services.widget_attachments.UNVERIFIED_TEAM_UPLOAD_BUDGET",
            Budget(burst=1, per_hour=1),
        ):
            assert self._upload(self.session).status_code == status.HTTP_201_CREATED
            other_session = {"widget_session_id": str(uuid.uuid4()), "distinct_id": "anonymous-2"}
            assert self._upload(other_session).status_code == status.HTTP_429_TOO_MANY_REQUESTS
            assert self._upload(self.identity).status_code == status.HTTP_201_CREATED

    def test_one_address_cannot_use_up_the_team_budget_for_unverified_uploads(self, _mock_save):
        with patch(
            "products.conversations.backend.services.widget_attachments.UNVERIFIED_IP_UPLOAD_BUDGET",
            Budget(burst=1, per_hour=1),
        ):
            refused = self._upload(self.session, SimpleUploadedFile("junk.png", b"junk", "image/png"))
            assert refused.status_code == status.HTTP_400_BAD_REQUEST
            assert self._upload(self.session).status_code == status.HTTP_201_CREATED
            assert self._upload(self.session).status_code == status.HTTP_429_TOO_MANY_REQUESTS
            claimed_address = self.client.post(
                UPLOAD_URL,
                {"file": SimpleUploadedFile("shot.png", _png_bytes(), "image/png"), **self.session},
                format="multipart",
                headers={**self.headers, "x-forwarded-for": "203.0.113.9"},
            )
            assert claimed_address.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            other_address = self.client.post(
                UPLOAD_URL,
                {"file": SimpleUploadedFile("shot.png", _png_bytes(), "image/png"), **self.session},
                format="multipart",
                headers=self.headers,
                REMOTE_ADDR="203.0.113.9",
            )
            assert other_address.status_code == status.HTTP_201_CREATED

    def test_oversized_upload_is_refused(self, _mock_save):
        with patch("products.conversations.backend.api.serializers.WIDGET_ATTACHMENT_MAX_BYTES", 16):
            response = self._upload(self.session)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert not UploadedMedia.objects.filter(team=self.team).exists()

    def test_stored_photo_has_no_location_metadata(self, mock_save):
        exif = Image.Exif()
        exif[ExifTags.Base.Orientation] = 6
        exif.get_ifd(ExifTags.IFD.GPSInfo)[ExifTags.GPS.GPSLatitudeRef] = "N"
        photo = BytesIO()
        Image.new("RGB", (4, 2), color="red").save(photo, format="JPEG", exif=exif.tobytes())

        response = self._upload(self.session, SimpleUploadedFile("photo.jpg", photo.getvalue(), "image/jpeg"))

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        with Image.open(BytesIO(mock_save.call_args.args[1])) as stored:
            stored_exif = stored.getexif()
            assert stored.size == (4, 2)
            assert stored_exif.get_ifd(ExifTags.IFD.GPSInfo) == {}
            assert stored_exif.get(ExifTags.Base.Orientation) == 6

    def test_message_that_loses_its_upload_leaves_nothing_behind_and_can_be_retried(self, _mock_save):
        attachment_id = self._upload(self.session).json()["id"]
        # Another message takes the upload after this one resolved it.
        UploadedMedia.objects.filter(team=self.team).update(pending=False)

        lost = self._send(self.session, [attachment_id])

        assert lost.status_code == status.HTTP_400_BAD_REQUEST, lost.json()
        assert not Ticket.objects.filter(team=self.team).exists()
        assert not Comment.objects.filter(team=self.team).exists()

        UploadedMedia.objects.filter(team=self.team).update(pending=True)
        assert self._send(self.session, [attachment_id]).status_code == status.HTTP_200_OK

    @patch("posthog.tasks.uploaded_media.object_storage.delete")
    def test_sweep_deletes_only_widget_uploads_that_no_message_can_take_anymore(self, _mock_delete, _mock_save):
        def media(*, pending: bool, purpose: str, age: timedelta) -> UploadedMedia:
            row = UploadedMedia.objects.create(
                team=self.team, file_name="shot.png", content_type="image/png", purpose=purpose, pending=pending
            )
            UploadedMedia.objects.filter(pk=row.pk).update(created_at=timezone.now() - age)
            return row

        old = WIDGET_ATTACHMENT_ABANDONED_AFTER + timedelta(minutes=5)
        abandoned = media(pending=True, purpose=CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE, age=old)
        kept = [
            media(pending=True, purpose=CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE, age=timedelta(minutes=30)),
            media(pending=False, purpose=CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE, age=old),
            media(pending=True, purpose="email", age=old),
        ]

        sweep_abandoned_widget_uploads()

        assert not UploadedMedia.objects.filter(pk=abandoned.pk).exists()
        assert UploadedMedia.objects.filter(pk__in=[row.pk for row in kept]).count() == len(kept)

    def test_message_can_hold_attachments_without_text(self, _mock_save):
        attachment_id = self._upload(self.session).json()["id"]

        response = self._send(self.session, [attachment_id], message="")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert Comment.objects.get(id=response.json()["message_id"]).content == "shot.png"


class TestWidgetAttachmentRules(SimpleTestCase):
    @parameterized.expand(
        [
            ("png", _png_bytes(), "image/png"),
            ("pdf", b"%PDF-1.7 body", "application/pdf"),
            ("html", b"<html></html>", None),
            ("svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>', None),
            ("executable", b"MZ\x90\x00", None),
            ("pdf_marker_not_at_start", b"<html>%PDF-1.7", None),
            ("empty", b"", None),
        ]
    )
    def test_content_type_comes_from_the_bytes(self, _name, content, expected):
        assert sniff_widget_attachment_content_type(content) == expected

    def test_a_message_without_widget_attachments_is_shown_as_stored(self):
        rich_content = {"type": "doc", "content": [{"type": "image", "attrs": {"src": "https://example.com/a.png"}}]}

        body = widget_message_body("Reply", rich_content, {"author_type": "support"}, show_attachment_urls=False)

        assert (body.content, body.rich_content, body.attachments) == ("Reply", rich_content, [])

    def test_unverified_view_keeps_the_text_and_drops_the_urls(self):
        url = "https://example.com/uploaded_media/0190aaaa-0000-0000-0000-000000000000"
        files = [{"name": "shot.png", "content_type": "image/png", "url": url}]
        rich_content = {"type": "doc", "content": [{"type": "image", "attrs": {"src": url, "alt": "shot.png"}}]}

        body = widget_message_body(
            "Broken\n\nshot.png", rich_content, {WIDGET_ATTACHMENTS_CONTEXT_KEY: files}, show_attachment_urls=False
        )

        assert body.content == "Broken\n\nshot.png"
        assert body.attachments == [{"name": "shot.png", "content_type": "image/png"}]
        assert url not in json.dumps(body.rich_content)
        assert "Broken" in json.dumps(body.rich_content)
