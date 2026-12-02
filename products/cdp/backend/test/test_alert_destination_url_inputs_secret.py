import importlib
from types import SimpleNamespace

from posthog.test.base import BaseTest

from django.db import connection
from django.db.migrations.loader import MigrationLoader

from products.cdp.backend.models.hog_functions.hog_function import HogFunction

MIGRATION_NAME = "0010_alert_destination_url_inputs_secret"
MIGRATION = importlib.import_module("products.cdp.backend.migrations.0010_alert_destination_url_inputs_secret")
WEBHOOK_URL = "https://hooks.example.com/services/abc123"
TEAMS_URL = "https://example.webhook.office.com/webhookb2/def456"


class TestAlertDestinationUrlInputsSecret(BaseTest):
    def _destination(self, *, template_id: str, key: str, url: str, event_id: str) -> HogFunction:
        return HogFunction.objects.create(
            team=self.team,
            name=template_id,
            hog="return event",
            type="internal_destination",
            template_id=template_id,
            filters={"events": [{"id": event_id, "type": "events"}]},
            inputs_schema=[{"key": key, "type": "string"}, {"key": "body", "type": "json"}],
            inputs={key: {"value": url}, "body": {"value": {"text": "hi"}}},
        )

    def test_moves_alert_destination_url_inputs_to_encrypted_inputs(self) -> None:
        logs_webhook = self._destination(
            template_id="template-webhook", key="url", url=WEBHOOK_URL, event_id="$logs_alert_firing"
        )
        billing_teams = self._destination(
            template_id="template-microsoft-teams", key="webhookUrl", url=TEAMS_URL, event_id="$billing_alert_firing"
        )
        insight_webhook = self._destination(
            template_id="template-webhook", key="url", url=WEBHOOK_URL, event_id="$insight_alert_firing"
        )
        # The historical model has no custom save(), so this exercises the same path as the real migration run.
        historical_apps = MigrationLoader(connection).project_state(("cdp", MIGRATION_NAME)).apps
        schema_editor = SimpleNamespace(connection=SimpleNamespace(alias="default"))

        MIGRATION.store_alert_destination_url_inputs_as_secret(historical_apps, schema_editor)

        for row, key, url in [(logs_webhook, "url", WEBHOOK_URL), (billing_teams, "webhookUrl", TEAMS_URL)]:
            row.refresh_from_db()
            assert key not in row.inputs
            assert row.inputs["body"] == {"value": {"text": "hi"}}
            assert row.encrypted_inputs == {key: {"value": url}}
            assert next(entry for entry in row.inputs_schema if entry["key"] == key)["secret"] is True
            with connection.cursor() as cursor:
                cursor.execute("SELECT encrypted_inputs FROM posthog_hogfunction WHERE id = %s", [row.id])
                assert url not in cursor.fetchone()[0]

        insight_webhook.refresh_from_db()
        assert insight_webhook.inputs["url"] == {"value": WEBHOOK_URL}
        assert not insight_webhook.encrypted_inputs
        assert "secret" not in insight_webhook.inputs_schema[0]
