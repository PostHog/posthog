from django.test import SimpleTestCase

from posthog.celery import app

# Celery keys tasks by this string, not by import path. Dropping a pin or skipping
# a submodule import would leave queued messages and Beat entries unresolved.
EXPECTED_TASK_NAMES = {
    "products.conversations.backend.tasks.process_supporthog_event",
    "products.conversations.backend.tasks.process_supporthog_event_receipt",
    "products.conversations.backend.tasks.process_supporthog_interactivity",
    "products.conversations.backend.tasks.process_supporthog_interactivity_receipt",
    "products.conversations.backend.tasks.sweep_inbound_events",
    "products.conversations.backend.tasks.process_slack_delivery_part",
    "products.conversations.backend.tasks.sweep_delivery_parts",
    "products.conversations.backend.tasks.post_reply_to_slack",
    "products.conversations.backend.tasks.send_email_reply",
    "products.conversations.backend.tasks.flush_pending_email_replies",
    "products.conversations.backend.tasks.cleanup_mailgun_domains",
    "products.conversations.backend.tasks.send_teams_help",
    "products.conversations.backend.tasks.process_teams_event",
    "products.conversations.backend.tasks.post_reply_to_teams",
    "products.conversations.backend.tasks.post_reply_to_teams_via_graph",
    "products.conversations.backend.tasks.poll_team_shared_channels",
    "products.conversations.backend.tasks.poll_teams_shared_channels",
    "products.conversations.backend.tasks.wake_snoozed_tickets",
    "products.conversations.backend.tasks.purge_deleted_tickets",
    "products.conversations.backend.tasks.sweep_abandoned_widget_uploads",
    "products.conversations.backend.tasks.process_github_event",
    "products.conversations.backend.tasks.post_reply_to_github",
    "products.conversations.backend.tasks.create_github_issue",
    "products.conversations.backend.tasks.emit_ticket_tag_added",
    "products.conversations.backend.tasks.refresh_customer_pull_request_statuses",
}


class TestConversationsTaskRegistration(SimpleTestCase):
    def test_expected_task_names_resolve(self) -> None:
        app.loader.import_default_modules()
        registered = {name for name in app.tasks if name.startswith("products.conversations.backend.tasks.")}
        assert registered == EXPECTED_TASK_NAMES
