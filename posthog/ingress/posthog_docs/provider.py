"""Docs feedback scout pings, sent by a CDP webhook destination and signed as Standard Webhooks."""

import base64
import binascii
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from django.conf import settings
from django.http import HttpRequest
from django.utils import timezone

from posthog.ingress.contracts import ProviderSpec, WebhookDelivery
from posthog.ingress.providers import WebhookProvider
from posthog.ingress.verify.schemes import SignatureScheme, Verification, VerificationOutcome, standard_webhooks_scheme
from posthog.rate_limit import DocsFeedbackWebhookThrottle

DOCS_FEEDBACK_READY_EVENT_TYPE = "docs_feedback_ready"

SPECS = (ProviderSpec(provider="posthog_docs", app="default", event_types=frozenset({DOCS_FEEDBACK_READY_EVENT_TYPE})),)


def _decoded_key(encoded_key: str) -> bytes | None:
    try:
        return base64.b64decode(encoded_key.strip(), validate=True) or None
    except (binascii.Error, ValueError):
        return None


def _signing_keys() -> list[bytes]:
    decoded_keys = (_decoded_key(encoded_key) for encoded_key in settings.DOCS_REPORT_WEBHOOK_SECRET.split(","))
    return [key for key in decoded_keys if key]


def _key_getter(key: bytes) -> Callable[[], bytes]:
    return lambda: key


class AnySigningKeyScheme:
    """Accepts a ping signed with any key of `DOCS_REPORT_WEBHOOK_SECRET` ("<new>,<old>"), so the key can rotate."""

    def _schemes(self) -> list[SignatureScheme]:
        keys = _signing_keys()
        if not keys:
            return [standard_webhooks_scheme(lambda: None)]
        return [standard_webhooks_scheme(_key_getter(key)) for key in keys]

    def rejects_headers(self, headers: Mapping[str, str]) -> bool:
        return all(scheme.rejects_headers(headers) for scheme in self._schemes())

    def verify(self, *, body: bytes, headers: Mapping[str, str]) -> Verification:
        verifications = [scheme.verify(body=body, headers=headers) for scheme in self._schemes()]
        return next(
            (verification for verification in verifications if verification.outcome == VerificationOutcome.VERIFIED),
            verifications[0],
        )


class PostHogDocsProvider(WebhookProvider):
    provider = "posthog_docs"
    app = "default"
    # A deployment without the docs feedback scout never sets the secret, so a probe must not read a server error.
    unconfigured_status = 403
    explains_rejections = False
    throttle_class = DocsFeedbackWebhookThrottle
    # A ping no consumer accepted answers 503 so the destination retries it.
    retry_status = 503

    def __init__(self) -> None:
        self._scheme = AnySigningKeyScheme()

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
