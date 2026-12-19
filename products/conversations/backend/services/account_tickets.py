from django.db.models import QuerySet

from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.conversations.backend.models.ticket import Ticket


def account_tickets(team_id: int, organization_id: str, subject: Subject) -> QuerySet[Ticket]:
    tickets = Ticket.objects.filter(team_id=team_id, organization_id=organization_id)
    return filter_queryset(tickets, resource=Resource(type=ResourceType.TICKET, project_id=team_id), subject=subject)
