import json
from pathlib import Path
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.facade.contracts import MAX_BOARD_SPEC_BYTES
from products.dashboards.backend.facade.enums import BoardManagedBy
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import ButtonTile, DashboardTile, Text
from products.dashboards.backend.models.dashboard_v2_board import DashboardV2Board, DashboardV2BoardVersion
from products.dashboards.backend.v2.board_schema import CURRENT_SCHEMA_VERSION, upgrade
from products.product_analytics.backend.facade.models import Insight

_FIXTURES = Path(__file__).parent.parent / "fixtures"


class TestBoardSchemaUpgrade(SimpleTestCase):
    @parameterized.expand([(path.name,) for path in sorted(_FIXTURES.glob("dashboard_v2_board_schema_*.json"))])
    def test_a_stored_board_upgrades_to_the_current_schema_and_keeps_its_content(self, fixture: str) -> None:
        stored = json.loads((_FIXTURES / fixture).read_text())

        upgraded = upgrade(stored)

        assert upgraded["version"] == CURRENT_SCHEMA_VERSION
        assert upgraded["aFieldFromANewerClient"] == {"kept": True}
        assert [tab["id"] for tab in upgraded["tabs"]] == [tab["id"] for tab in stored["tabs"]]
        tiles = upgraded["tabs"][0]["tiles"]
        assert [tile["id"] for tile in tiles] == ["t-stat", "t-shared", "s-more"]
        assert list(upgraded["panels"]) == ["shared-count"] and "widgets" not in upgraded
        nested = tiles[2]["panel"]["tiles"]
        assert all("panel" in tile and "widget" not in tile for tile in [*tiles, *nested])
        assert nested[0]["panel"]["config"] == {"text": "Hello"}


def _nested(value: Any, depth: int) -> Any:
    for _ in range(depth):
        value = {"d": value}
    return value


def _board(title: str = "Kitchen sink", **extra: Any) -> dict:
    return {
        "version": 2,
        "title": title,
        "tabs": [{"id": "main", "title": "Main", "tiles": [{"id": "a", "place": {"x": 0, "y": 0, "w": 6, "h": 4}}]}],
        **extra,
    }


class TestDashboardV2Boards(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.flag_on = True
        patcher = patch("posthoganalytics.feature_enabled", side_effect=self._flag_enabled)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _flag_enabled(self, flag: str, distinct_id: str, **kwargs: Any) -> bool:
        return self.flag_on and flag in ("dashboard-v2", "dashboard-v2-users")

    def _url(self, uid: str | None = None, team_id: int | None = None) -> str:
        base = f"/api/projects/{team_id or self.team.pk}/dashboard_v2/boards/"
        return f"{base}{uid}/" if uid else base

    def _create(self, spec: Any) -> Any:
        return self.client.post(self._url(), {"spec": spec}, format="json")

    def test_save_load_list_update_and_delete(self) -> None:
        # The tile has no widget: a malformed tile still saves, and the scene shows it as an error tile.
        created = self._create(_board())
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        uid = created.json()["uid"]
        assert created.json()["version"] == 1
        assert created.json()["title"] == "Kitchen sink"

        loaded = self.client.get(self._url(uid))
        assert loaded.status_code == status.HTTP_200_OK
        assert loaded.json()["spec"] == _board()

        listed = self.client.get(self._url()).json()
        assert [row["uid"] for row in listed["results"]] == [uid]
        assert "spec" not in listed["results"][0]

        updated = self.client.put(self._url(uid), {"spec": _board("Renamed"), "base_version": 1}, format="json")
        assert updated.status_code == status.HTTP_200_OK, updated.json()
        assert updated.json()["version"] == 2
        assert updated.json()["title"] == "Renamed"
        assert self.client.get(self._url(uid)).json()["spec"]["title"] == "Renamed"

        assert self.client.delete(self._url(uid)).status_code == status.HTTP_204_NO_CONTENT
        assert self.client.get(self._url(uid)).status_code == status.HTTP_404_NOT_FOUND
        assert self.client.get(self._url()).json()["results"] == []

    def test_list_metadata_comes_from_the_document_and_unknown_fields_are_kept(self) -> None:
        spec = {**_board(tags=["web", "web", 3], folder="Team/Growth"), "aFieldFromANewerClient": {"kept": True}}
        uid = self._create(spec).json()["uid"]

        row = self.client.get(self._url()).json()["results"][0]
        assert (row["tags"], row["folder"], row["managed_by"]) == (["web"], "Team/Growth", "native")
        assert self.client.get(self._url(uid)).json()["spec"]["aFieldFromANewerClient"] == {"kept": True}

    def test_a_builtin_board_cannot_be_changed_or_deleted(self) -> None:
        uid = self._create(_board()).json()["uid"]
        DashboardV2Board.objects.for_team(self.team.pk).filter(uid=uid).update(managed_by=BoardManagedBy.BUILTIN)

        assert self.client.put(self._url(uid), {"spec": _board("x")}, format="json").status_code == 403
        assert self.client.delete(self._url(uid)).status_code == 403
        assert self.client.get(self._url(uid)).json()["title"] == "Kitchen sink"

    def test_every_save_is_kept_and_an_old_version_can_be_restored(self) -> None:
        uid = self._create(_board("First")).json()["uid"]
        self.client.put(self._url(uid), {"spec": _board("Second"), "message": "rename"}, format="json")

        restored = self.client.post(f"{self._url(uid)}restore/", {"version": 1, "base_version": 2}, format="json")

        assert restored.status_code == status.HTTP_200_OK, restored.json()
        assert (restored.json()["version"], restored.json()["spec"]["title"]) == (3, "First")
        history = self.client.get(f"{self._url(uid)}versions/").json()["results"]
        assert [(row["version"], row["message"]) for row in history] == [
            (3, "Restored version 1"),
            (2, "rename"),
            (1, ""),
        ]
        missing = self.client.post(f"{self._url(uid)}restore/", {"version": 9}, format="json")
        assert missing.status_code == status.HTTP_404_NOT_FOUND

    @patch("products.dashboards.backend.v2.boards.MAX_BOARD_VERSIONS", 2)
    def test_history_keeps_a_board_saved_before_history_and_drops_the_oldest_past_the_cap(self) -> None:
        uid = self._create(_board("First")).json()["uid"]
        DashboardV2BoardVersion.objects.for_team(self.team.id).all().delete()

        self.client.put(self._url(uid), {"spec": _board("Second")}, format="json")
        assert self.client.post(f"{self._url(uid)}restore/", {"version": 1}, format="json").status_code == 200
        self.client.put(self._url(uid), {"spec": _board("Fourth")}, format="json")

        history = self.client.get(f"{self._url(uid)}versions/").json()["results"]
        assert [row["version"] for row in history] == [4, 3]

    def test_update_based_on_an_old_version_is_refused(self) -> None:
        uid = self._create(_board()).json()["uid"]
        self.client.put(self._url(uid), {"spec": _board("First"), "base_version": 1}, format="json")

        stale = self.client.put(self._url(uid), {"spec": _board("Second"), "base_version": 1}, format="json")

        assert stale.status_code == status.HTTP_409_CONFLICT
        assert stale.json()["code"] == "version_conflict"
        board = self.client.get(self._url(uid)).json()
        assert (board["version"], board["title"]) == (2, "First")

    @parameterized.expand(
        [
            ("not_an_object", [1, 2]),
            ("classic_dashboard_version", {**_board(), "version": 1}),
            ("newer_schema_than_this_server", {**_board(), "version": CURRENT_SCHEMA_VERSION + 1}),
            ("no_schema_version", {"title": "x", "tabs": []}),
            ("too_large", _board(description="x" * MAX_BOARD_SPEC_BYTES)),
            ("nul_character", {**_board(), "tabs": [{"id": "t", "tiles": [{"id": "a\x00b"}]}]}),
            ("not_a_finite_number", _board(extra={"ratio": float("nan")})),
            ("nested_too_deep", _board(extra=_nested("x", depth=20000))),
        ]
    )
    def test_rejects_a_document_that_is_not_a_version_2_board(self, _name: str, spec: Any) -> None:
        response = self._create(spec)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "spec"

    @parameterized.expand([("in_a_key", '{"\\ud800": "x"}'), ("in_a_value", '{"note": "a\\udc00"}')])
    def test_rejects_an_unpaired_surrogate(self, _name: str, extra: str) -> None:
        # Sent as raw JSON, because the test client cannot encode a lone surrogate itself.
        body = '{"spec": {"version": 2, "title": "x", "tabs": [], "extra": ' + extra + "}}"
        response = self.client.post(self._url(), body, content_type="application/json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_rejects_a_document_nested_deeper_than_json_dumps_can_recurse(self) -> None:
        depth = 40000
        body = '{"spec": ' + '{"k":' * depth + "1" + "}" * depth + "}"

        response = self.client.post(self._url(), body, content_type="application/json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "spec"

    def test_another_teams_board_is_not_found(self) -> None:
        uid = self._create(_board()).json()["uid"]
        other_team = Team.objects.create(organization=self.organization, name="Other")

        assert self.client.get(self._url(uid, other_team.pk)).status_code == status.HTTP_404_NOT_FOUND
        assert self.client.get(self._url(team_id=other_team.pk)).json()["results"] == []
        patched = self.client.put(self._url(uid, other_team.pk), {"spec": _board("Taken")}, format="json")
        assert patched.status_code == status.HTTP_404_NOT_FOUND
        assert self.client.delete(self._url(uid, other_team.pk)).status_code == status.HTTP_404_NOT_FOUND
        assert self.client.get(self._url(uid)).json()["title"] == "Kitchen sink"

    def test_a_child_environment_of_the_project_is_not_found(self) -> None:
        child = Team.objects.create(organization=self.organization, project=self.team.project, name="Child")

        assert self.client.get(self._url(team_id=child.pk)).status_code == status.HTTP_404_NOT_FOUND
        assert self.client.post(self._url(team_id=child.pk), {"spec": _board()}, format="json").status_code == 404

    def _member(self, is_staff: bool = False) -> User:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "member@posthog.com", "password", is_staff=is_staff)
        OrganizationMembership.objects.filter(user=member).update(level=OrganizationMembership.Level.MEMBER)
        return member

    def test_an_object_rule_of_none_hides_a_board_from_other_members(self) -> None:
        shown = self._create(_board("Shown")).json()
        hidden = self._create(_board("Hidden")).json()
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=hidden["id"], access_level="none"
        )
        self.client.force_login(self._member())

        assert [row["uid"] for row in self.client.get(self._url()).json()["results"]] == [shown["uid"]]
        assert self.client.get(self._url(hidden["uid"])).status_code in (403, 404)
        patched = self.client.put(self._url(hidden["uid"]), {"spec": _board("x")}, format="json")
        assert patched.status_code in (403, 404)

        admin = User.objects.create_and_join(self.organization, "admin@posthog.com", "password")
        OrganizationMembership.objects.filter(user=admin).update(level=OrganizationMembership.Level.ADMIN)
        self.client.force_login(admin)
        assert {row["uid"] for row in self.client.get(self._url()).json()["results"]} == {shown["uid"], hidden["uid"]}

    def test_without_dashboard_access_a_member_sees_only_granted_and_own_boards(self) -> None:
        granted = self._create(_board("Granted")).json()
        self._create(_board("Not granted"))
        member = self._member()
        AccessControl.objects.create(team=self.team, resource="dashboard", access_level="none")
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            resource_id=granted["id"],
            access_level="viewer",
            organization_member=OrganizationMembership.objects.get(user=member),
        )
        self.client.force_login(member)

        assert [row["title"] for row in self.client.get(self._url()).json()["results"]] == ["Granted"]
        assert self.client.get(self._url(granted["uid"])).status_code == status.HTTP_200_OK

    def test_a_v1_dashboard_copies_into_a_board_without_insights_the_member_may_not_view(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Growth")
        query = {
            "kind": "InsightVizNode",
            "source": {"kind": "TrendsQuery", "series": [], "trendsFilter": {"display": "ActionsBar"}},
        }
        shown = Insight.objects.create(team=self.team, name="Signups", query=query)
        hidden = Insight.objects.create(team=self.team, name="Revenue", query=query)
        DashboardTile.objects.create(
            dashboard=dashboard, insight=shown, layouts={"sm": {"x": 6, "y": 0, "w": 6, "h": 5}}
        )
        DashboardTile.objects.create(
            dashboard=dashboard, insight=hidden, layouts={"sm": {"x": 0, "y": 0, "w": 6, "h": 5}}
        )
        DashboardTile.objects.create(dashboard=dashboard, text=Text.objects.create(team=self.team, body="# Notes"))
        button = ButtonTile.objects.create(team=self.team, url="/insights", text="Go")
        DashboardTile.objects.create(dashboard=dashboard, button_tile=button)
        member = self._member(is_staff=True)
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            resource_id=str(dashboard.id),
            access_level="manager",
            organization_member=OrganizationMembership.objects.get(user=member),
        )
        AccessControl.objects.create(
            team=self.team, resource="insight", resource_id=str(hidden.id), access_level="none"
        )
        self.client.force_login(member)

        response = self.client.post(self._url() + "from_dashboard/", {"dashboard_id": dashboard.id}, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["skipped_tiles"] == 1
        spec = response.json()["board"]["spec"]
        assert spec["title"] == "Growth"
        chart, text, link = spec["tabs"][0]["tiles"]
        assert chart["place"] == {"x": 12, "y": 0, "w": 12, "h": 22}
        assert chart["panel"] == {
            "type": "chart",
            "title": "Signups",
            "config": {"query": {"language": "query", "query": query}, "viz": {"type": "bar"}},
        }
        assert text["panel"] == {
            "type": "markdown",
            "title": "Notes",
            "config": {"text": ""},
            "appearance": {"backgroundColor": "transparent", "border": False},
        }
        assert text["place"]["y"] >= chart["place"]["h"]
        assert link["panel"] == {
            "type": "markdown",
            "config": {"text": "[Go](</insights>)"},
            "appearance": {"backgroundColor": "transparent", "border": False},
        }

    @parameterized.expand([("tabs", ["Overview", "Revenue"]), ("sections", ["Overview"])])
    def test_v1_tile_groups_copy_as_tabs_or_sections(self, group_display: str, tab_titles: list[str]) -> None:
        dashboard = Dashboard.objects.create(
            team=self.team,
            created_by=self.user,
            name="Grouped",
            customization={
                "group_display": group_display,
                "groups": {"a": {"title": "Overview"}, "b": {"title": "Revenue"}},
            },
        )
        for group_key, y, body in [("a", 0, "first"), ("b", 10, "second")]:
            text = Text.objects.create(team=self.team, body=body)
            DashboardTile.objects.create(
                dashboard=dashboard, text=text, group_key=group_key, layouts={"sm": {"x": 0, "y": y, "w": 6, "h": 2}}
            )

        self.user.is_staff = True
        self.user.save()
        spec = self.client.post(self._url() + "from_dashboard/", {"dashboard_id": dashboard.id}, format="json").json()[
            "board"
        ]["spec"]

        assert [tab["title"] for tab in spec["tabs"]] == tab_titles
        if group_display == "tabs":
            assert [tab["tiles"][0]["place"]["y"] for tab in spec["tabs"]] == [0, 0]
        else:
            sections = spec["tabs"][0]["tiles"]
            assert [(tile["panel"]["type"], tile["panel"]["title"]) for tile in sections] == [
                ("section", "Overview"),
                ("section", "Revenue"),
            ]
            assert sections[1]["panel"]["tiles"][0]["panel"]["config"] == {"text": "second"}

    @parameterized.expand(
        [
            ("relative", {"date_from": "-30d"}, {"from": "now-30d", "to": "now"}),
            ("months", {"date_from": "-3m", "date_to": "-1m"}, {"from": "now-3M", "to": "now-1M"}),
            ("fixed", {"date_from": "2026-01-01", "date_to": "2026-02-01"}, {"from": "2026-01-01", "to": "2026-02-01"}),
        ]
    )
    def test_a_v1_date_range_copies_as_the_board_time(
        self, _name: str, filters: dict[str, Any], time: dict[str, str]
    ) -> None:
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="Dated", filters=filters)
        self.user.is_staff = True
        self.user.save()

        response = self.client.post(self._url() + "from_dashboard/", {"dashboard_id": dashboard.id}, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["board"]["spec"]["time"] == time

    @parameterized.expand(
        [
            ("dashboard variables", {"variables": {"v": {"code_name": "v"}}}, None),
            ("property filters", {"filters": {"properties": [{"key": "$browser", "value": "Chrome"}]}}, None),
            ("a date range v2 cannot express", {"filters": {"date_from": "mStart"}}, None),
            (
                "insight variables",
                {},
                {
                    "kind": "DataVisualizationNode",
                    "source": {"kind": "HogQLQuery", "query": "select 1", "variables": {"v": {}}},
                },
            ),
            ("an insight without a query", {}, {}),
            (
                "a world map",
                {},
                {
                    "kind": "InsightVizNode",
                    "source": {"kind": "TrendsQuery", "series": [], "trendsFilter": {"display": "WorldMap"}},
                },
            ),
            ("a text card with an image", {}, None, "![](https://example.com/a.png)"),
            ("a button that runs script", {}, None, None, "javascript:alert(1)"),
        ]
    )
    def test_a_dashboard_with_something_boards_cannot_show_is_refused(
        self,
        _name: str,
        dashboard_fields: dict[str, Any],
        insight_query: dict[str, Any] | None,
        text_body: str | None = None,
        button_url: str | None = None,
    ) -> None:
        dashboard = Dashboard.objects.create(
            team=self.team, created_by=self.user, name="Unsupported", **dashboard_fields
        )
        if insight_query is not None:
            insight = Insight.objects.create(team=self.team, name="Q", query=insight_query or None)
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        if text_body is not None:
            DashboardTile.objects.create(dashboard=dashboard, text=Text.objects.create(team=self.team, body=text_body))
        if button_url is not None:
            button = ButtonTile.objects.create(team=self.team, url=button_url, text="Go")
            DashboardTile.objects.create(dashboard=dashboard, button_tile=button)
        self.user.is_staff = True
        self.user.save()

        response = self.client.post(self._url() + "from_dashboard/", {"dashboard_id": dashboard.id}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not DashboardV2Board.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            ("none", True, status.HTTP_404_NOT_FOUND),
            ("editor", True, status.HTTP_403_FORBIDDEN),
            ("manager", False, status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_only_a_staff_dashboard_manager_may_copy_it(
        self, access_level: str, is_staff: bool, expected_status: int
    ) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Private")
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=str(dashboard.id), access_level=access_level
        )
        self.client.force_login(self._member(is_staff=is_staff))

        response = self.client.post(self._url() + "from_dashboard/", {"dashboard_id": dashboard.id}, format="json")

        assert response.status_code == expected_status
        assert not DashboardV2Board.objects.for_team(self.team.id).exists()

    def test_endpoints_are_not_found_without_the_flag(self) -> None:
        uid = self._create(_board()).json()["uid"]
        self.flag_on = False

        assert self.client.get(self._url()).status_code == status.HTTP_404_NOT_FOUND
        assert self.client.get(self._url(uid)).status_code == status.HTTP_404_NOT_FOUND
        assert self._create(_board()).status_code == status.HTTP_404_NOT_FOUND
