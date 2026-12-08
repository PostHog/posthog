import re
import copy
import json
import time
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import unquote, urlparse
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_person, flush_persons_and_events
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from botocore.exceptions import ClientError
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.constants import AvailableFeature
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models.integration.email import EmailProviderBusy
from posthog.models.organization import OrganizationMembership
from posthog.rate_limit import EmailSenderCreateThrottle

from products.access_control.backend.models.access_control import AccessControl
from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.cohorts.backend.models.cohort import Cohort
from products.messaging.backend.facade.provider_imports import check_domain_setup, get_provider_import_run
from products.messaging.backend.models.email_hard_bounce import EmailHardBounce
from products.messaging.backend.models.message_category import MessageCategory
from products.messaging.backend.models.message_preferences import (
    ALL_MESSAGE_PREFERENCE_CATEGORY_ID,
    MessageRecipientPreference,
)
from products.messaging.backend.models.message_suppression import MessageSuppression, SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ProviderImportRun, ProviderImportStatus
from products.messaging.backend.models.transactional_email_key import TransactionalEmailKey
from products.messaging.backend.provider_imports import contacts, resend, runs
from products.messaging.backend.provider_imports.base import (
    ImportAccessLost,
    ImportCredentialsInvalid,
    ImportProviderUnavailable,
    ImportStepBlocked,
    ImportStepError,
)
from products.messaging.backend.provider_imports.liquid_text import literal_liquid
from products.messaging.backend.provider_imports.resend_templates import convert_template, convert_text
from products.messaging.backend.services import resend_client
from products.messaging.backend.services.suppression import remove_suppressions
from products.messaging.backend.temporal import (
    client as temporal_client,
    workflow as temporal_workflow,
)
from products.messaging.backend.tests.people_import_recorder import PeopleImportRecorder
from products.workflows.backend.facade.contracts import ContactsCaptureFailed
from products.workflows.backend.facade.people_import import import_contact_chunk
from products.workflows.backend.facade.workflows import get_workflow

# A contacts run must import who opted out or bounced in Resend too.
OPT_OUT_STEPS = ["suppressions", "opt_outs", "topic_opt_outs"]
FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "resend_account.json").read_text())
ALL_STEPS = ["topics", "suppressions", "opt_outs", "topic_opt_outs", "templates", "automations", "domains"]
API_KEY = "re_full_access_key"


def _sync_email_template() -> None:
    sync_template_to_db(
        {
            **MOCK_NODE_TEMPLATES[0],
            "id": "template-email",
            "name": "Email",
            "inputs_schema": [{"key": "email", "type": "native_email", "label": "Email", "required": True}],
        }
    )


def _import_contacts() -> dict[str, float]:
    return {
        outcome: REGISTRY.get_sample_value(
            "messaging_provider_import_contacts_total", {"provider": "resend", "step": "contacts", "outcome": outcome}
        )
        or 0
        for outcome in ("imported", "failed")
    }


class FakeResend:
    """Answers `requests.get` the way Resend's public API docs describe, from the invented fixtures."""

    def __init__(self, page_size: int = 100) -> None:
        self.data: dict[str, Any] = {
            key: list(value) if isinstance(value, list) else value for key, value in FIXTURES.items()
        }
        self.page_size = page_size
        self.calls: list[str] = []
        # Path to a queue of status codes to answer with before the normal response.
        self.failures: dict[str, list[tuple[int, dict[str, str]]]] = {}

    def get(self, url: str, params: dict | None = None, **_: Any) -> MagicMock:
        path = urlparse(url).path
        params = params or {}
        self.calls.append(path)
        if self.failures.get(path):
            status, headers = self.failures[path].pop(0)
            return self._response(status, {"name": "rate_limit_exceeded", "message": "Too many"}, headers)
        if match := re.fullmatch(r"/segments/([^/]+)/contacts", path):
            members = set(self.data["segment_contacts"].get(match.group(1), []))
            return self._page([row for row in self.data["contacts"] if row["id"] in members], params)
        if match := re.fullmatch(r"/contacts/([^/]+)/topics", path):
            return self._page(self.data["contact_topics"].get(match.group(1), []), params)
        if match := re.fullmatch(r"/contacts/([^/]+)", path):
            for row in self.data["contacts"]:
                if row["id"] == match.group(1):
                    return self._response(200, {**row, "properties": self.data["contact_properties"].get(row["id"])})
            return self._response(404, {"name": "not_found", "message": "Not found"})
        if match := re.fullmatch(r"/(templates|domains|automations|segments)/([^/]+)", path):
            for row in self.data[match.group(1)]:
                if unquote(match.group(2)) in (row["id"], row.get("alias")):
                    return self._response(200, row)
            return self._response(404, {"name": "not_found", "message": "Not found"})
        return self._page(self.data[path.strip("/")], params)

    def _page(self, rows: list[dict], params: dict) -> MagicMock:
        ids = [row["id"] for row in rows]
        start = ids.index(params["after"]) + 1 if params.get("after") else 0
        limit = min(params.get("limit", 20), self.page_size)
        return self._response(
            200, {"object": "list", "has_more": start + limit < len(rows), "data": rows[start : start + limit]}
        )

    @staticmethod
    def _response(status: int, body: dict, headers: dict[str, str] | None = None) -> MagicMock:
        response = MagicMock(status_code=status, ok=status < 400, headers=headers or {})
        response.json.return_value = body
        return response


class TestResendImport(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.resend = FakeResend()
        _sync_email_template()
        client = "products.messaging.backend.services.resend_client"
        self.sleep = self._patch(f"{client}.ResendClient._sleep")
        self.start_workflow = self._patch(
            "products.messaging.backend.provider_imports.runs.start_provider_import_workflow"
        )
        self._patch(f"{client}.requests.get", self.resend.get)
        self._patch(f"{client}.REQUESTS_PER_SECOND", 100000)
        # The organization outlives each test and the throttle's cache isn't rolled back, so other tests' senders count.
        throttle = EmailSenderCreateThrottle()
        throttle.cache.delete(throttle.organization_key(str(self.organization.id)))

    def _patch(self, target: str, *replacement: Any) -> Any:
        patcher = patch(target, *replacement)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _make_project_admin(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _run(self, steps: list[str] | None = None, api_key: str = API_KEY) -> ProviderImportRun:
        run = runs.start_run(self.team.id, "resend", steps or ALL_STEPS, api_key, self.user.id)
        for step in run.steps:
            runs.run_step(self.team.id, run.id, step, attempt=1)
        runs.finish_run(self.team.id, run.id)
        run.refresh_from_db()
        return run

    def test_suppressions_map_by_origin_and_never_reach_the_global_list(self) -> None:
        MessageSuppression.objects.for_team(self.team.id).create(
            team=self.team,
            identifier="gone@example.com",
            source=SuppressionSource.COMPLAINT,
            reason="Marked as spam",
            suppressed=True,
        )

        run = self._run(["suppressions"])

        rows = {row.identifier: row for row in MessageSuppression.objects.for_team(self.team.id).filter(deleted=False)}
        assert {identifier: row.source for identifier, row in rows.items()} == {
            "gone@example.com": SuppressionSource.COMPLAINT,
            "mixedcase.bounce@example.com": SuppressionSource.BOUNCE,
            "complainer@example.com": SuppressionSource.COMPLAINT,
            "added-by-team@example.com": SuppressionSource.MANUAL,
            "jürgen+🦔@example.com": SuppressionSource.MANUAL,
        }
        assert rows["gone@example.com"].hard_bounced_at is not None
        assert rows["gone@example.com"].reason == "Marked as spam"
        assert rows["complainer@example.com"].hard_bounced_at is None
        assert rows["added-by-team@example.com"].hard_bounced_at is None
        assert EmailHardBounce.objects.count() == 0
        assert run.progress["suppressions"]["counts"] == {
            "bounced": 1,
            "complained": 1,
            "manual": 2,
            "already_present": 1,
            "invalid": 1,
        }

    def test_opt_outs_read_contacts_without_creating_people(self) -> None:
        run = self._run(["topics", "opt_outs", "topic_opt_outs"])

        assert run.progress["topics"]["counts"] == {"created": 2, "matched": 0, "already_present": 0, "private": 1}
        assert not MessageCategory.objects.filter(team_id=self.team.id, name__startswith="Beta invitations").exists()
        preferences = {
            row.identifier: row.preferences for row in MessageRecipientPreference.objects.filter(team_id=self.team.id)
        }
        category = MessageCategory.objects.get(team_id=self.team.id, name="Product updates")
        assert preferences == {
            "unsubscribed@example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"},
            "Björk.Unsub@example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"},
            "left-a-topic@example.com": {str(category.id): "OPTED_OUT"},
        }
        assert "/contacts/c0000000-0000-4000-8000-000000000001/topics" not in self.resend.calls

    @parameterized.expand(
        [
            ("with_topic_preferences", ["topics", "topic_opt_outs"], "Your Resend contacts keep their choice"),
            ("topics_only", ["topics"], "import Topic preferences too"),
        ]
    )
    def test_topic_notes_name_every_topic_once(self, _name: str, steps: list[str], follow_up: str) -> None:
        self.resend.data["topics"] = [
            *FIXTURES["topics"],
            {"id": "t-4", "name": "Weekly digest", "default_subscription": "opt_out", "visibility": "public"},
            {"id": "t-5", "name": "Événements", "default_subscription": "opt_out", "visibility": "public"},
            {"id": "t-6", "name": "Sales outreach", "default_subscription": "opt_in", "visibility": "private"},
        ]

        warnings = self._run(steps).progress["topics"]["warnings"]

        private_name = FIXTURES["topics"][2]["name"]
        assert len(warnings) == 2
        assert warnings[0].startswith("Resend sends these only to people who opted in: Weekly digest, Événements. ")
        assert follow_up in warnings[0]
        assert warnings[1].startswith(f"Private in Resend, so not imported: {private_name}, Sales outreach. ")

    @parameterized.expand([("completed", True), ("failed_step", False)])
    def test_key_is_gone_when_the_run_ends(self, _name: str, completes: bool) -> None:
        run = runs.start_run(self.team.id, "resend", ["suppressions"], API_KEY, self.user.id)
        assert ProviderImportRun.objects.for_team(self.team.id).get(id=run.id).temporary_api_key == API_KEY
        if completes:
            runs.run_step(self.team.id, run.id, "suppressions", attempt=1)
        runs.finish_run(self.team.id, run.id)

        run = ProviderImportRun.objects.for_team(self.team.id).get(id=run.id)
        assert run.temporary_api_key is None
        assert run.status == ("completed" if completes else "failed")

    def test_key_is_gone_when_the_workflow_cannot_start(self) -> None:
        self.start_workflow.side_effect = ConnectionError("Temporal is down")
        with self.assertRaises(ConnectionError):
            runs.start_run(self.team.id, "resend", ["suppressions"], API_KEY, self.user.id)

        run = ProviderImportRun.objects.for_team(self.team.id).get()
        assert run.temporary_api_key is None and run.status == "failed"

    def test_key_is_gone_after_a_workflow_that_never_finished(self) -> None:
        run = runs.start_run(self.team.id, "resend", ["suppressions"], API_KEY, self.user.id)
        ProviderImportRun.objects.for_team(self.team.id).filter(id=run.id).update(
            created_at=timezone.now() - runs.STALE_RUN_AGE * 2
        )

        assert runs.close_stale_runs() == 1

        run = ProviderImportRun.objects.for_team(self.team.id).get(id=run.id)
        assert run.temporary_api_key is None and run.status == "failed"

    @parameterized.expand(
        [
            ("sending_only", 401, {"name": "restricted_api_key", "message": "Only send"}, "can only send email"),
            ("wrong_key", 400, {"name": "validation_error", "message": "API key is invalid"}, "rejected this API key"),
            ("revoked", 403, {"name": "restricted_api_key", "message": "Not active"}, "rejected this API key"),
        ]
    )
    def test_a_key_that_cannot_read_stops_before_any_run(
        self, _name: str, status: int, body: dict, message: str
    ) -> None:
        response = FakeResend._response(status, body)
        with patch("products.messaging.backend.services.resend_client.requests.get", return_value=response):
            with self.assertRaisesRegex(ImportCredentialsInvalid, message):
                runs.start_run(self.team.id, "resend", ["suppressions"], API_KEY, self.user.id)

        assert not ProviderImportRun.objects.for_team(self.team.id).exists()

    @parameterized.expand([("new_people", "New people from contacts"), ("contact_properties", "Contact properties")])
    def test_a_step_that_only_adds_to_contacts_needs_contacts_selected(self, step: str, label: str) -> None:
        with self.assertRaisesRegex(runs.InvalidImportSteps, f"{label} needs Contacts selected too"):
            runs.start_run(self.team.id, "resend", ["opt_outs", step], API_KEY, self.user.id)

        assert not ProviderImportRun.objects.for_team(self.team.id).exists()

    def test_contacts_need_the_opt_out_steps_in_the_run(self) -> None:
        with self.assertRaisesRegex(
            runs.InvalidImportSteps, "Contacts needs Suppression list, Topic preferences selected too"
        ):
            runs.start_run(self.team.id, "resend", ["opt_outs", "contacts", "new_people"], API_KEY, self.user.id)

        assert not ProviderImportRun.objects.for_team(self.team.id).exists()

    def test_quick_steps_run_before_the_steps_that_read_contacts_one_at_a_time(self) -> None:
        run = runs.start_run(
            self.team.id,
            "resend",
            ["contact_properties", "domains", *OPT_OUT_STEPS, "contacts", "templates"],
            API_KEY,
            self.user.id,
        )

        assert run.steps == [
            "suppressions",
            "opt_outs",
            "templates",
            "domains",
            "topic_opt_outs",
            "contacts",
            "contact_properties",
        ]

    def test_contacts_wait_for_the_opt_outs_the_run_includes(self) -> None:
        self.resend.failures["/contacts"] = [(500, {})] * 10
        run = runs.start_run(self.team.id, "resend", [*OPT_OUT_STEPS, "contacts"], API_KEY, self.user.id)

        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, "opt_outs", attempt=1)
        with self.assertRaises(ImportStepBlocked):
            runs.run_step(self.team.id, run.id, "contacts", attempt=1)

        assert self.resend.calls.count("/contacts") == 4
        run.refresh_from_db()
        assert "Unsubscribed contacts" in run.progress["contacts"]["last_error"]

    @parameterized.expand([("rate_limit", 429, {"retry-after": "7"}, 7.0), ("server_error", 503, {}, 2.0)])
    def test_a_passing_failure_waits_and_the_step_completes(
        self, _name: str, status: int, headers: dict[str, str], waited: float
    ) -> None:
        self.resend.failures["/suppressions"] = [(status, headers)]

        run = self._run(["suppressions"])

        assert waited in [call.args[0] for call in self.sleep.call_args_list]
        assert run.status == "completed"

    def test_a_retry_after_an_outage_continues_from_the_saved_page(self) -> None:
        self.resend.page_size = 2
        run = runs.start_run(self.team.id, "resend", ["suppressions"], API_KEY, self.user.id)
        read_first_page = self.resend.get

        def fail_second_page(url: str, params: dict | None = None, **kwargs: Any) -> MagicMock:
            if params and params.get("after"):
                return FakeResend._response(503, {"name": "service_unavailable", "message": "Down"})
            return read_first_page(url, params, **kwargs)

        with patch("products.messaging.backend.services.resend_client.requests.get", fail_second_page):
            with self.assertRaises(ImportProviderUnavailable):
                runs.run_step(self.team.id, run.id, "suppressions", attempt=1)
        run.refresh_from_db()
        assert run.progress["suppressions"]["checkpoint"] == {"after": FIXTURES["suppressions"][1]["id"]}
        assert run.progress["suppressions"]["last_error"] == "Resend returned HTTP 503."

        self.resend.calls.clear()
        runs.run_step(self.team.id, run.id, "suppressions", attempt=2)

        run.refresh_from_db()
        assert run.progress["suppressions"]["status"] == "completed"
        assert run.progress["suppressions"]["processed"] == len(FIXTURES["suppressions"])
        assert len(self.resend.calls) == 2

    def test_topic_choices_are_read_when_the_unsubscribes_step_did_not_run(self) -> None:
        self.resend.failures["/contacts/c0000000-0000-4000-8000-000000000003/topics"] = [(404, {})]

        run = self._run(["topic_opt_outs"])

        assert "/contacts/c0000000-0000-4000-8000-000000000001/topics" in self.resend.calls
        assert run.status == "completed"

    def test_topic_choices_are_not_read_when_every_topic_is_private(self) -> None:
        self.resend.data["topics"] = [topic for topic in FIXTURES["topics"] if topic.get("visibility") == "private"]

        run = self._run(["topic_opt_outs"])

        assert "/contacts" not in self.resend.calls
        assert run.status == "completed"

    @parameterized.expand([("same_key", API_KEY, 2), ("another_key", "re_another_account_key", 3)])
    def test_a_new_import_continues_the_step_that_failed(self, _name: str, next_key: str, list_reads: int) -> None:
        self.resend.page_size = 2
        run = runs.start_run(self.team.id, "resend", ["suppressions"], API_KEY, self.user.id)
        read = self.resend.get

        def fail_second_page(url: str, params: dict | None = None, **kwargs: Any) -> MagicMock:
            if params and params.get("after"):
                return FakeResend._response(503, {"name": "service_unavailable", "message": "Down"})
            return read(url, params, **kwargs)

        with patch("products.messaging.backend.services.resend_client.requests.get", fail_second_page):
            with self.assertRaises(ImportProviderUnavailable):
                runs.run_step(self.team.id, run.id, "suppressions", attempt=1)
        runs.finish_run(self.team.id, run.id)
        self.resend.calls.clear()

        self._run(["suppressions"], api_key=next_key)

        assert len([call for call in self.resend.calls if call == "/suppressions"]) == list_reads

    def test_opt_outs_reach_a_row_another_request_inserted_first(self) -> None:
        MessageRecipientPreference.objects.create(
            team_id=self.team.id, identifier="unsubscribed@example.com", preferences={}
        )

        self._run(["opt_outs"])

        row = MessageRecipientPreference.objects.get(team_id=self.team.id, identifier="unsubscribed@example.com")
        assert row.preferences == {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"}

    def test_importing_again_keeps_every_change_made_in_posthog(self) -> None:
        self._run()
        remove_suppressions(self.team.id, ["gone@example.com"], confirm_complaints=False)
        MessageRecipientPreference.objects.filter(team_id=self.team.id, identifier="unsubscribed@example.com").update(
            preferences={ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_IN"}
        )
        renamed = MessageCategory.objects.get(team_id=self.team.id, name="Product updates")
        renamed.name = "News"
        renamed.save()
        deleted_category = MessageCategory.objects.get(team_id=self.team.id, name__startswith="Nyheter")
        deleted_category.deleted = True
        deleted_category.save()
        edited = MessageTemplate.objects.get(team_id=self.team.id, key="welcome-email")
        edited.content["email"]["subject"] = "Edited here"
        edited.save()
        MessageTemplate.objects.filter(team_id=self.team.id, key="receipt").update(deleted=True)
        templates_before = MessageTemplate.objects.filter(team_id=self.team.id).count()

        run = self._run()

        assert run.progress["opt_outs"]["counts"] == {"opted_out": 0, "already_present": 2, "subscribed": 2}
        assert not MessageSuppression.objects.for_team(self.team.id).get(identifier="gone@example.com").suppressed
        assert (
            MessageRecipientPreference.objects.get(
                team_id=self.team.id, identifier="unsubscribed@example.com"
            ).preferences[ALL_MESSAGE_PREFERENCE_CATEGORY_ID]
            == "OPTED_IN"
        )
        renamed.refresh_from_db()
        assert renamed.name == "News"
        deleted_category.refresh_from_db()
        assert deleted_category.deleted
        edited.refresh_from_db()
        assert edited.content["email"]["subject"] == "Edited here"
        assert MessageTemplate.objects.filter(team_id=self.team.id).count() == templates_before
        assert run.progress["templates"]["counts"]["already_present"] == len(FIXTURES["templates"])
        assert run.progress["automations"]["counts"] == {"already_present": len(FIXTURES["automations"])}

    def test_templates_carry_sender_key_and_review_notes(self) -> None:
        sender = IntegrationManager.email.credentials.create(
            self.team.id,
            external_id="hello@example.com",
            config={"email": "hello@example.com", "domain": "example.com", "verified": True, "name": "Acme"},
            sensitive_config={},
            created_by_id=self.user.id,
        )
        run = self._run(["templates"])

        welcome = MessageTemplate.objects.get(team_id=self.team.id, key="welcome-email")
        email = welcome.content["email"]
        assert email["from"] == {"integrationId": sender.id, "email": "hello@example.com", "name": "Acme"}
        assert email["replyTo"] == "support@example.com"
        assert email["design"]["body"]["rows"]
        assert welcome.transactional_hog_flow_id is None
        items = {item["label"]: item for item in run.progress["templates"]["items"]}
        assert items["Welcome email"]["url"] == f"/workflows/library/templates/{welcome.id}"
        assert any("{{#if IS_PRO}}" in note and "{{else}}" in note for note in items["Conditional footer"]["notes"])
        imported_key = MessageTemplate.objects.filter(team_id=self.team.id, name__startswith="Přivítání").get().key
        assert imported_key is not None and imported_key.startswith("resend-")

    def test_sender_on_the_same_domain_sends_with_literal_name_and_reply_to(self) -> None:
        sender = IntegrationManager.email.credentials.create(
            self.team.id,
            external_id="team@example.com",
            config={"email": "team@example.com", "domain": "example.com", "verified": True, "name": "Acme"},
            sensitive_config={},
            created_by_id=self.user.id,
        )
        IntegrationManager.email.credentials.create(
            self.team.id,
            external_id="hello@example.com",
            config={"email": "hello@example.com", "domain": "example.com", "verified": False},
            sensitive_config={},
            created_by_id=self.user.id,
        )
        welcome = {
            **FIXTURES["templates"][0],
            "subject": "",
            "from": '"{{ person.properties.a }}" <hello@example.com>',
            "reply_to": ["{{person.properties.b}}@example.com"],
        }
        receipt = {**self.resend.data["templates"][1], "from": "{{ event.properties.secret }}@example.com"}
        self.resend.data = {**self.resend.data, "templates": [welcome, receipt, *self.resend.data["templates"][2:]]}

        run = self._run(["templates"])

        receipt_from = MessageTemplate.objects.get(team_id=self.team.id, key=receipt["alias"]).content["email"]["from"]
        assert receipt_from["email"] == '{{ "{{" }} event.properties.secret }}@example.com'
        email = MessageTemplate.objects.get(team_id=self.team.id, key="welcome-email").content["email"]
        assert (email["from"]["integrationId"], email["from"]["email"]) == (sender.id, "hello@example.com")
        assert email["from"]["name"] == '{{ "{{" }} person.properties.a }}'
        items = {item["label"]: item for item in run.progress["templates"]["items"]}
        assert any("no subject" in note for note in items["Welcome email"]["notes"])
        assert email["replyTo"] == '{{ "{{" }}person.properties.b}}@example.com'

    def test_a_key_a_code_email_sends_under_is_left_to_it(self) -> None:
        TransactionalEmailKey.objects.for_team(self.team.id).create(
            team=self.team, key="welcome-email", hog_flow_id=uuid4()
        )

        run = self._run(["templates"])

        assert not MessageTemplate.objects.filter(team_id=self.team.id, key="welcome-email").exists()
        assert run.progress["templates"]["counts"]["already_present"] == 1
        items = {item["label"]: item for item in run.progress["templates"]["items"]}
        assert items["Welcome email"]["notes"] == [
            "Your app already sends email under the key welcome-email, so this template wasn't imported."
        ]

    def test_automations_become_drafts_with_notes(self) -> None:
        run = self._run(["automations"])

        items = {item["label"]: item for item in run.progress["automations"]["items"]}
        assert items["Welcome series"]["status"] == "created"
        workflow_id = items["Welcome series"]["url"].split("/")[2]
        workflow = get_workflow(
            team_id=self.team.id, workflow_id=workflow_id, user_access_control=None, required_level=None
        )
        assert workflow.status == "draft"
        actions = cast(list[dict[str, Any]], workflow.actions)
        action_types = {action["id"]: action["type"] for action in actions}
        assert action_types["welcome"] == "function_email"
        assert action_types["wait"] == "delay"
        assert action_types["is_pro"] == "conditional_branch"
        is_pro_filters = next(a for a in actions if a["id"] == "is_pro")["config"]["conditions"][0]["filters"]
        # A draft keeps a filter that fails to compile, just without bytecode.
        assert is_pro_filters.get("bytecode")
        is_pro = is_pro_filters["properties"]
        assert is_pro[1] == {
            "key": "toFloat(properties.`min-spend`) IS NOT NULL AND "
            "toFloat(person.properties.`lifetime-spend`) >= toFloat(properties.`min-spend`)",
            "type": "hogql",
        }
        assert action_types["wait_upgrade"] == "wait_until_condition"
        assert action_types["update"] == "function"
        update = next(a for a in actions if a["id"] == "update")["config"]
        assert update["inputs"]["set_properties"]["value"] == {"first_name": "{event.properties['first_name']}"}
        edges = {(edge["from"], edge["to"], edge["type"]) for edge in cast(list[dict[str, Any]], workflow.edges)}
        assert ("wait_upgrade", "receipt", "branch") in edges
        html = next(a for a in actions if a["id"] == "welcome")["config"]["inputs"]["email"]["value"]["html"]
        assert "event.properties.name" in html
        assert '"free"' in html
        assert any("user.created" in note for note in items["Welcome series"]["notes"])
        assert any("couldn't read this email's template" in note for note in items["Re-engagement"]["notes"])
        receipt = next(a for a in actions if a["id"] == "receipt")["config"]["inputs"]["email"]["value"]
        assert receipt["subject"] == "Thanks for upgrading"
        opt_out = next(a for a in actions if a["id"] == "update_opt_out")["config"]
        assert opt_out["template_id"] == "template-posthog-opt-out-of-messages"
        reads = [call for call in self.resend.calls if call.startswith(("/templates/", "/segments/"))]
        assert len(reads) == len(set(reads))

    def test_segments_become_one_static_cohort_that_later_imports_respect(self) -> None:
        run = self._run(["automations"])
        cohort = Cohort.objects.get(team_id=self.team.id, description="Imported from Resend segment seg-1.")
        assert cohort.is_static
        assert cohort.name == "Pro customers (from Resend)"
        items = {item["label"]: item for item in run.progress["automations"]["items"]}
        workflow = get_workflow(
            team_id=self.team.id,
            workflow_id=items["Welcome series"]["url"].split("/")[2],
            user_access_control=None,
            required_level=None,
        )
        tag = next(action for action in cast(list[dict[str, Any]], workflow.actions) if action["id"] == "tag")
        assert tag["config"]["inputs"]["cohort_id"]["value"] == cohort.id

        # A new automation naming the same segment reuses the cohort, and a deleted one stays deleted.
        second = {**FIXTURES["automations"][0], "id": "a0000000-0000-4000-8000-000000000003", "name": "Copy"}
        third = {**FIXTURES["automations"][0], "id": "a0000000-0000-4000-8000-000000000004", "name": "Another copy"}
        self.resend.data = {**self.resend.data, "automations": [*self.resend.data["automations"], second]}
        self._run(["automations"])
        assert Cohort.objects.filter(team_id=self.team.id, description=cohort.description).count() == 1
        Cohort.objects.filter(id=cohort.id).update(deleted=True)
        self.resend.data = {**self.resend.data, "automations": [*self.resend.data["automations"], third]}
        run = self._run(["automations"])

        items = {item["label"]: item for item in run.progress["automations"]["items"]}
        assert any("stays deleted" in note for note in items["Another copy"]["notes"])
        assert Cohort.objects.filter(team_id=self.team.id, description=cohort.description).count() == 1

    def test_step_and_template_senders_stay_literal(self) -> None:
        template = {
            **FIXTURES["templates"][0],
            "from": '"{{ person.properties.a }}" <{{ event.properties.c }}@example.com>',
        }
        step = {"from": '"{{ person.properties.b }}" <{{ event.properties.d }}@example.com>', "subject": "Hi"}

        imported, step_email = resend._imported_email(template, {}), resend._step_email(step, {})
        assert (imported.from_name, imported.from_email) == (
            '{{ "{{" }} person.properties.a }}',
            '{{ "{{" }} event.properties.c }}@example.com',
        )
        assert (step_email.from_name, step_email.from_email) == (
            '{{ "{{" }} person.properties.b }}',
            '{{ "{{" }} event.properties.d }}@example.com',
        )
        assert resend._step_email({**step, "reply_to": ["{{x}}@example.com", "b@example.com"]}, {}).reply_to == (
            '{{ "{{" }}x}}@example.com, b@example.com'
        )

    @parameterized.expand(
        [
            ("unknown_sender", {}, "isn't a PostHog sender yet"),
            ("unverified_sender", {"x@example.com": {"verified": False}}, "isn't verified in PostHog yet"),
            ("verified_sender", {"x@example.com": {"verified": True}}, None),
        ]
    )
    def test_a_step_sender_names_what_to_fix(self, _name: str, configs: dict[str, Any], note: str | None) -> None:
        senders = {
            address: cast(IntegrationRecord, SimpleNamespace(id=7, config={"email": address, **config}))
            for address, config in configs.items()
        }

        notes = resend._step_email({"from": "x@example.com"}, senders).notes

        if note:
            assert len(notes) == 1 and note in notes[0]
        else:
            assert notes == ()

    def test_a_template_keeps_subject_and_sender_notes_apart(self) -> None:
        imported = resend._imported_email({**FIXTURES["templates"][0], "subject": "", "from": ""}, {})

        assert ["no subject" in note for note in imported.subject_notes] == [True]
        assert ["no sender" in note for note in imported.sender_notes] == [True]

    @parameterized.expand(
        [
            ("plain", "Acme team", "Acme team"),
            ("liquid_stays_text", "{{ variables.reset_token }}", literal_liquid("{{ variables.reset_token }}")),
        ]
    )
    def test_a_template_without_a_display_name_uses_the_senders_name(
        self, _name: str, stored: str, expected: str
    ) -> None:
        sender = cast(IntegrationRecord, SimpleNamespace(id=7, config={"name": stored, "verified": True}))
        template = {**FIXTURES["templates"][0], "from": "hello@example.com"}

        assert resend._imported_email(template, {"hello@example.com": sender}).from_name == expected

    def test_a_segment_resend_no_longer_has_leaves_the_step_to_fill_in(self) -> None:
        self.resend.data = {**self.resend.data, "segments": []}
        run = self._run(["automations"])

        items = {item["label"]: item for item in run.progress["automations"]["items"]}
        assert items["Welcome series"]["status"] == "created"
        assert any("no longer exists in Resend" in note for note in items["Welcome series"]["notes"])
        assert not Cohort.objects.filter(team_id=self.team.id, is_static=True).exists()

        self.resend.data = {**self.resend.data, "segments": FIXTURES["segments"]}
        run = self._run(["automations"])

        assert run.progress["automations"]["counts"] == {"already_present": len(FIXTURES["automations"])}
        assert not Cohort.objects.filter(team_id=self.team.id, is_static=True).exists()

    def test_domain_setup_adds_verified_domains_that_imported_templates_then_send_from(self) -> None:
        self._make_project_admin()
        create_ses_domain = self._patch("products.workflows.backend.facade.api.create_ses_email_domain")

        run = self._run(["domains", "domain_setup", "templates"])

        assert run.steps == ["domain_setup", "templates"]
        senders = {
            sender.config["domain"]: sender for sender in IntegrationManager.email.credentials.list(self.team.id)
        }
        assert {domain: sender.config["mail_from_subdomain"] for domain, sender in senders.items()} == {
            "example.com": "feedback",
            "mail.example.org": "bounce",
        }
        assert all(not sender.config["verified"] for sender in senders.values())
        assert sorted(
            (call.args[0], call.kwargs["mail_from_subdomain"]) for call in create_ses_domain.call_args_list
        ) == [("example.com", "feedback"), ("mail.example.org", "bounce")]
        assert run.progress["domain_setup"]["counts"] == {"created": 2, "not_verified": 1}
        welcome = MessageTemplate.objects.get(team_id=self.team.id, key="welcome-email")
        assert welcome.content["email"]["from"]["integrationId"] == senders["example.com"].id

        again = self._run(["domain_setup"])

        assert again.progress["domain_setup"]["counts"] == {"pending": 2, "not_verified": 1}
        assert len(IntegrationManager.email.credentials.list(self.team.id)) == 2
        assert create_ses_domain.call_count == 2

    @parameterized.expand([("no_longer_a_project_admin",), ("integration_access_lowered",)])
    def test_domain_setup_stops_when_its_creator_loses_access(self, lost: str) -> None:
        self._make_project_admin()
        self._patch("products.workflows.backend.facade.api.create_ses_email_domain")
        run = runs.start_run(self.team.id, "resend", ["domain_setup"], API_KEY, self.user.id)
        if lost == "no_longer_a_project_admin":
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
        else:
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save(update_fields=["available_product_features"])
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            AccessControl.objects.create(
                team=self.team,
                resource="project",
                resource_id=str(self.team.id),
                organization_member=self.organization_membership,
                access_level="admin",
            )
            AccessControl.objects.create(
                team=self.team, resource="integration", resource_id=None, access_level="viewer"
            )

        with self.assertRaises(ImportAccessLost):
            runs.run_step(self.team.id, run.id, "domain_setup", attempt=1)

        assert IntegrationManager.email.credentials.list(self.team.id) == []

    def test_domain_check_stops_reading_once_its_time_runs_out(self) -> None:
        self.resend.page_size = 1
        run_out: list[Callable[[], None]] = []

        class FakeTimer:
            def __init__(self, _seconds: float, stop: Callable[[], None]) -> None:
                run_out.append(stop)

            def start(self) -> None:
                pass

            def cancel(self) -> None:
                pass

        def get_then_run_out(url: str, params: dict | None = None, **kwargs: Any) -> MagicMock:
            response = self.resend.get(url, params, **kwargs)
            run_out[0]()
            return response

        self._patch("products.messaging.backend.provider_imports.resend.threading.Timer", FakeTimer)
        self._patch("products.messaging.backend.services.resend_client.requests.get", get_then_run_out)

        check = check_domain_setup(self.team.id, str(self.organization.id), "resend", API_KEY)

        assert (check.checked_all, list(check.fits), list(check.wont_fit)) == (False, ["example.com"], [])

    def test_domain_setup_shares_the_hourly_limit_on_new_senders(self) -> None:
        self._make_project_admin()
        self._patch("products.workflows.backend.facade.api.create_ses_email_domain")
        throttle = EmailSenderCreateThrottle()
        for _ in range(cast(int, throttle.num_requests) - 1):
            assert throttle.allow_for_organization(str(self.organization.id))

        run = self._run(["domain_setup"])

        assert run.progress["domain_setup"]["counts"] == {"created": 1, "rate_limited": 1, "not_verified": 1}
        assert [sender.config["domain"] for sender in IntegrationManager.email.credentials.list(self.team.id)] == [
            "example.com"
        ]

    @parameterized.expand(
        [
            ("busy_once_waits_its_turn", 1, {"created": 2, "not_verified": 1}),
            ("busy_every_time_is_listed", 99, {"created": 1, "failed": 1, "not_verified": 1}),
        ]
    )
    def test_a_busy_email_provider_waits_and_keeps_the_domains_it_added(
        self, _name: str, busy_times: int, counts: dict[str, int]
    ) -> None:
        self._make_project_admin()
        refusals = Counter[str]()

        def create_ses_domain(domain: str, **_: Any) -> None:
            if domain == "mail.example.org" and refusals[domain] < busy_times:
                refusals[domain] += 1
                raise EmailProviderBusy(1)

        self._patch("products.workflows.backend.facade.api.create_ses_email_domain", create_ses_domain)
        self._patch("products.messaging.backend.provider_imports.domain_setup.sleep")

        run = self._run(["domain_setup"])

        assert run.status == ProviderImportStatus.COMPLETED
        assert run.progress["domain_setup"]["counts"] == counts
        assert "example.com" in [s.config["domain"] for s in IntegrationManager.email.credentials.list(self.team.id)]

    def test_an_ses_error_on_one_domain_keeps_the_others_it_added(self) -> None:
        self._make_project_admin()

        def create_ses_domain(domain: str, **_: Any) -> None:
            if domain == "mail.example.org":
                raise ClientError({"Error": {"Code": "TooManyRequestsException"}}, "CreateTenant")

        self._patch("products.workflows.backend.facade.api.create_ses_email_domain", create_ses_domain)

        run = self._run(["domain_setup"])

        assert run.status == ProviderImportStatus.COMPLETED
        assert run.progress["domain_setup"]["counts"] == {"created": 1, "failed": 1, "not_verified": 1}
        assert [sender.config["domain"] for sender in IntegrationManager.email.credentials.list(self.team.id)] == [
            "example.com"
        ]

    @parameterized.expand(
        [
            ("no_slots_left", 3, [], ["example.com", "mail.example.org"]),
            ("a_partial_fit", 2, ["example.com"], ["mail.example.org"]),
            ("everything_fits", 0, ["example.com", "mail.example.org"], []),
        ]
    )
    def test_domain_setup_check_says_which_domains_the_organization_limit_leaves_out(
        self, _name: str, pending: int, fits: list[str], wont_fit: list[str]
    ) -> None:
        self._make_project_admin()
        self._patch("products.workflows.backend.facade.api.create_ses_email_domain")
        for index in range(pending):
            domain = f"pending-{index}.example"
            IntegrationManager.email.credentials.create(
                self.team.id,
                external_id=f"hello@{domain}",
                config={"email": f"hello@{domain}", "domain": domain, "verified": False},
                sensitive_config={},
                created_by_id=self.user.id,
            )

        check = check_domain_setup(self.team.id, str(self.organization.id), "resend", API_KEY)

        assert (list(check.fits), list(check.wont_fit)) == (fits, wont_fit)
        assert check.unverified_slots_left == 3 - pending

        run = self._run(["domain_setup"])

        items = run.progress["domain_setup"]["items"]
        assert run.status == ProviderImportStatus.COMPLETED
        assert [item["label"] for item in items if item["status"] == "created"] == fits
        assert [
            item["label"] for item in items if any("once one of them verifies" in note for note in item["notes"])
        ] == wont_fit

    def test_run_state_exposes_summary_for_the_ui(self) -> None:
        run = self._run(["suppressions", "domains"])

        state = get_provider_import_run(self.team.id, run.id)
        assert state is not None
        suppressions, domains = state.steps
        assert [count.key for count in suppressions.counts] == ["bounced", "complained", "manual", "invalid"]
        assert [item.label for item in domains.items] == [domain["name"] for domain in FIXTURES["domains"]]
        org_domain = next(item for item in domains.items if item.label == "mail.example.org")
        assert any("feedback" in note for note in org_domain.notes)

    def test_a_step_that_reads_contacts_one_at_a_time_says_how_long_it_has_left(self) -> None:
        self.resend.page_size = 2
        self.resend.failures["/contacts/c0000000-0000-4000-8000-000000000003/topics"] = [(503, {})] * 4
        run = runs.start_run(self.team.id, "resend", ["opt_outs", "topic_opt_outs"], API_KEY, self.user.id)

        def steps() -> list[tuple[int, int | None, int | None]]:
            state = get_provider_import_run(self.team.id, run.id)
            assert state is not None
            return [(step.processed, step.total, step.seconds_left) for step in state.steps]

        def edit_progress(edit: Callable[[dict[str, Any]], None]) -> None:
            stored = ProviderImportRun.objects.unscoped().get(id=run.id)
            edit(stored.progress["topic_opt_outs"])
            stored.save(update_fields=["progress"])

        with time_machine.travel(timezone.now(), tick=False) as clock:
            runs.run_step(self.team.id, run.id, "opt_outs", attempt=1)
            with self.assertRaises(ImportProviderUnavailable):
                runs.run_step(self.team.id, run.id, "topic_opt_outs", attempt=1)
            clock.shift(timedelta(minutes=1))

            assert steps() == [(4, None, None), (2, 4, None)]

            # The next attempt read the first half in a minute, so the other half should take one too.
            edit_progress(
                lambda progress: progress.update(
                    reading_since={"at": (timezone.now() - timedelta(minutes=1)).isoformat(), "processed": 0}
                )
            )
            assert steps() == [(4, None, None), (2, 4, 60)]

            # A worker from before this field existed still shows the total, with no time left.
            edit_progress(lambda progress: progress.pop("reading_since"))
            assert steps() == [(4, None, None), (2, 4, None)]

    def test_no_time_left_when_the_step_it_counts_from_continued_an_earlier_import(self) -> None:
        self.resend.page_size = 1
        first = runs.start_run(self.team.id, "resend", ["opt_outs", "topic_opt_outs"], API_KEY, self.user.id)
        read = self.resend.get

        def fail_second_page(url: str, params: dict | None = None, **kwargs: Any) -> MagicMock:
            if urlparse(url).path == "/contacts" and params and params.get("after"):
                return FakeResend._response(503, {"name": "service_unavailable", "message": "Down"})
            return read(url, params, **kwargs)

        with patch("products.messaging.backend.services.resend_client.requests.get", fail_second_page):
            with self.assertRaises(ImportProviderUnavailable):
                runs.run_step(self.team.id, first.id, "opt_outs", attempt=1)
        runs.finish_run(self.team.id, first.id)
        self.resend.failures = {"/contacts/c0000000-0000-4000-8000-000000000003/topics": [(503, {})] * 4}
        second = runs.start_run(self.team.id, "resend", ["opt_outs", "topic_opt_outs"], API_KEY, self.user.id)

        runs.run_step(self.team.id, second.id, "opt_outs", attempt=1)
        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, second.id, "topic_opt_outs", attempt=1)
        state = get_provider_import_run(self.team.id, second.id)

        assert state is not None
        opt_outs, topic_opt_outs = state.steps
        assert (opt_outs.processed, topic_opt_outs.processed) == (3, 2)
        assert (topic_opt_outs.total, topic_opt_outs.seconds_left) == (None, None)


class TestResendContacts(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.resend = FakeResend()
        _sync_email_template()
        client = "products.messaging.backend.services.resend_client"
        for target, kwargs in (
            (f"{client}.requests.get", {"side_effect": self.resend.get}),
            (f"{client}.REQUESTS_PER_SECOND", {"new": 100000}),
            ("products.messaging.backend.provider_imports.runs.start_provider_import_workflow", {}),
        ):
            patcher = patch(target, **kwargs)
            self.addCleanup(patcher.stop)
            patcher.start()
        self.people = PeopleImportRecorder(self)

    def test_an_opt_out_reaches_the_spelling_the_matched_person_has(self) -> None:
        _create_person(team=self.team, distinct_ids=["user-hal"], properties={"email": "Happy@Example.com"})
        flush_persons_and_events()
        # Stored by an earlier import under the provider's spelling.
        MessageRecipientPreference.objects.create(
            team_id=self.team.id, identifier="happy@example.com", preferences={"$all": "OPTED_OUT"}
        )

        stored_before_the_opt_out: list[bool] = []

        def write(key: str, content: str) -> None:
            carried = MessageRecipientPreference.objects.filter(team_id=self.team.id, identifier="Happy@Example.com")
            stored_before_the_opt_out.append(not carried.exists())
            self.people.stored[key] = content

        # Storing a list is slow, and a preference written before it stays locked until the save commits.
        self.people.storage.write.side_effect = write
        run = runs.start_run(self.team.id, "resend", [*OPT_OUT_STEPS, "contacts"], API_KEY, self.user.id)
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)

        assert len(stored_before_the_opt_out) == 2 and all(stored_before_the_opt_out)
        preferences = dict(
            MessageRecipientPreference.objects.filter(team_id=self.team.id).values_list("identifier", "preferences")
        )
        assert preferences["Happy@Example.com"] == {"$all": "OPTED_OUT"}

    def test_a_contact_id_cannot_reach_another_resend_endpoint(self) -> None:
        crafted = "x/../../api-keys"
        self.resend.data["contacts"] = [{**self.resend.data["contacts"][0], "id": crafted}]

        run = runs.start_run(
            self.team.id, "resend", [*OPT_OUT_STEPS, "contacts", "contact_properties"], API_KEY, self.user.id
        )
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)

        assert "/contacts/x%2F..%2F..%2Fapi-keys" in self.resend.calls
        assert not any(call.endswith("api-keys") and "%2F" not in call for call in self.resend.calls)

    @parameterized.expand([("properties_defined", True), ("no_properties_defined", False)])
    def test_contact_properties_fill_only_what_the_person_lacks(self, _name: str, defined: bool) -> None:
        if not defined:
            self.resend.data["contact-properties"] = []
        _create_person(team=self.team, distinct_ids=["user-hal"], properties={"email": "Happy@Example.com"})
        flush_persons_and_events()

        run = runs.start_run(
            self.team.id, "resend", [*OPT_OUT_STEPS, "contacts", "contact_properties"], API_KEY, self.user.id
        )
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)
        run.refresh_from_db()

        sent = [(event["distinct_id"], event["properties"]) for event in self.people.events]
        if defined:
            # The identity and $ names stay out, and a property with no value adds nothing.
            assert sent == [
                (
                    "user-hal",
                    {"$set_once": {"email": "happy@example.com", "plan": "pro", "seats": "3"}, "$geoip_disable": True},
                )
            ]
            assert run.progress["contact_properties"]["counts"] == {"people": 1, "contacts": 4}
        else:
            assert run.progress["contact_properties"]["status"] == "completed"
            assert not any(re.fullmatch(r"/contacts/[^/]+", call) for call in self.resend.calls)

    def test_a_retry_after_a_failed_read_continues_after_the_last_saved_page(self) -> None:
        _create_person(team=self.team, distinct_ids=["user-hal"], properties={"email": "Happy@Example.com"})
        flush_persons_and_events()
        self.resend.page_size = 2
        run = runs.start_run(
            self.team.id, "resend", [*OPT_OUT_STEPS, "contacts", "contact_properties"], API_KEY, self.user.id
        )
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps[:-1]:
                runs.run_step(self.team.id, run.id, step, attempt=1)
        happy = "/contacts/c0000000-0000-4000-8000-000000000003"
        self.resend.failures[happy] = [(503, {})] * 4

        with patch("products.messaging.backend.services.resend_client.ResendClient._sleep"):
            with self.assertRaises(ImportProviderUnavailable):
                runs.run_step(self.team.id, run.id, "contact_properties", attempt=1)
        run.refresh_from_db()
        assert run.progress["contact_properties"]["checkpoint"] == {"after": FIXTURES["contacts"][1]["id"]}
        assert self.people.events == []

        self.resend.calls.clear()
        runs.run_step(self.team.id, run.id, "contact_properties", attempt=2)

        run.refresh_from_db()
        assert run.progress["contact_properties"]["counts"] == {"people": 1, "contacts": 4}
        assert [event["distinct_id"] for event in self.people.events] == ["user-hal"]
        assert [call for call in self.resend.calls if re.fullmatch(r"/contacts/[^/]+", call)] == [
            happy,
            "/contacts/c0000000-0000-4000-8000-000000000004",
        ]

    @parameterized.expand([("ended_long_ago",), ("run_deleted",)])
    def test_the_hourly_sweep_deletes_contacts_any_ended_run_left_behind(self, state: str) -> None:
        steps = [*OPT_OUT_STEPS, "contacts", "new_people"]
        ended = runs.start_run(self.team.id, "resend", steps, API_KEY, self.user.id)
        for step in ended.steps:
            runs.run_step(self.team.id, ended.id, step, attempt=1)
        ended_runs = ProviderImportRun.objects.for_team(self.team.id).filter(id=ended.id)
        if state == "ended_long_ago":
            ended_runs.update(status="failed", finished_at=timezone.now() - timedelta(days=30))
        else:
            ended_runs.delete()
        running = runs.start_run(self.team.id, "resend", steps, API_KEY, self.user.id)
        for step in running.steps:
            runs.run_step(self.team.id, running.id, step, attempt=1)
        assert {key.split("/")[2] for key in self.people.stored} == {str(ended.id), str(running.id)}

        runs.close_stale_runs()

        assert {key.split("/")[2] for key in self.people.stored} == {str(running.id)}

    def test_a_run_whose_workflow_never_sent_its_contacts_fails_their_cohort_and_deletes_them(self) -> None:
        run = runs.start_run(self.team.id, "resend", [*OPT_OUT_STEPS, "contacts", "new_people"], API_KEY, self.user.id)
        for step in run.steps:
            runs.run_step(self.team.id, run.id, step, attempt=1)
        ProviderImportRun.objects.for_team(self.team.id).filter(id=run.id).update(
            created_at=timezone.now() - runs.STALE_RUN_AGE * 2
        )

        contacts_before = _import_contacts()
        # Storage fails during the first sweep, and the next hourly sweep deletes the contacts.
        with (
            patch.object(self.people.storage, "delete_objects", side_effect=ConnectionError("storage is down")),
            patch("products.messaging.backend.provider_imports.runs.report_user_action") as report,
        ):
            assert runs.close_stale_runs() == 1
        assert self.people.stored != {}
        properties = report.call_args.args[2]
        assert (properties["stage"], properties["error_class"]) == ("failed", "PeopleImportFailed")
        assert properties["counts"]["contacts"] == {"imported": 0, "skipped": 1, "failed": 3}
        runs.close_stale_runs()

        assert _import_contacts() == {**contacts_before, "failed": contacts_before["failed"] + 3}
        run.refresh_from_db()
        plans = run.progress["contacts"]["people_imports"]
        cohorts = Cohort.objects.filter(id__in=[plan["cohort_id"] for plan in plans])
        assert (run.status, run.progress["contacts"]["status"]) == ("failed", "failed")
        assert len(plans) == 2
        assert {(cohort.is_calculating, cohort.errors_calculating) for cohort in cohorts} == {(False, 1)}
        assert self.people.stored == {}

    def test_every_cohort_shares_one_set_of_unsubscribed_contacts(self) -> None:
        self.resend.data["segments"] = [
            {**self.resend.data["segments"][0], "id": f"seg-{n}", "name": f"Segment {n}"} for n in range(3)
        ]
        lists: list[Any] = []
        save = resend.save_contact_lists

        def record(context: Any, everyone: Any, segments: Any, *args: Any) -> Any:
            lists.extend([everyone, *segments])
            return save(context, everyone, segments, *args)

        run = runs.start_run(self.team.id, "resend", [*OPT_OUT_STEPS, "contacts"], API_KEY, self.user.id)
        with (
            patch.object(resend, "save_contact_lists", side_effect=record),
            self.captureOnCommitCallbacks(execute=True),
        ):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)

        assert len(lists) == 4 and lists[0].non_members
        assert len({id(contact_list.non_members) for contact_list in lists}) == 1

    def test_a_contact_only_a_segment_lists_waits_for_the_next_import(self) -> None:
        late = {**self.resend.data["contacts"][0], "id": "c-late", "email": "late@example.com", "unsubscribed": True}
        listed = list(self.resend.data["contacts"])
        lists: list[Any] = []
        save = resend.save_contact_lists

        def record(context: Any, everyone: Any, segments: Any, *args: Any) -> Any:
            lists.extend([everyone, *segments])
            return save(context, everyone, segments, *args)

        def get(url: str, params: dict | None = None, **kwargs: Any) -> Any:
            # The contact joins after the contact list was read, and unsubscribes too.
            self.resend.data["contacts"] = [*listed, late] if "/segments/" in url else listed
            return FakeResend.get(self.resend, url, params=params, **kwargs)

        self.resend.data["segment_contacts"] = {"seg-1": [*self.resend.data["segment_contacts"]["seg-1"], "c-late"]}
        self.resend.data["contacts"] = [*listed]
        run = runs.start_run(self.team.id, "resend", [*OPT_OUT_STEPS, "contacts", "new_people"], API_KEY, self.user.id)
        with (
            patch("products.messaging.backend.services.resend_client.requests.get", side_effect=get),
            patch.object(resend, "save_contact_lists", side_effect=record),
            self.captureOnCommitCallbacks(execute=True),
        ):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)

        everyone, segment = lists
        assert segment.rows
        assert "late@example.com" not in {row["email"] for row in [*everyone.rows, *segment.rows]}

    def test_a_segment_id_cannot_reach_another_resend_endpoint(self) -> None:
        self.resend.data["segments"] = [{**self.resend.data["segments"][0], "id": "s/../../api-keys"}]

        run = runs.start_run(self.team.id, "resend", [*OPT_OUT_STEPS, "contacts"], API_KEY, self.user.id)
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)

        assert "/segments/s%2F..%2F..%2Fapi-keys/contacts" in self.resend.calls

    def test_automation_references_cannot_reach_another_resend_endpoint(self) -> None:
        automations = copy.deepcopy(self.resend.data["automations"])
        for automation in automations:
            for step in automation["steps"]:
                if step["type"] == "add_to_segment":
                    step["config"]["segment_id"] = "s/../../api-keys"
                if step["type"] == "send_email":
                    step["config"]["template"]["id"] = "t/../../api-keys"
        self.resend.data["automations"] = automations

        run = runs.start_run(self.team.id, "resend", ["automations"], API_KEY, self.user.id)
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)

        assert "/segments/s%2F..%2F..%2Fapi-keys" in self.resend.calls
        assert "/templates/t%2F..%2F..%2Fapi-keys" in self.resend.calls
        assert not any("/api-keys" in call and "%2F" not in call for call in self.resend.calls)

    def test_listed_ids_cannot_reach_another_resend_endpoint(self) -> None:
        for key, bad_id in (("templates", ".."), ("automations", "a/../../api-keys"), ("domains", ".")):
            self.resend.data[key] = [{**self.resend.data[key][0], "id": bad_id}]

        run = runs.start_run(self.team.id, "resend", ["templates", "automations", "domains"], API_KEY, self.user.id)
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)

        assert "/templates/%2E%2E" in self.resend.calls
        assert "/automations/a%2F..%2F..%2Fapi-keys" in self.resend.calls
        assert "/domains/%2E" in self.resend.calls
        assert not {"/templates/..", "/domains/."} & set(self.resend.calls)

    def test_an_account_with_too_many_segments_fills_no_cohort(self) -> None:
        segment = self.resend.data["segments"][0]
        self.resend.data["segments"] = [segment, {**segment, "id": "seg-2", "name": "Second"}]
        run = runs.start_run(self.team.id, "resend", [*OPT_OUT_STEPS, "contacts"], API_KEY, self.user.id)

        with patch.object(resend, "MAX_SEGMENTS", 1), self.captureOnCommitCallbacks(execute=True):
            for step in OPT_OUT_STEPS:
                runs.run_step(self.team.id, run.id, step, attempt=1)
            with self.assertRaises(ImportStepError):
                runs.run_step(self.team.id, run.id, "contacts", attempt=1)
        run.refresh_from_db()

        assert "segments" in run.progress["contacts"]["last_error"]
        assert not Cohort.objects.filter(team_id=self.team.id, is_static=True).exists()

    @parameterized.expand([("with_contacts", True), ("without_contacts", False)])
    def test_an_automation_says_its_segment_is_filled_only_when_the_run_imports_contacts(
        self, _name: str, filled: bool
    ) -> None:
        steps = [*OPT_OUT_STEPS, "contacts", "automations"] if filled else ["automations"]
        run = runs.start_run(self.team.id, "resend", steps, API_KEY, self.user.id)

        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                try:
                    runs.run_step(self.team.id, run.id, step, attempt=1)
                except (ImportProviderUnavailable, ImportStepBlocked):
                    pass
        run.refresh_from_db()

        notes = [note for item in run.progress["automations"]["items"] for note in item["notes"]]
        expected = (
            "This import's Contacts step adds the segment's contacts to it once it finishes. If it doesn't finish, "
            "import Contacts again."
            if filled
            else "Import Contacts too to add the people already in the segment."
        )
        assert any(expected in note for note in notes)

    def test_a_contacts_cohort_that_cannot_be_imported_fills_no_segment_but_still_carries_opt_outs(self) -> None:
        Cohort.objects.create(
            team_id=self.team.id, name="Resend contacts", description="Imported from Resend contacts.", deleted=True
        )
        # Stored by an earlier import under another spelling of a Resend contact's address.
        MessageRecipientPreference.objects.create(
            team_id=self.team.id, identifier="HAPPY@example.com", preferences={"$all": "OPTED_OUT"}
        )

        steps = [*OPT_OUT_STEPS, "contacts", "new_people", "automations"]
        run = runs.start_run(self.team.id, "resend", steps, API_KEY, self.user.id)
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                try:
                    runs.run_step(self.team.id, run.id, step, attempt=1)
                except ImportStepError:
                    assert step == "contacts"
        run.refresh_from_db()

        assert not run.progress["contacts"].get("people_imports") and self.people.events == []
        assert run.progress["contacts"]["status"] != "completed"
        assert "Resend contacts couldn't be imported" in run.progress["contacts"]["last_error"]
        notes = [note for item in run.progress["automations"]["items"] for note in item["notes"]]
        assert notes and not any("added the segment's contacts" in note for note in notes)
        preferences = dict(
            MessageRecipientPreference.objects.filter(team_id=self.team.id).values_list("identifier", "preferences")
        )
        assert preferences["happy@example.com"] == {"$all": "OPTED_OUT"}

    @parameterized.expand(
        [
            (
                "with_new_people",
                [*OPT_OUT_STEPS, "contacts", "new_people", "automations"],
                [("unsubscribed@example.com", False), ("left-a-topic@example.com", True), ("user-hal", True)],
                # The people import only takes addresses Django validates, which leaves out Björk's.
                {
                    "people_to_send": 3,
                    "people": 3,
                    "new_people": 2,
                    "not_sent": 0,
                    "skipped_new_people": 0,
                    "unsendable": 1,
                    "dropped": 1,
                },
                False,
            ),
            (
                "matching_people_only",
                [*OPT_OUT_STEPS, "contacts", "automations"],
                [("user-hal", True)],
                {
                    "people_to_send": 1,
                    "people": 1,
                    "new_people": 0,
                    "not_sent": 0,
                    "skipped_new_people": 2,
                    "unsendable": 1,
                    "dropped": 1,
                },
                False,
            ),
            (
                "capture_refuses",
                [*OPT_OUT_STEPS, "contacts", "new_people", "automations"],
                [("unsubscribed@example.com", False), ("left-a-topic@example.com", True), ("user-hal", True)],
                {
                    "people_to_send": 3,
                    "people": 0,
                    "new_people": 0,
                    "not_sent": 3,
                    "skipped_new_people": 0,
                    "unsendable": 1,
                    "dropped": 1,
                },
                True,
            ),
        ]
    )
    def test_contacts_become_people_once_and_fill_the_cohort_automations_use(
        self,
        _name: str,
        steps: list[str],
        staged: list[tuple[str, bool]],
        counts: dict[str, int],
        capture_refuses: bool,
    ) -> None:
        _create_person(team=self.team, distinct_ids=["user-hal"], properties={"email": "Happy@Example.com"})
        flush_persons_and_events()
        self.resend.data["contacts"] += [
            {"id": f"c0000000-0000-4000-8000-00000000000{n}", "email": email, "unsubscribed": False}
            for n, email in (
                (5, "HAPPY@example.com"),
                (6, " left-a-topic@example.com "),
                (7, "not-an-email"),
                (8, "zoë@bad_domain"),
            )
        ]

        run = runs.start_run(self.team.id, "resend", steps, API_KEY, self.user.id)
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)
        run.refresh_from_db()
        # The workflow sends the stored list once the step completes. A contact who unsubscribed becomes a person but
        # stays out of the cohort.
        plan, segment_plan = run.progress["contacts"]["people_imports"]
        people = self.people.people(plan)
        segment_people = self.people.people(segment_plan)
        assert "people" not in run.progress["contacts"]["counts"]
        # Sends the list the way the workflow does, and records what capture took.
        self.people.capture_refuses = capture_refuses
        try:
            sent = import_contact_chunk(
                self.team.id,
                plan["storage_prefix"],
                0,
                send_events=True,
                created_by_id=self.user.id,
                wait_for_people=False,
            )
            outcome = {"sent": sent.people, "new_people": sent.new_people, "failed_lists": 0}
        except ContactsCaptureFailed:
            outcome = {"sent": 0, "new_people": 0, "failed_lists": 1}
        assert set(plan) == {"cohort_id", "storage_prefix", "chunks", "send_events", "created_by_id"}
        [everyone_plan, _] = runs.run_step(self.team.id, run.id, "contacts", attempt=2)
        assert (everyone_plan.provider, everyone_plan.step) == ("resend", "contacts")
        contacts_before = _import_contacts()
        runs.record_people_import(self.team.id, run.id, "contacts", outcome)
        runs.record_people_import(self.team.id, run.id, "contacts", outcome)
        outcomes = {"imported": counts["people"], "failed": counts["not_sent"]}
        assert {key: _import_contacts()[key] - contacts_before[key] for key in outcomes} == outcomes
        with patch("products.messaging.backend.provider_imports.runs.report_user_action") as report:
            runs.finish_run(self.team.id, run.id)
        assert outcomes.items() <= report.call_args.args[2]["counts"]["contacts"].items()
        run.refresh_from_db()
        assert run.progress["contacts"]["last_error"] == (
            "3 contacts didn't reach PostHog, so their people weren't created or updated. Import again to retry."
            if capture_refuses
            else None
        )
        assert (Cohort.objects.get(id=plan["cohort_id"]).name, plan["send_events"]) == ("Resend contacts", True)
        assert [(person["distinct_id"], person.get("member", True)) for person in people] == staged
        assert people[-1]["properties"] == {"email": "happy@example.com", "first_name": "Hal", "last_name": "Happy"}
        assert run.progress["contacts"]["processed"] == 8
        assert run.progress["contacts"]["counts"] == {**counts, "repeats_merged": 2, "invalid_skipped": 1}
        notes = run.progress["contacts"]["items"][0]["notes"]
        assert {
            "2 contacts had the same email as another contact, ignoring capital letters and spaces, so they were "
            "merged with that contact.",
            "1 contact had no valid email, so it was skipped.",
            "1 contact had a character like é before the @, which PostHog can't send to, so it was skipped.",
        } <= set(notes)
        segment_cohorts = Cohort.objects.filter(team_id=self.team.id, description="Imported from Resend segment seg-1.")
        assert segment_cohorts.count() == 1
        # The segment's list only sets its cohort's members, so its contacts' events go out once, with the list above.
        assert (segment_plan["cohort_id"], segment_plan["send_events"]) == (segment_cohorts.get().id, False)
        assert [person["distinct_id"] for person in segment_people] == ["user-hal"]
        workflow = get_workflow(
            team_id=self.team.id,
            workflow_id=next(
                item["url"].split("/")[2]
                for item in run.progress["automations"]["items"]
                if item["label"] == "Welcome series"
            ),
            user_access_control=None,
            required_level=None,
        )
        tag = next(action for action in cast(list[dict[str, Any]], workflow.actions) if action["id"] == "tag")
        assert tag["config"]["inputs"]["cohort_id"]["value"] == segment_cohorts.get().id


class TestResendTemplateConversion(SimpleTestCase):
    @parameterized.expand(
        [
            ("{{{NAME}}}", True, "{{ variables.NAME | raw }}"),
            ("{{NAME}}", True, "{{ variables.NAME }}"),
            ("{{{NAME}}}", False, "{{ variables.NAME }}"),
            ("{{{NAME|there}}}", True, '{{ variables.NAME | default: "there" | raw }}'),
            ("{{{NAME|it's}}}", False, '{{ variables.NAME | default: "it\'s" }}'),
            ("{{{RESEND_UNSUBSCRIBE_URL}}}", True, "{{ unsubscribe_url }}"),
            ("{{{contact.first_name|friend}}}", False, '{{ variables.first_name | default: "friend" }}'),
            ("{{#if X}}", True, "{% raw %}{{#if X}}{% endraw %}"),
            ("{{else}}", True, "{% raw %}{{else}}{% endraw %}"),
            ("{% assign a = 1 %}", True, "{% raw %}{% assign a = 1 %}{% endraw %}"),
            ("{% endraw %}", True, '{{ "{%" }} endraw %}'),
            ("{{ a endraw }}", True, '{{ "{{" }} a endraw }}'),
            ("{{{ a endraw }}}", True, '{{ "{{" }}{ a endraw }}}'),
            ("Hi {{NAME", True, 'Hi {{ "{{" }}NAME'),
            ("{% if", True, '{{ "{%" }} if'),
            ("Hi {{FIRST, {{{NAME|there}}}", False, 'Hi {{ "{{" }}FIRST, {{ variables.NAME | default: "there" }}'),
            ("{{{NAME|a\\b}}}", False, "{{ variables.NAME }}"),
            ("{{{NAME|Tom &amp; Ann}}}", False, "{{ variables.NAME }}"),
            ("{{{NAME|Tom & Ann}}}", False, '{{ variables.NAME | default: "Tom & Ann" }}'),
            ("plain 🦔 text", True, "plain 🦔 text"),
        ]
    )
    def test_converts_tags(self, source: str, is_html: bool, expected: str) -> None:
        assert convert_text(source, {}, is_html=is_html).text == expected

    @parameterized.expand(
        [
            ("integer", 3, "{{ variables.N | default: 3 }}"),
            ("tiny_float", 0.000001, "{{ variables.N | default: 0.000001 }}"),
            ("huge_float", 1e21, "{{ variables.N | default: 1000000000000000000000 }}"),
            ("not_a_number", float("nan"), "{{ variables.N }}"),
        ]
    )
    def test_numeric_fallbacks_stay_valid_liquid(self, _name: str, fallback: float, expected: str) -> None:
        assert convert_text("{{N}}", {"N": fallback}, is_html=False).text == expected

    def test_unclosed_braces_scan_in_linear_time(self) -> None:
        assert convert_text("{{" * 200_000, {}, is_html=True).text.startswith('{{ "{{" }}')

    def test_notes_name_what_to_review(self) -> None:
        converted = convert_template(
            {
                "status": "draft",
                "subject": "Hi {{{FIRST_NAME}}}",
                "html": "{{{ORDER}}} {{#each X}}",
                "variables": [{"key": "ORDER", "fallback_value": None}],
            }
        )
        joined = " ".join((*converted.notes, *converted.send_notes))
        assert "{{#each X}}" in joined
        assert "FIRST_NAME" in joined
        assert "ORDER" in joined
        assert "isn't published" in joined


class TestResendClientPace(SimpleTestCase):
    LIMIT = {"ratelimit-limit": "10", "ratelimit-policy": "10;w=1"}

    @parameterized.expand(
        [
            ("no_limit_headers", [(200, {})], [0.5, 0.5, 0.5]),
            ("limit_headers", [(200, {**LIMIT, "ratelimit-remaining": "6"})], [0.5, 0.125, 0.125]),
            (
                "window_used_up",
                [(200, {"ratelimit-limit": "10", "ratelimit-remaining": "0", "ratelimit-reset": "1"})],
                [1.0, 1.0, 1.0],
            ),
            (
                "live_sending_filled_the_window",
                [
                    (200, {**LIMIT, "ratelimit-remaining": "0", "ratelimit-reset": "1"}),
                    (200, {**LIMIT, "ratelimit-remaining": "6"}),
                ],
                [1.0, 0.25, 0.25],
            ),
            ("garbage_limit", [(200, {"ratelimit-limit": "-3", "ratelimit-policy": "x"})], [0.5, 0.5, 0.5]),
            ("limit_without_a_window", [(200, {"ratelimit-limit": "10", "ratelimit-remaining": "6"})], [0.5, 0.5, 0.5]),
            (
                "per_minute_limit_without_a_window",
                [
                    (200, {"ratelimit-limit": "60", "ratelimit-remaining": "50", "ratelimit-reset": "59"}),
                    (200, {"ratelimit-limit": "60", "ratelimit-remaining": "40", "ratelimit-reset": "1"}),
                ],
                [0.5, 1.23, 1.23],
            ),
            (
                "huge_reset_without_a_window",
                [(200, {"ratelimit-limit": "10", "ratelimit-remaining": "6", "ratelimit-reset": "9" * 400})],
                [0.5, 7.5, 7.5],
            ),
            (
                "huge_window",
                [(200, {"ratelimit-limit": "10", "ratelimit-remaining": "6", "ratelimit-policy": "10;w=" + "9" * 400})],
                [0.5, 7.5, 7.5],
            ),
            (
                "window_too_long_to_read",
                [
                    (
                        200,
                        {"ratelimit-limit": "10", "ratelimit-remaining": "6", "ratelimit-policy": "10;w=" + "9" * 5000},
                    )
                ],
                [0.5, 0.5, 0.5],
            ),
            (
                "live_sending_got_a_429",
                [
                    (429, {**LIMIT, "ratelimit-remaining": "0", "ratelimit-reset": "1", "retry-after": "1"}),
                    (200, {**LIMIT, "ratelimit-remaining": "6"}),
                ],
                [1.0, 0.25, 0.25, 0.25],
            ),
        ]
    )
    def test_requests_follow_the_rate_limit_resend_reports(
        self, _name: str, responses: list[tuple[int, dict[str, str]]], gaps: list[float]
    ) -> None:
        clock = [0.0]
        sent_at: list[float] = []

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        def get(*_: Any, **__: Any) -> MagicMock:
            status, headers = responses[min(len(sent_at), len(responses) - 1)]
            sent_at.append(clock[0])
            return FakeResend._response(status, {}, headers)

        client_module = "products.messaging.backend.services.resend_client"
        with (
            patch(f"{client_module}.time.monotonic", side_effect=lambda: clock[0]),
            patch(f"{client_module}.ResendClient._sleep", side_effect=sleep),
            patch(f"{client_module}.requests.get", side_effect=get),
        ):
            client = resend_client.ResendClient(API_KEY)
            for _ in range(4):
                client.get("/domains")

        assert [later - earlier for earlier, later in zip(sent_at, sent_at[1:])] == pytest.approx(gaps, abs=0.01)

    def test_a_request_waiting_for_its_time_also_waits_out_a_full_window(self) -> None:
        clock = [0.0]
        sent_at: list[float] = []
        full_window = {**self.LIMIT, "ratelimit-remaining": "0", "ratelimit-reset": "2"}
        open_window = {**self.LIMIT, "ratelimit-remaining": "6"}

        def get(*_: Any, **__: Any) -> MagicMock:
            sent_at.append(clock[0])
            return FakeResend._response(200, {}, full_window if len(sent_at) == 2 else open_window)

        client_module = "products.messaging.backend.services.resend_client"
        with (
            patch(f"{client_module}.time.monotonic", side_effect=lambda: clock[0]),
            patch(f"{client_module}.requests.get", side_effect=get),
        ):
            client = resend_client.ResendClient(API_KEY)

            other_request = [True]

            def sleep(seconds: float) -> None:
                if other_request:
                    other_request.pop()
                    client.get("/domains")
                clock[0] += seconds

            client.get("/domains")
            with patch(f"{client_module}.ResendClient._sleep", side_effect=sleep):
                client.get("/domains")

        assert sent_at[2] >= sent_at[1] + 2

    def test_a_rejected_read_stops_the_rest_of_the_page(self) -> None:
        reads: list[str] = []
        rejected = threading.Event()

        def get(url: str, **_: Any) -> MagicMock:
            reads.append(url)
            if url.endswith("/contacts/c3"):
                rejected.set()
                return FakeResend._response(401, {"name": "invalid_api_key", "message": "API key is invalid"})
            rejected.wait(timeout=5)
            return FakeResend._response(200, {})

        client_module = "products.messaging.backend.services.resend_client"
        with (
            patch(f"{client_module}.ResendClient._sleep"),
            patch(f"{client_module}.REQUESTS_PER_SECOND", 100000),
            patch(f"{client_module}.requests.get", side_effect=get),
        ):
            client = resend_client.ResendClient(API_KEY)
            with self.assertRaises(resend_client.ResendKeyRejected):
                client.each(lambda contact_id: client.get(f"/contacts/{contact_id}"), [f"c{i}" for i in range(100)])

        assert len(reads) < 10

    def test_a_stopped_import_skips_the_rest_of_the_page_it_was_reading(self) -> None:
        reads: list[str] = []
        second_page_started = threading.Event()

        def get(url: str, **_: Any) -> MagicMock:
            reads.append(url)
            if url.endswith("/contacts/p1-c0"):
                second_page_started.set()
            threading.Event().wait(0.01)
            return FakeResend._response(200, {"properties": {"plan": "pro"}})

        pages = iter(
            resend_client.ResendPage(data=[{"id": f"p{page}-c{i}"} for i in range(100)], next_after=None)
            for page in range(2)
        )
        client_module = "products.messaging.backend.services.resend_client"
        with (
            patch(f"{client_module}.ResendClient._sleep"),
            patch(f"{client_module}.REQUESTS_PER_SECOND", 100000),
            patch(f"{client_module}.requests.get", side_effect=get),
        ):
            client = resend_client.ResendClient(API_KEY)
            batches = resend_client.read_ahead(client, pages, partial(resend._read_page_properties, client))
            next(batches)
            assert second_page_started.wait(timeout=5)
            # What a failed save does: the step stops taking pages.
            batches.close()

        assert len([url for url in reads if "/contacts/p1-" in url]) < 10

    def test_reading_pauses_while_a_save_outlasts_the_time_it_may_read_ahead(self) -> None:
        taken: list[int] = []

        def pages() -> Iterator[resend_client.ResendPage]:
            for page in range(30):
                taken.append(page)
                threading.Event().wait(0.05)
                yield resend_client.ResendPage(data=[], next_after=None)

        client_module = "products.messaging.backend.services.resend_client"
        with patch(f"{client_module}.MAX_SECONDS_AHEAD", 0.3):
            client = resend_client.ResendClient(API_KEY)
            batches = resend_client.read_ahead(client, pages(), lambda page: None)
            next(batches)
            # A save that takes much longer than reading may run ahead.
            threading.Event().wait(1.5)
            read_during_save = len(taken)
            batches.close()

        assert read_during_save < 9

    def test_a_stopped_import_ends_a_rate_limit_wait_without_another_request(self) -> None:
        reads: list[str] = []
        waiting = threading.Event()

        def get(url: str, **_: Any) -> MagicMock:
            reads.append(url)
            if url.endswith("/contacts/p1-c0"):
                waiting.set()
                return FakeResend._response(429, {"name": "rate_limit_exceeded"}, {"retry-after": "60"})
            return FakeResend._response(200, {"properties": {"plan": "pro"}})

        pages = iter(
            resend_client.ResendPage(data=[{"id": f"p{page}-c{i}"} for i in range(5)], next_after=None)
            for page in range(2)
        )
        client_module = "products.messaging.backend.services.resend_client"
        with (
            patch(f"{client_module}.REQUESTS_PER_SECOND", 100000),
            patch(f"{client_module}.MAX_PARALLEL_REQUESTS", 1),
            patch(f"{client_module}.requests.get", side_effect=get),
        ):
            client = resend_client.ResendClient(API_KEY)
            batches = resend_client.read_ahead(client, pages, partial(resend._read_page_properties, client))
            next(batches)
            assert waiting.wait(timeout=5)
            reads_while_waiting = len(reads)
            started = time.monotonic()
            batches.close()

        assert time.monotonic() - started < 5
        assert len(reads) == reads_while_waiting


class TestResendImportBudget(SimpleTestCase):
    def test_the_largest_account_finishes_the_steps_that_read_contacts_one_at_a_time(self) -> None:
        # Resend returns a contact's topics and properties only one contact per request.
        per_scan = timedelta(seconds=contacts.MAX_CONTACT_MEMBERSHIPS / resend_client.REQUESTS_PER_SECOND)
        scans = ["topic_opt_outs", "contact_properties"]

        assert all(step in {spec.key for spec in resend.ResendImportProvider.steps} for step in scans)
        assert per_scan * len(scans) < temporal_client.RUN_EXECUTION_TIMEOUT
        assert per_scan < temporal_workflow.STEP_TIMEOUT
        assert runs.STALE_RUN_AGE > temporal_client.RUN_EXECUTION_TIMEOUT
