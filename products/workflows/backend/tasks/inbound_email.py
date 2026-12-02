from celery import shared_task

from posthog.scoping_audit import skip_team_scope_audit
from posthog.tasks.utils import CeleryQueue

from products.workflows.backend.services.inbound_email import receive_inbound_email


@shared_task(ignore_result=True, queue=CeleryQueue.DEFAULT.value)
@skip_team_scope_audit
def receive_inbound_email_task(sns_message: str) -> None:
    """Webhook-triggered: SES received a mail. Inboxes are looked up by address, across teams."""
    receive_inbound_email(sns_message)
