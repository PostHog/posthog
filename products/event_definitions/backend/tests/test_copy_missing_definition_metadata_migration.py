import importlib
from types import SimpleNamespace

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import connection

from parameterized import parameterized

from products.event_definitions.backend.models import (
    EventDefinition,
    EventDefinitionMetadata,
    PropertyDefinition,
    PropertyDefinitionMetadata,
)

migration = importlib.import_module(
    "products.event_definitions.backend.migrations.0020_copy_missing_definition_metadata"
)


class TestCopyMissingDefinitionMetadataMigration(BaseTest):
    @parameterized.expand(
        [
            ("event", EventDefinition, EventDefinitionMetadata),
            ("property", PropertyDefinition, PropertyDefinitionMetadata),
        ]
    )
    def test_copies_only_the_rows_without_metadata(self, kind, base_model, metadata_model):
        # The ee tables have no models any more, but stay in Postgres until a later migration drops them
        copy = next(copy for copy in migration.COPIES if copy.metadata_table == metadata_model._meta.db_table)

        def enterprise_row(name: str, *, hidden: bool):
            definition = base_model.objects.create(team=self.team, name=name)
            with connection.cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO {copy.enterprise_table} ({copy.enterprise_link}, description, updated_at, verified, hidden) "
                    "VALUES (%s, 'from ee', now(), false, %s)",
                    [definition.pk, hidden],
                )
            return definition

        missing = [enterprise_row(f"missing_{i}", hidden=True) for i in range(2)]
        copied = enterprise_row("copied", hidden=False)
        metadata_model.all_teams.create(pk=copied.pk, team_id=self.team.id, description="newer copy")

        with patch.object(migration, "BATCH_SIZE", 1):
            migration.copy_missing_definition_metadata(None, SimpleNamespace(connection=connection))

        scoped = metadata_model.objects.for_team(self.team.id, canonical=True)
        for definition in missing:
            metadata = scoped.get(pk=definition.pk)
            assert (metadata.team_id, metadata.description, metadata.hidden) == (self.team.id, "from ee", True)
        assert scoped.get(pk=copied.pk).description == "newer copy"
