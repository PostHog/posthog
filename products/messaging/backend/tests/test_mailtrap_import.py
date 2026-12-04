from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from products.cohorts.backend.models.cohort import Cohort
from products.messaging.backend.models.message_preferences import MessageRecipientPreference
from products.messaging.backend.models.message_suppression import MessageSuppression, SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ProviderImportRun
from products.messaging.backend.provider_imports import runs
from products.messaging.backend.provider_imports.base import ImportCredentialsInvalid, ImportProviderUnavailable
from products.messaging.backend.provider_imports.mailtrap import MailtrapImportProvider
from products.messaging.backend.provider_imports.mailtrap_templates import convert_template
from products.messaging.backend.services.mailtrap_client import MailtrapClient
from products.messaging.backend.tests.fake_mailtrap import (
    DOMAIN_ONLY_TOKEN,
    FULL_TOKEN,
    FakeMailtrapServer,
    FakeMailtrapState,
)
from products.messaging.backend.tests.people_import_recorder import PeopleImportRecorder

CLIENT = "products.messaging.backend.services.mailtrap_client"
CONTACT_RUN = ["suppressions", "opt_outs", "contacts", "new_people"]


class _MailtrapTestCase(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.state = FakeMailtrapState()
        self.server = FakeMailtrapServer(self.state)
        self.server.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        settings_override = override_settings(MESSAGING_MAILTRAP_API_URL=self.server.url)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        for target in (
            f"{CLIENT}.time.sleep",
            "products.messaging.backend.provider_imports.runs.start_provider_import_workflow",
        ):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()

    def _run(self, steps: list[str], token: str = FULL_TOKEN, finish: bool = True) -> ProviderImportRun:
        run = runs.start_run(self.team.id, "mailtrap", steps, token, self.user.id)
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)
        # Finishing deletes the stored contact lists, so a test that reads them doesn't finish.
        if finish:
            runs.finish_run(self.team.id, run.id)
        run.refresh_from_db()
        return run

    def _preferences(self) -> dict[str, dict[str, str]]:
        return dict(
            MessageRecipientPreference.objects.filter(team_id=self.team.id).values_list("identifier", "preferences")
        )


class TestMailtrapImport(_MailtrapTestCase):
    def test_suppressions_page_by_last_id_rank_bounces_and_turn_unsubscribes_into_opt_outs(self) -> None:
        # More than one page of 1000, so the second page needs the last id of the first.
        self.state.grow("suppressions", 1200)

        run = self._run(["suppressions"])

        rows = {row.identifier: row for row in MessageSuppression.objects.for_team(self.team.id).filter(deleted=False)}
        assert rows["bounced@example.com"].source == SuppressionSource.BOUNCE
        assert rows["bounced@example.com"].last_bounce_diagnostic == "Bad mailbox 550 5.1.1 user unknown"
        assert rows["complainer@example.com"].source == SuppressionSource.COMPLAINT
        assert rows["manual@example.com"].source == SuppressionSource.MANUAL
        assert rows["both@example.com"].source == SuppressionSource.BOUNCE
        assert "bulk-bounce-1199@example.com" in rows
        # An unsubscribe blocks marketing email only, so it's an opt-out, not a suppression.
        assert "leaver@example.com" not in rows
        assert self._preferences()["leaver@example.com"] == {"$all": "OPTED_OUT"}
        counts = run.progress["suppressions"]["counts"]
        assert (counts["bounced"], counts["opted_out"], counts["invalid"]) == (1202, 1, 1)
        last_ids = [request["query"].get("last_id") for request in self._requests("/api/suppressions")]
        assert last_ids[-2:] == [None, "00000000-0000-4000-8000-000000001099"]
        assert run.status == "completed"

    def test_contacts_fill_a_cohort_per_list_with_fields_and_leave_out_who_unsubscribed(self) -> None:
        people = PeopleImportRecorder(self)
        # More than one page of 50, so the second page needs the token of the first.
        self.state.grow("contacts", 60)

        run = self._run(CONTACT_RUN, finish=False)

        lists = {
            Cohort.objects.get(id=plan["cohort_id"]).name: {
                person["distinct_id"]: person.get("member", True) for person in people.people(plan)
            }
            for plan in run.progress["contacts"]["people_imports"]
        }
        everyone = lists["Mailtrap contacts"]
        assert len(everyone) == 64 and "grown-59@example.com" in everyone
        assert not everyone["dan@example.com"]
        assert set(lists["Beta testers ✨ (from Mailtrap)"]) == {
            "ana@example.com",
            "dan@example.com",
            "emile@example.com",
        }
        assert "Empty list (from Mailtrap)" not in lists
        [plan, *_] = run.progress["contacts"]["people_imports"]
        properties = {person["distinct_id"]: person["properties"] for person in people.people(plan)}
        assert properties["ana@example.com"] == {
            "email": "ana@example.com",
            "first_name": "Ana",
            "company": "Acme",
            "plan": "pro",
        }
        assert properties["emile@example.com"]["vip"] == "true"
        assert (counts := run.progress["contacts"]["counts"])["invalid_skipped"] == 1 and counts["unsendable"] == 1
        assert self._preferences()["dan@example.com"] == {"$all": "OPTED_OUT"}

    def test_templates_convert_to_liquid_keyed_by_uuid_and_skip_what_exists_or_is_empty(self) -> None:
        MessageTemplate.objects.create(team=self.team, name="Mine", key="9b0e7c1d-3a4f-4e5d-8c6b-7a8f9e0d1c2b")

        run = self._run(["templates"])

        welcome = MessageTemplate.objects.get(team_id=self.team.id, key="2f45b0aa-bbed-432f-95e4-e145e1965ba2")
        email = welcome.content["email"]
        assert welcome.name == "Welcome 👋"
        assert email["subject"] == 'Welcome, {{ variables.user_name | join: "," }}!'
        assert "{% for " in email["html"] and "{% if " in email["html"]
        assert "Mailtrap category: Onboarding." in welcome.description
        assert MessageTemplate.objects.get(key="9b0e7c1d-3a4f-4e5d-8c6b-7a8f9e0d1c2b").name == "Mine"
        assert run.progress["templates"]["counts"] == {"needs_review": 1, "already_present": 1, "no_content": 1}

    def test_domains_list_demo_domains_and_the_records_that_clash_with_posthog(self) -> None:
        run = self._run(["domains"])

        items = {item["label"]: item for item in run.progress["domains"]["items"]}
        notes = " ".join(items["mail.example.com"]["notes"])
        assert "already uses the feedback subdomain" in notes
        assert "adds an unsubscribe link" in notes
        assert "hasn't verified" in " ".join(items["news.example.org"]["notes"])
        assert run.progress["domains"]["counts"] == {"needs_setup": 2, "demo": 1}

    @parameterized.expand(
        [
            ("wrong_token", "not-a-real-token", ["templates"], "rejected this API token"),
            ("token_without_contact_access", DOMAIN_ONLY_TOKEN, CONTACT_RUN, "can't read suppressions"),
        ]
    )
    def test_a_token_that_cant_read_the_steps_is_refused_before_the_run_starts(
        self, _name: str, token: str, steps: list[str], message: str
    ) -> None:
        with self.assertRaisesMessage(ImportCredentialsInvalid, message):
            runs.start_run(self.team.id, "mailtrap", steps, token, self.user.id)
        assert not ProviderImportRun.objects.for_team(self.team.id).exists()

    def _requests(self, path: str) -> list[dict[str, Any]]:
        return [request for request in self.state.requests if request["path"] == path]


class TestMailtrapClient(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.state = FakeMailtrapState()
        self.server = FakeMailtrapServer(self.state)
        self.server.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        settings_override = override_settings(MESSAGING_MAILTRAP_API_URL=self.server.url)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        patcher = patch(f"{CLIENT}.time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_rate_limit_waits_and_retries_and_one_that_lasts_names_no_token(self) -> None:
        self.state.failures["/api/domains"] = [429, 429]
        assert len(MailtrapClient(FULL_TOKEN).rows("/api/domains")) == 3

        self.state.failures["/api/domains"] = [429] * 10
        with self.assertRaises(Exception) as raised:
            MailtrapClient(FULL_TOKEN, max_rate_limit_waits=2).rows("/api/domains")
        assert FULL_TOKEN not in str(raised.exception)

    def test_a_contact_cursor_that_does_not_move_ends_the_scan(self) -> None:
        with patch(f"{CLIENT}.requests.get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = {
                "data": [{"email": "a@example.com"}],
                "pagination": {"next_token": "same"},
            }
            pages = list(MailtrapClient(FULL_TOKEN).contact_pages("same"))
        assert len(pages) == 1 and pages[0].next_after is None


class TestMailtrapTemplates(SimpleTestCase):
    @parameterized.expand(
        [
            ("value", "Hi {{name}}", 'Hi {{ variables.name | join: "," }}', ()),
            ("nested_value", "{{user.city}}", '{{ variables.user.city | join: "," }}', ()),
            (
                "helper_mailtrap_lacks",
                "{{formatDate when}}",
                "{% raw %}{{formatDate when}}{% endraw %}",
                ("formatDate",),
            ),
            ("unicode", "Olá {{nome}} 🎉", 'Olá {{ variables.nome | join: "," }} 🎉', ()),
        ]
    )
    def test_subject(self, _name: str, source: str, expected: str, flagged: tuple[str, ...]) -> None:
        converted = convert_template({"subject": source, "body_html": "<p>x</p>"})
        assert converted.subject == expected
        assert all(any(tag in note for note in converted.notes) for tag in flagged)
        assert bool(converted.notes) == bool(flagged)

    def test_invalid_handlebars_stays_as_text_and_says_so(self) -> None:
        converted = convert_template({"subject": "s", "body_html": "<p>{{#each items}}never closed</p>"})
        assert "{%" not in converted.html.replace('{{ "{{" }}', "")
        assert any("isn't valid Handlebars" in note for note in converted.notes)

    def test_triple_braces_print_html_unescaped(self) -> None:
        converted = convert_template({"subject": "s", "body_html": "<div>{{{footer_html}}}</div>"})
        assert "| raw" in converted.html


class TestMailtrapCredentials(SimpleTestCase):
    def test_a_server_error_after_retries_is_reported_as_unavailable(self) -> None:
        with patch(f"{CLIENT}.requests.get") as get, patch(f"{CLIENT}.time.sleep"):
            get.return_value.status_code = 503
            get.return_value.ok = False
            with self.assertRaises(ImportProviderUnavailable):
                MailtrapImportProvider().check_credentials(1, FULL_TOKEN, {}, ["templates"])
