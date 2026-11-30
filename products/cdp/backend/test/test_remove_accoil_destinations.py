import importlib
from types import SimpleNamespace

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import connection
from django.db.migrations.loader import MigrationLoader

from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_shortcut import FileSystemShortcut

from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.cdp.backend.models.hog_functions.hog_function import HogFunction

MIGRATION = importlib.import_module("products.cdp.backend.migrations.0010_remove_accoil_destinations")


class TestRemoveAccoilDestinations(BaseTest):
    def _destination(self, template_id: str, *, enabled: bool = True, deleted: bool = False) -> HogFunction:
        return HogFunction.objects.create(
            team=self.team,
            name=template_id,
            hog="return event",
            type="destination",
            template_id=template_id,
            enabled=enabled,
            deleted=deleted,
        )

    def _template(self, template_id: str) -> HogFunctionTemplate:
        return HogFunctionTemplate.objects.create(
            template_id=template_id,
            sha="1",
            name=template_id,
            code="return event",
            code_language="hog",
            inputs_schema=[],
            type="destination",
            status="stable",
        )

    def test_retires_accoil_destinations_and_their_templates(self) -> None:
        for template_id in ("template-accoil", "segment-actions-accoil-analytics", "template-unrelated"):
            self._template(template_id)
        rows = {
            "native": self._destination("template-accoil"),
            "native disabled": self._destination("template-accoil", enabled=False),
            "segment": self._destination("segment-actions-accoil-analytics"),
            "segment deleted but enabled": self._destination(
                "segment-actions-accoil-analytics", deleted=True, enabled=True
            ),
            "already retired": self._destination("template-accoil", deleted=True, enabled=False),
            "other template": self._destination("template-unrelated"),
        }
        # Creating a live function files it, so the migration has entries to remove.
        assert (
            FileSystem.objects.filter(
                team=self.team, ref__in=[str(rows["native"].id), str(rows["other template"].id)]
            ).count()
            == 2
        )
        for name in ("native", "other template"):
            FileSystemShortcut.objects.create(
                team=self.team,
                user=self.user,
                path=name,
                type="hog_function/destination",
                ref=str(rows[name].id),
            )
        historical_apps = MigrationLoader(connection).project_state(("cdp", "0010_remove_accoil_destinations")).apps
        schema_editor = SimpleNamespace(connection=SimpleNamespace(alias="default"))

        with patch("posthog.plugins.plugin_server_api.publish_message") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                # Twice, because bin/migrate retries a migration that failed part of the way.
                MIGRATION.remove_accoil_destinations(historical_apps, schema_editor)
                MIGRATION.remove_accoil_destinations(historical_apps, schema_editor)
                # A worker told before the commit would read and cache the old state.
                publish.assert_not_called()

        state = {
            name: HogFunction.objects.values_list("deleted", "enabled").get(id=row.id) for name, row in rows.items()
        }
        assert state == {
            "native": (True, False),
            "native disabled": (True, False),
            "segment": (True, False),
            "segment deleted but enabled": (True, False),
            "already retired": (True, False),
            "other template": (False, True),
        }
        assert dict(
            HogFunctionTemplate.objects.filter(
                template_id__in=["template-accoil", "segment-actions-accoil-analytics", "template-unrelated"]
            ).values_list("template_id", "status")
        ) == {
            "template-accoil": "deprecated",
            "segment-actions-accoil-analytics": "deprecated",
            "template-unrelated": "stable",
        }

        names_by_ref = {str(row.id): name for name, row in rows.items()}
        for model in (FileSystem, FileSystemShortcut):
            filed = model.objects.filter(team=self.team, ref__in=names_by_ref).values_list("ref", flat=True)
            assert [names_by_ref[ref] for ref in filed] == ["other template"], model.__name__

        reloaded = [call.args for call in publish.call_args_list]
        assert len(reloaded) == 1
        channel, message = reloaded[0]
        assert channel == "reload-hog-functions"
        assert message["teamId"] == self.team.id
        assert sorted(message["hogFunctionIds"]) == sorted(
            str(rows[name].id) for name in ("native", "native disabled", "segment", "segment deleted but enabled")
        )
