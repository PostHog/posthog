"""The email suppression list: addresses a team's sends skip."""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from posthog.dataclasses import frozen

from products.messaging.backend.models.message_suppression import MessageSuppression, SuppressionSource
from products.messaging.backend.services import suppression as suppression_service
from products.messaging.backend.services.lazy_list import LazyList

SUPPRESSION_SOURCE_CHOICES: list[tuple[str, str]] = [(value, str(label)) for value, label in SuppressionSource.choices]


@frozen
class Suppression:
    id: UUID
    identifier: str
    source: str
    reason: str | None
    transient_bounce_count: int
    last_bounce_at: datetime | None
    last_bounce_diagnostic: str | None
    suppressed: bool
    suppressed_at: datetime | None
    created_at: datetime
    updated_at: datetime


@frozen
class AddedSuppression:
    suppression: Suppression
    created: bool


@frozen
class RemovedSuppressions:
    removed: list[str]
    not_found: list[str]


ComplaintConfirmationRequired = suppression_service.ComplaintConfirmationRequired


def _to_contract(row: MessageSuppression) -> Suppression:
    return Suppression(
        id=row.id,
        identifier=row.identifier,
        source=row.source,
        reason=row.reason,
        transient_bounce_count=row.transient_bounce_count,
        last_bounce_at=row.last_bounce_at,
        last_bounce_diagnostic=row.last_bounce_diagnostic,
        suppressed=row.suppressed,
        suppressed_at=row.suppressed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def list_active_suppressions(
    team_id: int, search: str | None, identifiers: Sequence[str] | None = None
) -> Sequence[Suppression]:
    """Actively suppressed addresses, most recently updated first. `identifiers` keeps only these addresses, matched
    without regard to case. Sizing is a COUNT, and a slice reads one page."""
    return LazyList(suppression_service.active_suppressions(team_id, search, identifiers), _to_contract)


def add_manual_suppression(team_id: int, identifier: str, created_by_id: int | None) -> AddedSuppression:
    """Suppress `identifier`, or re-suppress and un-delete an existing row for it."""
    row, created = suppression_service.add_manual_suppression(team_id, identifier, created_by_id)
    return AddedSuppression(suppression=_to_contract(row), created=created)


@frozen
class BulkSuppressionRequest:
    identifier: str
    source: str


@frozen
class BulkAddedSuppressions:
    total: int
    created: int
    already_present: int


def bulk_add_suppressions(
    team_id: int, requests: Sequence[BulkSuppressionRequest], created_by_id: int | None
) -> BulkAddedSuppressions:
    """Suppress every identifier in one insert. An identifier that already has a row keeps it, and a bounce also
    makes that row block transactional email unless someone removed it.

    A repeated identifier counts once, with the source of its first entry.
    """
    sources_by_identifier: dict[str, SuppressionSource] = {}
    for request in requests:
        sources_by_identifier.setdefault(request.identifier, SuppressionSource(request.source))
    created = suppression_service.bulk_add_suppressions(team_id, sources_by_identifier, created_by_id)
    total = len(sources_by_identifier)
    return BulkAddedSuppressions(total=total, created=created, already_present=total - created)


def remove_suppressions(team_id: int, identifiers: list[str], confirm_complaints: bool) -> RemovedSuppressions:
    """Un-suppress `identifiers`. Raises `ComplaintConfirmationRequired` for an unconfirmed spam complaint."""
    removed = suppression_service.remove_suppressions(team_id, identifiers, confirm_complaints)
    return RemovedSuppressions(removed=removed, not_found=sorted(set(identifiers) - set(removed)))
