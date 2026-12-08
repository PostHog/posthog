import copy
import importlib

from posthog.test.base import BaseTest

from django.apps import apps

from parameterized import parameterized

from products.signals.backend.models import SignalScoutConfig

migration = importlib.import_module("products.signals.backend.migrations.0272_clear_dreaming_structured_output_schema")
SHIPPED_SCHEMAS = migration.SHIPPED_SCHEMAS

EDITED_SCHEMA = copy.deepcopy(SHIPPED_SCHEMAS[-1])
EDITED_SCHEMA["description"] = "A schema someone changed after it was seeded."


class TestClearDreamingStructuredOutputSchema(BaseTest):
    @parameterized.expand(
        [
            ("first_shipped_version", "signals-scout-dreaming", SHIPPED_SCHEMAS[0], None),
            ("second_shipped_version", "signals-scout-dreaming", SHIPPED_SCHEMAS[1], None),
            ("last_shipped_version", "signals-scout-dreaming", SHIPPED_SCHEMAS[2], None),
            ("edited_schema", "signals-scout-dreaming", EDITED_SCHEMA, EDITED_SCHEMA),
            ("other_scout", "signals-scout-business-metrics", SHIPPED_SCHEMAS[2], SHIPPED_SCHEMAS[2]),
        ]
    )
    def test_clears_only_a_shipped_schema_on_the_memory_upkeep_scout(
        self, _name: str, skill_name: str, schema: dict, expected: dict | None
    ) -> None:
        config = SignalScoutConfig.all_teams.create(
            team=self.team, skill_name=skill_name, structured_output_schema=schema
        )

        migration.clear_shipped_schema(apps, None)

        config.refresh_from_db()
        assert config.structured_output_schema == expected
