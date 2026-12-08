import json
from typing import Any

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.models.organization import OrganizationMembership

from products.messaging.backend.models.email_hard_bounce import GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
from products.messaging.backend.models.message_category import MessageCategory
from products.messaging.backend.models.message_preferences import (
    ALL_MESSAGE_PREFERENCE_CATEGORY_ID,
    MessageRecipientPreference,
)
from products.messaging.backend.models.message_suppression import MessageSuppression, SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ProviderImportRun
from products.messaging.backend.provider_imports import brevo, runs
from products.messaging.backend.provider_imports.base import (
    ImportCredentialsInvalid,
    ImportCredentialsMissing,
    ImportProviderUnavailable,
    ImportStepError,
)
from products.messaging.backend.provider_imports.contacts import TOO_MANY_CONTACTS_MESSAGE
from products.messaging.backend.services.brevo_client import BrevoClient
from products.messaging.backend.services.suppression import remove_suppressions
from products.messaging.backend.tests.brevo_fake_server import (
    API_KEY,
    MAX_LIMITS,
    FakeBrevo,
    invented_account,
    start_server,
)
from products.messaging.backend.tests.people_import_recorder import PeopleImportRecorder

QUICK_STEPS = ["consent_groups", "blocked_contacts", "opt_outs", "templates", "campaigns", "domains"]


class TestBrevoImport(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeBrevo()
        server = start_server(self.fake)
        self.addCleanup(server.shutdown)
        self._patch("posthog.egress.brevo.transport._API_URL", f"http://127.0.0.1:{server.server_address[1]}/v3")
        client = "products.messaging.backend.services.brevo_client"
        self.sleep = self._patch(f"{client}.time.sleep")
        self._patch(f"{client}.REQUESTS_PER_SECOND", 100000)
        self._patch("products.messaging.backend.provider_imports.runs.start_provider_import_workflow")

    def _patch(self, target: str, *replacement: Any) -> Any:
        patcher = patch(target, *replacement)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _run(self, steps: list[str], settings: dict[str, str] | None = None) -> ProviderImportRun:
        run = runs.start_run(self.team.id, "brevo", steps, API_KEY, self.user.id, settings=settings)
        for step in run.steps:
            try:
                runs.run_step(self.team.id, run.id, step, attempt=1)
            except ImportStepError:
                pass
        runs.finish_run(self.team.id, run.id)
        run.refresh_from_db()
        return run

    def _opt_outs(self) -> dict[str, dict[str, str]]:
        return {
            row.identifier: row.preferences
            for row in MessageRecipientPreference.objects.filter(team_id=self.team.id)
            if row.preferences
        }

    def test_quick_steps_land_each_record_where_posthog_keeps_it(self) -> None:
        run = self._run(QUICK_STEPS)

        assert run.status == "completed"
        suppressions = {
            row.identifier: (row.source, row.hard_bounced_at is not None)
            for row in MessageSuppression.objects.for_team(self.team.id).filter(deleted=False, suppressed=True)
        }
        # Brevo blocks transactional email to every address on this list, so PostHog does too.
        assert suppressions == {
            "bounced@example.com": (SuppressionSource.BOUNCE, True),
            "spam@example.com": (SuppressionSource.COMPLAINT, True),
            "manual@example.com": (SuppressionSource.MANUAL, True),
            "left@example.com": (SuppressionSource.MANUAL, True),
        }
        categories = dict(
            MessageCategory.objects.filter(team_id=self.team.id, deleted=False).values_list("key", "name")
        )
        # Brevo numbers consent groups per account, so the account names them too.
        assert categories == {
            "brevo_consent_org-invented-1_11": "Product updates",
            "brevo_consent_org-invented-1_12": "Events",
        }
        assert not MessageCategory.objects.filter(team_id=self.team.id).exclude(public_description="").exists()
        product_updates = str(
            MessageCategory.objects.get(team_id=self.team.id, key="brevo_consent_org-invented-1_11").id
        )
        events = str(MessageCategory.objects.get(team_id=self.team.id, key="brevo_consent_org-invented-1_12").id)
        # Brevo sends a consent group's campaigns only to contacts who joined it, and only Zoe joined Events.
        never_joined = {product_updates: "OPTED_OUT", events: "OPTED_OUT"}
        assert self._opt_outs() == {
            "Left@Example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"},
            # A blocklisted contact keeps the group opt-outs too, so clearing the global one sends them no group.
            "blocked@example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT", **never_joined},
            "Zoe.Unicode@example.com": {product_updates: "OPTED_OUT"},
            "ada@example.com": never_joined,
            "ADA@example.com": never_joined,
            "sms-only@example.com": never_joined,
        }
        assert run.progress["opt_outs"]["counts"]["no_consent_choices"] == 4
        templates = {
            template.key: template for template in MessageTemplate.objects.filter(team_id=self.team.id, deleted=False)
        }
        assert {key: template.sensitive for key, template in templates.items()} == {
            "brevo-7": True,
            "brevo-8": True,
            "brevo-campaign-31": False,
        }
        shipped = templates["brevo-7"].content["email"]
        assert shipped["subject"] == "Your order {{ variables.ORDER_ID }} is on its way"
        # A transactional send has no person properties, so the contact condition hides its section.
        assert "{% if false %}" in shipped["html"]
        assert "person.properties.PLAN" not in shipped["html"]
        assert shipped["replyTo"] == "support@mail.example.com"
        assert templates["brevo-campaign-31"].content["email"]["preheader"] == (
            "New beans for {{ person.properties.first_name }}"
        )
        assert "news@unknown.example.net isn't a PostHog sender yet" in templates["brevo-8"].description
        assert run.progress["blocked_contacts"]["counts"] == {
            "bounced": 1,
            "complained": 1,
            "manual": 2,
            "unsubscribed": 1,
            "already_present": 0,
            "kept_removed": 0,
            "invalid": 1,
        }
        assert not run.progress["blocked_contacts"].get("items")
        assert run.progress["campaigns"]["counts"]["not_selected"] == 1
        assert run.progress["domains"]["counts"] == {"needs_setup": 2}
        assert run.progress["domains"]["processed"] == 2

    def test_every_request_stays_within_brevo_page_limits_and_reads_oldest_first_where_brevo_sorts(self) -> None:
        self._run(QUICK_STEPS)

        paged = [request for request in self.fake.requests if "limit" in request["query"]]
        assert paged
        assert all(int(request["query"]["limit"]) <= MAX_LIMITS[request["path"]] for request in paged)
        assert all(request["has_key"] for request in paged)
        # Brevo documents no sort on consent groups.
        for request in paged:
            assert request["query"].get("sort") == (None if request["path"] == "/contacts/consent-groups" else "asc")

    def test_templates_convert_before_the_page_save_opens_its_transaction(self) -> None:
        baseline = len(connection.atomic_blocks)
        depths: list[int] = []
        real_convert = brevo.convert_email

        def convert_and_record(*args: Any, **kwargs: Any) -> Any:
            depths.append(len(connection.atomic_blocks))
            return real_convert(*args, **kwargs)

        self._patch("products.messaging.backend.provider_imports.brevo.convert_email", convert_and_record)

        self._run(["templates"])

        assert depths and set(depths) == {baseline}

    def test_choosing_every_campaign_imports_the_sent_one_with_subject_a(self) -> None:
        self.fake.data["campaigns"][1]["recipients"] = {"listIds": [2], "exclusionLists": [3]}

        self._run(["campaigns"], settings={"campaigns": "all"})

        sent = MessageTemplate.objects.get(team_id=self.team.id, key="brevo-campaign-32")
        assert sent.content["email"]["subject"] == "Winter sale: A"
        assert "PostHog imported subject A" in sent.description
        assert "Leave out the same people when you send it from PostHog." in sent.description

    def test_a_preheader_keeps_a_safe_value_escaped(self) -> None:
        self.fake.data["campaigns"][0]["previewText"] = "Hi {{ params.NAME | safe }}"

        self._run(["campaigns"])

        draft = MessageTemplate.objects.get(team_id=self.team.id, key="brevo-campaign-31")
        assert draft.content["email"]["preheader"] == "Hi {{ variables.NAME }}"

    @parameterized.expand(
        [
            ("large_once_converted", "products.messaging.backend.provider_imports.brevo.MAX_CONVERTED_HTML_CHARS", 10),
            # Printing the source instead would show what its tags hide.
            ("too_many_tags", "products.messaging.backend.provider_imports.brevo_templates.MAX_TAGS", 1),
        ]
    )
    def test_an_email_too_large_to_convert_is_skipped_with_a_note(self, _name: str, limit: str, value: int) -> None:
        self._patch(limit, value)

        run = self._run(["templates"])

        assert not MessageTemplate.objects.filter(team_id=self.team.id).exists()
        assert run.progress["templates"]["counts"]["too_large"] == 2

    def test_emails_that_together_store_more_than_one_import_takes_stop_the_step(self) -> None:
        self._patch("products.messaging.backend.provider_imports.runs.MAX_STORED_BYTES", 1000)

        run = self._run(["templates"])

        assert not MessageTemplate.objects.filter(team_id=self.team.id).exists()
        assert run.progress["templates"]["last_error"] == runs.STORED_TOO_MUCH_MESSAGE

    def test_importing_again_leaves_what_posthog_already_has(self) -> None:
        self._run(QUICK_STEPS)
        MessageTemplate.objects.filter(team_id=self.team.id, key="brevo-7").update(name="Edited in PostHog")

        run = self._run(QUICK_STEPS)

        assert MessageTemplate.objects.get(team_id=self.team.id, key="brevo-7").name == "Edited in PostHog"
        assert run.progress["templates"]["counts"] == {"already_present": 2, "no_content": 1}
        assert run.progress["consent_groups"]["counts"]["already_present"] == 2

    def test_contacts_fill_one_cohort_per_list_without_who_left(self) -> None:
        people = PeopleImportRecorder(self)
        # Brevo blocks WhatsApp to this contact as well as SMS, so neither number carries over.
        sms_only = next(c for c in self.fake.data["contacts"] if c["email"] == "sms-only@example.com")
        sms_only["whatsappBlacklisted"] = True
        sms_only["attributes"]["WHATSAPP"] = "+15555550101"
        self.fake.data["contacts"].append(
            {"id": 7, "email": "pending@example.com", "listIds": [2], "attributes": {"DOUBLE_OPT-IN": 2}}
        )

        run = runs.start_run(
            self.team.id, "brevo", ["blocked_contacts", "opt_outs", "contacts", "new_people"], API_KEY, self.user.id
        )
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                runs.run_step(self.team.id, run.id, step, attempt=1)
        run.refresh_from_db()

        plans = run.progress["contacts"]["people_imports"]
        everyone, newsletter, beta = (people.people(plan) for plan in plans)
        by_email = {person["distinct_id"]: person for person in everyone}
        assert by_email["ada@example.com"]["properties"] == {
            "email": "ada@example.com",
            "first_name": "Ada",
            "last_name": "Lovelace",
            "PLAN": "Pro",
            "INTERESTS": "news, tips",
            "COMPANY": "Analytical Engines",
        }
        assert by_email["Zoe.Unicode@example.com"]["properties"]["first_name"] == "Zoë 🌸"
        # Brevo blocks SMS to this contact, so the number stays behind.
        assert by_email["sms-only@example.com"]["properties"] == {"email": "sms-only@example.com"}
        # A list's cohort sends no person updates, so it stores only each contact's email.
        assert all(set(person.get("properties") or {}) <= {"email"} for person in [*newsletter, *beta])
        # A blocklisted contact, or one who never confirmed a double opt-in, becomes a person but stays out of every
        # cohort, and a contact who left a list stays out of that list's cohort.
        assert by_email["blocked@example.com"]["member"] is False
        assert by_email["pending@example.com"]["member"] is False
        items = {item["label"] for item in run.progress["contacts"]["items"]}
        assert items == {
            "Brevo contacts (Invented Coffee Co)",
            "Newsletter (from Brevo)",
            "Beta testers ☕ (from Brevo)",
        }
        assert {person["distinct_id"]: person.get("member", True) for person in newsletter} == {
            "ada@example.com": True,
            "Zoe.Unicode@example.com": True,
            "blocked@example.com": False,
            "pending@example.com": False,
        }
        assert [person["distinct_id"] for person in beta] == ["ada@example.com"]
        assert run.progress["contacts"]["counts"]["unconfirmed"] == 1
        assert run.progress["contacts"]["counts"]["repeats_merged"] == 1
        assert run.progress["contacts"]["counts"]["invalid_skipped"] == 1

    def test_a_second_brevo_account_fills_cohorts_of_its_own(self) -> None:
        PeopleImportRecorder(self)
        steps = ["blocked_contacts", "opt_outs", "contacts"]

        def import_contacts() -> list[int]:
            run = runs.start_run(self.team.id, "brevo", steps, API_KEY, self.user.id)
            with self.captureOnCommitCallbacks(execute=True):
                for step in run.steps:
                    runs.run_step(self.team.id, run.id, step, attempt=1)
            runs.finish_run(self.team.id, run.id)
            run.refresh_from_db()
            return [plan["cohort_id"] for plan in run.progress["contacts"]["people_imports"]]

        first = import_contacts()
        assert import_contacts() == first
        self.fake.data["account"] = {**self.fake.data["account"], "organization_id": "org-invented-2"}

        second = import_contacts()

        assert not set(first) & set(second)

    def test_an_opt_in_made_in_posthog_is_kept_and_counted_for_a_review(self) -> None:
        MessageRecipientPreference.objects.create(
            team_id=self.team.id,
            identifier="blocked@example.com",
            preferences={ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_IN"},
        )

        run = self._run(QUICK_STEPS)

        assert self._opt_outs()["blocked@example.com"][ALL_MESSAGE_PREFERENCE_CATEGORY_ID] == "OPTED_IN"
        assert run.progress["opt_outs"]["counts"]["kept_opted_in"] == 1

    def test_consent_groups_turned_off_skip_with_a_note_and_opt_outs_still_run(self) -> None:
        self.fake.data["consent_groups_enabled"] = False

        run = self._run(["consent_groups", "opt_outs"])

        assert run.status == "completed"
        assert run.progress["consent_groups"]["items"][0]["notes"] == [
            "Consent groups are turned off in this Brevo account, so there's nothing to import."
        ]
        assert set(self._opt_outs()) == {"blocked@example.com"}

    @parameterized.expand(
        [
            (
                "ip_addresses_listed",
                ["192.0.2.10", "192.0.2.11"],
                "add PostHog's to that list: 192.0.2.10, 192.0.2.11.",
            ),
            ("no_ip_addresses_published", [], "contact PostHog support for the addresses to add to that list."),
        ]
    )
    def test_a_refused_key_points_to_posthogs_ip_addresses(
        self, _name: str, addresses: list[str], guidance: str
    ) -> None:
        self.fake.fail(r"/account", 401, body={"code": "unauthorized", "message": "Invented refusal"})

        with override_settings(PUBLIC_EGRESS_IP_ADDRESSES=addresses):
            with self.assertRaisesMessage(ImportCredentialsInvalid, guidance):
                runs.start_run(self.team.id, "brevo", ["templates"], API_KEY, self.user.id)

    @parameterized.expand(
        [
            ("wrong_key", "xkeysib-" + "f" * 64 + "-WrongKeyInvented", ImportCredentialsInvalid, "Brevo rejected"),
            ("smtp_key", "xsmtpsib-" + "a" * 64 + "-SmtpKeyInvented", ImportCredentialsInvalid, "SMTP key"),
            ("blank_key", "   ", ImportCredentialsMissing, "Enter your Brevo API key"),
            # Another tool's key never goes to Brevo.
            ("posthog_key", "phx_" + "a" * 40, ImportCredentialsInvalid, "doesn't look like a Brevo API key"),
        ]
    )
    def test_a_key_that_cannot_read_is_refused_before_a_run_starts(
        self, _name: str, key: str, error: type[Exception], message: str
    ) -> None:
        with self.assertRaisesMessage(error, message):
            runs.start_run(self.team.id, "brevo", ["templates"], key, self.user.id)

        assert not ProviderImportRun.objects.for_team(self.team.id).exists()
        if not key.strip().startswith("x"):
            assert not self.fake.requests

    @parameterized.expand(
        [
            ("named_reset", "42", [42.0, 42.0]),
            ("unreadable_reset", "nan", [1.0, 2.0]),
        ]
    )
    def test_a_rate_limit_waits_for_the_reset_brevo_names(self, _name: str, reset: str, waits: list[float]) -> None:
        self.fake.fail(r"/smtp/templates", 429, times=2, headers={"x-sib-ratelimit-reset": reset})

        run = self._run(["templates"])

        assert run.status == "completed"
        assert [call.args[0] for call in self.sleep.call_args_list] == waits

    def test_a_reset_too_far_away_stops_the_step_to_retry_later_instead_of_waiting(self) -> None:
        self.fake.fail(r"/smtp/templates", 429, times=2, headers={"x-sib-ratelimit-reset": "3600"})

        run = self._run(["templates"])

        assert not self.sleep.call_args_list
        assert run.progress["templates"]["last_error"].startswith("Brevo's rate limit resets in about 60 minutes.")

    @parameterized.expand(
        [
            ("redirect", 302, {"message": "Moved"}, None, "Couldn't reach Brevo (EgressRedirectRefused)."),
            ("count_without_records", 200, {"count": 3}, None, "Brevo sent no records for /smtp/templates"),
            ("too_large", None, None, 2000, "Brevo's response for /smtp/templates is larger than one import takes."),
        ]
    )
    def test_a_response_without_the_records_fails_the_step_instead_of_reading_as_empty(
        self, _name: str, status: int | None, body: dict[str, Any] | None, max_bytes: int | None, error: str
    ) -> None:
        if status is not None:
            self.fake.fail(r"/smtp/templates", status, times=10, body=body)
        if max_bytes is not None:
            self._patch("products.messaging.backend.services.brevo_client.MAX_RESPONSE_BYTES", max_bytes)
            self.fake.data["templates"][0]["htmlContent"] += "<p>filler</p>" * max_bytes

        run = self._run(["templates"])

        assert run.progress["templates"]["status"] == "failed"
        assert run.progress["templates"]["last_error"].startswith(error)
        assert not MessageTemplate.objects.filter(team_id=self.team.id).exists()

    def _blocklisted_contacts(self, count: int) -> list[dict[str, Any]]:
        return [
            {"id": n, "email": f"c{n}@example.com", "emailBlacklisted": True, "listIds": [], "attributes": {}}
            for n in range(1, count + 1)
        ]

    def _crash_on_second_opt_out_page(self) -> None:
        self._patch("products.messaging.backend.provider_imports.brevo.CONTACTS_PAGE_SIZE", 2)
        real_import = brevo.import_opt_outs
        calls: list[int] = []

        def crash_on_second_page(team_id: int, opt_outs: Any, created_by_id: int | None) -> Any:
            calls.append(len(opt_outs))
            if len(calls) == 2:
                raise ImportProviderUnavailable("The worker stopped.")
            return real_import(team_id, opt_outs, created_by_id)

        self._patch("products.messaging.backend.provider_imports.brevo.import_opt_outs", crash_on_second_page)

    @parameterized.expand(
        [
            ("nothing_deleted", None),
            ("earlier_contact_deleted", 0),
            ("last_saved_contact_deleted", 1),
        ]
    )
    def test_an_opt_out_scan_resumed_after_deletions_in_brevo_reads_every_contact_left(
        self, _name: str, deleted: int | None
    ) -> None:
        contacts = self._blocklisted_contacts(6)
        self.fake.data["contacts"] = list(contacts)
        self._crash_on_second_opt_out_page()
        run = runs.start_run(self.team.id, "brevo", ["opt_outs"], API_KEY, self.user.id)

        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, "opt_outs", attempt=1)
        if deleted is not None:
            del self.fake.data["contacts"][deleted]
        runs.run_step(self.team.id, run.id, "opt_outs", attempt=2)

        assert set(self._opt_outs()) == {contact["email"] for contact in contacts}

    def test_an_opt_out_scan_that_keeps_losing_its_place_stops_instead_of_rereading(self) -> None:
        contacts = self._blocklisted_contacts(6)
        self.fake.data["contacts"] = list(contacts)
        self._crash_on_second_opt_out_page()
        self._patch("products.messaging.backend.provider_imports.brevo.MAX_SCAN_RECOVERIES", 0)
        run = runs.start_run(self.team.id, "brevo", ["opt_outs"], API_KEY, self.user.id)
        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, "opt_outs", attempt=1)
        del self.fake.data["contacts"][1]

        with self.assertRaisesMessage(ImportProviderUnavailable, "kept changing"):
            runs.run_step(self.team.id, run.id, "opt_outs", attempt=2)

    def test_a_short_page_before_brevos_count_does_not_end_the_opt_out_scan(self) -> None:
        contacts = self._blocklisted_contacts(6)
        self.fake.data["contacts"] = contacts
        self._patch("products.messaging.backend.provider_imports.brevo.CONTACTS_PAGE_SIZE", 3)
        self.fake.fail(r"/contacts", 200, body={"contacts": contacts[:2], "count": 6})

        run = self._run(["opt_outs"])

        assert run.progress["opt_outs"]["status"] == "completed"
        assert set(self._opt_outs()) == {contact["email"] for contact in contacts}

    def test_a_contacts_import_after_a_failed_opt_out_scan_reads_every_contact_again(self) -> None:
        contacts = self._blocklisted_contacts(6)
        contacts[0]["emailBlacklisted"] = False
        self.fake.data["contacts"] = contacts
        self._crash_on_second_opt_out_page()
        failed = runs.start_run(self.team.id, "brevo", ["opt_outs"], API_KEY, self.user.id)
        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, failed.id, "opt_outs", attempt=1)
        runs.finish_run(self.team.id, failed.id)
        # Unsubscribed in Brevo between the two imports, on the page the failed scan already saved.
        contacts[0]["emailBlacklisted"] = True

        run = runs.start_run(self.team.id, "brevo", ["blocked_contacts", "opt_outs", "contacts"], API_KEY, self.user.id)
        for step in ("blocked_contacts", "opt_outs"):
            runs.run_step(self.team.id, run.id, step, attempt=1)

        assert "c1@example.com" in self._opt_outs()

    def test_a_contact_who_unsubscribes_after_the_opt_out_scan_is_opted_out_by_the_contacts_step(self) -> None:
        PeopleImportRecorder(self)
        run = runs.start_run(self.team.id, "brevo", ["blocked_contacts", "opt_outs", "contacts"], API_KEY, self.user.id)
        for step in ("blocked_contacts", "opt_outs"):
            runs.run_step(self.team.id, run.id, step, attempt=1)
        assert ALL_MESSAGE_PREFERENCE_CATEGORY_ID not in self._opt_outs().get("ada@example.com", {})
        self.fake.data["contacts"][0]["emailBlacklisted"] = True

        with self.captureOnCommitCallbacks(execute=True):
            runs.run_step(self.team.id, run.id, "contacts", attempt=1)

        assert self._opt_outs()["ada@example.com"][ALL_MESSAGE_PREFERENCE_CATEGORY_ID] == "OPTED_OUT"

    @parameterized.expand(
        [
            ("suppressed_complaint", SuppressionSource.COMPLAINT, True),
            ("added_by_hand", SuppressionSource.MANUAL, True),
            ("soft_bounces_only", SuppressionSource.BOUNCE, False),
        ]
    )
    def test_an_address_posthog_already_lists_gains_brevos_transactional_block(
        self, _name: str, source: SuppressionSource, suppressed: bool
    ) -> None:
        MessageSuppression.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            identifier="spam@example.com",
            source=source,
            reason="Recorded by PostHog",
            suppressed=suppressed,
            transient_bounce_count=0 if suppressed else 2,
        )

        self._run(["blocked_contacts"])

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="spam@example.com")
        assert (row.suppressed, row.hard_bounced_at is not None) == (True, True)
        if suppressed:
            assert (row.source, row.reason) == (source, "Recorded by PostHog")

    def test_an_address_removed_in_posthog_after_brevo_blocked_it_stays_removed_and_is_counted(self) -> None:
        MessageSuppression.objects.for_team(self.team.id).create(
            team_id=self.team.id, identifier="spam@example.com", source=SuppressionSource.MANUAL, suppressed=True
        )
        with time_machine.travel("2026-03-10T00:00:00Z", tick=False):
            remove_suppressions(self.team.id, ["spam@example.com"], confirm_complaints=False)

        run = self._run(["blocked_contacts"])

        assert not MessageSuppression.objects.for_team(self.team.id).get(identifier="spam@example.com").suppressed
        assert run.progress["blocked_contacts"]["counts"]["kept_removed"] == 1

    def test_an_address_brevo_blocks_without_a_reason_is_still_blocked(self) -> None:
        self.fake.data["blocked"] = [{"email": "no-reason@example.com", "senderEmail": None, "reason": {}}]

        self._run(["blocked_contacts"])

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="no-reason@example.com")
        assert (row.suppressed, row.hard_bounced_at is not None) == (True, True)

    def test_a_blocked_contact_deleted_mid_read_skips_none_of_the_others(self) -> None:
        self._patch("products.messaging.backend.provider_imports.brevo_records.BLOCKED_PAGE_SIZE", 3)
        self.fake.data["blocked"] = [
            {"email": f"b{n}@example.com", "senderEmail": None, "reason": {"code": "hardBounce"}} for n in range(8)
        ]
        real_get = BrevoClient.get
        reads: list[str] = []

        def delete_after_the_first_page(client: BrevoClient, path: str, params: Any = None) -> Any:
            body = real_get(client, path, params)
            if path == "/smtp/blockedContacts":
                reads.append(path)
                if len(reads) == 1:
                    del self.fake.data["blocked"][0]
            return body

        self._patch("products.messaging.backend.services.brevo_client.BrevoClient.get", delete_after_the_first_page)

        self._run(["blocked_contacts"])

        saved = set(MessageSuppression.objects.for_team(self.team.id).values_list("identifier", flat=True))
        assert {f"b{n}@example.com" for n in range(1, 8)} <= saved

    def test_domains_brevo_blocks_are_named_since_posthog_cant_block_them(self) -> None:
        self.fake.data["blocked_domains"] = ["blocked-domain.example.com"]

        run = self._run(["blocked_contacts"])

        notes = {item["label"]: item["notes"] for item in run.progress["blocked_contacts"]["items"]}
        assert "blocked-domain.example.com" in notes["Blocked domains"][0]

    def test_an_unverified_domain_is_listed_without_being_locked(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        locked: list[str] = []
        self._patch(
            "products.messaging.backend.provider_imports.domain_setup.lock_sender_domain",
            lambda cursor, name: locked.append(name),
        )

        run = self._run(["domain_setup"])

        assert "pending.example.org" not in locked
        items = {item["label"]: item for item in run.progress["domain_setup"]["items"]}
        assert items["pending.example.org"]["notes"][0].startswith("Brevo hasn't verified this domain")
        assert run.progress["domain_setup"]["counts"]["not_verified"] == 1

    def test_a_long_account_id_keeps_each_consent_group_apart(self) -> None:
        self.fake.data["account"] = {**self.fake.data["account"], "organization_id": "o" * 64}

        self._run(["consent_groups"])

        keys = list(MessageCategory.objects.filter(team_id=self.team.id).values_list("key", flat=True))
        assert len(set(keys)) == 2 and all(len(key) <= 64 for key in keys)

    def test_a_second_accounts_consent_groups_get_categories_of_their_own(self) -> None:
        self._run(["consent_groups"])
        self.fake.data["account"] = {**self.fake.data["account"], "organization_id": "org-invented-2"}
        for group, name in zip(self.fake.data["consent_groups"], ["Second news", "Second events"]):
            group["name"] = name

        self._run(["consent_groups"])

        keys = set(MessageCategory.objects.filter(team_id=self.team.id).values_list("key", flat=True))
        assert keys == {
            "brevo_consent_org-invented-1_11",
            "brevo_consent_org-invented-1_12",
            "brevo_consent_org-invented-2_11",
            "brevo_consent_org-invented-2_12",
        }

    @parameterized.expand([("consent_groups",), ("opt_outs",)])
    def test_too_many_consent_groups_fail_the_step_instead_of_writing_part_of_them(self, step: str) -> None:
        self._patch("products.messaging.backend.provider_imports.brevo.MAX_CONSENT_GROUPS", 1)

        run = self._run([step])

        assert run.progress[step]["status"] == "failed"
        assert not self._opt_outs()
        assert not MessageCategory.objects.filter(team_id=self.team.id).exists()

    def test_contacts_without_a_usable_address_still_count_toward_the_contact_limit(self) -> None:
        # Room for every contact in the fixture and its list memberships, but not for the unusable ones added below.
        limit = 2 * len(self.fake.data["contacts"])
        self._patch("products.messaging.backend.provider_imports.brevo.MAX_CONTACT_MEMBERSHIPS", limit)
        run = runs.start_run(self.team.id, "brevo", ["blocked_contacts", "opt_outs", "contacts"], API_KEY, self.user.id)
        for step in ("blocked_contacts", "opt_outs"):
            runs.run_step(self.team.id, run.id, step, attempt=1)
        # Added in Brevo after the opt-out scan, which would have turned the account away.
        self.fake.data["contacts"].extend(
            {"id": 90_000 + index, "email": "not an address", "listIds": [], "attributes": {}} for index in range(limit)
        )

        with self.assertRaisesMessage(ImportStepError, "more contacts"):
            runs.run_step(self.team.id, run.id, "contacts", attempt=1)

    def test_an_account_brevo_counts_over_the_contact_limit_fails_the_opt_out_scan_before_writing(self) -> None:
        self._patch("products.messaging.backend.provider_imports.brevo.CONTACTS_PAGE_SIZE", 2)
        self._patch(
            "products.messaging.backend.provider_imports.brevo.MAX_CONTACT_MEMBERSHIPS",
            len(self.fake.data["contacts"]) - 1,
        )

        run = self._run(["opt_outs"])

        assert run.progress["opt_outs"]["status"] == "failed"
        assert run.progress["opt_outs"]["last_error"].startswith(TOO_MANY_CONTACTS_MESSAGE)
        assert not MessageRecipientPreference.objects.filter(team_id=self.team.id).exists()

    def test_a_resumed_opt_out_scan_counts_the_contacts_read_before_it_toward_the_limit(self) -> None:
        self.fake.data["contacts"] = self._blocklisted_contacts(6)
        self._crash_on_second_opt_out_page()
        self._patch("products.messaging.backend.provider_imports.brevo.MAX_CONTACT_MEMBERSHIPS", 4)
        real_get = BrevoClient.get

        def without_count(client: BrevoClient, path: str, params: Any = None) -> Any:
            body = real_get(client, path, params)
            return {key: value for key, value in body.items() if key != "count"} if path == "/contacts" else body

        self._patch("products.messaging.backend.services.brevo_client.BrevoClient.get", without_count)
        run = runs.start_run(self.team.id, "brevo", ["opt_outs"], API_KEY, self.user.id)
        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, "opt_outs", attempt=1)

        with self.assertRaisesMessage(ImportStepError, TOO_MANY_CONTACTS_MESSAGE):
            runs.run_step(self.team.id, run.id, "opt_outs", attempt=2)

        assert set(self._opt_outs()) == {f"c{n}@example.com" for n in range(1, 5)}

    def test_a_copy_of_the_global_bounce_list_becomes_the_teams_own_block(self) -> None:
        MessageSuppression.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            identifier="spam@example.com",
            source=SuppressionSource.BOUNCE,
            reason="Copied from the global list",
            suppressed=True,
            hard_bounced_at=timezone.now(),
            last_bounce_diagnostic=GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC,
        )

        self._run(["blocked_contacts"])

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="spam@example.com")
        assert row.hard_bounced_at is not None
        assert row.last_bounce_diagnostic != GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC

    def test_a_block_brevo_scopes_to_one_sender_is_named_and_blocks_every_sender(self) -> None:
        data = invented_account()
        data["blocked"] = [
            {
                "email": "one-sender@example.com",
                "senderEmail": "hello@mail.example.com",
                "reason": {"code": "adminBlocked"},
            },
            {"email": "everyone@example.com", "senderEmail": None, "reason": {"code": "adminBlocked"}},
        ]
        self.fake.data = data

        run = self._run(["blocked_contacts"])

        rows = MessageSuppression.objects.for_team(self.team.id).filter(suppressed=True)
        assert {row.identifier: row.hard_bounced_at is not None for row in rows} == {
            "one-sender@example.com": True,
            "everyone@example.com": True,
        }
        assert run.progress["blocked_contacts"]["items"][0]["notes"] == [
            "Brevo blocks 1 of these addresses for some senders only. PostHog can't block an address for one sender, "
            "so it blocks them for every sender."
        ]

    @parameterized.expand(
        [
            ("bounce_over_a_team_block", "adminBlocked", "hardBounce", SuppressionSource.BOUNCE),
            # Removing a complaint asks for confirmation, so a later hard bounce doesn't hide it.
            ("complaint_over_a_bounce", "contactFlaggedAsSpam", "hardBounce", SuppressionSource.COMPLAINT),
        ]
    )
    def test_the_strongest_reason_on_any_page_names_the_suppression(
        self, _name: str, first: str, later: str, source: SuppressionSource
    ) -> None:
        data = invented_account()
        filler = [
            {"email": f"bounce{n}@example.com", "reason": {"code": "hardBounce"}, "blockedAt": "2026-03-02"}
            for n in range(150)
        ]
        data["blocked"] = [
            {"email": "both@example.com", "reason": {"code": first}, "blockedAt": "2026-03-01"},
            *filler,
            {"email": "both@example.com", "reason": {"code": later}, "blockedAt": "2026-03-03"},
        ]
        self.fake.data = data

        self._run(["blocked_contacts"])

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="both@example.com")
        assert (row.source, row.hard_bounced_at is not None) == (source, True)
        assert MessageSuppression.objects.for_team(self.team.id).filter(source=SuppressionSource.BOUNCE).count() == (
            151 if source == SuppressionSource.BOUNCE else 150
        )

    @parameterized.expand(
        [
            ("same_list", 250, [], [100, 100, 100, 100, 50], 250),
            # Brevo unblocked everyone after the first batch before the retry.
            ("list_shrank", 100, [], [100, 100, 100], 100),
            # Brevo blocked an address that sorts before where the first attempt stopped.
            ("blocked_meanwhile", 250, ["a-new@example.com"], [100, 100, 100, 100, 51], 251),
        ]
    )
    def test_a_retried_blocked_list_saves_every_address_brevo_lists_now(
        self, _name: str, kept_for_retry: int, added: list[str], batches: list[int], saved: int
    ) -> None:
        data = invented_account()
        data["blocked"] = [
            *({"email": f"b{n:03}@example.com", "reason": {"code": "hardBounce"}} for n in range(250)),
            {"email": "broken", "reason": {"code": "hardBounce"}},
        ]
        self.fake.data = data
        self._patch("products.messaging.backend.provider_imports.brevo.BLOCKED_BATCH_SIZE", 100)
        real_import = brevo.import_suppressions
        calls: list[int] = []

        def crash_on_second_batch(team_id: int, records: Any, created_by_id: int | None) -> Any:
            records = list(records)
            calls.append(len(records))
            if len(calls) == 2:
                raise ImportProviderUnavailable("The worker stopped.")
            return real_import(team_id, records, created_by_id)

        self._patch("products.messaging.backend.provider_imports.brevo.import_suppressions", crash_on_second_batch)
        run = runs.start_run(self.team.id, "brevo", ["blocked_contacts"], API_KEY, self.user.id)

        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, "blocked_contacts", attempt=1)
        run.refresh_from_db()
        # The saved progress outlives the key, so it holds no recipient address.
        assert run.progress["blocked_contacts"]["checkpoint"]
        assert "@" not in json.dumps(run.progress["blocked_contacts"]["checkpoint"])
        self.fake.data["blocked"] = [
            *data["blocked"][:kept_for_retry],
            *({"email": email, "reason": {"code": "hardBounce"}} for email in added),
            data["blocked"][-1],
        ]
        runs.run_step(self.team.id, run.id, "blocked_contacts", attempt=2)
        run.refresh_from_db()

        assert calls == batches
        bounces = MessageSuppression.objects.for_team(self.team.id).filter(source=SuppressionSource.BOUNCE)
        assert bounces.count() == saved
        assert run.progress["blocked_contacts"]["counts"]["invalid"] == 1

    def test_a_failed_page_resumes_from_its_offset_on_the_next_try(self) -> None:
        data = invented_account()
        data["templates"] = [
            {**data["templates"][0], "id": 100 + n, "name": f"Template {n}", "htmlContent": f"<p>{n}</p>"}
            for n in range(60)
        ]
        self.fake.data = data
        self.fake.fail(r"/smtp/templates", 500, times=10, skip=1)
        run = runs.start_run(self.team.id, "brevo", ["templates"], API_KEY, self.user.id)

        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, "templates", attempt=1)
        self.fake.failures.clear()
        runs.run_step(self.team.id, run.id, "templates", attempt=2)

        offsets = [r["query"]["offset"] for r in self.fake.requests if r["path"] == "/smtp/templates"]
        assert offsets[0] == "0" and offsets[-1] == "50" and "0" not in offsets[1:]
        assert MessageTemplate.objects.filter(team_id=self.team.id, key__startswith="brevo-1").count() == 60
