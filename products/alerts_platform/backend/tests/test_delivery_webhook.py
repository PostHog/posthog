import ssl
import socket
import struct
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any, cast

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

import requests
from parameterized import parameterized
from urllib3 import HTTPSConnectionPool
from urllib3.exceptions import MaxRetryError, ProtocolError, SSLError
from urllib3.util.ssl_match_hostname import CertificateError

from posthog.models.scoping import team_scope
from posthog.security.pinned_requests import SSRFBlockedError
from posthog.security.url_validation import UNRESOLVED_HOST_REASON

from products.alerts_platform.backend.delivery.discord import DiscordTransport
from products.alerts_platform.backend.delivery.dispatch import deliver
from products.alerts_platform.backend.delivery.thread_store import DatabaseThreadStore
from products.alerts_platform.backend.delivery.transport import DeliveryAmbiguous, DeliveryError, DestinationRefused
from products.alerts_platform.backend.delivery.webhook import WebhookTransport, alertmanager_body
from products.alerts_platform.backend.delivery.wire import credential_digest, post_json
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationData,
    AlertEventKind,
    EvaluationAnnouncement,
    MessageDetail,
    SourceKind,
)
from products.alerts_platform.backend.models import PlatformAlertConfiguration, PlatformAlertThread
from products.alerts_platform.backend.tests.delivery_messages import (
    ALERT_URL,
    alert_message,
    announced_transition,
    pinned_post,
)

SECRET_URL = "https://hooks.example.com/services/T000/B000/not-a-real-token"
TARGET = cast(AlertDestinationData, {"type": "webhook", "webhook_url": SECRET_URL})
DISCORD_URL = "https://discord.com/api/webhooks/000/not-a-real-token"

_UNTRUSTED_CERTIFICATE = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")


def _tls_failure(cause: Exception) -> requests.exceptions.SSLError:
    # The chain `requests` raises for a failed handshake.
    return requests.exceptions.SSLError(
        MaxRetryError(HTTPSConnectionPool("hooks.example.com"), SECRET_URL, SSLError(cause))
    )


class TestAlertmanagerBody(SimpleTestCase):
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_a_firing_is_one_alertmanager_alert(self) -> None:
        message = alert_message(
            headline="API errors is firing",
            details=(MessageDetail(label="Value", value="312"), MessageDetail(label="Threshold", value="> 300")),
            transition=announced_transition(
                value=312.0, grouping_key="checkout", labels={"service": "checkout", "alertname": "spoofed"}
            ),
        )

        body = alertmanager_body(message)

        labels = {
            "service": "checkout",
            "alertname": "API errors",
            "posthog_configuration_id": "cfg-1",
            "posthog_source_kind": "logs",
            "posthog_event_kind": "firing",
        }
        annotations = {
            "summary": "API errors is firing",
            "description": "Value: 312\nThreshold: > 300",
            "value": "312",
            "posthog_summary": "API errors is firing",
            "posthog_description": "Value: 312\nThreshold: > 300",
        }
        assert body == {
            "version": "4",
            "groupKey": "cfg-1:checkout",
            "truncatedAlerts": 0,
            "status": "firing",
            "receiver": "posthog",
            "groupLabels": {
                "alertname": "API errors",
                "posthog_configuration_id": "cfg-1",
                "posthog_source_kind": "logs",
            },
            "commonLabels": labels,
            "commonAnnotations": annotations,
            "externalURL": "https://us.posthog.com",
            "alerts": [
                {
                    "status": "firing",
                    "labels": labels,
                    "annotations": annotations,
                    "startsAt": "2026-09-30T09:00:00+00:00",
                    "endsAt": "0001-01-01T00:00:00Z",
                    "generatorURL": ALERT_URL,
                    "fingerprint": body["alerts"][0]["fingerprint"],
                }
            ],
        }

    def test_a_rule_speaks_through_labels_and_annotations_beside_the_platform_text(self) -> None:
        message = alert_message(
            headline="API errors is firing",
            details=(MessageDetail(label="Value", value="312"),),
            labels={"service": "checkout", "severity": "critical", "alertname": "spoofed"},
            annotations={
                "summary": "checkout errors over limit",
                "runbook_url": "https://runbooks.example.com/api",
                "value": "spoofed",
            },
        )

        alert = alertmanager_body(message)["alerts"][0]

        assert alert["labels"]["severity"] == "critical"
        assert alert["labels"]["alertname"] == "API errors"
        assert alert["annotations"] == {
            "summary": "checkout errors over limit",
            "description": "Value: 312",
            "value": "300",
            "runbook_url": "https://runbooks.example.com/api",
            "posthog_summary": "API errors is firing",
            "posthog_description": "Value: 312",
        }

    @parameterized.expand(
        [
            ("resolved", AlertEventKind.RESOLVED, "resolved", "2026-09-30T09:00:00+00:00", "2026-09-30T10:00:00+00:00"),
            ("errored", AlertEventKind.ERRORED, "firing", "2026-09-30T10:00:00+00:00", "0001-01-01T00:00:00Z"),
            ("broken", AlertEventKind.BROKEN, "firing", "2026-09-30T10:00:00+00:00", "0001-01-01T00:00:00Z"),
            (
                "verdict_changed",
                AlertEventKind.VERDICT_CHANGED,
                "resolved",
                "2026-09-30T09:00:00+00:00",
                "2026-09-30T10:00:00+00:00",
            ),
        ]
    )
    def test_each_kind_maps_onto_an_alertmanager_status(
        self, _name: str, kind: AlertEventKind, status: str, starts_at: str, ends_at: str
    ) -> None:
        episode = (
            None
            if kind in (AlertEventKind.ERRORED, AlertEventKind.BROKEN)
            else announced_transition().episode_started_at
        )
        body = alertmanager_body(alert_message(transition=announced_transition(kind, episode_started_at=episode)))

        alert = body["alerts"][0]
        assert (body["status"], alert["status"]) == (status, status)
        assert (alert["startsAt"], alert["endsAt"]) == (starts_at, ends_at)
        assert alert["labels"]["posthog_event_kind"] == kind.value

    def test_a_naive_timestamp_from_clickhouse_is_sent_as_utc(self) -> None:
        naive = announced_transition(
            AlertEventKind.RESOLVED,
            episode_started_at=datetime(2026, 9, 30, 9),
            occurred_at=datetime(2026, 9, 30, 10),
        )

        alert = alertmanager_body(alert_message(transition=naive))["alerts"][0]

        assert (alert["startsAt"], alert["endsAt"]) == ("2026-09-30T09:00:00+00:00", "2026-09-30T10:00:00+00:00")

    def test_a_resolve_closes_its_own_firing_and_nothing_else(self) -> None:
        def fingerprint(kind: AlertEventKind, grouping_key: str = "checkout") -> str:
            transition = announced_transition(kind, grouping_key=grouping_key)
            return alertmanager_body(alert_message(transition=transition))["alerts"][0]["fingerprint"]

        # A receiver pairs a resolve with its firing by fingerprint, so the two must match.
        assert fingerprint(AlertEventKind.FIRING) == fingerprint(AlertEventKind.RESOLVED)
        # A failed check sent as firing would otherwise be closed by the breach's resolve.
        assert fingerprint(AlertEventKind.ERRORED) != fingerprint(AlertEventKind.FIRING)
        # A follow-up goes out ended, so on the breach's fingerprint it would close a firing that is still open.
        assert fingerprint(AlertEventKind.VERDICT_CHANGED) != fingerprint(AlertEventKind.FIRING)
        assert fingerprint(AlertEventKind.FIRING, "search") != fingerprint(AlertEventKind.FIRING)


class TestWebhookTransport(SimpleTestCase):
    @parameterized.expand([("ok", 200), ("accepted", 202)])
    def test_any_success_status_is_a_delivery(self, _name: str, status: int) -> None:
        with pinned_post(status) as adapter:
            handle = WebhookTransport().deliver(team_id=2, target=TARGET, message=alert_message())

        assert handle is None
        assert adapter.sent[-1].headers["X-PostHog-Webhook-Version"] == "2"

    def test_a_stored_header_is_sent_but_cannot_change_the_body_version(self) -> None:
        target = cast(
            AlertDestinationData,
            {
                **TARGET,
                "webhook_headers": {"Authorization": "Bearer not-a-real-token", "X-PostHog-Webhook-Version": "9"},
            },
        )

        with pinned_post(200) as adapter:
            WebhookTransport().deliver(team_id=2, target=target, message=alert_message())

        assert adapter.sent[-1].headers["Authorization"] == "Bearer not-a-real-token"
        assert adapter.sent[-1].headers["X-PostHog-Webhook-Version"] == "2"

    def test_destinations_on_one_url_with_different_headers_are_separate_receivers(self) -> None:
        with_auth = cast(AlertDestinationData, {**TARGET, "webhook_headers": {"Authorization": "Bearer a"}})
        other_auth = cast(AlertDestinationData, {**TARGET, "webhook_headers": {"Authorization": "Bearer b"}})
        transport = WebhookTransport()

        assert len({transport.channel_target(t) for t in (TARGET, with_auth, other_auth)}) == 3
        # A destination without added headers keeps the key its existing threads were stored under.
        assert transport.channel_target(TARGET) == credential_digest(SECRET_URL)

    def test_a_redirect_is_refused_without_reading_its_body(self) -> None:
        with pinned_post(302, headers={"Location": "https://elsewhere.example.com/"}, body=b"x" * 1_000_000) as adapter:
            with pytest.raises(DeliveryError):
                WebhookTransport().deliver(team_id=2, target=TARGET, message=alert_message())

        assert len(adapter.sent) == 1
        assert adapter.body.bytes_read == 0

    def test_a_plain_http_url_is_refused_before_anything_is_sent(self) -> None:
        target = cast(AlertDestinationData, {"type": "webhook", "webhook_url": "http://hooks.example.com/alerts"})

        with pinned_post() as adapter:
            with pytest.raises(DeliveryError):
                WebhookTransport().deliver(team_id=2, target=target, message=alert_message())

        assert adapter.sent == []

    @parameterized.expand(
        [
            ("bad request", 400, True, "refused"),
            ("gone", 410, True, "refused"),
            ("request timeout", 408, False, "provider_error"),
            ("rate limited", 429, False, "rate_limited"),
            ("server error", 503, False, "provider_error"),
            ("moved", 301, False, "destination_config"),
        ]
    )
    def test_only_a_client_error_a_retry_cannot_fix_is_a_refusal(
        self, _name: str, status: int, refused: bool, reason: str
    ) -> None:
        with pinned_post(status):
            with pytest.raises(DeliveryError) as raised:
                WebhookTransport().deliver(team_id=2, target=TARGET, message=alert_message())

        assert isinstance(raised.value, DestinationRefused) is refused
        assert raised.value.reason == reason

    @parameterized.expand(
        [
            ("refused", 410, None),
            ("redirected", 302, None),
            ("unreachable", 0, requests.ConnectionError(f"Max retries exceeded with url: {SECRET_URL}")),
            ("blocked", 0, SSRFBlockedError(f"{SECRET_URL} resolves to a private address")),
        ]
    )
    def test_a_failed_send_never_repeats_the_url(self, _name: str, status: int, error: Exception | None) -> None:
        with pinned_post(status, error):
            with pytest.raises(DeliveryError) as raised:
                WebhookTransport().deliver(team_id=2, target=TARGET, message=alert_message())

        # The URL is the credential. Temporal records the error and its cause chain.
        assert "not-a-real-token" not in str(raised.value)
        assert raised.value.__cause__ is None


def _dropped_after_send() -> requests.ConnectionError:
    # What `requests` raises when the connection drops after the request went out.
    error = requests.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError()))
    error.__context__ = error.args[0]
    return error


class TestAmbiguousSend(SimpleTestCase):
    @parameterized.expand(
        [
            ("read_timeout", requests.ReadTimeout(f"Read timed out: {SECRET_URL}")),
            ("broken_response", requests.exceptions.ChunkedEncodingError("Connection broken")),
            ("dropped_after_send", _dropped_after_send()),
        ]
    )
    def test_read_timeout_is_ambiguous(self, _name: str, error: Exception) -> None:
        with pinned_post(error=error):
            with pytest.raises(DeliveryAmbiguous) as raised:
                WebhookTransport().deliver(team_id=2, target=TARGET, message=alert_message())

        assert "not-a-real-token" not in str(raised.value)
        assert raised.value.__cause__ is None

    @parameterized.expand(
        [
            ("connect_timeout", requests.ConnectTimeout(f"Connection to {SECRET_URL} timed out"), "unreachable"),
            ("unreachable", requests.ConnectionError(f"Max retries exceeded with url: {SECRET_URL}"), "unreachable"),
            ("blocked", SSRFBlockedError(f"{SECRET_URL} resolves to a private address"), "blocked_address"),
            ("unresolved", SSRFBlockedError(UNRESOLVED_HOST_REASON), "unreachable"),
            ("untrusted_certificate", _tls_failure(_UNTRUSTED_CERTIFICATE), "destination_config"),
            ("certificate_for_another_host", _tls_failure(CertificateError("hostname mismatch")), "destination_config"),
            ("tls_cut_short", _tls_failure(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")), "unreachable"),
        ]
    )
    def test_connect_timeout_is_not_ambiguous(self, _name: str, error: Exception, reason: str) -> None:
        with pinned_post(error=error):
            with pytest.raises(DeliveryError) as raised:
                WebhookTransport().deliver(team_id=2, target=TARGET, message=alert_message())

        assert not isinstance(raised.value, DeliveryAmbiguous)
        assert raised.value.reason == reason

    @parameterized.expand(
        [
            ("pagerduty", lambda: post_json(SECRET_URL, {}, display_name="PagerDuty")),
            (
                "discord",
                lambda: DiscordTransport().deliver(
                    team_id=2,
                    target=cast(AlertDestinationData, {"type": "discord", "webhook_url": DISCORD_URL}),
                    message=alert_message(),
                ),
            ),
        ]
    )
    def test_a_rejected_certificate_on_a_provider_endpoint_is_unreachable(
        self, _name: str, send: Callable[[], object]
    ) -> None:
        with pinned_post(error=_tls_failure(_UNTRUSTED_CERTIFICATE)):
            with pytest.raises(DeliveryError) as raised:
                send()

        assert raised.value.reason == "unreachable"

    def test_an_unresolved_host_reads_as_a_blocked_address(self) -> None:
        messages = []
        for error in (SSRFBlockedError(UNRESOLVED_HOST_REASON), SSRFBlockedError("resolves to a private address")):
            with pinned_post(error=error):
                with pytest.raises(DeliveryError) as raised:
                    WebhookTransport().deliver(team_id=2, target=TARGET, message=alert_message())
            messages.append(str(raised.value))

        assert messages[0] == messages[1]

    def test_a_reset_during_the_tls_handshake_is_not_ambiguous(self) -> None:
        with pinned_post(error=_reset_during_tls_handshake()):
            with pytest.raises(DeliveryError) as raised:
                WebhookTransport().deliver(team_id=2, target=TARGET, message=alert_message())

        assert not isinstance(raised.value, DeliveryAmbiguous)


def _reset_during_tls_handshake() -> requests.ConnectionError:
    # The real error, so the frames it was raised from are urllib3's own.
    with socket.create_server(("127.0.0.1", 0)) as server:

        def reset_after_client_hello() -> None:
            conn, _ = server.accept()
            conn.recv(1024)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.close()

        peer = threading.Thread(target=reset_after_client_hello)
        peer.start()
        url = f"https://127.0.0.1:{server.getsockname()[1]}/"
        try:
            requests.adapters.HTTPAdapter().send(requests.Request("POST", url, data=b"{}").prepare(), timeout=(5, 5))
        except requests.ConnectionError as error:
            return error
        finally:
            peer.join(timeout=5)
    raise AssertionError("the handshake was not reset")


class TestWebhookThreads(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        with team_scope(self.team.id):
            self.configuration = PlatformAlertConfiguration.objects.create(
                team=self.team,
                name="API errors",
                source_kind=PlatformAlertConfiguration.SourceKind.LOGS,
                source_config={},
                threshold_count=10,
                threshold_operator="above",
                window_minutes=5,
                check_interval_minutes=10,
            )

    def _deliver(self, kind: AlertEventKind, evaluation_key: str, error: Exception | None = None) -> Any:
        announcement = EvaluationAnnouncement(
            source=SourceKind.LOGS,
            configuration_id=str(self.configuration.id),
            alert_name="API errors",
            consecutive_failures=0,
            transitions=(announced_transition(kind),),
        )
        with (
            pinned_post(error=error) as adapter,
            patch("products.alerts_platform.backend.delivery.dispatch.record_delivery"),
        ):
            deliver(
                transport=WebhookTransport(),
                thread_store=DatabaseThreadStore(self.team.id),
                team_id=self.team.id,
                configuration_id=str(self.configuration.id),
                evaluation_key=evaluation_key,
                target=TARGET,
                destination_id="destination-1",
                announcement=announcement,
            )
        return adapter

    def test_a_retry_posts_once_although_the_webhook_returns_nothing_to_reply_to(self) -> None:
        assert len(self._deliver(AlertEventKind.FIRING, "eval-1").sent) == 1
        assert len(self._deliver(AlertEventKind.FIRING, "eval-1").sent) == 0
        assert len(self._deliver(AlertEventKind.RESOLVED, "eval-2").sent) == 1

        with team_scope(self.team.id):
            thread = PlatformAlertThread.objects.get(configuration_id=self.configuration.id)
        assert thread.delivered_evaluation_keys == ["eval-1", "eval-2"]
        assert thread.external_ref == {}
        assert "not-a-real-token" not in thread.channel_target

    def test_a_send_whose_answer_was_lost_is_not_posted_again(self) -> None:
        timed_out = self._deliver(AlertEventKind.FIRING, "eval-1", error=requests.ReadTimeout("Read timed out"))
        retry = self._deliver(AlertEventKind.FIRING, "eval-1")

        assert len(timed_out.sent) == 1
        assert len(retry.sent) == 0
        with team_scope(self.team.id):
            thread = PlatformAlertThread.objects.get(configuration_id=self.configuration.id)
        assert thread.delivered_evaluation_keys == ["eval-1"]
        assert thread.pending_evaluation_key is None
