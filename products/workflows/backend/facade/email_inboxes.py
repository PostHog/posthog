"""Email inboxes: addresses a project, or an agent working for it, receives mail at."""

import re
from datetime import datetime
from uuid import UUID

from posthog.models.team import Team

from products.workflows.backend.facade.contracts import EmailInboxNotFound, EmailInboxRecord, ReceivedEmailRecord
from products.workflows.backend.models import EmailInbox, ReceivedEmail
from products.workflows.backend.services import email_inboxes as inbox_writes
from products.workflows.backend.services.inbound_email import inbound_email_enabled

from ee.hogai.utils.untrusted import as_untrusted_data, neutralize_markup

# Any scheme or protocol-relative URL, a www. host, and Markdown reference definitions such as `[x]: //evil/pixel`.
# The scheme is bounded so a long run of letters with no URL stays linear, not quadratic.
_LINK_RE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]{0,31}:)?//\S+|www\.\S+|^[ \t]*\[[^\]\n]*\]:[ \t]*\S+", re.IGNORECASE | re.MULTILINE
)
_UNTRUSTED_SOURCE = "an email that anyone could have sent to this inbox"


def inboxes_enabled(team_id: int, distinct_id: str) -> bool:
    return inbound_email_enabled(Team.objects.get(id=team_id), distinct_id)


def create_inbox(*, team_id: int, name: str, created_by_id: int | None) -> EmailInboxRecord:
    return _inbox_record(inbox_writes.create_inbox(team_id=team_id, name=name, created_by_id=created_by_id))


def list_inboxes(*, team_id: int) -> list[EmailInboxRecord]:
    return [_inbox_record(inbox) for inbox in EmailInbox.objects.filter(team_id=team_id).order_by("-created_at")]


def get_inbox(*, team_id: int, inbox_id: UUID) -> EmailInboxRecord:
    return _inbox_record(_inbox(team_id, inbox_id))


def delete_inbox(*, team_id: int, inbox_id: UUID) -> None:
    if not inbox_writes.delete_inbox(team_id=team_id, inbox_id=inbox_id):
        raise EmailInboxNotFound(str(inbox_id))


def list_emails(
    *, team_id: int, inbox_id: UUID, received_after: datetime | None, limit: int
) -> list[ReceivedEmailRecord]:
    emails = ReceivedEmail.objects.filter(team_id=team_id, inbox=_inbox(team_id, inbox_id)).order_by("-received_at")
    if received_after is not None:
        # Oldest first, so a poller that advances received_after past each page skips nothing.
        emails = emails.filter(received_at__gt=received_after).order_by("received_at")
    return [_email_record(email, content="") for email in emails.defer("text_body")[:limit]]


def get_email(*, team_id: int, inbox_id: UUID, email_id: UUID) -> ReceivedEmailRecord | None:
    email = ReceivedEmail.objects.filter(team_id=team_id, inbox_id=inbox_id, id=email_id).first()
    if email is None:
        return None
    lines = [f"From: {email.from_name} <{email.from_address}>", f"Subject: {email.subject}", "", email.text_body]
    content = as_untrusted_data("email", [_defang(line) for line in lines], source=_UNTRUSTED_SOURCE)
    return _email_record(email, content=content)


def _defang(text: str) -> str:
    return neutralize_markup(_LINK_RE.sub("[link removed]", text))


def _inbox(team_id: int, inbox_id: UUID) -> EmailInbox:
    inbox = EmailInbox.objects.filter(team_id=team_id, id=inbox_id).first()
    if inbox is None:
        raise EmailInboxNotFound(str(inbox_id))
    return inbox


def _inbox_record(inbox: EmailInbox) -> EmailInboxRecord:
    return EmailInboxRecord(id=inbox.id, name=inbox.name, address=inbox.address, created_at=inbox.created_at)


def _email_record(email: ReceivedEmail, *, content: str) -> ReceivedEmailRecord:
    return ReceivedEmailRecord(
        id=email.id,
        inbox_id=email.inbox_id,
        from_address=_defang(email.from_address),
        from_name=_defang(email.from_name),
        subject=_defang(email.subject),
        verdicts=dict(email.verdicts),
        received_at=email.received_at,
        content=content,
    )
