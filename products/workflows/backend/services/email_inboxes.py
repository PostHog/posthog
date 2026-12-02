"""Writes to email inboxes. The facade maps their results to contract types."""

from uuid import UUID

from products.workflows.backend.models import EmailInbox


def create_inbox(*, team_id: int, name: str, created_by_id: int | None) -> EmailInbox:
    return EmailInbox.objects.create(team_id=team_id, name=name, created_by_id=created_by_id)


def delete_inbox(*, team_id: int, inbox_id: UUID) -> bool:
    deleted, _ = EmailInbox.objects.filter(team_id=team_id, id=inbox_id).delete()
    return deleted > 0
