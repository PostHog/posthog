from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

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
)
from products.messaging.backend.provider_imports.brevo_templates import convert_email, convert_text
from products.messaging.backend.tests.brevo_fake_server import (
    API_KEY,
    MAX_LIMITS,
    FakeBrevo,
    invented_account,
    start_server,
)
from products.messaging.backend.tests.people_import_recorder import PeopleImportRecorder

QUICK_STEPS = ["consent_groups", "blocked_contacts", "opt_outs", "templates", "campaigns", "domains"]


class TestBrevoTemplateLanguage(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "contact_attribute_with_fallback",
                '<p>Hi {{ contact.FIRSTNAME | default:"there" }}</p>',
                '<p>Hi {{ person.properties.first_name | default: "there" }}</p>',
            ),
            ("custom_attribute", "{{contact.COMPANY|upper}}", "{{ person.properties.COMPANY | upcase }}"),
            ("param", '<a href="{{ params.URL }}">x</a>', '<a href="{{ variables.URL }}">x</a>'),
            ("nested_param", "{{ params.order.id }}", "{{ variables.order.id }}"),
            ("unsubscribe", '<a href="{{ unsubscribe }}">u</a>', '<a href="{{ unsubscribe_url }}">u</a>'),
            (
                "condition",
                '{% if contact.PLAN == "Pro" %}A{% elif contact.PLAN %}B{% else %}C{% endif %}',
                '{% if person.properties.PLAN == "Pro" %}A{% elsif person.properties.PLAN and '
                'person.properties.PLAN != "" and person.properties.PLAN != 0 and person.properties.PLAN != "false" '
                'and person.properties.PLAN != "0" %}B{% else %}C{% endif %}',
            ),
            # A person property can hold false as text, from the contacts step, or typed, from an SDK.
            (
                "boolean_attribute",
                "{% if not contact.OPT_IN %}no{% endif %}",
                "{% if person.properties.OPT_IN == nil or person.properties.OPT_IN == false or "
                'person.properties.OPT_IN == "" or person.properties.OPT_IN == 0 or person.properties.OPT_IN == "false" '
                'or person.properties.OPT_IN == "0" %}no{% endif %}',
            ),
            (
                "negated_condition",
                "{% if not params.COUPON %}none{% endif %}",
                '{% if variables.COUPON == nil or variables.COUPON == false or variables.COUPON == "" or '
                "variables.COUPON == 0 %}none{% endif %}",
            ),
            # Each stays as written, with its openings printed as text so Liquid still parses the rest.
            ("loop", "{% for x in params.items %}{{ x.name }}{% endfor %}", None),
            ("mirror_link", "{{ mirror }}", None),
            ("unknown_filter", "{{ contact.FIRSTNAME | title }}", None),
            ("number_comparison", "{% if contact.AGE == 3 %}x{% endif %}", None),
            ("unclosed_condition", "{% if contact.X %}open", None),
            ("stray_opening", "price {{ 5", None),
        ]
    )
    def test_converts_what_liquid_prints_the_same_way_and_keeps_the_rest_visible(
        self, _name: str, source: str, expected: str | None
    ) -> None:
        converted = convert_text(source)

        if expected is not None:
            assert converted.text == expected
            assert converted.unsupported == ()
        else:
            assert converted.unsupported
            assert "{{" not in converted.text.replace('{{ "{{" }}', "").replace('{{ "{%" }}', "")
            assert "{%" not in converted.text.replace('{{ "{%" }}', "")

    def test_notes_name_each_tag_left_and_each_value_to_provide(self) -> None:
        converted = convert_email(
            "Hi {{ contact.PRENOM }}",
            "{{ params.ORDER_ID }} {{ mirror }} {{ update_profile }} {% if contact.X %}x{% endif %}",
        )

        assert converted.notes == (
            "PostHog can't convert {{ mirror }}, so it stays as written. Replace it with Liquid or remove it.",
            "PostHog converted the if conditions to Liquid. Send yourself a test to check each one.",
            "{{ update_profile }} now opens the PostHog preferences page.",
        )
        assert converted.send_notes == (
            "Set these person properties on your people or change the template: first_name (PRENOM in Brevo), X.",
            "Brevo fills ORDER_ID from the params your app sends. Send the same values as variables when you send "
            "this through PostHog.",
        )


class TestBrevoImport(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeBrevo()
        server = start_server(self.fake)
        self.addCleanup(server.shutdown)
        settings = override_settings(MESSAGING_BREVO_API_URL=f"http://127.0.0.1:{server.server_address[1]}/v3")
        settings.enable()
        self.addCleanup(settings.disable)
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
            except (ImportProviderUnavailable, ImportCredentialsInvalid):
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
            row.identifier: row.source
            for row in MessageSuppression.objects.for_team(self.team.id).filter(deleted=False, suppressed=True)
        }
        assert suppressions == {
            "bounced@example.com": SuppressionSource.BOUNCE,
            "spam@example.com": SuppressionSource.COMPLAINT,
            "manual@example.com": SuppressionSource.MANUAL,
        }
        categories = dict(
            MessageCategory.objects.filter(team_id=self.team.id, deleted=False).values_list("key", "name")
        )
        assert categories == {"brevo_consent_11": "Product updates", "brevo_consent_12": "Events"}
        product_updates = str(MessageCategory.objects.get(team_id=self.team.id, key="brevo_consent_11").id)
        assert self._opt_outs() == {
            "Left@Example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"},
            "blocked@example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"},
            "Zoe.Unicode@example.com": {product_updates: "OPTED_OUT"},
        }
        templates = {
            template.key: template for template in MessageTemplate.objects.filter(team_id=self.team.id, deleted=False)
        }
        assert set(templates) == {"brevo-7", "brevo-8", "brevo-campaign-31"}
        shipped = templates["brevo-7"].content["email"]
        assert shipped["subject"] == "Your order {{ variables.ORDER_ID }} is on its way"
        assert '{% if person.properties.PLAN == "Pro" %}' in shipped["html"]
        assert shipped["replyTo"] == "support@mail.example.com"
        assert templates["brevo-campaign-31"].content["email"]["preheader"] == (
            "New beans for {{ person.properties.first_name }}"
        )
        assert "news@unknown.example.net isn't a PostHog sender yet" in templates["brevo-8"].description
        assert run.progress["blocked_contacts"]["counts"] == {
            "bounced": 1,
            "complained": 1,
            "manual": 1,
            "unsubscribed": 1,
            "already_present": 0,
            "invalid": 1,
        }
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

    def test_choosing_every_campaign_imports_the_sent_one_with_subject_a(self) -> None:
        self._run(["campaigns"], settings={"campaigns": "all"})

        sent = MessageTemplate.objects.get(team_id=self.team.id, key="brevo-campaign-32")
        assert sent.content["email"]["subject"] == "Winter sale: A"
        assert "PostHog imported subject A" in sent.description

    def test_importing_again_leaves_what_posthog_already_has(self) -> None:
        self._run(QUICK_STEPS)
        MessageTemplate.objects.filter(team_id=self.team.id, key="brevo-7").update(name="Edited in PostHog")

        run = self._run(QUICK_STEPS)

        assert MessageTemplate.objects.get(team_id=self.team.id, key="brevo-7").name == "Edited in PostHog"
        assert run.progress["templates"]["counts"] == {"already_present": 2, "no_content": 1}
        assert run.progress["consent_groups"]["counts"]["already_present"] == 2

    def test_contacts_fill_one_cohort_per_list_without_who_left(self) -> None:
        people = PeopleImportRecorder(self)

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
        assert by_email["sms-only@example.com"]["properties"] == {
            "email": "sms-only@example.com",
            "SMS": "+15555550100",
        }
        # A blocklisted contact becomes a person but stays out of every cohort, and a contact who left a list stays
        # out of that list's cohort.
        assert by_email["blocked@example.com"]["member"] is False
        items = {item["label"] for item in run.progress["contacts"]["items"]}
        assert items == {"Brevo contacts", "Newsletter (from Brevo)", "Beta testers ☕ (from Brevo)"}
        assert {person["distinct_id"]: person.get("member", True) for person in newsletter} == {
            "ada@example.com": True,
            "Zoe.Unicode@example.com": True,
            "blocked@example.com": False,
        }
        assert [person["distinct_id"] for person in beta] == ["ada@example.com"]
        assert run.progress["contacts"]["counts"]["repeats_merged"] == 1
        assert run.progress["contacts"]["counts"]["invalid_skipped"] == 1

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
            ("wrong_key", "xkeysib-" + "f" * 64 + "-WrongKeyInvented", ImportCredentialsInvalid, "Brevo rejected"),
            ("smtp_key", "xsmtpsib-" + "a" * 64 + "-SmtpKeyInvented", ImportCredentialsInvalid, "SMTP key"),
            ("blank_key", "   ", ImportCredentialsMissing, "Enter your Brevo API key"),
        ]
    )
    def test_a_key_that_cannot_read_is_refused_before_a_run_starts(
        self, _name: str, key: str, error: type[Exception], message: str
    ) -> None:
        with self.assertRaisesMessage(error, message):
            runs.start_run(self.team.id, "brevo", ["templates"], key, self.user.id)

        assert not ProviderImportRun.objects.for_team(self.team.id).exists()

    def test_a_rate_limit_waits_for_the_reset_brevo_names(self) -> None:
        self.fake.fail(r"/smtp/templates", 429, times=2, headers={"x-sib-ratelimit-reset": "42"})

        run = self._run(["templates"])

        assert run.status == "completed"
        assert [call.args[0] for call in self.sleep.call_args_list] == [42.0, 42.0]

    def test_a_hard_bounce_on_a_later_page_wins_over_an_earlier_block_by_the_team(self) -> None:
        data = invented_account()
        filler = [
            {"email": f"bounce{n}@example.com", "reason": {"code": "hardBounce"}, "blockedAt": "2026-03-02"}
            for n in range(150)
        ]
        data["blocked"] = [
            {"email": "both@example.com", "reason": {"code": "adminBlocked"}, "blockedAt": "2026-03-01"},
            *filler,
            {"email": "both@example.com", "reason": {"code": "hardBounce"}, "blockedAt": "2026-03-03"},
        ]
        self.fake.data = data

        self._run(["blocked_contacts"])

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="both@example.com")
        assert (row.source, row.hard_bounced_at is not None) == (SuppressionSource.BOUNCE, True)
        assert MessageSuppression.objects.for_team(self.team.id).filter(source=SuppressionSource.BOUNCE).count() == 151

    @parameterized.expand(
        [
            ("same_list", 250, [100, 100, 100, 50], 250),
            # Brevo unblocked everyone after the first batch before the retry, so the retry has no address left.
            ("list_shrank", 100, [100, 100, 0], 100),
        ]
    )
    def test_a_blocked_list_saved_in_batches_resumes_after_the_last_saved_address(
        self, _name: str, kept_for_retry: int, batches: list[int], saved: int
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
        self.fake.data["blocked"] = [*data["blocked"][:kept_for_retry], data["blocked"][-1]]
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
