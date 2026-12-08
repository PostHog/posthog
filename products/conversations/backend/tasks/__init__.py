"""Celery tasks for the conversations product.

Celery keys tasks by the explicit name=, not by import path.
Queued messages and Beat entries resolve products.conversations.backend.tasks.<fn>.
"""

# Import modules so autodiscover registers every @shared_task. Do not re-export
# task symbols here: that double-binds them and breaks test patches.
from . import customer_pull_requests, email, github, maintenance, slack, teams, ticket_events

__all__ = ["customer_pull_requests", "email", "github", "maintenance", "slack", "teams", "ticket_events"]
