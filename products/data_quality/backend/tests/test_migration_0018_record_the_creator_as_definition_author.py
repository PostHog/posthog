from uuid import uuid4

from posthog.test.base import TestMigrations

from django.db.migrations.state import StateApps

from posthog.models.user import User


class TestRecordTheCreatorAsDefinitionAuthor(TestMigrations):
    app = "data_quality"
    migrate_from = "0017_squash_2026_11_02_schema_addons"
    migrate_to = "0018_record_the_creator_as_definition_author"

    def setUpBeforeMigration(self, apps: StateApps) -> None:
        DataQualityCheck = apps.get_model("data_quality", "DataQualityCheck")
        ActivityLog = apps.get_model("posthog", "ActivityLog")
        editor = User.objects.create_and_join(self.organization, "editor@example.com", None)

        def create_check(**fields: object) -> str:
            return str(
                DataQualityCheck.objects.create(
                    team_id=self.team.id,
                    subject_type="posthog_table",
                    posthog_table="events",
                    check_type="not_null",
                    column_name="event",
                    fingerprint=uuid4().hex,
                    **fields,
                ).id
            )

        self.never_edited = create_check(created_by_id=self.user.id)
        self.edited_by_a_deleted_editor = create_check(created_by_id=self.user.id)
        self.edited_by_a_kept_editor = create_check(created_by_id=self.user.id, definition_author_id=editor.id)
        self.without_a_creator = create_check()
        ActivityLog.objects.create(
            team_id=self.team.id,
            scope="DataQualityCheck",
            item_id=self.edited_by_a_deleted_editor,
            activity="updated",
            detail={
                "changes": [
                    {"type": "DataQualityCheck", "field": field, "action": "changed"}
                    for field in ("definition_author", "check_type", "fingerprint")
                ]
            },
        )
        self.editor_id = editor.id

    def test_only_a_check_whose_definition_was_never_edited_gets_its_creator_as_author(self) -> None:
        DataQualityCheck = self.apps.get_model("data_quality", "DataQualityCheck")  # type: ignore[union-attr]
        authors = dict(DataQualityCheck.objects.values_list("id", "definition_author_id"))

        assert {str(check_id): author for check_id, author in authors.items()} == {
            self.never_edited: self.user.id,
            self.edited_by_a_deleted_editor: None,
            self.edited_by_a_kept_editor: self.editor_id,
            self.without_a_creator: None,
        }
