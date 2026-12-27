"""Signals' consumers on the customer-facing GitHub App endpoint.

The registry imports this module on the first delivery, so it stays cheap: the handler defers
its own product import.
"""

from posthog.ingress.contracts import WebhookConsumer, WebhookDelivery


def _run_pull_request_comment(delivery: WebhookDelivery) -> None:
    from products.signals.backend.facade.github import accept_github_issue_comment  # noqa: PLC0415

    accept_github_issue_comment(delivery)


WEBHOOK_CONSUMERS = (
    WebhookConsumer(
        name="signals_pull_request_comments",
        provider="github",
        app="posthog",
        event_types=frozenset({"issue_comment"}),
        handler=_run_pull_request_comment,
    ),
)
