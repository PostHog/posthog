from typing import Any

from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_person, flush_persons_and_events
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.api.capture import CaptureInternalResult
from posthog.api.integration_push_tokens import _TokenCipher, device_subscription_key
from posthog.egress.observability.observability import egress_api_requests
from posthog.models.integration import Integration

from products.cohorts.backend.models.cohort import Cohort
from products.messaging.backend.models.message_category import MessageCategory
from products.messaging.backend.models.message_preferences import (
    ALL_MESSAGE_PREFERENCE_CATEGORY_ID,
    MessageRecipientPreference,
)
from products.messaging.backend.models.message_suppression import MessageSuppression
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ProviderImportRun
from products.messaging.backend.provider_imports import runs
from products.messaging.backend.provider_imports.base import (
    ImportCredentialsInvalid,
    ImportStepBlocked,
    ImportStepError,
)
from products.messaging.backend.provider_imports.braze_templates import LiquidConverter
from products.messaging.backend.provider_imports.runs import InvalidImportSettings
from products.messaging.backend.tests.braze_fake_server import APNS_TOKEN, FCM_TOKEN, KEY, LIMITED_KEY, FakeBraze
from products.messaging.backend.tests.people_import_recorder import PeopleImportRecorder

CONTACT_RUN = ["suppressions", "opt_outs", "contacts", "new_people"]
CLIENT = "products.messaging.backend.services.braze_client"
SETTINGS = {"instance": "EU-01"}


class _BrazeTestCase(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.fake = self.enterContext(FakeBraze())
        self.enterContext(override_settings(MESSAGING_BRAZE_API_URL=self.fake.url))
        self.enterContext(patch(f"{CLIENT}.time.sleep"))
        self.enterContext(patch(f"{CLIENT}.DEFAULT_INTERVAL_SECONDS", 0))
        self.enterContext(patch(f"{CLIENT}.EXPORT_IDS_INTERVAL_SECONDS", 0))
        self.enterContext(patch("products.messaging.backend.provider_imports.runs.start_provider_import_workflow"))

    def _start(self, steps: list[str], key: str = KEY, settings: dict[str, str] | None = None) -> ProviderImportRun:
        return runs.start_run(
            self.team.id, "braze", steps, key, self.user.id, SETTINGS if settings is None else settings
        )

    def _run(self, steps: list[str], key: str = KEY, finish: bool = True) -> ProviderImportRun:
        run = self._start(steps, key)
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                try:
                    runs.run_step(self.team.id, run.id, step, attempt=1)
                except ImportStepError:
                    pass
        # The run's workflow sends the contacts before it finishes the run, which a test doesn't do.
        if finish:
            runs.finish_run(self.team.id, run.id)
        run.refresh_from_db()
        return run


class TestBrazeKeyCheck(_BrazeTestCase):
    def test_a_key_without_permissions_is_refused_before_the_run_naming_each_one(self) -> None:
        with self.assertRaises(ImportCredentialsInvalid) as refused:
            self._start(["suppressions", "opt_outs", "contacts", "templates"], LIMITED_KEY)

        message = str(refused.exception)
        for permission in ("users.export.segment", "subscription.groups.get", "templates.email.info"):
            assert permission in message
        assert "email.hard_bounces" not in message
        assert "leave out Contacts and Email templates" in message
        assert not ProviderImportRun.objects.for_team(self.team.id).exists()
        assert not [path for path in self.fake.paths() if path.startswith("/_exports/")]

    @parameterized.expand(
        [
            ("unknown_key", "not-a-braze-key", SETTINGS, ImportCredentialsInvalid, "doesn't know this REST API key"),
            ("no_instance", KEY, {}, InvalidImportSettings, "instance"),
            ("made_up_instance", KEY, {"instance": "rest.evil.example.com"}, InvalidImportSettings, "instance"),
        ]
    )
    def test_a_key_or_instance_braze_wont_take_is_refused(
        self, _name: str, key: str, settings: dict[str, str], error: type[Exception], text: str
    ) -> None:
        with self.assertRaises(error) as refused:
            self._start(["suppressions"], key, settings)

        assert text in str(refused.exception)
        assert not ProviderImportRun.objects.for_team(self.team.id).exists()

    def test_requests_carry_the_key_only_to_the_instance_and_label_no_host(self) -> None:
        self._run(["suppressions"])

        assert {request["auth"] for request in self.fake.requests} == {f"Bearer {KEY}"}
        endpoints = {
            sample.labels["endpoint"]
            for metric in egress_api_requests.collect()
            for sample in metric.samples
            if sample.labels.get("domain") == "braze"
        }
        assert "/email/hard_bounces" in endpoints
        assert not any("127.0.0.1" in endpoint for endpoint in endpoints)


class TestBrazeSuppressionsAndUnsubscribes(_BrazeTestCase):
    def test_bounces_and_unsubscribes_land_across_pages_and_a_rate_limit(self) -> None:
        self.fake.rate_limit_every = 4
        with patch("products.messaging.backend.provider_imports.braze.EMAIL_PAGE_SIZE", 1):
            run = self._run(["suppressions", "opt_outs"])

        assert run.status == "completed", run.progress
        suppressed = set(
            MessageSuppression.objects.for_team(self.team.id)
            .filter(suppressed=True)
            .values_list("identifier", "source")
        )
        assert suppressed == {("bounced@example.com", "BOUNCE"), ("bounced.two@example.com", "BOUNCE")}
        assert run.progress["suppressions"]["counts"] == {"bounced": 2, "already_present": 0, "invalid": 1}
        preferences = {
            row.identifier: row.preferences for row in MessageRecipientPreference.objects.filter(team_id=self.team.id)
        }
        assert preferences == {
            "gone@example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"},
            "Left@Example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"},
            "today@example.com": {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"},
        }
        pages = [r["query"].get("offset", ["0"])[0] for r in self.fake.requests if r["path"] == "/email/unsubscribes"]
        assert {"0", "1", "2"} <= set(pages)


class TestBrazeContacts(ClickhouseTestMixin, _BrazeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.people = PeopleImportRecorder(self)
        self.captured: list[dict[str, Any]] = []
        self.enterContext(
            patch("posthog.api.integration_push_tokens.capture_batch_internal", side_effect=self._capture)
        )

    def _capture(self, *, events: list[dict[str, Any]], **_: Any) -> CaptureInternalResult:
        self.captured.extend(events)
        return CaptureInternalResult(status_code=200, ok=[event["event_uuid"] for event in events])

    def _lists(self, run: ProviderImportRun) -> dict[str, dict[str, bool]]:
        return {
            Cohort.objects.get(id=plan["cohort_id"]).name or "": {
                stored["distinct_id"]: stored.get("member", True) for stored in self.people.people(plan)
            }
            for plan in run.progress["contacts"]["people_imports"]
        }

    def test_segments_become_cohorts_and_left_groups_become_opt_outs(self) -> None:
        self.fake.export_polls = 2

        # Braze pages subscription statuses by user, and Ada has two profiles, so Grace's status is on a later page.
        with patch("products.messaging.backend.provider_imports.braze.SUBSCRIPTION_PAGE_SIZE", 1):
            run = self._run(CONTACT_RUN, finish=False)

        progress = run.progress["contacts"]
        assert progress["status"] == "completed", progress.get("last_error")
        lists = self._lists(run)
        assert lists["Braze users (EU-01)"]["ada@example.com"] is True
        assert lists["Braze users (EU-01)"]["left@example.com"] is False
        assert set(lists["VIP 🎉 customers (from Braze)"]) == {"ada@example.com", "grace@example.com"}
        everyone = run.progress["contacts"]["people_imports"][0]
        properties = next(p for p in self.people.people(everyone) if p["distinct_id"] == "ada@example.com")[
            "properties"
        ]
        assert properties["braze_external_id"] == "user-1"
        assert properties["last_name"] == "Łukasiewicz"
        assert properties["favourite emoji"] == "🦔"
        assert "tags" not in properties and "nested" not in properties
        categories = dict(MessageCategory.objects.filter(team_id=self.team.id).values_list("key", "id"))
        assert set(categories) == {"braze_grp-news", "braze_grp-digest"}
        preferences = {
            row.identifier: row.preferences for row in MessageRecipientPreference.objects.filter(team_id=self.team.id)
        }
        assert preferences["ada@example.com"] == {str(categories["braze_grp-digest"]): "OPTED_OUT"}
        assert preferences["grace@example.com"] == {str(categories["braze_grp-news"]): "OPTED_OUT"}
        assert preferences["left@example.com"][ALL_MESSAGE_PREFERENCE_CATEGORY_ID] == "OPTED_OUT"
        assert progress["counts"]["no_email"] == 1
        assert progress["counts"]["group_opt_outs"] == 2
        # Ada and Grace are in two segments, which isn't two contacts sharing an address.
        assert progress["counts"]["repeats_merged"] == 0

    @parameterized.expand(
        [
            ("own_storage", {"cloud_storage": True}, "own cloud storage"),
            ("link_to_another_host", {"export_url": "http://169.254.169.254/latest/"}, "won't follow"),
        ]
    )
    def test_an_export_braze_cant_hand_over_fails_contacts_without_a_retry(
        self, _name: str, fake_settings: dict[str, Any], reason: str
    ) -> None:
        for name, value in fake_settings.items():
            setattr(self.fake, name, value)
        run = self._start(CONTACT_RUN)

        with self.captureOnCommitCallbacks(execute=True):
            for step in ("suppressions", "opt_outs"):
                runs.run_step(self.team.id, run.id, step, attempt=1)
            # Another try would start the same exports and get the same answer.
            with self.assertRaises(ImportStepBlocked):
                runs.run_step(self.team.id, run.id, "contacts", attempt=1)

        run.refresh_from_db()
        assert reason in run.progress["contacts"]["last_error"]
        assert not self.people.stored

    def test_devices_of_imported_people_reach_the_channel_of_their_app(self) -> None:
        Integration.objects.create(team=self.team, kind="apns", config={"bundle_id": "com.example.app"})
        Integration.objects.create(team=self.team, kind="firebase", config={"project_id": "example-project"})
        _create_person(team=self.team, distinct_ids=["app-ada"], properties={"email": "ada@example.com"})
        _create_person(team=self.team, distinct_ids=["app-pushoff"], properties={"email": "pushoff@example.com"})
        flush_persons_and_events()
        run = self._start([*CONTACT_RUN, "push_devices"])
        with self.captureOnCommitCallbacks(execute=True):
            for step in run.steps:
                if step == "push_devices":
                    # Ingestion creates the new people before the run's workflow starts the next step.
                    for distinct_id in (
                        "grace@example.com",
                        "left@example.com",
                        "noid@example.com",
                        "pushoff-new@example.com",
                    ):
                        _create_person(team=self.team, distinct_ids=[distinct_id])
                    flush_persons_and_events()
                runs.run_step(self.team.id, run.id, step, attempt=1)
        run.refresh_from_db()

        progress = run.progress["push_devices"]
        assert progress["status"] == "completed", progress.get("last_error")
        stored: dict[str, set[tuple[str, str]]] = {}
        for event in self.captured:
            for key, value in event["properties"]["$set"].items():
                stored.setdefault(event["distinct_id"], set()).add((key, _TokenCipher().decrypt(value)))
        assert stored == {
            "app-ada": {
                (device_subscription_key("com.example.app", APNS_TOKEN), APNS_TOKEN),
                (device_subscription_key("example-project", FCM_TOKEN), FCM_TOKEN),
            },
            "noid@example.com": {(device_subscription_key("example-project", FCM_TOKEN + "-5"), FCM_TOKEN + "-5")},
            # Unsubscribed from email and push, so opted out of all marketing, and their device still takes
            # transactional push.
            "left@example.com": {(device_subscription_key("example-project", FCM_TOKEN + "-3"), FCM_TOKEN + "-3")},
            "app-pushoff": {(device_subscription_key("example-project", FCM_TOKEN + "-7"), FCM_TOKEN + "-7")},
        }
        counts = progress["counts"]
        assert (counts["other_app"], counts["disabled"], counts["push_off_email_id"]) == (1, 1, 1)
        assert counts["marketing_opt_outs"] == 1
        assert "unsubscribed" not in counts
        assert "com.other.app" in " ".join(progress["warnings"])
        preferences = {
            row.identifier: row.preferences for row in MessageRecipientPreference.objects.filter(team_id=self.team.id)
        }
        assert preferences["app-pushoff"] == {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"}
        assert preferences["left@example.com"] == {ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT"}
        assert "pushoff-new@example.com" not in preferences


class TestBrazeTemplates(_BrazeTestCase):
    def test_templates_convert_and_inline_their_content_blocks(self) -> None:
        run = self._run(["templates"])

        templates = {t.key: t for t in MessageTemplate.objects.filter(team_id=self.team.id)}
        assert set(templates) == {"braze-tpl-welcome-0001", "braze-tpl-receipt-0002"}
        welcome = templates["braze-tpl-welcome-0001"].content["email"]
        assert welcome["subject"] == "Welcome, {{person.properties.first_name | default: 'there'}}!"
        assert "your plan is {{custom_attribute.plan}}" not in welcome["html"]
        assert "your plan is {{person.properties.plan}}" in welcome["html"]
        assert "<footer>Sent to {{person.properties.email}} © Example Inc</footer>" in welcome["html"]
        assert '<a href="{{unsubscribe_url}}">' in welcome["html"]
        assert welcome["preheader"] == "Glad you're here"
        receipt = templates["braze-tpl-receipt-0002"]
        assert "{% connected_content" not in receipt.content["email"]["html"].replace('{{ "{%" }}', "")
        assert "{{variables.order_id}}" in receipt.content["email"]["subject"]
        notes = " ".join(next(i["notes"] for i in run.progress["templates"]["items"] if i["label"] == "Receipt"))
        assert "connected_content" in notes and "missing_block" in notes and "campaign" in notes
        assert run.progress["templates"]["counts"] == {"created": 1, "needs_review": 1, "not_imported": 1}

    def test_importing_again_leaves_an_edited_template_alone_and_reads_no_content(self) -> None:
        self._run(["templates"])
        template = MessageTemplate.objects.get(team_id=self.team.id, key="braze-tpl-welcome-0001")
        template.content = {"templating": "liquid", "email": {"subject": "Edited", "html": "<p>mine</p>"}}
        template.save()
        self.fake.requests.clear()

        run = self._run(["templates"])

        template.refresh_from_db()
        assert template.content["email"]["subject"] == "Edited"
        info = [r["query"]["email_template_id"][0] for r in self.fake.requests if r["path"] == "/templates/email/info"]
        assert "tpl-dnd-0003" in info
        assert {"tpl-welcome-0001", "tpl-receipt-0002"}.isdisjoint(info)
        assert run.progress["templates"]["counts"]["already_present"] == 2

    def test_braze_refusing_a_content_block_mid_run_stops_the_step_with_the_reason(self) -> None:
        run = self._start(["templates"])
        self.fake.failures = [(r"GET /content_blocks/info", 403, {})]

        with self.assertRaises(ImportCredentialsInvalid):
            runs.run_step(self.team.id, run.id, "templates", attempt=1)

        run.refresh_from_db()
        assert "stopped accepting this REST API key" in run.progress["templates"]["last_error"]
        assert not MessageTemplate.objects.filter(team_id=self.team.id).exists()


class TestBrazeLiquid(SimpleTestCase):
    @parameterized.expand(
        [
            ("default_attribute", "{{${first_name}}}", "{{person.properties.first_name}}"),
            ("filter_kept", "{{ ${last_name} | upcase }}", "{{ person.properties.last_name | upcase }}"),
            ("custom_with_space", "{{custom_attribute.${plan type}}}", '{{person.properties["plan type"]}}'),
            (
                "in_condition",
                "{% if ${country} == 'DE' %}Hallo{% endif %}",
                "{% if person.properties.country == 'DE' %}Hallo{% endif %}",
            ),
            ("trigger_property", "{{api_trigger_properties.${code}}}", "{{variables.code}}"),
            ("event_property", "{{event_properties.${amount}}}", "{{event.properties.amount}}"),
            (
                "unknown_attribute_shows_as_text",
                "{{${most_recently_used_device}}}",
                '{{ "{{" }}${most_recently_used_device}}}',
            ),
            ("braze_tag_shows_as_text", "{% abort_message('no') %}", "{{ \"{%\" }} abort_message('no') %}"),
            (
                "output_nested_in_a_tag",
                "{% if {{custom_attribute.${games}}} == 1 %}One{% else %}More{% endif %}",
                "{% if person.properties.games == 1 %}One{% else %}More{% endif %}",
            ),
            (
                "condition_shown_as_text_takes_its_block_along",
                "{% if ${phone_number} %}Call{% else %}Write{% endif %}",
                '{{ "{%" }} if ${phone_number} %}Call{{ "{%" }} else %}Write{{ "{%" }} endif %}',
            ),
            (
                "unlisted_braze_tag_shows_as_text",
                "{% translation hi %}Hi{% endtranslation %}",
                '{{ "{%" }} translation hi %}Hi{{ "{%" }} endtranslation %}',
            ),
            ("plain_liquid_untouched", "{{ 'now' | date: '%Y' }}", "{{ 'now' | date: '%Y' }}"),
            ("block_including_itself", "{{content_blocks.${loop}}}", '{{ "{{" }}content_blocks.${loop}}}'),
            ("unclosed_run_of_values", "{{" + "${a}" * 60, '{{ "{{" }}' + "${a}" * 60),
            (
                "opening_inside_a_span",
                "{{ ${first_name} {{ ${last_name} }}",
                '{{ "{{" }} ${first_name} {{ "{{" }} ${last_name} }}',
            ),
            ("value_that_never_closes", "{% abort_message('${') %}", "{{ \"{%\" }} abort_message('${') %}"),
        ]
    )
    def test_convert(self, _name: str, source: str, expected: str) -> None:
        converter = LiquidConverter({"loop": "{{content_blocks.${loop}}}"}.get)

        assert converter.convert(source).text == expected
