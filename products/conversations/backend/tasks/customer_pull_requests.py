"""Tracker reads for the customer's view of a ticket, kept out of the widget API request."""

from celery import shared_task

from posthog.scoping_audit import skip_team_scope_audit

from products.conversations.backend.models.ticket import Ticket


@shared_task(
    name="products.conversations.backend.tasks.refresh_customer_pull_request_statuses",
    ignore_result=True,
)
@skip_team_scope_audit
def refresh_customer_pull_request_statuses(team_id: int, ticket_id: str) -> None:
    """Read the status of the pull requests shared with a ticket's customer from the tracker."""
    # The service queues this task, so it cannot be imported while this module loads.
    from products.conversations.backend.services.customer_pull_requests import refresh_customer_pull_requests

    ticket = Ticket.objects.filter(team_id=team_id, id=ticket_id).select_related("team").first()
    if ticket is not None:
        refresh_customer_pull_requests(ticket)
