from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.facade.object_names import resolve_object_names
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.board_specs.backend.facade.contracts import CURRENT_SCHEMA_VERSION, MAX_BOARD_SPEC_BYTES
from products.dashboards.backend.facade import api
from products.dashboards.backend.facade.enums import BoardManagedBy
from products.dashboards.backend.models.dashboard_v2_board import DashboardV2Board, DashboardV2BoardVersion
from products.dashboards.backend.v2.panel_access import PanelAccessRule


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

        undeleted = self.client.post(f"{self._url(uid)}undelete/")
        assert undeleted.status_code == status.HTTP_200_OK, undeleted.json()
        assert self.client.get(self._url(uid)).json()["title"] == "Renamed"
        assert self.client.post(f"{self._url(uid)}undelete/").status_code == status.HTTP_404_NOT_FOUND

    def test_create_update_and_delete_are_in_the_activity_log(self) -> None:
        uid = self._create(_board("First")).json()["uid"]
        self.client.put(self._url(uid), {"spec": _board("Second")}, format="json")
        self.client.delete(self._url(uid))

        rows = ActivityLog.objects.filter(team_id=self.team.pk, scope="Dashboard").order_by("created_at")
        assert [row.activity for row in rows] == ["created", "updated", "deleted"]
        updated = rows[1].detail
        assert updated is not None
        renamed = {change["field"]: change for change in updated["changes"]}
        assert "spec" not in renamed
        assert (renamed["name"]["before"], renamed["name"]["after"]) == ("First", "Second")
        assert (updated["type"], updated["short_id"]) == ("dashboard_v2", uid)
        assert rows[2].user == self.user

    def test_list_shows_the_owner_and_when_the_requesting_user_last_viewed_each_board(self) -> None:
        self._create(_board())
        listed = self.client.get(self._url()).json()["results"][0]
        assert listed["created_by"]["email"] == self.user.email
        assert listed["last_viewed_at"] is None

        self.client.post(
            f"/api/projects/{self.team.pk}/file_system/log_view/",
            {"type": "dashboard_v2", "ref": listed["id"], "viewed_at": "2026-12-01T10:00:00Z"},
        )

        assert self.client.get(self._url()).json()["results"][0]["last_viewed_at"] == "2026-12-01T10:00:00Z"
        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        self.client.force_login(other)
        assert self.client.get(self._url()).json()["results"][0]["last_viewed_at"] is None

    def test_list_filters_and_orders_in_the_database(self) -> None:
        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        ids = {title: self._create(_board(title)).json()["id"] for title in ("Alpha revenue", "Beta", "Gamma revenue")}
        DashboardV2Board.objects.for_team(self.team.pk).filter(title="Beta").update(created_by=other)
        self.client.post(
            f"/api/projects/{self.team.pk}/file_system/log_view/",
            {"type": "dashboard_v2", "ref": ids["Gamma revenue"], "viewed_at": "2026-12-01T10:00:00Z"},
        )

        def titles(**params: Any) -> list[str]:
            response = self.client.get(self._url(), params)
            assert response.status_code == status.HTTP_200_OK, response.json()
            return [row["title"] for row in response.json()["results"]]

        assert titles(search="REVENUE", order="title") == ["Alpha revenue", "Gamma revenue"]
        assert titles(created_by=str(other.uuid)) == ["Beta"]
        assert len(titles(created_by=f"{other.uuid},{self.user.uuid}")) == 3
        assert titles(order="-title", limit=1, offset=1) == ["Beta"]
        # Unviewed boards sort last in both directions.
        assert titles(order="-last_viewed_at")[0] == "Gamma revenue"
        assert titles(order="last_viewed_at")[0] == "Gamma revenue"
        assert self.client.get(self._url(), {"order": "nope"}).status_code == status.HTTP_400_BAD_REQUEST

    def test_list_query_count_does_not_grow_with_rows_or_creators(self) -> None:
        self._create(_board("Mine"))
        # Warm per-request caches so both captures measure the same steady state.
        self.client.get(self._url())
        with CaptureQueriesContext(connection) as one_row:
            self.client.get(self._url())

        for index in range(3):
            creator = User.objects.create_and_join(self.organization, f"creator{index}@example.com", None)
            self.client.force_login(creator)
            self._create(_board(f"Board {index}"))
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as four_rows:
            listed = self.client.get(self._url()).json()["results"]

        assert len(listed) == 4
        assert {row["created_by"]["email"] for row in listed} == {
            self.user.email,
            *(f"creator{index}@example.com" for index in range(3)),
        }
        assert len(four_rows.captured_queries) == len(one_row.captured_queries)

    def test_a_save_outside_a_request_is_logged(self) -> None:
        uid = self._create(_board("First")).json()["uid"]

        api.update_board(self.team.pk, uid, self.user.pk, _board("Second"), base_version=1, can_access=lambda *_: True)

        rows = ActivityLog.objects.filter(team_id=self.team.pk, scope="Dashboard", activity="updated")
        assert [row.user for row in rows] == [self.user]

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

    def _member(self) -> User:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "member@posthog.com", "password")
        OrganizationMembership.objects.filter(user=member).update(level=OrganizationMembership.Level.MEMBER)
        return member

    def test_an_object_rule_of_none_hides_a_board_from_other_members(self) -> None:
        shown = self._create(_board("Shown")).json()
        hidden = self._create(_board("Hidden")).json()
        member = self._member()
        ruled = self.client.put(f"{self._url(hidden['uid'])}access_controls/", {"access_level": "none"}, format="json")
        assert ruled.status_code == status.HTTP_200_OK, ruled.json()
        assert AccessControl.objects.filter(resource="dashboard_v2_board", resource_id=hidden["id"]).exists()
        self.client.force_login(member)

        assert [row["uid"] for row in self.client.get(self._url()).json()["results"]] == [shown["uid"]]
        assert self.client.get(self._url(hidden["uid"])).status_code in (403, 404)
        patched = self.client.put(self._url(hidden["uid"]), {"spec": _board("x")}, format="json")
        assert patched.status_code in (403, 404)
        # Classic dashboard filters compare integer ids, so a board rule must not reach them.
        classic = self.client.get(f"/api/projects/{self.team.pk}/dashboards/")
        assert classic.status_code == status.HTTP_200_OK, classic.json()
        activity = self.client.get(f"/api/projects/{self.team.id}/activity_log/?scope=Dashboard").json()["results"]
        assert {row["detail"]["name"] for row in activity} == {"Shown"}
        rules = self.client.get(f"/api/projects/{self.team.id}/access_control_default_objects")
        assert rules.status_code == status.HTTP_200_OK, rules.json()
        assert rules.json()["results"] == []

        admin = User.objects.create_and_join(self.organization, "admin@posthog.com", "password")
        OrganizationMembership.objects.filter(user=admin).update(level=OrganizationMembership.Level.ADMIN)
        self.client.force_login(admin)
        assert {row["uid"] for row in self.client.get(self._url()).json()["results"]} == {shown["uid"], hidden["uid"]}

    def test_without_dashboard_access_a_member_sees_only_granted_and_own_boards(self) -> None:
        granted = self._create(_board("Granted")).json()
        editable = self._create(_board("Editable")).json()
        self._create(_board("Not granted"))
        member = self._member()
        membership = OrganizationMembership.objects.get(user=member)
        AccessControl.objects.create(team=self.team, resource="dashboard", access_level="none")
        for board, level in ((granted, "viewer"), (editable, "editor")):
            AccessControl.objects.create(
                team=self.team,
                resource="dashboard_v2_board",
                resource_id=board["id"],
                access_level=level,
                organization_member=membership,
            )
        self.client.force_login(member)

        listed = self.client.get(self._url()).json()["results"]
        assert sorted((row["title"], row["user_access_level"]) for row in listed) == [
            ("Editable", "editor"),
            ("Granted", "viewer"),
        ]
        assert self.client.get(self._url(granted["uid"])).json()["user_access_level"] == "viewer"
        # The boards scene opens on this, so a board grant alone must count as access.
        assert (
            UserAccessControl(user=member, team=self.team).effective_access_level_for_resource("dashboard_v2_board")
            == "viewer"
        )
        # Central access settings name the rule's board, which they need to edit or remove it.
        assert (
            resolve_object_names("dashboard_v2_board", [granted["id"]], self.team.id)[granted["id"]].name == "Granted"
        )

    def test_access_settings_name_no_board_outside_the_preview(self) -> None:
        board = self._create(_board("Roadmap")).json()
        self.client.force_login(self._member())
        search = f"/api/projects/{self.team.pk}/access_control_object_search?resource=dashboard_v2_board&search=road"

        assert [row["id"] for row in self.client.get(search).json()["results"]] == [board["id"]]
        self.flag_on = False
        res = self.client.get(search)
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json()["results"] == []

    def test_a_board_viewer_cannot_raise_their_own_access_through_central_settings(self) -> None:
        board = self._create(_board("Shared")).json()
        member = self._member()
        membership = OrganizationMembership.objects.get(user=member)
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard_v2_board",
            resource_id=board["id"],
            access_level="viewer",
            organization_member=membership,
        )
        self.client.force_login(member)

        res = self.client.put(
            f"/api/projects/{self.team.pk}/access_control_object_rules",
            {
                "resource": "dashboard_v2_board",
                "resource_id": board["id"],
                "access_level": "manager",
                "organization_member": str(membership.id),
            },
            format="json",
        )

        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()
        assert not AccessControl.objects.filter(resource_id=board["id"], access_level="manager").exists()

    @patch(
        "products.dashboards.backend.v2.panel_access.PANEL_ACCESS_RULES",
        (
            PanelAccessRule(
                resource="logs",
                panel_types=frozenset({"gated"}),
                query_kinds=frozenset({"GatedQuery"}),
                languages=frozenset({"logql"}),
            ),
            PanelAccessRule(
                resource="error_tracking", panel_types=frozenset(), query_kinds=frozenset({"OtherProjectQuery"})
            ),
            PanelAccessRule(resource="error_tracking", panel_types=frozenset({"allowed"}), query_kinds=frozenset()),
        ),
    )
    def test_saving_a_gated_panel_needs_product_access(self) -> None:
        gated = {"type": "gated", "config": {"query": {"kind": "GatedQuery"}}}
        tile = {"id": "rec", "place": {"x": 0, "y": 0, "w": 6, "h": 10}, "panel": gated}
        board = self._create(_board(tabs=[{"id": "main", "title": "Main", "tiles": [tile]}])).json()
        member = self._member()
        AccessControl.objects.create(team=self.team, resource="logs", access_level="none")
        self.client.force_login(member)

        added = self._create(_board(tabs=[{"id": "main", "title": "Main", "tiles": [tile]}]))
        changed_tile = {**tile, "panel": {**gated, "config": {"query": {"kind": "GatedQuery", "limit": 50}}}}
        changed = self.client.put(
            self._url(board["uid"]),
            {"spec": {**board["spec"], "tabs": [{"id": "main", "title": "Main", "tiles": [changed_tile]}]}},
            format="json",
        )
        copy_tab = {"id": "copy", "title": "Copy", "tiles": [tile]}
        duplicated = self.client.put(
            self._url(board["uid"]),
            {"spec": {**board["spec"], "tabs": [*board["spec"]["tabs"], copy_tab]}},
            format="json",
        )
        renamed = self.client.put(
            self._url(board["uid"]), {"spec": {**board["spec"], "title": "Renamed"}}, format="json"
        )
        shared = self._create(
            {
                **_board(tabs=[{"id": "main", "title": "Main", "tiles": [{**tile, "panel": {"ref": "p1"}}]}]),
                "panels": {"p1": gated},
            }
        )
        masked_ref = self._create(
            {
                **_board(
                    tabs=[{"id": "main", "title": "Main", "tiles": [{**tile, "panel": {"type": "text", "ref": "p1"}}]}]
                ),
                "panels": {"p1": {"ref": "p2"}, "p2": gated},
            }
        )
        odd_ref = self._create(
            _board(tabs=[{"id": "main", "title": "Main", "tiles": [{**tile, "panel": {"ref": []}}]}])
        )
        renamed_type = self._create(
            _board(tabs=[{"id": "main", "title": "Main", "tiles": [{**tile, "panel": {**gated, "type": "query"}}]}])
        )
        two_products = self._create(
            _board(tabs=[{"id": "main", "title": "Main", "tiles": [{**tile, "panel": {**gated, "type": "allowed"}}]}])
        )
        native = self._create(
            _board(
                tabs=[
                    {
                        "id": "main",
                        "title": "Main",
                        "tiles": [{**tile, "panel": {"type": "chart", "config": {"targets": [{"language": "logql"}]}}}],
                    }
                ]
            )
        )
        other_project = Team.objects.create(organization=self.organization)
        AccessControl.objects.create(team=other_project, resource="error_tracking", access_level="none")
        other_query = {"kind": "OtherProjectQuery"}
        own_target = {"type": "chart", "config": {"targets": [{"query": other_query}]}}
        cross_target = {"type": "chart", "config": {"targets": [{"query": other_query, "project": other_project.pk}]}}
        own_project_target = self._create(
            _board(tabs=[{"id": "main", "title": "Main", "tiles": [{**tile, "panel": own_target}]}])
        )
        cross_project_target = self._create(
            _board(tabs=[{"id": "main", "title": "Main", "tiles": [{**tile, "panel": cross_target}]}])
        )
        odd_type = self._create(
            _board(tabs=[{"id": "main", "title": "Main", "tiles": [{**tile, "panel": {"type": []}}]}])
        )

        assert added.status_code == status.HTTP_403_FORBIDDEN
        assert changed.status_code == status.HTTP_403_FORBIDDEN
        assert duplicated.status_code == status.HTTP_403_FORBIDDEN
        assert renamed.status_code == status.HTTP_200_OK
        assert shared.status_code == status.HTTP_403_FORBIDDEN
        assert masked_ref.status_code == status.HTTP_403_FORBIDDEN
        assert odd_ref.status_code == status.HTTP_201_CREATED
        assert renamed_type.status_code == status.HTTP_403_FORBIDDEN
        assert two_products.status_code == status.HTTP_403_FORBIDDEN
        assert native.status_code == status.HTTP_403_FORBIDDEN
        assert own_project_target.status_code == status.HTTP_201_CREATED
        assert cross_project_target.status_code == status.HTTP_403_FORBIDDEN
        assert odd_type.status_code == status.HTTP_201_CREATED

    def test_endpoints_are_not_found_without_the_flag(self) -> None:
        uid = self._create(_board()).json()["uid"]
        self.flag_on = False

        assert self.client.get(self._url()).status_code == status.HTTP_404_NOT_FOUND
        assert self.client.get(self._url(uid)).status_code == status.HTTP_404_NOT_FOUND
        assert self._create(_board()).status_code == status.HTTP_404_NOT_FOUND
