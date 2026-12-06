import json
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, get_args
from uuid import UUID, uuid4

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import ANY, MagicMock, _Call, call, patch

from django.conf import settings
from django.db import OperationalError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import requests
from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework import status
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.kafka_client.client import KafkaProducerForTests
from posthog.kafka_client.topics import KAFKA_EMAIL_STATUS
from posthog.models import OrganizationMembership, ProjectSecretAPIKey, Team, User
from posthog.models.instance_setting import override_instance_config
from posthog.models.integration import Integration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.utils import generate_random_token_personal, generate_random_token_secret
from posthog.rate_limit import get_route_from_path, get_team_allow_list, is_rate_limit_enabled
from posthog.token_bucket import Budget

from products.access_control.backend.facade.testing import (
    PropertyAccess,
    create_access_control,
    set_member_property_access,
)
from products.messaging.backend.facade.contracts import SandboxFieldsUnsupported
from products.messaging.backend.facade.transactional_email import (
    CodeEmail,
    EmailTracking,
    ReplyHeaders,
    report_first_code_send,
    send_code_email,
)
from products.messaging.backend.models.first_code_send import FirstCodeSend
from products.messaging.backend.models.message_category import MessageCategory, MessageCategoryType
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.transactional_email_key import TransactionalEmailKey
from products.messaging.backend.presentation.views import message_templates
from products.messaging.backend.presentation.views.message_templates import CODE_SEND_FIELDS, EMAIL_SCHEDULED_SENDS_FLAG
from products.messaging.backend.services import transactional_email
from products.messaging.backend.services.code_email_source import SOURCE_DETECTION_FLAG
from products.messaging.backend.services.transactional_email import (
    TestSenderMovesFailed,
    TransactionalEmailStage,
    make_transactional,
    move_test_sender_emails,
)
from products.messaging.backend.tasks.tasks import detect_code_email_source_task
from products.messaging.backend.tests.fake_cdp_api import FakeAnalytics, FakeCdpApi
from products.workflows.backend.facade.api import set_default_email_sender_if_unset
from products.workflows.backend.facade.models import HogFlow
from products.workflows.backend.facade.team_extension import TeamWorkflowsConfig
from products.workflows.backend.facade.testing import block_sandbox_sender_for_test

CSV, NOTES = "c" * 64, "d" * 64
TWO_FILES = [{"sha256": CSV, "filename": "a.csv"}, {"sha256": NOTES, "filename": "notes.txt"}]
CDP_ACCEPTS = {"return_value": MagicMock(status_code=202, json=lambda: {"invocation_id": "invocation-1"})}
CDP_REPLAYS = MagicMock(status_code=202, json=lambda: {"invocation_id": "first-send", "replayed": True})
SANDBOX_SENDER_FLAG = "workflows-sandbox-sender"


@frozen
class CapturedFirstCodeSend:
    distinct_id: str | None
    properties: dict[str, Any]
    organization_id: str
    project: str


def _sandbox_fallbacks(outcome: str) -> float:
    return REGISTRY.get_sample_value("messaging_transactional_email_sandbox_fallback_total", {"outcome": outcome}) or 0


def _stage_counts() -> dict[str, float]:
    return {
        stage: REGISTRY.get_sample_value("messaging_transactional_email_stage_duration_seconds_count", {"stage": stage})
        or 0
        for stage in get_args(TransactionalEmailStage)
    }


def _django_overhead(route: str) -> tuple[float, float]:
    return (
        REGISTRY.get_sample_value("messaging_transactional_email_django_overhead_seconds_count", {"route": route}) or 0,
        REGISTRY.get_sample_value("messaging_transactional_email_django_overhead_seconds_sum", {"route": route}) or 0,
    )


WELCOME_DELIVERED = {
    "subject": "Welcome, Jane",
    "html": "<p>Hi Jane</p>",
    "text": "Hi Jane",
    "captureEngagement": True,
}


class CapturedEvents:
    def __init__(self, capture: MagicMock) -> None:
        self._events: list[dict[str, Any]] = []
        capture.side_effect = self._capture

    def _capture(self, **event: Any) -> str:
        self._events.append(event)
        return str(uuid4())

    def properties(self, event: str) -> list[dict[str, Any]]:
        return [captured["properties"] for captured in self._events if captured.get("event") == event]


@patch("products.messaging.backend.presentation.views.message_templates.posthoganalytics.capture")
@patch(
    "products.messaging.backend.presentation.views.message_templates.posthoganalytics.feature_enabled",
    return_value=True,
)
@patch("posthog.plugins.plugin_server_api.internal_requests.post")
class TestTransactionalEmail(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.sender = Integration.objects.create(
            team=self.team, kind="email", integration_id="hello@example.com", config={"verified": True}
        )
        set_default_email_sender_if_unset(self.team.id, self.sender.id)
        self.template = self._template()
        self.hog_flow_id = make_transactional(
            self.team.id, self.template.id, user_id=self.user.id, from_integration_id=None
        )
        self.url = f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/send/"
        self.send_email_url = f"/api/projects/{self.team.id}/messaging/send/email/"
        self.body: dict[str, Any] = {
            "to": "user@example.com",
            "identifiers": {"distinct_id": "user-1"},
            "message_data": {"link": "https://example.com/reset", "nickname": None},
        }

    def _template(self, content: dict | None = None) -> MessageTemplate:
        return MessageTemplate.objects.create(
            team=self.team,
            name="Password reset",
            content=content
            or {"email": {"subject": "Reset your password", "html": "<a href='{{ variables.link }}'>Reset</a>"}},
            type="email",
        )

    def _workflow(self, hog_flow_id) -> dict:
        response = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{hog_flow_id}")
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def _cdp_accepts(self, mock_post: MagicMock, invocation_id: str = "invocation-1") -> None:
        mock_post.return_value = MagicMock(status_code=202, json=lambda: {"invocation_id": invocation_id})

    def _send(self, client: APIClient, route: str, body: dict, **kwargs: Any) -> Any:
        if route == "send_email_form":
            form = {k: v for k, v in self._flat(body).items() if not isinstance(v, dict)}
            return client.post(self.send_email_url, form, format="multipart", **kwargs)
        if route in ("send_email", "send_email_key_scoped"):
            url = "/api/messaging/send/email/" if route == "send_email_key_scoped" else self.send_email_url
            return client.post(url, self._flat(body), format="json", **kwargs)
        if route == "send_email_nested":
            body = {**body, "template": {"id": str(self.template.id)}}
            return client.post(self.send_email_url, body, format="json", **kwargs)
        return client.post(self.url, body, format="json", **kwargs)

    def _flat(self, body: dict) -> dict:
        flat = {k: v for k, v in body.items() if k != "identifiers"}
        if "identifiers" in body:
            flat["distinct_id"] = body["identifiers"]["distinct_id"]
        return {**flat, "template_id": str(self.template.id)}

    def _send_with_scheduled_at(
        self,
        client: APIClient,
        route: str,
        scheduled_at: str | list[str] | None,
        without: tuple[str, ...] = (),
        key: str | None = None,
    ) -> Any:
        headers: dict[str, Any] = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        if route == "template_form":
            body = {"to": self.body["to"], "scheduled_at": scheduled_at}
            return client.post(self.url, body, format="multipart", **headers)
        if route == "send_email_list_value":
            body = {**self._flat(self.body), "scheduled_at": scheduled_at}
            return client.post(self.send_email_url, body, format="json", **headers)
        if route in ("code", "code_form", "code_key_scoped"):
            body = {k: v for k, v in self._code_send(scheduled_at=scheduled_at).items() if k not in without}
            url = "/api/messaging/send/email/" if route == "code_key_scoped" else self.send_email_url
            return client.post(url, body, format="multipart" if route == "code_form" else "json", **headers)
        body = {k: v for k, v in self.body.items() if k not in without}
        return self._send(client, route, {**body, "scheduled_at": scheduled_at}, **headers)

    def _psak_client(
        self,
        scopes: list[str],
        created_by: User | None = None,
        label: str = "transactional email",
        team: Team | None = None,
    ) -> APIClient:
        raw_token = generate_random_token_secret()
        ProjectSecretAPIKey.objects.create(
            team=team or self.team,
            label=label,
            secure_value=hash_key_value(raw_token),
            scopes=scopes,
            mask_value=f"{raw_token[:4]}...{raw_token[-4:]}",
            created_by=created_by,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")
        return client

    @parameterized.expand(
        [
            ("with_distinct_id", "template", {"identifiers": {"distinct_id": "user-1"}}, "user-1"),
            # Without a distinct_id the recipient's address is the person the send is tracked against.
            ("email_only", "template", {}, "user@example.com"),
            ("with_distinct_id_on_send_email", "send_email", {"distinct_id": "user-1"}, "user-1"),
            ("email_only_on_send_email", "send_email", {}, "user@example.com"),
            (
                "with_distinct_id_on_send_email_nested",
                "send_email_nested",
                {"identifiers": {"distinct_id": "user-1"}},
                "user-1",
            ),
            ("email_only_on_send_email_nested", "send_email_nested", {}, "user@example.com"),
        ]
    )
    def test_runs_the_templates_workflow_for_the_recipient(
        self, mock_post, _flag, capture, _name, route, recipient, expected_distinct_id
    ):
        self._cdp_accepts(mock_post)
        body = {**{k: v for k, v in self.body.items() if k != "identifiers"}, **recipient}
        client = self._psak_client(["hog_flow:write"])
        stages_before = _stage_counts()
        fallbacks_before = _sandbox_fallbacks("sandbox")

        response = self._send(client, route, body)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert _sandbox_fallbacks("sandbox") == fallbacks_before
        stages_after = _stage_counts()
        # The template route has no flag or scheduling check, so it never enters the feature_flag stage.
        assert {stage: stages_after[stage] - stages_before[stage] for stage in stages_after} == {
            **dict.fromkeys(stages_after, 1),
            **({"feature_flag": 0} if route == "template" else {}),
        }
        assert response.json() == {"message_id": "invocation-1", "replayed": False}
        assert capture.call_args.kwargs["properties"]["route"] == route.removesuffix("_nested")
        assert mock_post.call_args.args[0].endswith(
            f"/api/projects/{self.team.id}/hog_flows/{self.hog_flow_id}/transactional_email"
        )
        assert mock_post.call_args.kwargs["json"] == {
            "to": "user@example.com",
            "distinct_id": expected_distinct_id,
            "variables": {"link": "https://example.com/reset", "nickname": None},
        }

    def test_observes_django_overhead_excluding_cdp_call_time(self, mock_post, _flag, capture):
        now = 100.0

        def post_with_cdp_latency(*_args: Any, **_kwargs: Any) -> MagicMock:
            nonlocal now
            now += 0.250
            return MagicMock(status_code=202, json=lambda: {"invocation_id": "invocation-1"})

        def capture_with_django_latency(**kwargs: Any) -> None:
            nonlocal now
            if kwargs.get("event") == "transactional email api send":
                now += 0.015

        mock_post.side_effect = post_with_cdp_latency
        capture.side_effect = capture_with_django_latency
        client = self._psak_client(["hog_flow:write"])
        single_before = _django_overhead("single")
        batch_before = _django_overhead("batch")

        with patch("time.monotonic", side_effect=lambda: now):
            response = client.post(self.send_email_url, self._code_send(), format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        single_after = _django_overhead("single")
        assert single_after[0] == single_before[0] + 1
        assert single_after[1] - single_before[1] == pytest.approx(0.015, abs=1e-6)
        assert _django_overhead("batch") == batch_before

    def test_does_not_observe_django_overhead_when_rejected_before_cdp(self, _mock_post, _flag, _capture):
        client = self._psak_client(["hog_flow:write"])
        single_before = _django_overhead("single")

        rejected_response = client.post(self.send_email_url, {"to": "not-an-email"}, format="json")

        assert rejected_response.status_code == status.HTTP_400_BAD_REQUEST
        assert _django_overhead("single") == single_before

    @parameterized.expand([("send_email",), ("send_email_nested",)])
    def test_template_send_ignores_category(self, mock_post, _flag, _capture, route):
        body = {**{k: v for k, v in self.body.items() if k != "identifiers"}, "category": "newsletter"}

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._send(self._psak_client(["hog_flow:write"]), route, body)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert cdp.received == [
            {
                "to": "user@example.com",
                "distinct_id": "user@example.com",
                "variables": {"link": "https://example.com/reset", "nickname": None},
            }
        ]

    @parameterized.expand([("template",), ("send_email",)])
    def test_a_project_secret_api_key_send_reads_the_key_template_and_workflow_once(
        self, mock_post, _flag, _capture, route
    ):
        self._cdp_accepts(mock_post)
        client = self._psak_client(["hog_flow:write"])
        # The first send also records when the key was last used.
        assert self._send(client, route, self.body).status_code == status.HTTP_202_ACCEPTED

        # The key with its team and organization, the template, and the template's workflow.
        with self.assertNumQueries(3):
            response = self._send(client, route, self.body)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()

    def test_passes_the_idempotency_key_to_the_pipeline_and_reports_a_replay(self, mock_post, _flag, capture):
        mock_post.return_value = MagicMock(
            status_code=202, json=lambda: {"invocation_id": "first-send", "replayed": True}
        )

        response = self.client.post(self.url, self.body, format="json", headers={"Idempotency-Key": "reset:user-1:42"})

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert response.json() == {"message_id": "first-send", "replayed": True}
        assert mock_post.call_args.kwargs["json"]["idempotency_key"] == "reset:user-1:42"
        assert capture.call_args.kwargs["properties"]["outcome"] == "replayed"
        assert capture.call_args.kwargs["properties"]["has_idempotency_key"] is True

    @parameterized.expand(
        [
            ("send_with_write_scope", "post", "send/", ["hog_flow:write"], status.HTTP_202_ACCEPTED),
            ("send_with_read_scope", "post", "send/", ["hog_flow:read"], status.HTTP_403_FORBIDDEN),
            ("send_with_preference_scope", "post", "send/", ["messaging_preference:write"], status.HTTP_403_FORBIDDEN),
            ("send_with_send_scope", "post", "send/", ["transactional_email:write"], status.HTTP_202_ACCEPTED),
            ("send_with_status_scope", "post", "send/", ["transactional_email:read"], status.HTTP_403_FORBIDDEN),
            ("send_email_with_write_scope", "post", "send_email", ["hog_flow:write"], status.HTTP_202_ACCEPTED),
            ("send_email_with_read_scope", "post", "send_email", ["hog_flow:read"], status.HTTP_403_FORBIDDEN),
            (
                "send_email_with_preference_scope",
                "post",
                "send_email",
                ["messaging_preference:write"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "send_email_with_send_scope",
                "post",
                "send_email",
                ["transactional_email:write"],
                status.HTTP_202_ACCEPTED,
            ),
            (
                "send_email_with_status_scope",
                "post",
                "send_email",
                ["transactional_email:read"],
                status.HTTP_403_FORBIDDEN,
            ),
            ("retrieve_is_not_a_psak_action", "get", "", ["hog_flow:write"], status.HTTP_403_FORBIDDEN),
            (
                "make_transactional_is_not_a_psak_action",
                "post",
                "make_transactional/",
                ["hog_flow:write"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "make_transactional_is_not_a_psak_action_with_send_scope",
                "post",
                "make_transactional/",
                ["transactional_email:write"],
                status.HTTP_403_FORBIDDEN,
            ),
        ]
    )
    def test_project_secret_api_key_can_only_send(
        self, mock_post, _flag, _capture, _name, method, suffix, scopes, expected_status
    ):
        self._cdp_accepts(mock_post)
        if suffix == "send_email":
            url, body = self.send_email_url, self._flat(self.body)
        elif suffix == "code_send":
            url, body = self.send_email_url, self._code_send()
        else:
            url, body = f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/{suffix}", self.body

        response = getattr(self._psak_client(scopes), method)(url, body if method == "post" else None, format="json")

        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("send_scope", "template", ["transactional_email:write"], "transactional_email"),
            ("workflow_scope", "template", ["hog_flow:write"], "hog_flow"),
            (
                "both_scopes",
                "template",
                ["hog_flow:write", "transactional_email:write"],
                "transactional_email",
            ),
        ]
    )
    def test_records_the_scope_that_authorized_the_send(
        self, mock_post, _flag, capture, _name, route, scopes, expected_authorized_by
    ):
        self._cdp_accepts(mock_post)

        response = self._send(self._psak_client(scopes), route, self.body)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert capture.call_args.kwargs["properties"]["authorized_by"] == expected_authorized_by

    @parameterized.expand(
        [
            ("send_scope", ["transactional_email:write"], status.HTTP_200_OK, False),
            ("workflow_scope", ["hog_flow:write"], status.HTTP_200_OK, True),
            ("send_and_workflow_read_scopes", ["transactional_email:write", "hog_flow:read"], status.HTTP_200_OK, True),
            ("status_scope", ["transactional_email:read"], status.HTTP_403_FORBIDDEN, False),
        ]
    )
    def test_making_a_template_transactional_needs_the_send_scope(
        self, _mock_post, _flag, _capture, _name, scopes, expected_status, returns_content
    ):
        template = self._template()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(scopes)}")

        response = client.post(
            f"/api/projects/{self.team.id}/messaging_templates/{template.id}/make_transactional/", {}, format="json"
        )

        assert response.status_code == expected_status, response.json()
        template.refresh_from_db()
        assert (template.transactional_hog_flow_id is not None) == (expected_status == status.HTTP_200_OK)
        if expected_status == status.HTTP_200_OK:
            body = response.json()
            assert body["transactional_hog_flow_id"] == str(template.transactional_hog_flow_id)
            assert ("content" in body, "draft_content" in body) == (returns_content, returns_content)

    @parameterized.expand(
        [
            (
                "integration_header",
                "send_email",
                {},
                {"X-PostHog-Integration": "django-anymail/13.1"},
                202,
                {"client": "django-anymail", "source": "api"},
            ),
            (
                "user_agent",
                "send_email",
                {},
                {"User-Agent": "PostHog-Node/5.9.1 (node v22)", "X-PostHog-Migrated-From": "resend"},
                202,
                {"client": "posthog-node", "source": "api", "migrated_from": "resend"},
            ),
            (
                "header_over_user_agent",
                "send_email",
                {},
                {"X-PostHog-Integration": "nodemailer/5.9.1", "User-Agent": "posthog-node/5.9.1"},
                202,
                {"client": "nodemailer", "source": "api"},
            ),
            ("neither", "send_email", {}, {}, 202, {"client": "unknown", "source": "api"}),
            (
                "malformed_header",
                "send_email",
                {},
                {"X-PostHog-Integration": "Laravel 1.4", "User-Agent": "posthog-laravel/1.4.0"},
                202,
                {"client": "posthog-laravel", "source": "api"},
            ),
            (
                "template_route",
                "template",
                {},
                {"X-PostHog-Integration": "symfony-mailer/7.3.0"},
                202,
                {"client": "symfony-mailer", "source": "api", "sender_kind": "own_domain"},
            ),
            (
                "refused_send",
                "send_email",
                {"to": "not-an-address"},
                {"X-PostHog-Integration": "django-anymail/13.1"},
                400,
                {"client": "django-anymail", "source": "api"},
            ),
            (
                "mcp_tool_call",
                "send_email",
                {},
                {
                    "User-Agent": "posthog/mcp-server; version: 1.0.0",
                    "X-PostHog-Client": "mcp",
                    "X-PostHog-Mcp-Client-Name": "Example Agent",
                    "X-PostHog-Mcp-Client-Version": "2.1.0",
                    "x-posthog-intent": "Send the password reset link to someone@example.com",
                },
                202,
                {
                    "client": "posthog",
                    "source": "mcp",
                    "mcp_client_name": "Example Agent",
                    "mcp_client_version": "2.1.0",
                    "mcp_intent": None,
                },
            ),
            (
                "personal_api_key_sender",
                "send_email",
                {},
                {"User-Agent": "PostHog-Node/5.9.1 (node v22)"},
                202,
                {"client": "posthog-node", "source": "api", "auth_method": "user", "$set": None, "$set_once": None},
                "personal_api_key",
            ),
        ]
    )
    def test_records_the_client_and_surface_that_made_the_send(
        self,
        mock_post,
        _flag,
        capture,
        _name,
        route,
        extra_body,
        headers,
        expected_status,
        expected,
        sender="project_secret_api_key",
    ):
        pipeline, analytics = FakeCdpApi(), FakeAnalytics()
        mock_post.side_effect, capture.side_effect = pipeline.post, analytics.capture
        if sender == "personal_api_key":
            client = APIClient()
            client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(['transactional_email:write'])}"
            )
        else:
            client = self._psak_client(["transactional_email:write"])

        response = self._send(client, route, {**self.body, **extra_body}, headers=headers)

        assert response.status_code == expected_status, response.json()
        assert [
            {key: event.get(key) for key in expected}
            for event in analytics.properties_of("transactional email api send")
        ] == [expected]

    def test_a_personal_api_key_with_the_send_scope_cannot_change_the_template(self, mock_post, _flag, _capture):
        self._cdp_accepts(mock_post)
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(['transactional_email:write'])}"
        )
        template_url = f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/"

        send = client.post(self.url, self.body, format="json")
        edit = client.patch(template_url, {"name": "Renamed"}, format="json")

        assert send.status_code == status.HTTP_202_ACCEPTED, send.json()
        assert edit.status_code == status.HTTP_403_FORBIDDEN, edit.json()

    @parameterized.expand(
        [
            ("not_transactional", "template_not_transactional"),
            ("workflow_archived", "transactional_email_paused"),
            ("category_turned_marketing", "marketing_template"),
            ("liquid_in_recipient", "invalid_recipient"),
            ("idempotency_key_with_spaces", "invalid_idempotency_key"),
            ("idempotency_key_too_long", "invalid_idempotency_key"),
        ]
    )
    def test_rejects_a_send_it_cannot_make(self, mock_post, _flag, _capture, case, expected_code):
        url, body, headers = self.url, dict(self.body), {}
        if case == "not_transactional":
            url = f"/api/projects/{self.team.id}/messaging_templates/{self._template().id}/send/"
        elif case == "workflow_archived":
            archived = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{self.hog_flow_id}", {"status": "archived"}
            )
            assert archived.status_code == status.HTTP_200_OK, archived.json()
        elif case == "category_turned_marketing":
            category = MessageCategory.objects.create(
                team=self.team, key="account", name="Account", category_type=MessageCategoryType.TRANSACTIONAL
            )
            MessageTemplate.objects.filter(id=self.template.id).update(message_category=category)
            MessageCategory.objects.filter(id=category.id).update(category_type=MessageCategoryType.MARKETING)
        elif case == "liquid_in_recipient":
            body["to"] = "{{person.properties.email}}@example.com"
        elif case == "idempotency_key_with_spaces":
            headers["Idempotency-Key"] = "reset user 1"
        elif case == "idempotency_key_too_long":
            headers["Idempotency-Key"] = "k" * 256

        response = self.client.post(url, body, format="json", headers=headers)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == expected_code
        assert response.json()["type"] == "invalid_request"
        mock_post.assert_not_called()

    @parameterized.expand(
        [
            ("template_send_to_a_disabled_workflow", "template", "disable", "transactional_email_paused", True),
            ("code_send_to_a_disabled_workflow", "code", "disable", "transactional_email_paused", True),
            ("code_send_from_an_unverified_domain", "code", "unverified_from", "sender_not_verified", True),
            ("template_send_to_a_deleted_workflow", "template", "delete", "transactional_email_paused", False),
            (
                "code_send_from_an_unverified_domain_under_a_key_an_earlier_code_send_registered",
                "known_code_key",
                "unverified_from",
                "sender_not_verified",
                True,
            ),
            (
                "code_send_from_an_unverified_domain_under_a_new_key",
                "new_key",
                "unverified_from",
                "sender_not_verified",
                False,
            ),
            (
                "code_send_from_an_unverified_domain_under_a_push_templates_key",
                "code",
                "unverified_from_push_key",
                "sender_not_verified",
                False,
            ),
        ]
    )
    def test_a_refused_send_shows_in_the_log_only_under_a_workflow_that_exists(
        self, mock_post, _flag, _capture, _name, form, refusal, expected_code, logged
    ):
        MessageTemplate.objects.filter(id=self.template.id).update(key="password-reset")
        if refusal == "disable":
            HogFlow.objects.filter(team=self.team, id=self.hog_flow_id).update(status="draft")
        elif refusal == "delete":
            HogFlow.objects.filter(team=self.team, id=self.hog_flow_id).delete()
        elif refusal == "unverified_from_push_key":
            MessageTemplate.objects.filter(id=self.template.id).update(type="push")
        if form == "known_code_key":
            TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).create(
                team=self.team, key="welcome", hog_flow_id=self.hog_flow_id
            )
        fields = {"from": "security@example.org"} if refusal.startswith("unverified_from") else {}
        if form == "template":
            client, url, body = self.client, self.url, self.body
        else:
            key = "password-reset" if form == "code" else "welcome"
            client = self._psak_client(["hog_flow:write"])
            url, body = self.send_email_url, self._code_send(template_key=key, **fields)
        messages: list[tuple[bytes | None, list[dict[str, Any]]]] = []
        refused_at = datetime(2026, 1, 3, 10, 0, 0, 123000, tzinfo=UTC)

        with (
            patch.object(
                KafkaProducerForTests,
                "produce",
                lambda _producer, topic, value, key=None, **_kwargs: (
                    messages.append((key, [json.loads(row) for row in value.splitlines()]))
                    if topic == KAFKA_EMAIL_STATUS
                    else None
                ),
            ),
            time_machine.travel(refused_at, tick=False),
        ):
            response = client.post(url, body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == expected_code
        mock_post.assert_not_called()
        if not logged:
            assert messages == []
            return
        message_id = messages[0][1][0]["message_id"]
        assert int(message_id.replace("-", "")[:12], 16) == int(refused_at.timestamp() * 1000)
        assert messages == [
            (
                message_id.encode(),
                [
                    {
                        "team_id": self.team.id,
                        "message_id": message_id,
                        "status": status_name,
                        "version": str(rank * 2**48 + int(refused_at.timestamp() * 1000)),
                        "created_at": "2026-01-03 10:00:00.123000",
                        "status_at": "2026-01-03 10:00:00.123000",
                        "reason": reason,
                        "recipient": "user@example.com",
                        "function_id": str(self.hog_flow_id),
                        "sending_domain": "",
                    }
                    for status_name, rank, reason in (("failed", 2, expected_code), ("queued", 0, ""))
                ],
            )
        ]

    @parameterized.expand([("kafka_refuses_the_rows",), ("workflow_lookup_fails",)])
    def test_a_refused_send_answers_as_before_whatever_happens_to_its_log_rows(self, mock_post, _flag, _capture, fault):
        MessageTemplate.objects.filter(id=self.template.id).update(key="password-reset")
        rows: list[dict[str, Any]] = []

        def take_rows(_producer: KafkaProducerForTests, topic: str, value: bytes, **_kwargs: object) -> None:
            if topic != KAFKA_EMAIL_STATUS:
                return
            if fault == "kafka_refuses_the_rows":
                raise BufferError("Local: Queue full")
            rows.extend(json.loads(row) for row in value.splitlines())

        with (
            patch.object(KafkaProducerForTests, "produce", take_rows),
            patch(
                "products.messaging.backend.services.transactional_email.get_workflow_summary",
                side_effect=OperationalError("canceling statement due to statement timeout"),
            )
            if fault == "workflow_lookup_fails"
            else nullcontext(),
        ):
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url,
                self._code_send(template_key="password-reset", **{"from": "security@example.org"}),
                format="json",
            )

        assert (response.status_code, response.json()["code"]) == (400, "sender_not_verified")
        assert rows == []

    @parameterized.expand(
        [
            ("timeout", requests.ReadTimeout(), "timeout", None),
            ("connect_timeout", requests.ConnectTimeout(), "timeout", None),
            ("connection_error", requests.ConnectionError(), "connection_error", None),
            ("cdp_api_error", MagicMock(status_code=500, json=dict), "5xx", None),
            (
                "intake_unavailable",
                MagicMock(status_code=503, json=lambda: {"error": "intake_unavailable"}),
                "5xx",
                "intake_unavailable",
            ),
            (
                "workflow_not_found",
                MagicMock(status_code=404, json=lambda: {"error": "Workflow not found"}),
                "4xx",
                "Workflow not found",
            ),
        ]
    )
    def test_a_send_the_pipeline_does_not_confirm_is_unavailable(
        self, mock_post, _flag, _capture, _name, outcome, expected_result, expected_refusal_code
    ):
        if isinstance(outcome, Exception):
            mock_post.side_effect = outcome
        else:
            mock_post.return_value = outcome
        metric = "messaging_transactional_email_cdp_requests_total"
        before = REGISTRY.get_sample_value(metric, {"result": expected_result}) or 0

        with capture_logs() as logs:
            response = self.client.post(self.url, self.body, format="json")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "delivery_unavailable"
        assert REGISTRY.get_sample_value(metric, {"result": expected_result}) == before + 1
        if not isinstance(outcome, Exception):
            rejected = [log for log in logs if log["event"] == "transactional_email_queue_rejected"]
            assert [log["refusal_code"] for log in rejected] == [expected_refusal_code]

    @parameterized.expand(
        [
            ("update", "", {"name": "Reset"}),
            (
                "design",
                "design/",
                {"operations": [{"op": "update_content", "id": "txt1", "patch": {"values": {"text": "<p>New</p>"}}}]},
            ),
        ]
    )
    @patch(
        "products.messaging.backend.presentation.views.message_templates.render_design_html",
        return_value="<p>New</p>",
    )
    def test_a_deleted_workflow_unlinks_the_template_until_it_is_made_transactional_again(
        self, _name, suffix, body, _render, mock_post, _flag, _capture
    ):
        design = {
            "body": {
                "id": "body1",
                "rows": [
                    {
                        "id": "row1",
                        "cells": [1],
                        "columns": [
                            {
                                "id": "col1",
                                "contents": [{"id": "txt1", "type": "text", "values": {"text": "<p>Old</p>"}}],
                                "values": {},
                            }
                        ],
                        "values": {},
                    }
                ],
                "values": {},
            }
        }
        MessageTemplate.objects.filter(id=self.template.id).update(
            content={"email": {**self.template.content["email"], "design": design}}
        )
        deleted = self.client.delete(f"/api/projects/{self.team.id}/hog_flows/{self.hog_flow_id}")
        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        template_url = f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/"

        edited = self.client.patch(f"{template_url}{suffix}", body, format="json")
        remade = self.client.post(f"{template_url}make_transactional/", {}, format="json")

        assert edited.status_code == status.HTTP_200_OK, edited.json()
        assert edited.json()["transactional_hog_flow_id"] is None
        assert remade.json()["transactional_hog_flow_id"] not in (None, str(self.hog_flow_id))

    @parameterized.expand(
        [
            ("quota_limited", 429, 429, "quota_limited"),
            ("idempotency_key_in_flight", 409, 409, "idempotency_key_in_flight"),
            ("idempotency_key_reused", 422, 422, "idempotency_key_reused"),
            ("sending_suspended", 422, 422, "sending_suspended"),
            ("sending_paused", 422, 422, "sending_paused"),
            ("recipient_suppressed", 422, 422, "recipient_suppressed"),
            ("recipient_unreachable", 422, 422, "recipient_unreachable"),
            ("not_sendable", 400, 400, "transactional_email_paused"),
            ("invalid_request", 400, 400, "invalid_request"),
            ("a 400 without a known code", 400, 400, "invalid_request"),
            ("Request entity too large", 413, 400, "content_too_large"),
            ("sandbox_recipient_not_member", 422, 422, "sandbox_recipient_not_member"),
            ("sandbox_fields_unsupported", 400, 400, "sandbox_fields_unsupported"),
            ("sandbox_sender_unavailable", 403, 403, "sandbox_sender_unavailable"),
            ("message_too_large", 413, 400, "content_too_large"),
        ]
    )
    def test_reports_a_send_the_pipeline_refuses(
        self, mock_post, _flag, _capture, pipeline_code, pipeline_status, expected_status, expected_code
    ):
        mock_post.return_value = MagicMock(status_code=pipeline_status, json=lambda: {"error": pipeline_code})
        refusals_before = _sandbox_fallbacks("recipient_not_member")

        response = self.client.post(self.url, self.body, format="json", headers={"Idempotency-Key": "key-1"})

        assert response.status_code == expected_status
        assert _sandbox_fallbacks("recipient_not_member") == refusals_before
        assert response.json()["code"] == expected_code
        setup_url = f"{settings.SITE_URL}/project/{self.team.id}/workflows/channels/email/new"
        assert (setup_url in response.json()["detail"]) == pipeline_code.startswith("sandbox_")
        assert ("PostHog test sender" in response.json()["detail"]) == pipeline_code.startswith("sandbox_")

    @parameterized.expand(
        [
            (
                "suppressed",
                422,
                "recipient_suppressed",
                None,
                ("/project/{team}/transactional/suppression",),
                "https://posthog.com/docs/workflows/email/suppression",
                (),
            ),
            (
                "unreachable",
                422,
                "recipient_unreachable",
                None,
                (),
                "https://posthog.com/docs/workflows/transactional/retries-and-errors#what-to-retry",
                ("an address at another domain",),
            ),
            (
                "workflow_refused_in_the_pipeline",
                400,
                "transactional_email_paused",
                None,
                ("/project/{team}/workflows/{flow}/workflow",),
                "https://posthog.com/docs/workflows/transactional/retries-and-errors#what-to-retry",
                ("starts from the API trigger", "template transactional again"),
            ),
            (
                "workflow_archived",
                400,
                "transactional_email_paused",
                None,
                ("/project/{team}/workflows/{flow}/workflow",),
                "https://posthog.com/docs/workflows/transactional/retries-and-errors#what-to-retry",
                (),
            ),
            (
                "workflow_deleted",
                400,
                "transactional_email_paused",
                None,
                (),
                "https://posthog.com/docs/workflows/transactional/templates#use-an-existing-template",
                (),
            ),
            (
                "no_verified_sender",
                400,
                "sender_not_verified",
                None,
                ("/project/{team}/workflows/channels/email/new",),
                "https://posthog.com/docs/workflows/domain",
                (),
            ),
            (
                "from_an_unverified_domain",
                400,
                "sender_not_verified",
                "from",
                ("/project/{team}/workflows/channels/email/new",),
                "https://posthog.com/docs/workflows/domain",
                (),
            ),
            (
                "sandbox_recipient_not_member",
                422,
                "sandbox_recipient_not_member",
                None,
                ("/project/{team}/workflows/channels/email/new", "/project/{team}/settings/organization-members"),
                "https://posthog.com/docs/workflows/email/test-sender",
                (),
            ),
        ]
    )
    def test_a_refusal_says_why_and_where_to_fix_it(
        self, mock_post, flag, _capture, case, expected_status, expected_code, expected_attr, pages, docs_url, steps
    ):
        pipeline_refusals = {
            "suppressed": (422, "recipient_suppressed"),
            "unreachable": (422, "recipient_unreachable"),
            "workflow_refused_in_the_pipeline": (400, "not_sendable"),
            "sandbox_recipient_not_member": (422, "sandbox_recipient_not_member"),
        }
        if case in pipeline_refusals:
            pipeline_status, pipeline_code = pipeline_refusals[case]
            mock_post.return_value = MagicMock(status_code=pipeline_status, json=lambda: {"error": pipeline_code})
        if case == "workflow_archived":
            archived = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{self.hog_flow_id}", {"status": "archived"}
            )
            assert archived.status_code == status.HTTP_200_OK, archived.json()
        elif case == "workflow_deleted":
            HogFlow.objects.filter(team=self.team, id=self.hog_flow_id).delete()
        elif case == "no_verified_sender":
            self._without_a_verified_sender(unverified_sender=False)
            flag.side_effect = lambda key, *args, **kwargs: key != SANDBOX_SENDER_FLAG
        elif case == "sandbox_recipient_not_member":
            self._without_a_verified_sender(unverified_sender=False)

        if expected_code in ("sender_not_verified", "sandbox_recipient_not_member"):
            fields = {"from": "security@example.org"} if expected_attr == "from" else {}
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(**fields), format="json"
            )
        else:
            response = self.client.post(self.url, self.body, format="json")

        body = response.json()
        assert (response.status_code, body["code"], body["attr"]) == (expected_status, expected_code, expected_attr)
        assert body["why"]
        for page in pages:
            assert f"{settings.SITE_URL}{page.format(team=self.team.id, flow=self.hog_flow_id)}" in body["fix"]
        for step in steps:
            assert step in body["fix"]
        assert body["docs_url"] == docs_url

    @parameterized.expand(
        [
            ("unknown_template", lambda test: str(uuid4()), status.HTTP_404_NOT_FOUND),
            (
                "another_projects_template",
                lambda test: str(test._other_team_template().id),
                status.HTTP_404_NOT_FOUND,
            ),
            ("no_template", lambda test: None, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_send_email_sends_only_a_template_of_this_project(
        self, mock_post, _flag, _capture, _name, template, expected_status
    ):
        self._cdp_accepts(mock_post)
        ref = template(self)
        body = {**self.body, "template_id": ref} if ref else self.body

        response = self._psak_client(["hog_flow:write"]).post(self.send_email_url, body, format="json")

        assert response.status_code == expected_status, response.json()
        mock_post.assert_not_called()

    def _code_send(self, **fields: Any) -> dict[str, Any]:
        return {
            "to": "user@example.com",
            "distinct_id": "user-1",
            "template_key": "welcome",
            "subject": "Welcome, Jane",
            "html": "<p>Hi Jane</p>",
            **fields,
        }

    @parameterized.expand([("new_key", "welcome"), ("key_that_names_a_template", "password-reset")])
    def test_a_code_send_goes_out_as_is_under_the_keys_workflow(self, mock_post, _flag, capture, _name, key):
        MessageTemplate.objects.filter(id=self.template.id).update(key="password-reset")
        self._cdp_accepts(mock_post)
        templates_before = MessageTemplate.objects.filter(team=self.team).count()
        psak = self._psak_client(["hog_flow:write"])

        first = psak.post(self.send_email_url, self._code_send(template_key=key), format="json")
        second = psak.post(self.send_email_url, self._code_send(template_key=key, subject="Again"), format="json")

        assert first.status_code == status.HTTP_202_ACCEPTED, first.json()
        assert first.json() == {"message_id": "invocation-1", "replayed": False}
        assert second.status_code == status.HTTP_202_ACCEPTED, second.json()
        first_url, second_url = (call.args[0] for call in mock_post.call_args_list)
        assert first_url == second_url
        assert first_url.endswith("/transactional_email/send")
        hog_flow_id = first_url.split("/hog_flows/")[1].split("/")[0]
        if key == "password-reset":
            assert hog_flow_id == str(self.hog_flow_id)
        else:
            assert TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).get(
                key=key
            ).hog_flow_id == UUID(hog_flow_id)
            listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows/").json()["results"]
            assert hog_flow_id not in {workflow["id"] for workflow in listed}
        email_step = HogFlow.objects.get(team=self.team, id=hog_flow_id).actions[1]["config"]
        assert (email_step["sensitive"], email_step.get("template_key")) == (
            (True, "welcome") if key == "welcome" else (False, None)
        )
        assert json.loads(mock_post.call_args_list[0].kwargs["data"]) == {
            "to": "user@example.com",
            "distinct_id": "user-1",
            "variables": {},
            "send": {
                "content": {"subject": "Welcome, Jane", "html": "<p>Hi Jane</p>", "text": "Hi Jane"},
                "from": {"integrationId": self.sender.id},
                "tracking": {"captureEngagement": True},
            },
        }
        assert MessageTemplate.objects.filter(team=self.team).count() == templates_before
        assert self._sandbox_senders() == []
        reported = capture.call_args.kwargs["properties"]
        assert (reported["route"], reported["addressed_by"], reported["outcome"]) == (
            "send_email",
            "template_key",
            "queued",
        )

    @parameterized.expand(
        [
            ("queued", None, True),
            ("queue_unavailable", ConnectionError("broker unreachable"), True),
            ("detection_off", None, False),
        ]
    )
    def test_a_new_keys_first_send_queues_source_detection_after_commit(
        self, mock_post, flag, _capture, _name, queue_error, detection_on
    ):
        flag.side_effect = lambda key, *_, **__: detection_on or key != SOURCE_DETECTION_FLAG
        self._cdp_accepts(mock_post)
        psak = self._psak_client(["hog_flow:write"])

        def detection_checks() -> list[_Call]:
            return [check for check in flag.call_args_list if check.args[0] == SOURCE_DETECTION_FLAG]

        with patch.object(detect_code_email_source_task, "apply_async", side_effect=queue_error) as queue:
            with self.captureOnCommitCallbacks(execute=True):
                first = psak.post(self.send_email_url, self._code_send(), format="json")
                assert queue.call_count == 0
                assert detection_checks() == []
            with self.captureOnCommitCallbacks(execute=True):
                second = psak.post(self.send_email_url, self._code_send(), format="json")

        assert first.status_code == second.status_code == status.HTTP_202_ACCEPTED, first.json()
        assert [check.kwargs["only_evaluate_locally"] for check in detection_checks()] == [True]
        key = TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).get(key="welcome")
        assert queue.call_args_list == ([call(args=(self.team.id, str(key.id)), retry=False)] if detection_on else [])

    @parameterized.expand(
        [
            ("project_path", "/api/projects/{team_id}/messaging/send/email/"),
            ("key_scoped_path", "/api/messaging/send/email/"),
        ]
    )
    def test_each_environment_of_a_project_keeps_its_own_workflow_for_a_key(
        self, mock_post, _flag, _capture, _name, path
    ):
        self._cdp_accepts(mock_post)
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        env_sender = Integration.objects.create(
            team=env, kind="email", integration_id="hello@example.com", config={"verified": True}
        )
        set_default_email_sender_if_unset(env.id, env_sender.id)
        clients = {
            self.team.id: self._psak_client(["hog_flow:write"]),
            env.id: self._psak_client(["hog_flow:write"], team=env),
        }

        for team_id in (self.team.id, env.id, self.team.id, env.id):
            response = clients[team_id].post(path.format(team_id=team_id), self._code_send(), format="json")
            assert response.status_code == status.HTTP_202_ACCEPTED, response.json()

        workflow_ids = [call.args[0].split("/hog_flows/")[1].split("/")[0] for call in mock_post.call_args_list]
        assert workflow_ids[0] == workflow_ids[2]
        assert workflow_ids[1] == workflow_ids[3]
        assert workflow_ids[0] != workflow_ids[1]

    @parameterized.expand(
        [
            ("send_session", "post", "/api/messaging/send/email/", "session"),
            ("send_personal_api_key", "post", "/api/messaging/send/email/", "personal_api_key"),
            ("uploads_session", "post", "/api/messaging/attachments/uploads/", "session"),
            ("status_session", "get", "/api/messaging/emails/0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b/", "session"),
            ("preferences_session", "post", "/api/messaging/preferences/", "session"),
        ]
    )
    def test_key_scoped_routes_refuse_credentials_that_name_no_project(
        self, mock_post, _flag, _capture, _name, method, route, credential
    ):
        client = self._sender_client("personal_api_key") if credential == "personal_api_key" else APIClient()
        if credential == "session":
            client.force_login(self.user)

        response = getattr(client, method)(route, self._code_send(), format="json")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @parameterized.expand(
        [
            ("lowest_tier", 0, False, None, "secret_key", status.HTTP_429_TOO_MANY_REQUESTS),
            ("top_tier", 7, False, None, "secret_key", status.HTTP_202_ACCEPTED),
            ("lowest_tier_on_the_bypass_list", 0, True, None, "secret_key", status.HTTP_202_ACCEPTED),
            ("top_tier_while_the_cache_is_down", 7, False, "cache_down", "secret_key", status.HTTP_202_ACCEPTED),
            (
                "lowest_tier_while_the_tier_lookup_fails",
                0,
                False,
                "lookup_fails",
                "secret_key",
                status.HTTP_202_ACCEPTED,
            ),
            ("lowest_tier_signed_in_to_the_app", 0, False, None, "session", status.HTTP_202_ACCEPTED),
            ("lowest_tier_with_an_oauth_token", 0, False, None, "oauth", status.HTTP_429_TOO_MANY_REQUESTS),
        ]
    )
    def test_a_send_past_the_floor_is_refused_unless_the_tier_allows_more(
        self, mock_post, _flag, _capture, _name, tier, bypass, fault, credential, third_status
    ):
        self._cdp_accepts(mock_post)
        client = self.client if credential == "session" else self._sender_client(credential)
        TeamWorkflowsConfig.objects.update_or_create(team_id=self.team.id, defaults={"email_sending_tier": tier})
        route = get_route_from_path(self.url)
        refusals = {"team_id": str(self.team.id), "scope": "transactional_email_send", "path": route, "route": route}
        refused_before = REGISTRY.get_sample_value("rate_limit_exceeded_total", refusals) or 0
        with (
            override_settings(WORKFLOWS_EMAIL_TIER_MODE="enforce"),
            override_instance_config("RATE_LIMIT_ENABLED", True),
            override_instance_config("RATE_LIMITING_ALLOW_LIST_TEAMS", str(self.team.id) if bypass else ""),
            patch.object(message_templates, "TRANSACTIONAL_EMAIL_SEND_FLOOR", Budget(burst=2, per_hour=2)),
            patch.object(message_templates.cache, "get", side_effect=ConnectionError)
            if fault == "cache_down"
            else nullcontext(),
            patch(
                "products.workflows.backend.utils.email_sending_tiers._resolve_team_email_sending_tier",
                side_effect=OperationalError,
            )
            if fault == "lookup_fails"
            else nullcontext(),
        ):
            is_rate_limit_enabled.cache_clear()
            get_team_allow_list.cache_clear()
            self.addCleanup(is_rate_limit_enabled.cache_clear)
            self.addCleanup(get_team_allow_list.cache_clear)
            statuses = [self._send(client, "template", self.body).status_code for _ in range(3)]

        assert statuses == [status.HTTP_202_ACCEPTED, status.HTTP_202_ACCEPTED, third_status]
        refused = (REGISTRY.get_sample_value("rate_limit_exceeded_total", refusals) or 0) - refused_before
        assert refused == (1 if third_status == status.HTTP_429_TOO_MANY_REQUESTS else 0)

    def test_a_known_key_keeps_sending_at_the_key_limit_while_a_new_key_is_refused(self, mock_post, _flag, capture):
        self._cdp_accepts(mock_post)
        psak = self._psak_client(["hog_flow:write"])
        with patch.object(transactional_email, "TRANSACTIONAL_EMAIL_KEY_LIMIT", 1):
            first = psak.post(self.send_email_url, self._code_send(template_key="welcome"), format="json")
            deleted_workflow_id = (
                TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).get(key="welcome").hog_flow_id
            )
            HogFlow.objects.filter(team=self.team, id=deleted_workflow_id).delete()

            second = psak.post(self.send_email_url, self._code_send(template_key="welcome"), format="json")
            new_key = psak.post(self.send_email_url, self._code_send(template_key="receipt"), format="json")

        assert first.status_code == second.status_code == status.HTTP_202_ACCEPTED, second.json()
        new_workflow_id = (
            TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).get(key="welcome").hog_flow_id
        )
        assert new_workflow_id != deleted_workflow_id
        assert f"/hog_flows/{new_workflow_id}/" in mock_post.call_args_list[1].args[0]
        assert new_key.status_code == status.HTTP_400_BAD_REQUEST, new_key.json()
        assert new_key.json()["code"] == "too_many_keys"
        assert capture.call_args.kwargs["properties"]["error_code"] == "too_many_keys"
        assert mock_post.call_count == 2
        assert not TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).filter(key="receipt").exists()
        assert not HogFlow.objects.filter(team=self.team, name="receipt").exists()

    @parameterized.expand(
        [
            (
                "sender_and_reply_to",
                {"text": "Hi", "from": "Example <security@example.com>", "reply_to": ["help@example.com"]},
                {
                    **WELCOME_DELIVERED,
                    "text": "Hi",
                    "from": {"email": "security@example.com", "name": "Example"},
                    "replyTo": ["help@example.com"],
                },
            ),
            (
                "without_engagement_capture",
                {"capture_engagement": False},
                {**WELCOME_DELIVERED, "captureEngagement": False},
            ),
            (
                "text_only",
                {"html": "", "text": "Hi"},
                {"subject": "Welcome, Jane", "text": "Hi", "captureEngagement": True},
            ),
            ("null_copies_and_attachments", {"cc": None, "bcc": None, "attachments": None}, WELCOME_DELIVERED),
            (
                "custom_headers",
                {"headers": {"X-Entity-Ref-ID": "order-1", "List-Id": "<orders.example.com>"}},
                {**WELCOME_DELIVERED, "headers": {"X-Entity-Ref-ID": "order-1", "List-Id": "<orders.example.com>"}},
            ),
            (
                "tags",
                {"tags": {"plan": "pro", "Plan": "trial", "flow": "order-shipped"}},
                {**WELCOME_DELIVERED, "tags": {"plan": "pro", "Plan": "trial", "flow": "order-shipped"}},
            ),
            ("key_of_256_characters", {"template_key": "k" * 256}, WELCOME_DELIVERED),
            (
                "cc_and_bcc",
                {"cc": "copy@example.com", "bcc": ["audit@example.com", "archive@example.com"]},
                {**WELCOME_DELIVERED, "cc": ["copy@example.com"], "bcc": ["audit@example.com", "archive@example.com"]},
            ),
            (
                "uploaded_attachments",
                {
                    "attachments": [
                        {"sha256": CSV, "filename": "a.csv", "content_type": "text/csv", "content_id": "a"},
                        {"sha256": NOTES, "filename": "notes.txt"},
                    ]
                },
                {
                    **WELCOME_DELIVERED,
                    "attachments": [
                        {"sha256": CSV, "filename": "a.csv", "content_type": "text/csv", "content_id": "a"},
                        {"sha256": NOTES, "filename": "notes.txt"},
                    ],
                },
            ),
            (
                "calendar_invite_with_mime_parameters",
                {
                    "attachments": [
                        {
                            "sha256": NOTES,
                            "filename": "invite.ics",
                            "content_type": "text/calendar; charset=utf-8; method=REQUEST",
                        }
                    ]
                },
                {
                    **WELCOME_DELIVERED,
                    "attachments": [
                        {
                            "sha256": NOTES,
                            "filename": "invite.ics",
                            "content_type": "text/calendar; charset=utf-8; method=REQUEST",
                        }
                    ],
                },
            ),
        ]
    )
    def test_a_code_send_carries_what_the_caller_set(self, mock_post, _flag, _capture, _name, fields, delivered):
        newer_default = Integration.objects.create(
            team=self.team, kind="email", integration_id="news@example.com", config={"verified": True}
        )
        TeamWorkflowsConfig.objects.filter(team_id=self.team.id).update(default_email_integration_id=newer_default.id)

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(**fields), format="json"
            )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        sender = {**delivered.get("from", {}), "integrationId": newer_default.id}
        assert cdp.emails() == [{**delivered, "from": sender}]

    def test_a_form_encoded_code_send_without_capture_engagement_captures_engagement(self, mock_post, _flag, _capture):
        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(), format="multipart"
            )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert cdp.deliver() == [("$workflows_email_sent", "user-1")]

    @parameterized.expand(
        [
            ("omitted", "json", {}, {}, (True, None, True)),
            ("true", "json", {"tracking": True}, {"clicks": True}, (True, True, True)),
            (
                "false",
                "json",
                {"tracking": False},
                {"captureEngagement": False, "opens": False, "clicks": False},
                (False, False, False),
            ),
            ("empty", "json", {"tracking": {}}, {}, (True, None, True)),
            ("clicks_on", "json", {"tracking": {"clicks": True}}, {"clicks": True}, (True, True, True)),
            ("clicks_off", "json", {"tracking": {"clicks": False}}, {"clicks": False}, (True, False, True)),
            ("opens_off", "json", {"tracking": {"opens": False}}, {"opens": False}, (False, None, True)),
            (
                "engagement_off",
                "json",
                {"tracking": {"engagement": False}},
                {"captureEngagement": False},
                (True, None, False),
            ),
            (
                "all_named",
                "json",
                {"tracking": {"opens": True, "clicks": False, "engagement": True}},
                {"clicks": False},
                (True, False, True),
            ),
            (
                "deprecated_capture_engagement",
                "json",
                {"capture_engagement": False},
                {"captureEngagement": False},
                (True, None, False),
            ),
            ("form_tracking_omitted", "multipart", {"capture_engagement": "true"}, {}, (True, None, True)),
            (
                "form_false",
                "multipart",
                {"tracking": "false"},
                {"captureEngagement": False, "opens": False, "clicks": False},
                (False, False, False),
            ),
            ("form_true", "multipart", {"tracking": "true"}, {"clicks": True}, (True, True, True)),
        ]
    )
    def test_a_code_send_queues_the_tracking_the_caller_set(
        self, mock_post, _flag, capture, _name, body_format, fields, queued_tracking, reported
    ):
        pipeline, analytics = FakeCdpApi(), FakeAnalytics()
        mock_post.side_effect, capture.side_effect = pipeline.post, analytics.capture

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(**fields), format=body_format
        )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert [send["tracking"] for send in pipeline.queued_sends] == [{"captureEngagement": True, **queued_tracking}]
        assert [
            (event["tracking_opens"], event["tracking_clicks"], event["tracking_engagement"])
            for event in analytics.properties_of("transactional email api send")
        ] == [reported]

    @parameterized.expand(
        [
            ("omitted", "json", {}, "unset"),
            ("true", "json", {"sensitive": True}, True),
            ("false", "json", {"sensitive": False}, False),
            ("form_omitted", "multipart", {}, "unset"),
            ("form_true", "multipart", {"sensitive": "true"}, True),
            ("form_false", "multipart", {"sensitive": "false"}, False),
        ]
    )
    def test_a_code_send_queues_the_sensitivity_the_caller_set(
        self, mock_post, _flag, _capture, _name, body_format, fields, queued
    ):
        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(**fields), format=body_format
            )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert [send.get("sensitive", "unset") for send in cdp.queued_sends] == [queued]

    @parameterized.expand(
        [
            ("unmarked_on_a_sensitive_template", "password-reset", True, False, status.HTTP_400_BAD_REQUEST),
            ("marked_on_a_sensitive_template", "password-reset", True, True, status.HTTP_202_ACCEPTED),
            ("unmarked_on_a_template_that_is_not_sensitive", "password-reset", False, False, status.HTTP_202_ACCEPTED),
            ("unmarked_under_a_key_without_a_template", "welcome", True, False, status.HTTP_202_ACCEPTED),
        ]
    )
    def test_a_code_send_can_unmark_sensitivity_unless_its_template_is_sensitive(
        self, mock_post, _flag, _capture, _name, key, template_sensitive, sensitive, expected_status
    ):
        MessageTemplate.objects.filter(id=self.template.id).update(key="password-reset", sensitive=template_sensitive)

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(template_key=key, sensitive=sensitive), format="json"
            )

        refused = expected_status == status.HTTP_400_BAD_REQUEST
        assert (response.status_code, response.json().get("attr")) == (
            expected_status,
            "sensitive" if refused else None,
        ), response.json()
        assert [send["sensitive"] for send in cdp.queued_sends] == ([] if refused else [sensitive])

    @parameterized.expand(
        [
            ("no_subject", {"subject": ""}, "subject"),
            ("no_body", {"html": None}, "html"),
            ("data_for_rendered_content", {"message_data": {"name": "Jane"}}, "message_data"),
            ("both_a_template_and_a_key", {"template_id": str(uuid4())}, "template_id"),
            ("both_a_nested_template_and_a_key", {"template": {"id": str(uuid4())}}, "template_id"),
            ("neither_a_template_nor_a_key", {"template_key": None}, "template_id"),
            ("nested_identifiers", {"identifiers": {"distinct_id": "user-1"}}, "identifiers"),
            ("invalid_key", {"template_key": "welcome email"}, "template_key"),
            ("key_over_256_characters", {"template_key": "k" * 257}, "template_key"),
            ("sender_that_is_not_an_address", {"from": "Example"}, "from"),
            ("sender_with_a_quoted_local_part", {"from": '"security"@example.com'}, "from"),
            ("sender_nested_too_deep_to_parse", {"from": "(" * 1000 + "security@example.com" + ")" * 1000}, "from"),
            ("sender_over_1024_characters", {"from": "E" * 1024 + " <security@example.com>"}, "from"),
            ("empty_reply_to", {"reply_to": []}, "reply_to"),
            (
                "liquid_in_a_copy_address",
                {"bcc": ["audit@example.com", "{{person.properties.email}}@example.com"]},
                None,
            ),
            ("clicks_without_opens", {"tracking": {"opens": False, "clicks": True}}, "tracking"),
            ("tracking_kind_this_server_lacks", {"tracking": {"pixel": False}}, "tracking"),
            ("tracking_that_is_not_a_boolean", {"tracking": "sometimes"}, "tracking"),
            ("tracking_kind_that_is_not_a_boolean", {"tracking": {"clicks": "sometimes"}}, "tracking"),
            ("tracking_beside_capture_engagement", {"tracking": True, "capture_engagement": True}, "tracking"),
            ("sensitive_that_is_not_a_boolean", {"sensitive": "sometimes"}, "sensitive"),
            ("header_posthog_sets", {"headers": {"X-PostHog-Tracking-Code": "forged"}}, "headers"),
            (
                "field_this_server_lacks",
                {"labels": ["welcome"]},
                "labels",
                "invalid_input",
                "PostHog doesn't take this field, so it doesn't send the email without it.",
            ),
            (
                "category",
                {"category": "newsletter"},
                "category",
                "invalid_input",
                "PostHog doesn't take this field, so it doesn't send the email without it.",
            ),
            ("empty_key_beside_a_field_this_server_lacks", {"": "", "labels": ["welcome"]}, None),
            ("html_over_5_mib_in_utf8", {"html": "é" * (5 * 1024 * 1024 // 2 + 1)}, "html"),
            ("text_over_5_mib_in_utf8", {"text": "é" * (5 * 1024 * 1024 // 2 + 1)}, "text"),
        ]
    )
    def test_refuses_a_code_send_with_an_invalid_field(
        self, mock_post, _flag, _capture, _name, fields, attr, expected_code=None, expected_detail=None
    ):
        body = {key: value for key, value in self._code_send(**fields).items() if value is not None}

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._psak_client(["hog_flow:write"]).post(self.send_email_url, body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == attr
        if expected_code is not None:
            assert response.json()["code"] == expected_code
        if expected_detail is not None:
            assert response.json()["detail"] == expected_detail
        assert cdp.received == []

    @parameterized.expand(
        [
            ("to", "jane=tag@example.com", True),
            ("to", "jane@localhost", False),
            ("reply_to", "jane=tag@example.com", True),
            ("reply_to", "jane@localhost", False),
        ]
    )
    def test_a_code_send_takes_the_addresses_the_pipeline_takes(
        self, mock_post, _flag, _capture, field, address, accepted
    ):
        self._cdp_accepts(mock_post)
        value = address if field == "to" else [address]

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(**{field: value}), format="json"
        )

        if accepted:
            assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
            sent = json.loads(mock_post.call_args.kwargs["data"])
            assert (sent["to"] if field == "to" else sent["send"]["replyTo"]) == value
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["attr"].startswith(field)
            mock_post.assert_not_called()

    @parameterized.expand(
        [
            ("subject", "Hi", "validation_error"),
            ("tracking", False, "validation_error"),
            ("sensitive", True, "validation_error"),
            ("cc", "copy@example.com", "invalid_request"),
            ("bcc", ["audit@example.com"], "invalid_request"),
            ("attachments", TWO_FILES[:1], "invalid_request"),
        ]
    )
    def test_refuses_code_fields_on_a_template_send(self, mock_post, _flag, _capture, field, value, error_type):
        pipeline = FakeCdpApi()
        mock_post.side_effect = pipeline.post

        response = self._send(self._psak_client(["hog_flow:write"]), "send_email", {**self.body, field: value})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (response.json()["attr"], response.json()["type"]) == (field, error_type)
        assert pipeline.queued == []

    @parameterized.expand(
        [
            ("a_time", "2026-11-20T09:00:00Z", (), set()),
            ("an_empty_string", "", (), set()),
            ("a_time_without_a_recipient", "2026-11-20T09:00:00Z", ("to",), set()),
            ("a_time_while_scheduled_sends_are_off", "2026-11-20T09:00:00Z", (), {EMAIL_SCHEDULED_SENDS_FLAG}),
        ]
    )
    def test_the_template_route_refuses_a_scheduled_at_for_good(
        self, mock_post, flag, _capture, _name, scheduled_at, without, flags_off
    ):
        flag.side_effect = lambda key, *_args, **_kwargs: key not in flags_off
        psak = self._psak_client(["hog_flow:write"])

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._send_with_scheduled_at(psak, "template", scheduled_at, without)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (response.json()["type"], response.json()["attr"]) == ("validation_error", "scheduled_at")
        assert (self.send_email_url in response.json()["detail"]) == (not flags_off)
        assert cdp.received == []

    @parameterized.expand(
        [
            (f"{name}_{case}", route, scheduled_at)
            for name, route in (
                ("template_id", "send_email"),
                ("nested_template_id", "send_email_nested"),
                ("template_key", "code"),
                ("template_key_form", "code_form"),
                ("template_id_form", "send_email_form"),
            )
            for case, scheduled_at in (("a_time", "2026-11-20T09:00:00Z"), ("an_empty_string", ""))
        ]
        + [
            ("template_id_on_the_key_scoped_path_a_time", "send_email_key_scoped", "2026-11-20T09:00:00Z"),
            ("template_key_on_the_key_scoped_path_a_time", "code_key_scoped", "2026-11-20T09:00:00Z"),
            ("template_id_of_a_deleted_template_a_time", "send_email", "2026-11-20T09:00:00Z"),
        ]
    )
    def test_a_send_refuses_a_scheduled_at_while_scheduled_sends_are_off(
        self, mock_post, flag, _capture, name, route, scheduled_at
    ):
        flag.side_effect = lambda key, *_args, **_kwargs: key != EMAIL_SCHEDULED_SENDS_FLAG
        if "deleted_template" in name:
            MessageTemplate.objects.filter(id=self.template.id).update(deleted=True)
        psak = self._psak_client(["hog_flow:write"])

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._send_with_scheduled_at(psak, route, scheduled_at)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (response.json()["type"], response.json()["attr"]) == ("validation_error", "scheduled_at")
        assert cdp.received == []

    @parameterized.expand(
        [
            ("template_route", "template"),
            ("template_id", "send_email"),
            ("nested_template_id", "send_email_nested"),
            ("template_key", "code"),
        ]
    )
    def test_every_send_route_sends_now_when_scheduled_at_is_null(self, mock_post, _flag, _capture, _name, route):
        psak = self._psak_client(["hog_flow:write"])

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._send_with_scheduled_at(psak, route, None)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert [(payload["to"], "scheduled_at" in payload) for payload in cdp.received] == [("user@example.com", False)]
        assert {"status", "scheduled_at"}.isdisjoint(response.json())

    @parameterized.expand(
        [
            *(
                (f"{name}_{case}", route, scheduled_at, forwarded, answered, lead_bucket)
                for name, route in (("template_id", "send_email"), ("template_key", "code"))
                for case, scheduled_at, forwarded, answered, lead_bucket in (
                    (
                        "in_ninety_minutes",
                        "2026-11-20T09:30:00Z",
                        "2026-11-20T09:30:00.000Z",
                        {"status": "scheduled", "scheduled_at": "2026-11-20T09:30:00.000Z"},
                        "<1d",
                    ),
                    (
                        "already_passed_in_another_zone",
                        "2026-11-20T08:30:00.250+01:00",
                        "2026-11-20T07:30:00.250Z",
                        {"status": "queued", "scheduled_at": None},
                        None,
                    ),
                    (
                        "in_year_one_east_of_utc",
                        "0001-06-01T09:00:00+01:00",
                        "0001-06-01T08:00:00.000Z",
                        {"status": "queued", "scheduled_at": None},
                        None,
                    ),
                    (
                        "in_microseconds",
                        "2026-11-20T08:10:00.000001Z",
                        "2026-11-20T08:10:00.001Z",
                        {"status": "scheduled", "scheduled_at": "2026-11-20T08:10:00.001Z"},
                        "<1h",
                    ),
                    (
                        "in_tenths_of_a_microsecond",
                        "2026-11-20T08:10:00.0010001Z",
                        "2026-11-20T08:10:00.002Z",
                        {"status": "scheduled", "scheduled_at": "2026-11-20T08:10:00.002Z"},
                        "<1h",
                    ),
                    (
                        "without_seconds_in_another_zone",
                        "2026-11-20T10:30+01:00",
                        "2026-11-20T09:30:00.000Z",
                        {"status": "scheduled", "scheduled_at": "2026-11-20T09:30:00.000Z"},
                        "<1d",
                    ),
                    (
                        "seven_days_ahead",
                        "2026-11-27T08:00:00Z",
                        "2026-11-27T08:00:00.000Z",
                        {"status": "scheduled", "scheduled_at": "2026-11-27T08:00:00.000Z"},
                        "<7d",
                    ),
                )
            ),
            (
                "template_key_form_in_microseconds",
                "code_form",
                "2026-11-20T08:10:00.000001Z",
                "2026-11-20T08:10:00.001Z",
                {"status": "scheduled", "scheduled_at": "2026-11-20T08:10:00.001Z"},
                "<1h",
            ),
            *(
                (
                    f"{name}_on_the_key_scoped_path_in_ninety_minutes",
                    route,
                    "2026-11-20T09:30:00Z",
                    "2026-11-20T09:30:00.000Z",
                    {"status": "scheduled", "scheduled_at": "2026-11-20T09:30:00.000Z"},
                    "<1d",
                )
                for name, route in (("template_id", "send_email_key_scoped"), ("template_key", "code_key_scoped"))
            ),
        ]
    )
    @time_machine.travel("2026-11-20T08:00:00Z", tick=False)
    def test_a_send_with_scheduled_at_answers_the_time_it_waits_for(
        self, mock_post, _flag, capture, _name, route, scheduled_at, forwarded, answered, lead_bucket
    ):
        analytics = FakeAnalytics()
        capture.side_effect = analytics.capture
        psak = self._psak_client(["hog_flow:write"])

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._send_with_scheduled_at(psak, route, scheduled_at)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert [payload["scheduled_at"] for payload in cdp.received] == [forwarded]
        assert {key: response.json()[key] for key in ("status", "scheduled_at")} == answered
        [event] = analytics.properties_of("transactional email api send")
        assert (event["scheduled"], event["scheduled_lead_bucket"]) == (lead_bucket is not None, lead_bucket)

    @parameterized.expand(
        [
            ("without_a_time", {}, (False, None, None)),
            (
                "a_time_that_passed_before_cdp_api_read_it",
                {"scheduled_at": "2026-11-20T08:00:00.500Z"},
                (False, None, None),
            ),
            (
                "a_time_an_hour_ahead_when_asked",
                {"scheduled_at": "2026-11-20T09:00:00.500Z"},
                (True, "<1d", 3600.5 / 3600),
            ),
            (
                "a_time_three_and_a_half_days_ahead",
                {"scheduled_at": "2026-11-23T20:00:00Z"},
                (True, "<7d", 84.0),
            ),
            ("a_time_ten_minutes_ahead", {"scheduled_at": "2026-11-20T08:10:00Z"}, (True, "<1h", 10 / 60)),
        ]
    )
    def test_the_send_event_reports_what_cdp_api_did_with_the_time_asked_for(
        self, mock_post, _flag, capture, _name, fields, reported
    ):
        analytics = FakeAnalytics()
        capture.side_effect = analytics.capture

        with time_machine.travel("2026-11-20T08:00:00Z", tick=False) as clock, FakeCdpApi().serving(mock_post):
            answer = mock_post.side_effect

            def answer_a_second_later(*args: Any, **kwargs: Any) -> Any:
                clock.shift(1)
                return answer(*args, **kwargs)

            mock_post.side_effect = answer_a_second_later
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(**fields), format="json"
            )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        [event] = analytics.properties_of("transactional email api send")
        assert (event["scheduled"], event["scheduled_lead_bucket"], event["scheduled_lead_hours"]) == reported

    @parameterized.expand(
        [
            ("too_far_ahead", True, "2026-11-30T09:00:00Z", 240.0),
            ("a_millisecond_over_seven_days", True, "2026-11-27T09:00:00.001Z", 604_800_001 / 3_600_000),
            ("while_scheduled_sends_are_off", False, "2026-11-21T15:00:00Z", 30.0),
            ("in_the_past_while_scheduled_sends_are_off", False, "2026-11-19T09:00:00Z", -24.0),
        ]
    )
    def test_a_send_refused_for_its_time_reports_how_far_ahead_it_asked(
        self, mock_post, flag, capture, _name, scheduled_sends_on, scheduled_at, lead_hours
    ):
        analytics = FakeAnalytics()
        capture.side_effect = analytics.capture

        with (
            time_machine.travel("2026-11-20T08:00:00Z", tick=False) as clock,
            patch(
                "products.messaging.backend.presentation.views.message_templates.timezone", wraps=timezone
            ) as send_clock,
            FakeCdpApi().serving(mock_post) as cdp,
        ):

            def a_slow_flag_lookup(key: str, *_args: Any, **_kwargs: Any) -> bool:
                if key != EMAIL_SCHEDULED_SENDS_FLAG:
                    return True
                clock.shift(3600)
                return scheduled_sends_on

            def an_hour_passes_after_each_read() -> datetime:
                read = timezone.now()
                clock.shift(3600)
                return read

            flag.side_effect = a_slow_flag_lookup
            send_clock.now.side_effect = an_hour_passes_after_each_read
            response = self._send_with_scheduled_at(self._psak_client(["hog_flow:write"]), "code", scheduled_at)

        assert (response.status_code, response.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "scheduled_at")
        assert cdp.received == []
        [event] = analytics.properties_of("transactional email api send")
        assert (event["outcome"], event["scheduled_lead_hours"]) == ("rejected", lead_hours)

    @parameterized.expand([("template_key", "code"), ("template_id", "send_email")])
    def test_a_retry_after_the_due_time_answers_the_time_the_first_send_waited_for(
        self, mock_post, _flag, capture, _name, route
    ):
        analytics = FakeAnalytics()
        capture.side_effect = analytics.capture
        psak = self._psak_client(["hog_flow:write"])

        with FakeCdpApi().serving(mock_post) as cdp:
            with time_machine.travel("2026-11-20T08:00:00Z", tick=False):
                first = self._send_with_scheduled_at(psak, route, "2026-11-20T09:00:00Z", key="welcome-1")
            self.body = {**self.body, "message_data": dict(reversed(self.body["message_data"].items()))}
            with time_machine.travel("2026-11-20T10:00:00Z", tick=False):
                retry = self._send_with_scheduled_at(psak, route, "2026-11-20T09:00:00Z", key="welcome-1")
                moved = self._send_with_scheduled_at(psak, route, "2026-11-20T11:00:00Z", key="welcome-1")

        assert (first.status_code, retry.status_code) == (status.HTTP_202_ACCEPTED, status.HTTP_202_ACCEPTED)
        assert retry.json() == {**first.json(), "replayed": True}
        assert retry.json()["scheduled_at"] == "2026-11-20T09:00:00.000Z"
        assert (moved.status_code, moved.json()["code"]) == (422, "idempotency_key_reused")
        assert len(cdp.queued) == 1
        events = analytics.properties_of("transactional email api send")
        assert [
            (event["scheduled"], event["scheduled_lead_bucket"], event["scheduled_lead_hours"]) for event in events[:2]
        ] == [
            (True, "<1d", 1.0),
            (True, None, None),
        ]

    @parameterized.expand(
        [
            *(
                (f"{name}_{case}", route, scheduled_at, code)
                for name, route in (("template_id", "send_email"), ("template_key", "code"))
                for case, scheduled_at, code in (
                    ("without_an_offset", "2026-11-20T09:00:00", "no_offset"),
                    ("a_millisecond_over_seven_days", "2026-11-27T08:00:00.001Z", "scheduled_too_far"),
                    ("an_offset_past_59_minutes", "2026-11-20T09:00:00+01:99", "invalid_offset"),
                    ("an_offset_with_seconds", "2026-11-20T09:00:00+01:99:00", "invalid_format"),
                    ("a_week_date", "2026-W47-5T09:00:00Z", "invalid_format"),
                    ("a_decimal_comma", "2026-11-20T08:10:00,001Z", "invalid_format"),
                    ("an_hour_offset", "2026-11-20T10:30:00+01", "invalid_format"),
                    ("a_compact_offset", "2026-11-20T10:30:00+0100", "invalid_format"),
                    ("a_space_before_the_time", "2026-11-20 08:10:00Z", "invalid_format"),
                    ("non_ascii_digits", "2026-11-20T08:10:00.001000\u0660Z", "invalid_format"),
                    ("a_blank_time", "", "invalid_format"),
                    ("the_last_microsecond_there_is", "9999-12-31T23:59:59.999999Z", "scheduled_too_far"),
                    ("the_last_second_there_is_west_of_utc", "9999-12-31T23:59:59-01:00", "scheduled_too_far"),
                    ("the_first_minute_there_is_east_of_utc", "0001-01-01T00:00:00+00:01", "too_early"),
                )
            ),
            ("template_key_form_a_blank_time", "code_form", "", "invalid_format"),
            ("template_id_a_list", "send_email_list_value", ["2026-11-21T09:00:00Z"], "invalid_format"),
            (
                "template_route_form_two_times",
                "template_form",
                ["2026-11-21T09:00:00Z", "2026-11-19T09:00:00Z"],
                "repeated",
            ),
            (
                "template_key_form_a_later_time_then_one_that_passed",
                "code_form",
                ["2026-11-21T09:00:00Z", "2026-11-19T09:00:00Z"],
                "repeated",
            ),
        ]
    )
    @time_machine.travel("2026-11-20T08:00:00Z", tick=False)
    def test_a_send_refuses_a_time_it_cannot_keep(self, mock_post, _flag, _capture, _name, route, scheduled_at, code):
        psak = self._psak_client(["hog_flow:write"])

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._send_with_scheduled_at(psak, route, scheduled_at)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (response.json()["attr"], response.json()["code"]) == ("scheduled_at", code)
        assert cdp.received == []

    @parameterized.expand([("template_route", "template"), ("template_id", "send_email")])
    def test_a_send_refused_for_its_time_claims_no_key(self, mock_post, flag, _capture, _name, route):
        flag.side_effect = lambda key, *_args, **_kwargs: key != EMAIL_SCHEDULED_SENDS_FLAG
        psak = self._psak_client(["hog_flow:write"])
        key = {"headers": {"Idempotency-Key": "reset:user-1:42"}}
        fresh_key = {"headers": {"Idempotency-Key": "reset:user-1:43"}}
        timed = {**self.body, "scheduled_at": "2026-11-20T09:00:00Z"}

        with FakeCdpApi().serving(mock_post) as cdp:
            first = self._send(psak, route, self.body, **key)
            retry = self._send(psak, route, timed, **key)
            again = self._send(psak, route, self.body, **key)
            refused_first = self._send(psak, route, timed, **fresh_key)
            corrected = self._send(psak, route, self.body, **fresh_key)

        assert first.status_code == status.HTTP_202_ACCEPTED, first.json()
        assert (retry.status_code, retry.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "scheduled_at")
        assert again.json() == {"message_id": first.json()["message_id"], "replayed": True}
        assert (refused_first.status_code, refused_first.json()["attr"]) == (
            status.HTTP_400_BAD_REQUEST,
            "scheduled_at",
        )
        assert (corrected.status_code, corrected.json()["replayed"]) == (status.HTTP_202_ACCEPTED, False)
        assert len(cdp.queued) == 2

    @parameterized.expand(
        [
            ("empty_lists", {"cc": [], "bcc": [], "attachments": []}),
            ("nulls", {"cc": None, "bcc": None, "attachments": None}),
        ]
    )
    def test_takes_empty_copies_and_attachments_on_a_template_send(self, mock_post, _flag, _capture, _name, fields):
        self._cdp_accepts(mock_post)

        response = self._send(self._psak_client(["hog_flow:write"]), "send_email", {**self.body, **fields})

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        mock_post.assert_called_once()

    def test_a_file_sent_inline_is_refused_without_repeating_its_content(self, mock_post, _flag, _capture):
        attachments = [{"sha256": CSV, "filename": "invoice.pdf", "content": "c2VjcmV0LWludm9pY2UtYnl0ZXM="}]

        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(attachments=attachments), format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        body = response.json()
        assert (body["type"], body["code"], body["attr"]) == (
            "invalid_request",
            "invalid_request",
            "attachments__0__content",
        )
        assert "uploaded files" in body["why"]
        assert "messaging/attachments/uploads/" in body["fix"]
        assert "c2VjcmV0" not in response.content.decode()
        assert cdp.emails() == []

    @parameterized.expand(
        [
            (
                "a_header_too_long",
                {"attachments": [{"sha256": CSV, "filename": "logo.png", "content_id": "x" * 79}]},
                "invalid_request",
                "attachments__0__content_id",
                "Shorten `content_id` to 78 characters",
            ),
            (
                "too_many_copies",
                {"bcc": [f"user{i}@example.com" for i in range(11)]},
                "invalid_request",
                "bcc",
                "at most 10 addresses",
            ),
            (
                "an_attachment_that_is_not_an_object",
                {"attachments": ["logo.png"]},
                "invalid_request",
                "attachments__0",
                "`{sha256, filename}`",
            ),
            (
                "a_content_type_with_a_line_break",
                {
                    "attachments": [
                        {
                            "sha256": CSV,
                            "filename": "invite.ics",
                            "content_type": "text/calendar; method=REQUEST\r\nBcc: jane@example.com",
                        }
                    ]
                },
                "not_mime_type",
                "attachments__0__content_type",
                "leave `content_type` out",
            ),
        ]
    )
    def test_a_refused_extra_field_names_its_remedy(self, mock_post, _flag, _capture, _name, fields, code, attr, fix):
        with FakeCdpApi().serving(mock_post) as cdp:
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(**fields), format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (response.json()["code"], response.json()["attr"]) == (code, attr)
        assert fix in response.json()["fix"]
        assert cdp.emails() == []

    @parameterized.expand(
        [
            ("the_only_verified_sender", ["verified"], status.HTTP_202_ACCEPTED, None),
            (
                "one_of_several_verified_senders",
                ["verified", "verified"],
                status.HTTP_400_BAD_REQUEST,
                "sender_required",
            ),
        ]
    )
    def test_a_code_send_without_from_and_without_a_default_sends_from(
        self, mock_post, _flag, _capture, _name, senders, expected_status, code
    ):
        self._cdp_accepts(mock_post)
        Integration.objects.filter(id=self.sender.id).delete()
        TeamWorkflowsConfig.objects.filter(team_id=self.team.id).update(default_email_integration_id=None)
        created = [
            Integration.objects.create(
                team=self.team,
                kind="email",
                integration_id=f"sender-{index}@example.com",
                config={"verified": state == "verified"},
            )
            for index, state in enumerate(senders)
        ]

        response = self._psak_client(["hog_flow:write"]).post(self.send_email_url, self._code_send(), format="json")

        assert response.status_code == expected_status, response.json()
        if code is None:
            assert json.loads(mock_post.call_args.kwargs["data"])["send"]["from"] == {"integrationId": created[0].id}
        else:
            assert (response.json()["type"], response.json()["code"], response.json()["attr"]) == (
                "invalid_request",
                code,
                None,
            )
            mock_post.assert_not_called()

    def _without_a_verified_sender(self, *, unverified_sender: bool) -> Integration | None:
        Integration.objects.filter(id=self.sender.id).delete()
        TeamWorkflowsConfig.objects.filter(team_id=self.team.id).update(default_email_integration_id=None)
        if not unverified_sender:
            return None
        return Integration.objects.create(
            team=self.team, kind="email", integration_id="hello@example.org", config={"verified": False}
        )

    def _sandbox_senders(self) -> list[Integration]:
        return list(Integration.objects.filter(team=self.team, kind="email_sandbox"))

    def _setup_url(self, unverified: Integration | None) -> str:
        page = unverified.id if unverified is not None else "new"
        return f"{settings.SITE_URL}/project/{self.team.id}/workflows/channels/email/{page}"

    @parameterized.expand(
        [
            ("sandbox_send", False, {"invocation_id": "invocation-1", "sender_kind": "email_sandbox"}, True),
            (
                "sandbox_send_with_an_unverified_sender",
                True,
                {"invocation_id": "invocation-1", "sender_kind": "email_sandbox"},
                True,
            ),
            ("pipeline_reports_no_sandbox_sender_kind", False, {"invocation_id": "invocation-1"}, False),
        ]
    )
    def test_a_code_send_without_a_verified_sender_goes_out_from_the_sandbox_sender(
        self, mock_post, _flag, capture, _name, unverified_sender, pipeline_body, warned
    ):
        unverified = self._without_a_verified_sender(unverified_sender=unverified_sender)
        mock_post.return_value = MagicMock(status_code=202, json=lambda: pipeline_body)
        analytics = FakeAnalytics()
        capture.side_effect = analytics.capture
        fallbacks_before = _sandbox_fallbacks("sandbox")

        with capture_logs() as logs:
            response = self._psak_client(["hog_flow:write"]).post(self.send_email_url, self._code_send(), format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert _sandbox_fallbacks("sandbox") == fallbacks_before + 1
        fallback_logs = [log for log in logs if log["event"] == "transactional_email_sandbox_sender_fallback"]
        assert [(log["team_id"], log["key"]) for log in fallback_logs] == [(self.team.id, "welcome")]
        (sandbox,) = self._sandbox_senders()
        assert (sandbox.integration_id, sandbox.created_by_id) == ("posthog-managed-sandbox", None)
        assert json.loads(mock_post.call_args.kwargs["data"])["send"]["from"] == {"integrationId": sandbox.id}
        queued = {"message_id": pipeline_body["invocation_id"], "replayed": pipeline_body.get("replayed", False)}
        (reported,) = analytics.properties_of("transactional email api send")
        assert reported["sender_kind"] == "sandbox"
        if not warned:
            assert response.json() == queued
            assert "warning_codes" not in reported
            return
        assert reported["warning_codes"] == ["sandbox_sender"]
        setup_url = self._setup_url(unverified)
        assert response.json() == {
            **queued,
            "warnings": [{"code": "sandbox_sender", "message": ANY, "setup_url": setup_url, "agent_action": ANY}],
        }
        (warning,) = response.json()["warnings"]
        assert "members of your organization" in warning["message"]
        assert setup_url in warning["agent_action"]

    @parameterized.expand(
        [
            ("queued", {"return_value": (202, {"invocation_id": "i-1", "sender_kind": "email_sandbox"})}, "sandbox"),
            ("replayed", {"return_value": (202, {"invocation_id": "i-1", "replayed": True})}, None),
            (
                "outsider_refused",
                {"return_value": (422, {"error": "sandbox_recipient_not_member"})},
                "recipient_not_member",
            ),
            ("pipeline_unavailable", {"return_value": (503, {"error": "unavailable"})}, None),
            ("timeout", {"side_effect": requests.ReadTimeout()}, None),
        ]
    )
    def test_counts_a_sandbox_code_send_by_the_pipelines_answer(
        self, mock_post, _flag, _capture, _name, answer, counted
    ):
        self._without_a_verified_sender(unverified_sender=False)
        if "return_value" in answer:
            status_code, body = answer["return_value"]
            mock_post.return_value = MagicMock(status_code=status_code, json=lambda: body)
        else:
            mock_post.side_effect = answer["side_effect"]
        outcomes = ("sandbox", "recipient_not_member")
        before = {outcome: _sandbox_fallbacks(outcome) for outcome in outcomes}

        self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(), format="json", headers={"Idempotency-Key": "welcome:user-1"}
        )

        assert {outcome: _sandbox_fallbacks(outcome) - before[outcome] for outcome in outcomes} == {
            outcome: 1 if outcome == counted else 0 for outcome in outcomes
        }

    @parameterized.expand([("the_default_sender", True, 1), ("the_oldest_without_a_default", False, 0)])
    def test_the_sandbox_warning_links_the_unverified_sender_to_verify(
        self, mock_post, _flag, _capture, _name, newer_is_default, linked
    ):
        self._without_a_verified_sender(unverified_sender=False)
        senders = [
            Integration.objects.create(team=self.team, kind="email", integration_id=address, config={"verified": False})
            for address in ("hello@example.org", "news@example.org")
        ]
        if newer_is_default:
            TeamWorkflowsConfig.objects.filter(team_id=self.team.id).update(default_email_integration_id=senders[1].id)
        mock_post.return_value = MagicMock(
            status_code=202, json=lambda: {"invocation_id": "invocation-1", "sender_kind": "email_sandbox"}
        )

        response = self._psak_client(["hog_flow:write"]).post(self.send_email_url, self._code_send(), format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert [warning["setup_url"] for warning in response.json()["warnings"]] == [self._setup_url(senders[linked])]

    def test_a_sandbox_send_the_pipeline_accepted_keeps_its_message_id_when_the_database_fails_after(
        self, mock_post, _flag, _capture
    ):
        unverified = self._without_a_verified_sender(unverified_sender=True)
        accepted = False

        def pipeline_accepts(*args: Any, **kwargs: Any) -> MagicMock:
            nonlocal accepted
            accepted = True
            return MagicMock(
                status_code=202, json=lambda: {"invocation_id": "invocation-1", "sender_kind": "email_sandbox"}
            )

        def database_down_once_accepted(execute, sql, params, many, context):
            if accepted:
                raise OperationalError("the database went away")
            return execute(sql, params, many, context)

        mock_post.side_effect = pipeline_accepts
        client = self._psak_client(["hog_flow:write"])
        with connection.execute_wrapper(database_down_once_accepted):
            response = client.post(self.send_email_url, self._code_send(), format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        assert response.json()["message_id"] == "invocation-1"
        assert [warning["setup_url"] for warning in response.json()["warnings"]] == [self._setup_url(unverified)]

    @parameterized.expand(
        [
            ("before_the_team_verifies_a_sender", True, None, True),
            ("after_the_team_verifies_a_sender", True, "verify", False),
            ("after_the_team_removes_its_verified_sender", False, "remove", False),
        ]
    )
    def test_a_send_retried_with_the_same_key_replays_the_first_send(
        self, mock_post, _flag, capture, _name, starts_on_the_sandbox, change, retry_warned
    ):
        analytics = FakeAnalytics()
        capture.side_effect = analytics.capture
        own_sender_id = self.sender.id
        if starts_on_the_sandbox:
            self._without_a_verified_sender(unverified_sender=False)
        psak = self._psak_client(["hog_flow:write"])
        headers = {"Idempotency-Key": "welcome:user-1"}

        with FakeCdpApi().serving(mock_post) as cdp:
            first = psak.post(self.send_email_url, self._code_send(), format="json", headers=headers)
            if change == "verify":
                Integration.objects.create(
                    team=self.team, kind="email", integration_id="hello@example.org", config={"verified": True}
                )
            elif change == "remove":
                self._without_a_verified_sender(unverified_sender=False)
            retry = psak.post(self.send_email_url, self._code_send(), format="json", headers=headers)

        assert first.status_code == status.HTTP_202_ACCEPTED, first.json()
        first_warnings = first.json().get("warnings", [])
        assert [warning["code"] for warning in first_warnings] == (["sandbox_sender"] if starts_on_the_sandbox else [])
        assert retry.status_code == status.HTTP_202_ACCEPTED, retry.json()
        assert retry.json() == {
            "message_id": first.json()["message_id"],
            "replayed": True,
            **({"warnings": first_warnings} if retry_warned else {}),
        }
        first_sender = self._sandbox_senders()[0].id if starts_on_the_sandbox else own_sender_id
        assert [email["from"] for email in cdp.emails()] == [{"integrationId": first_sender}]
        first_kind = "sandbox" if starts_on_the_sandbox else "own_domain"
        assert [event["sender_kind"] for event in analytics.properties_of("transactional email api send")] == [
            first_kind,
            first_kind,
        ]

    @parameterized.expand(
        [
            ("sandbox_flag_off", "flag_off", {}, None),
            ("organization_blocked", "blocked", {}, None),
            ("sandbox_flag_off_with_from", "flag_off", {"from": "hello@example.org"}, "from"),
        ]
    )
    def test_a_code_send_without_a_verified_sender_keeps_the_sender_error_when_the_sandbox_sender_is_off_limits(
        self, mock_post, flag, _capture, _name, reason, fields, attr
    ):
        self._without_a_verified_sender(unverified_sender=True)
        pipeline = FakeCdpApi()
        mock_post.side_effect = pipeline.post
        if reason == "flag_off":
            flag.side_effect = lambda key, *args, **kwargs: key != SANDBOX_SENDER_FLAG
        else:
            block_sandbox_sender_for_test(organization_id=self.organization.id)

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(**fields), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (response.json()["code"], response.json()["attr"]) == ("sender_not_verified", attr)
        assert self._sandbox_senders() == []
        assert pipeline.queued == []

    @parameterized.expand(
        [
            ("from", {"from": "Example <hello@example.org>"}, "`from`"),
            ("reply_to", {"reply_to": ["help@example.com"]}, "`reply_to`"),
            (
                "both",
                {"from": "hello@example.org", "reply_to": ["help@example.com"]},
                "`from` and `reply_to`",
            ),
        ]
    )
    def test_a_sandbox_code_send_ignores_its_own_sender_and_names_what_it_ignored(
        self, mock_post, _flag, _capture, _name, fields, named
    ):
        self._without_a_verified_sender(unverified_sender=False)
        pipeline = FakeCdpApi()
        mock_post.side_effect = pipeline.post

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(**fields), format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        (sandbox,) = self._sandbox_senders()
        (queued,) = pipeline.queued
        assert queued["send"]["from"] == {"integrationId": sandbox.id}
        assert "replyTo" not in queued["send"]
        (warning,) = response.json()["warnings"]
        assert warning["code"] == "sandbox_sender"
        assert f"ignored {named}" in warning["message"]
        assert f"ignored {named}" in warning["agent_action"]

    @parameterized.expand(
        [
            ("cc", {"cc": ["copy@example.com"]}),
            ("bcc", {"bcc": "hidden@example.com"}),
            ("attachments", {"attachments": TWO_FILES}),
            ("headers", {"headers": {"X-Entity-Ref-ID": "order-1"}}),
            ("tags", {"tags": {"plan": "pro"}}),
        ]
    )
    def test_refuses_what_the_sandbox_sender_cannot_send_before_setting_it_up(
        self, mock_post, _flag, _capture, field, fields
    ):
        self._without_a_verified_sender(unverified_sender=False)
        pipeline = FakeCdpApi()
        mock_post.side_effect = pipeline.post
        refusals_before = _sandbox_fallbacks("fields_unsupported")

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(**fields), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert _sandbox_fallbacks("fields_unsupported") == refusals_before + 1
        body = response.json()
        assert (body["type"], body["code"], body["attr"]) == ("invalid_request", "sandbox_fields_unsupported", field)
        assert self._setup_url(None) in body["detail"]
        assert self._sandbox_senders() == []
        assert pipeline.queued == []

    def test_refuses_a_reply_the_sandbox_sender_cannot_thread(self, _mock_post, _flag, _capture):
        self._without_a_verified_sender(unverified_sender=False)
        reply = CodeEmail(
            key="support-reply",
            subject="Re: help",
            html="<p>Hi</p>",
            text="Hi",
            sender=None,
            reply_to=(),
            tracking=EmailTracking(),
            reply_headers=ReplyHeaders(in_reply_to="<parent@example.com>"),
        )

        with pytest.raises(SandboxFieldsUnsupported) as refused:
            send_code_email(self.team, reply, to="customer@example.com", distinct_id=None)

        assert refused.value.attr == "reply_headers"

    def test_refuses_a_code_send_from_an_unverified_domain(self, mock_post, _flag, capture):
        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(**{"from": "security@example.org"}), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (response.json()["type"], response.json()["code"], response.json()["attr"]) == (
            "invalid_request",
            "sender_not_verified",
            "from",
        )
        assert not TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).exists()
        assert capture.call_args.kwargs["properties"]["error_code"] == "sender_not_verified"
        mock_post.assert_not_called()

    @parameterized.expand(
        [
            ("timeout", {}, {"side_effect": requests.ReadTimeout()}),
            (
                "file_storage_down",
                {"attachments": TWO_FILES},
                {"return_value": MagicMock(status_code=503, json=lambda: {"error": "delivery_unavailable"})},
            ),
        ]
    )
    def test_a_code_send_the_pipeline_does_not_confirm_warns_it_may_still_go_out(
        self, mock_post, _flag, _capture, _name, fields, pipeline
    ):
        mock_post.configure_mock(**pipeline)

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(**fields), format="json"
        )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "delivery_unavailable"
        assert "may still go out" in response.json()["detail"]
        assert "within 7 days with the same Idempotency-Key" in response.json()["detail"]
        assert "same `Idempotency-Key`" in response.json()["fix"]

    def test_the_send_schema_gives_a_template_send_no_code_only_field(self, _mock_post, _flag, _capture):
        schema = self.client.get("/api/schema/").data

        send_email = schema["paths"]["/api/projects/{project_id}/messaging/send/email/"]["post"]
        reference = send_email["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        fields = schema["components"]["schemas"][reference.rsplit("/", 1)[-1]]["properties"]
        assert {name: fields[name]["default"] for name in CODE_SEND_FIELDS if "default" in fields[name]} == {}

    def test_a_code_send_passes_its_idempotency_key_and_reports_a_replay(self, mock_post, _flag, _capture):
        mock_post.return_value = MagicMock(
            status_code=202, json=lambda: {"invocation_id": "first-send", "replayed": True}
        )

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(), format="json", headers={"Idempotency-Key": "welcome:user-1"}
        )

        assert response.status_code == 202, response.json()
        assert json.loads(mock_post.call_args.kwargs["data"])["idempotency_key"] == "welcome:user-1"
        assert response.json() == {"message_id": "first-send", "replayed": True}

    @parameterized.expand(
        [
            ("untracked", {"tracking": False}, "tracking"),
            ("click_tracking", {"tracking": {"clicks": True}}, "tracking"),
            ("clicks_off", {"tracking": {"clicks": False}}, "tracking"),
            ("sensitive", {"sensitive": False}, "sensitive"),
        ]
    )
    def test_a_code_send_with_a_contract_field_an_older_pipeline_does_not_take_is_refused_on_that_field(
        self, mock_post, _flag, capture, _name, fields, field
    ):
        pipeline, analytics = FakeCdpApi(before_the_contract=True), FakeAnalytics()
        mock_post.side_effect, capture.side_effect = pipeline.post, analytics.capture

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(**fields), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        body = response.json()
        assert (body["code"], body["attr"]) == ("field_not_accepted", field)
        assert body["why"] and body["fix"]
        assert pipeline.queued == []
        assert [
            (event["error_code"], event["attachment_count"], event["attachment_bytes"])
            for event in analytics.properties_of("transactional email api send")
        ] == [("field_not_accepted", 0, 0)]

    def test_a_code_send_an_older_pipeline_does_not_take_is_refused_on_that_field(self, mock_post, _flag, capture):
        events = CapturedEvents(capture)

        with FakeCdpApi(takes_attachments=False).serving(mock_post) as cdp:
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(attachments=TWO_FILES), format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        body = response.json()
        assert (body["code"], body["attr"]) == ("field_not_accepted", "attachments")
        assert "doesn't take the field yet" in body["why"]
        assert "Send the email without this field" in body["fix"]
        assert cdp.emails() == []
        assert [payload["send"]["attachments"] for payload in cdp.received] == [TWO_FILES]
        assert [
            (sent["outcome"], sent["error_code"], sent["attachment_count"], sent["attachment_bytes"])
            for sent in events.properties("transactional email api send")
        ] == [("rejected", "field_not_accepted", 2, None)]

    @parameterized.expand(
        [
            (
                "not_uploaded",
                400,
                {"error": "attachment_not_uploaded", "sha256": NOTES},
                "attachment_not_uploaded",
                "attachments__1__sha256",
                "messaging/attachments/uploads/",
            ),
            (
                "too_large",
                400,
                {"error": "message_too_large", "sha256": CSV, "attachment_bytes": 30_000_000},
                "message_too_large",
                "attachments__0__sha256",
                "40 MB after Base64 encoding, about 29 MB of files",
            ),
            (
                "too_large_answered_as_a_payload_too_large",
                413,
                {"error": "message_too_large", "sha256": CSV},
                "message_too_large",
                "attachments__0__sha256",
                "40 MB after Base64 encoding, about 29 MB of files",
            ),
            (
                "too_large_naming_no_file_it_was_sent",
                400,
                {"error": "message_too_large"},
                "message_too_large",
                "attachments",
                "40 MB after Base64 encoding, about 29 MB of files",
            ),
            (
                "files_off_for_this_project",
                400,
                {"error": "field_not_accepted"},
                "field_not_accepted",
                "attachments",
                "without this field",
            ),
            (
                "a_workflow_that_can_wait",
                400,
                {"error": "workflow_can_wait", "reason": "A step can hold the send.", "fix": "Drop the delay."},
                "workflow_can_wait",
                "attachments",
                "Drop the delay.",
            ),
            (
                "a_workflow_that_can_wait_explained_by_posthog",
                400,
                {"error": "workflow_can_wait"},
                "workflow_can_wait",
                "attachments",
                "without files",
            ),
            (
                "a_workflow_shape_that_cannot_send_files",
                400,
                {"error": "workflow_shape_not_supported", "reason": "It branches.", "fix": "Use one email step."},
                "workflow_shape_not_supported",
                "attachments",
                "Use one email step.",
            ),
            (
                "a_template_too_heavy_to_measure",
                400,
                {"error": "email_render_limit_exceeded", "reason": "It ran too long.", "fix": "Simplify it."},
                "email_render_limit_exceeded",
                "attachments",
                "Simplify it.",
            ),
            (
                "a_utm_value_too_long_to_measure",
                400,
                {"error": "utm_value_too_long", "reason": "The campaign value is long.", "fix": "Shorten it."},
                "utm_value_too_long",
                "attachments",
                "Shorten it.",
            ),
            (
                "a_template_with_too_many_tags_explained_by_posthog",
                400,
                {"error": "email_body_too_many_tags"},
                "email_body_too_many_tags",
                "attachments",
                "10,000 Liquid tags or fewer",
            ),
        ]
    )
    def test_a_file_the_pipeline_refuses_is_named_with_a_reason_and_a_fix(
        self, mock_post, _flag, _capture, _name, pipeline_status, pipeline_body, code, attr, fix
    ):
        mock_post.return_value = MagicMock(status_code=pipeline_status, json=lambda: pipeline_body)

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, self._code_send(attachments=TWO_FILES), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        body = response.json()
        assert (body["type"], body["code"], body["attr"]) == ("invalid_request", code, attr)
        assert body["why"] == pipeline_body.get("reason", body["why"]) and body["why"]
        assert fix in body["fix"]

    @parameterized.expand(
        [
            (
                "queued",
                "code",
                {"attachments": TWO_FILES},
                {
                    "return_value": MagicMock(
                        status_code=202, json=lambda: {"invocation_id": "i", "attachment_bytes": 5}
                    )
                },
                202,
                ("queued", None, 2, 5),
            ),
            (
                "queued_without_the_size_of_its_files",
                "code",
                {"attachments": TWO_FILES},
                CDP_ACCEPTS,
                202,
                ("queued", None, 2, None),
            ),
            ("replayed", "code", {}, {"return_value": CDP_REPLAYS}, 202, ("replayed", None, 0, 0)),
            (
                "refused_by_the_pipeline",
                "code",
                {"attachments": TWO_FILES},
                {
                    "return_value": MagicMock(
                        status_code=422, json=lambda: {"error": "recipient_suppressed", "attachment_bytes": 5}
                    )
                },
                422,
                ("rejected", "recipient_suppressed", 2, 5),
            ),
            (
                "a_file_not_uploaded",
                "code",
                {"attachments": TWO_FILES},
                {
                    "return_value": MagicMock(
                        status_code=400, json=lambda: {"error": "attachment_not_uploaded", "sha256": NOTES}
                    )
                },
                400,
                ("rejected", "attachment_not_uploaded", 2, None),
            ),
            (
                "files_too_large_for_one_email",
                "code",
                {"attachments": TWO_FILES},
                {
                    "return_value": MagicMock(
                        status_code=400,
                        json=lambda: {"error": "message_too_large", "sha256": CSV, "attachment_bytes": 30_000_000},
                    )
                },
                400,
                ("rejected", "message_too_large", 2, 30_000_000),
            ),
            (
                "pipeline_unavailable",
                "code",
                {"attachments": TWO_FILES},
                {"side_effect": requests.ReadTimeout()},
                503,
                ("unavailable", None, 2, None),
            ),
            (
                "too_many_attachments",
                "code",
                {"attachments": TWO_FILES[:1] * 11},
                CDP_ACCEPTS,
                400,
                ("rejected", "max_length", 11, None),
            ),
            (
                "a_blocked_file_type",
                "code",
                {"attachments": [{"sha256": CSV, "filename": "setup.exe"}]},
                CDP_ACCEPTS,
                400,
                ("rejected", "blocked_file_type", 1, None),
            ),
            ("template_send", "template", {}, CDP_ACCEPTS, 202, ("queued", None, 0, 0)),
            (
                "template_send_to_an_invalid_recipient",
                "template",
                {"to": "not an address"},
                CDP_ACCEPTS,
                400,
                ("rejected", "invalid_input", 0, 0),
            ),
        ]
    )
    def test_reports_the_attachments_of_every_send_outcome(
        self, mock_post, _flag, capture, _name, route, fields, pipeline, expected_status, expected
    ):
        mock_post.configure_mock(**pipeline)

        if route == "code":
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url, self._code_send(**fields), format="json"
            )
        else:
            response = self.client.post(self.url, {**self.body, **fields}, format="json")

        assert response.status_code == expected_status, response.json()
        reported = [
            call.kwargs["properties"]
            for call in capture.call_args_list
            if call.kwargs.get("event") == "transactional email api send"
        ]
        assert [
            (
                properties["route"],
                properties.get("addressed_by"),
                properties["outcome"],
                properties.get("error_code"),
                properties["attachment_count"],
                properties["attachment_bytes"],
            )
            for properties in reported
        ] == [("send_email" if route == "code" else "template", "template_key" if route == "code" else None, *expected)]

    @parameterized.expand([("code_send", "code"), ("template_send", "template")])
    def test_refuses_a_body_over_the_request_cap_and_reports_its_size_as_unknown(
        self, mock_post, _flag, capture, _name, route
    ):
        self._cdp_accepts(mock_post)
        over_the_cap = "x" * (settings.DATA_UPLOAD_MAX_MEMORY_SIZE + 1)

        if route == "code":
            response = self._psak_client(["hog_flow:write"]).post(
                self.send_email_url,
                self._code_send(html=over_the_cap),
                format="json",
            )
        else:
            response = self.client.post(self.url, {**self.body, "message_data": {"blob": over_the_cap}}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert (body["type"], body["code"]) == ("invalid_request", "content_too_large")
        assert body["why"] and body["fix"]
        mock_post.assert_not_called()
        reported = [
            call.kwargs["properties"]
            for call in capture.call_args_list
            if call.kwargs.get("event") == "transactional email api send"
        ]
        assert [
            (
                properties["team_id"],
                properties["route"],
                properties["outcome"],
                properties["error_code"],
                properties["attachment_count"],
                properties["attachment_bytes"],
            )
            for properties in reported
        ] == [
            (self.team.id, "send_email" if route == "code" else "template", "rejected", "content_too_large", None, None)
        ]

    def test_a_body_over_the_request_cap_from_a_key_of_another_project_is_denied(self, mock_post, _flag, capture):
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        over_the_cap = "x" * (settings.DATA_UPLOAD_MAX_MEMORY_SIZE + 1)

        response = self._psak_client(["hog_flow:write"], team=other_team).post(
            self.send_email_url,
            self._code_send(html=over_the_cap),
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert [
            call for call in capture.call_args_list if call.kwargs.get("event") == "transactional email api send"
        ] == []

    @parameterized.expand(
        [
            ("accepted_without_files", {}, 202, (0, 0)),
            (
                "refused_with_files",
                {"attachments[0]filename": "notes.txt", "attachments[0]sha256": NOTES},
                400,
                (None, None),
            ),
        ]
    )
    def test_reports_the_attachments_of_a_send_in_a_form_body(
        self, mock_post, _flag, capture, _name, fields, expected_status, expected
    ):
        mock_post.configure_mock(**CDP_ACCEPTS)

        response = self._psak_client(["hog_flow:write"]).post(
            self.send_email_url, {**self._code_send(), **fields}, format="multipart"
        )

        assert response.status_code == expected_status, response.json()
        assert [
            (call.kwargs["properties"]["attachment_count"], call.kwargs["properties"]["attachment_bytes"])
            for call in capture.call_args_list
            if call.kwargs.get("event") == "transactional email api send"
        ] == [expected]

    @parameterized.expand(
        [
            ("below_the_key_limit", transactional_email.TRANSACTIONAL_EMAIL_KEY_LIMIT),
            ("winner_takes_the_last_key", 1),
        ]
    )
    def test_two_racing_first_sends_of_a_key_make_one_workflow(self, mock_post, _flag, _capture, _name, key_limit):
        self._cdp_accepts(mock_post)
        psak = self._psak_client(["hog_flow:write"])
        lookup = transactional_email.known_key
        lookups: list[str] = []

        def misses_the_winner_once(team_id: int, key: str) -> TransactionalEmailKey | None:
            lookups.append(key)
            return None if len(lookups) == 1 else lookup(team_id, key)

        with patch.object(transactional_email, "TRANSACTIONAL_EMAIL_KEY_LIMIT", key_limit):
            winner = psak.post(self.send_email_url, self._code_send(), format="json")
            with patch.object(transactional_email, "known_key", side_effect=misses_the_winner_once):
                loser = psak.post(self.send_email_url, self._code_send(), format="json")

        assert (winner.status_code, loser.status_code) == (status.HTTP_202_ACCEPTED, status.HTTP_202_ACCEPTED)
        first_url, second_url = (call.args[0] for call in mock_post.call_args_list)
        assert first_url == second_url
        assert TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).filter(key="welcome").count() == 1
        assert HogFlow.objects.filter(team=self.team, name="welcome").count() == 1

    @parameterized.expand(
        [
            ("code_send", "code", {}, (202, None, None, ["user@example.com"])),
            (
                "template_route_with_a_time",
                "template_route",
                {"scheduled_at": "2026-11-20T09:00:00Z"},
                (400, "validation_error", "scheduled_at", []),
            ),
        ]
    )
    def test_each_form_of_a_send_answers_without_a_rollout_flag(
        self, mock_post, flag, _capture, _name, form, extra, expected
    ):
        flag.return_value = False
        with FakeCdpApi().serving(mock_post) as cdp:
            if form == "template_route":
                response = self._send(self.client, "template", {**self.body, **extra})
            else:
                body = {**(self._code_send() if form == "code" else self._flat(self.body)), **extra}
                response = self.client.post(self.send_email_url, body, format="json")

        reply = response.json()
        answer = (
            response.status_code,
            reply.get("type"),
            reply.get("attr"),
            [payload["to"] for payload in cdp.received],
        )
        assert answer == expected, reply

    def _other_team_template(self) -> MessageTemplate:
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        template = MessageTemplate.objects.create(
            team=other_team,
            name="Other reset",
            content={"email": {"subject": "Reset", "html": "<p>Reset</p>"}},
            type="email",
        )
        sender = Integration.objects.create(
            team=other_team, kind="email", integration_id="other@example.com", config={"verified": True}
        )
        set_default_email_sender_if_unset(other_team.id, sender.id)
        make_transactional(other_team.id, template.id, user_id=self.user.id, from_integration_id=None)
        return template

    def test_making_a_template_transactional_creates_its_workflow_once(self, mock_post, _flag, _capture):
        template = self._template()
        url = f"/api/projects/{self.team.id}/messaging_templates/{template.id}/make_transactional/"

        first = self.client.post(url, {}, format="json")
        second = self.client.post(url, {}, format="json")

        assert first.status_code == status.HTTP_200_OK, first.json()
        hog_flow_id = first.json()["transactional_hog_flow_id"]
        assert second.json()["transactional_hog_flow_id"] == hog_flow_id
        assert second.json()["content"]["email"]["from"] == {"integrationId": self.sender.id}
        workflow = self._workflow(hog_flow_id)
        assert workflow["status"] == "active"
        assert workflow["origin_product"] == "transactional_emails"
        assert workflow["trigger"] == {"type": "api"}
        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows?type=transactional_email").json()
        assert {flow["id"] for flow in listed["results"]} == {str(self.hog_flow_id), hog_flow_id}

    @parameterized.expand(
        [
            ("marketing_template", "marketing_template"),
            ("deleted_marketing_category", "marketing_template"),
            ("template_without_subject", "template_not_sendable"),
            ("template_without_body", "template_not_sendable"),
            ("unverified_sender", "sender_unavailable"),
            ("custom_address_off_the_chosen_senders_domain", "template_not_sendable"),
        ]
    )
    def test_rejects_making_a_template_transactional_it_cannot_send(
        self, mock_post, _flag, _capture, case, expected_code
    ):
        template = self._template()
        body: dict[str, Any] = {}
        if case in ("marketing_template", "deleted_marketing_category"):
            template.message_category = MessageCategory.objects.create(
                team=self.team,
                key="news",
                name="News",
                category_type=MessageCategoryType.MARKETING,
                deleted=case == "deleted_marketing_category",
            )
        elif case == "template_without_subject":
            template.content = {"email": {"html": "<p>Hi</p>"}}
        elif case == "template_without_body":
            template.content = {"email": {"subject": "Hi"}}
        elif case == "unverified_sender":
            self.sender.config = {"verified": False}
            self.sender.save()
        elif case == "custom_address_off_the_chosen_senders_domain":
            self.sender.config = {"verified": True, "email": "hello@example.com", "domain": "example.com"}
            self.sender.save()
            other = Integration.objects.create(
                team=self.team,
                kind="email",
                integration_id="hello@example.org",
                config={"verified": True, "email": "hello@example.org", "domain": "example.org"},
            )
            sender = {"integrationId": self.sender.id, "email": "security@example.com"}
            template.content = {"email": {**template.content["email"], "from": sender}}
            body = {"from_integration_id": other.id}
        template.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/{template.id}/make_transactional/", body, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == expected_code
        template.refresh_from_db()
        assert template.transactional_hog_flow_id is None

    def _test_sender_template(self, sender: dict[str, str] | None = None, sensitive: bool = False) -> MessageTemplate:
        email: dict[str, Any] = {"subject": "Welcome", "html": "<p>Hi</p>"}
        if sender is not None:
            email["from"] = sender
        template = self._template({"email": email})
        template.sensitive = sensitive
        template.save()
        return template

    def _email_step(self, hog_flow_id: Any) -> dict:
        return next(a for a in HogFlow.objects.get(id=hog_flow_id).actions if a["id"] == "transactional_email")

    @parameterized.expand(
        [
            ("test_sender", None, True),
            ("sandbox_flag_off", "flag_off", False),
            ("organization_blocked", "blocked", False),
            ("sensitive_template", "sensitive", False),
            ("named_unverified_sender", "named", False),
        ]
    )
    @override_settings(WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED=True)
    def test_makes_a_template_transactional_on_the_test_sender_only_when_it_may_use_it(
        self, mock_post, flag, _capture, _name, case, on_test_sender
    ):
        unverified = self._without_a_verified_sender(unverified_sender=True)
        assert unverified is not None
        if case == "flag_off":
            flag.side_effect = lambda key, *args, **kwargs: key != SANDBOX_SENDER_FLAG
        elif case == "blocked":
            block_sandbox_sender_for_test(organization_id=self.organization.id)
        template = self._test_sender_template(
            {"email": "hello@example.org", "name": "Example"}, sensitive=case == "sensitive"
        )
        body = {"from_integration_id": unverified.id} if case == "named" else {}

        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/{template.id}/make_transactional/", body, format="json"
        )

        if not on_test_sender:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["code"] == "sender_unavailable"
            template.refresh_from_db()
            assert template.transactional_hog_flow_id is None
            return
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["sends_from_test_sender"] is True
        assert response.json()["content"]["email"]["from"] == {"email": "hello@example.org", "name": "Example"}
        step = self._email_step(response.json()["transactional_hog_flow_id"])
        assert step["type"] == "email_sandbox"
        assert len(self._sandbox_senders()) == 1
        assert step["config"]["inputs"]["email"]["value"]["subject"] == "Welcome"
        listed = self.client.get(f"/api/projects/{self.team.id}/messaging_templates/?transactional=true").json()
        assert {row["id"]: row["sends_from_test_sender"] for row in listed["results"]} == {
            str(self.template.id): False,
            str(template.id): True,
        }
        with self.captureOnCommitCallbacks(execute=True):
            saved = self.client.patch(
                f"/api/projects/{self.team.id}/messaging_templates/{template.id}/",
                {"content": {"email": {**response.json()["content"]["email"], "subject": "Welcome aboard"}}},
                format="json",
            )
        assert saved.status_code == status.HTTP_200_OK, saved.json()
        assert saved.json()["content"]["email"]["from"] == {"email": "hello@example.org", "name": "Example"}
        step = self._email_step(response.json()["transactional_hog_flow_id"])
        assert (step["type"], step["config"]["inputs"]["email"]["value"]["subject"]) == (
            "email_sandbox",
            "Welcome aboard",
        )

    @override_settings(WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED=True)
    @patch("posthog.models.integration.email.reload_integrations_on_workers")
    def test_verifying_a_domain_moves_test_sender_emails_onto_it(self, _reload, mock_post, _flag, _capture):
        self._without_a_verified_sender(unverified_sender=False)
        templates = {
            "welcome": self._test_sender_template({"email": "hello@example.org", "name": "Example"}),
            "billing": self._test_sender_template({"email": "billing@example.org"}),
            "no_address": self._test_sender_template(),
            "other_domain": self._test_sender_template({"email": "hello@example.net"}),
        }
        for template in templates.values():
            made = self.client.post(
                f"/api/projects/{self.team.id}/messaging_templates/{template.id}/make_transactional/", {}, format="json"
            )
            assert made.json()["sends_from_test_sender"] is True, made.json()
        assert [sender.created_by_id for sender in self._sandbox_senders()] == [self.user.id]
        other_domain_flow = MessageTemplate.objects.get(id=templates["other_domain"].id).transactional_hog_flow_id
        assert other_domain_flow is not None
        other_domain_version = HogFlow.objects.get(id=other_domain_flow).version
        welcome_flow_id = MessageTemplate.objects.get(id=templates["welcome"].id).transactional_hog_flow_id
        assert welcome_flow_id is not None
        welcome_flow = HogFlow.objects.get(id=welcome_flow_id)
        guard = {"id": "guard", "name": "Wait", "description": "", "type": "delay", "config": {"delay_duration": "1m"}}
        guarded_edges = [
            {"from": "trigger_node", "to": "guard", "type": "continue"},
            {"from": "guard", "to": "transactional_email", "type": "continue"},
            {"from": "transactional_email", "to": "exit_node", "type": "continue"},
        ]
        HogFlow.objects.filter(id=welcome_flow.id).update(
            actions=[welcome_flow.actions[0], guard, *welcome_flow.actions[1:]], edges=guarded_edges
        )
        MessageTemplate.objects.filter(id=templates["welcome"].id).update(
            draft_content={"email": {"subject": "Draft", "from": {"email": "hello@example.org"}}}
        )
        MessageTemplate.objects.filter(id=templates["billing"].id).update(
            draft_content={"email": {"subject": "Draft", "from": {"email": "billing@example.net"}}}
        )
        sender = Integration.objects.create(
            team=self.team,
            kind="email",
            integration_id="hello@example.org",
            config={"email": "hello@example.org", "domain": "example.org", "provider": "maildev", "verified": False},
        )

        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        with (
            patch("products.messaging.backend.services.transactional_email.publish_resource_edited") as published,
            patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers") as reloaded,
            self.captureOnCommitCallbacks(execute=True),
        ):
            verified = self.client.post(f"/api/projects/{self.team.id}/integrations/{sender.id}/email/verify/")

        assert verified.status_code == status.HTTP_200_OK, verified.json()
        moved_flows = sorted(
            str(MessageTemplate.objects.get(id=templates[name].id).transactional_hog_flow_id)
            for name in ("welcome", "billing", "no_address")
        )
        reloaded.assert_called_once_with(team_id=self.team.id, hog_flow_ids=moved_flows)
        # An editor open on a moved template is told to refresh, so it doesn't save the old sender over the move.
        assert {call.kwargs["resource_id"] for call in published.call_args_list} == {
            str(templates[name].id) for name in ("welcome", "billing", "no_address")
        }
        moved = {}
        for name, template in templates.items():
            shown = self.client.get(f"/api/projects/{self.team.id}/messaging_templates/{template.id}/").json()
            moved[name] = (
                shown["sends_from_test_sender"],
                shown["content"]["email"].get("from", {}).get("integrationId"),
            )
        assert moved == {
            "welcome": (False, sender.id),
            "billing": (False, sender.id),
            "no_address": (False, sender.id),
            "other_domain": (True, None),
        }
        assert HogFlow.objects.get(id=other_domain_flow).version == other_domain_version
        welcome_after = HogFlow.objects.get(id=welcome_flow.id)
        assert [action["id"] for action in welcome_after.actions] == [
            "trigger_node",
            "guard",
            "transactional_email",
            "exit_node",
        ]
        assert welcome_after.edges == guarded_edges
        # A draft saved before the move still publishes, because it moves too.
        draft = MessageTemplate.objects.get(id=templates["welcome"].id).draft_content
        assert draft is not None
        assert draft["email"]["from"] == {"email": "hello@example.org", "integrationId": sender.id}
        # A draft on a domain with no verified sender keeps its address rather than borrowing another domain's sender.
        other_draft = MessageTemplate.objects.get(id=templates["billing"].id).draft_content
        assert other_draft is not None
        assert other_draft["email"]["from"] == {"email": "billing@example.net"}

    @override_settings(WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED=True)
    def test_a_move_that_fails_is_reported_so_the_task_retries_it(self, mock_post, _flag, _capture):
        self._without_a_verified_sender(unverified_sender=False)
        template = self._test_sender_template({"email": "hello@example.org"})
        made = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/{template.id}/make_transactional/", {}, format="json"
        )
        assert made.json()["sends_from_test_sender"] is True, made.json()
        Integration.objects.create(
            team=self.team,
            kind="email",
            integration_id="hello@example.org",
            config={"email": "hello@example.org", "domain": "example.org", "provider": "maildev", "verified": True},
        )

        with patch(
            "products.messaging.backend.services.transactional_email.update_transactional_email_workflow",
            side_effect=OperationalError("connection reset"),
        ):
            with pytest.raises(TestSenderMovesFailed):
                move_test_sender_emails(self.team.id, "example.org")
        assert self._shown(template)["sends_from_test_sender"] is True

        assert move_test_sender_emails(self.team.id, "example.org") == 1
        assert self._shown(template)["sends_from_test_sender"] is False

    def _shown(self, template: MessageTemplate) -> dict[str, Any]:
        return self.client.get(f"/api/projects/{self.team.id}/messaging_templates/{template.id}/").json()

    @override_settings(WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED=True)
    def test_only_a_test_sender_template_keeps_an_address_without_a_sender(self, mock_post, _flag, _capture):
        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/",
            {"content": {"email": {"subject": "Reset", "html": "<p>Hi</p>", "from": {"email": "hi@example.org"}}}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "content__email__from__integrationId"

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_saving_a_transactional_template_writes_a_new_workflow_version(self, reload, mock_post, _flag, _capture):
        MessageTemplate.objects.filter(id=self.template.id).update(draft_content={"email": {"subject": "Draft"}})
        security = Integration.objects.create(
            team=self.team, kind="email", integration_id="security@example.com", config={"verified": True}
        )
        email_content = {
            "subject": "A new subject",
            "html": "<p>New</p>",
            # A templated address is only known at send time, so publish accepts it.
            "from": {"integrationId": security.id, "name": "PostHog Security", "email": "{{ variables.alias }}"},
            "replyTo": "security@example.com",
        }
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/",
                {"content": {"email": email_content}},
                format="json",
            )
            reload.assert_not_called()

        assert response.status_code == status.HTTP_200_OK, response.json()
        # Workers reload once the new version is committed, not only from inside the transaction.
        reload.assert_called_once_with(team_id=self.team.id, hog_flow_ids=[str(self.hog_flow_id)])
        workflow = self._workflow(self.hog_flow_id)
        assert workflow["version"] == 2
        email = workflow["actions"][1]["config"]["inputs"]["email"]["value"]
        assert (email["subject"], email["html"]) == ("A new subject", "<p>New</p>")
        assert email["from"] == {
            "integrationId": security.id,
            "name": "PostHog Security",
            "email": "{{ variables.alias }}",
        }
        assert email["replyTo"] == "security@example.com"
        assert response.json()["draft_content"] is None

    def test_saving_a_draft_leaves_the_sent_email_unchanged(self, mock_post, _flag, _capture):
        # A draft is work in progress, so one the send path would reject still saves.
        draft = {"templating": "liquid", "email": {"subject": "", "html": "<p>Half written</p>"}}

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/",
            {"draft_content": draft},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["draft_content"]["email"] == draft["email"]
        assert response.json()["content"]["email"]["subject"] == "Reset your password"
        assert self._workflow(self.hog_flow_id)["version"] == 1

    @parameterized.expand([("marketing_category",), ("no_email_content",)])
    def test_a_template_whose_workflow_was_deleted_takes_edits_it_could_not_send_with(
        self, mock_post, _flag, _capture, edit
    ):
        category = MessageCategory.objects.create(
            team=self.team, key="news", name="News", category_type=MessageCategoryType.MARKETING
        )
        body: dict[str, Any] = (
            {"message_category": str(category.id)} if edit == "marketing_category" else {"content": {}}
        )
        self.client.delete(f"/api/projects/{self.team.id}/hog_flows/{self.hog_flow_id}")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/", body, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["transactional_hog_flow_id"] is None

    def test_deleting_a_transactional_template_succeeds(self, mock_post, _flag, _capture):
        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/", {"deleted": True}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.template.refresh_from_db()
        assert self.template.deleted

    def test_tagging_a_transactional_template_leaves_its_workflow_untouched(self, mock_post, _flag, _capture):
        before = self._workflow(self.hog_flow_id)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/",
            {"tags": ["growth"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["tags"] == ["growth"]
        after = self._workflow(self.hog_flow_id)
        assert (after["version"], after["updated_at"]) == (before["version"], before["updated_at"])

    def test_click_tracking_setting_syncs_to_the_transactional_workflow(self, mock_post, _flag, _capture):
        url = f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/"

        opted_in = self.client.patch(url, {"sensitive": True, "click_tracking_enabled": True}, format="json")
        assert opted_in.status_code == status.HTTP_200_OK, opted_in.json()
        config = self._workflow(self.hog_flow_id)["actions"][1]["config"]
        assert config["sensitive"] is True
        assert config["click_tracking_enabled"] is True

        unprotected = self.client.patch(url, {"sensitive": False}, format="json")
        assert unprotected.status_code == status.HTTP_200_OK, unprotected.json()
        assert unprotected.json()["click_tracking_enabled"] is None
        config = self._workflow(self.hog_flow_id)["actions"][1]["config"]
        assert config["sensitive"] is False
        assert "click_tracking_enabled" not in config

        disabled = self.client.patch(url, {"click_tracking_enabled": False}, format="json")
        assert disabled.status_code == status.HTTP_200_OK, disabled.json()
        config = self._workflow(self.hog_flow_id)["actions"][1]["config"]
        assert config["click_tracking_enabled"] is False

    @parameterized.expand(
        [
            ("marketing_category", "marketing_template"),
            ("unverified_sender", "sender_unavailable"),
            ("another_projects_sender", "invalid_input"),
            ("custom_address_off_the_senders_domain", "invalid_input"),
            ("custom_address_that_is_not_an_address", "invalid_input"),
            ("custom_address_too_long", "max_length"),
            ("sender_without_an_id", "invalid_input"),
        ]
    )
    def test_rejects_an_update_that_would_stop_a_transactional_template_sending(
        self, mock_post, _flag, _capture, case, expected_code
    ):
        before = MessageTemplate.objects.get(id=self.template.id)
        if case == "marketing_category":
            category = MessageCategory.objects.create(
                team=self.team, key="news", name="News", category_type=MessageCategoryType.MARKETING
            )
            body: dict[str, Any] = {"message_category": str(category.id)}
        elif case == "sender_without_an_id":
            body = {"content": {"email": {**before.content["email"], "from": {"name": "Security"}}}}
        elif case.startswith("custom_address"):
            self.sender.config = {"verified": True, "email": "hello@example.com", "domain": "example.com"}
            self.sender.save()
            address = {
                "custom_address_off_the_senders_domain": "security@example.org",
                "custom_address_that_is_not_an_address": "Security team",
                "custom_address_too_long": f"{'a' * 250}@example.com",
            }[case]
            email = {**before.content["email"], "from": {"integrationId": self.sender.id, "email": address}}
            body = {"content": {"email": email}}
        else:
            other_team = (
                self.team if case == "unverified_sender" else self.create_team_with_organization(self.organization)
            )
            sender = Integration.objects.create(
                team=other_team, kind="email", integration_id="other@example.com", config={"verified": False}
            )
            email = {**before.content["email"], "from": {"integrationId": sender.id}}
            body = {"content": {"email": email}}

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/", body, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == expected_code
        after = MessageTemplate.objects.get(id=self.template.id)
        assert (after.message_category_id, after.content) == (None, before.content)
        assert self._workflow(self.hog_flow_id)["version"] == 1

    def _sender_client(self, sender: str) -> APIClient:
        if sender == "oauth":
            application = OAuthApplication.objects.create(
                name="email sender",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                algorithm="RS256",
                redirect_uris="https://example.com/callback",
                organization=self.organization,
                user=self.user,
            )
            token = OAuthAccessToken.objects.create(
                user=self.user,
                application=application,
                token=f"pha_{uuid4().hex}",
                scope="transactional_email:write",
                expires=timezone.now() + timedelta(hours=1),
                scoped_teams=[self.team.id],
            )
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
            return client
        if sender == "personal_api_key":
            token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="email", user=self.user, secure_value=hash_key_value(token), scopes=["transactional_email:write"]
            )
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            return client
        return self._psak_client(
            ["transactional_email:write"], created_by=self.user if sender == "key_creator" else None
        )

    @staticmethod
    def _first_code_sends(capture: MagicMock) -> list[CapturedFirstCodeSend]:
        return [
            CapturedFirstCodeSend(
                distinct_id=call.kwargs["distinct_id"],
                properties=call.kwargs["properties"],
                organization_id=call.kwargs["groups"]["organization"],
                project=call.kwargs["groups"]["project"],
            )
            for call in capture.call_args_list
            if call.kwargs["event"] == "email first code send"
        ]

    @parameterized.expand([("the_project", False), ("an_environment", True)])
    def test_the_first_code_send_of_a_project_is_reported_once_for_whoever_made_its_key_in(
        self, mock_post, _flag, capture, _name, in_environment
    ):
        self._cdp_accepts(mock_post)
        key_team = self.team
        if in_environment:
            key_team = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
            sender = Integration.objects.create(
                team=key_team, kind="email", integration_id="hello@example.com", config={"verified": True}
            )
            set_default_email_sender_if_unset(key_team.id, sender.id)
        psak = self._psak_client(["hog_flow:write"], created_by=self.user, team=key_team)
        url = f"/api/projects/{key_team.id}/messaging/send/email/"

        with self.captureOnCommitCallbacks(execute=True):
            first = psak.post(url, self._code_send(), format="json")
        with self.captureOnCommitCallbacks(execute=True):
            second = psak.post(url, self._code_send(), format="json")

        assert (first.status_code, second.status_code) == (status.HTTP_202_ACCEPTED, status.HTTP_202_ACCEPTED), (
            first.json()
        )
        assert self._first_code_sends(capture) == [
            CapturedFirstCodeSend(
                distinct_id=self.user.distinct_id,
                properties={"team_id": self.team.id, "addressed_by": "template_key"},
                organization_id=str(self.organization.id),
                project=str(self.team.uuid),
            )
        ]

    def test_a_template_send_by_id_counts_as_the_first_code_send(self, mock_post, _flag, capture):
        self._cdp_accepts(mock_post)

        with self.captureOnCommitCallbacks(execute=True):
            response = self._send(self._sender_client("key_creator"), "send_email", self.body)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert [sent.properties["addressed_by"] for sent in self._first_code_sends(capture)] == ["template_id"]

    @parameterized.expand(
        [
            (
                "a_replay",
                "key_creator",
                MagicMock(status_code=202, json=lambda: {"invocation_id": "a", "replayed": True}),
                202,
            ),
            ("a_key_nobody_made", "key_without_creator", None, 202),
            ("a_personal_api_key", "personal_api_key", None, 202),
            ("a_send_the_pipeline_refuses", "key_creator", MagicMock(status_code=429), 503),
        ]
    )
    def test_reports_no_first_code_send_for(
        self, mock_post, _flag, capture, _name, sender, pipeline_answer, expected_status
    ):
        self._cdp_accepts(mock_post)
        if pipeline_answer is not None:
            mock_post.return_value = pipeline_answer

        with self.captureOnCommitCallbacks(execute=True):
            response = self._sender_client(sender).post(self.send_email_url, self._code_send(), format="json")

        assert response.status_code == expected_status, response.json()
        assert self._first_code_sends(capture) == []

    @parameterized.expand(
        [
            ("raises", {"side_effect": RuntimeError("capture is down")}),
            ("drops_the_event", {"return_value": None}),
        ]
    )
    def test_a_first_code_send_that_fails_to_capture_leaves_it_to_a_later_send(
        self, mock_post, _flag, capture, _name, failure
    ):
        self._cdp_accepts(mock_post)
        psak = self._sender_client("key_creator")
        capture.configure_mock(**failure)

        with self.captureOnCommitCallbacks(execute=True):
            failed = psak.post(self.send_email_url, self._code_send(), format="json")
        capture.reset_mock(side_effect=True, return_value=True)
        with self.captureOnCommitCallbacks(execute=True):
            later = psak.post(self.send_email_url, self._code_send(), format="json")

        assert (failed.status_code, later.status_code) == (status.HTTP_202_ACCEPTED, status.HTTP_202_ACCEPTED)
        assert [sent.properties["addressed_by"] for sent in self._first_code_sends(capture)] == ["template_key"]

    def test_a_send_on_the_template_route_reports_no_first_code_send(self, mock_post, _flag, capture):
        self._cdp_accepts(mock_post)

        with self.captureOnCommitCallbacks(execute=True):
            response = self._send(self._sender_client("key_creator"), "send", self.body)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert self._first_code_sends(capture) == []
        assert not FirstCodeSend.objects.for_team(self.team.id).exists()

    def test_a_creator_deleted_before_the_callback_leaves_the_first_code_send_to_a_later_send(
        self, mock_post, _flag, capture
    ):
        self._cdp_accepts(mock_post)
        departed = User.objects.create_and_join(self.organization, "departed@example.com", None)
        departed_psak = self._psak_client(["hog_flow:write"], created_by=departed, label="departed")

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            departed_psak.post(self.send_email_url, self._code_send(), format="json")
        departed.delete()
        for callback in callbacks:
            callback()
        with self.captureOnCommitCallbacks(execute=True):
            self._sender_client("key_creator").post(self.send_email_url, self._code_send(), format="json")

        assert self._first_code_sends(capture) == [
            CapturedFirstCodeSend(
                distinct_id=self.user.distinct_id,
                properties={"team_id": self.team.id, "addressed_by": "template_key"},
                organization_id=str(self.organization.id),
                project=str(self.team.uuid),
            )
        ]

    def test_a_later_code_send_makes_no_first_code_send_insert(self, mock_post, _flag, _capture):
        self._cdp_accepts(mock_post)
        psak = self._sender_client("key_creator")
        with self.captureOnCommitCallbacks(execute=True):
            psak.post(self.send_email_url, self._code_send(), format="json")

        with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=True):
            response = psak.post(self.send_email_url, self._code_send(), format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert [
            query["sql"]
            for query in queries.captured_queries
            if 'INSERT INTO "messaging_firstcodesend"' in query["sql"]
        ] == []

    def test_reports_a_projects_first_code_send_once(self, _mock_post, _flag, _capture):
        environment = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        other_team = Team.objects.create(organization=self.organization)
        captured: list[int] = []

        def capture_for(team_id: int) -> Callable[[], bool]:
            def capture() -> bool:
                captured.append(team_id)
                return True

            return capture

        for team_id in (self.team.id, self.team.id, environment.id, other_team.id):
            report_first_code_send(team_id, capture_for(team_id))

        assert captured == [self.team.id, other_team.id]


@pytest.mark.ee
@patch(
    "products.messaging.backend.presentation.views.message_templates.posthoganalytics.feature_enabled",
    return_value=True,
)
@patch("posthog.plugins.plugin_server_api.internal_requests.post")
class TestTransactionalEmailWorkflowAccess(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        sender = Integration.objects.create(
            team=self.team, kind="email", integration_id="hello@example.com", config={"verified": True}
        )
        set_default_email_sender_if_unset(self.team.id, sender.id)
        self.template = MessageTemplate.objects.create(
            team=self.team,
            name="Password reset",
            content={"email": {"subject": "Reset your password", "html": "<p>Reset</p>"}},
            type="email",
            created_by=self.user,
        )
        self.hog_flow_id = make_transactional(
            self.team.id, self.template.id, user_id=self.user.id, from_integration_id=None
        )
        self._login_member("member@example.com", {str(self.hog_flow_id): "none"})

    def _login_member(self, email: str, levels: dict[str | None, str]) -> None:
        member = User.objects.create_and_join(self.organization, email, "testtest")
        membership_id = OrganizationMembership.objects.get(user=member, organization=self.organization).id
        for resource_id, access_level in levels.items():
            create_access_control(
                team_id=self.team.id,
                resource="hog_flow",
                resource_id=resource_id,
                access_level=access_level,
                organization_member_id=membership_id,
            )
        self.client.force_login(member)

    @parameterized.expand(
        [
            ("send", "post", "send/", {"to": "user@example.com"}),
            ("update", "patch", "", {"content": {"email": {"subject": "New", "html": "<p>New</p>"}}}),
            ("save_draft", "patch", "", {"draft_content": {"email": {"subject": "Draft", "html": "<p>Draft</p>"}}}),
        ]
    )
    def test_a_member_denied_the_workflow_cannot_send_or_change_it(self, mock_post, _flag, _name, method, suffix, body):
        url = f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/{suffix}"

        response = getattr(self.client, method)(url, body, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        mock_post.assert_not_called()

    def test_a_member_denied_the_workflow_cannot_send_code_under_its_template_key(self, mock_post, _flag):
        MessageTemplate.objects.filter(id=self.template.id).update(key="password-reset")

        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging/send/email/",
            {"to": "user@example.com", "template_key": "password-reset", "subject": "Hi", "html": "<p>Hi</p>"},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        mock_post.assert_not_called()

    def test_a_member_who_cannot_create_workflows_cannot_send_code_under_a_new_key(self, mock_post, _flag):
        self._login_member("viewer@example.com", {None: "viewer", str(self.hog_flow_id): "editor"})
        workflows_before = HogFlow.objects.filter(team=self.team).count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging/send/email/",
            {"to": "user@example.com", "template_key": "welcome", "subject": "Welcome", "html": "<p>Hi</p>"},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert HogFlow.objects.filter(team=self.team).count() == workflows_before
        assert not TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).exists()
        mock_post.assert_not_called()

    @parameterized.expand(
        [
            (operation, access)
            for operation in ("update", "make_transactional", "code_send")
            for access in ("restricted", "granted", "admin")
        ]
    )
    def test_workflow_changes_follow_property_access(
        self, mock_post, _flag, operation: str, access: PropertyAccess
    ) -> None:
        self.client.force_login(self.user)
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)
        mock_post.return_value = MagicMock(status_code=202, json=lambda: {"invocation_id": "invocation-1"})
        plain_template = MessageTemplate.objects.create(
            team=self.team,
            name="Receipt",
            content={"email": {"subject": "Receipt", "html": "<p>Receipt</p>"}},
            type="email",
            created_by=self.user,
        )
        workflows_before = HogFlow.objects.filter(team=self.team).count()

        if operation == "update":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/",
                {"content": {"email": {"subject": "New", "html": "<p>New</p>"}}},
                format="json",
            )
        elif operation == "make_transactional":
            response = self.client.post(
                f"/api/projects/{self.team.id}/messaging_templates/{plain_template.id}/make_transactional/",
                {},
                format="json",
            )
        else:
            response = self.client.post(
                f"/api/projects/{self.team.id}/messaging/send/email/",
                {"to": "user@example.com", "template_key": "welcome", "subject": "Welcome", "html": "<p>Hi</p>"},
                format="json",
            )

        self.template.refresh_from_db()
        plain_template.refresh_from_db()
        changed = {
            "update": self.template.content["email"]["subject"] == "New",
            "make_transactional": plain_template.transactional_hog_flow_id is not None,
            "code_send": HogFlow.objects.filter(team=self.team).count() == workflows_before + 1,
        }[operation]
        if access == "restricted":
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
            assert "property access" in response.json()["detail"].lower()
            assert not changed
            mock_post.assert_not_called()
        else:
            assert response.status_code < 300, response.json()
            assert changed

    @parameterized.expand([("unlinked", None), ("linked_to_a_deleted_workflow", uuid4())])
    def test_editor_access_to_one_workflow_cannot_create_another(self, mock_post, _flag, _name, linked_hog_flow_id):
        self._login_member("viewer@example.com", {None: "viewer", str(self.hog_flow_id): "editor"})
        template = MessageTemplate.objects.create(
            team=self.team,
            name="Welcome",
            content={"email": {"subject": "Welcome", "html": "<p>Hi</p>"}},
            type="email",
            transactional_hog_flow_id=linked_hog_flow_id,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/{template.id}/make_transactional/", {}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        template.refresh_from_db()
        assert template.transactional_hog_flow_id == linked_hog_flow_id
