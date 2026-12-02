"""Writes to email inboxes. The facade maps their results to contract types."""

import secrets
from uuid import UUID

from django.utils.text import slugify

from products.workflows.backend.models import EmailInbox
from products.workflows.backend.models.email_inbox import generate_local_part


def create_inbox(*, team_id: int, name: str, allowed_senders: list[str], created_by_id: int | None) -> EmailInbox:
    return EmailInbox.objects.create(
        team_id=team_id,
        name=name,
        local_part=_local_part(name),
        allowed_senders=allowed_senders,
        created_by_id=created_by_id,
    )


def set_allowed_senders(*, team_id: int, inbox_id: UUID, allowed_senders: list[str]) -> EmailInbox | None:
    inbox = EmailInbox.objects.filter(team_id=team_id, id=inbox_id).first()
    if inbox is not None:
        inbox.allowed_senders = allowed_senders
        inbox.save(update_fields=["allowed_senders"])
    return inbox


def _local_part(name: str) -> str:
    # The name makes the address readable. The random suffix keeps it unguessable, since the address is what lets mail in.
    slug = slugify(name)[:40].strip("-")
    return f"{slug}-{secrets.token_hex(8)}" if slug else generate_local_part()


def delete_inbox(*, team_id: int, inbox_id: UUID) -> bool:
    deleted, _ = EmailInbox.objects.filter(team_id=team_id, id=inbox_id).delete()
    return deleted > 0
