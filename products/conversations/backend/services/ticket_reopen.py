import structlog

from posthog.models.activity_logging.activity_log import Change, Detail, log_activity

from products.conversations.backend.cache import invalidate_unread_count_cache
from products.conversations.backend.events import capture_ticket_status_changed
from products.conversations.backend.models import Ticket
from products.conversations.backend.models.constants import Status

logger = structlog.get_logger(__name__)


def reopen_resolved_ticket_on_customer_message(*, team_id: int, ticket_id: str) -> bool:
    """Reopen a resolved ticket because its customer wrote again. Returns whether it reopened."""
    # The status condition is part of the write, so two messages that arrive together
    # reopen the ticket once and record one status change.
    reopened = Ticket.objects.filter(id=ticket_id, team_id=team_id, status=Status.RESOLVED).update(status=Status.OPEN)
    if not reopened:
        return False

    # The unread count leaves out resolved tickets, so the cached total does not hold this ticket yet.
    invalidate_unread_count_cache(team_id)

    ticket = Ticket.objects.select_related("team").filter(id=ticket_id, team_id=team_id).first()
    if ticket is None:
        return True

    try:
        capture_ticket_status_changed(ticket, Status.RESOLVED, Status.OPEN, actor_type="system")
    except Exception:
        logger.exception("reopen_ticket_event_failed", ticket_id=ticket_id)

    try:
        log_activity(
            organization_id=ticket.team.organization_id,
            team_id=team_id,
            user=None,  # system actor: no teammate chose to reopen the ticket
            was_impersonated=False,
            item_id=ticket_id,
            scope="Ticket",
            activity="updated",
            detail=Detail(
                name=f"Ticket #{ticket.ticket_number}",
                changes=[
                    Change(type="Ticket", field="status", before=Status.RESOLVED, after=Status.OPEN, action="changed")
                ],
            ),
        )
    except Exception:
        logger.exception("reopen_ticket_activity_log_failed", ticket_id=ticket_id)

    return True
