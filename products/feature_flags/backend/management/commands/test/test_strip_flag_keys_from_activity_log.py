from io import StringIO
from typing import Any

from posthog.test.base import BaseTest

from django.core.management import call_command

from parameterized import parameterized

from posthog.models import Team
from posthog.models.activity_logging.activity_log import ActivityLog

DEPENDENCY = {"key": "431", "type": "flag", "value": True, "operator": "flag_evaluates_to"}
COHORT = {"key": "id", "type": "cohort", "value": 1, "label": "kept"}
PAYLOAD_LIKE_DEPENDENCY = {"payloads": {"true": {"type": "flag", "label": "Germany"}}}


def _filters(*properties: dict[str, Any]) -> dict[str, Any]:
    return {"groups": [{"properties": list(properties), "rollout_percentage": 100}]}


def _trigger(payload: dict[str, Any], job_type: str = "flag_dependency_updated") -> dict[str, Any]:
    return {"job_type": job_type, "job_id": "431", "payload": payload}


def _filters_change(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"type": "FeatureFlag", "action": "changed", "field": "filters", "before": before, "after": after}]


class TestStripFlagKeysFromActivityLog(BaseTest):
    def _entry(self, detail: dict[str, Any], scope: str = "FeatureFlag") -> ActivityLog:
        return ActivityLog.objects.create(
            team_id=self.team.id, scope=scope, item_id="432", activity="updated", is_system=True, detail=detail
        )

    @parameterized.expand(
        [
            (
                "dependency_trigger",
                {"name": "dependent", "trigger": _trigger({"flag_id": 431, "flag_key": "upstream"})},
                {"name": "dependent", "trigger": _trigger({"flag_id": 431})},
            ),
            (
                "filters_change",
                {
                    "name": "dependent",
                    "changes": _filters_change(_filters({**DEPENDENCY, "label": "upstream"}, COHORT), _filters(COHORT)),
                },
                {"name": "dependent", "changes": _filters_change(_filters(DEPENDENCY, COHORT), _filters(COHORT))},
            ),
            (
                "payloads_change_stays",
                {"name": "dependent", "changes": _filters_change(PAYLOAD_LIKE_DEPENDENCY, {})},
                {"name": "dependent", "changes": _filters_change(PAYLOAD_LIKE_DEPENDENCY, {})},
            ),
            (
                "flag_key_of_another_trigger_stays",
                {"name": "dependent", "trigger": _trigger({"flag_key": "dependent"}, job_type="version_restore")},
                {"name": "dependent", "trigger": _trigger({"flag_key": "dependent"}, job_type="version_restore")},
            ),
        ]
    )
    def test_strips_dependency_flag_keys(self, _name: str, detail: dict[str, Any], expected: dict[str, Any]):
        entry = self._entry(detail)

        call_command("strip_flag_keys_from_activity_log", stdout=StringIO())

        entry.refresh_from_db()
        assert entry.detail == expected

    @parameterized.expand([("every_team", False), ("named_team", True)])
    def test_strips_entries_of_a_team_that_has_no_row(self, _name: str, by_team_id: bool):
        team_id = self.team.id + 1000
        entry = ActivityLog.objects.create(
            organization_id=self.organization.id,
            team_id=team_id,
            scope="FeatureFlag",
            item_id="432",
            activity="updated",
            detail={"name": "dependent", "trigger": _trigger({"flag_id": 431, "flag_key": "upstream"})},
        )

        args = [f"--team-ids={team_id}"] if by_team_id else []
        call_command("strip_flag_keys_from_activity_log", *args, stdout=StringIO())

        entry.refresh_from_db()
        assert entry.detail == {"name": "dependent", "trigger": _trigger({"flag_id": 431})}

    def test_counts_the_entries_of_a_team_named_twice_once(self):
        self._entry({"name": "dependent", "trigger": _trigger({"flag_id": 431, "flag_key": "upstream"})})
        out = StringIO()

        call_command(
            "strip_flag_keys_from_activity_log", "--dry-run", "--team-ids", self.team.id, self.team.id, stdout=out
        )

        assert "scanned=1 changed=1" in out.getvalue()

    def test_dry_run_and_other_scopes_write_nothing(self):
        dependency_bump = {"name": "dependent", "trigger": _trigger({"flag_id": 431, "flag_key": "upstream"})}
        flag_entry = self._entry(dependency_bump)
        second_bump = self._entry(dependency_bump)
        other_scope = self._entry(
            {"name": "x", "changes": _filters_change({}, _filters({**DEPENDENCY, "label": "a"}))}, scope="Experiment"
        )

        call_command("strip_flag_keys_from_activity_log", "--dry-run", stdout=StringIO())
        flag_entry.refresh_from_db()
        assert flag_entry.detail == dependency_bump

        other_team = Team.objects.create(organization=self.organization, project=self.project, name="other")
        other_team_entry = ActivityLog.objects.create(
            team_id=other_team.id, scope="FeatureFlag", item_id="433", activity="updated", detail=dependency_bump
        )

        call_command(
            "strip_flag_keys_from_activity_log", f"--team-ids={self.team.id}", "--rows-per-query=1", stdout=StringIO()
        )
        flag_entry.refresh_from_db()
        second_bump.refresh_from_db()
        other_scope.refresh_from_db()
        other_team_entry.refresh_from_db()
        assert flag_entry.detail["trigger"]["payload"] == {"flag_id": 431}
        assert second_bump.detail["trigger"]["payload"] == {"flag_id": 431}
        assert other_scope.detail["changes"][0]["after"]["groups"][0]["properties"][0]["label"] == "a"
        assert other_team_entry.detail == dependency_bump
