from io import StringIO
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.management import CommandError, call_command

from parameterized import parameterized

from posthog.models.activity_logging.activity_log import ActivityLog

from products.feature_flags.backend.dependency_labels import without_flag_dependency_labels
from products.feature_flags.backend.models.feature_flag import FeatureFlag


def _filters(*properties: dict[str, Any]) -> dict[str, Any]:
    return {"groups": [{"properties": list(properties), "rollout_percentage": 100}]}


class TestStripFlagDependencyLabels(BaseTest):
    @parameterized.expand([("write", [], None), ("dry_run", ["--dry-run"], "upstream-key")])
    def test_removes_stored_flag_dependency_labels(self, _name: str, args: list[str], label_after: str | None):
        upstream = FeatureFlag.objects.create(team=self.team, key="upstream-key")
        dependency = {"key": str(upstream.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
        cohort = {"key": "id", "type": "cohort", "value": 1, "label": "kept"}
        dependent = FeatureFlag.objects.create(team=self.team, key="dependent", filters=_filters(dependency, cohort))
        deleted = FeatureFlag.objects.create(team=self.team, key="deleted", deleted=True, filters=_filters(dependency))
        # save() drops the label. QuerySet.update writes it the way rows that predate the strip store it.
        FeatureFlag.objects_including_soft_deleted.filter(id__in=[dependent.id, deleted.id]).update(
            filters=_filters({**dependency, "label": "upstream-key"}, cohort)
        )
        activity_before = ActivityLog.objects.count()

        call_command("strip_flag_dependency_labels", *args, "--batch-size=1", stdout=StringIO())

        for flag in (dependent, deleted):
            flag.refresh_from_db()
            assert flag.filters["groups"][0]["properties"][0].get("label") == label_after
            assert flag.filters["groups"][0]["properties"][1]["label"] == "kept"
            assert flag.version == 1
        assert ActivityLog.objects.count() == activity_before

    @parameterized.expand([("write_without_the_label", None), ("write_that_keeps_the_label", "upstream")])
    def test_reads_again_a_flag_written_after_the_read(self, _name: str, written_label: str | None):
        dependency = {"key": "7", "type": "flag", "value": True, "operator": "flag_evaluates_to"}
        person = {"key": "email", "type": "person", "value": "a@example.com"}
        dependent = FeatureFlag.objects.create(team=self.team, key="dependent", filters=_filters(dependency))
        FeatureFlag.objects.filter(id=dependent.id).update(filters=_filters({**dependency, "label": "upstream"}))
        written = _filters({**dependency, "label": written_label} if written_label else dependency, person)
        writes = iter([written])

        def write_during_the_command(filters: Any) -> Any:
            for concurrent_filters in writes:
                FeatureFlag.objects.filter(id=dependent.id).update(filters=concurrent_filters)
            return without_flag_dependency_labels(filters)

        out = StringIO()
        with patch(
            "products.feature_flags.backend.management.commands.strip_flag_dependency_labels.without_flag_dependency_labels",
            side_effect=write_during_the_command,
        ):
            call_command("strip_flag_dependency_labels", stdout=out)

        dependent.refresh_from_db()
        assert dependent.filters == _filters(dependency, person)
        assert "skipped=0" in out.getvalue()

    def test_partial_save_of_a_flag_loaded_before_the_command_logs_no_label(self):
        dependency = {"key": "7", "type": "flag", "value": True, "operator": "flag_evaluates_to"}
        dependent = FeatureFlag.objects.create(team=self.team, key="dependent", filters=_filters(dependency))
        FeatureFlag.objects.filter(id=dependent.id).update(filters=_filters({**dependency, "label": "upstream-key"}))
        loaded_before = FeatureFlag.objects.get(id=dependent.id)
        call_command("strip_flag_dependency_labels", stdout=StringIO())

        loaded_before.name = "renamed"
        loaded_before.save(update_fields=["name"])

        entry = ActivityLog.objects.filter(scope="FeatureFlag", item_id=str(dependent.id)).latest("created_at")
        assert entry.detail is not None
        assert [change["field"] for change in entry.detail["changes"]] == ["name"]

    @parameterized.expand([("command_line", ["--batch-size=0"], {}), ("keyword", [], {"batch_size": 0})])
    def test_rejects_a_batch_size_that_reads_no_flags(self, _name: str, args: list[str], options: dict[str, int]):
        with self.assertRaises(CommandError):
            call_command("strip_flag_dependency_labels", *args, stdout=StringIO(), **options)
