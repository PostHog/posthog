"""Generic webhook delivery, as an Alertmanager webhook body (version 4).

Incident and on-call tools accept that body without a custom parser, which is why it replaces
the per-source bodies the HogFunction path sends. One message carries one alert, because one
transition is one message.
"""

import hashlib
from collections.abc import Callable
from typing import Any, ClassVar, Final
from urllib.parse import urlsplit

from django.conf import settings

from products.alerts_platform.backend.delivery.legacy_webhook import LEGACY_WEBHOOK_VERSION
from products.alerts_platform.backend.delivery.message import AlertMessage
from products.alerts_platform.backend.delivery.transport import DeliveryError
from products.alerts_platform.backend.delivery.webhook_url import WebhookUrlTransport
from products.alerts_platform.backend.delivery.wire import credential_digest, rfc3339
from products.alerts_platform.backend.facade.contracts import AlertDestinationData, AlertEventKind, AnnouncedTransition

PROVIDER: Final = "webhook"

# The HogFunction path sends version 1, which is a different body. A receiver that gets both
# while a team is on the pilot tells them apart by this header.
WEBHOOK_VERSION: Final = "2"

# What Alertmanager sends as the end of an alert that has not resolved.
_NOT_ENDED: Final = "0001-01-01T00:00:00Z"

_BREACH_KINDS: Final = (AlertEventKind.FIRING, AlertEventKind.RESOLVED)
# No data and an appearance both go out ended: no later notification closes either. Data returning
# clear announces nothing, and an appearance is a point in time, so a receiver must not hold it open.
_ENDED_KINDS: Final = (
    AlertEventKind.RESOLVED,
    AlertEventKind.VERDICT_CHANGED,
    AlertEventKind.NO_DATA,
    AlertEventKind.APPEARED,
)


def _fingerprint(configuration_id: str, transition: AnnouncedTransition) -> str:
    # A failed or a turned-off check is a separate alert to a receiver. With the breach's
    # fingerprint, the breach's resolve would close it, and a later breach would read as an
    # alert that is already open.
    series = "breach" if transition.kind in _BREACH_KINDS else transition.kind.value
    return hashlib.sha256(f"{configuration_id}|{transition.grouping_key}|{series}".encode()).hexdigest()[:16]


def _annotations(message: AlertMessage) -> dict[str, str]:
    platform = {"summary": message.headline}
    if message.details:
        platform["description"] = "\n".join(f"{detail.label}: {detail.value}" for detail in message.details)
    facts: dict[str, str] = {}
    if message.transition.value is not None:
        facts["value"] = f"{message.transition.value:g}"
    if message.transition.error_message:
        facts["error"] = message.transition.error_message
    # A rule may set its own summary and description, as an Alertmanager receiver expects, but not
    # the value the check measured or the error that stopped it. No rule can set the reserved
    # prefix, so the platform's own text always survives the merge.
    reserved = {f"posthog_{name}": text for name, text in platform.items()}
    return {**platform, **message.annotations, **facts, **reserved}


def alertmanager_body(message: AlertMessage) -> dict[str, Any]:
    transition = message.transition
    configuration_id = message.configuration_id
    # Alertmanager has only these two statuses. A failed or a turned-off check goes out as
    # firing, and `posthog_event_kind` is what tells it apart from a breach. A follow-up goes out
    # already ended under its own fingerprint, so it can neither open nor reopen anything.
    status = "resolved" if transition.kind in _ENDED_KINDS else "firing"
    group_labels = {
        "alertname": message.alert_name,
        "posthog_configuration_id": configuration_id,
        "posthog_source_kind": message.source.value,
    }
    # The platform's own labels come last, so a source label with the same name cannot replace them.
    labels = {**message.labels, **group_labels, "posthog_event_kind": transition.kind.value}
    annotations = _annotations(message)
    group_key = f"{configuration_id}:{transition.grouping_key}"
    if transition.kind in _ENDED_KINDS and transition.kind != AlertEventKind.RESOLVED:
        # Some receivers resolve every alert under a groupKey when a resolved body arrives for it.
        # No data and a follow-up go out resolved while the breach they follow stays open, so each
        # ended kind but a resolve gets a group of its own, or it would close that breach.
        group_key = f"{group_key}:{transition.kind.value}"
    return {
        "version": "4",
        "groupKey": group_key,
        "truncatedAlerts": 0,
        "status": status,
        "receiver": "posthog",
        "groupLabels": group_labels,
        "commonLabels": labels,
        "commonAnnotations": annotations,
        "externalURL": settings.SITE_URL,
        "alerts": [
            {
                "status": status,
                "labels": labels,
                "annotations": annotations,
                "startsAt": rfc3339(transition.episode_started_at or transition.occurred_at),
                "endsAt": rfc3339(transition.occurred_at) if status == "resolved" else _NOT_ENDED,
                "generatorURL": message.alert_url,
                "fingerprint": _fingerprint(configuration_id, transition),
            }
        ],
    }


class WebhookTransport(WebhookUrlTransport):
    provider = PROVIDER
    display_name = "webhook"
    owner_host = True
    headers: ClassVar[dict[str, str]] = {"X-PostHog-Webhook-Version": WEBHOOK_VERSION}

    def __init__(self, legacy_body: Callable[[AlertMessage], dict[str, Any]] | None = None) -> None:
        self._legacy_body = legacy_body

    def channel_target(self, target: AlertDestinationData) -> str:
        headers = target.get("webhook_headers")
        if not headers:
            return super().channel_target(target)
        # Two destinations on one URL with different headers are two receivers, so each gets its
        # own delivery record. A destination without headers keeps the key it always had.
        return credential_digest(target.get("webhook_url", "") + "\n" + repr(sorted(headers.items())))

    def headers_for(self, target: AlertDestinationData) -> dict[str, str]:
        version = LEGACY_WEBHOOK_VERSION if self._legacy_body is not None else WEBHOOK_VERSION
        # The version header comes last, so a stored header cannot change which body a receiver expects.
        return {**target.get("webhook_headers", {}), "X-PostHog-Webhook-Version": version}

    def check_url(self, url: str) -> None:
        # Plain HTTP would expose the URL, which is the credential, and the alert body to anyone on
        # the path. Teams and Discord URLs are always HTTPS, so only the generic webhook needs this.
        try:
            scheme = urlsplit(url).scheme
        except ValueError:
            raise DeliveryError("This webhook destination's URL is not a valid URL.") from None
        if scheme != "https":
            raise DeliveryError("This webhook destination's URL must use https.")

    def body_for(self, message: AlertMessage) -> dict[str, Any]:
        if self._legacy_body is not None:
            return self._legacy_body(message)
        return alertmanager_body(message)
