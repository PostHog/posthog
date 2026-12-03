from types import ModuleType

from posthog.ingress.contracts import WebhookConsumer, WebhookDelivery


def _facade() -> ModuleType:
    from products.knowledge_writer.backend.facade import (  # noqa: PLC0415 - keeps product models off the registry import path
        api,
    )

    return api


def _record_pull_request_event(delivery: WebhookDelivery) -> None:
    _facade().record_pull_request_event(delivery.payload)


def _record_docs_feedback_ready(delivery: WebhookDelivery) -> None:
    _facade().record_docs_feedback_ready(delivery.payload)


WEBHOOK_CONSUMERS = (
    WebhookConsumer(
        name="knowledge_writer_merged_pull_requests",
        provider="github",
        app="posthog",
        event_types=frozenset({"pull_request"}),
        handler=_record_pull_request_event,
    ),
    WebhookConsumer(
        name="knowledge_writer_docs_feedback",
        provider="posthog_docs",
        app="default",
        event_types=frozenset({"docs_feedback_ready"}),
        handler=_record_docs_feedback_ready,
    ),
)
