from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import override_settings

from posthog.egress.observability.observability import egress_api_requests

from products.messaging.backend.models.message_category import MessageCategory
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ProviderImportRun
from products.messaging.backend.provider_imports import runs
from products.messaging.backend.provider_imports.base import ImportCredentialsInvalid, ImportProviderUnavailable
from products.messaging.backend.tests.loops_fake_server import FakeLoops, start_server

ALL_STEPS = ["mailing_lists", "transactional", "campaigns"]
API_KEY = "fake-loops-api-key-for-tests"


class TestLoopsImport(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeLoops()
        server = start_server(self.fake)
        self.addCleanup(server.shutdown)
        settings = override_settings(MESSAGING_LOOPS_API_URL=f"http://127.0.0.1:{server.server_address[1]}/api")
        settings.enable()
        self.addCleanup(settings.disable)
        client = "products.messaging.backend.services.loops_client"
        self.sleep = self._patch(f"{client}.time.sleep")
        self._patch(f"{client}.REQUESTS_PER_SECOND", 100000)
        self._patch("products.messaging.backend.provider_imports.runs.start_provider_import_workflow")

    def _patch(self, target: str, *replacement: Any) -> Any:
        patcher = patch(target, *replacement)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _run(self, steps: list[str] | None = None) -> ProviderImportRun:
        run = runs.start_run(self.team.id, "loops", steps or ALL_STEPS, API_KEY, self.user.id)
        for step in run.steps:
            try:
                runs.run_step(self.team.id, run.id, step, attempt=1)
            except (ImportProviderUnavailable, ImportCredentialsInvalid):
                pass
        runs.finish_run(self.team.id, run.id)
        run.refresh_from_db()
        return run

    def _templates(self) -> dict[str, MessageTemplate]:
        return {
            template.key: template
            for template in MessageTemplate.objects.filter(team_id=self.team.id)
            if template.key is not None
        }

    def test_an_import_only_reads_and_pages_with_the_documented_parameters(self) -> None:
        run = self._run()

        assert run.status == "completed"
        assert {request["method"] for request in self.fake.requests} == {"GET"}
        assert {request["authorization"] for request in self.fake.requests} == {f"Bearer {API_KEY}"}
        listed = [r for r in self.fake.requests if r["path"] in ("/v1/transactional-emails", "/v1/campaigns")]
        assert listed and all(request["query"].get("perPage") in ("10", "20") for request in listed)
        assert run.temporary_api_key is None
        endpoints = {
            sample.labels["endpoint"]
            for metric in egress_api_requests.collect()
            for sample in metric.samples
            if sample.labels.get("domain") == "loops"
        }
        assert "/api/v1/email-messages/{id}" in endpoints
        assert not any("msg0" in endpoint for endpoint in endpoints)

    def test_each_step_lands_where_the_person_finds_it(self) -> None:
        run = self._run()

        categories = set(MessageCategory.objects.filter(team_id=self.team.id).values_list("key", "name"))
        assert categories == {
            ("loops_list0news00000000000000a1", "Product updates"),
            ("loops_list0beta00000000000000a2", "Beta testers 🧪"),
        }
        templates = self._templates()
        assert set(templates) == {
            "txn0reset0000000000000b01",
            "txn0receipt00000000000b02",
            "txn0draft0000000000000b03",
            "loops-campaign-cmp0spring00000000000d01",
            "loops-campaign-cmp0draft000000000000d02",
        }
        reset = templates["txn0reset0000000000000b01"].content["email"]
        assert reset["subject"] == "Reset your password, {{ variables.firstName | default: 'there' }}"
        assert '<a href="{{ variables.resetLink }}"' in reset["html"]
        assert reset["replyTo"] == "help@bakery.example.com"
        spring = templates["loops-campaign-cmp0spring00000000000d01"].content["email"]
        assert "{{ person.properties.first_name | default: 'friend' }}" in spring["subject"]
        assert "{{ unsubscribe_url }}" in spring["html"]
        assert run.progress["transactional"]["counts"] == {"needs_review": 3, "not_imported": 2}
        failed = {
            item["label"]: item["notes"][0]
            for item in run.progress["transactional"]["items"]
            if item["status"] == "failed"
        }
        assert "MJML" in failed["Old MJML email"]
        assert "deleted" in failed["Deleted content"]

    def test_importing_again_leaves_an_edited_template_alone_and_reads_no_content(self) -> None:
        self._run(["transactional"])
        template = MessageTemplate.objects.get(team_id=self.team.id, key="txn0reset0000000000000b01")
        template.content = {"templating": "liquid", "email": {"subject": "Edited", "html": "<p>mine</p>"}}
        template.save()
        self.fake.reset()

        run = self._run(["transactional"])

        template.refresh_from_db()
        assert template.content["email"]["subject"] == "Edited"
        assert run.progress["transactional"]["counts"]["already_present"] == 3
        read = {r["path"] for r in self.fake.requests if r["path"].startswith("/v1/email-messages/")}
        assert read == {"/v1/email-messages/msg0mjml00000000000000c04", "/v1/email-messages/msg0gone00000000000000c05"}

    def test_pages_follow_the_cursor_to_the_last_email(self) -> None:
        self.fake.data["transactional_emails"] += [
            {**self.fake.data["transactional_emails"][2], "id": f"txn0page{index:017d}", "name": f"Paged {index}"}
            for index in range(60)
        ]

        run = self._run(["transactional"])

        assert run.status == "completed"
        assert MessageTemplate.objects.filter(team_id=self.team.id, name__startswith="Paged ").count() == 60
        cursors = [
            r["query"].get("cursor")
            for r in self.fake.requests
            if r["path"] == "/v1/transactional-emails" and r["query"].get("perPage") == "20"
        ]
        assert cursors == [None, "txn0page00000000000000015", "txn0page00000000000000035", "txn0page00000000000000055"]

    def test_an_email_loops_refuses_is_listed_and_the_rest_import(self) -> None:
        self.fake.fail("/v1/email-messages/msg0draft0000000000000c03", 400)

        run = self._run(["transactional"])

        assert run.status == "completed"
        failed = {i["label"]: i["notes"][0] for i in run.progress["transactional"]["items"] if i["status"] == "failed"}
        assert "sending domain" in failed["Welcome (draft)"]
        assert "txn0reset0000000000000b01" in self._templates()

    def test_a_team_without_the_content_api_is_told_before_a_run_starts(self) -> None:
        self.fake.fail("/v1/transactional-emails", 401)

        with self.assertRaisesMessage(ImportCredentialsInvalid, "content API"):
            runs.start_run(self.team.id, "loops", ALL_STEPS, API_KEY, self.user.id)

        assert not ProviderImportRun.objects.for_team(self.team.id).exists()

    def test_a_bad_key_is_refused_before_a_run_starts(self) -> None:
        with self.assertRaises(ImportCredentialsInvalid):
            runs.start_run(self.team.id, "loops", ALL_STEPS, "fake-loops-wrong-key", self.user.id)

        assert not ProviderImportRun.objects.for_team(self.team.id).exists()

    def test_a_rate_limit_waits_and_carries_on(self) -> None:
        self.fake.fail("/v1/lists", 429, times=2)

        run = self._run(["mailing_lists"])

        assert run.status == "completed"
        assert [call.args[0] for call in self.sleep.call_args_list if call.args[0] >= 1] == [1.0, 2.0]

    def test_a_rate_limit_that_never_ends_fails_the_step_and_clears_the_key(self) -> None:
        self.fake.fail("/v1/lists", 429, times=100)

        run = self._run(["mailing_lists"])

        assert run.status == "failed"
        assert "slow down" in run.progress["mailing_lists"]["last_error"]
        assert run.temporary_api_key is None
