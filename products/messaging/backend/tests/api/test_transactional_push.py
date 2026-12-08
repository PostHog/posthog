import json
import threading
from contextlib import ExitStack
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

import requests
from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIClient

from posthog import rate_limit
from posthog.auth import WorkloadAccessTokenAuthentication
from posthog.models import Organization, ProjectSecretAPIKey, Team
from posthog.models.instance_setting import override_instance_config
from posthog.models.integration import Integration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.utils import generate_random_token_personal, generate_random_token_secret
from posthog.plugins.plugin_server_api import (
    WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE,
    TransactionalPushDeadlineExceeded,
    TransactionalPushLookupsBusy,
    send_transactional_push,
    transactional_push_mac,
)
from posthog.redis import get_client
from posthog.token_bucket import Budget

from products.messaging.backend.models.message_category import MessageCategory, MessageCategoryType
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.presentation.views import message_templates, push_throttles
from products.messaging.backend.presentation.views.message_templates import (
    TRANSACTIONAL_PUSH_API_FLAG,
    MessageTemplatesViewSet,
)
from products.messaging.backend.services.push_digest import push_digest
from products.messaging.backend.services.transactional_email import make_transactional
from products.messaging.backend.services.transactional_push import (
    PUSH_BATCH_TIMEOUT_SECONDS,
    PUSH_FAILURES_BEFORE_PAUSE,
    PUSH_FAILURES_KEY,
    PUSH_PAUSE_SECONDS,
    PUSH_REQUESTS_PER_PROCESS,
    PUSH_SEND_TIMEOUT_SECONDS,
    _push_request,
    transactional_push_run_id,
)
from products.workflows.backend.facade.api import set_default_email_sender_if_unset
from products.workflows.backend.facade.models import HogFlow


def _reset_push_limits() -> None:
    client = get_client()
    keys = [*client.scan_iter("transactional_push_send:*"), PUSH_FAILURES_KEY]
    client.delete(*keys)


@patch(
    "products.messaging.backend.presentation.views.message_templates.posthoganalytics.feature_enabled",
    return_value=True,
)
class TestTransactionalPushTemplates(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.firebase = Integration.objects.create(team=self.team, kind="firebase", integration_id="my-app")
        self.templates_url = f"/api/projects/{self.team.id}/messaging_templates/"

    def _push(self, **overrides: Any) -> dict[str, Any]:
        return {
            "title": "Your order {{ variables.order_id }} shipped",
            "body": "Arriving {{ variables.eta }}",
            "channels": [self.firebase.id],
            **overrides,
        }

    def _template(self, push: dict[str, Any] | None = None, **fields: Any) -> MessageTemplate:
        return MessageTemplate.objects.create(
            team=self.team, name="Order shipped", type="push", content={"push": push or self._push()}, **fields
        )

    def _make_transactional(self, template: MessageTemplate) -> Any:
        return self.client.post(f"{self.templates_url}{template.id}/make_transactional/", {}, format="json")

    @parameterized.expand([("email", ["Welcome"]), ("push", ["Order shipped"]), (None, ["Order shipped", "Welcome"])])
    def test_the_template_list_filters_by_type(self, _flag, template_type, names):
        self._template()
        MessageTemplate.objects.create(team=self.team, name="Welcome", type="email", content={})

        response = self.client.get(self.templates_url, {"type": template_type} if template_type else {})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert sorted(template["name"] for template in response.json()["results"]) == names

    def test_making_a_push_template_transactional_creates_its_workflow_once(self, _flag):
        template = self._template()

        first = self._make_transactional(template)
        second = self._make_transactional(template)

        assert first.status_code == status.HTTP_200_OK, first.json()
        hog_flow_id = first.json()["transactional_hog_flow_id"]
        assert second.json()["transactional_hog_flow_id"] == hog_flow_id
        flow = HogFlow.objects.get(id=hog_flow_id)
        assert (flow.status, flow.origin_product, flow.trigger) == ("active", "transactional_push", {"type": "api"})
        assert flow.actions[1]["config"]["inputs"]["title"]["value"] == "Your order {{ variables.order_id }} shipped"
        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows?type=transactional_push").json()
        assert [row["id"] for row in listed["results"]] == [hog_flow_id]

    def test_a_push_template_is_made_transactional_only_while_the_push_flag_is_on(self, flag):
        flag.side_effect = lambda key, *args, **kwargs: key != TRANSACTIONAL_PUSH_API_FLAG
        template = self._template()

        response = self._make_transactional(template)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        template.refresh_from_db()
        assert template.transactional_hog_flow_id is None

    @parameterized.expand(
        [
            ("no_title", {"title": ""}, "template_not_sendable"),
            ("no_body", {"body": " "}, "template_not_sendable"),
            ("no_channel", {"channels": []}, "template_not_sendable"),
            ("more_apps_than_a_push_goes_through", {"channels": list(range(1, 12))}, "template_not_sendable"),
            ("marketing_category", {}, "marketing_template"),
        ]
    )
    def test_rejects_making_a_push_template_transactional_it_cannot_send(self, _flag, name, overrides, code):
        category = None
        if name == "marketing_category":
            category = MessageCategory.objects.create(
                team=self.team, key="news", name="News", category_type=MessageCategoryType.MARKETING
            )
        template = self._template(self._push(**overrides), message_category=category)

        response = self._make_transactional(template)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == code
        template.refresh_from_db()
        assert template.transactional_hog_flow_id is None

    @parameterized.expand(
        [
            ("email", "push", "This is an email template, not a push template."),
            ("push", "email", "This is a push template, not an email template."),
        ]
    )
    def test_refuses_a_template_of_another_type(self, _flag, template_type, expected_type, message):
        template = MessageTemplate.objects.create(team=self.team, name="Welcome", type=template_type, content={})

        response = self.client.post(
            f"{self.templates_url}{template.id}/make_transactional/", {"expected_type": expected_type}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "template_type_mismatch"
        assert response.json()["detail"] == message
        template.refresh_from_db()
        assert template.transactional_hog_flow_id is None

    @parameterized.expand([("template_send", "template"), ("send_email", "api")])
    def test_an_email_send_route_refuses_a_transactional_push_template(self, _flag, _name, route):
        template = self._template()
        self._make_transactional(template)
        url, body = (
            (f"{self.templates_url}{template.id}/send/", {})
            if route == "template"
            else (f"/api/projects/{self.team.id}/messaging/send/email/", {"template_id": str(template.id)})
        )

        with patch("posthog.plugins.plugin_server_api._post_within_deadline") as cdp_post:
            response = self.client.post(
                url, {**body, "to": "user@example.com", "identifiers": {"distinct_id": "user-1"}}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "template_not_sendable"
        cdp_post.assert_not_called()

    def _pak_client(self, scopes: list[str]) -> APIClient:
        raw_token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="make sendable", secure_value=hash_key_value(raw_token), scopes=scopes
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")
        return client

    @parameterized.expand(
        [
            ("email_scope", ["transactional_email:write"], False, True),
            ("push_send_scope", ["messaging:write"], False, False),
            ("email_and_push_send_scopes", ["transactional_email:write", "messaging:write"], False, True),
            ("workflow_scope", ["hog_flow:write"], True, True),
            ("workflow_read_scope", ["hog_flow:read"], False, False),
        ]
    )
    def test_each_kind_of_template_needs_its_own_scope_to_become_sendable(
        self, _flag, _name, scopes, converts_push, converts_email
    ):
        sender = Integration.objects.create(
            team=self.team, kind="email", integration_id="hello@example.com", config={"verified": True}
        )
        set_default_email_sender_if_unset(self.team.id, sender.id)
        email = MessageTemplate.objects.create(
            team=self.team, name="Reset", type="email", content={"email": {"subject": "Hi", "html": "<p>Hi</p>"}}
        )
        client = self._pak_client(scopes)

        unknown = client.post(f"{self.templates_url}{uuid4()}/make_transactional/", {}, format="json")

        for template, converts in ((self._template(), converts_push), (email, converts_email)):
            response = client.post(f"{self.templates_url}{template.id}/make_transactional/", {}, format="json")

            if converts:
                assert response.status_code == status.HTTP_200_OK, (template.type, response.json())
            else:
                # A key that can't convert this type can't tell the template from a missing one.
                assert (response.status_code, response.json()) == (unknown.status_code, unknown.json()), template.type
            template.refresh_from_db()
            assert (template.transactional_hog_flow_id is not None) is converts

    def test_the_email_scope_cannot_reach_a_push_that_is_already_sendable(self, _flag):
        template = self._template()
        linked = self._make_transactional(template).json()["transactional_hog_flow_id"]

        response = self._pak_client(["transactional_email:write"]).post(
            f"{self.templates_url}{template.id}/make_transactional/", {}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        template.refresh_from_db()
        assert str(template.transactional_hog_flow_id) == linked

    @parameterized.expand(
        [
            (
                "email_turned_push_after_its_scope_check",
                "email",
                False,
                "_require_send_scope",
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "email_turned_push_before_its_scope_check",
                "email",
                False,
                "dangerously_get_required_scopes",
                status.HTTP_404_NOT_FOUND,
            ),
            ("deleted_push_restored", "push", True, "dangerously_get_required_scopes", status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_a_template_that_changes_after_a_scope_check_is_not_made_sendable(
        self, _flag, _name, template_type, deleted, check_name, expected
    ):
        template = self._template(deleted=deleted)
        MessageTemplate.objects.filter(id=template.id).update(type=template_type)
        check = getattr(MessageTemplatesViewSet, check_name)

        def check_then_change(view: Any, *args: Any) -> Any:
            result = check(view, *args)
            MessageTemplate.objects.filter(id=template.id).update(type="push", deleted=False)
            return result

        with patch.object(MessageTemplatesViewSet, check_name, check_then_change):
            response = self._pak_client(["transactional_email:write"]).post(
                f"{self.templates_url}{template.id}/make_transactional/", {}, format="json"
            )

        assert response.status_code == expected, response.json()
        template.refresh_from_db()
        assert template.transactional_hog_flow_id is None

    @parameterized.expand(
        [
            ("email_scope", ["transactional_email:write"]),
            ("workflow_scope", ["hog_flow:write"]),
            ("email_and_workflow_scopes", ["transactional_email:write", "hog_flow:write"]),
            ("workflow_read_scope", ["hog_flow:read"]),
        ]
    )
    def test_another_organizations_key_cannot_tell_templates_apart(self, _flag, _name, scopes):
        other_team = Organization.objects.bootstrap(None)[2]
        push = MessageTemplate.objects.create(team=other_team, name="Push", type="push", content={"push": self._push()})
        email = MessageTemplate.objects.create(
            team=other_team, name="Email", type="email", content={"email": {"subject": "Hi", "html": "<p>Hi</p>"}}
        )
        client = self._pak_client(scopes)

        answers = [
            client.post(
                f"/api/projects/{other_team.id}/messaging_templates/{template_id}/make_transactional/",
                {},
                format="json",
            )
            for template_id in (push.id, email.id, uuid4())
        ]

        assert {answer.status_code for answer in answers} == {status.HTTP_403_FORBIDDEN}
        assert len({json.dumps(answer.json()) for answer in answers}) == 1, [answer.json() for answer in answers]

    @parameterized.expand([("email_scope", "transactional_email:write"), ("workflow_scope", "hog_flow:write")])
    def test_either_scope_gets_404_for_an_unknown_template(self, _flag, _name, scope):
        response = self._pak_client([scope]).post(
            f"{self.templates_url}{uuid4()}/make_transactional/", {}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()

    @parameterized.expand(
        [
            ("unchanged", {}, True),
            ("title", {"content__push__title": "Other"}, False),
            ("link", {"content__push__link": "https://example.net"}, False),
            ("data", {"content__push__data": {"a": "b"}}, False),
            ("channels", {"content__push__channels": []}, False),
            ("name", {"name": "Other"}, False),
            ("sensitive", {"sensitive": True}, False),
        ]
    )
    def test_a_push_that_changed_after_it_was_confirmed_is_not_made_sendable(self, _flag, _name, changes, converts):
        template = self._template()
        digest = push_digest(template)
        for path, value in changes.items():
            if path.startswith("content__"):
                template.content["push"][path.rsplit("__", 1)[1]] = value
            else:
                setattr(template, path, value)
        template.save()

        response = self.client.post(
            f"{self.templates_url}{template.id}/make_transactional/", {"confirmed_digest": digest}, format="json"
        )

        assert response.status_code == (status.HTTP_200_OK if converts else status.HTTP_409_CONFLICT), response.json()
        assert converts or response.json()["code"] == "template_changed"
        template.refresh_from_db()
        assert (template.transactional_hog_flow_id is not None) is converts

    def test_an_email_template_ignores_a_push_digest_as_it_did_before(self, _flag):
        sender = Integration.objects.create(
            team=self.team, kind="email", integration_id="hello@example.com", config={"verified": True}
        )
        set_default_email_sender_if_unset(self.team.id, sender.id)
        email = MessageTemplate.objects.create(
            team=self.team, name="Reset", type="email", content={"email": {"subject": "Hi", "html": "<p>Hi</p>"}}
        )

        response = self.client.post(
            f"{self.templates_url}{email.id}/make_transactional/", {"confirmed_digest": "not-its-digest"}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_the_digest_is_the_one_the_mcp_server_computes(self, _flag):
        # The same template and hash are in products/workflows/frontend/Transactional/push/pushContent.test.ts.
        template = MessageTemplate(
            id="0190f1d2-3c4b-7a5e-9f00-112233445566",
            name='Zoë "q" \\ \u2028 😀',
            type="push",
            sensitive=True,
            content={
                "push": {
                    "title": "a\n\t\u0001\u007f",
                    "body": "b",
                    "data": {"\uff5e": "x", "😀": "y", "a": "", "B": "1"},
                    "channels": [13, 2],
                }
            },
        )

        assert push_digest(template) == "6c63aea3fe3b7ee9216ca71246fa54610aa7b7b110242ecb8d9d96271528cd26"

    def test_a_workload_token_cannot_make_a_push_template_sendable(self, _flag):
        def authenticate(authenticator: Any, request: Any) -> Any:
            authenticator.scopes = ["transactional_email:write"]
            authenticator.organization_id = str(self.organization.id)
            authenticator.team_id = self.team.id
            authenticator.policy_id = str(uuid4())
            return (self.user, None)

        with patch.object(WorkloadAccessTokenAuthentication, "authenticate", authenticate):
            response = APIClient().post(
                f"{self.templates_url}{self._template().id}/make_transactional/", {}, format="json"
            )

        # Answered like a missing template, so the token can't learn that this ID is a push template.
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()

    @parameterized.expand([("edited", {}), ("deleted in the same request", {"deleted": True})])
    def test_a_transactional_template_cannot_change_between_email_and_push(self, _flag, _name, extra):
        template = self._template()
        self._make_transactional(template)

        response = self.client.patch(
            f"{self.templates_url}{template.id}/",
            {"type": "email", "content": {"email": {"subject": "Hi", "html": "<p>Hi</p>"}}, **extra},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        template.refresh_from_db()
        assert template.type == "push"

    def test_an_update_without_type_still_needs_a_push_title(self, _flag):
        template = self._template()

        response = self.client.patch(
            f"{self.templates_url}{template.id}/", {"content": {"push": self._push(title=" ")}}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        template.refresh_from_db()
        assert template.content["push"]["title"] == self._push()["title"]

    def test_saving_a_transactional_push_template_writes_a_new_workflow_version(self, _flag):
        template = self._template()
        hog_flow_id = self._make_transactional(template).json()["transactional_hog_flow_id"]

        response = self.client.patch(
            f"{self.templates_url}{template.id}/",
            {"content": {"push": self._push(title="Shipped!", link="myapp://orders")}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        flow = HogFlow.objects.get(id=hog_flow_id)
        assert flow.version == 2
        inputs = flow.actions[1]["config"]["inputs"]
        assert (inputs["title"]["value"], inputs["link"]["value"]) == ("Shipped!", "myapp://orders")

    @parameterized.expand(
        [
            ("another_projects_channel", "other_team", "channels"),
            ("an_email_sender_as_channel", "email", "channels"),
            ("push_without_title", "no_title", "title"),
        ]
    )
    def test_refuses_push_content_it_cannot_send(self, _flag, _name, case, field):
        push = self._push()
        if case == "other_team":
            other_team = Team.objects.create(organization=self.organization, name="Other")
            push["channels"] = [Integration.objects.create(team=other_team, kind="firebase", integration_id="x").id]
        elif case == "email":
            push["channels"] = [Integration.objects.create(team=self.team, kind="email", integration_id="a@b.co").id]
        else:
            push["title"] = ""

        response = self.client.post(
            self.templates_url, {"name": "Order shipped", "type": "push", "content": {"push": push}}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == f"content__push__{field}"


@patch("products.messaging.backend.presentation.views.message_templates.posthoganalytics.capture")
@patch(
    "products.messaging.backend.presentation.views.message_templates.posthoganalytics.feature_enabled",
    return_value=True,
)
@patch("posthog.plugins.plugin_server_api._post_within_deadline")
class TestTransactionalPushSend(APIBaseTest):
    def setUp(self):
        super().setUp()
        _reset_push_limits()
        self.addCleanup(_reset_push_limits)
        firebase = Integration.objects.create(team=self.team, kind="firebase", integration_id="my-app")
        self.template = MessageTemplate.objects.create(
            team=self.team,
            name="Order shipped",
            type="push",
            content={"push": {"title": "Shipped", "body": "On its way", "channels": [firebase.id]}},
        )
        self.hog_flow_id = make_transactional(
            self.team.id, self.template.id, user_id=self.user.id, from_integration_id=None
        )
        self.url = f"/api/projects/{self.team.id}/messaging/send/push/"
        self.body = {"template_id": str(self.template.id), "distinct_id": "user-1", "message_data": {"order": "42"}}

    def _psak_client(self, scopes: list[str]) -> APIClient:
        raw_token = generate_random_token_secret()
        ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="push",
            secure_value=hash_key_value(raw_token),
            scopes=scopes,
            mask_value=f"{raw_token[:4]}...{raw_token[-4:]}",
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")
        return client

    @parameterized.expand([("project_secret_key", False), ("personal_key", True)])
    def test_queues_the_push_for_the_person(self, mock_post, _flag, capture, _name, personal_key):
        scopes = ["messaging:write"]
        mock_post.return_value = MagicMock(status_code=202, json=lambda: {"invocation_id": "invocation-1"})
        if personal_key:
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(scopes)}")
        else:
            client = self._psak_client(scopes)

        with override_settings(CDP_TRANSACTIONAL_PUSH_API_URL="http://push-only"):
            response = client.post(self.url, self.body, format="json", headers={"Idempotency-Key": "order-42"})

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert response.json() == {"message_id": "invocation-1", "replayed": False}
        assert mock_post.call_args.args[0] == (
            f"http://push-only/api/projects/{self.team.id}/hog_flows/{self.hog_flow_id}/transactional_push"
        )
        assert json.loads(mock_post.call_args.kwargs["data"]) == {
            "distinct_id": "user-1",
            "variables": {"order": "42"},
            "idempotency_key": "order-42",
            "expected_channels": self.template.content["push"]["channels"],
        }
        token = mock_post.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        claims = WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE.verify(token)
        key = WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE.signing_keys()[0]
        assert (claims["team_id"], claims["hog_flow_id"], claims["person_mac"], claims["body_mac"]) == (
            self.team.id,
            str(self.hog_flow_id),
            transactional_push_mac(key, "person", b"user-1"),
            transactional_push_mac(key, "body", mock_post.call_args.kwargs["data"]),
        )
        assert "distinct_id_sha256" not in claims
        properties = capture.call_args.kwargs["properties"]
        assert (properties["outcome"], properties["authorized_by"], properties["auth_method"]) == (
            "queued",
            "messaging",
            "personal_api_key" if personal_key else "project_secret_api_key",
        )

    @parameterized.expand([("leading_space", " ada"), ("trailing_space", "ada ")])
    def test_sends_to_the_exact_distinct_id(self, mock_post, _flag, _capture, _name, distinct_id):
        mock_post.return_value = MagicMock(status_code=202, json=lambda: {"invocation_id": "invocation-1"})

        response = self.client.post(self.url, {**self.body, "distinct_id": distinct_id}, format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert json.loads(mock_post.call_args.kwargs["data"])["distinct_id"] == distinct_id

    def test_refuses_message_data_too_large_to_queue_before_calling_the_cdp_service(self, mock_post, _flag, _capture):
        response = self.client.post(
            self.url, {**self.body, "message_data": {"note": "a" * (1024 * 1024)}}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "content_too_large"
        mock_post.assert_not_called()

    @parameterized.expand(
        [
            ("email_send_scope", ["transactional_email:write"], False),
            ("read_only_workflow_scope", ["hog_flow:read"], False),
            ("workflow_scope", ["hog_flow:write"], False),
            ("personal_key_workflow_scope", ["hog_flow:write"], True),
        ]
    )
    def test_a_key_without_the_push_scope_cannot_send(self, mock_post, _flag, _capture, _name, scopes, personal_key):
        if personal_key:
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(scopes)}")
        else:
            client = self._psak_client(scopes)

        response = client.post(self.url, self.body, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        mock_post.assert_not_called()

    def test_is_hidden_while_the_push_flag_is_off(self, mock_post, flag, _capture):
        flag.side_effect = lambda key, *args, **kwargs: key != TRANSACTIONAL_PUSH_API_FLAG

        response = self.client.post(self.url, self.body, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_post.assert_not_called()

    def test_answers_an_email_template_like_a_missing_one(self, mock_post, _flag, _capture):
        email = MessageTemplate.objects.create(
            team=self.team, name="Email", type="email", content={"email": {"subject": "Hi", "html": "<p>Hi</p>"}}
        )

        as_email = self.client.post(self.url, {**self.body, "template_id": str(email.id)}, format="json")
        missing = self.client.post(self.url, {**self.body, "template_id": str(uuid4())}, format="json")

        assert (as_email.status_code, as_email.json()) == (missing.status_code, missing.json())
        assert as_email.status_code == status.HTTP_404_NOT_FOUND
        mock_post.assert_not_called()

    @parameterized.expand(
        [
            ("not_transactional", "template_not_transactional"),
            ("workflow_turned_off", "transactional_push_paused"),
            ("push_step_edited_in_the_workflow", "transactional_push_paused"),
        ]
    )
    def test_refuses_a_template_it_cannot_send(self, mock_post, _flag, _capture, case, code):
        template_id = self.template.id
        if case == "not_transactional":
            template_id = MessageTemplate.objects.create(
                team=self.team, name="Draft", type="push", content=self.template.content
            ).id
        elif case == "workflow_turned_off":
            HogFlow.objects.filter(id=self.hog_flow_id).update(status="draft")
        else:
            flow = HogFlow.objects.get(id=self.hog_flow_id)
            flow.actions[1]["config"]["inputs"]["body"]["value"] = "Not what the template says"
            HogFlow.objects.filter(id=self.hog_flow_id).update(actions=flow.actions)

        response = self.client.post(self.url, {**self.body, "template_id": str(template_id)}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == code
        mock_post.assert_not_called()

    @parameterized.expand([("unchanged", False), ("changed_after_review", True)])
    def test_sends_only_the_push_that_was_reviewed(self, mock_post, _flag, _capture, _name, changed):
        mock_post.return_value = _cdp_answer(202, {"invocation_id": "run-1"})
        reviewed = push_digest(MessageTemplate.objects.get(id=self.template.id))
        if changed:
            MessageTemplate.objects.filter(id=self.template.id).update(
                content={"push": {**self.template.content["push"], "body": "Changed"}}
            )

        response = self.client.post(self.url, {**self.body, "confirmed_digest": reviewed}, format="json")

        if changed:
            assert response.status_code == status.HTTP_409_CONFLICT, response.json()
            assert response.json()["code"] == "template_changed"
            mock_post.assert_not_called()
        else:
            assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
            sent = json.loads(mock_post.call_args.kwargs["data"])
            assert sent["expected_channels"] == self.template.content["push"]["channels"]

    def test_a_keyed_retry_gets_its_first_answer_after_the_workflow_is_turned_off(self, mock_post, _flag, _capture):
        HogFlow.objects.filter(id=self.hog_flow_id).update(status="draft")
        mock_post.return_value = _cdp_answer(202, {"status": "queued", "invocation_id": "run-1", "replayed": True})

        response = self.client.post(self.url, self.body, format="json", headers={"Idempotency-Key": "order-42"})

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert response.json() == {"message_id": "run-1", "replayed": True}

    @parameterized.expand(
        [
            ("quota_limited", 429, "quota_limited", status.HTTP_429_TOO_MANY_REQUESTS),
            ("in_flight", 409, "idempotency_key_in_flight", status.HTTP_409_CONFLICT),
            ("reused", 422, "idempotency_key_reused", status.HTTP_422_UNPROCESSABLE_ENTITY),
            ("pipeline_error", 500, "error", status.HTTP_503_SERVICE_UNAVAILABLE),
            ("too_large", 413, "Request entity too large", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_reports_a_send_the_pipeline_refuses(
        self, mock_post, _flag, capture, _name, cdp_status, cdp_error, expected_status
    ):
        mock_post.return_value = MagicMock(status_code=cdp_status, json=lambda: {"error": cdp_error})

        response = self.client.post(self.url, self.body, format="json")

        assert response.status_code == expected_status, response.json()
        assert capture.call_args.kwargs["properties"]["outcome"] in ("rejected", "unavailable")

    @parameterized.expand([("single", "push"), ("batch", "push_batch")])
    def test_a_push_waits_for_the_cdp_service_in_a_few_requests_at_most(self, mock_post, _flag, _capture, _name, route):
        url = f"/api/projects/{self.team.id}/messaging/send/{route}/"
        body: dict[str, Any] = dict(self.body)
        if route == "push_batch":
            body = {
                "template_id": body["template_id"],
                "recipients": [{"distinct_id": "user-1", "idempotency_key": str(uuid4())}],
            }
        with ExitStack() as held:
            for _ in range(PUSH_REQUESTS_PER_PROCESS):
                held.enter_context(_push_request())
            refused = self.client.post(url, body, format="json")
        mock_post.return_value = MagicMock(status_code=202, json=lambda: {"invocation_id": "invocation-1"})
        # More sends than there are places, so one that keeps its place is caught.
        sent = [self.client.post(url, body, format="json").status_code for _ in range(PUSH_REQUESTS_PER_PROCESS + 1)]

        assert refused.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, refused.json()
        assert refused.json()["code"] == "push_busy"
        assert set(sent) <= {status.HTTP_200_OK, status.HTTP_202_ACCEPTED}
        assert mock_post.call_count == len(sent)

    @parameterized.expand(
        [
            ("key", {"WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRETS": []}),
            ("url", {"CDP_TRANSACTIONAL_PUSH_API_URL": ""}),
        ]
    )
    def test_sends_nothing_while_push_is_not_configured(self, mock_post, _flag, _capture, _name, unset):
        with override_settings(**unset):
            response = self.client.post(self.url, self.body, format="json")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.json()
        mock_post.assert_not_called()

    def test_refuses_message_data_that_is_not_valid_json(self, mock_post, _flag, _capture):
        body = json.dumps({**self.body, "message_data": {"code": 1}}).replace('"code": 1', '"code": 1e309')

        response = self.client.post(self.url, body, content_type="application/json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        mock_post.assert_not_called()

    @parameterized.expand([("timeout", requests.ConnectTimeout), ("connection", requests.ConnectionError)])
    def test_stops_calling_a_cdp_service_that_keeps_failing(self, mock_post, _flag, _capture, _name, failure):
        mock_post.side_effect = failure()

        answers = [
            self.client.post(self.url, self.body, format="json").status_code
            for _ in range(PUSH_FAILURES_BEFORE_PAUSE + 2)
        ]

        assert set(answers) == {status.HTTP_503_SERVICE_UNAVAILABLE}
        assert mock_post.call_count == PUSH_FAILURES_BEFORE_PAUSE

    def test_a_failure_count_left_without_an_expiry_gets_one(self, mock_post, _flag, _capture):
        get_client().set(PUSH_FAILURES_KEY, PUSH_FAILURES_BEFORE_PAUSE - 1)
        mock_post.side_effect = requests.ConnectionError()

        self.client.post(self.url, self.body, format="json")

        assert int(get_client().get(PUSH_FAILURES_KEY) or 0) == PUSH_FAILURES_BEFORE_PAUSE
        assert 0 < get_client().ttl(PUSH_FAILURES_KEY) <= PUSH_PAUSE_SECONDS

    def test_refuses_message_data_that_is_not_valid_unicode(self, mock_post, _flag, _capture):
        body = json.dumps({**self.body, "message_data": {"code": "x"}}).replace('"x"', '"\\ud800"')

        response = self.client.post(self.url, body, content_type="application/json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "invalid_request"
        mock_post.assert_not_called()


class _DrippingCdpService(BaseHTTPRequestHandler):
    mode = "body"

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.mode == "redirect":
            # A large body behind a redirect, which a client that follows or drains redirects would read.
            self.send_response(307)
            self.send_header("Location", "http://example.com/")
            self.send_header("Content-Length", str(10 * 1024 * 1024))
            self.end_headers()
            for _ in range(10 * 1024):
                if self.server.stop.wait(0.01):  # type: ignore[attr-defined]
                    return
                self.wfile.write(b"x" * 1024)
            return
        if self.mode == "headers":
            # Each header arrives well within a read timeout, so only a deadline on the whole answer stops the wait.
            self.wfile.write(b"HTTP/1.1 202 Accepted\r\n")
            for i in range(100):
                if self.server.stop.wait(0.05):  # type: ignore[attr-defined]
                    return
                self.wfile.write(f"X-Slow-{i}: 1\r\n".encode())
                self.wfile.flush()
            return
        body = b'{"invocation_id": "invocation-1", "status": "queued", "replayed": false}'
        self.send_response(202)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        # Each byte arrives well within a read timeout, so only a deadline on the whole answer stops the wait.
        for byte in body:
            if self.server.stop.wait(0.05):  # type: ignore[attr-defined]
                return
            self.wfile.write(bytes([byte]))
            self.wfile.flush()

    def log_message(self, *args: Any) -> None:
        pass


class TestTransactionalPushTokenMacs(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "body",
                b'{"distinct_id": "ada", "variables": {}}',
                "1f97f1302ce3e854cde2f9b495dc7d583497ae0c481518cd99c1f9330180b3d3",
            ),
            ("person", b"ada", "20b4a609cb84676b25e0229b5e39b5582c0bc36655d92c6c7641f73ac4316ed9"),
        ]
    )
    def test_matches_the_mac_the_cdp_service_checks(self, purpose: Any, value: bytes, expected: str) -> None:
        # The same vectors are pinned in nodejs/src/cdp/services/hogflows/transactional-push.test.ts.
        assert transactional_push_mac("test-push-key", purpose, value) == expected


class TestTransactionalPushRunId(SimpleTestCase):
    @parameterized.expand(
        [
            ("ascii key", "order-42", "0d69a3eb-b3ee-585e-a7e9-5be650919edc"),
            ("non-ascii key", "commande-é-🚀", "86d8f4e0-911b-553d-bd54-c90858f0517d"),
        ]
    )
    def test_matches_the_run_id_the_cdp_service_gives(self, _name: str, key: str, expected: str) -> None:
        # Shared with the transactionalPushRunId test in the CDP service.
        flow_id = UUID("0190a4a8-0000-7000-8000-000000000001")

        assert str(transactional_push_run_id(7, flow_id, key)) == expected

    def test_gives_the_same_key_another_id_in_another_workflow(self) -> None:
        assert transactional_push_run_id(7, uuid4(), "k") != transactional_push_run_id(7, uuid4(), "k")


class TestTransactionalPushDeadline(SimpleTestCase):
    def _serve(self, mode: str) -> str:
        _DrippingCdpService.mode = mode
        server = ThreadingHTTPServer(("127.0.0.1", 0), _DrippingCdpService)
        server.stop = threading.Event()  # type: ignore[attr-defined]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.stop.set)  # type: ignore[attr-defined]
        return f"http://127.0.0.1:{server.server_port}"

    @parameterized.expand([("body",), ("headers",)])
    def test_gives_up_on_an_answer_still_arriving_at_the_deadline(self, mode: str) -> None:
        with override_settings(CDP_TRANSACTIONAL_PUSH_API_URL=self._serve(mode)):
            deadline = monotonic() + 0.3
            with self.assertRaises(TransactionalPushDeadlineExceeded):
                send_transactional_push(1, str(uuid4()), {"distinct_id": "user-1", "variables": {}}, deadline=deadline)

        assert monotonic() - deadline < 0.2

    def test_refuses_a_send_while_earlier_dns_lookups_still_hold_every_slot(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        lookups: list[str] = []

        def stalled_lookup(host: str, *args: Any, **kwargs: Any) -> Any:
            lookups.append(host)
            release.wait(5)
            raise OSError("stalled")

        def send() -> None:
            send_transactional_push(
                1, str(uuid4()), {"distinct_id": "user-1", "variables": {}}, deadline=monotonic() + 0.05
            )

        with (
            override_settings(CDP_TRANSACTIONAL_PUSH_API_URL="http://cdp-push.example.com"),
            patch("posthog.plugins.plugin_server_api.socket.getaddrinfo", side_effect=stalled_lookup),
            patch("posthog.plugins.plugin_server_api._push_dns_lookups", threading.BoundedSemaphore(2)),
        ):
            for _ in range(2):
                with self.assertRaises(TransactionalPushDeadlineExceeded):
                    send()
            with self.assertRaises(TransactionalPushLookupsBusy):
                send()

        assert len(lookups) == 2

    def test_gives_up_on_a_dns_lookup_still_running_at_the_deadline(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled_lookup(*args: Any, **kwargs: Any) -> Any:
            release.wait(5)
            raise OSError("stalled")

        with (
            override_settings(CDP_TRANSACTIONAL_PUSH_API_URL="http://cdp-push.example.com"),
            patch("posthog.plugins.plugin_server_api.socket.getaddrinfo", side_effect=stalled_lookup),
        ):
            deadline = monotonic() + 0.3
            with self.assertRaises(TransactionalPushDeadlineExceeded):
                send_transactional_push(1, str(uuid4()), {"distinct_id": "user-1", "variables": {}}, deadline=deadline)

        assert monotonic() - deadline < 0.2

    def test_returns_a_redirect_without_reading_its_body(self) -> None:
        with override_settings(CDP_TRANSACTIONAL_PUSH_API_URL=self._serve("redirect")):
            started = monotonic()
            response = send_transactional_push(
                1, str(uuid4()), {"distinct_id": "user-1", "variables": {}}, deadline=monotonic() + 2
            )

        assert (response.status_code, response.content) == (307, b"")
        assert monotonic() - started < 1


def _cdp_answer(cdp_status: int, body: dict[str, Any]) -> MagicMock:
    return MagicMock(status_code=cdp_status, json=lambda: body)


@patch("products.messaging.backend.presentation.views.message_templates.posthoganalytics.capture")
@patch(
    "products.messaging.backend.presentation.views.message_templates.posthoganalytics.feature_enabled",
    return_value=True,
)
@patch("posthog.plugins.plugin_server_api._post_within_deadline")
class TestTransactionalPushBatchSend(APIBaseTest):
    def setUp(self):
        super().setUp()
        _reset_push_limits()
        self.addCleanup(_reset_push_limits)
        firebase = Integration.objects.create(team=self.team, kind="firebase", integration_id="my-app")
        self.template = MessageTemplate.objects.create(
            team=self.team,
            name="Order shipped",
            type="push",
            content={"push": {"title": "Shipped", "body": "On its way", "channels": [firebase.id]}},
        )
        self.hog_flow_id = make_transactional(
            self.team.id, self.template.id, user_id=self.user.id, from_integration_id=None
        )
        self._key(["messaging:write"])
        self.url = f"/api/projects/{self.team.id}/messaging/send/push_batch/"

    def _key(self, scopes: list[str], team: Team | None = None) -> None:
        raw_token = generate_random_token_secret()
        ProjectSecretAPIKey.objects.create(
            team=team or self.team,
            label=raw_token[-20:],
            secure_value=hash_key_value(raw_token),
            scopes=scopes,
            mask_value=f"{raw_token[:4]}...{raw_token[-4:]}",
        )
        self.psak = APIClient()
        self.psak.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")

    def _id(self, key: str) -> str:
        return str(transactional_push_run_id(self.team.id, self.hog_flow_id, key))

    def _recipients(self, count: int) -> list[dict[str, Any]]:
        return [{"distinct_id": f"user-{index}", "idempotency_key": f"key-{index}"} for index in range(count)]

    def _batch(self, recipients: list[dict[str, Any]], **fields: Any) -> Any:
        body = {"template_id": str(self.template.id), "recipients": recipients, **fields}
        return self.psak.post(self.url, body, format="json")

    def _answer_by_key(self, answers: dict[str, MagicMock]) -> Any:
        def answer(url: str, data: bytes, **kwargs: Any) -> MagicMock:
            key = json.loads(data)["idempotency_key"]
            return answers.get(key) or _cdp_answer(202, {"invocation_id": self._id(key)})

        return answer

    def test_each_recipient_is_sent_on_its_own_and_fails_only_its_own_result(self, mock_post, _flag, capture):
        mock_post.side_effect = self._answer_by_key(
            {
                "key-1": _cdp_answer(422, {"error": "idempotency_key_reused"}),
                "key-2": _cdp_answer(500, {"error": "internal_error"}),
                "key-3": _cdp_answer(202, {"invocation_id": self._id("key-3"), "replayed": True}),
                "key-4": _cdp_answer(202, {}),
            }
        )
        recipients = self._recipients(5)
        recipients[0]["message_data"] = {"order": "own"}

        response = self._batch(recipients, message_data={"order": "shared", "eta": "today"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {
            "results": [
                {"message_id": self._id("key-0"), "status": "queued", "replayed": False},
                {
                    "message_id": self._id("key-1"),
                    "error": {
                        "code": "idempotency_key_reused",
                        "detail": response.json()["results"][1]["error"]["detail"],
                        "status": 422,
                        "retryable": False,
                    },
                },
                {
                    "message_id": self._id("key-2"),
                    "error": {
                        "code": "delivery_unavailable",
                        "detail": response.json()["results"][2]["error"]["detail"],
                        "status": 503,
                        "retryable": True,
                    },
                },
                {"message_id": self._id("key-3"), "status": "queued", "replayed": True},
                {
                    "message_id": self._id("key-4"),
                    "error": response.json()["results"][2]["error"],
                },
            ]
        }
        payloads = sorted(
            (json.loads(call.kwargs["data"]) for call in mock_post.call_args_list), key=lambda p: p["distinct_id"]
        )
        assert payloads[0] == {
            "distinct_id": "user-0",
            "variables": {"order": "own", "eta": "today"},
            "idempotency_key": "key-0",
            "expected_channels": self.template.content["push"]["channels"],
        }
        assert payloads[1]["variables"] == {"order": "shared", "eta": "today"}
        tokens = [
            WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE.verify(
                call.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
            )
            for call in mock_post.call_args_list
        ]
        key = WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE.signing_keys()[0]
        assert {token["person_mac"] for token in tokens} == {
            transactional_push_mac(key, "person", p["distinct_id"].encode()) for p in payloads
        }
        assert len({token["jti"] for token in tokens}) == len(tokens)
        assert all(
            call.args[0].endswith(f"/hog_flows/{self.hog_flow_id}/transactional_push")
            for call in mock_post.call_args_list
        )
        outcomes = sorted(call.kwargs["properties"]["outcome"] for call in capture.call_args_list)
        assert outcomes == ["queued", "rejected", "replayed", "unavailable", "unavailable"]

    @parameterized.expand(
        [
            ("quota", 429, {"error": "quota_limited"}, status.HTTP_429_TOO_MANY_REQUESTS, "quota_limited"),
            ("pipeline_down", 500, {"error": "internal_error"}, status.HTTP_503_SERVICE_UNAVAILABLE, None),
        ]
    )
    def test_a_refusal_every_recipient_gets_refuses_the_whole_batch(
        self, mock_post, _flag, _capture, _name, cdp_status, body, expected_status, code
    ):
        mock_post.return_value = _cdp_answer(cdp_status, body)

        response = self._batch(self._recipients(3))

        assert response.status_code == expected_status, response.json()
        assert "results" not in response.json()
        if code:
            assert response.json()["code"] == code

    def test_a_batch_stops_sending_at_its_deadline(self, mock_post, _flag, _capture):
        clock = [0.0]

        def stall(url: str, data: bytes, **kwargs: Any) -> MagicMock:
            clock[0] += 31
            return _cdp_answer(202, {"invocation_id": self._id(json.loads(data)["idempotency_key"])})

        mock_post.side_effect = stall
        module = "products.messaging.backend.services.transactional_push"

        with (
            patch(f"{module}.PUSH_BATCH_PARALLEL_REQUESTS", 1),
            patch(f"{module}.time.monotonic", side_effect=lambda: clock[0]),
            patch("posthog.plugins.plugin_server_api.monotonic", side_effect=lambda: clock[0]),
        ):
            response = self._batch(self._recipients(3))

        assert response.status_code == status.HTTP_200_OK, response.json()
        results = response.json()["results"]
        assert [result.get("status") or result["error"]["code"] for result in results] == [
            "queued",
            "delivery_unavailable",
            "delivery_unavailable",
        ]
        assert results[1]["error"]["retryable"] is True
        assert mock_post.call_count == 1

    @parameterized.expand(
        [
            ("refused_connection", requests.ConnectionError, PUSH_SEND_TIMEOUT_SECONDS, 1),
            ("own_deadline", TransactionalPushDeadlineExceeded, PUSH_SEND_TIMEOUT_SECONDS, 1),
            # This process ran out of address lookups, which says nothing about the push service.
            ("busy_address_lookups", TransactionalPushLookupsBusy, PUSH_SEND_TIMEOUT_SECONDS, 0),
            # Each call may run longer than the batch, so the batch's time limit is what cuts it short.
            ("batch_time_limit", TransactionalPushDeadlineExceeded, PUSH_BATCH_TIMEOUT_SECONDS + 1, 0),
        ]
    )
    def test_a_batch_whose_every_call_fails_counts_once_toward_the_pause(
        self, mock_post, _flag, _capture, _name, failure, send_timeout, counted
    ):
        mock_post.side_effect = failure()

        with patch("products.messaging.backend.services.transactional_push.PUSH_SEND_TIMEOUT_SECONDS", send_timeout):
            response = self._batch(self._recipients(PUSH_FAILURES_BEFORE_PAUSE + 5))

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.json()
        assert int(get_client().get(PUSH_FAILURES_KEY) or 0) == counted

    def test_a_turned_off_workflow_refuses_the_batch(self, mock_post, _flag, _capture):
        HogFlow.objects.filter(id=self.hog_flow_id).update(status="draft")
        mock_post.return_value = _cdp_answer(400, {"error": "not_sendable"})

        response = self._batch(self._recipients(2))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "transactional_push_paused"

    @parameterized.expand([("at_the_cap", 0, True), ("one_byte_over", 1, False)])
    def test_shared_message_data_is_capped_like_the_email_batch(self, mock_post, _flag, _capture, _name, extra, sent):
        mock_post.side_effect = self._answer_by_key({})
        # Two bytes per "é", so a count of characters would let more through.
        shared = {"note": "é" * 100}
        shared["note"] += "x" * (256 * 1024 - len(json.dumps(shared, ensure_ascii=False).encode()) + extra)

        response = self._batch(self._recipients(2), message_data=shared)

        if sent:
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert mock_post.call_count == 2
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["code"] == "content_too_large"
            assert "256 KiB" in response.json()["detail"]
            mock_post.assert_not_called()

    @parameterized.expand(
        [
            ("at_the_cap", 0, {}, True),
            ("one_byte_over", 1, {}, False),
            # Counted once for the batch and once for the recipient, as the email batch does.
            ("at_the_cap_overriding_a_shared_key", 0, {"note": "own"}, True),
            ("one_byte_over_overriding_a_shared_key", 1, {"note": "own"}, False),
        ]
    )
    def test_all_copies_of_a_batch_are_capped_like_the_email_batch(
        self, mock_post, _flag, _capture, _name, extra, own, sent
    ):
        mock_post.side_effect = self._answer_by_key({})

        def size(value: dict[str, Any]) -> int:
            return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

        # Four bytes each, so a count of characters would let more through.
        shared = {"note": "😀" * 40_000}
        recipients = self._recipients(100)
        first = {**own, "pad": ""}
        rest = 16 * 1024 * 1024 - 100 * size(shared) - 99 * size({}) - size(first)
        assert rest >= 0
        recipients[0]["message_data"] = {**first, "pad": "x" * (rest + extra)}

        response = self._batch(recipients, message_data=shared)

        if sent:
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert mock_post.call_count == 100
        else:
            assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, response.json()
            assert response.json()["code"] == "content_too_large"
            mock_post.assert_not_called()

    @parameterized.expand(
        [
            (
                "duplicate_key",
                [{"distinct_id": "a", "idempotency_key": "k"}, {"distinct_id": "b", "idempotency_key": "k"}],
            ),
            ("missing_key", [{"distinct_id": "a"}]),
            ("too_many", [{"distinct_id": f"u{i}", "idempotency_key": f"k{i}"} for i in range(101)]),
            ("empty", []),
        ]
    )
    def test_refuses_a_batch_with_invalid_recipients(self, mock_post, _flag, _capture, _name, recipients):
        response = self._batch(recipients)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        mock_post.assert_not_called()

    def test_refuses_an_oversized_batch_before_reading_who_sent_it(self, mock_post, _flag, _capture):
        body = {"template_id": str(self.template.id), "recipients": self._recipients(5)}

        with patch.object(message_templates, "PUSH_BATCH_BODY_MAX_BYTES", 100):
            response = APIClient().post(self.url, body, format="json")

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, response.json()
        mock_post.assert_not_called()

    def test_a_batch_spends_one_send_per_recipient(self, mock_post, _flag, _capture):
        mock_post.side_effect = self._answer_by_key({})
        rate_limit.is_rate_limit_enabled.cache_clear()
        rate_limit.get_team_allow_list.cache_clear()
        self.addCleanup(rate_limit.is_rate_limit_enabled.cache_clear)
        self.addCleanup(rate_limit.get_team_allow_list.cache_clear)

        with (
            override_instance_config("RATE_LIMIT_ENABLED", True),
            patch.object(push_throttles, "TRANSACTIONAL_PUSH_SEND_BUDGET", Budget(burst=5, per_hour=5)),
        ):
            spent = self._batch(self._recipients(3))
            refused = self._batch(self._recipients(3))

        assert spent.status_code == status.HTTP_200_OK, spent.json()
        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert mock_post.call_count == 3

    @parameterized.expand(
        [("project_path", "/api/projects/{team_id}/messaging/send/"), ("key_scoped_path", "/api/messaging/send/")]
    )
    def test_push_and_email_sends_do_not_spend_each_others_limit(self, mock_post, _flag, _capture, _name, base):
        mock_post.side_effect = self._answer_by_key({})
        rate_limit.is_rate_limit_enabled.cache_clear()
        rate_limit.get_team_allow_list.cache_clear()
        self.addCleanup(rate_limit.is_rate_limit_enabled.cache_clear)
        self.addCleanup(rate_limit.get_team_allow_list.cache_clear)
        self._key(["messaging:write", "transactional_email:write"])
        base = base.format(team_id=self.team.id)

        def answer(route: str) -> int:
            body: dict[str, Any] = {"template_id": str(self.template.id), "distinct_id": "u", "to": "a@example.com"}
            if route == "push_batch":
                body = {"template_id": str(self.template.id), "recipients": self._recipients(2)}
            return self.psak.post(f"{base}{route}/", body, format="json").status_code

        with (
            override_instance_config("RATE_LIMIT_ENABLED", True),
            patch.object(push_throttles, "TRANSACTIONAL_PUSH_SEND_BUDGET", Budget(burst=2, per_hour=2)),
            patch.object(message_templates, "TRANSACTIONAL_EMAIL_SEND_FLOOR", Budget(burst=2, per_hour=2)),
        ):
            pushes = [answer(route) for route in ("push_batch", "push", "push_batch")]
            emails = [answer("email") for _ in range(3)]

        assert pushes == [status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS, status.HTTP_429_TOO_MANY_REQUESTS]
        # A push template is refused by the email route, but the request counts.
        assert emails == [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]

    def test_a_batch_for_a_template_it_cannot_send_spends_only_its_request(self, mock_post, _flag, _capture):
        mock_post.side_effect = self._answer_by_key({})
        rate_limit.is_rate_limit_enabled.cache_clear()
        self.addCleanup(rate_limit.is_rate_limit_enabled.cache_clear)

        def send(template_id: str) -> int:
            return self.client.post(
                self.url, {"template_id": template_id, "recipients": self._recipients(3)}, format="json"
            ).status_code

        with (
            override_instance_config("RATE_LIMIT_ENABLED", True),
            patch.object(push_throttles, "TRANSACTIONAL_PUSH_SEND_BUDGET", Budget(burst=4, per_hour=4)),
        ):
            answers = [send(str(uuid4())), send(str(self.template.id))]

        assert answers == [status.HTTP_404_NOT_FOUND, status.HTTP_200_OK]

    @parameterized.expand([("session",), ("oauth",), ("workload",), ("new_personal_key_each_send",)])
    def test_a_caller_without_a_project_key_is_limited_too(self, mock_post, _flag, _capture, caller):
        mock_post.side_effect = self._answer_by_key({})
        rate_limit.is_rate_limit_enabled.cache_clear()
        self.addCleanup(rate_limit.is_rate_limit_enabled.cache_clear)
        client = self.client
        if caller == "oauth":
            application = OAuthApplication.objects.create(
                name="app",
                client_type=OAuthApplication.CLIENT_PUBLIC,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback",
                algorithm="RS256",
                organization=self.organization,
                user=self.user,
            )
            token = OAuthAccessToken.objects.create(
                user=self.user,
                application=application,
                token="pha_test",
                expires=timezone.now() + timedelta(hours=1),
                scope="messaging:write hog_flow:write",
            )
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")

        def send(number: int) -> int:
            # A workload can mint a new token for every send.
            if caller == "workload":
                client.credentials(HTTP_AUTHORIZATION=f"Bearer workload-token-{number}")
            if caller == "new_personal_key_each_send":
                key = self.create_personal_api_key_with_scopes(["messaging:write"])
                client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
            return client.post(
                self.url, {"template_id": str(self.template.id), "recipients": self._recipients(3)}, format="json"
            ).status_code

        def authenticate_workload(authenticator: Any, request: Any) -> Any:
            if caller != "workload":
                return None
            authenticator.scopes = ["messaging:write"]
            authenticator.organization_id = str(self.organization.id)
            authenticator.team_id = self.team.id
            authenticator.policy_id = str(uuid4())
            return (self.user, None)

        if caller in ("workload", "new_personal_key_each_send"):
            client = APIClient()
        with (
            override_instance_config("RATE_LIMIT_ENABLED", True),
            patch.object(push_throttles, "TRANSACTIONAL_PUSH_SEND_BUDGET", Budget(burst=3, per_hour=3)),
            patch.object(WorkloadAccessTokenAuthentication, "authenticate", authenticate_workload),
        ):
            answers = [send(number) for number in range(2)]

        assert answers == [status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @parameterized.expand(
        [
            ("push_key", ["messaging:write"], None, status.HTTP_200_OK),
            ("email_key", ["transactional_email:write"], None, status.HTTP_403_FORBIDDEN),
            ("other_project", ["messaging:write"], "other", status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_a_project_key_sends_on_the_path_without_a_project(
        self, mock_post, _flag, _capture, _name, scopes, team, expected
    ):
        mock_post.side_effect = self._answer_by_key({})
        self._key(scopes, Team.objects.create(organization=self.organization, name="other") if team else self.team)

        answers = [
            self.psak.post(
                "/api/messaging/send/push_batch/",
                {"template_id": str(self.template.id), "recipients": self._recipients(2)},
                format="json",
            ),
            self.psak.post(
                "/api/messaging/send/push/",
                {"template_id": str(self.template.id), "distinct_id": "a"},
                format="json",
                headers={"Idempotency-Key": "single"},
            ),
        ]

        single = status.HTTP_202_ACCEPTED if expected == status.HTTP_200_OK else expected
        assert [answer.status_code for answer in answers] == [expected, single], [a.json() for a in answers]
