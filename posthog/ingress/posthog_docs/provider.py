"""Reports about a docs page, posted by posthog.com and signed as Standard Webhooks."""

import base64
import binascii
from collections.abc import Mapping, Sequence
from typing import Any

from django.conf import settings
from django.http import HttpRequest
from django.utils import timezone

from posthog.ingress.contracts import ProviderSpec, WebhookDelivery
from posthog.ingress.providers import WebhookProvider
from posthog.ingress.verify.schemes import SignatureScheme, standard_webhooks_scheme

DOCS_REPORT_EVENT_TYPE = "docs_report"

SPECS = (ProviderSpec(provider="posthog_docs", app="default", event_types=frozenset({DOCS_REPORT_EVENT_TYPE})),)


def _docs_report_key() -> bytes | None:
    try:
        return base64.b64decode(settings.DOCS_REPORT_WEBHOOK_SECRET, validate=True) or None
    except (binascii.Error, ValueError):
        return None


class PostHogDocsProvider(WebhookProvider):
    provider = "posthog_docs"
    app = "default"
    # A deployment without the docs site never sets the secret, so a probe must not read a server error.
    unconfigured_status = 403
    explains_rejections = False
    # The sender shows the reader a failure on a non-2xx, so a report no consumer accepted must not answer 202.
    retry_status = 503

    def __init__(self) -> None:
        self._scheme = standard_webhooks_scheme(_docs_report_key)

    def scheme(self) -> SignatureScheme:
        return self._scheme

    def deliveries(self, request: HttpRequest, payload: Any, facts: Mapping[str, Any]) -> Sequence[WebhookDelivery]:
        if not isinstance(payload, Mapping):
            return ()
        return (
            WebhookDelivery(
                provider=self.provider,
                app=self.app,
                delivery_id=request.headers.get("webhook-id") or None,
                event_type=str(payload.get("type", "")),
                payload=payload,
                received_at=timezone.now(),
                context={},
            ),
        )


def build_posthog_docs_provider() -> PostHogDocsProvider:
    return PostHogDocsProvider()
