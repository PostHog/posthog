"""Email inboxes: addresses a project, or an agent working for it, receives mail at."""

import re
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
    return bool(inbound_email_enabled(Team.objects.get(id=team_id), distinct_id))


def create_inbox(*, team_id: int, name: str, allowed_senders: list[str], created_by_id: int | None) -> EmailInboxRecord:
    inbox = inbox_writes.create_inbox(
        team_id=team_id, name=name, allowed_senders=allowed_senders, created_by_id=created_by_id
    )
    return _inbox_record(inbox)


def set_allowed_senders(*, team_id: int, inbox_id: UUID, allowed_senders: list[str]) -> EmailInboxRecord:
    inbox = inbox_writes.set_allowed_senders(team_id=team_id, inbox_id=inbox_id, allowed_senders=allowed_senders)
    if inbox is None:
        raise EmailInboxNotFound(str(inbox_id))
    return _inbox_record(inbox)


def list_inboxes(*, team_id: int) -> list[EmailInboxRecord]:
    inboxes = EmailInbox.objects.filter(team_id=team_id).order_by("-created_at")
    return [_inbox_record(inbox) for inbox in inboxes]


def get_inbox(*, team_id: int, inbox_id: UUID) -> EmailInboxRecord:
    return _inbox_record(_inbox(team_id, inbox_id))


def delete_inbox(*, team_id: int, inbox_id: UUID) -> None:
    if not inbox_writes.delete_inbox(team_id=team_id, inbox_id=inbox_id):
        raise EmailInboxNotFound(str(inbox_id))


def list_emails(*, team_id: int, inbox_id: UUID, after: UUID | None, limit: int) -> list[ReceivedEmailRecord]:
    emails = _inbox(team_id, inbox_id).emails.order_by("-received_at")
    if after is not None:
        # IDs are uuid7, so they follow the order mail was stored in: a late retry of older mail still sorts after
        # the last ID a poller saw, where received_at would not.
        emails = emails.filter(id__gt=after).order_by("id")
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
    return EmailInboxRecord(
        id=inbox.id,
        name=inbox.name,
        address=inbox.address,
        allowed_senders=list(inbox.allowed_senders),
        created_at=inbox.created_at,
    )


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
