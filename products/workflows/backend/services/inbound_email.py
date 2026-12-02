"""Mail sent to an email inbox, delivered by an SES receipt rule whose SNS action carries the raw MIME.

The SNS signature and the topic allowlist (`WORKFLOWS_INBOUND_EMAIL_SNS_TOPIC_ARNS`) are checked by the
ingress transport. Anyone can send to an inbox address, so everything parsed here is untrusted.
"""

import json
import base64
import binascii
from datetime import timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any, cast
from uuid import UUID

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import structlog
import posthoganalytics
from bs4 import BeautifulSoup

from posthog.api.capture import capture_internal
from posthog.ingress.contracts import WebhookDelivery
from posthog.models.team import Team
from posthog.uuidt import uuid7

from products.workflows.backend.models import EmailInbox, ReceivedEmail
from products.workflows.backend.services.ses_tenant_events import confirm_sns_subscription

logger = structlog.get_logger(__name__)

INBOUND_EMAIL_FLAG = "workflows-inbound-email"
EMAIL_RECEIVED_EVENT = "$email_received"
_VERDICTS = ("spf", "dkim", "dmarc", "spam", "virus")


def inbound_email_enabled(team: Team, distinct_id: str) -> bool | None:
    """None when the flag could not be evaluated."""
    # The same groups the MCP server evaluates its tool flags with, so the tools, the API and intake agree.
    organization_id = str(team.organization_id)
    return posthoganalytics.feature_enabled(
        INBOUND_EMAIL_FLAG,
        distinct_id,
        groups={"organization": organization_id, "project": str(team.uuid)},
        group_properties={"organization": {"id": organization_id}, "project": {"id": str(team.id)}},
        send_feature_flag_events=False,
    )


def handle_inbound_email_delivery(delivery: WebhookDelivery) -> None:
    """One SNS delivery: the subscription handshake, or a mail SES received."""
    if delivery.event_type == "SubscriptionConfirmation":
        confirm_sns_subscription(delivery.payload)
        return
    # Deferred: the task module imports this one.
    from products.workflows.backend.tasks.inbound_email import receive_inbound_email_task  # noqa: PLC0415

    # Ack fast. A redelivery of the same mail is deduplicated on the SES message ID when it is stored.
    receive_inbound_email_task.delay(str(delivery.payload.get("Message", "")))


def receive_inbound_email(sns_message: str) -> None:
    """Store the mail for each inbox it was addressed to, and fire `$email_received` for each new one.

    Every unusable notification is dropped rather than raised, because a retry carries the same payload.
    """
    try:
        notification = json.loads(sns_message)
    except json.JSONDecodeError:
        return
    if not isinstance(notification, dict) or notification.get("notificationType") != "Received":
        return
    receipt = notification.get("receipt") or {}
    mail = notification.get("mail") or {}
    raw = _raw_mime(notification.get("content"), (receipt.get("action") or {}).get("encoding"))
    ses_message_id = mail.get("messageId")
    if raw is None or not isinstance(ses_message_id, str):
        logger.warning("inbound_email_unusable_notification")
        return

    inboxes = _addressed_inboxes(receipt.get("recipients"))
    if not inboxes:
        logger.info("inbound_email_no_inbox", ses_message_id=ses_message_id)
        return
    verdicts = {name: str((receipt.get(f"{name}Verdict") or {}).get("status", "")) for name in _VERDICTS}
    # A scan that did not run is not a pass, or a sender could get mail in by breaking the scanner.
    if {verdicts["spam"], verdicts["virus"]} & {"FAIL", "PROCESSING_FAILED"}:
        logger.info("inbound_email_rejected_by_verdict", ses_message_id=ses_message_id, verdicts=verdicts)
        return

    message = cast(EmailMessage, message_from_bytes(raw, policy=policy.default))
    from_name, from_address = parseaddr(str(message.get("From", "")))
    received_at = parse_datetime(str(mail.get("timestamp", ""))) or timezone.now()
    for inbox in inboxes:
        team = Team.objects.get(id=inbox.team_id)
        if not _inbox_takes_mail(team, inbox, from_address, verdicts, ses_message_id):
            continue
        with transaction.atomic():
            # Two workers must not both take a project's last slot under the cap.
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"inbound-email-cap:{team.id}"])
            email = ReceivedEmail.objects.unscoped().filter(inbox=inbox, ses_message_id=ses_message_id).first()
            if email is None:
                if _over_daily_cap(team.id):
                    logger.info("inbound_email_skipped", team_id=team.id, ses_message_id=ses_message_id)
                    continue
                email = ReceivedEmail.objects.unscoped().create(
                    id=_next_email_id(inbox),
                    team_id=inbox.team_id,
                    inbox=inbox,
                    ses_message_id=ses_message_id,
                    from_address=_no_nul(from_address)[:320],
                    from_name=_no_nul(from_name)[:200],
                    subject=_no_nul(str(message.get("Subject", "")))[:998],
                    text_body=_no_nul(_text_body(message)),
                    verdicts=verdicts,
                    received_at=received_at,
                )
        # Also on a redelivery or a retry, so a failed capture is not lost. The event uuid dedupes it.
        _capture_email_received(team, inbox, email)


def _raw_mime(content: Any, encoding: Any) -> bytes | None:
    if not isinstance(content, str):
        return None
    if str(encoding).upper() == "BASE64":
        try:
            return base64.b64decode(content, validate=True)
        except binascii.Error:
            return None
    return content.encode()


def _addressed_inboxes(recipients: Any) -> list[EmailInbox]:
    domain = settings.WORKFLOWS_INBOUND_EMAIL_DOMAIN
    local_parts = {
        local.lower()
        for recipient in (recipients if isinstance(recipients, list) else [])
        if isinstance(recipient, str)
        for local, _, recipient_domain in [recipient.rpartition("@")]
        if recipient_domain.lower() == domain and local
    }
    return list(EmailInbox.objects.unscoped().filter(local_part__in=local_parts)) if local_parts else []


def _inbox_takes_mail(
    team: Team, inbox: EmailInbox, from_address: str, verdicts: dict[str, str], ses_message_id: str
) -> bool:
    # The flag is the kill switch: turning it off stops mail to inboxes that already exist.
    enabled = inbound_email_enabled(team, str(team.uuid))
    if enabled is None:
        # A flag outage must not drop mail, so the task retries it.
        raise RuntimeError("inbound_email_flag_unavailable")
    if not enabled:
        logger.info("inbound_email_flag_off", team_id=team.id, ses_message_id=ses_message_id)
        return False
    if inbox.allowed_senders and not _sender_allowed(inbox.allowed_senders, from_address, verdicts):
        logger.info("inbound_email_sender_not_allowed", team_id=team.id, ses_message_id=ses_message_id)
        return False
    return True


def _sender_allowed(allowed_senders: list[str], from_address: str, verdicts: dict[str, str]) -> bool:
    # Anyone can write any From. A DMARC pass ties it to the sender's organization domain, not the exact subdomain.
    local, _, domain = from_address.lower().rpartition("@")
    if verdicts["dmarc"] != "PASS" or not local or not domain:
        return False
    return f"{local}@{domain}" in allowed_senders or domain in allowed_senders


def _over_daily_cap(team_id: int) -> bool:
    since = timezone.now() - timedelta(days=1)
    received = ReceivedEmail.objects.unscoped().filter(team_id=team_id, created_at__gte=since).count()
    return received >= settings.WORKFLOWS_INBOUND_EMAIL_DAILY_CAP


def _next_email_id(inbox: EmailInbox) -> UUID:
    # Pollers page by ID, so under the cap lock a new ID must sort after the last one, also within one millisecond.
    email_id = uuid7()
    last_id = ReceivedEmail.objects.unscoped().filter(inbox=inbox).order_by("-id").values_list("id", flat=True).first()
    if last_id is not None and email_id <= last_id:
        email_id = uuid7(unix_ms_time=(last_id.int >> 80) + 1)
    return email_id


def _no_nul(text: str) -> str:
    # Postgres text columns reject NUL, and the rejected insert would fail every retry.
    return text.replace("\x00", "")


def _text_body(message: EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = str(part.get_content())
    except LookupError:
        # The sender declared a charset Python does not know.
        payload = part.get_payload(decode=True)
        content = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""
    if part.get_content_subtype() == "html":
        content = BeautifulSoup(content, "html.parser").get_text("\n")
    return content.strip()


def _capture_email_received(team: Team, inbox: EmailInbox, email: ReceivedEmail) -> None:
    properties = {
        "inbox_id": str(inbox.id),
        "inbox_address": inbox.address,
        "email_id": str(email.id),
        "from_address": email.from_address,
        "subject": email.subject,
        **{f"{name}_verdict": email.verdicts.get(name, "") for name in _VERDICTS},
    }
    result = capture_internal(
        token=team.api_token,
        event_name=EMAIL_RECEIVED_EVENT,
        event_source="workflows_inbound_email",
        # Never the sender: a forged From would attach the event to an existing person.
        distinct_id=str(inbox.id),
        timestamp=email.received_at,
        properties=properties,
        event_uuid=str(email.id),
        # The sender is unverified, so the event must not create or merge a person.
        process_person_profile=False,
    )
    if result.error is not None:
        logger.warning("inbound_email_capture_failed", team_id=team.id, status_code=result.status_code)
        raise RuntimeError("inbound_email_capture_failed")
