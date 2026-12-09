from io import StringIO
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.management import call_command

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

    def test_skips_a_flag_saved_after_the_read(self):
        dependency = {"key": "7", "type": "flag", "value": True, "operator": "flag_evaluates_to"}
        dependent = FeatureFlag.objects.create(team=self.team, key="dependent", filters=_filters(dependency))
        FeatureFlag.objects.filter(id=dependent.id).update(filters=_filters({**dependency, "label": "upstream"}))
        user_filters = _filters(dependency, {"key": "email", "type": "person", "value": "a@example.com"})

        def save_during_the_command(filters: Any) -> Any:
            FeatureFlag.objects.filter(id=dependent.id).update(filters=user_filters)
            return without_flag_dependency_labels(filters)

        out = StringIO()
        with patch(
            "products.feature_flags.backend.management.commands.strip_flag_dependency_labels.without_flag_dependency_labels",
            side_effect=save_during_the_command,
        ):
            call_command("strip_flag_dependency_labels", stdout=out)

        dependent.refresh_from_db()
        assert dependent.filters == user_filters
        assert "skipped=1" in out.getvalue()
