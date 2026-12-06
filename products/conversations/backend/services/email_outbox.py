from email.utils import make_msgid
from typing import Any, cast

from django.conf import settings
from django.db import transaction

import structlog

from posthog.models.comment import Comment

from products.conversations.backend.models import EmailOutboxMessage, Ticket
from products.conversations.backend.tasks.email import send_email_reply

logger = structlog.get_logger(__name__)


def enqueue_email_reply(ticket: Ticket, comment: Comment) -> None:
    """Queue a team reply for delivery by email.

    This function does not check its arguments. The caller must pass a public outbound reply
    and the ticket of that reply, both from the same team.
    Call it in the transaction that saves the reply, so that the outbox row commits with the reply.
    """
    # Deliverability verdicts (team email_enabled, customer address, channel config) are NOT
    # checked here: every customer-facing reply on an email ticket gets an outbox row, and
    # _process_outbox_row fails undeliverable ones with a reason. Skipping row creation instead
    # would leave the reply looking sent in the agent UI, with no record of why nothing went out.

    config = ticket.email_config
    inbound_domain = settings.CONVERSATIONS_EMAIL_INBOUND_DOMAIN or (config.domain if config else None)
    message_id = make_msgid(domain=inbound_domain) if inbound_domain else make_msgid()

    # One outbox row per reply comment; get_or_create makes a repeated call a no-op.
    outbox, _ = EmailOutboxMessage.objects.get_or_create(
        comment=comment,
        defaults={
            "team_id": comment.team_id,
            "ticket": ticket,
            "message_id": message_id,
        },
    )

    outbox_id = str(outbox.id)
    item_id = comment.item_id

    def enqueue_immediate_send() -> None:
        # Low-latency happy path; the periodic sweeper is the durability backstop.
        try:
            cast(Any, send_email_reply).delay(outbox_id=outbox_id)
        except Exception:
            logger.exception("email_reply_signal_failed", item_id=item_id)

    transaction.on_commit(enqueue_immediate_send)
