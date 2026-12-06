from typing import Any
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest

from django.apps import apps
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from asgiref.sync import async_to_sync
from parameterized import parameterized
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.models import OAuthApplication, OrganizationMembership, Team, User
from posthog.models.file_system.file_system import FileSystem
from posthog.temporal.oauth import (
    ARRAY_APP_CLIENT_ID_DEV,
    ARRAY_APP_CLIENT_ID_EU,
    ARRAY_APP_CLIENT_ID_US,
    create_oauth_access_token_for_user,
)

from products.access_control.backend.facade.testing import create_access_control
from products.notebooks.backend.facade import api as notebooks
from products.notebooks.backend.facade.content import build_markdown_notebook_content
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.constants import FIRST_SPACE_SCOUT
from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalScoutRun
from products.signals.backend.presentation.space_serializers import (
    ScoutSpaceSetupSerializer,
    ScoutSpaceUpdateSerializer,
)
from products.signals.backend.presentation.spaces import SpaceConflictErrorSerializer, space_errors
from products.signals.backend.spaces import logic
from products.signals.backend.spaces.contracts import ContextConflict, GoalDraft, SpecConflict, VersionConflict
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceGoal, SignalSpaceReport, SignalSpaceSpec


def _report(team: Team, **kwargs: Any) -> SignalReport:
    return SignalReport.objects.create(
        team=team,
        status=kwargs.pop("status", SignalReport.Status.READY),
        title=kwargs.pop("title", "A report"),
        **kwargs,
    )


def _scout(team: Team, skill_name: str = "signals-scout-general") -> SignalScoutConfig:
    return SignalScoutConfig.all_teams.create(team=team, skill_name=skill_name)


@frozen
class _FileRow:
    path: str
    kind: str


def _paths(team: Team) -> set[_FileRow]:
    return {
        _FileRow(path=path, kind=kind)
        for path, kind in FileSystem.objects.filter(team=team).values_list("path", "type")
    }


_GOAL_DRAFT = {"text": "Fewer failed payments"}
_SCOUT_DRAFT = {"display_name": "Checkout watcher", "instructions": "Watch the checkout funnel."}


def _setup_body(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "Checkout",
        "description": "",
        "goals": [_GOAL_DRAFT],
        "context_markdown": "# Checkout",
        **overrides,
    }


class SpacesAPITestCase(APIBaseTest):
    def _url(self, *parts: object) -> str:
        return "/".join([f"/api/projects/{self.team.id}/signals/spaces", *(str(part) for part in parts)]) + "/"

    def _create_space(self, name: str = "Checkout", **body: Any) -> dict[str, Any]:
        response = self.client.post(self._url(), {"name": name, **body}, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _space_row(self, space_id: str) -> SignalSpace:
        return SignalSpace.all_teams.get(pk=space_id)

    def _other_team(self) -> Team:
        return Team.objects.create(organization=self.organization, name="Another project")

    def _other_space(self, team: Team, name: str = "Elsewhere") -> SignalSpace:
        return logic.create_space(team=team, user=self.user, name=name)

    def _become_a_member_under_access_control(self) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.ACCESS_CONTROL, "key": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

    def _in_progress_run(
        self, team: Team, skill_name: str = "signals-scout-general", *, space: SignalSpace | None = None
    ) -> SignalScoutRun:
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(
            team=team,
            title="scout run",
            description="scout run",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
            created_by=self.user if space else None,
        )
        task_run = TaskRun.objects.create(task=task, team=team, status=TaskRun.Status.IN_PROGRESS)
        scout = SignalScoutConfig.all_teams.create(team=team, skill_name=skill_name, space=space)
        return SignalScoutRun.all_teams.create(
            team=team,
            task_run=task_run,
            scout_config=scout,
            skill_name=skill_name,
            skill_version=1,
            metadata={"space_id": str(space.pk)} if space else {},
        )

    def _authenticate_as_scout(self, sandbox_task_id: UUID | None = None) -> None:
        for client_id in (ARRAY_APP_CLIENT_ID_DEV, ARRAY_APP_CLIENT_ID_US, ARRAY_APP_CLIENT_ID_EU):
            OAuthApplication.objects.get_or_create(
                client_id=client_id,
                defaults={
                    "name": "Scout test app",
                    "client_type": OAuthApplication.CLIENT_PUBLIC,
                    "authorization_grant_type": OAuthApplication.GRANT_AUTHORIZATION_CODE,
                    "redirect_uris": "https://app.example.com/callback",
                    "algorithm": "RS256",
                },
            )
        token = create_oauth_access_token_for_user(
            self.user,
            self.team.id,
            scopes="signals_scout",
            include_internal_scopes=True,
            sandbox_task_id=sandbox_task_id,
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")


class TestSpaceLifecycle(SpacesAPITestCase):
    def test_create_files_the_context_notebook_in_the_new_collection(self) -> None:
        space = self._create_space("Checkout", description="Everything between cart and receipt")

        collection = FileSystem.objects.get(pk=space["collection_id"])
        notebook_file = FileSystem.objects.get(team=self.team, type="notebook", path__startswith="Checkout/")
        assert (collection.path, collection.type, collection.depth) == ("Checkout", "folder", 1)
        assert (space["name"], space["collection_path"], space["description"]) == (
            "Checkout",
            "Checkout",
            "Everything between cart and receipt",
        )
        assert space["context_notebook_short_id"] == notebook_file.ref
        assert space["counts"] == {"open_reports": 0, "scouts": 0, "open_specs": 0}

    def test_create_without_notebook_edit_access_is_refused_and_leaves_nothing(self) -> None:
        self._become_a_member_under_access_control()
        create_access_control(team_id=self.team.id, resource="notebook", access_level="viewer")

        response = self.client.post(self._url(), {"name": "Checkout"}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not SignalSpace.all_teams.filter(team=self.team).exists()
        assert _paths(self.team) == set()
        assert not apps.get_model("notebooks", "Notebook").objects.filter(team=self.team).exists()

    def test_rename_moves_the_collection_and_its_files(self) -> None:
        space = self._create_space("Checkout")

        response = self.client.patch(self._url(space["id"]), {"name": "Payments"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert (response.json()["name"], response.json()["collection_path"]) == ("Payments", "Payments")
        assert {row.path for row in _paths(self.team)} == {"Payments", "Payments/Checkout context"}

    def test_rename_leaves_the_files_the_person_cannot_see_at_the_old_path(self) -> None:
        space = self._create_space("Checkout")
        FileSystem.objects.create(team=self.team, path="Checkout/Hidden", depth=2, type="dashboard", ref="901")
        FileSystem.objects.create(team=self.team, path="Checkout/Shown", depth=2, type="dashboard", ref="902")
        self._become_a_member_under_access_control()
        create_access_control(team_id=self.team.id, resource="dashboard", resource_id="901", access_level="none")

        response = self.client.patch(self._url(space["id"]), {"name": "Payments"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["collection_path"] == "Payments"
        assert {row.path for row in _paths(self.team)} == {
            "Payments",
            "Payments/Checkout context",
            "Payments/Shown",
            "Checkout",
            "Checkout/Hidden",
        }

    def test_a_rename_from_a_child_environment_moves_the_canonical_teams_files(self) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team, name="Staging")
        space = self._create_space("Checkout")
        FileSystem.objects.create(team=self.team, path="Checkout/Revenue", depth=2, type="dashboard", ref="903")
        self._become_a_member_under_access_control()

        response = self.client.patch(
            f"/api/projects/{child.id}/signals/spaces/{space['id']}/", {"name": "Payments"}, format="json"
        )

        assert child.project_id != self.team.project_id
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert {row.path for row in _paths(self.team)} == {"Payments", "Payments/Checkout context", "Payments/Revenue"}

    def test_a_space_created_from_a_child_environment_sits_on_a_folder_of_the_canonical_team(self) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team, name="Staging")

        response = self.client.post(f"/api/projects/{child.id}/signals/spaces/", {"name": "Checkout"}, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        collection = FileSystem.objects.get(pk=response.json()["collection_id"])
        assert (collection.team_id, collection.path) == (self.team.id, "Checkout")
        assert SignalSpace.all_teams.get(pk=response.json()["id"]).team_id == self.team.id

    def test_a_rename_keeps_a_description_written_after_the_space_was_read(self) -> None:
        space = SignalSpace.live(self.team.id).get(pk=self._create_space("Checkout")["id"])
        SignalSpace.all_teams.filter(pk=space.pk).update(description="Written meanwhile")

        logic.update_space(space, team=self.team, user=self.user, name="Payments")

        assert SignalSpace.all_teams.get(pk=space.pk).description == "Written meanwhile"

    @parameterized.expand(
        [
            ("unfiled", "Unfiled"),
            ("users", "Users"),
            ("empty", ""),
            ("blank", "   "),
            ("slash", "Web/Mobile"),
            ("backslash", "Web\\Mobile"),
        ]
    )
    def test_refuses_a_name_that_cannot_be_a_collection(self, _name: str, name: str) -> None:
        space = self._create_space("Checkout")
        before = _paths(self.team)

        created = self.client.post(self._url(), {"name": name}, format="json")
        renamed = self.client.patch(self._url(space["id"]), {"name": name}, format="json")

        assert (created.status_code, created.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "name")
        assert (renamed.status_code, renamed.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "name")
        assert _paths(self.team) == before
        assert SignalSpace.all_teams.filter(team=self.team).count() == 1

    @parameterized.expand([("create",), ("rename",)])
    def test_a_taken_name_is_a_conflict_that_merges_nothing(self, operation: str) -> None:
        taken = FileSystem.objects.create(team=self.team, path="Payments", depth=1, type="folder")
        FileSystem.objects.create(team=self.team, path="Payments/Revenue", depth=2, type="dashboard", ref="1")
        space = self._create_space("Checkout")
        before = _paths(self.team)

        if operation == "create":
            response = self.client.post(self._url(), {"name": "Payments"}, format="json")
        else:
            response = self.client.patch(self._url(space["id"]), {"name": "Payments"}, format="json")

        assert (response.status_code, response.json()["code"]) == (status.HTTP_409_CONFLICT, "folder_exists")
        assert _paths(self.team) == before
        assert FileSystem.objects.filter(pk=taken.pk).exists()
        assert [row.collection_id for row in SignalSpace.all_teams.filter(team=self.team)] == [
            FileSystem.objects.get(team=self.team, path="Checkout").pk
        ]

    def test_adopting_a_collection_keeps_its_files_and_adds_the_context_notebook(self) -> None:
        folder = FileSystem.objects.create(team=self.team, path="Website", depth=1, type="folder")
        FileSystem.objects.create(team=self.team, path="Website/Traffic", depth=2, type="dashboard", ref="7")

        response = self.client.post(self._url(), {"collection_id": str(folder.id)}, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert (response.json()["name"], response.json()["collection_id"]) == ("Website", str(folder.id))
        assert {row.path for row in _paths(self.team)} == {"Website", "Website/Traffic", "Website/Website context"}

    @parameterized.expand(
        [
            ("not_a_folder",),
            ("not_top_level",),
            ("another_team",),
            ("already_a_space",),
            ("reserved",),
            ("reserved_with_spaces",),
            ("escaped_slash",),
            ("owned_by_a_sibling_environment",),
            ("unknown",),
        ]
    )
    def test_refuses_to_adopt(self, case: str) -> None:
        if case == "not_a_folder":
            collection_id = FileSystem.objects.create(team=self.team, path="Website", depth=1, type="dashboard").pk
        elif case == "not_top_level":
            FileSystem.objects.create(team=self.team, path="Website", depth=1, type="folder")
            collection_id = FileSystem.objects.create(team=self.team, path="Website/Docs", depth=2, type="folder").pk
        elif case == "another_team":
            collection_id = FileSystem.objects.create(
                team=self._other_team(), path="Website", depth=1, type="folder"
            ).pk
        elif case == "already_a_space":
            collection_id = self._create_space("Website")["collection_id"]
        elif case == "reserved":
            collection_id = FileSystem.objects.create(team=self.team, path="Unfiled", depth=1, type="folder").pk
        elif case == "reserved_with_spaces":
            collection_id = FileSystem.objects.create(team=self.team, path=" Unfiled ", depth=1, type="folder").pk
        elif case == "escaped_slash":
            collection_id = FileSystem.objects.create(team=self.team, path="Web\\/Mobile", depth=1, type="folder").pk
        elif case == "owned_by_a_sibling_environment":
            sibling = Team.objects.create(project=self.project, organization=self.organization, name="Staging")
            collection_id = FileSystem.objects.create(team=sibling, path="Website", depth=1, type="folder").pk
        else:
            collection_id = uuid4()
        spaces_before = SignalSpace.all_teams.count()

        response = self.client.post(self._url(), {"collection_id": str(collection_id)}, format="json")

        assert (response.status_code, response.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "collection_id")
        assert SignalSpace.all_teams.count() == spaces_before

    def test_deleting_a_space_leaves_the_collection_and_every_file_in_it(self) -> None:
        space = self._create_space("Checkout")
        FileSystem.objects.create(team=self.team, path="Checkout/Funnel", depth=2, type="insight", ref="abc")
        report = _report(self.team)
        scout = _scout(self.team)
        self.client.post(self._url(space["id"], "goals"), {"text": "Fewer failed payments"}, format="json")
        self.client.post(self._url(space["id"], "reports"), {"report_ids": [str(report.id)]}, format="json")
        self.client.post(self._url(space["id"], "scouts"), {"scout_ids": [str(scout.id)]}, format="json")
        notebook_id = self._space_row(space["id"]).context_notebook_id
        assert notebook_id is not None
        before = _paths(self.team)

        response = self.client.delete(self._url(space["id"]))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _paths(self.team) == before
        assert notebooks.live_notebook_short_ids(self.team.id, [notebook_id]) == {
            notebook_id: space["context_notebook_short_id"]
        }
        self._assert_space_data_gone(space["id"], report=report, scout=scout)

    @parameterized.expand([("orm",), ("file_system_api_recursive",), ("file_system_api_empty_folder",)])
    def test_deleting_the_collection_deletes_the_space_and_detaches_its_scouts(self, how: str) -> None:
        space = self._create_space("Checkout")
        report = _report(self.team)
        scout = _scout(self.team)
        self.client.post(self._url(space["id"], "goals"), {"text": "Fewer failed payments"}, format="json")
        self.client.post(self._url(space["id"], "reports"), {"report_ids": [str(report.id)]}, format="json")
        self.client.post(self._url(space["id"], "scouts"), {"scout_ids": [str(scout.id)]}, format="json")

        file_system_url = f"/api/projects/{self.team.id}/file_system"
        if how == "orm":
            FileSystem.objects.get(pk=space["collection_id"]).delete()
        elif how == "file_system_api_recursive":
            response = self.client.delete(f"{file_system_url}/{space['collection_id']}/?recursive=true")
            assert response.status_code == status.HTTP_200_OK, response.content
        else:
            notebook_file = FileSystem.objects.get(team=self.team, path="Checkout/Checkout context")
            moved = self.client.post(f"{file_system_url}/{notebook_file.id}/move/", {"new_path": "Checkout context"})
            assert moved.status_code == status.HTTP_200_OK, moved.content
            response = self.client.delete(f"{file_system_url}/{space['collection_id']}/?recursive=false")
            assert response.status_code == status.HTTP_204_NO_CONTENT, response.content

        self._assert_space_data_gone(space["id"], report=report, scout=scout)
        assert self.client.get(self._url(space["id"])).status_code == status.HTTP_404_NOT_FOUND

    def test_a_space_whose_folder_row_is_gone_is_hidden_and_pruned(self) -> None:
        space = self._create_space("Checkout")
        scout = _scout(self.team)
        self.client.post(self._url(space["id"], "scouts"), {"scout_ids": [str(scout.id)]}, format="json")
        # A raw delete skips Django's cascade, which leaves the space row behind.
        FileSystem.objects.filter(pk=space["collection_id"])._raw_delete(connection.alias)

        assert self.client.get(self._url()).json()["results"] == []
        assert self.client.get(self._url(space["id"])).status_code == status.HTTP_404_NOT_FOUND
        self._create_space("Payments")
        self._assert_space_data_gone(space["id"], report=None, scout=scout)

    def test_a_collection_moved_under_another_folder_hides_its_space_until_it_moves_back(self) -> None:
        space = self._create_space("Checkout")
        report = _report(self.team)
        self.client.post(self._url(space["id"], "goals"), {"text": "Fewer failed payments"}, format="json")
        self.client.post(self._url(space["id"], "reports"), {"report_ids": [str(report.id)]}, format="json")
        move_url = f"/api/projects/{self.team.id}/file_system/{space['collection_id']}/move/"
        report_url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/"

        moved = self.client.post(move_url, {"new_path": "Archive/Checkout"})
        hidden = (
            self.client.get(self._url(space["id"])).status_code,
            self.client.get(self._url()).json()["results"],
            self.client.get(report_url).json()["space_ids"],
        )
        restored = self.client.post(move_url, {"new_path": "Checkout"})
        shown = self.client.get(self._url(space["id"]))

        assert (moved.status_code, restored.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
        assert hidden == (status.HTTP_404_NOT_FOUND, [], [])
        assert shown.status_code == status.HTTP_200_OK
        assert [goal["text"] for goal in shown.json()["goals"]] == ["Fewer failed payments"]
        assert self.client.get(report_url).json()["space_ids"] == [space["id"]]

    def _assert_space_data_gone(self, space_id: str, *, report: SignalReport | None, scout: SignalScoutConfig) -> None:
        assert not SignalSpace.all_teams.filter(pk=space_id).exists()
        assert not SignalSpaceGoal.all_teams.filter(space_id=space_id).exists()
        assert not SignalSpaceReport.all_teams.filter(space_id=space_id).exists()
        scout.refresh_from_db()
        assert scout.space_id is None
        if report is not None:
            assert SignalReport.objects.filter(pk=report.pk).exists()


class TestSpaceDocuments(SpacesAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.space = self._create_space()
        self.specs_url = self._url(self.space["id"], "specs")

    def _create_spec(self, title: str, body: str) -> dict[str, Any]:
        response = self.client.post(self.specs_url, {"title": title, "body_markdown": body}, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _assert_notebook(self, short_id: str, title: str, markdown: str) -> None:
        stored = notebooks.get_notebook(self.team.id, short_id)
        assert stored is not None
        assert (stored.title, stored.content, stored.text_content) == (
            title,
            build_markdown_notebook_content(markdown),
            markdown,
        )

    @parameterized.expand(
        [("literal_markup", "Retry *once*", "# Retry \\*once\\*"), ("multiline", "Retry\nonce", "# ")]
    )
    def test_create_spec_preserves_first_body_heading(self, _name: str, title: str, heading: str) -> None:
        body = "## Problem\n\nCards can fail.\n"
        spec = self._create_spec(title, body)

        self._assert_notebook(spec["notebook_short_id"], title, heading + "\n\n" + body)
        read = self.client.get(self.specs_url + spec["id"] + "/").json()
        assert (read["title"], read["body_markdown"]) == (title, body)

    @parameterized.expand([("body",), ("title",), ("both",)])
    def test_edit_spec_keeps_heading_and_body_together(self, edit: str) -> None:
        title, body = "Retry once", "## Problem"
        spec = self._create_spec(title, body)
        url = self.specs_url + spec["id"] + "/"
        patch: dict[str, Any] = {}
        if edit in ("title", "both"):
            patch["title"] = title = "Retry twice"
        if edit in ("body", "both"):
            patch["base_version"] = spec["body_version"]
            patch["body_markdown"] = body = "\n# A body heading\n\n  Indented.\n"

        response = self.client.patch(url, patch, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        self._assert_notebook(spec["notebook_short_id"], title, f"# {title}\n\n{body}")
        read = self.client.get(url).json()
        assert (read["title"], read["body_markdown"]) == (title, body)
        assert read["body_version"] == spec["body_version"] + 1

    def test_repeating_title_with_state_change_preserves_body_version(self) -> None:
        spec = self._create_spec("Retry", "Initial body")
        url = self.specs_url + spec["id"] + "/"

        response = self.client.patch(url, {"title": spec["title"], "state": "ready"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        read = self.client.get(url).json()
        assert (read["state"], read["body_version"]) == ("ready", spec["body_version"])

    def test_title_change_rejects_stale_editor_autosave(self) -> None:
        spec = self._create_spec("Retry once", "Initial body")
        short_id = spec["notebook_short_id"]
        with self.captureOnCommitCallbacks(execute=True):
            renamed = self.client.patch(self.specs_url + spec["id"] + "/", {"title": "Retry twice"}, format="json")
        assert renamed.status_code == status.HTTP_200_OK, renamed.json()

        stale_markdown = "# Retry once\n\nEdited body"
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks/{short_id}/collab/markdown_save/",
            {
                "client_id": "editor",
                "version": spec["body_version"],
                "title": spec["title"],
                "content": build_markdown_notebook_content(stale_markdown),
                "text_content": stale_markdown,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert response.json()["version"] == spec["body_version"] + 1
        self._assert_notebook(short_id, "Retry twice", "# Retry twice\n\nInitial body")

    @parameterized.expand([("created",), ("recovered",)])
    def test_context_stores_title_and_exchanges_only_the_body(self, source: str) -> None:
        url = self._url(self.space["id"], "context")
        if source == "recovered":
            notebook_id = self._space_row(self.space["id"]).context_notebook_id
            assert notebook_id is not None
            notebooks.delete_notebook(self.team.id, notebook_id, user_id=self.user.pk)
        original = self.client.get(url).json()
        short_id = original["notebook_short_id"]
        self._assert_notebook(short_id, "Checkout context", "# Checkout context\n\n" + logic.CONTEXT_TEMPLATE)
        assert original["markdown"] == logic.CONTEXT_TEMPLATE
        body = "# Context section\n\n  Keep this indentation.\n"
        change = {"markdown": body, "base_version": original["version"]}

        saved = self.client.put(url, change, format="json")

        assert saved.status_code == status.HTTP_200_OK, saved.json()
        self._assert_notebook(short_id, "Checkout context", "# Checkout context\n\n" + body)
        assert saved.json()["markdown"] == self.client.get(url).json()["markdown"] == body
        assert saved.json()["version"] == original["version"] + 1
        stale = self.client.put(url, change, format="json")
        assert stale.status_code == status.HTTP_409_CONFLICT, stale.json()
        assert stale.json()["code"] == "context_conflict"
        assert stale.json()["extra"]["current_version"] == saved.json()["version"]

    @parameterized.expand([("renamed", True), ("heading_deleted", False)])
    def test_spec_read_after_a_notebook_edit(self, _name: str, has_title: bool) -> None:
        body = "## Problem\n\n# Later heading\n"
        spec = self._create_spec("Retry once", body)
        title = "Revised" if has_title else "Retry once"
        markdown = f"# {title}\n\n{body}" if has_title else body
        async_to_sync(notebooks.aupdate_notebook_content)(
            self.team.id,
            spec["notebook_short_id"],
            content=build_markdown_notebook_content(markdown),
            title=title,
            text_content=markdown,
            user=self.user,
        )

        read = self.client.get(self.specs_url + spec["id"] + "/").json()
        assert (read["title"], read["body_markdown"]) == (title, body)

    @parameterized.expand([("body", ""), ("title", ""), ("title", "# Retry \n\n")])
    def test_spec_keeps_a_leading_body_heading_after_a_notebook_edit(self, edit: str, title_row: str) -> None:
        title = "Retry"
        spec = self._create_spec(title, "")
        url = self.specs_url + spec["id"] + "/"
        body = "# Retry once more\n\nFindings.\n"
        markdown = title_row + body
        async_to_sync(notebooks.aupdate_notebook_content)(
            self.team.id,
            spec["notebook_short_id"],
            content=build_markdown_notebook_content(markdown),
            title=title,
            text_content=markdown,
            user=self.user,
        )
        read = self.client.get(url).json()
        assert read["body_markdown"] == body

        if edit == "body":
            body = read["body_markdown"] + "More findings.\n"
            patch = {"body_markdown": body, "base_version": read["body_version"]}
        else:
            title = "Retry twice"
            patch = {"title": title}
        saved = self.client.patch(url, patch, format="json")

        assert saved.status_code == status.HTTP_200_OK, saved.json()
        assert self.client.get(url).json()["body_markdown"] == body
        self._assert_notebook(spec["notebook_short_id"], title, f"# {title}\n\n{body}")

    def test_scout_reads_context_body_and_open_spec_title(self) -> None:
        spec = self._create_spec("Retry cards", "## Problem")
        run = self._in_progress_run(self.team, space=self._space_row(self.space["id"]))
        self._authenticate_as_scout(sandbox_task_id=run.task_run.task_id)

        response = self.client.get(f"/api/projects/{self.team.id}/signals/scout/space/?run_id={run.id}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["context_markdown"] == logic.CONTEXT_TEMPLATE
        assert response.json()["open_specs"] == [{"id": spec["id"], "title": "Retry cards", "state": "draft"}]


class TestSpaceList(SpacesAPITestCase):
    def _fill(self, name: str) -> dict[str, Any]:
        space = self._create_space(name)
        row = self._space_row(space["id"])
        insight = Insight.objects.create(team=self.team, name=f"{name} conversion")
        SignalSpaceGoal.all_teams.create(team=self.team, space=row, text="Convert more", insight=insight, position=0)
        open_report = _report(self.team, title=f"{name} open")
        closed_report = _report(self.team, title=f"{name} resolved", status=SignalReport.Status.RESOLVED)
        for report in (open_report, closed_report):
            SignalSpaceReport.all_teams.create(team=self.team, space=row, report=report, source="person")
        SignalScoutConfig.all_teams.filter(pk=_scout(self.team, f"signals-scout-{name.lower()}").pk).update(space=row)
        for state in (SignalSpaceSpec.State.DRAFT, SignalSpaceSpec.State.DISMISSED):
            notebook = notebooks.create_markdown_notebook_in_folder(
                self.team.id,
                title=f"{name} {state}",
                markdown="# Spec",
                folder=f"{name}/Specs",
                user_id=None,
                created_by_id=None,
            )
            SignalSpaceSpec.all_teams.create(team=self.team, space=row, notebook_id=notebook.id, state=state)
        return space

    def test_counts_come_from_queries_for_the_whole_page(self) -> None:
        self._fill("Alpha")
        self.client.get(self._url())
        with CaptureQueriesContext(connection) as one_space:
            first = self.client.get(self._url())

        for name in ("Bravo", "Charlie", "Delta", "Echo"):
            self._fill(name)
        with CaptureQueriesContext(connection) as five_spaces:
            second = self.client.get(self._url())

        assert [row["name"] for row in first.json()["results"]] == ["Alpha"]
        assert [row["name"] for row in second.json()["results"]] == ["Alpha", "Bravo", "Charlie", "Delta", "Echo"]
        assert all(
            row["counts"] == {"open_reports": 1, "scouts": 1, "open_specs": 1} for row in second.json()["results"]
        )
        assert all(row["goals"][0]["insight"]["name"].endswith("conversion") for row in second.json()["results"])
        assert len(five_spaces.captured_queries) == len(one_space.captured_queries)

    def test_open_spec_count_matches_the_spec_list(self) -> None:
        space = self._create_space("Checkout")
        row = self._space_row(space["id"])
        shown, trashed, hidden = (
            notebooks.create_markdown_notebook_in_folder(
                self.team.id, title=title, markdown="", folder="Checkout/Specs", user_id=None, created_by_id=None
            ).id
            for title in ("Shown", "Trashed", "Hidden")
        )
        for notebook_id in (shown, trashed, hidden):
            SignalSpaceSpec.all_teams.create(
                team=self.team, space=row, notebook_id=notebook_id, state=SignalSpaceSpec.State.DRAFT
            )
        notebooks.delete_notebook(self.team.id, trashed, user_id=None)
        self._become_a_member_under_access_control()
        create_access_control(team_id=self.team.id, resource="notebook", resource_id=str(hidden), access_level="none")

        counts = self.client.get(self._url(space["id"])).json()["counts"]
        specs = self.client.get(self._url(space["id"], "specs")).json()

        assert counts["open_specs"] == specs["count"] == 1


class TestSpaceIsolation(SpacesAPITestCase):
    @parameterized.expand(
        [
            ("retrieve", "get", (), None),
            ("update", "patch", (), {"description": "Taken over"}),
            ("delete", "delete", (), None),
            ("goals_list", "get", ("goals",), None),
            ("goals_create", "post", ("goals",), {"text": "Taken over"}),
            ("goal_update", "patch", ("goals", "{goal}"), {"text": "Taken over"}),
            ("goal_delete", "delete", ("goals", "{goal}"), None),
            ("reports_list", "get", ("reports",), None),
            ("reports_add", "post", ("reports",), {"report_ids": ["{own_report}"]}),
            ("report_remove", "delete", ("reports", "{report}"), None),
            ("scouts_attach", "post", ("scouts",), {"scout_ids": ["{own_scout}"]}),
            ("scout_detach", "delete", ("scouts", "{scout}"), None),
        ]
    )
    def test_another_teams_space_is_not_found(
        self, _name: str, method: str, parts: tuple[str, ...], body: dict[str, Any] | None
    ) -> None:
        other_team = self._other_team()
        other = self._other_space(other_team)
        goal = SignalSpaceGoal.all_teams.create(team=other_team, space=other, text="Theirs", position=0)
        their_report = _report(other_team)
        SignalSpaceReport.all_teams.create(team=other_team, space=other, report=their_report, source="person")
        their_scout = _scout(other_team)
        SignalScoutConfig.all_teams.filter(pk=their_scout.pk).update(space=other)
        own_report = _report(self.team)
        own_scout = _scout(self.team)
        values = {
            "goal": goal.id,
            "report": their_report.id,
            "scout": their_scout.id,
            "own_report": own_report.id,
            "own_scout": own_scout.id,
        }
        url = self._url(other.id, *(part.format(**values) for part in parts))
        payload = {
            key: [item.format(**values) for item in value] if isinstance(value, list) else value
            for key, value in (body or {}).items()
        }

        response = getattr(self.client, method)(url, payload or None, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        other.refresh_from_db()
        assert other.description == ""
        assert list(SignalSpaceGoal.all_teams.filter(space=other).values_list("text", flat=True)) == ["Theirs"]
        assert list(SignalSpaceReport.all_teams.filter(space=other).values_list("report_id", flat=True)) == [
            their_report.id
        ]
        assert list(SignalScoutConfig.all_teams.filter(space=other).values_list("id", flat=True)) == [their_scout.id]
        own_scout.refresh_from_db()
        assert own_scout.space_id is None

    def test_the_list_leaves_out_another_teams_spaces(self) -> None:
        self._other_space(self._other_team())
        own = self._create_space("Checkout")

        assert [row["id"] for row in self.client.get(self._url()).json()["results"]] == [own["id"]]

    @parameterized.expand(
        [
            ("another_teams_report", "reports", "report_ids"),
            ("another_teams_scout", "scouts", "scout_ids"),
            ("built_in_scout", "scouts", "scout_ids"),
        ]
    )
    def test_refuses_ids_that_the_space_cannot_take(self, case: str, collection: str, field: str) -> None:
        other_team = self._other_team()
        theirs: SignalReport | SignalScoutConfig
        if case == "built_in_scout":
            theirs = _scout(self.team, FIRST_SPACE_SCOUT)
        elif collection == "reports":
            theirs = _report(other_team)
        else:
            theirs = _scout(other_team)
        own = _report(self.team) if collection == "reports" else _scout(self.team)
        space = self._create_space("Checkout")

        response = self.client.post(
            self._url(space["id"], collection), {field: [str(own.id), str(theirs.id)]}, format="json"
        )

        assert (response.status_code, response.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, field)
        assert not SignalSpaceReport.all_teams.filter(space_id=space["id"]).exists()
        assert not SignalScoutConfig.all_teams.filter(space_id=space["id"]).exists()

    @parameterized.expand(
        [
            ("list_spaces", "get", (), None),
            ("get_space", "get", ("{space}",), None),
            ("get_context", "get", ("{space}", "context"), None),
            ("get_memory", "get", ("{space}", "memory"), None),
            ("get_setup", "get", ("setup",), None),
            ("list_goals", "get", ("{space}", "goals"), None),
            ("list_reports", "get", ("{space}", "reports"), None),
            ("list_specs", "get", ("{space}", "specs"), None),
            ("get_spec", "get", ("{space}", "specs", "{spec}"), None),
            ("create_space", "post", (), {"name": "Checkout"}),
            ("update_space", "patch", ("{space}",), {"description": "New"}),
            ("delete_space", "delete", ("{space}",), None),
            ("replace_context", "put", ("{space}", "context"), {"markdown": "# New", "base_version": 0}),
            ("start_setup", "post", ("setup",), {}),
            ("create_goal", "post", ("{space}", "goals"), {"text": "Grow"}),
            ("update_goal", "patch", ("{space}", "goals", "{goal}"), {"text": "Shrink"}),
            ("delete_goal", "delete", ("{space}", "goals", "{goal}"), None),
            ("add_reports", "post", ("{space}", "reports"), {"report_ids": ["{report}"]}),
            ("remove_report", "delete", ("{space}", "reports", "{filed_report}"), None),
            ("attach_scouts", "post", ("{space}", "scouts"), {"scout_ids": ["{scout}"]}),
            ("detach_scout", "delete", ("{space}", "scouts", "{attached_scout}"), None),
            ("create_spec", "post", ("{space}", "specs"), {"title": "Spec", "body_markdown": "Body"}),
            ("update_spec", "patch", ("{space}", "specs", "{spec}"), {"title": "New"}),
            ("delete_spec", "delete", ("{space}", "specs", "{spec}"), None),
        ]
    )
    def test_a_scout_token_cannot_use_the_person_facing_space_routes(
        self, _name: str, method: str, parts: tuple[str, ...], body: dict[str, Any] | None
    ) -> None:
        space = self._create_space("Payments")
        goal = self.client.post(self._url(space["id"], "goals"), {"text": "Keep"}, format="json").json()
        filed_report, attached_scout = _report(self.team, title="Filed"), _scout(self.team, "signals-scout-attached")
        self.client.post(self._url(space["id"], "reports"), {"report_ids": [str(filed_report.id)]}, format="json")
        self.client.post(self._url(space["id"], "scouts"), {"scout_ids": [str(attached_scout.id)]}, format="json")
        values = {
            "space": space["id"],
            "goal": goal["id"],
            "report": _report(self.team).id,
            "filed_report": filed_report.id,
            "scout": _scout(self.team).id,
            "attached_scout": attached_scout.id,
            "spec": uuid4(),
        }
        payload = {
            key: [item.format(**values) for item in value] if isinstance(value, list) else value
            for key, value in (body or {}).items()
        }
        self._authenticate_as_scout()

        response = getattr(self.client, method)(
            self._url(*(part.format(**values) for part in parts)), payload or None, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "`scout/space/`" in response.json()["detail"]
        assert list(SignalSpace.all_teams.values_list("id", "description")) == [(self._space_row(space["id"]).pk, "")]
        assert list(SignalSpaceGoal.all_teams.values_list("text", flat=True)) == ["Keep"]
        assert list(SignalSpaceReport.all_teams.values_list("report_id", flat=True)) == [filed_report.id]
        assert list(SignalScoutConfig.all_teams.filter(space__isnull=False).values_list("id", flat=True)) == [
            attached_scout.id
        ]

    @parameterized.expand(
        [
            ("create_space", "post", (), {"name": "Checkout"}),
            ("update_space", "patch", ("{space}",), {"description": "New"}),
            ("delete_space", "delete", ("{space}",), None),
            ("create_goal", "post", ("{space}", "goals"), {"text": "Grow"}),
            ("add_reports", "post", ("{space}", "reports"), {"report_ids": ["{report}"]}),
            ("attach_scouts", "post", ("{space}", "scouts"), {"scout_ids": ["{scout}"]}),
        ]
    )
    def test_a_key_without_inbox_write_cannot_write(
        self, _name: str, method: str, parts: tuple[str, ...], body: dict[str, Any] | None
    ) -> None:
        space = self._create_space("Payments")
        values = {"space": space["id"], "report": _report(self.team).id, "scout": _scout(self.team).id}
        key = self.create_personal_api_key_with_scopes(["inbox:read"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
        payload = {
            key_: [item.format(**values) for item in value] if isinstance(value, list) else value
            for key_, value in (body or {}).items()
        }

        read = self.client.get(self._url(space["id"]))
        response = getattr(self.client, method)(
            self._url(*(part.format(**values) for part in parts)), payload or None, format="json"
        )

        assert read.status_code == status.HTTP_200_OK
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert SignalSpace.all_teams.filter(team=self.team).count() == 1
        assert self._space_row(space["id"]).description == ""
        assert not SignalSpaceGoal.all_teams.exists()
        assert not SignalSpaceReport.all_teams.exists()
        assert not SignalScoutConfig.all_teams.filter(space__isnull=False).exists()


class TestSpaceGoals(SpacesAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.space = self._create_space("Checkout")

    def _goals_url(self, *parts: object) -> str:
        return self._url(self.space["id"], "goals", *parts)

    def _add(self, text: str, **body: Any) -> dict[str, Any]:
        response = self.client.post(self._goals_url(), {"text": text, **body}, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _texts_by_position(self) -> list[tuple[int, str]]:
        return [(goal["position"], goal["text"]) for goal in self.client.get(self._goals_url()).json()]

    @parameterized.expand(
        [
            ("to_the_front", "C", {"position": 0}, ["C", "A", "B"]),
            ("to_the_middle", "A", {"position": 1}, ["B", "A", "C"]),
            ("past_the_end_is_clamped", "A", {"position": 99}, ["B", "C", "A"]),
        ]
    )
    def test_moving_a_goal_keeps_positions_dense(
        self, _name: str, moved: str, body: dict[str, Any], expected: list[str]
    ) -> None:
        goals = {text: self._add(text) for text in ("A", "B", "C")}

        response = self.client.patch(self._goals_url(goals[moved]["id"]), body, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._texts_by_position() == list(enumerate(expected))

    def test_inserting_and_deleting_keep_positions_dense(self) -> None:
        first = self._add("A")
        self._add("C")
        self._add("B", position=1)

        deleted = self.client.delete(self._goals_url(first["id"]))

        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        assert self._texts_by_position() == [(0, "B"), (1, "C")]

    def test_a_space_holds_at_most_ten_goals(self) -> None:
        for i in range(10):
            self._add(f"Goal {i}")

        response = self.client.post(self._goals_url(), {"text": "One too many"}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert SignalSpaceGoal.all_teams.filter(space_id=self.space["id"]).count() == 10

    @parameterized.expand(
        [
            ("empty", "", status.HTTP_400_BAD_REQUEST),
            ("too_long", "x" * 501, status.HTTP_400_BAD_REQUEST),
            ("longest", "x" * 500, None),
        ]
    )
    def test_goal_text_length(self, _name: str, text: str, refused: int | None) -> None:
        goal = self._add("Before")

        created = self.client.post(self._goals_url(), {"text": text}, format="json")
        updated = self.client.patch(self._goals_url(goal["id"]), {"text": text}, format="json")

        if refused:
            assert (created.status_code, updated.status_code) == (refused, refused)
            assert list(SignalSpaceGoal.all_teams.values_list("text", flat=True)) == ["Before"]
        else:
            assert (created.status_code, updated.status_code) == (status.HTTP_201_CREATED, status.HTTP_200_OK)

    def test_null_clears_the_insight(self) -> None:
        insight = Insight.objects.create(team=self.team, name="Checkout conversion")
        goal = self._add("Convert more", insight_short_id=insight.short_id)

        response = self.client.patch(self._goals_url(goal["id"]), {"insight_short_id": None}, format="json")

        assert goal["insight"]["short_id"] == insight.short_id
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["insight"] is None
        assert SignalSpaceGoal.all_teams.get(pk=goal["id"]).insight_id is None

    @parameterized.expand([("another_team",), ("hidden",), ("deleted",), ("unknown",)])
    def test_refuses_an_insight_the_caller_cannot_view(self, case: str) -> None:
        shown = Insight.objects.create(team=self.team, name="Shown")
        goal = self._add("Convert more", insight_short_id=shown.short_id)
        if case == "another_team":
            short_id = Insight.objects.create(team=self._other_team(), name="Theirs").short_id
        elif case == "hidden":
            short_id = self._hide_from_the_caller(Insight.objects.create(team=self.team, name="Hidden"))
        elif case == "deleted":
            short_id = Insight.objects.create(team=self.team, name="Gone", deleted=True).short_id
        else:
            short_id = "nosuchid"

        created = self.client.post(self._goals_url(), {"text": "Other", "insight_short_id": short_id}, format="json")
        updated = self.client.patch(self._goals_url(goal["id"]), {"insight_short_id": short_id}, format="json")

        assert (created.status_code, created.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "insight_short_id")
        assert (updated.status_code, updated.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "insight_short_id")
        assert list(SignalSpaceGoal.all_teams.values_list("insight_id", flat=True)) == [shown.id]

    @parameterized.expand([("create",), ("update",), ("delete",)])
    def test_a_goal_write_on_a_space_hidden_after_the_lookup_is_not_found(self, operation: str) -> None:
        goal = self._add("Fewer failed payments")
        looked_up = self._space_row(self.space["id"])
        FileSystem.objects.filter(pk=looked_up.collection_id).update(path="Archive/Checkout", depth=2)

        with self.assertRaises(SignalSpace.DoesNotExist):
            if operation == "create":
                logic.create_goal(looked_up, draft=GoalDraft(text="Other"), team=self.team, user=self.user)
            elif operation == "update":
                logic.update_goal(looked_up, UUID(goal["id"]), text="Other", team=self.team, user=self.user)
            else:
                logic.delete_goal(looked_up, UUID(goal["id"]))

        assert list(SignalSpaceGoal.all_teams.values_list("text", flat=True)) == ["Fewer failed payments"]

    def _hide_from_the_caller(self, insight: Insight) -> str:
        self._become_a_member_under_access_control()
        create_access_control(
            team_id=self.team.id, resource="insight", resource_id=str(insight.id), access_level="none"
        )
        return insight.short_id


class TestSpaceScoutsAndReports(SpacesAPITestCase):
    def test_attaching_a_scout_from_another_space_moves_it(self) -> None:
        first = self._create_space("Checkout")
        second = self._create_space("Payments")
        scout = _scout(self.team)
        self.client.post(self._url(first["id"], "scouts"), {"scout_ids": [str(scout.id)]}, format="json")

        response = self.client.post(self._url(second["id"], "scouts"), {"scout_ids": [str(scout.id)]}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["counts"]["scouts"] == 1
        assert self.client.get(self._url(first["id"])).json()["counts"]["scouts"] == 0
        scout.refresh_from_db()
        assert str(scout.space_id) == second["id"]

    def test_detaching_a_scout_that_is_not_in_the_space_is_not_found(self) -> None:
        first = self._create_space("Checkout")
        second = self._create_space("Payments")
        scout = _scout(self.team)
        self.client.post(self._url(first["id"], "scouts"), {"scout_ids": [str(scout.id)]}, format="json")

        response = self.client.delete(self._url(second["id"], "scouts", scout.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        scout.refresh_from_db()
        assert str(scout.space_id) == first["id"]

    def test_the_scout_config_list_filters_by_space_and_names_each_scouts_space(self) -> None:
        space = self._create_space("Checkout")
        inside = _scout(self.team, "signals-scout-checkout")
        outside = _scout(self.team, "signals-scout-elsewhere")
        self.client.post(self._url(space["id"], "scouts"), {"scout_ids": [str(inside.id)]}, format="json")
        configs_url = f"/api/projects/{self.team.id}/signals/scout/configs/"

        filtered = self.client.get(configs_url, {"space_id": space["id"]})
        everything = self.client.get(configs_url)

        assert filtered.status_code == status.HTTP_200_OK, filtered.json()
        assert [(row["id"], row["space_id"]) for row in filtered.json()] == [(str(inside.id), space["id"])]
        space_ids = {row["id"]: row["space_id"] for row in everything.json()}
        assert (space_ids[str(inside.id)], space_ids[str(outside.id)]) == (space["id"], None)

    def test_adding_reports_is_idempotent(self) -> None:
        space = self._create_space("Checkout")
        reports = [_report(self.team, title=f"Report {i}") for i in range(2)]
        body = {"report_ids": [str(report.id) for report in reports]}

        first = self.client.post(self._url(space["id"], "reports"), body, format="json")
        again = self.client.post(self._url(space["id"], "reports"), body, format="json")

        assert (first.status_code, again.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
        assert again.json()["counts"]["open_reports"] == 2
        assert SignalSpaceReport.all_teams.filter(space_id=space["id"]).count() == 2

    @parameterized.expand([("session", False, "person"), ("personal_api_key", True, "agent")])
    def test_adding_reports_files_them_as_the_person_or_their_agent(
        self, _name: str, with_key: bool, expected: str
    ) -> None:
        space = self._create_space("Checkout")
        report = _report(self.team)
        if with_key:
            key = self.create_personal_api_key_with_scopes(["inbox:read", "inbox:write"])
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")

        response = self.client.post(self._url(space["id"], "reports"), {"report_ids": [str(report.id)]}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert list(SignalSpaceReport.all_teams.values_list("source", "added_by_id")) == [(expected, self.user.id)]

    def test_adding_reports_locks_them_before_inserting_the_links(self) -> None:
        space = self._create_space("Checkout")
        report = _report(self.team)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                self._url(space["id"], "reports"), {"report_ids": [str(report.id)]}, format="json"
            )

        statements = [query["sql"] for query in queries.captured_queries]
        report_lock = [
            i for i, sql in enumerate(statements) if '"signals_signalreport"' in sql and sql.endswith("FOR KEY SHARE")
        ]
        link_insert = [
            i for i, sql in enumerate(statements) if sql.startswith('INSERT INTO "signals_signalspacereport"')
        ]
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert len(report_lock) == 1 and len(link_insert) == 1
        assert report_lock[0] < link_insert[0]

    def test_adding_reports_takes_at_most_a_hundred_ids(self) -> None:
        space = self._create_space("Checkout")
        reports = SignalReport.objects.bulk_create(
            SignalReport(team=self.team, status=SignalReport.Status.READY, title=f"Report {i}") for i in range(101)
        )

        response = self.client.post(
            self._url(space["id"], "reports"), {"report_ids": [str(report.id) for report in reports]}, format="json"
        )

        assert (response.status_code, response.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "report_ids")
        assert not SignalSpaceReport.all_teams.filter(space_id=space["id"]).exists()

    def test_attaching_to_a_deleted_space_raises_and_moves_no_scout(self) -> None:
        space = logic.create_space(team=self.team, user=self.user, name="Checkout")
        scout = _scout(self.team)
        SignalSpace.all_teams.filter(pk=space.pk).delete()

        with self.assertRaises(SignalSpace.DoesNotExist):
            logic.attach_scouts(space, [scout.id])

        scout.refresh_from_db()
        assert scout.space_id is None

    def test_a_report_of_another_environment_neither_counts_nor_comes_out_here(self) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team, name="Staging")
        space = self._create_space("Checkout")
        ours, theirs = _report(self.team, title="Ours"), _report(child, title="Theirs")
        child_url = f"/api/projects/{child.id}/signals/spaces/{space['id']}"
        self.client.post(self._url(space["id"], "reports"), {"report_ids": [str(ours.id)]}, format="json")
        added = self.client.post(f"{child_url}/reports/", {"report_ids": [str(theirs.id)]}, format="json")

        counts = (
            self.client.get(self._url(space["id"])).json()["counts"]["open_reports"],
            self.client.get(f"{child_url}/").json()["counts"]["open_reports"],
        )
        removed_here = self.client.delete(self._url(space["id"], "reports", theirs.id))
        links_after_refusal = SignalSpaceReport.all_teams.filter(space_id=space["id"]).count()
        removed_there = self.client.delete(f"{child_url}/reports/{theirs.id}/")

        assert added.status_code == status.HTTP_200_OK, added.json()
        assert counts == (1, 1)
        assert (removed_here.status_code, links_after_refusal) == (status.HTTP_404_NOT_FOUND, 2)
        assert removed_there.status_code == status.HTTP_204_NO_CONTENT

    def test_removing_a_report_keeps_the_report(self) -> None:
        space = self._create_space("Checkout")
        report = _report(self.team)
        self.client.post(self._url(space["id"], "reports"), {"report_ids": [str(report.id)]}, format="json")

        removed = self.client.delete(self._url(space["id"], "reports", report.id))
        again = self.client.delete(self._url(space["id"], "reports", report.id))

        assert (removed.status_code, again.status_code) == (status.HTTP_204_NO_CONTENT, status.HTTP_404_NOT_FOUND)
        assert SignalReport.objects.filter(pk=report.pk).exists()


class TestSpaceResourceLevelAccess(SpacesAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.space = self._create_space("Checkout")
        self.report = _report(self.team)
        self.client.post(self._url(self.space["id"], "reports"), {"report_ids": [str(self.report.id)]}, format="json")
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "restricted@example.com", "test-password")
        membership = OrganizationMembership.objects.get(user=member, organization=self.organization)
        create_access_control(
            team_id=self.team.id, resource="task", access_level="none", organization_member_id=membership.id
        )
        # The `task` rule denies the inbox project-wide. The object-grant fallback reads rows under the scope's own
        # name, `inbox`, so this row reaches it where a task grant would not, and a refusal below comes from
        # requires_resource_level_access.
        create_access_control(
            team_id=self.team.id,
            resource="inbox",
            resource_id=str(self.report.id),
            access_level="editor",
            organization_member_id=membership.id,
        )
        self.client.force_login(member)

    @parameterized.expand(
        [
            ("list", "get", "", None),
            ("retrieve", "get", "{space}/", None),
            ("rename", "patch", "{space}/", {"name": "Payments"}),
            ("delete", "delete", "{space}/", None),
            ("goals", "get", "{space}/goals/", None),
            ("report_removal", "delete", "{space}/reports/{report}/", None),
        ]
    )
    def test_a_grant_on_one_report_opens_no_space(
        self, _name: str, method: str, path: str, body: dict[str, Any] | None
    ) -> None:
        url = f"/api/projects/{self.team.id}/signals/spaces/" + path.format(
            space=self.space["id"], report=self.report.id
        )

        response = getattr(self.client, method)(url, body, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert self._space_row(self.space["id"]).collection.path == "Checkout"
        assert SignalSpaceReport.all_teams.filter(space_id=self.space["id"], report=self.report).exists()

    def test_the_space_report_list_answers_as_the_report_list_does(self) -> None:
        space_reports = self.client.get(self._url(self.space["id"], "reports"))
        reports = self.client.get(f"/api/projects/{self.team.id}/signals/reports/")

        assert (space_reports.status_code, reports.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)


class TestScoutSpaceEndpoints(SpacesAPITestCase):
    @parameterized.expand(
        [
            ("read", "get", "space", None),
            ("update", "patch", "space", {"description": "Mine now"}),
            ("context", "put", "space/context", {"markdown": "# Mine", "base_version": 0}),
            ("reports", "post", "space/reports", {"report_ids": [str(uuid4())]}),
            ("propose_spec", "post", "space/specs", {"title": "Spec", "body_markdown": "Body"}),
            ("update_spec", "patch", f"space/specs/{uuid4()}", {"evidence_report_ids": []}),
            (
                "setup",
                "post",
                "space/setup",
                {"name": "Mine", "description": "", "goals": [{"text": "Grow"}], "context_markdown": "# Mine"},
            ),
        ]
    )
    def test_refuses_a_caller_without_the_scout_scope_and_a_run_of_another_team(
        self, _name: str, method: str, path: str, body: dict[str, Any] | None
    ) -> None:
        other_team = self._other_team()
        run = self._in_progress_run(other_team)
        url = f"/api/projects/{self.team.id}/signals/scout/{path}/?run_id={run.id}"

        as_person = getattr(self.client, method)(url, body, format="json")
        self._authenticate_as_scout()
        as_scout = getattr(self.client, method)(url, body, format="json")

        assert as_person.status_code == status.HTTP_403_FORBIDDEN
        assert as_scout.status_code == status.HTTP_404_NOT_FOUND
        assert not SignalSpace.all_teams.filter(team=self.team).exists()

    @parameterized.expand(
        [
            ("in_progress_sibling", "sibling", "in_progress", False, (404, "not_found", None)),
            ("finished_sibling", "sibling", "completed", False, (404, "not_found", None)),
            ("trial_sibling", "sibling", "in_progress", True, (404, "not_found", None)),
            ("own_finished_run", "own", "completed", False, (400, "invalid_input", "status")),
            ("own_trial_run", "own", "in_progress", True, (404, "no_space", None)),
        ]
    )
    def test_a_bound_token_learns_nothing_about_a_sibling_run(
        self, _name: str, whose: str, run_status: str, trial: bool, expected: tuple[int, str, str | None]
    ) -> None:
        own = self._in_progress_run(self.team)
        target = own if whose == "own" else self._in_progress_run(self.team, "signals-scout-sibling")
        target.task_run.status = run_status
        target.task_run.save()
        if trial:
            target.metadata = {"scout_trial": True}
            target.save()
        self._authenticate_as_scout(sandbox_task_id=own.task_run.task_id)

        response = self.client.get(f"/api/projects/{self.team.id}/signals/scout/space/?run_id={target.id}")

        assert (response.status_code, response.json()["code"], response.json()["attr"]) == expected
        if expected[2] == "status":
            assert (
                response.json()["detail"] == "A space can only be reached from an in-progress run (current: completed)."
            )

    def test_a_spec_id_that_is_not_a_uuid_is_not_found(self) -> None:
        run = self._in_progress_run(self.team)
        self._authenticate_as_scout()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/signals/scout/space/specs/{'-' * 36}/?run_id={run.id}", {}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestConflictBody(SimpleTestCase):
    @parameterized.expand([("context", ContextConflict, "context_conflict"), ("spec", SpecConflict, "spec_conflict")])
    def test_the_body_has_the_declared_fields_and_the_current_version(
        self, _name: str, conflict: type[VersionConflict], code: str
    ) -> None:
        class ConflictingView(APIView):
            authentication_classes = []
            permission_classes = []
            # The default throttles read an instance setting from the database when its cache is cold.
            throttle_classes = []

            def put(self, request: Request) -> Response:
                with space_errors():
                    raise conflict(7)

        response = ConflictingView.as_view()(APIRequestFactory().put("/"))

        assert (response.status_code, response.data["code"]) == (status.HTTP_409_CONFLICT, code)
        assert set(response.data) == set(SpaceConflictErrorSerializer().fields)
        assert response.data["extra"] == {"current_version": 7}


class TestScoutBodyListBounds(SimpleTestCase):
    @parameterized.expand(
        [
            ("update_ten_goals", ScoutSpaceUpdateSerializer, {"goals": [_GOAL_DRAFT] * 10}, None),
            ("update_eleven_goals", ScoutSpaceUpdateSerializer, {"goals": [_GOAL_DRAFT] * 11}, "goals"),
            (
                "setup_three_goals_and_three_scouts",
                ScoutSpaceSetupSerializer,
                _setup_body(goals=[_GOAL_DRAFT] * 3, create_scouts=[_SCOUT_DRAFT] * 3),
                None,
            ),
            ("setup_no_goal", ScoutSpaceSetupSerializer, _setup_body(goals=[]), "goals"),
            ("setup_four_goals", ScoutSpaceSetupSerializer, _setup_body(goals=[_GOAL_DRAFT] * 4), "goals"),
            (
                "setup_four_scouts",
                ScoutSpaceSetupSerializer,
                _setup_body(create_scouts=[_SCOUT_DRAFT] * 4),
                "create_scouts",
            ),
        ]
    )
    def test_refuses_a_list_outside_its_bounds(
        self, _name: str, serializer_class: type[Serializer], body: dict[str, Any], refused: str | None
    ) -> None:
        serializer = serializer_class(data=body)

        assert serializer.is_valid() == (refused is None)
        assert list(serializer.errors) == ([refused] if refused else [])
