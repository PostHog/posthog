"""Approvals facade: change request operations that core code calls."""

from uuid import UUID

from products.approvals.backend import scheduled_changes


def close_change_request_of_ended_schedule(
    *, change_request_id: UUID, team_id: int, scheduled_change_id: int, reason: str
) -> None:
    """Close a live change request when the schedule bound to it will never run again.

    An approved request becomes FAILED, and a pending request becomes EXPIRED.
    Call it inside the transaction that ends the schedule, because it locks the change request row.
    """
    scheduled_changes.close_change_request_of_ended_schedule(
        change_request_id=change_request_id,
        team_id=team_id,
        scheduled_change_id=scheduled_change_id,
        reason=reason,
    )
