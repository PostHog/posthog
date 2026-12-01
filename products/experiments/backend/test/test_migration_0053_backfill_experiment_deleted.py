from typing import Any

from posthog.test.base import TestMigrations

from django.db import connection

from products.feature_flags.backend.facade.api import create_flag


class TestBackfillExperimentDeleted(TestMigrations):
    app = "experiments"
    migrate_from = "0052_squash_2026_11_02_finalize_fks"
    migrate_to = "0054_experiment_deleted_not_null"

    def setUpBeforeMigration(self, apps: Any) -> None:
        Experiment = apps.get_model("experiments", "Experiment")
        self.deleted_before: dict[int, bool | None] = {}
        for index, deleted in enumerate([None, False, True]):
            flag = create_flag({"key": f"flag-{index}"}, team=self.team, user=self.user)
            experiment = Experiment.objects.create(
                team_id=self.team.id, feature_flag_id=flag.id, name=f"experiment-{index}", deleted=deleted
            )
            self.deleted_before[experiment.id] = deleted

    def test_null_becomes_false_and_the_column_is_not_null_with_a_false_default(self) -> None:
        assert self.apps is not None
        Experiment = self.apps.get_model("experiments", "Experiment")

        deleted_after = dict(Experiment.objects.filter(id__in=self.deleted_before).values_list("id", "deleted"))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_default, is_nullable FROM information_schema.columns"
                " WHERE table_schema = current_schema() AND table_name = 'posthog_experiment'"
                " AND column_name = 'deleted'"
            )
            column = cursor.fetchone()

        assert deleted_after == {id: deleted is True for id, deleted in self.deleted_before.items()}
        assert column == ("false", "NO")
