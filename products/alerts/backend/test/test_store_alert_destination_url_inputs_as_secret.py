from io import StringIO

from posthog.test.base import BaseTest

from django.core.management import call_command

from parameterized import parameterized

from products.cdp.backend.facade.models import HogFunction

WEBHOOK_URL = "https://hooks.example.com/services/abc123"
TEAMS_URL = "https://example.webhook.office.com/webhookb2/def456"


class TestStoreAlertDestinationUrlInputsAsSecret(BaseTest):
    def _destination(
        self, *, template_id: str, key: str, url: str, event_id: str, extra_inputs: dict | None = None
    ) -> HogFunction:
        row = HogFunction.objects.create(
            team=self.team,
            name=template_id,
            hog="return event",
            type="internal_destination",
            template_id=template_id,
            filters={"events": [{"id": event_id, "type": "events"}]},
            inputs_schema=[{"key": key, "type": "string"}, {"key": "body", "type": "json"}],
            inputs={key: {"value": url}, "body": {"value": {"text": "hi"}}},
        )
        if extra_inputs:
            # save() drops inputs the schema does not list, so write them past it.
            HogFunction.objects.filter(pk=row.pk).update(inputs={**row.inputs, **extra_inputs})
        return row

    def _run(self, *options: str) -> str:
        out = StringIO()
        call_command(
            "store_alert_destination_url_inputs_as_secret", "--team-id", str(self.team.id), *options, stdout=out
        )
        return out.getvalue()

    def _state(self, row: HogFunction) -> tuple:
        row.refresh_from_db()
        return row.inputs, row.encrypted_inputs, row.inputs_schema

    @parameterized.expand(
        [
            ("logs_webhook", "template-webhook", "url", WEBHOOK_URL, "$logs_alert_firing"),
            ("billing_teams", "template-microsoft-teams", "webhookUrl", TEAMS_URL, "$billing_alert_firing"),
        ]
    )
    def test_moves_the_url_input_of_alert_destinations(
        self, _name: str, template_id: str, key: str, url: str, event_id: str
    ) -> None:
        row = self._destination(template_id=template_id, key=key, url=url, event_id=event_id)
        insight = self._destination(
            template_id="template-webhook", key="url", url=WEBHOOK_URL, event_id="$insight_alert_firing"
        )
        missing_schema = self._destination(
            template_id=template_id,
            key=key,
            url=url,
            event_id=event_id,
            extra_inputs={"headers": {"value": {"x": "y"}}},
        )
        before = {r.id: self._state(r) for r in (row, insight, missing_schema)}

        dry_run = self._run()
        assert "would change: 1" in dry_run
        assert url not in dry_run
        assert {r.id: self._state(r) for r in (row, insight, missing_schema)} == before

        live = self._run("--apply")
        assert "changed: 1" in live
        assert f"skipped: 1 ['{missing_schema.id}']" in live

        inputs, encrypted_inputs, schema = self._state(row)
        assert key not in inputs
        assert inputs["body"] == {"value": {"text": "hi"}}
        assert encrypted_inputs == {key: {"value": url}}
        assert next(entry for entry in schema if entry["key"] == key)["secret"] is True
        assert self._state(insight) == before[insight.id]
        assert self._state(missing_schema) == before[missing_schema.id]

        after_first_run = {r.id: self._state(r) for r in (row, insight, missing_schema)}
        assert "changed: 0" in self._run("--apply")
        assert {r.id: self._state(r) for r in (row, insight, missing_schema)} == after_first_run
