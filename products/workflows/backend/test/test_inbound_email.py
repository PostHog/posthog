import json
import time
from typing import Any, cast

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.http.response import HttpResponse
from django.test import Client, override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.uuidt import uuid7

from products.workflows.backend.models import EmailInbox, ReceivedEmail
from products.workflows.backend.test.test_ses_tenant_events import _CERT_PEM, _signed

TOPIC = "arn:aws:sns:us-east-1:123456789012:inbound-email"
WEBHOOK_PATH = "/webhooks/workflows/inbound-email"
DOMAIN = "in.example.com"

_RAW_MIME = (
    "From: Ada Lovelace <ada@example.org>\r\n"
    "To: {to}\r\n"
    "Subject: Receipt for order 42\r\n"
    "Message-ID: <abc@example.org>\r\n"
    'Content-Type: multipart/alternative; boundary="b"\r\n'
    "\r\n"
    "--b\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n"
    "\r\n"
    "Total: $12.50\r\n"
    "--b\r\n"
    "Content-Type: text/html; charset=utf-8\r\n"
    "\r\n"
    "<p>Total: <b>$12.50</b></p>\r\n"
    "--b--\r\n"
)


def _received(
    to: str, *, spam: str = "PASS", dmarc: str = "GRAY", ses_message_id: str = "ses-1", content: str = _RAW_MIME
) -> dict[str, Any]:
    return {
        "notificationType": "Received",
        "mail": {"timestamp": "2026-12-02T10:00:00.000Z", "messageId": ses_message_id, "destination": [to]},
        "receipt": {
            "recipients": [to],
            "spamVerdict": {"status": spam},
            "virusVerdict": {"status": "PASS"},
            "spfVerdict": {"status": "PASS"},
            "dkimVerdict": {"status": "PASS"},
            "dmarcVerdict": {"status": dmarc},
            "action": {"type": "SNS", "topicArn": TOPIC, "encoding": "UTF8"},
        },
        "content": content.format(to=to),
    }


def _notification(received: dict[str, Any], *, sns_message_id: str = "sns-1") -> dict[str, Any]:
    return _signed(
        {
            "Type": "Notification",
            "MessageId": sns_message_id,
            "TopicArn": TOPIC,
            "Message": json.dumps(received),
            "Timestamp": "2026-12-02T10:00:01.000Z",
        }
    )


@override_settings(WORKFLOWS_INBOUND_EMAIL_SNS_TOPIC_ARNS=[TOPIC], WORKFLOWS_INBOUND_EMAIL_DOMAIN=DOMAIN)
class TestInboundEmailEndpoint(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.client = Client()
        cache.clear()
        self.inbox = EmailInbox.objects.unscoped().create(team=self.team, local_part="receipts")
        cert = patch("posthog.ingress.verify.sns_signature._fetch_signing_cert", return_value=_CERT_PEM)
        cert.start()
        self.addCleanup(cert.stop)
        capture = patch("products.workflows.backend.services.inbound_email.capture_internal")
        self.capture: MagicMock = capture.start()
        self.capture.return_value.error = None
        self.addCleanup(capture.stop)
        flag = patch("products.workflows.backend.services.inbound_email.inbound_email_enabled", return_value=True)
        self.flag: MagicMock = flag.start()
        self.addCleanup(flag.stop)

    def _post(self, payload: dict[str, Any]) -> HttpResponse:
        return cast(HttpResponse, self.client.post(WEBHOOK_PATH, data=json.dumps(payload), content_type="text/plain"))

    def test_stores_the_mail_and_captures_a_personless_event(self) -> None:
        response = self._post(_notification(_received(f"receipts@{DOMAIN}")))

        assert response.status_code == 202
        email = ReceivedEmail.objects.unscoped().get(inbox=self.inbox)
        assert (email.from_address, email.from_name, email.subject, email.text_body) == (
            "ada@example.org",
            "Ada Lovelace",
            "Receipt for order 42",
            "Total: $12.50",
        )
        assert email.verdicts == {"spf": "PASS", "dkim": "PASS", "dmarc": "GRAY", "spam": "PASS", "virus": "PASS"}
        sent = self.capture.call_args.kwargs
        assert sent["event_name"] == "$email_received"
        assert sent["process_person_profile"] is False
        assert sent["distinct_id"] == str(self.inbox.id)
        assert sent["event_uuid"] == str(email.id)
        assert sent["properties"]["inbox_address"] == f"receipts@{DOMAIN}"

    def test_stores_a_redelivered_mail_once_and_recaptures_it_with_the_same_uuid(self) -> None:
        received = _received(f"receipts@{DOMAIN}")

        self._post(_notification(received, sns_message_id="sns-1"))
        self._post(_notification(received, sns_message_id="sns-2"))

        email = ReceivedEmail.objects.unscoped().get(inbox=self.inbox)
        assert [call.kwargs["event_uuid"] for call in self.capture.call_args_list] == [str(email.id)] * 2

    def test_raises_for_a_retry_while_the_flag_is_unavailable(self) -> None:
        from products.workflows.backend.services.inbound_email import receive_inbound_email  # noqa: PLC0415

        self.flag.return_value = None

        with self.assertRaises(RuntimeError):
            receive_inbound_email(json.dumps(_received(f"receipts@{DOMAIN}")))

        assert not ReceivedEmail.objects.unscoped().exists()

    def test_gives_new_mail_an_id_after_the_last_one_stored(self) -> None:
        later = ReceivedEmail.objects.unscoped().create(
            id=uuid7(unix_ms_time=int(time.time() * 1000) + 60_000),
            team=self.team,
            inbox=self.inbox,
            ses_message_id="ses-earlier",
            received_at=timezone.now(),
        )

        self._post(_notification(_received(f"receipts@{DOMAIN}")))

        assert ReceivedEmail.objects.unscoped().exclude(id=later.id).get().id > later.id

    @parameterized.expand(
        [
            ("unknown_charset", "charset=x-unknown-zz\r\n\r\nTotal: $9"),
            ("nul_byte", "charset=utf-8\r\nContent-Transfer-Encoding: base64\r\n\r\nVG90YWw6ACAkOQ=="),
        ]
    )
    def test_stores_a_body_it_must_clean_up(self, _name: str, part: str) -> None:
        raw = "From: ada@example.org\r\nTo: {to}\r\nContent-Type: text/plain; " + part + "\r\n"

        self._post(_notification(_received(f"receipts@{DOMAIN}", content=raw)))

        assert ReceivedEmail.objects.unscoped().get(inbox=self.inbox).text_body == "Total: $9"

    @parameterized.expand(
        [
            ("unknown_inbox", f"nobody@{DOMAIN}", "PASS"),
            ("other_domain", "receipts@other.example.com", "PASS"),
            ("spam", f"receipts@{DOMAIN}", "FAIL"),
            ("unscanned", f"receipts@{DOMAIN}", "PROCESSING_FAILED"),
            ("flag_off", f"receipts@{DOMAIN}", "PASS", False),
        ]
    )
    def test_drops_mail_it_must_not_store(self, _name: str, to: str, spam: str, flag_on: bool = True) -> None:
        self.flag.return_value = flag_on

        response = self._post(_notification(_received(to, spam=spam)))

        assert response.status_code == 202
        assert not ReceivedEmail.objects.unscoped().exists()
        assert not self.capture.called

    @parameterized.expand(
        [
            ("listed_address", ["ada@example.org"], "PASS", "ada@example.org", True),
            ("listed_domain", ["example.org"], "PASS", "ada@example.org", True),
            ("unlisted_sender", ["ops@example.com"], "PASS", "ada@example.org", False),
            ("forged_from", ["example.org"], "FAIL", "ada@example.org", False),
            ("from_without_address", ["example.org"], "PASS", "example.org", False),
        ]
    )
    def test_takes_mail_only_from_allowed_senders(
        self, _name: str, allowed: list[str], dmarc: str, sender: str, stored: bool
    ) -> None:
        self.inbox.allowed_senders = allowed
        self.inbox.save()
        content = _RAW_MIME.replace("<ada@example.org>", f"<{sender}>")

        self._post(_notification(_received(f"receipts@{DOMAIN}", dmarc=dmarc, content=content)))

        assert ReceivedEmail.objects.unscoped().exists() is stored

    def test_rejects_an_unsigned_delivery(self) -> None:
        tampered = {**_notification(_received(f"receipts@{DOMAIN}")), "Message": "{}"}

        assert self._post(tampered).status_code == 403
        assert not ReceivedEmail.objects.unscoped().exists()
