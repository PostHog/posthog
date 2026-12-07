import uuid

from posthog.test.base import BaseTest

from django.db import connection
from django.db.migrations.loader import MigrationLoader


class TestCitationCheckMode(BaseTest):
    def test_existing_checks_read_as_web_search_with_no_config(self) -> None:
        loader = MigrationLoader(connection)
        state = loader.project_state([("aeo", "0011_keyword")])
        migration = loader.get_migration("aeo", "0012_citation_check_mode")

        # Recreate only the historical tables in a rollback-isolated schema rather
        # than reversing unrelated later migrations in the shared test database.
        with connection.cursor() as cursor:
            cursor.execute("CREATE SCHEMA test_aeo_citation_check_mode")
            cursor.execute("SET LOCAL search_path TO test_aeo_citation_check_mode, public")

        AEOPrompt = state.apps.get_model("aeo", "AEOPrompt")
        AEOCitationCheck = state.apps.get_model("aeo", "AEOCitationCheck")
        with connection.schema_editor() as editor:
            editor.create_model(AEOPrompt)
            editor.create_model(AEOCitationCheck)

        prompt = AEOPrompt.objects.create(team_id=self.team.id, prompt="q?", prompt_hash="q", prompt_source="manual")
        check_id = AEOCitationCheck.objects.create(
            team_id=self.team.id,
            prompt=prompt,
            run_id=uuid.uuid4(),
            prompt_text="q?",
            prompt_source="manual",
            prompt_hash="q",
            engine="claude-web-search",
            model="claude",
        ).id

        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        with connection.schema_editor() as editor:
            state = migration.apply(state, editor)

        AEOCitationCheck = state.apps.get_model("aeo", "AEOCitationCheck")
        assert AEOCitationCheck.objects.filter(id=check_id).values_list("mode", "mode_config").get() == (
            "web_search",
            {},
        )
