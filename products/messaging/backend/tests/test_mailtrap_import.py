import re
import json
from contextlib import AbstractContextManager, nullcontext
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.egress.mailtrap import transport as mailtrap_transport
from posthog.models import Team
from posthog.models.integration import Integration
from posthog.token_bucket import Budget

from products.cohorts.backend.models.cohort import Cohort
from products.messaging.backend.models.email_hard_bounce import GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
from products.messaging.backend.models.message_preferences import MessageRecipientPreference
from products.messaging.backend.models.message_suppression import MessageSuppression, SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ProviderImportRun
from products.messaging.backend.models.transactional_email_key import TransactionalEmailKey
from products.messaging.backend.provider_imports import mailtrap, runs
from products.messaging.backend.provider_imports.base import (
    ImportCredentialsInvalid,
    ImportProviderUnavailable,
    ImportTooLarge,
)
from products.messaging.backend.services import imported_data
from products.messaging.backend.tests.fake_mailtrap import (
    DOMAIN_ONLY_TOKEN,
    FULL_TOKEN,
    FakeMailtrapServer,
    FakeMailtrapState,
    suppression,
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
        api_url = patch.object(mailtrap_transport, "_API_URL", self.server.url)
        api_url.start()
        self.addCleanup(api_url.stop)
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
        self.state.account["suppressions"].insert(0, suppression(9000, "manual import", "cross-page@example.com"))
        self.state.account["suppressions"].append(suppression(9001, "hard bounce", "cross-page@example.com"))
        self.state.account["suppressions"].append(
            suppression(9002, "unsubscription", "transactional-leaver@example.com", "transactional")
        )
        self.state.account["suppressions"].append(suppression(9003, "spam complaint", "known@example.com", "any"))
        MessageSuppression.objects.for_team(self.team.id).create(
            team=self.team, identifier="known@example.com", source=SuppressionSource.COMPLAINT, suppressed=True
        )
        marker = suppression(9004, "hard bounce", "marker@example.com")
        marker.update(message_bounce_category=None, message_esp_response=GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC)
        self.state.account["suppressions"].append(marker)
        # A copy of a global bounce hold, which the send path clears once the hold lapses.
        MessageSuppression.objects.for_team(self.team.id).create(
            team=self.team,
            identifier="complainer@example.com",
            source=SuppressionSource.BOUNCE,
            suppressed=True,
            last_bounce_diagnostic=GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC,
            hard_bounced_at=timezone.now(),
        )

        run = self._run(["suppressions"])

        rows = {row.identifier: row for row in MessageSuppression.objects.for_team(self.team.id).filter(deleted=False)}
        assert rows["bounced@example.com"].source == SuppressionSource.BOUNCE
        assert rows["bounced@example.com"].last_bounce_diagnostic == "Bad mailbox 550 5.1.1 user unknown"
        assert rows["complainer@example.com"].source == SuppressionSource.COMPLAINT
        assert rows["manual@example.com"].source == SuppressionSource.MANUAL
        # A complaint keeps its source, so removing the address still asks for confirmation, and the bounce still
        # blocks transactional email.
        assert (rows["both@example.com"].source, rows["both@example.com"].hard_bounced_at is not None) == (
            SuppressionSource.COMPLAINT,
            True,
        )
        # The complaint becomes the project's own, so it outlasts the global hold the row was copied from.
        assert rows["complainer@example.com"].last_bounce_diagnostic != GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
        # The send path would take this text for a global copy and release the bounce.
        assert rows["marker@example.com"].last_bounce_diagnostic != GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
        assert rows["cross-page@example.com"].source == SuppressionSource.BOUNCE
        assert rows["cross-page@example.com"].hard_bounced_at is not None
        assert "bulk-bounce-1199@example.com" in rows
        # An unsubscribe blocks marketing email only, so it's an opt-out, not a suppression.
        assert "leaver@example.com" not in rows
        assert self._preferences()["leaver@example.com"] == {"$all": "OPTED_OUT"}
        # Mailtrap blocks transactional email on the "any" and "transactional" streams, so PostHog does too.
        blocks_transactional = {
            identifier: (rows[identifier].source, rows[identifier].hard_bounced_at is not None)
            for identifier in (
                "complainer@example.com",
                "manual@example.com",
                "transactional-leaver@example.com",
                "known@example.com",
            )
        }
        assert blocks_transactional == {
            "complainer@example.com": (SuppressionSource.COMPLAINT, False),
            "manual@example.com": (SuppressionSource.MANUAL, True),
            "transactional-leaver@example.com": (SuppressionSource.MANUAL, True),
            "known@example.com": (SuppressionSource.COMPLAINT, True),
        }
        assert self._preferences()["transactional-leaver@example.com"] == {"$all": "OPTED_OUT"}
        counts = run.progress["suppressions"]["counts"]
        assert (counts["bounced"], counts["opted_out"], counts["invalid"], counts["unknown_type"]) == (1203, 4, 1, 1)
        # PostHog has no per-domain blocks, so a block Mailtrap kept to one sending domain now covers every sender.
        domain_scoped = [
            entry
            for entry in self.state.account["suppressions"]
            if entry["domain_name"] and entry["email"] and entry["type"] != "greylisted"
        ]
        assert counts["widened"] == len(domain_scoped)
        assert any("now apply to every sender" in warning for warning in run.progress["suppressions"]["warnings"])
        assert "unknown-kind@example.com" not in rows
        last_ids = [request["query"].get("last_id") for request in self._requests("/api/suppressions")]
        assert last_ids[-2:] == [None, self.state.account["suppressions"][999]["id"]]
        assert run.status == "completed"

    def test_a_retried_suppressions_step_saves_addresses_before_its_checkpoint_too(self) -> None:
        run = runs.start_run(self.team.id, "mailtrap", ["suppressions"], FULL_TOKEN, self.user.id)
        # An earlier attempt saved up to here, and Mailtrap added addresses before it since.
        run.progress["suppressions"] = {**runs._new_step_progress(), "checkpoint": {"after_address": "zzz@example.com"}}
        run.save(update_fields=["progress"])

        runs.run_step(self.team.id, run.id, "suppressions", attempt=2)

        rows = MessageSuppression.objects.for_team(self.team.id).filter(deleted=False)
        assert set(rows.values_list("identifier", flat=True)) >= {"bounced@example.com", "complainer@example.com"}

    def test_a_row_written_while_the_import_saves_is_still_suppressed(self) -> None:
        real_now = timezone.now

        def bounce_arrives() -> Any:
            # The send path records a soft bounce after the import read the rows and before it inserts its own.
            if (
                not MessageSuppression.objects.for_team(self.team.id)
                .filter(identifier="complainer@example.com")
                .exists()
            ):
                MessageSuppression.objects.for_team(self.team.id).create(
                    team=self.team,
                    identifier="complainer@example.com",
                    source=SuppressionSource.BOUNCE,
                    suppressed=False,
                )
            return real_now()

        with patch.object(imported_data, "timezone", SimpleNamespace(now=bounce_arrives)):
            self._run(["suppressions"])

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="complainer@example.com")
        assert (row.suppressed, row.source) == (True, SuppressionSource.COMPLAINT)

    def test_the_suppressions_memory_cap_counts_what_each_address_keeps(self) -> None:
        run = runs.start_run(self.team.id, "mailtrap", ["suppressions"], FULL_TOKEN, self.user.id)

        # Each kept address takes several times its characters in memory, which the cap has to count.
        with patch.object(mailtrap, "MAX_SUPPRESSION_BYTES", 2000), self.assertRaises(ImportTooLarge):
            runs.run_step(self.team.id, run.id, "suppressions", attempt=1)

    @parameterized.expand(
        [
            ("same_spelling", "dan@example.com"),
            ("other_capitals", "Dan@Example.com"),
            ("surrounding_spaces", " dan@example.com "),
            ("tab", "\tdan@example.com"),
            ("carriage_return", "dan@example.com\r"),
            ("no_break_space", "\u00a0dan@example.com"),
            ("next_line", "\u0085dan@example.com"),
            ("line_separator", "dan@example.com\u2028"),
            ("file_separator", "\x1cdan@example.com"),
        ]
    )
    def test_someone_opted_back_in_in_posthog_is_reported_not_counted_as_already_opted_out(
        self, _name: str, identifier: str
    ) -> None:
        MessageRecipientPreference.objects.create(
            team=self.team, identifier=identifier, preferences={"$all": "OPTED_IN"}
        )

        with CaptureQueriesContext(connection) as queries:
            run = self._run(["opt_outs"])

        # PostHog keeps the newer opt-in, so marketing email still reaches them, which the person has to check.
        progress = run.progress["opt_outs"]
        # The preferences index is on lower(identifier), and wrapping it in anything else skips the index.
        lookup = [query["sql"] for query in queries.captured_queries if '"identifier") IN' in query["sql"]]
        assert lookup and all("TRIM(" not in sql for sql in lookup if "'$all'" in sql)
        assert progress["counts"].get("kept_opted_in") == 1 and progress["counts"].get("already_present", 0) == 0
        assert any("opted in" in warning for warning in progress["warnings"])

    def test_contacts_fill_a_cohort_per_list_with_fields_and_leave_out_who_unsubscribed(self) -> None:
        people = PeopleImportRecorder(self)
        # More than one page of 50, so the second page needs the token of the first.
        self.state.grow("contacts", 60)
        self.state.failures["/api/contacts/lists"] = [429]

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
        # The everyone list sends each contact's fields, so a list stores only the addresses it needs for its cohort.
        assert all(
            set(person.get("properties", {})) <= {"email"}
            for list_plan in run.progress["contacts"]["people_imports"][1:]
            for person in people.people(list_plan)
        )
        assert (counts := run.progress["contacts"]["counts"])["invalid_skipped"] == 1 and counts["unsendable"] == 1
        assert self._preferences()["dan@example.com"] == {"$all": "OPTED_OUT"}

    def test_a_second_mailtrap_account_fills_its_own_cohorts(self) -> None:
        PeopleImportRecorder(self)
        self._run(CONTACT_RUN)
        self.state.account["accounts"] = [{"id": 5150, "name": "Second Co", "access_levels": [1000]}]

        self._run(CONTACT_RUN)

        assert set(
            Cohort.objects.filter(team_id=self.team.id, name="Mailtrap contacts").values_list("description", flat=True)
        ) == {"Imported from Mailtrap contacts of account 3814.", "Imported from Mailtrap contacts of account 5150."}

    def _suppress_between_steps(
        self,
        team_id: int,
        emails: list[str],
        kind: str,
        stream: str = "bulk",
        during_contacts: AbstractContextManager[Any] | None = None,
    ) -> ProviderImportRun:
        run = runs.start_run(team_id, "mailtrap", CONTACT_RUN, FULL_TOKEN, self.user.id)
        for step in ("suppressions", "opt_outs"):
            runs.run_step(team_id, run.id, step, attempt=1)
        for n, email in enumerate(emails):
            next(row for row in self.state.account["contacts"] if row["email"] == email)["status"] = "unsubscribed"
            self.state.account["suppressions"].append(suppression(9100 + n, kind, email, stream))
        with (
            self.captureOnCommitCallbacks(execute=True),
            during_contacts if during_contacts is not None else nullcontext(),
        ):
            runs.run_step(team_id, run.id, "contacts", attempt=1)
        run.refresh_from_db()
        return run

    @parameterized.expand(
        [
            ("unsubscribed", "unsubscription", "bulk", True, False),
            ("unsubscribed_from_transactional", "unsubscription", "transactional", True, True),
            ("bounced", "hard bounce", "bulk", False, True),
        ]
    )
    def test_a_contact_suppressed_between_the_steps_is_imported_like_any_suppression(
        self, _name: str, kind: str, stream: str, opted_out: bool, blocks_transactional: bool
    ) -> None:
        people = PeopleImportRecorder(self)

        run = self._suppress_between_steps(self.team.id, ["ana@example.com"], kind, stream)

        everyone = run.progress["contacts"]["people_imports"][0]
        assert {person["distinct_id"]: person.get("member", True) for person in people.people(everyone)}[
            "ana@example.com"
        ] is False
        # Mailtrap's status says only that the address is suppressed, so the step reads why.
        assert (self._preferences().get("ana@example.com") == {"$all": "OPTED_OUT"}) is opted_out
        row = MessageSuppression.objects.for_team(self.team.id).filter(identifier="ana@example.com").first()
        assert (row is not None and row.hard_bounced_at is not None) is blocks_transactional

    def test_a_suppression_between_the_steps_lands_on_the_project_of_a_child_environment(self) -> None:
        PeopleImportRecorder(self)
        child = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)

        self._suppress_between_steps(child.id, ["ana@example.com"], "unsubscription", "transactional")

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="ana@example.com")
        assert (row.team_id, row.suppressed) == (self.team.id, True)

    def test_suppressions_between_the_steps_save_in_chunks(self) -> None:
        PeopleImportRecorder(self)

        queries = CaptureQueriesContext(connection)
        with patch.object(imported_data, "LOOKUP_CHUNK_SIZE", 1):
            self._suppress_between_steps(
                self.team.id, ["ana@example.com", "emile@example.com"], "unsubscription", during_contacts=queries
            )

        # Every suppressed contact's entry is saved, so a large account needs its lookups split to fit in one query.
        lookups = [
            values
            for query in queries.captured_queries
            if "messagesuppression" in query["sql"] or "messagerecipientpreference" in query["sql"]
            for values in re.findall(r'"identifier"\) IN \(([^)]*)\)|"identifier" IN \(([^)]*)\)', query["sql"])
        ]
        assert lookups and all(len("".join(found).split(", ")) <= 1 for found in lookups)
        assert {email: self._preferences().get(email) for email in ("ana@example.com", "emile@example.com")} == {
            "ana@example.com": {"$all": "OPTED_OUT"},
            "emile@example.com": {"$all": "OPTED_OUT"},
        }

    def test_an_unsubscribe_between_the_steps_warns_about_a_kept_opt_in(self) -> None:
        PeopleImportRecorder(self)
        MessageRecipientPreference.objects.create(
            team=self.team, identifier="ana@example.com", preferences={"$all": "OPTED_IN"}
        )

        run = self._suppress_between_steps(self.team.id, ["ana@example.com"], "unsubscription")

        assert any("opted in" in warning for warning in run.progress["contacts"]["warnings"])

    def _suppress_after_snapshot(self, emails: list[str], kind: str, steps: list[str]) -> ProviderImportRun:
        snapshot = mailtrap._unsubscribe_addresses

        def suppress_after_snapshot(client: Any) -> frozenset[str]:
            addresses = snapshot(client)
            # They leave after the step read the suppression list and before it reads the contacts.
            for n, email in enumerate(emails):
                next(row for row in self.state.account["contacts"] if row["email"] == email)["status"] = "unsubscribed"
                self.state.account["suppressions"].append(suppression(9200 + n, kind, email, "bulk"))
            return addresses

        with patch.object(mailtrap, "_unsubscribe_addresses", suppress_after_snapshot):
            return self._run(steps)

    def test_everyone_who_unsubscribes_while_the_opt_out_step_reads_is_opted_out(self) -> None:
        self.state.grow("contacts", 30)
        emails = ["ana@example.com", *(f"grown-{n}@example.com" for n in range(30))]

        self._suppress_after_snapshot(emails, "unsubscription", ["opt_outs"])

        assert all(self._preferences().get(email) == {"$all": "OPTED_OUT"} for email in emails)

    def test_a_block_found_while_the_opt_out_step_reads_counts_as_widened(self) -> None:
        run = self._suppress_after_snapshot(["ana@example.com"], "spam complaint", ["suppressions", "opt_outs"])

        # The block applied to one sending domain in Mailtrap, and PostHog applies it to every sender.
        assert run.progress["opt_outs"]["counts"]["widened"] == 1
        assert any("now apply to every sender" in warning for warning in run.progress["opt_outs"]["warnings"])

    def test_without_suppressions_selected_a_bounced_contact_is_left_alone(self) -> None:
        self.state.account["contacts"].append(
            {
                **self.state.account["contacts"][0],
                "id": "bounced-contact",
                "email": "bounced@example.com",
                "status": "unsubscribed",
            }
        )
        self.state.account["contacts"].append(
            {**self.state.account["contacts"][0], "id": "gone", "email": "gone@example.com", "status": "unsubscribed"}
        )

        run = self._run(["opt_outs"])

        # The person picked no suppressions, so a bounce adds no block, and an unsubscribe is the only opt-out.
        assert "bounced@example.com" not in self._preferences()
        assert not MessageSuppression.objects.for_team(self.team.id).filter(identifier="bounced@example.com").exists()
        assert run.progress["opt_outs"]["counts"]["suppressed"] == 1
        # Mailtrap lists this contact as unsubscribed, but its suppression list doesn't say why.
        assert any("couldn't check why" in warning for warning in run.progress["opt_outs"]["warnings"])

    def test_contacts_past_the_scan_limit_fail_the_step_even_when_none_is_valid(self) -> None:
        PeopleImportRecorder(self)
        self.state.account["contacts"].extend(
            {**self.state.account["contacts"][0], "id": f"invalid-{n}", "email": f"not-an-email-{n}"} for n in range(20)
        )
        run = runs.start_run(self.team.id, "mailtrap", CONTACT_RUN, FULL_TOKEN, self.user.id)
        for step in ("suppressions", "opt_outs"):
            runs.run_step(self.team.id, run.id, step, attempt=1)

        with patch.object(mailtrap, "MAX_SCANNED_CONTACTS", 10), self.assertRaises(ImportTooLarge):
            runs.run_step(self.team.id, run.id, "contacts", attempt=1)

    def test_templates_convert_to_liquid_keyed_by_uuid_and_skip_what_exists_or_is_empty(self) -> None:
        MessageTemplate.objects.create(team=self.team, name="Mine", key="9b0e7c1d-3a4f-4e5d-8c6b-7a8f9e0d1c2b")
        self.state.failures["/api/email_templates"] = [500]

        run = self._run(["templates"])

        welcome = MessageTemplate.objects.get(team_id=self.team.id, key="2f45b0aa-bbed-432f-95e4-e145e1965ba2")
        email = welcome.content["email"]
        assert welcome.name == "Welcome 👋"
        assert welcome.sensitive
        assert email["subject"] == 'Welcome, {{ variables.user_name | join: "," }}!'
        assert "{% for " in email["html"] and "{% if " in email["html"]
        assert "Mailtrap category: Onboarding." in welcome.description
        assert MessageTemplate.objects.get(key="9b0e7c1d-3a4f-4e5d-8c6b-7a8f9e0d1c2b").name == "Mine"
        assert run.progress["templates"]["counts"] == {"needs_review": 1, "already_present": 1, "no_content": 1}

    @parameterized.expand(
        [
            ("condition", "<p>{{#if access.first}}Code: SECRET{{else}}No invite yet{{/if}}</p>"),
            ("chained_condition", "<p>{{#if ok}}Code: SECRET{{else if a b}}Admin{{else}}No invite yet{{/if}}</p>"),
            ("malformed", "<p>{{#if ok}}Code: SECRET{{else}}No invite yet</p>"),
            ("too_large", "<p>{{#if ok}}Code: SECRET{{/if}}</p>" + "<p>{{a}}</p>" * 20_001),
            ("literal_in_the_tag", '<p>{{#customHelper "sk_live_SECRET123"}}Code: SECRET{{/customHelper}}</p>'),
        ]
    )
    def test_a_template_whose_conditions_cant_convert_isnt_imported(self, _name: str, html: str) -> None:
        self.state.account["templates"].append(
            {
                "id": 90,
                "uuid": "5d1c2b3a-0000-4000-8000-000000000090",
                "name": "Invite",
                "category": "Access",
                "subject": "Your invite",
                "body_html": html,
                "body_text": "",
            }
        )

        run = self._run(["templates"])

        # Sent as written, it would show every branch, so the private one would reach everyone.
        assert not MessageTemplate.objects.filter(team_id=self.team.id, name="Invite").exists()
        item = next(item for item in run.progress["templates"]["items"] if item["label"] == "Invite")
        assert item["status"] == "skipped" and "wasn't imported" in " ".join(item["notes"])
        # A tag's arguments can hold private values, and notes reach anyone who reads the run.
        assert "sk_live_SECRET123" not in json.dumps(run.progress)

    def test_templates_are_saved_batch_by_batch(self) -> None:
        convert = mailtrap.convert_template
        saved_before_each_conversion: list[int] = []

        def counting(template: dict[str, Any]) -> Any:
            saved_before_each_conversion.append(MessageTemplate.objects.filter(team_id=self.team.id).count())
            return convert(template)

        with patch.object(mailtrap, "convert_template", counting), patch.object(mailtrap, "TEMPLATE_BATCH_SIZE", 1):
            run = self._run(["templates"])

        # The second template converts only after the first is saved, so converted copies never pile up in memory.
        assert saved_before_each_conversion == [0, 1, 2]
        assert run.progress["templates"]["counts"] == {"needs_review": 2, "no_content": 1}
        assert run.status == "completed"

    def test_a_key_a_code_email_starts_sending_under_during_the_import_is_left_to_it(self) -> None:
        convert = mailtrap.convert_template
        key = "2f45b0aa-bbed-432f-95e4-e145e1965ba2"

        def send_starts(template: dict[str, Any]) -> Any:
            TransactionalEmailKey.objects.for_team(self.team.id).get_or_create(
                team=self.team, key=key, defaults={"hog_flow_id": uuid4()}
            )
            return convert(template)

        with patch.object(mailtrap, "convert_template", send_starts):
            run = self._run(["templates"])

        assert not MessageTemplate.objects.filter(team_id=self.team.id, key=key).exists()
        assert run.progress["templates"]["counts"]["already_present"] == 1

    def test_domains_list_demo_domains_and_the_records_that_clash_with_posthog(self) -> None:
        sender = Integration.objects.create(
            team=self.team, kind="email", integration_id="hi@mail.example.com", config={"domain": "mail.example.com"}
        )
        self.state.account["domains"][0]["dns_records"].append(
            {
                "key": "dmarc",
                "domain": "mail.example.com",
                "name": "_dmarc",
                "type": "TXT",
                "value": "v=DMARC1; p=reject",
            }
        )
        self.state.account["domains"][0]["dns_records"].append(
            {
                "key": "inbound_mx",
                "domain": "mail.example.com",
                "name": "in",
                "type": "MX",
                "value": "10 in.example.net",
            }
        )

        self.state.account["domains"][1]["open_tracking_enabled"] = False

        run = self._run(["domains"])

        # Anyone who can read the run reads its results, so they name no sender the sender list might hide.
        assert f"/workflows/channels/email/{sender.id}" not in json.dumps(run.progress["domains"])
        items = {item["label"]: item for item in run.progress["domains"]["items"]}
        notes = " ".join(items["mail.example.com"]["notes"])
        assert "already uses the feedback subdomain" in notes
        # DMARC and SPF cover the whole domain, so removing them after the move would leave it unprotected.
        removable = next(note for note in items["mail.example.com"]["notes"] if "then remove them" in note)
        assert "_dmarc" not in removable and "TXT mail.example.com" not in removable and "MX in" not in removable
        assert "inbound mail" in notes
        assert "Turn off open tracking" in " ".join(items["news.example.org"]["notes"])
        assert "Keep your DMARC record" in notes and "remove only Mailtrap's include" in notes
        assert "adds an unsubscribe link" in notes
        assert "hasn't verified" in " ".join(items["news.example.org"]["notes"])
        assert run.progress["domains"]["counts"] == {"needs_setup": 2, "demo": 1}

    @parameterized.expand(
        [
            ("wrong_token", "not-a-real-token", ["templates"], ImportCredentialsInvalid, "rejected this API token"),
            (
                "token_without_contact_access",
                DOMAIN_ONLY_TOKEN,
                CONTACT_RUN,
                ImportCredentialsInvalid,
                "can't read suppressions",
            ),
            ("mailtrap_down", FULL_TOKEN, ["templates"], ImportProviderUnavailable, "HTTP 503"),
            ("mailtrap_rate_limited", FULL_TOKEN, ["templates"], ImportProviderUnavailable, "slow down"),
            ("several_accounts", FULL_TOKEN, ["templates"], ImportCredentialsInvalid, "reads more than one account"),
        ]
    )
    def test_a_token_that_cant_read_the_steps_is_refused_before_the_run_starts(
        self, name: str, token: str, steps: list[str], error: type[Exception], message: str
    ) -> None:
        if name == "mailtrap_down":
            self.state.failures["/api/accounts"] = [503]
        if name == "mailtrap_rate_limited":
            self.state.failures["/api/accounts"] = [429] * 20
        if name == "several_accounts":
            self.state.account["accounts"].append({"id": 5150, "name": "Second Co", "access_levels": [1000]})
        with self.assertRaisesMessage(error, message):
            runs.start_run(self.team.id, "mailtrap", steps, token, self.user.id)
        assert not ProviderImportRun.objects.for_team(self.team.id).exists()
        # The check runs inside a web request, so it never waits out a limit or retries.
        assert len(self._requests("/api/accounts")) == 1

    def test_a_template_step_the_token_cant_read_names_templates(self) -> None:
        run = runs.start_run(self.team.id, "mailtrap", ["templates"], DOMAIN_ONLY_TOKEN, self.user.id)
        self.state.failures["/api/email_templates"] = [403]

        with self.assertRaises(ImportCredentialsInvalid):
            runs.run_step(self.team.id, run.id, "templates", attempt=1)

        run.refresh_from_db()
        assert "can't read templates" in run.progress["templates"]["last_error"]

    def test_token_checks_in_one_project_are_throttled_before_reaching_mailtrap(self) -> None:
        provider = mailtrap.MailtrapImportProvider()
        with patch.object(mailtrap, "TOKEN_CHECK_BUDGET", Budget(burst=1, per_hour=1)):
            provider.check_credentials(self.team.id, FULL_TOKEN, {}, ["templates"])
            with self.assertRaises(ImportProviderUnavailable):
                provider.check_credentials(self.team.id, FULL_TOKEN, {}, ["templates"])

        assert len(self._requests("/api/accounts")) == 1

    def test_a_template_library_too_large_for_one_response_fails_without_retrying(self) -> None:
        run = runs.start_run(self.team.id, "mailtrap", ["templates"], FULL_TOKEN, self.user.id)

        with patch(f"{CLIENT}.MAX_RESPONSE_BYTES", 100), self.assertRaises(ImportTooLarge):
            runs.run_step(self.team.id, run.id, "templates", attempt=1)

    def test_a_rate_limit_that_never_clears_fails_the_step_and_keeps_the_token_out(self) -> None:
        run = runs.start_run(self.team.id, "mailtrap", ["domains"], FULL_TOKEN, self.user.id)
        self.state.failures["/api/domains"] = [429] * 20

        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, "domains", attempt=1)

        run.refresh_from_db()
        assert run.progress["domains"]["last_error"] == "Mailtrap kept asking PostHog to slow down. Import again later."
        assert FULL_TOKEN not in json.dumps(run.progress)

    @parameterized.expand(
        [
            ("opt_outs", "/api/contacts", "contacts", "stuck_cursor", 3),
            ("opt_outs", "/api/contacts", "contacts", "alternating_cursor", 4),
            ("suppressions", "/api/suppressions", "suppressions", "stuck_cursor", 3),
        ]
    )
    def test_a_cursor_that_never_moves_fails_the_step(
        self, step: str, path: str, what: str, cursor: str, max_requests: int
    ) -> None:
        setattr(self.state, cursor, True)
        if step == "suppressions":
            self.state.grow("suppressions", 1000)
        run = runs.start_run(self.team.id, "mailtrap", [step], FULL_TOKEN, self.user.id)

        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, step, attempt=1)

        run.refresh_from_db()
        assert run.progress[step]["status"] != "completed"
        assert f"couldn't read the rest of the {what}" in run.progress[step]["last_error"]
        assert len(self._requests(path)) <= max_requests

    def test_list_memberships_count_toward_the_contacts_limit(self) -> None:
        PeopleImportRecorder(self)
        self.state.grow("contacts", 60)
        run = runs.start_run(self.team.id, "mailtrap", CONTACT_RUN, FULL_TOKEN, self.user.id)
        for step in ("suppressions", "opt_outs"):
            runs.run_step(self.team.id, run.id, step, attempt=1)

        # 65 contacts fit, but with their 66 list memberships they don't.
        with (
            patch("products.messaging.backend.provider_imports.contacts.MAX_CONTACT_MEMBERSHIPS", 100),
            self.assertRaises(ImportTooLarge),
        ):
            runs.run_step(self.team.id, run.id, "contacts", attempt=1)

    def _requests(self, path: str) -> list[dict[str, Any]]:
        return [request for request in self.state.requests if request["path"] == path]
