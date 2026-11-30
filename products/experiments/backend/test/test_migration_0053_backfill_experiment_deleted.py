import importlib
from typing import Any

import pytest
from posthog.test.base import TestMigrations
from unittest import mock

from django.db import IntegrityError, transaction

from products.feature_flags.backend.facade.api import create_flag

backfill_migration = importlib.import_module("products.experiments.backend.migrations.0053_backfill_experiment_deleted")


class TestBackfillExperimentDeleted(TestMigrations):
    app = "experiments"
    migrate_from = "0052_squash_2026_11_02_finalize_fks"
    migrate_to = "0054_experiment_deleted_not_null"

    def setUp(self) -> None:
        # One row per batch, so a NULL row after the first batch is reached only when the backfill walks every batch.
        with mock.patch.object(backfill_migration, "BATCH_SIZE", 1):
            super().setUp()

    def setUpBeforeMigration(self, apps: Any) -> None:
        Experiment = apps.get_model("experiments", "Experiment")
        self.deleted_before: dict[int, bool | None] = {}
        for index, deleted in enumerate([None, False, True, None]):
            flag = create_flag({"key": f"flag-{index}"}, team=self.team, user=self.user)
            experiment = Experiment.objects.create(
                team_id=self.team.id, feature_flag_id=flag.id, name=f"experiment-{index}", deleted=deleted
            )
            self.deleted_before[experiment.id] = deleted

    def test_null_becomes_false_and_the_column_rejects_null(self) -> None:
        assert self.apps is not None
        Experiment = self.apps.get_model("experiments", "Experiment")

        deleted_after = dict(Experiment.objects.filter(id__in=self.deleted_before).values_list("id", "deleted"))

        assert deleted_after == {id: deleted is True for id, deleted in self.deleted_before.items()}
        with pytest.raises(IntegrityError), transaction.atomic():
            Experiment.objects.filter(id__in=self.deleted_before).update(deleted=None)
