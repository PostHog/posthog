import json
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, timedelta
from typing import Any, TypedDict, cast

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIRequestFactory

from posthog.api.file_system.deletion import undo_delete
from posthog.api.file_system.file_system import (
    DELETE_PREVIEW_ENTRY_LIMIT,
    MAX_META_BYTES,
    MAX_PATH_LENGTH,
    MAX_PATH_SEGMENTS,
    FileSystemSerializer,
    FileSystemViewSet,
    UndoDeleteItemSerializer,
    get_file_system_insight_type,
)
from posthog.models import OrganizationMembership, Project, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_shortcut import FileSystemShortcut
from posthog.models.file_system.file_system_view_log import FileSystemViewLog
from posthog.models.tag import Tag
from posthog.models.tagged_item import TaggedItem

from products.access_control.backend.facade.testing import PropertyAccess, set_member_property_access
from products.access_control.backend.models.access_control import AccessControl
from products.alerts.backend.models.alert import AlertConfiguration
from products.cdp.backend.models.hog_functions.hog_function import HogFunction, HogFunctionType
from products.cohorts.backend.models.cohort import Cohort
from products.dashboards.backend.models.dashboard import Dashboard
from products.early_access_features.backend.models import EarlyAccessFeature
from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.models import Insight
from products.session_replay.backend.facade.testing import create_playlist_row
from products.surveys.backend.models import Survey


class RestoreTestCase(TypedDict, total=False):
    file_type: str
    scope: str
    factory: Callable[[], dict[str, Any]]
    supports_restore: bool
    extra_restore_fields: list[str]


class TestFileSystemAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        # The user must be a staff user while we're beta testing
        self.user.is_staff = True
        self.user.save()

    @time_machine.travel("2026-01-31T12:00:00Z", tick=False)
    def test_frequent_files_rank_separate_visit_days_with_recency_decay(self) -> None:
        now = timezone.now()
        cases = [
            ("one-off", [0], "web"),
            ("regular", [1, 2, 3, 4], "web"),
            ("older", [10, 20], "web"),
            ("expired", [40, 41], "web"),
            ("future", [-1, -2], "web"),
            ("reloaded", [0, 0, 0], "web"),
            ("desktop", [0, 1, 2], "desktop"),
        ]
        for ref, days, surface in cases:
            FileSystem.objects.create(team=self.team, path=f"Docs/{ref}", type="doc", ref=ref, surface=surface)
            FileSystemViewLog.objects.create(
                team=self.team,
                user=self.user,
                type="doc",
                ref=ref,
                surface=surface,
                viewed_at=now - timedelta(days=min(days)),
                view_days=[(now - timedelta(days=day)).date() for day in days],
            )
        FileSystem.objects.create(team=self.team, path="Docs/hidden", type="hog_flow", ref="hidden", surface="web")
        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="hog_flow",
            ref="hidden",
            surface="web",
            viewed_at=now,
            view_days=[(now - timedelta(days=day)).date() for day in range(6)],
        )
        url = f"/api/projects/{self.team.id}/file_system/frequent/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([item["ref"] for item in response.json()], ["regular", "older"])
        self.assertEqual([item["ref"] for item in self.client.get(url, {"limit": 1}).json()], ["regular"])
        self.client.force_login(self._create_user("different@example.com"))
        self.assertEqual(self.client.get(url).json(), [])

    @time_machine.travel("2026-03-15T12:00:00Z", tick=False)
    def test_most_viewed_ranks_items_by_people_who_opened_them_in_the_window(self) -> None:
        now = timezone.now()
        users = [self.user, *(self._create_user(f"viewer{index}@example.com") for index in range(3))]
        # (ref, type, surface, days ago that each listed person opened it)
        cases = [
            ("team-wide", "notebook", "web", [[1], [2], [3]]),
            ("weekly-pair", "notebook", "web", [[1, 8, 15], [2, 9]]),
            ("one-off-pair", "dashboard", "web", [[1], [5]]),
            ("solo", "notebook", "web", [[0]]),
            ("stale", "notebook", "web", [[40], [41], [42], [43]]),
            ("desktop", "notebook", "desktop", [[0], [0], [0], [0]]),
            ("board", "dashboard_v2", "web", [[1], [2], [3], [4]]),
            ("pipeline", "hog_function/destination", "web", [[32]]),
            ("ActivityLogs", "scene", "web", [[1], [2], [3], [4]]),
            ("events", "warehouse_table", "web", [[1], [2], [3], [4]]),
        ]
        for ref, item_type, surface, viewers in cases:
            FileSystem.objects.create(team=self.team, path=f"Docs/{ref}", type=item_type, ref=ref, surface=surface)
            for user, days in zip(users, viewers):
                FileSystemViewLog.objects.create(
                    team=self.team,
                    user=user,
                    type=item_type,
                    ref=ref,
                    surface=surface,
                    viewed_at=now - timedelta(days=min(days), hours=1),
                    view_days=[(now - timedelta(days=day)).date() for day in days],
                )
        FileSystem.objects.create(
            team=self.team, path="Docs/long-link", type="notebook", ref="long-link", href="/" + "a" * 3000
        )
        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="notebook",
            ref="long-link",
            viewed_at=now - timedelta(days=1, hours=1),
            view_days=[(now - timedelta(days=1)).date()],
        )
        url = f"/api/projects/{self.team.id}/file_system/most_viewed/"

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            [(item["ref"], item["repeat_viewers"], item["viewers"], item["view_days"]) for item in response.json()],
            [("weekly-pair", 2, 2, 5), ("team-wide", 0, 3, 3), ("one-off-pair", 0, 2, 2), ("solo", 0, 1, 1)],
        )
        self.assertEqual(
            [item["ref"] for item in self.client.get(url, {"order_by": "viewers"}).json()],
            ["team-wide", "weekly-pair", "one-off-pair", "solo"],
        )
        self.assertEqual([item["ref"] for item in self.client.get(url, {"type": "dashboard"}).json()], ["one-off-pair"])
        self.assertEqual([item["ref"] for item in self.client.get(url, {"days": 1}).json()], ["solo"])
        key = self.create_personal_api_key_with_scopes(["file_system:read", "notebook:read"])
        self.client.logout()
        self.assertEqual(
            [item["ref"] for item in self.client.get(url, headers={"Authorization": f"Bearer {key}"}).json()],
            ["weekly-pair", "team-wide", "solo"],
        )
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url, {"days": "35", "type": "hog_function/destination"}).json(), [])

    @time_machine.travel("2026-03-15T03:00:00Z", tick=False)
    def test_most_viewed_starts_the_window_on_the_projects_day(self) -> None:
        # One day back is 20:00 on 13 March in Los Angeles, so that local day is inside the window.
        self.team.timezone = "America/Los_Angeles"
        self.team.save()
        FileSystem.objects.create(team=self.team, path="Docs/evening", type="notebook", ref="evening")
        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="notebook",
            ref="evening",
            viewed_at=timezone.now() - timedelta(hours=1),
            view_days=[date(2026, 3, 13), date(2026, 3, 14)],
        )

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/most_viewed/", {"days": 1})

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            [(item["ref"], item["repeat_viewers"], item["view_days"]) for item in response.json()],
            [("evening", 1, 2)],
        )

    def test_most_viewed_returns_503_when_the_ranking_outruns_its_timeout(self) -> None:
        def slow_ranking(**kwargs: object) -> list:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(1)")
            return []

        with (
            patch("posthog.api.file_system.file_system.MOST_VIEWED_TIMEOUT_MS", 50),
            patch("posthog.api.file_system.file_system.most_viewed_file_system_items", side_effect=slow_ranking),
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/file_system/most_viewed/")

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE, response.content)

    def test_list_files_initially_empty(self):
        """
        When no FileSystem objects exist in the DB for the team, the list should be empty.
        """
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        response_data = response.json()
        self.assertEqual(response_data["count"], 0)
        self.assertEqual(response_data["results"], [])

    def test_list_includes_tags_only_on_request(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Revenue")
        insight = Insight.objects.create(team=self.team, short_id="tagged", name="Signups")
        for tag_name, obj in (("finance", dashboard), ("weekly", dashboard), ("growth", insight)):
            tag, _ = Tag.objects.get_or_create(name=tag_name, team=self.team)
            TaggedItem.objects.create(
                tag=tag, team=self.team, content_type=ContentType.objects.get_for_model(type(obj)), object_id=obj.id
            )

        plain = self.client.get(f"/api/projects/{self.team.id}/file_system/", {"depth": "3"}).json()["results"]
        self.assertNotIn("tags", next(item["meta"] for item in plain if item["type"] == "dashboard"))

        tagged = self.client.get(f"/api/projects/{self.team.id}/file_system/", {"depth": "3", "include_tags": "true"})
        self.assertEqual(tagged.status_code, 200, tagged.content)
        by_ref = {
            (item["type"].split("/")[0], item["ref"]): item["meta"].get("tags") for item in tagged.json()["results"]
        }
        self.assertEqual(by_ref[("dashboard", str(dashboard.id))], ["finance", "weekly"])
        self.assertEqual(by_ref[("insight", "tagged")], ["growth"])

    @parameterized.expand(
        [
            ("one_tag", ["finance"], {"dashboard:revenue"}),
            ("any_of_several_tags", ["finance", "growth"], {"dashboard:revenue", "insight:signups"}),
            ("unknown_tag", ["missing"], set()),
            ("newest_first", ["finance", "growth"], {"dashboard:revenue", "insight:signups"}, "-created_at"),
            ("last_viewed", ["finance", "growth"], {"dashboard:revenue", "insight:signups"}, "-last_viewed_at"),
        ]
    )
    def test_list_filters_by_any_tag(
        self, _name: str, tags: list[str], expected: set[str], order_by: str | None = None
    ) -> None:
        revenue = Dashboard.objects.create(team=self.team, name="Revenue")
        untagged = Dashboard.objects.create(team=self.team, name="Untagged")
        signups = Insight.objects.create(team=self.team, short_id="signups", name="Signups")
        churn = Insight.objects.create(team=self.team, short_id="churn", name="Churn")
        for tag_name, obj in (("finance", revenue), ("growth", signups), ("ops", churn)):
            tag, _ = Tag.objects.get_or_create(name=tag_name, team=self.team)
            TaggedItem.objects.create(
                tag=tag, team=self.team, content_type=ContentType.objects.get_for_model(type(obj)), object_id=obj.id
            )
        names = {
            ("dashboard", str(revenue.id)): "dashboard:revenue",
            ("dashboard", str(untagged.id)): "dashboard:untagged",
            ("insight", "signups"): "insight:signups",
            ("insight", "churn"): "insight:churn",
        }

        found: set[str] = set()
        for type_params in ({"type": "dashboard"}, {"type__startswith": "insight"}):
            response = self.client.get(
                f"/api/projects/{self.team.id}/file_system/",
                {**type_params, "tags": json.dumps(tags), **({"order_by": order_by} if order_by else {})},
            )
            self.assertEqual(response.status_code, 200, response.content)
            found |= {names[(item["type"].split("/")[0], item["ref"])] for item in response.json()["results"]}
        self.assertEqual(found, expected)

    def test_list_rejects_malformed_tags(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/", {"tags": "finance"})
        self.assertEqual(response.status_code, 400, response.content)

    def test_list_rejects_deeply_nested_tags(self) -> None:
        """Past a few tens of thousands of levels CPython's JSON decoder raises RecursionError, which is
        not a ValueError, so an unguarded parse would answer a 500 instead of a 400."""
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/", {"tags": "[" * 60000})
        self.assertEqual(response.status_code, 400, response.content)

    def test_recents_without_a_type_filters_by_tag(self) -> None:
        """`order_by=-last_viewed_at` with no type is served by `_list_recents`, which never reaches
        `safely_get_queryset`, so the tag filter has to be applied there too."""
        revenue = Dashboard.objects.create(team=self.team, name="Revenue")
        churn = Dashboard.objects.create(team=self.team, name="Churn")
        tag, _ = Tag.objects.get_or_create(name="finance", team=self.team)
        TaggedItem.objects.create(
            tag=tag, team=self.team, content_type=ContentType.objects.get_for_model(Dashboard), object_id=revenue.id
        )
        now = timezone.now()
        for dashboard in (revenue, churn):
            FileSystemViewLog.objects.create(
                team=self.team,
                user=self.user,
                type="dashboard",
                ref=str(dashboard.id),
                viewed_at=now,
                view_days=[now.date()],
            )

        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/",
            {"order_by": "-last_viewed_at", "tags": json.dumps(["finance"])},
        )
        self.assertEqual(response.status_code, 200, response.content)
        refs = {item["ref"] for item in response.json()["results"] if item["type"] == "dashboard"}
        self.assertEqual(refs, {str(revenue.id)}, "recents with no type must drop the untagged dashboard")

    @parameterized.expand([(False,), (True,)])
    def test_list_content_types_without_object_contents(self, include_content_type: bool) -> None:
        markdown = Notebook.objects.create(
            team=self.team,
            short_id="markdown",
            content={
                "type": "doc",
                "content": [{"type": "ph-markdown-notebook", "attrs": {"markdown": "# Example"}}],
            },
        )
        legacy = Notebook.objects.create(
            team=self.team, short_id="legacy", content={"type": "doc", "content": [{"type": "paragraph"}]}
        )
        sql = Insight.objects.create(
            team=self.team,
            short_id="sqlquery",
            query={"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": "select 1"}},
        )
        standard = Insight.objects.create(team=self.team, short_id="standard")
        sibling_team = Team.objects.create(project=self.project, organization=self.organization)
        Notebook.objects.create(team=sibling_team, short_id=markdown.short_id, content=legacy.content)
        Insight.objects.create(team=sibling_team, short_id=sql.short_id)
        for name, entry_type, ref in (
            ("Other notebook", "notebook", markdown.short_id),
            ("Other insight", "insight", sql.short_id),
        ):
            FileSystem.objects.create(team=sibling_team, path=f"Reports/{name}", depth=2, type=entry_type, ref=ref)
        other_team = Team.objects.create(organization=self.organization)
        Notebook.objects.create(team=other_team, short_id="foreign", content=markdown.content)
        entries = [
            ("Markdown", "notebook", markdown.short_id, "text/markdown"),
            ("Legacy", "notebook", legacy.short_id, "application/json"),
            ("SQL", "insight", sql.short_id, "application/sql"),
            ("Standard", "insight", standard.short_id, "application/json"),
            ("Missing", "notebook", "foreign", "application/json"),
        ]
        for name, entry_type, ref, _ in entries:
            FileSystem.objects.create(
                team=self.team, path=f"Reports/{name}", depth=2, type=entry_type, ref=ref, meta={"label": "example"}
            )
        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/",
            {"parent": "Reports", "depth": "2", "include_content_type": str(include_content_type).lower()},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = {item["path"]: item for item in response.json()["results"]}
        self.assertEqual(
            set(results),
            {f"Reports/{name}" for name, _, _, _ in entries} | {"Reports/Other notebook", "Reports/Other insight"},
        )
        for name, entry_type, _, content_type in entries:
            expected_meta = {"label": "example"}
            if entry_type == "insight":
                expected_meta["insight_type"] = "hog" if name == "SQL" else "trends"
            if include_content_type:
                expected_meta["content_type"] = content_type
            self.assertEqual(results[f"Reports/{name}"]["meta"], expected_meta)
            self.assertNotIn("content", results[f"Reports/{name}"])
            self.assertNotIn("query", results[f"Reports/{name}"])
        for name in ("Other notebook", "Other insight"):
            self.assertEqual(
                results[f"Reports/{name}"]["meta"],
                {
                    **({"insight_type": "trends"} if name == "Other insight" else {}),
                    **({"content_type": "application/json"} if include_content_type else {}),
                },
            )
        if include_content_type:
            markdown.content = legacy.content
            markdown.save()
            refreshed = self.client.get(
                f"/api/projects/{self.team.id}/file_system/",
                {"ref": str(markdown.short_id), "include_content_type": "true"},
            )
            self.assertEqual(refreshed.json()["results"][0]["meta"]["content_type"], "application/json")

    def test_list_insight_type_tracks_query_changes(self) -> None:
        insight = Insight.objects.create(team=self.team, saved=True, name="Report")
        queries = [
            {"kind": "DataVisualizationNode", "source": {"kind": "HogQLQuery", "query": "select 1"}},
            {"kind": "InsightVizNode", "source": {"kind": "DataVisualizationNode", "source": {"kind": "HogQLQuery"}}},
            {"kind": "BIVisualizationNode", "source": {"kind": "HogQLQuery", "query": "select 1"}},
            None,
        ]
        for query, expected_type in zip(queries, ["hog", "hog", "bi", "paths"]):
            Insight.objects.filter(team=self.team, pk=insight.pk).update(query=query, filters={"insight": "JOURNEYS"})
            response = self.client.get(f"/api/projects/{self.team.id}/file_system/", {"type": "insight"})
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json()["results"][0]["meta"]["insight_type"], expected_type)
            if expected_type == "bi":
                self.assertEqual(response.json()["results"][0]["href"], f"/bi/{insight.short_id}")

    def test_list_rejects_invalid_content_type_parameter(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/", {"include_content_type": "invalid"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_file(self):
        """
        Ensure that we can create a FileSystem object for our team.
        """
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/",
            {"path": "MyFolder/Document.txt", "type": "doc-file", "meta": {"description": "A test file"}},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())

        response_data = response.json()
        self.assertIn("id", response_data)
        self.assertEqual(response_data["path"], "MyFolder/Document.txt")
        self.assertEqual(response_data["type"], "doc-file")
        self.assertEqual(response_data["shortcut"], False)
        self.assertDictEqual(response_data["meta"], {"description": "A test file"})

    def test_create_shortcut(self):
        """
        Ensure that we can create a FileSystem object for our team.
        """
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/",
            {
                "path": "MyFolder/Document.txt",
                "type": "doc-file",
                "meta": {"description": "A test file", "created_by": self.user.pk},
                "shortcut": True,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())

        response_data = response.json()
        self.assertIn("id", response_data)
        self.assertEqual(response_data["path"], "MyFolder/Document.txt")
        self.assertEqual(response_data["type"], "doc-file")
        self.assertEqual(response_data["shortcut"], True)
        self.assertDictEqual(response_data["meta"], {"description": "A test file", "created_by": self.user.pk})

    def test_retrieve_file(self):
        """
        Test retrieving a single FileSystem object by ID.
        """
        file_obj = FileSystem.objects.create(
            team=self.team,
            path="MyFolder/RetrievedFile.txt",
            type="test-type",
            created_by=self.user,
        )
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/{file_obj.pk}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        response_data = response.json()
        self.assertEqual(response_data["id"], str(file_obj.id))
        self.assertEqual(response_data["path"], "MyFolder/RetrievedFile.txt")
        self.assertEqual(response_data["type"], "test-type")

    def test_update_file(self):
        """
        Test updating an existing FileSystem object.
        """
        file_obj = FileSystem.objects.create(
            team=self.team, path="OldPath/file.txt", type="old-type", created_by=self.user
        )

        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/file_system/{file_obj.pk}/",
            {"path": "NewPath/file.txt", "type": "new-type"},
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK, update_response.json())
        updated_data = update_response.json()
        self.assertEqual(updated_data["path"], "NewPath/file.txt")
        self.assertEqual(updated_data["type"], "new-type")

        file_obj.refresh_from_db()
        self.assertEqual(file_obj.path, "NewPath/file.txt")
        self.assertEqual(file_obj.type, "new-type")

    @parameterized.expand(
        [
            ("rename", "patch", "/", {"path": "NewPath/file.txt"}, "NewPath/file.txt"),
            ("link", "post", "/link", {"new_path": "Linked/file.txt"}, "Linked/file.txt"),
        ]
    )
    def test_a_write_racing_a_delete_brings_no_row_back(
        self, _name: str, method: str, suffix: str, body: dict[str, str], written_path: str
    ) -> None:
        file_obj = FileSystem.objects.create(
            team=self.team, path="OldPath/file.txt", type="dashboard", ref="1", created_by=self.user
        )
        get_object = FileSystemViewSet.get_object

        def read_then_lose_the_row(viewset: FileSystemViewSet) -> FileSystem:
            instance = get_object(viewset)
            FileSystem.objects.filter(pk=instance.pk).delete()
            return instance

        with patch.object(FileSystemViewSet, "get_object", read_then_lose_the_row):
            response = getattr(self.client, method)(
                f"/api/projects/{self.team.id}/file_system/{file_obj.pk}{suffix}", body
            )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, response.content)
        self.assertFalse(FileSystem.objects.filter(team=self.team, path=written_path).exists())
        self.assertFalse(FileSystem.objects.filter(pk=file_obj.pk).exists())

    def test_a_failed_create_keeps_none_of_its_parent_folders(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/",
            {"path": "Brand/New/file", "type": "dashboard", "meta": {"note": "a\x00b"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertFalse(FileSystem.objects.filter(team=self.team, path__startswith="Brand").exists())

    def test_delete_file(self):
        """
        Test deleting a FileSystem object.
        """
        dashboard = Dashboard.objects.create(team=self.team, name="Delete me", created_by=self.user)
        file_obj = FileSystem.objects.create(
            team=self.team,
            path="DeleteMe/DeleteDashboard",
            type="dashboard",
            ref=str(dashboard.id),
            created_by=self.user,
        )

        delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{file_obj.pk}/")

        self.assertEqual(delete_response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(FileSystem.objects.filter(pk=file_obj.pk).exists())

    def test_delete_folder_obj(self):
        """
        Test deleting a FileSystem folder.
        """
        folder_obj = FileSystem.objects.create(team=self.team, path="DeleteMe", type="folder", created_by=self.user)
        dashboard_one = Dashboard.objects.create(team=self.team, name="File one", created_by=self.user)
        dashboard_two = Dashboard.objects.create(team=self.team, name="File two", created_by=self.user)
        file1_obj = FileSystem.objects.create(
            team=self.team,
            path="DeleteMe/file1.txt",
            type="dashboard",
            ref=str(dashboard_one.id),
            created_by=self.user,
        )
        file2_obj = FileSystem.objects.create(
            team=self.team,
            path="DeleteMe/file2.txt",
            type="dashboard",
            ref=str(dashboard_two.id),
            created_by=self.user,
        )

        refused = self.client.delete(f"/api/projects/{self.team.id}/file_system/{folder_obj.pk}/?recursive=false")
        self.assertEqual(refused.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(FileSystem.objects.filter(pk=file1_obj.pk).exists())
        self.assertTrue(FileSystem.objects.filter(pk=file2_obj.pk).exists())

        delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{folder_obj.pk}/")

        self.assertEqual(delete_response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(FileSystem.objects.filter(pk=folder_obj.pk).exists())
        self.assertFalse(FileSystem.objects.filter(pk=file1_obj.pk).exists())
        self.assertFalse(FileSystem.objects.filter(pk=file2_obj.pk).exists())

    def test_delete_folder_shortcut_removes_only_the_shortcut(self):
        shortcut = FileSystem.objects.create(
            team=self.team, path="Links", depth=1, type="folder", shortcut=True, created_by=self.user
        )
        dashboard = Dashboard.objects.create(team=self.team, name="Under the link", created_by=self.user)
        FileSystem.objects.filter(team=self.team, type="dashboard", ref=str(dashboard.id)).delete()
        under = FileSystem.objects.create(
            team=self.team,
            path="Links/Under the link",
            depth=2,
            type="dashboard",
            ref=str(dashboard.id),
            shortcut=False,
            created_by=self.user,
        )

        response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{shortcut.pk}/?recursive=true")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.content)
        self.assertFalse(FileSystem.objects.filter(pk=shortcut.pk).exists())
        self.assertTrue(FileSystem.objects.filter(pk=under.pk).exists())
        dashboard.refresh_from_db()
        self.assertFalse(dashboard.deleted)

    def _create_retired_row_in_folder(self) -> tuple[FileSystem, FileSystem]:
        folder = FileSystem.objects.create(team=self.team, path="Unfiled/Links", type="folder", created_by=self.user)
        retired = FileSystem.objects.create(
            team=self.team,
            path="Unfiled/Links/abc123",
            type="link",
            ref="0190a1b2-0000-7000-8000-000000000001",
            href="/link/abc123",
            created_by=self.user,
        )
        return folder, retired

    @parameterized.expand(
        [
            ("file", False, ""),
            ("parent_folder", True, ""),
            ("parent_folder_without_cascading", True, "?recursive=false"),
        ]
    )
    def test_delete_row_of_retired_type(self, _name: str, delete_parent: bool, query: str) -> None:
        folder, retired = self._create_retired_row_in_folder()

        target = folder if delete_parent else retired
        response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{target.pk}/{query}")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.content)
        self.assertFalse(FileSystem.objects.filter(pk=retired.pk).exists())
        self.assertEqual(FileSystem.objects.filter(pk=folder.pk).exists(), not delete_parent)

    @parameterized.expand(
        [
            (f"{action}_{file_type}", action, file_type)
            for action in ("create", "retype")
            for file_type in ("hog_flow", "message_template")
        ]
    )
    def test_the_tree_refuses_a_row_of_a_type_it_no_longer_files(self, _name: str, action: str, file_type: str) -> None:
        base = f"/api/projects/{self.team.id}/file_system"
        dashboard = FileSystem.objects.create(
            team=self.team, path="Kept", type="dashboard", ref="1", created_by=self.user
        )

        if action == "create":
            response = self.client.post(
                f"{base}/", {"path": "Filed/T", "type": file_type, "ref": "0190a1b2-0000-7000-8000-000000000003"}
            )
        else:
            response = self.client.patch(
                f"{base}/{dashboard.pk}/", {"type": file_type, "ref": "0190a1b2-0000-7000-8000-000000000003"}
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(response.json()["attr"], "type")
        self.assertFalse(FileSystem.objects.filter(team=self.team, type=file_type).exists())

    def test_rows_of_retired_type_are_hidden_from_the_tree(self) -> None:
        folder, retired = self._create_retired_row_in_folder()
        base = f"/api/projects/{self.team.id}/file_system"

        listed = self.client.get(f"{base}/?parent=Unfiled/Links").json()
        searched = self.client.get(f"{base}/?search=abc123").json()
        counted = self.client.post(f"{base}/{folder.pk}/count/").json()
        retrieved = self.client.get(f"{base}/{retired.pk}/")

        self.assertEqual([listed["results"], searched["results"], counted["count"]], [[], [], 0])
        self.assertEqual(retrieved.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand([("retired_type",), ("unfiled_type",), ("scene",), ("deleted_object",)])
    def test_recents_skip_views_without_an_entry(self, unlisted_view: str) -> None:
        _folder, retired = self._create_retired_row_in_folder()
        dashboard = Dashboard.objects.create(team=self.team, name="Viewed earlier", created_by=self.user)
        entry = FileSystem.objects.create(
            team=self.team, path="Viewed earlier", type="dashboard", ref=str(dashboard.id), created_by=self.user
        )
        view_type, view_ref = {
            "retired_type": ("link", retired.ref),
            "unfiled_type": ("hog_flow", "0190a1b2-0000-7000-8000-000000000002"),
            "scene": ("scene", "ProjectHomepage"),
            "deleted_object": ("dashboard", "999999"),
        }[unlisted_view]
        base = f"/api/projects/{self.team.id}/file_system"
        self.client.post(
            f"{base}/log_view/", {"type": "dashboard", "ref": entry.ref, "viewed_at": "2026-09-01T00:00:00Z"}
        )
        if unlisted_view == "unfiled_type":
            FileSystem.objects.create(team=self.team, path="Hand filed/Welcome", type=view_type, ref=view_ref)
            visible_view = FileSystemViewLog.objects.get(team=self.team, type="dashboard")
            FileSystemViewLog.objects.create(
                team=self.team,
                user=self.user,
                type=view_type,
                ref=str(view_ref),
                surface=visible_view.surface,
                viewed_at=visible_view.viewed_at + timedelta(days=1),
            )
        else:
            self.client.post(
                f"{base}/log_view/", {"type": view_type, "ref": view_ref, "viewed_at": "2026-09-02T00:00:00Z"}
            )

        recents = self.client.get(f"{base}/?order_by=-last_viewed_at&limit=1").json()

        self.assertEqual([item["id"] for item in recents["results"]], [str(entry.id)])

    @parameterized.expand([("link",), ("hog_flow",), ("message_template",)])
    def test_log_view_list_skips_views_of_hidden_types(self, hidden_type: str) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Viewed earlier", created_by=self.user)
        entry = FileSystem.objects.create(
            team=self.team, path="Viewed earlier", type="dashboard", ref=str(dashboard.id), created_by=self.user
        )
        base = f"/api/projects/{self.team.id}/file_system"
        self.client.post(
            f"{base}/log_view/", {"type": "dashboard", "ref": entry.ref, "viewed_at": "2026-09-01T00:00:00Z"}
        )
        visible_view = FileSystemViewLog.objects.get(team=self.team, type="dashboard")
        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type=hidden_type,
            ref="0190a1b2-0000-7000-8000-000000000002",
            surface=visible_view.surface,
            viewed_at=visible_view.viewed_at + timedelta(days=1),
        )

        responses = [self.client.get(f"{base}/log_view/"), self.client.get(f"{base}/log_view/?limit=1")]

        for response in responses:
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
            self.assertEqual([item["ref"] for item in response.json()], [entry.ref])

    @parameterized.expand([("hog_flow",), ("message_template",)])
    def test_log_view_refuses_types_the_tree_no_longer_files(self, file_type: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/log_view/",
            {"type": file_type, "ref": "0190a1b2-0000-7000-8000-000000000002"},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertFalse(FileSystemViewLog.objects.filter(type=file_type).exists())

    @parameterized.expand([("empty", False), ("child_added_before_delete", True)])
    def test_delete_empty_folder_without_cascading(self, _name: str, add_child: bool) -> None:
        folder = FileSystem.objects.create(team=self.team, path="Empty", type="folder", created_by=self.user)
        other_team = Team.objects.create(organization=self.organization)
        unrelated = FileSystem.objects.create(team=other_team, path="Empty/Child", type="folder")

        def insert_before_delete(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any) -> Any:
            if add_child and sql.startswith('DELETE FROM "posthog_filesystem"'):
                FileSystem.objects.create(team=self.team, path="Empty/Child", type="folder")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(insert_before_delete):
            response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{folder.pk}/?recursive=false")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT if add_child else status.HTTP_204_NO_CONTENT)
        self.assertEqual(FileSystem.objects.filter(pk=folder.pk).exists(), add_child)
        if add_child:
            self.assertEqual(response.json()["code"], "directory_not_empty")
        self.assertTrue(FileSystem.objects.filter(pk=unrelated.pk).exists())

    @parameterized.expand([("null_ref", None), ("empty_ref", "")])
    def test_delete_ref_less_registered_row_refused_on_web_surface(self, _name: str, ref: str | None):
        """
        On the default (web) surface every registered-type row points at a real object via `ref`.
        A ref-less registered row is a data-integrity error, so deletion is refused, not silently applied.
        """
        file_obj = FileSystem.objects.create(
            team=self.team,
            path="DeleteMe/RefLessDashboard",
            type="dashboard",
            ref=ref,
            created_by=self.user,
        )

        delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{file_obj.pk}/")

        self.assertEqual(delete_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(delete_response.json()["detail"], "Cannot delete type 'dashboard' without a reference.")
        self.assertTrue(FileSystem.objects.filter(pk=file_obj.pk).exists())

    @parameterized.expand(
        [
            ("signed", "+{pk}", None, False),
            ("leading_zeros", "00{pk}", None, False),
            ("on_another_surface", "+{pk}", "desktop", False),
            ("on_a_new_surface_during_the_delete", "{pk}", "desktop", True),
        ]
    )
    def test_deleting_the_canonical_dashboard_file_keeps_the_dashboard_for_another_spelling(
        self, _name: str, spelling: str, surface: str | None, arrives_during_the_delete: bool
    ) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Spelled twice", created_by=self.user)
        canonical = FileSystem.objects.get(team=self.team, type="dashboard", ref=str(dashboard.pk))
        aliases: list[FileSystem] = []

        def file_the_alias() -> None:
            aliases.append(
                FileSystem.objects.create(
                    team=self.team,
                    path="Docs/Spelled twice copy",
                    depth=2,
                    type="dashboard",
                    ref=spelling.format(pk=dashboard.pk),
                    shortcut=False,
                    surface=surface,
                )
            )

        def file_after_the_surfaces_are_read(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            result = execute(sql, params, many, context)
            if not aliases and sql.startswith('SELECT "posthog_filesystem"."surface" AS "surface" FROM'):
                file_the_alias()
            return result

        if not arrives_during_the_delete:
            file_the_alias()
        with connection.execute_wrapper(file_after_the_surfaces_are_read):
            response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{canonical.pk}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.content)
        self.assertFalse(Dashboard.objects_including_soft_deleted.get(pk=dashboard.pk).deleted)
        self.assertTrue(FileSystem.objects.filter(pk=aliases[0].pk).exists())

    def test_unfiled_endpoint_no_content(self):
        """
        If there are no relevant items to create (e.g. no FeatureFlags, Experiments, etc.),
        'unfiled' should return an empty list and create nothing in the DB.
        """
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/unfiled/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 0)
        self.assertEqual(FileSystem.objects.count(), 0)

    def test_unfiled_endpoint_is_idempotent(self):
        """
        Calling the unfiled endpoint multiple times should not create duplicate
        FileSystem rows for the same objects.
        """
        FeatureFlag.objects.create(team=self.team, key="Beta Feature", created_by=self.user)
        FileSystem.objects.all().delete()

        first_response = self.client.get(f"/api/projects/{self.team.id}/file_system/unfiled/")
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(first_response.json()["count"], 1)  # 1 new "leaf" item
        # Check that there's exactly 1 *non-folder* item in DB
        self.assertEqual(FileSystem.objects.exclude(type="folder").count(), 1)

        # Second call => no new unfiled items
        second_response = self.client.get(f"/api/projects/{self.team.id}/file_system/unfiled/")
        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.json()["count"], 0)  # No new items
        # Should still have just 1 *non-folder* item
        self.assertEqual(FileSystem.objects.exclude(type="folder").count(), 1)

    def test_unfiled_endpoint_with_content(self):
        """
        If we create some FeatureFlags, Experiments, Dashboards, Insights,
        or Notebooks, the 'unfiled' endpoint should create them in FileSystem
        and return them. We now exclude folder rows when counting total.
        """
        # Create 5 objects
        ff = FeatureFlag.objects.create(team=self.team, key="Beta Feature", created_by=self.user)
        create_experiment(team_id=self.team.id, name="Experiment #1", created_by_id=self.user.id, feature_flag_id=ff.id)
        Dashboard.objects.create(team=self.team, name="User Dashboard", created_by=self.user)
        Insight.objects.create(team=self.team, saved=True, name="Marketing Insight", created_by=self.user)
        Notebook.objects.create(team=self.team, title="Data Exploration", created_by=self.user)
        FileSystem.objects.all().delete()

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/unfiled/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        data = response.json()

        # We get 5 newly created "leaf" entries
        self.assertEqual(data["count"], 5)

    def test_unfiled_endpoint_with_type_filtering(self):
        """
        Ensure that the 'type' query parameter filters creation to a single type.
        """
        flag = FeatureFlag.objects.create(team=self.team, key="Only Flag", created_by=self.user)
        create_experiment(
            team_id=self.team.id, name="Experiment #1", feature_flag_id=flag.id, created_by_id=self.user.id
        )
        FileSystem.objects.all().delete()

        # Filter for feature_flag only => creates 1 new 'leaf' item
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/unfiled/?type=feature_flag")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 1)
        # Check we only have 1 non-folder item in DB
        self.assertEqual(FileSystem.objects.exclude(type="folder").count(), 1)

        # Verify that no experiment row was created
        self.assertFalse(
            FileSystem.objects.exclude(type="folder").filter(type="experiment").exists(),
            "Should not have created an experiment row yet!",
        )

    def test_search_files_by_path(self):
        """
        Ensure the search functionality is working on the 'path' field.
        """
        FileSystem.objects.create(team=self.team, path="Analytics/Report 1", type="report", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Analytics/Report 2", type="report", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Random/Other File", type="misc", created_by=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?search=Analytics")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 2)
        paths = {item["path"] for item in data["results"]}
        self.assertSetEqual(paths, {"Analytics/Report 1", "Analytics/Report 2"})

        # Searching for something else
        response2 = self.client.get(f"/api/projects/{self.team.id}/file_system/?search=Random")
        self.assertEqual(response2.status_code, status.HTTP_200_OK, response2.json())
        data2 = response2.json()
        self.assertEqual(data2["count"], 1)
        self.assertEqual(data2["results"][0]["path"], "Random/Other File")

    def test_search_plain_tokens_include_type(self):
        """
        Plain-text tokens should match across both the path and type fields.
        """

        FileSystem.objects.create(
            team=self.team,
            path="unfiled/scene-tabs",
            type="feature_flag",
            created_by=self.user,
        )
        FileSystem.objects.create(
            team=self.team,
            path="Dashboards/Scene overview",
            type="dashboard",
            created_by=self.user,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/",
            {"search": "flag scene tabs"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["path"], "unfiled/scene-tabs")
        self.assertEqual(data["results"][0]["type"], "feature_flag")

    def test_search_hog_function_types(self):
        """
        Ensure the search functionality is working on the 'path' field.
        """
        FileSystem.objects.create(
            team=self.team, path="Analytics/Report 1", type="hog_function/source", created_by=self.user
        )
        FileSystem.objects.create(
            team=self.team, path="Analytics/Report 2", type="hog_function/destination", created_by=self.user
        )
        FileSystem.objects.create(team=self.team, path="Random/Other File", type="misc", created_by=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?search=type:source")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 1)
        paths = {item["path"] for item in data["results"]}
        self.assertSetEqual(paths, {"Analytics/Report 1"})

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?search=type:destination")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 1)
        paths = {item["path"] for item in data["results"]}
        self.assertSetEqual(paths, {"Analytics/Report 2"})

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?search=type:misc")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 1)
        paths = {item["path"] for item in data["results"]}
        self.assertSetEqual(paths, {"Random/Other File"})

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?search=type:hog_function/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 2)
        paths = {item["path"] for item in data["results"]}
        self.assertSetEqual(paths, {"Analytics/Report 1", "Analytics/Report 2"})

    def test_depth_on_create_single_segment(self):
        """
        Creating a FileSystem with a single-segment path (like "Documents") should have depth=1.
        """
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/",
            {"path": "Documents", "type": "feature_flag"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        created = response.json()
        self.assertEqual(created["path"], "Documents")
        self.assertEqual(created["depth"], 1)  # Single segment => depth=1

        # Double-check via DB
        file_obj = FileSystem.objects.get(id=created["id"])
        self.assertEqual(file_obj.depth, 1)

    def test_depth_on_create_multiple_segments(self):
        """
        Creating a FileSystem with multiple path segments should have depth equal to the number of segments.
        E.g. "Folder/Subfolder/File" => depth=3
        """
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/",
            {"path": "Folder/Subfolder/File", "type": "feature_flag"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        created = response.json()
        self.assertEqual(created["path"], "Folder/Subfolder/File")
        self.assertEqual(created["depth"], 3)  # 3 segments

        # Verify in DB
        file_obj = FileSystem.objects.get(id=created["id"])
        self.assertEqual(file_obj.depth, 3)

    def test_depth_on_partial_update(self):
        """
        Updating an existing FileSystem object's path should recalculate depth.
        """
        file_obj = FileSystem.objects.create(
            team=self.team, path="OldPath/file.txt", type="test", created_by=self.user, depth=2
        )
        # Verify original depth in DB
        self.assertEqual(file_obj.depth, 2)

        # Now update the path to add or remove segments
        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/file_system/{file_obj.pk}/",
            {"path": "NewPath/Subfolder/file.txt"},
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK)
        updated_data = update_response.json()
        self.assertEqual(updated_data["path"], "NewPath/Subfolder/file.txt")
        self.assertEqual(updated_data["depth"], 3)  # Now 3 segments

        file_obj.refresh_from_db()
        self.assertEqual(file_obj.depth, 3)

    def test_depth_on_partial_update_reduced_segments(self):
        """
        If we reduce the number of segments via a partial update, depth should decrease.
        """
        file_obj = FileSystem.objects.create(team=self.team, path="A/B/C", type="test", created_by=self.user, depth=3)
        self.assertEqual(file_obj.depth, 3)

        # Update path to fewer segments
        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/file_system/{file_obj.pk}/",
            {"path": "SingleSegment"},
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK)
        updated_data = update_response.json()
        self.assertEqual(updated_data["path"], "SingleSegment")
        self.assertEqual(updated_data["depth"], 1)  # Single segment

        file_obj.refresh_from_db()
        self.assertEqual(file_obj.depth, 1)

    def test_depth_for_unfiled_items(self):
        """
        When unfiled items are created by the 'unfiled' endpoint, verify their depth is correct.
        By default, an unfiled FeatureFlag ends up with something like "Unfiled/Feature Flags/Flag Name" => depth=3
        """
        # Create a FeatureFlag
        FeatureFlag.objects.create(team=self.team, key="Beta Feature", created_by=self.user)
        FileSystem.objects.all().delete()

        # Call unfiled - that should create the new FileSystem item
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/unfiled/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 1)

        # Double-check in DB
        fs_obj = FileSystem.objects.all()[0]
        self.assertEqual(fs_obj.path, "Unfiled/Feature Flags/Beta Feature")
        self.assertEqual(fs_obj.depth, 3)

    def test_depth_for_unfiled_items_multiple_segments(self):
        """
        If an object name contains a slash, it should be escaped in the path, but still count as a single path segment.
        """
        # If a user enters something with a slash in the name...
        FeatureFlag.objects.create(team=self.team, key="Flag / With Slash", created_by=self.user)
        FileSystem.objects.all().delete()

        # This becomes "Unfiled/Feature Flags/Flag \/ With Slash"
        # but that is still 3 path segments from the perspective of split_path()
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/unfiled/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 1)
        item = FileSystem.objects.filter(depth=3).all()
        self.assertEqual(item[0].path, "Unfiled/Feature Flags/Flag \\/ With Slash")

    def test_list_by_depth(self):
        """
        Verify that passing ?depth=N returns only items with that depth.
        """
        # Create some FileSystem objects with various depths
        FileSystem.objects.create(team=self.team, path="OneSegment", depth=1, created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Folder/Sub", depth=2, created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Deep/Nested/Path", depth=3, created_by=self.user)

        # depth=2
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?depth=2")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["path"], "Folder/Sub")

        # depth=3
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?depth=3")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["path"], "Deep/Nested/Path")

    def test_list_by_parent_and_path(self):
        """
        Verify that passing ?parent=SomeFolder returns only items whose path starts with "SomeFolder/".
        """
        FileSystem.objects.create(team=self.team, path="RootItem", depth=1, created_by=self.user)
        FileSystem.objects.create(team=self.team, path="SomeFolder/File1", depth=2, created_by=self.user)
        FileSystem.objects.create(team=self.team, path="SomeFolder/SubFolder/File2", depth=3, created_by=self.user)
        FileSystem.objects.create(team=self.team, path="AnotherFolder/File3", depth=2, created_by=self.user)

        # Filter by ?parent=SomeFolder
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?parent=SomeFolder")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"], 2, data["results"])
        paths = {obj["path"] for obj in data["results"]}
        # Should only include items that start with "SomeFolder/"
        self.assertIn("SomeFolder/File1", paths)
        self.assertIn("SomeFolder/SubFolder/File2", paths)
        self.assertNotIn("RootItem", paths)
        self.assertNotIn("AnotherFolder/File3", paths)

        # Filter by ?parent=SomeFolder
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?path=SomeFolder/File1")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"], 1, data["results"])

    def test_list_by_parent_and_depth(self):
        """
        If ?parent=SomeFolder and ?depth=2, we only want items that start with 'SomeFolder/'
        AND have depth=2.
        """
        FileSystem.objects.create(team=self.team, path="RootItem", depth=1, created_by=self.user)
        fs1 = FileSystem.objects.create(team=self.team, path="SomeFolder/File1", depth=2, created_by=self.user)
        fs2 = FileSystem.objects.create(
            team=self.team, path="SomeFolder/SubFolder/File2", depth=3, created_by=self.user
        )

        url = f"/api/projects/{self.team.id}/file_system/?parent=SomeFolder&depth=2"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Only 'File1' matches that filter
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["id"], str(fs1.id))

        # Double-check that 'File2' (depth=3) is excluded
        self.assertNotEqual(data["results"][0]["id"], str(fs2.id))

    def test_create_file_with_auto_folders(self):
        """
        Creating a deep path 'a/b/c/d/e' should auto-create folder entries for
        'a', 'a/b', 'a/b/c', 'a/b/c/d', if they don't already exist.
        """
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/",
            {
                "path": "a/b/c/d/e",
                "type": "doc-file",
                "meta": {"description": "Deep file"},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())

        # Final item:
        leaf = FileSystem.objects.get(path="a/b/c/d/e", team=self.team)
        self.assertEqual(leaf.depth, 5)
        self.assertEqual(leaf.type, "doc-file")

        # Check that folders exist
        folder_paths = ["a", "a/b", "a/b/c", "a/b/c/d"]
        for depth_index, folder_path in enumerate(folder_paths, start=1):
            folder = FileSystem.objects.get(path=folder_path, team=self.team)
            self.assertEqual(folder.depth, depth_index)
            self.assertEqual(folder.type, "folder")

    @parameterized.expand(
        [
            ("short_path", "NewFolder"),
            ("over_previous_shortcut_limit", "x" * 101),
            ("maximum_nested_path", "x" * (MAX_PATH_LENGTH - len("/Notes"))),
        ]
    )
    def test_move_files_and_folders(self, _name: str, new_path: str) -> None:
        """
        Moving a folder should update all child paths correctly.
        """
        # Create a folder and some files inside it
        folder = FileSystem.objects.create(team=self.team, path="OldFolder", type="folder", created_by=self.user)
        file1 = FileSystem.objects.create(
            team=self.team, path="OldFolder/File1", type="feature_flag", created_by=self.user
        )
        file2 = FileSystem.objects.create(
            team=self.team, path="OldFolder/File2", type="feature_flag", created_by=self.user
        )

        FileSystem.objects.create(team=self.team, path="OldFolder/Notes", type="folder", created_by=self.user)
        other_user = User.objects.create_user(email="starred@example.com", first_name="Sam", password="test")
        shortcuts = [
            FileSystemShortcut.objects.create(team=self.team, user=user, path=label, type="folder", ref=ref)
            for user in [self.user, other_user]
            for label, ref in [("OldFolder", "OldFolder"), ("Notes", "OldFolder/Notes")]
        ]
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project)
        custom_shortcut = FileSystemShortcut.objects.create(
            team=self.team, user=self.user, path="Pinned work", type="folder", ref="OldFolder"
        )
        sibling_folder = FileSystem.objects.create(
            team=sibling_team, path="OldFolder", type="folder", created_by=self.user
        )
        FileSystem.objects.create(team=sibling_team, path="OldFolder/Notes", type="folder", created_by=self.user)
        shortcuts.append(
            FileSystemShortcut.objects.create(
                team=sibling_team, user=self.user, path="Notes", type="folder", ref="OldFolder/Notes"
            )
        )
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        untouched = [
            FileSystemShortcut.objects.create(
                team=team, user=self.user, path=ref, type="folder", ref=ref, surface=surface
            )
            for team, ref, surface in [
                (self.team, "OldFolderSuffix", None),
                (self.team, "OldFolder", "desktop"),
                (other_team, "OldFolder", None),
                (sibling_team, "OldFolder", None),
            ]
        ]

        # Move the folder
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/{folder.pk}/move",
            {"new_path": new_path},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        # Check that the folder and files have been moved
        folder.refresh_from_db()
        self.assertEqual(folder.path, new_path)
        sibling_folder.refresh_from_db()
        self.assertEqual(sibling_folder.path, "OldFolder")

        file1.refresh_from_db()
        self.assertEqual(file1.path, f"{new_path}/File1")

        file2.refresh_from_db()
        self.assertEqual(file2.path, f"{new_path}/File2")

        for shortcut in shortcuts:
            shortcut.refresh_from_db()
            self.assertEqual(shortcut.ref, f"{new_path}/Notes" if shortcut.path == "Notes" else new_path)
            self.assertIn(shortcut.path, [new_path, "Notes"])
        for shortcut in untouched:
            old_ref = shortcut.ref
            shortcut.refresh_from_db()
            self.assertEqual(shortcut.ref, old_ref)
        custom_shortcut.refresh_from_db()
        self.assertEqual(custom_shortcut.ref, new_path)
        self.assertEqual(custom_shortcut.path, "Pinned work")

    def test_move_leaves_a_child_that_moved_out_before_the_move_locked_it(self) -> None:
        folder = FileSystem.objects.create(team=self.team, path="Inbox", type="folder", created_by=self.user)
        child = FileSystem.objects.create(
            team=self.team, path="Inbox/Report", type="feature_flag", created_by=self.user
        )
        moved_out: list[str] = []

        def move_the_child_out(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            result = execute(sql, params, many, context)
            if not moved_out and sql.startswith('SELECT "posthog_filesystem"."id" AS "pk" FROM'):
                moved_out.append(sql)
                FileSystem.objects.filter(pk=child.pk).update(path="Elsewhere/Report")
            return result

        with connection.execute_wrapper(move_the_child_out):
            response = self.client.post(
                f"/api/projects/{self.team.id}/file_system/{folder.pk}/move", {"new_path": "Archive/Inbox"}
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertTrue(moved_out)
        child.refresh_from_db()
        self.assertEqual(child.path, "Elsewhere/Report")

    @parameterized.expand(
        [
            ("itself", "Parent/Parent"),
            ("own_subfolder", "Parent/Child/Parent"),
            ("own_subfolder_with_leading_separator", "/Parent/Child/Parent"),
        ]
    )
    def test_move_folder_into_itself_is_rejected(self, _name: str, new_path: str) -> None:
        folder = FileSystem.objects.create(team=self.team, path="Parent", type="folder", created_by=self.user)
        child = FileSystem.objects.create(team=self.team, path="Parent/Child", type="folder", created_by=self.user)
        file = FileSystem.objects.create(
            team=self.team, path="Parent/Child/Flag", type="feature_flag", created_by=self.user
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/{folder.pk}/move", {"new_path": new_path}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(
            sorted(FileSystem.objects.filter(team=self.team).values_list("path", flat=True)),
            sorted([folder.path, child.path, file.path]),
        )

    def test_count_of_files(self):
        """
        Moving a folder should update all child paths correctly.
        """
        # Create a folder and some files inside it
        folder = FileSystem.objects.create(team=self.team, path="OldFolder", type="folder", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="OldFolder/File1", type="feature_flag", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="OldFolder/File2", type="feature_flag", created_by=self.user)

        # Count the folder by id
        response = self.client.post(f"/api/projects/{self.team.id}/file_system/{folder.pk}/count")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["entries"]), 2)
        self.assertFalse(data["has_more"])
        self.assertCountEqual([entry["path"] for entry in data["entries"]], ["OldFolder/File1", "OldFolder/File2"])

        # Count the folder by path
        response = self.client.post(f"/api/projects/{self.team.id}/file_system/count_by_path?path=OldFolder")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["entries"]), 2)
        self.assertFalse(data["has_more"])

    def test_count_preview_is_limited(self):
        folder = FileSystem.objects.create(team=self.team, path="BulkFolder", type="folder", created_by=self.user)
        for index in range(DELETE_PREVIEW_ENTRY_LIMIT + 5):
            FileSystem.objects.create(
                team=self.team,
                path=f"BulkFolder/File{index}",
                type="feature_flag",
                created_by=self.user,
            )

        response = self.client.post(f"/api/projects/{self.team.id}/file_system/{folder.pk}/count")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()

        self.assertEqual(data["count"], DELETE_PREVIEW_ENTRY_LIMIT + 5)
        self.assertEqual(len(data["entries"]), DELETE_PREVIEW_ENTRY_LIMIT)
        self.assertTrue(data["has_more"])

    @parameterized.expand([("count",), ("count_by_path",)])
    def test_count_preview_queries_do_not_scale_with_rows(self, endpoint: str) -> None:
        folder = FileSystem.objects.create(team=self.team, path="ScaleFolder", type="folder", created_by=self.user)
        if endpoint == "count":
            url = f"/api/projects/{self.team.id}/file_system/{folder.pk}/count"
        else:
            url = f"/api/projects/{self.team.id}/file_system/count_by_path?path=ScaleFolder"

        def create_files(start: int, end: int) -> None:
            for index in range(start, end):
                FileSystem.objects.create(
                    team=self.team, path=f"ScaleFolder/File{index}", type="feature_flag", created_by=self.user
                )

        def query_count(expected_entries: int) -> int:
            cache.clear()
            with CaptureQueriesContext(connection) as ctx:
                response = self.client.post(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            self.assertEqual(len(response.json()["entries"]), expected_entries)
            return len(ctx)

        create_files(0, 2)
        self.client.post(url)
        few = query_count(2)
        create_files(2, 6)
        many = query_count(6)

        self.assertEqual(few, many)

    def test_list_by_type_filter(self):
        """
        Ensure that the list endpoint filters results by the 'type' query parameter.
        """
        # Create several FileSystem items with different types
        FileSystem.objects.create(team=self.team, path="FileA.txt", type="feature_flag", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="FileB.txt", type="dashboard", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="FileC.txt", type="feature_flag", created_by=self.user)

        # Filter by type 'doc'
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?type=feature_flag")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        # Expecting 2 items with type 'doc'
        self.assertEqual(data["count"], 2)
        for item in data["results"]:
            self.assertEqual(item["type"], "feature_flag")

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?type__startswith=f")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        # Expecting 2 items with type starting with 'd'
        self.assertEqual(data["count"], 2)

        # Filter by type 'doc'
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?not_type=feature_flag")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        # Expecting 1 items with type 'img'
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["type"], "dashboard")

    def test_link_file_endpoint(self):
        """
        Test linking a file creates a new file with an updated path and that missing parent folders are auto-created.
        """
        # Create an original file.
        file_obj = FileSystem.objects.create(
            team=self.team,
            path="OriginalFile.txt",
            type="feature_flag",
            created_by=self.user,
        )
        new_path = "NewFolder/NewFile.txt"
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/{file_obj.pk}/link",
            {"new_path": new_path},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        result = response.json()
        self.assertEqual(result["path"], new_path)
        self.assertEqual(result["shortcut"], True)
        # "NewFolder/NewFile.txt" should have a depth of 2.
        self.assertEqual(result["depth"], 2)
        # Ensure that the parent folder "NewFolder" was auto-created as a folder.
        self.assertTrue(FileSystem.objects.filter(team=self.team, path="NewFolder", type="folder").exists())
        self.assertTrue(FileSystem.objects.filter(team=self.team, path="NewFolder/NewFile.txt", shortcut=True).exists())

    def test_link_folder_endpoint(self):
        """
        Test linking a folder creates a new folder instance and also clones its child items with updated paths.
        """
        # Create a folder and a child file.
        folder_obj = FileSystem.objects.create(
            team=self.team,
            path="Folder1",
            type="folder",
            created_by=self.user,
        )
        FileSystem.objects.create(
            team=self.team,
            path="Folder1/Child.txt",
            type="feature_flag",
            created_by=self.user,
        )
        new_path = "LinkedFolder"
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/{folder_obj.pk}/link",
            {"new_path": new_path},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        result = response.json()
        self.assertEqual(result["path"], new_path)
        # A single-segment folder should have depth 1.
        self.assertEqual(result["depth"], 1)
        # Verify that the child file was linked with its path updated.
        linked_child = FileSystem.objects.filter(
            team=self.team, path="LinkedFolder/Child.txt", type="feature_flag"
        ).first()
        assert linked_child is not None
        self.assertEqual(linked_child.depth, 2)

    def test_link_folder_into_itself(self):
        """
        Test that linking a folder into itself is rejected.
        """
        folder_obj = FileSystem.objects.create(
            team=self.team,
            path="Folder2",
            type="folder",
            created_by=self.user,
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/{folder_obj.pk}/link",
            {"new_path": "Folder2"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("detail", response.json())
        self.assertEqual(response.json()["detail"], "Cannot link folder into itself")

    def test_assure_parent_folders(self):
        """
        Test that assure_parent_folders creates all missing parent folder entries for a given path.
        """
        # Clear existing FileSystem entries to start fresh.
        FileSystem.objects.all().delete()
        test_path = "A/B/C"

        from posthog.api.file_system.file_system import FileSystemViewSet

        viewset = FileSystemViewSet()
        factory = APIRequestFactory()
        viewset.request = factory.get("/")  # needed by mixins
        viewset.team = self.team  # used inside the helper
        viewset.organization = self.team.organization
        viewset.parent_query_kwargs = {"team_id": self.team.id}

        viewset._assure_parent_folders(test_path, created_by=self.user)

        # For the path "A/B/C", we expect the parent folders "A" and "A/B" to be created.
        folder_a = FileSystem.objects.filter(team=self.team, path="A", type="folder").first()
        folder_ab = FileSystem.objects.filter(team=self.team, path="A/B", type="folder").first()
        assert folder_a is not None
        assert folder_a.depth == 1
        assert folder_ab is not None
        assert folder_ab.depth == 2
        # The full path "A/B/C" should NOT be created by assure_parent_folders.
        folder_abc = FileSystem.objects.filter(team=self.team, path="A/B/C").first()
        assert folder_abc is None

    def test_list_depth_folders_first_case_insensitive(self):
        """
        ?depth=N must return folders first, then everything else, each block ordered
        case-insensitively by path.
        """
        # FOLDERS (depth=1)
        FileSystem.objects.create(team=self.team, path="beta", type="folder", created_by=self.user, depth=1)
        FileSystem.objects.create(team=self.team, path="alpha", type="folder", created_by=self.user, depth=1)

        # FILES (depth=1)
        FileSystem.objects.create(team=self.team, path="bFile.txt", type="feature_flag", created_by=self.user, depth=1)
        FileSystem.objects.create(team=self.team, path="Afile.txt", type="feature_flag", created_by=self.user, depth=1)

        url = f"/api/projects/{self.team.id}/file_system/?depth=1"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())

        paths = [item["path"] for item in resp.json()["results"]]
        self.assertEqual(
            paths,
            ["alpha", "beta", "Afile.txt", "bFile.txt"],  # folders first, then files, both A→Z ignoring case
        )

    def test_list_no_depth_case_insensitive_order_only(self):
        """
        Without ?depth the endpoint should ignore type and sort *everything*
        purely case-insensitively by path.
        """
        FileSystem.objects.create(team=self.team, path="beta", type="folder", created_by=self.user, depth=1)
        FileSystem.objects.create(team=self.team, path="alpha", type="folder", created_by=self.user, depth=1)
        FileSystem.objects.create(team=self.team, path="bFile.txt", type="feature_flag", created_by=self.user, depth=1)
        FileSystem.objects.create(team=self.team, path="Afile.txt", type="feature_flag", created_by=self.user, depth=1)

        resp = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())

        paths = [item["path"] for item in resp.json()["results"]]
        # Pure case-insensitive alphabetical order, regardless of type
        self.assertEqual(paths, ["Afile.txt", "alpha", "beta", "bFile.txt"])

    @parameterized.expand([("type=dashboard",), ("type__startswith=dashboard",)])
    def test_typed_list_orders_by_own_views_with_unviewed_last(self, type_filter: str) -> None:
        files = [
            FileSystem.objects.create(team=self.team, path=f"Dashboard {index}", type="dashboard", ref=str(index))
            for index in range(3)
        ]
        FileSystemViewLog.objects.create(
            team=self.team, user=self.user, type="dashboard", ref="0", viewed_at="2026-09-01T00:00:00Z"
        )
        FileSystemViewLog.objects.create(
            team=self.team, user=self.user, type="dashboard", ref="1", viewed_at="2026-09-02T00:00:00Z"
        )
        other_user = User.objects.create_and_join(self.organization, "viewer@example.com", "password")
        FileSystemViewLog.objects.create(
            team=self.team, user=other_user, type="dashboard", ref="2", viewed_at="2026-09-03T00:00:00Z"
        )
        files.append(FileSystem.objects.create(team=self.team, path="Dashboard copy", type="dashboard", ref="0"))
        files.extend(
            FileSystem.objects.create(
                team=self.team, path=f"Dashboard unseen {index}", type="dashboard", ref=f"unseen-{index}"
            )
            for index in range(2)
        )
        FileSystem.objects.create(team=self.team, path="Excluded", type="dashboard", ref="excluded")
        FileSystemViewLog.objects.create(
            team=self.team, user=self.user, type="dashboard", ref="excluded", viewed_at="2026-09-04T00:00:00Z"
        )
        base = f"/api/projects/{self.team.id}/file_system/?{type_filter}&search=name:Dashboard&order_by="
        for ordering, expected in [("-last_viewed_at", [1, 3, 0, 5, 4, 2]), ("last_viewed_at", [3, 0, 1, 5, 4, 2])]:
            next_url = f"{base}{ordering}&limit=2"
            results = []
            while next_url:
                response = self.client.get(next_url)
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
                data = response.json()
                self.assertEqual(data["count"], 6)
                results.extend(data["results"])
                next_url = data["next"]
            self.assertEqual([row["id"] for row in results], [str(files[index].id) for index in expected])
            self.assertTrue(all(row["last_viewed_at"] is None for row in results[-3:]))
            self.assertTrue(all(row["last_viewed_at"] for row in results[:-3]))

    def test_list_order_by_created_at(self):
        # Create items in chronological order
        with time_machine.travel("2020-01-01 10:00:00", tick=False):
            file_1 = FileSystem.objects.create(team=self.team, path="File_1", type="feature_flag", created_by=self.user)
        with time_machine.travel("2020-01-02 10:00:00", tick=False):
            file_2 = FileSystem.objects.create(team=self.team, path="File_2", type="feature_flag", created_by=self.user)
        with time_machine.travel("2020-01-03 10:00:00", tick=False):
            file_3 = FileSystem.objects.create(team=self.team, path="File_3", type="feature_flag", created_by=self.user)

        # Query with descending order
        url = f"/api/projects/{self.team.id}/file_system/?order_by=-created_at"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        results = response.json()["results"]
        # Expect the newest (file_3) first, then file_2, then file_1
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]["id"], str(file_3.id))
        self.assertEqual(results[1]["id"], str(file_2.id))
        self.assertEqual(results[2]["id"], str(file_1.id))

        # Query with ascending order
        url = f"/api/projects/{self.team.id}/file_system/?order_by=created_at"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        results = response.json()["results"]
        # Expect the oldest (file_1) first, then file_2, then file_3
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]["id"], str(file_1.id))
        self.assertEqual(results[1]["id"], str(file_2.id))
        self.assertEqual(results[2]["id"], str(file_3.id))

    def test_search_path_token(self):
        """
        `path:<txt>` must match items whose *parent* segment contains <txt>.
        """
        FileSystem.objects.create(
            team=self.team, path="Analytics/Reports/Q1.txt", type="feature_flag", created_by=self.user
        )
        FileSystem.objects.create(
            team=self.team, path="Analytics/Other/Q2.txt", type="feature_flag", created_by=self.user
        )

        url = f"/api/projects/{self.team.id}/file_system/?search=path:Reports"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["path"], "Analytics/Reports/Q1.txt")

    def test_search_name_token(self):
        """
        `name:<txt>` must match on the last segment only.
        """
        FileSystem.objects.create(
            team=self.team, path="Marketing/Plan/Q1 Overview.pdf", type="feature_flag", created_by=self.user
        )
        FileSystem.objects.create(
            team=self.team, path="Marketing/Plan/Q2-Summary.pdf", type="feature_flag", created_by=self.user
        )

        url = f"/api/projects/{self.team.id}/file_system/?search=name:Overview"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["path"], "Marketing/Plan/Q1 Overview.pdf")

    def test_search_user_full_name(self):
        """
        `user:"Paul Duncan"` must match items created by that user (first + last).
        """
        paul = User.objects.create_and_join(
            self.organization, "paul@example.com", "pwd", first_name="Paul", last_name="Duncan"
        )
        FileSystem.objects.create(team=self.team, path="Docs/PaulFile.txt", type="feature_flag", created_by=paul)
        FileSystem.objects.create(team=self.team, path="Docs/OtherFile.txt", type="feature_flag", created_by=self.user)

        url = f'/api/projects/{self.team.id}/file_system/?search=user:"Paul Duncan"'
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["path"], "Docs/PaulFile.txt")

    def test_search_user_me_shortcut(self):
        """
        `user:me` must return only items created by the currently authenticated user.
        """
        FileSystem.objects.create(team=self.team, path="Mine.txt", type="feature_flag", created_by=self.user)
        other = User.objects.create_and_join(self.organization, "someone@ph.com", "pwd")
        FileSystem.objects.create(team=self.team, path="Theirs.txt", type="feature_flag", created_by=other)

        url = f"/api/projects/{self.team.id}/file_system/?search=user:me"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["path"], "Mine.txt")

    def test_search_negation_and_combination(self):
        """
        Negated tokens (`-path:` etc.) must exclude matches and AND-combine with positives.
        """
        FileSystem.objects.create(
            team=self.team, path="Current/Reports/Now.txt", type="feature_flag", created_by=self.user
        )
        FileSystem.objects.create(team=self.team, path="Old/Reports/Old.txt", type="feature_flag", created_by=self.user)

        url = f"/api/projects/{self.team.id}/file_system/?search=path:Reports+-path:Old"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["path"], "Current/Reports/Now.txt")

    def test_search_type_prefix_token(self):
        """
        `type:<prefix>/` must act like startswith on the type field.
        """
        FileSystem.objects.create(team=self.team, path="Doc1", type="doc/file", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Doc2", type="doc/image", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Img1", type="img", created_by=self.user)

        url = f"/api/projects/{self.team.id}/file_system/?search=type:doc/"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        paths = {item["path"] for item in resp.json()["results"]}
        self.assertSetEqual(paths, {"Doc1", "Doc2"})

    def test_meta_sync_create_or_update_file(self):
        """
        When `create_or_update_file` is called with explicit `created_at`
        and `created_by_id`, those values must be stored both in the top-level
        columns *and* duplicated inside the `meta` dictionary.
        Updating the same file a second time must overwrite the fields.
        """
        from datetime import datetime

        from posthog.models.file_system.file_system import FileSystem, create_or_update_file

        # Fixed timestamp for determinism
        ts_1 = datetime(2021, 5, 4, 12, 34, 56, tzinfo=UTC)
        path = "Synced/Item.txt"

        create_or_update_file(
            team=self.team,
            base_folder="Synced",
            name="Item.txt",
            file_type="feature_flag",
            ref="Ref-123",
            href="/any",
            meta={"created_at": ts_1.isoformat(), "created_by": self.user.pk},
            created_at=ts_1,
            created_by_id=self.user.pk,
        )

        fs = FileSystem.objects.get(team=self.team, path=path)
        self.assertEqual(fs.created_by_id, self.user.pk)
        self.assertEqual(fs.created_at, ts_1)
        assert fs.meta is not None
        self.assertEqual(fs.meta["created_by"], self.user.pk)
        self.assertEqual(fs.meta["created_at"], ts_1.isoformat())

        # Second update – should overwrite timestamps
        ts_2 = datetime(2021, 6, 1, 9, 0, 0, tzinfo=UTC)

        create_or_update_file(
            team=self.team,
            base_folder="Synced",
            name="Item.txt",
            file_type="feature_flag",
            ref="Ref-123",
            href="/any",
            meta={"created_at": ts_2.isoformat(), "created_by": self.user.pk},
            created_at=ts_2,
            created_by_id=self.user.pk,
        )

        fs.refresh_from_db()
        self.assertEqual(fs.created_at, ts_2)
        assert fs.meta is not None
        self.assertEqual(fs.meta["created_at"], ts_2.isoformat())

    def test_meta_sync_via_unfiled_endpoint(self):
        """
        The `/file_system/unfiled/` endpoint must copy the source object's
        `created_at` and `created_by` into both the FileSystem columns and the
        `meta` dict.
        """
        from django.utils import timezone

        # Create a FeatureFlag at a known moment in time
        with time_machine.travel("2023-02-10 15:00:00", tick=False):
            flag = FeatureFlag.objects.create(team=self.team, key="Synced-Flag", created_by=self.user)

        FileSystem.objects.all().delete()

        # Trigger unfiled sync
        resp = self.client.get(f"/api/projects/{self.team.id}/file_system/unfiled/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        self.assertEqual(resp.json()["count"], 1)

        fs = FileSystem.objects.exclude(type="folder").get()

        # created_at matches (ignore possible micro-second differences)
        self.assertEqual(
            timezone.make_naive(fs.created_at, UTC).replace(microsecond=0),
            timezone.make_naive(flag.created_at, UTC).replace(microsecond=0),
        )
        self.assertEqual(fs.created_by_id, flag.created_by_id)

        # meta mirrors those values
        assert fs.meta is not None
        self.assertEqual(fs.meta.get("created_by"), flag.created_by_id)
        self.assertTrue(fs.meta.get("created_at").startswith(flag.created_at.isoformat().replace("T", " ")[:19]))

    def test_search_with_slash_inside_segment(self):
        r"""
        A path segment that originally contained “/” is stored as “\/”.
        Plain-text searches such as 'go/revenue', 'banana/go', or the full
        'banana/go/revenue' must still find the item.
        """
        # This is the path PostHog generates for   Banana   /   go/revenue
        FileSystem.objects.create(
            team=self.team,
            path="Banana/go\\/revenue",  # ← stored form, depth = 2
            depth=2,
            type="feature_flag",
            created_by=self.user,
        )

        base = f"/api/projects/{self.team.id}/file_system/?search="
        for query in ["go/revenue", "banana/go", "banana/go/revenue"]:
            resp = self.client.get(base + query)
            self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
            self.assertEqual(resp.json()["count"], 1, f"Failed for query: {query}")
            self.assertEqual(resp.json()["results"][0]["path"], "Banana/go\\/revenue")

    def test_search_allows_apostrophes(self):
        """
        Plain-text tokens that contain apostrophes should not trigger a search parser error.
        """
        FileSystem.objects.create(
            team=self.team,
            path="What's my homepage",
            type="feature_flag",
            created_by=self.user,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/",
            {"search": "what's home"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["path"], "What's my homepage")


@pytest.mark.ee  # Mark these tests to run only if EE code is available (for AccessControl)
class TestFileSystemAPIAdvancedPermissions(APIBaseTest):
    """
    These tests confirm that 'filter_and_annotate_file_system_queryset' actually
    excludes items marked 'none' from the user's perspective, triggers 404 on
    detail endpoints, etc., unless the user is the creator, staff, or project admin.
    """

    def setUp(self):
        super().setUp()
        # Enable access control & role-based access
        self.organization.available_product_features = [
            {"key": "access_control", "name": "access_control"},
            {"key": "role_based_access", "name": "role_based_access"},
        ]
        self.organization.save()

        # Make our main user NOT staff => must rely on feature flag or ACL
        self.user.is_staff = False
        self.user.save()

        # Another user in the same organization
        self.other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "testpass")

        # Create two files:
        # file_a => (type="dashboard", ref=str(dashboard_a.id))
        # file_b => (type="dashboard", ref=str(dashboard_b.id))
        # That way, we can create AccessControl rows that match resource="dashboard"
        dashboard_a = Dashboard.objects.create(team=self.team, name="FileA", created_by=self.user)
        dashboard_b = Dashboard.objects.create(team=self.team, name="FileB", created_by=self.user)
        self.file_a = FileSystem.objects.create(
            team=self.team,
            path="Docs/FileA",
            depth=2,
            type="dashboard",
            ref=str(dashboard_a.id),
            created_by=self.user,
        )
        self.file_b = FileSystem.objects.create(
            team=self.team,
            path="Docs/FileB",
            depth=2,
            type="dashboard",
            ref=str(dashboard_b.id),
            created_by=self.other_user,
        )
        self.folder = FileSystem.objects.create(
            team=self.team,
            path="Docs",
            depth=2,
            type="folder",
            created_by=self.user,
        )

    def _create_access_control(
        self, resource, resource_id, access_level, organization_member=None, role=None, team=None
    ):
        """
        Helper to create an AccessControl row. Defaults to self.team.
        """
        return AccessControl.objects.create(
            team=team or self.team,
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member=organization_member,
            role=role,
        )

    # A second environment in the same project. The tree lists rows from every environment, so
    # access resolution has to hold across that boundary, not just within self.team.
    def _create_sibling_team(self) -> Team:
        return Team.objects.create(project=self.project, organization=self.organization, name="Env-2")

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_most_viewed_skips_items_whose_backing_object_the_caller_cannot_view(self, _mock_flag: MagicMock) -> None:
        denied_dashboard = Dashboard.objects.create(team=self.team, name="Denied", created_by=self.other_user)
        # The caller filed this row, which the tree filter lets through, but the dashboard denies them.
        FileSystem.objects.create(
            team=self.team, path="Docs/Denied", type="dashboard", ref=str(denied_dashboard.id), created_by=self.user
        )
        self._create_access_control("dashboard", str(denied_dashboard.id), "none")
        notebook = Notebook.objects.create(team=self.team, title="Hidden", created_by=self.other_user)
        FileSystem.objects.create(
            team=self.team, path="Docs/Hidden", type="notebook", ref=notebook.short_id, created_by=self.other_user
        )
        self._create_access_control("notebook", None, "none")
        now = timezone.now()
        # The hidden items have more viewers, so they rank above the visible dashboard.
        for item_type, ref, viewers in (
            ("dashboard", str(self.file_b.ref), [self.other_user]),
            ("dashboard", str(denied_dashboard.id), [self.other_user, self.user]),
            ("notebook", notebook.short_id, [self.other_user, self.user]),
        ):
            for viewer in viewers:
                FileSystemViewLog.objects.create(
                    team=self.team,
                    user=viewer,
                    type=item_type,
                    ref=ref,
                    viewed_at=now - timedelta(hours=1),
                    view_days=[now.date()],
                )
        url = f"/api/projects/{self.team.id}/file_system/most_viewed/"

        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual([item["ref"] for item in response.json()], [self.file_b.ref])
        self.assertEqual([item["ref"] for item in self.client.get(url, {"limit": 1}).json()], [self.file_b.ref])

    @parameterized.expand(
        [
            (
                f"{file_type}_{caller}_{target}{'_shortcut' if shortcut else ''}",
                file_type,
                caller,
                target,
                query,
                shortcut,
            )
            for file_type in ("hog_flow", "message_template")
            for caller in ("workflow_viewer", "token_without_workflow_scopes")
            for target, query, shortcut in (
                ("file", "", False),
                ("file", "", True),
                ("folder", "", False),
                ("folder", "", True),
                ("folder", "?recursive=false", False),
            )
        ]
    )
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_a_hand_filed_row_of_an_unfiled_type_survives_a_delete_without_workflow_write_access(
        self, _name: str, file_type: str, caller: str, target: str, query: str, shortcut: bool, _mock_flag: MagicMock
    ) -> None:
        folder, row = self._create_hand_filed_row(file_type, shortcut=shortcut)
        headers: dict[str, str] = {}
        if caller == "workflow_viewer":
            self._create_access_control(resource="hog_flow", resource_id=None, access_level="viewer")
        else:
            key = self.create_personal_api_key_with_scopes(["file_system:read", "file_system:write"])
            headers["Authorization"] = f"Bearer {key}"
            self.client.logout()

        target_id = folder.pk if target == "folder" else row.pk
        response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{target_id}/{query}", headers=headers)

        expected: int
        if target == "file":
            expected = status.HTTP_404_NOT_FOUND
        else:
            expected = status.HTTP_409_CONFLICT if query else status.HTTP_400_BAD_REQUEST
        self.assertEqual(response.status_code, expected, response.content)
        self.assertNotIn(file_type, response.content.decode())
        self.assertTrue(FileSystem.objects.filter(pk=row.pk).exists())

    @parameterized.expand(
        [
            (f"{file_type}_{caller}", file_type, caller)
            for file_type in ("hog_flow", "message_template")
            for caller in ("member", "member_without_workflow_access")
        ]
    )
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_a_hand_filed_row_of_an_unfiled_type_stays_out_of_every_tree_read(
        self, _name: str, file_type: str, caller: str, _mock_flag: MagicMock
    ) -> None:
        folder, row = self._create_hand_filed_row(file_type)
        if caller == "member_without_workflow_access":
            self._create_access_control(resource="hog_flow", resource_id=None, access_level="none")
        base = f"/api/projects/{self.team.id}/file_system"

        reads = {
            "list_by_type": self.client.get(f"{base}/?type={file_type}"),
            "list_by_parent": self.client.get(f"{base}/?parent=Hand%20filed"),
            "search": self.client.get(f"{base}/search/?search=Welcome"),
            "folder_count": self.client.post(f"{base}/{folder.pk}/count/"),
        }
        retrieved = self.client.get(f"{base}/{row.pk}/")

        for name, response in reads.items():
            self.assertEqual(response.status_code, status.HTTP_200_OK, (name, response.content))
            self.assertNotIn(str(row.pk), response.content.decode(), name)
        self.assertEqual(retrieved.status_code, status.HTTP_404_NOT_FOUND, retrieved.content)

    @parameterized.expand(
        [
            (f"{file_type}_{write}", file_type, write)
            for file_type in ("hog_flow", "message_template")
            for write in ("patch_to_shortcut", "move", "move_folder", "link_file", "link_folder")
        ]
    )
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_a_hand_filed_row_of_an_unfiled_type_cannot_be_changed_or_copied_by_a_file_system_token(
        self, _name: str, file_type: str, write: str, _mock_flag: MagicMock
    ) -> None:
        folder, row = self._create_hand_filed_row(file_type)
        key = self.create_personal_api_key_with_scopes(["file_system:read", "file_system:write"])
        self.client.logout()
        headers = {"Authorization": f"Bearer {key}"}
        base = f"/api/projects/{self.team.id}/file_system"

        if write == "patch_to_shortcut":
            self.client.patch(f"{base}/{row.pk}/", {"shortcut": True}, format="json", headers=headers)
        elif write in ("move", "move_folder"):
            source, new_path = (row, "Moved/Welcome") if write == "move" else (folder, "Moved")
            self.client.post(f"{base}/{source.pk}/move/", {"new_path": new_path}, format="json", headers=headers)
        else:
            source, new_path = (row, "Copied/Welcome") if write == "link_file" else (folder, "Copied")
            self.client.post(f"{base}/{source.pk}/link/", {"new_path": new_path}, format="json", headers=headers)

        self.assertEqual(list(FileSystem.objects.filter(type=file_type).values_list("pk", flat=True)), [row.pk])
        self.assertTrue(FileSystem.objects.filter(pk=row.pk, path="Hand filed/Welcome", shortcut=False).exists())
        if write == "move_folder":
            self.assertFalse(FileSystem.objects.filter(path="Hand filed", type="folder").exists())

    @parameterized.expand(
        [
            (f"{file_type}_{repair}", file_type, repair)
            for file_type in ("hog_flow", "message_template")
            for repair in ("unfiled_listing", "folder_shortcut_delete")
        ]
    )
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_a_hand_filed_row_of_an_unfiled_type_gets_no_folder_from_the_tree_repair(
        self, _name: str, file_type: str, repair: str, _mock_flag: MagicMock
    ) -> None:
        row = FileSystem.objects.create(
            team=self.team,
            path="Unlisted plans/Welcome",
            depth=1,
            type=file_type,
            ref="0190a1b2-0000-7000-8000-000000000002",
            created_by=self.other_user,
        )
        base = f"/api/projects/{self.team.id}/file_system"

        if repair == "unfiled_listing":
            response = self.client.get(f"{base}/unfiled/")
            expected: int = status.HTTP_200_OK
        else:
            pinned = FileSystem.objects.create(
                team=self.team, path="Unlisted plans", depth=1, type="folder", shortcut=True, created_by=self.user
            )
            response = self.client.delete(f"{base}/{pinned.pk}/")
            expected = status.HTTP_204_NO_CONTENT

        self.assertEqual(response.status_code, expected, response.content)
        self.assertFalse(FileSystem.objects.filter(path="Unlisted plans").exists())
        self.assertTrue(FileSystem.objects.filter(pk=row.pk, depth=1).exists())

    def _create_hand_filed_row(self, file_type: str, *, shortcut: bool = False) -> tuple[FileSystem, FileSystem]:
        folder = FileSystem.objects.create(
            team=self.team, path="Hand filed", depth=1, type="folder", created_by=self.other_user
        )
        row = FileSystem.objects.create(
            team=self.team,
            path="Hand filed/Welcome",
            depth=2,
            type=file_type,
            ref="0190a1b2-0000-7000-8000-000000000002",
            shortcut=shortcut,
            meta={"name": "Welcome"},
            created_by=self.other_user,
        )
        return folder, row

    @parameterized.expand([("frequent",), ("most_viewed",)])
    @patch("posthoganalytics.feature_enabled", return_value=True)
    @time_machine.travel("2026-03-15T12:00:00Z", tick=False)
    def test_ranked_files_filter_access_before_selecting_top_items(self, action: str, mock_flag: MagicMock) -> None:
        assert self.file_b.ref is not None
        Dashboard.objects.filter(id=self.file_b.ref).update(created_by=self.other_user)
        FileSystem.objects.filter(team=self.team, type="dashboard", ref=self.file_b.ref).update(
            created_by=self.other_user
        )
        self._create_access_control(resource="dashboard", resource_id=self.file_b.ref, access_level="none")
        now = timezone.now()
        for entry, days in ((self.file_a, [1, 2]), (self.file_b, [0, 1, 2, 3])):
            assert entry.ref is not None
            FileSystemViewLog.objects.create(
                team=self.team,
                user=self.user,
                type=entry.type,
                ref=entry.ref,
                viewed_at=now - timedelta(days=min(days)),
                view_days=[(now - timedelta(days=day)).date() for day in days],
            )
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/{action}/", {"limit": 1})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([item["ref"] for item in response.json()], [self.file_a.ref])

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_tag_filter_skips_objects_the_user_cannot_see(self, mock_flag: MagicMock) -> None:
        """A row the user filed against an object they are denied survives access filtering, and
        `_add_object_types` withholds that object's tags. The tag filter has to withhold it too, or the
        tag can be read back from which filter values return the row."""
        hidden = Dashboard.objects.create(team=self.team, name="Hidden", created_by=self.other_user)
        # Carries the same tag and stays visible, so an over-eager access filter fails this test too.
        visible = Dashboard.objects.create(team=self.team, name="Visible", created_by=self.other_user)
        tag = Tag.objects.create(name="secret", team=self.team)
        for dashboard in (hidden, visible):
            TaggedItem.objects.create(
                tag=tag,
                team=self.team,
                content_type=ContentType.objects.get_for_model(Dashboard),
                object_id=dashboard.id,
            )
            FileSystem.objects.create(
                team=self.team,
                path=f"Docs/{dashboard.name}",
                depth=2,
                type="dashboard",
                ref=str(dashboard.id),
                created_by=self.user,
            )
        self._create_access_control(resource="dashboard", resource_id=str(hidden.id), access_level="none")
        base = f"/api/projects/{self.team.id}/file_system/"

        unfiltered = self.client.get(base, {"type": "dashboard", "include_tags": "true"})
        self.assertEqual(unfiltered.status_code, status.HTTP_200_OK, unfiltered.content)
        rows = {item["ref"]: item for item in unfiltered.json()["results"]}
        self.assertIn(str(hidden.id), rows, "the row itself stays listed, because this user filed it")
        self.assertEqual(rows[str(hidden.id)]["meta"].get("tags", []), [], "its tags are withheld already")

        filtered = self.client.get(base, {"type": "dashboard", "tags": json.dumps(["secret"])})
        self.assertEqual(filtered.status_code, status.HTTP_200_OK, filtered.content)
        refs = {item["ref"] for item in filtered.json()["results"]}
        self.assertNotIn(str(hidden.id), refs, "a withheld tag must not be inferable from the filter")
        self.assertIn(str(visible.id), refs, "the filter must still return tagged objects the user can see")

    @parameterized.expand([("no_access_control", None, True), ("none_access", "none", False)])
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_search_by_id_respects_access_control(
        self, _name: str, access_level: str | None, visible: bool, mock_flag: MagicMock
    ) -> None:
        FileSystem.objects.create(
            team=self.team, path="Unfiled/Checkout redesign", type="experiment", ref="4821", created_by=self.other_user
        )
        if access_level:
            self._create_access_control(resource="experiment", resource_id="4821", access_level=access_level)

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/search/", {"search": "4821"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        refs = [item["entry"]["ref"] for item in response.json()["results"]]
        self.assertEqual(refs, ["4821"] if visible else [])

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_list_excludes_items_with_none_access(self, mock_flag):
        self._create_access_control(resource="dashboard", resource_id=self.file_b.ref, access_level="none")
        # The user is not staff, not the creator of file_b => 'none' should exclude it

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()

        # We'll see Docs/FileA but not Docs/FileB
        paths = {item["path"] for item in data["results"]}
        self.assertIn("Docs/FileA", paths)
        self.assertNotIn("Docs/FileB", paths)

        # Meanwhile, the other_user is the creator of file_b => they can see it
        self.client.force_login(self.other_user)
        response2 = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(response2.status_code, status.HTTP_200_OK, response2.json())
        data2 = response2.json()
        paths2 = {item["path"] for item in data2["results"]}
        # other_user sees both items, since file_a is not blocked, file_b is created_by them
        self.assertIn("Docs/FileA", paths2)
        self.assertIn("Docs/FileB", paths2)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_destroy_excludes_none_access_objects(self, mock_flag):
        self._create_access_control(resource="dashboard", resource_id=self.file_b.ref, access_level="none")

        # Attempt to delete file_b => expect 404 because user doesn't see it
        url = f"/api/projects/{self.team.id}/file_system/{self.file_b.id}/"
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Confirm we can still delete file_a (which isn't restricted).
        url_a = f"/api/projects/{self.team.id}/file_system/{self.file_a.id}/"
        resp_a = self.client.delete(url_a)
        self.assertEqual(resp_a.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(FileSystem.objects.filter(pk=self.file_a.pk).exists())

        folder_response = self.client.delete(
            f"/api/projects/{self.team.id}/file_system/{self.folder.pk}/?recursive=false"
        )
        self.assertEqual(folder_response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(FileSystem.objects.filter(pk=self.file_b.pk).exists())

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_move_excludes_none_access_objects(self, mock_flag):
        self._create_access_control(resource="dashboard", resource_id=self.file_b.ref, access_level="none")
        url = f"/api/projects/{self.team.id}/file_system/{self.file_b.id}/move"
        resp = self.client.post(url, {"new_path": "NewDocs/FileB"})
        # Because user doesn't see file_b => 404
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_link_and_count_on_none_access(self, mock_flag):
        self._create_access_control(resource="dashboard", resource_id=self.file_b.ref, access_level="none")

        # link
        link_url = f"/api/projects/{self.team.id}/file_system/{self.file_b.id}/link"
        resp_link = self.client.post(link_url, {"new_path": "Anywhere/FileBCopy"})
        self.assertEqual(resp_link.status_code, status.HTTP_404_NOT_FOUND)

        count_url = f"/api/projects/{self.team.id}/file_system/{self.folder.id}/count"
        resp = self.client.post(count_url)
        self.assertEqual(resp.json()["count"], 1)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_project_admin_override_none_access(self, mock_flag):
        # Mark file_b => none for everyone
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            resource_id=self.file_b.ref,
            access_level="none",
        )
        # Confirm by default we don't see file_b
        list_url = f"/api/projects/{self.team.id}/file_system/"
        resp = self.client.get(list_url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        paths = {item["path"] for item in resp.json()["results"]}
        self.assertNotIn("Docs/FileB", paths)

        # Now give the user "admin" on the entire project
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            access_level="admin",
        )

        # Re-list => user can see file_b now
        resp2 = self.client.get(list_url)
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        paths2 = {item["path"] for item in resp2.json()["results"]}
        self.assertIn("Docs/FileB", paths2)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_staff_user_sees_all_despite_none(self, mock_flag):
        # Mark the user staff => skip ACL
        self.user.is_staff = True
        self.user.save()

        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            resource_id=self.file_b.ref,
            access_level="none",
        )
        list_url = f"/api/projects/{self.team.id}/file_system/"
        resp = self.client.get(list_url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        paths = {item["path"] for item in resp.json()["results"]}

        # staff user sees everything
        self.assertIn("Docs/FileA", paths)
        self.assertIn("Docs/FileB", paths)

    @parameterized.expand([("path",), ("-path",)])
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_list_annotates_resolved_user_access_level(self, order_by, mock_flag):
        blocked_dashboard = Dashboard.objects.create(team=self.team, name="Blocked", created_by=self.other_user)
        FileSystem.objects.create(
            team=self.team,
            path="Docs/Blocked",
            depth=2,
            type="dashboard",
            ref=str(blocked_dashboard.pk),
            created_by=self.other_user,
        )
        owned_dashboard = Dashboard.objects.create(team=self.team, name="Owned", created_by=self.user)
        moved = FileSystem.objects.filter(team=self.team, type="dashboard", ref=str(owned_dashboard.pk)).update(
            path="Docs/Owned", depth=2
        )
        self.assertEqual(moved, 1)
        # Another spelling of the same pk, filed by someone else. Either order of the two rows
        # must resolve both to the owner's level.
        FileSystem.objects.create(
            team=self.team,
            path="Docs/Owned copy",
            depth=2,
            type="dashboard",
            ref=f"0{owned_dashboard.pk}",
            created_by=self.other_user,
        )
        # Resource-level "none" doesn't exclude rows from the tree, so the annotation is
        # what tells the UI to grey them out
        self._create_access_control(resource="dashboard", resource_id=None, access_level="none")

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?order_by={order_by}")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        levels = {item["path"]: item["user_access_level"] for item in response.json()["results"]}
        self.assertEqual(levels["Docs/FileA"], "manager")  # creator keeps access
        # file_b's tree row was created by someone else, but the user created the dashboard itself
        self.assertEqual(levels["Docs/FileB"], "manager")
        self.assertEqual(levels["Docs/Blocked"], "none")
        self.assertEqual(levels["Docs/Owned"], "manager")
        self.assertEqual(levels["Docs/Owned copy"], "manager")
        self.assertIsNone(levels["Docs"])  # folders have no access controls

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_annotates_short_id_refs_via_pk_keyed_grants(self, mock_flag):
        insight = Insight.objects.create(team=self.team, name="Granted insight", created_by=self.other_user)
        FileSystem.objects.create(
            team=self.team,
            path="Docs/Granted insight",
            depth=2,
            type="insight",
            ref=insight.short_id,
            created_by=self.other_user,
        )
        self._create_access_control(resource="insight", resource_id=None, access_level="none")
        membership = OrganizationMembership.objects.get(organization=self.organization, user=self.user)
        # AccessControl rows are keyed by pk while insight file system refs are short_ids
        self._create_access_control(
            resource="insight",
            resource_id=str(insight.pk),
            access_level="viewer",
            organization_member=membership,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/file_system/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        levels = {item["path"]: item["user_access_level"] for item in response.json()["results"]}
        self.assertEqual(levels["Docs/Granted insight"], "viewer")

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_access_level_annotation_queries_do_not_scale_with_rows(self, mock_flag):
        def create_entries(suffix: str) -> None:
            dashboard = Dashboard.objects.create(team=self.team, name=f"D{suffix}", created_by=self.other_user)
            insight = Insight.objects.create(team=self.team, name=f"I{suffix}", created_by=self.other_user)
            FileSystem.objects.create(
                team=self.team,
                path=f"Docs/D{suffix}",
                depth=2,
                type="dashboard",
                ref=str(dashboard.pk),
                created_by=self.other_user,
            )
            FileSystem.objects.create(
                team=self.team,
                path=f"Docs/I{suffix}",
                depth=2,
                type="insight",
                ref=insight.short_id,
                created_by=self.other_user,
            )

        create_entries("1")
        list_url = f"/api/projects/{self.team.id}/file_system/"
        self.client.get(list_url)  # warm up session-dependent queries

        # Clear the ref->pk cache before each measurement so both runs exercise the cold path
        # (a single batched translation query) - otherwise a warm cache would skip it entirely
        # and the counts would differ for cache-warmth reasons rather than row count.
        cache.clear()
        with CaptureQueriesContext(connection) as small_ctx:
            self.client.get(list_url)

        for i in range(2, 6):
            create_entries(str(i))

        cache.clear()
        with CaptureQueriesContext(connection) as large_ctx:
            self.client.get(list_url)

        self.assertEqual(len(small_ctx), len(large_ctx))

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_warm_ref_pk_cache_skips_short_id_translation_query(self, mock_flag):
        insight = Insight.objects.create(team=self.team, name="Cached insight", created_by=self.other_user)
        FileSystem.objects.create(
            team=self.team,
            path="Docs/Cached insight",
            depth=2,
            type="insight",
            ref=insight.short_id,
            created_by=self.other_user,
        )
        membership = OrganizationMembership.objects.get(organization=self.organization, user=self.user)
        # Granted by pk, while the file system ref is the short_id - so resolving it needs the translation
        self._create_access_control(
            resource="insight",
            resource_id=str(insight.pk),
            access_level="viewer",
            organization_member=membership,
        )
        list_url = f"/api/projects/{self.team.id}/file_system/"
        self.client.get(list_url)  # warm up session-dependent queries

        cache.clear()
        with CaptureQueriesContext(connection) as cold_ctx:
            cold = self.client.get(list_url)
        with CaptureQueriesContext(connection) as warm_ctx:
            warm = self.client.get(list_url)

        # Access level is resolved identically whether the pk came from the DB or the cache
        cold_level = {i["path"]: i["user_access_level"] for i in cold.json()["results"]}["Docs/Cached insight"]
        warm_level = {i["path"]: i["user_access_level"] for i in warm.json()["results"]}["Docs/Cached insight"]
        self.assertEqual(cold_level, "viewer")
        self.assertEqual(warm_level, "viewer")
        # The warm request skips the short_id->pk translation query the cold request had to run
        self.assertLess(len(warm_ctx), len(cold_ctx))

    def _grant_to_user(
        self, resource: str, resource_id: str, access_level: str, team: Team | None = None
    ) -> AccessControl:
        membership = OrganizationMembership.objects.get(organization=self.organization, user=self.user)
        return self._create_access_control(
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member=membership,
            team=team,
        )

    # Replaces the auto-filed tree rows for an object with a single entry, because deleting an
    # entry only reaches the backing object once it is the last row referencing it.
    def _sole_entry_for(self, *, file_type: str, ref: str, path: str, team: Team | None = None) -> FileSystem:
        team = team or self.team
        FileSystem.objects.filter(team=team, type=file_type, ref=ref).delete()
        return FileSystem.objects.create(
            team=team,
            path=path,
            depth=len(path.split("/")),
            type=file_type,
            ref=ref,
            created_by=self.other_user,
        )

    @parameterized.expand([("the_entry_itself",), ("an_ancestor_folder",)])
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_destroy_requires_editor_access_to_the_backing_object(self, target, mock_flag):
        dashboard = Dashboard.objects.create(team=self.team, name="Viewer only", created_by=self.other_user)
        entry = self._sole_entry_for(file_type="dashboard", ref=str(dashboard.pk), path="Docs/Viewer only")
        self._grant_to_user("dashboard", str(dashboard.pk), "viewer")

        delete_id = entry.id if target == "the_entry_itself" else self.folder.id
        response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{delete_id}/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        dashboard.refresh_from_db()
        self.assertFalse(dashboard.deleted)
        self.assertTrue(FileSystem.objects.filter(pk=entry.pk).exists())

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_folder_delete_leaves_an_object_a_row_points_to_only_after_the_check(self, mock_flag):
        checked = Dashboard.objects.create(team=self.team, name="Checked", created_by=self.user)
        unchecked = Dashboard.objects.create(team=self.team, name="Unchecked", created_by=self.other_user)
        entry = self._sole_entry_for(file_type="dashboard", ref=str(checked.pk), path="Docs/Checked")
        self._grant_to_user("dashboard", str(unchecked.pk), "viewer")
        retargeted: list[str] = []

        def retarget_before_the_lock(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            if not retargeted and 'FROM "posthog_filesystem"' in sql and "FOR UPDATE" in sql:
                retargeted.append(sql)
                FileSystem.objects.filter(pk=entry.pk).update(ref=str(unchecked.pk))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(retarget_before_the_lock):
            response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{self.folder.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.content)
        self.assertTrue(retargeted)
        unchecked.refresh_from_db()
        self.assertFalse(unchecked.deleted)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_retyping_a_row_stores_its_ref_in_the_form_deletes_count(self, mock_flag):
        dashboard = Dashboard.objects.create(team=self.team, name="Shared", created_by=self.user)
        entry = self._sole_entry_for(file_type="dashboard", ref=str(dashboard.pk), path="Docs/Shared")
        files_url = f"/api/projects/{self.team.id}/file_system/"
        copy = self.client.post(files_url, {"path": "Copy", "type": "custom", "ref": f"0000{dashboard.pk}"})
        self.assertEqual(copy.status_code, status.HTTP_201_CREATED, copy.content)

        retyped = self.client.patch(f"{files_url}{copy.json()['id']}/", {"type": "dashboard"})
        deleted = self.client.delete(f"{files_url}{entry.id}/")

        self.assertEqual([retyped.status_code, deleted.status_code], [200, 204], deleted.content)
        dashboard.refresh_from_db()
        self.assertFalse(dashboard.deleted)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_none_access_hides_entries_whose_ref_is_a_short_id(self, mock_flag):
        insight = Insight.objects.create(team=self.team, name="Denied insight", created_by=self.other_user)
        entry = self._sole_entry_for(file_type="insight", ref=insight.short_id, path="Docs/Denied insight")
        # AccessControl rows are always keyed by pk, while insight entries reference the short_id
        self._create_access_control(resource="insight", resource_id=str(insight.pk), access_level="none")

        list_response = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK, list_response.content)
        paths = {item["path"] for item in list_response.json()["results"]}
        self.assertNotIn("Docs/Denied insight", paths)

        delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{entry.id}/")
        self.assertEqual(delete_response.status_code, status.HTTP_404_NOT_FOUND, delete_response.content)

    @parameterized.expand([("notebook", "text/markdown"), ("insight", "application/sql")])
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_content_type_requires_access_to_the_backing_object(
        self, entry_type: str, content_type: str, mock_flag: MagicMock
    ) -> None:
        obj: Notebook | Insight
        if entry_type == "notebook":
            obj = Notebook.objects.create(
                team=self.team,
                created_by=self.other_user,
                content={"type": "doc", "content": [{"type": "ph-markdown-notebook", "attrs": {"markdown": "# Note"}}]},
            )
        else:
            obj = Insight.objects.create(
                team=self.team,
                created_by=self.other_user,
                query={"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": "select 1"}},
            )
        self._create_access_control(resource=entry_type, resource_id=str(obj.pk), access_level="none")
        entry = FileSystem.objects.create(
            team=self.team, path="Docs/Shortcut", depth=2, type=entry_type, ref=obj.short_id, created_by=self.user
        )
        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/", {"path": entry.path, "include_content_type": "true"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"][0]["meta"]["content_type"], "application/json")
        if entry_type == "insight":
            self.assertIsNone(response.json()["results"][0]["meta"]["insight_type"])

        self._grant_to_user(entry_type, str(obj.pk), "viewer")
        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/", {"path": entry.path, "include_content_type": "true"}
        )
        self.assertEqual(response.json()["results"][0]["meta"]["content_type"], content_type)
        if entry_type == "insight":
            self.assertEqual(response.json()["results"][0]["meta"]["insight_type"], "hog")

    def test_undo_delete_with_a_non_canonical_ref_restores_one_file_at_the_sent_path(self):
        flag = FeatureFlag.objects.create(
            team=self.team, key="restored-flag", name="Restored flag", created_by=self.user
        )
        flag.deleted = True
        flag.save()
        FileSystem.objects.filter(team=self.team, type="feature_flag", ref=str(flag.pk)).delete()

        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "feature_flag", "ref": f"+{flag.pk}", "path": "Launches/Restored flag"}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(
            list(FileSystem.objects.filter(team=self.team, type="feature_flag").values_list("ref", "path", "shortcut")),
            [(str(flag.pk), "Launches/Restored flag", False)],
        )

    @parameterized.expand(
        [
            ("report event", "$signals_report_ready", False),
            ("another internal event", "$activity_log_entry_created", True),
        ]
    )
    def test_undo_delete_keeps_a_destination_on_a_read_guarded_event_disabled(self, _name, event_id, enabled):
        # The destinations API checks the event's read access before a destination on it is turned on again.
        destination = HogFunction.objects.create(
            team=self.team,
            name="Inbox webhook",
            hog="return event",
            type=HogFunctionType.INTERNAL_DESTINATION,
            enabled=False,
            deleted=True,
            filters={"events": [{"id": event_id, "type": "events"}]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "hog_function/internal_destination", "ref": str(destination.id)}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        destination.refresh_from_db()
        self.assertEqual((destination.deleted, destination.enabled), (False, enabled))

    @parameterized.expand(
        [
            ("delete", "restricted", status.HTTP_403_FORBIDDEN),
            ("delete", "granted", status.HTTP_200_OK),
            ("restore", "restricted", status.HTTP_403_FORBIDDEN),
            ("restore", "granted", status.HTTP_200_OK),
        ]
    )
    def test_deleting_or_restoring_a_destination_follows_property_access(
        self, change: str, access: PropertyAccess, expected: int
    ) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)
        destination = HogFunction.objects.create(
            team=self.team, name="Webhook", hog="return event", type=HogFunctionType.DESTINATION
        )
        if change == "delete":
            entry = FileSystem.objects.get(team=self.team, type="hog_function/destination", ref=str(destination.id))
            response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{entry.id}/")
        else:
            HogFunction.objects.filter(pk=destination.pk).update(deleted=True)
            response = self.client.post(
                f"/api/projects/{self.team.id}/file_system/undo_delete/",
                {"items": [{"type": "hog_function/destination", "ref": str(destination.id)}]},
                format="json",
            )

        self.assertEqual(response.status_code, expected, response.content)
        destination.refresh_from_db()
        self.assertEqual(destination.deleted, (change == "delete") == (expected == status.HTTP_200_OK))

    @parameterized.expand(
        [
            ("delete_without_object_scope", "delete", [], status.HTTP_403_FORBIDDEN),
            ("delete_with_object_scope", "delete", ["hog_function:write"], status.HTTP_200_OK),
            ("restore_without_object_scope", "restore", [], status.HTTP_403_FORBIDDEN),
            ("restore_with_object_scope", "restore", ["hog_function:write"], status.HTTP_200_OK),
        ]
    )
    def test_a_file_system_token_needs_the_write_scope_of_each_object_it_deletes_or_restores(
        self, _name: str, change: str, object_scopes: list[str], expected: int
    ) -> None:
        destination = HogFunction.objects.create(
            team=self.team, name="Webhook", hog="return event", type=HogFunctionType.DESTINATION, enabled=False
        )
        key = self.create_personal_api_key_with_scopes(["file_system:read", "file_system:write", *object_scopes])
        self.client.logout()
        headers = {"Authorization": f"Bearer {key}"}
        if change == "delete":
            self._sole_entry_for(file_type="hog_function/destination", ref=str(destination.id), path="Docs/Webhook")
            response = self.client.delete(
                f"/api/projects/{self.team.id}/file_system/{self.folder.id}/?recursive=true", headers=headers
            )
        else:
            HogFunction.objects.filter(pk=destination.pk).update(deleted=True)
            response = self.client.post(
                f"/api/projects/{self.team.id}/file_system/undo_delete/",
                {"items": [{"type": "hog_function/destination", "ref": str(destination.id)}]},
                format="json",
                headers=headers,
            )

        self.assertEqual(response.status_code, expected, response.content)
        destination.refresh_from_db()
        changed = expected == status.HTTP_200_OK
        if change == "delete":
            self.assertEqual(destination.deleted, changed)
        else:
            self.assertEqual((destination.deleted, destination.enabled), (not changed, changed))

    def test_undo_delete_refuses_an_object_that_is_not_deleted(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="paused-flag",
            name="Paused flag",
            active=False,
            created_by=self.other_user,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "feature_flag", "ref": str(flag.pk)}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        flag.refresh_from_db()
        self.assertFalse(flag.active)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_undo_delete_requires_editor_access_to_the_backing_object(self, mock_flag):
        dashboard = Dashboard.objects.create(
            team=self.team, name="Deleted dashboard", created_by=self.other_user, deleted=True
        )
        self._grant_to_user("dashboard", str(dashboard.pk), "viewer")

        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "dashboard", "ref": str(dashboard.pk)}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        dashboard.refresh_from_db()
        self.assertTrue(dashboard.deleted)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_destroy_requires_editor_access_in_the_objects_own_environment(self, mock_flag):
        team2 = self._create_sibling_team()
        dashboard = Dashboard.objects.create(team=team2, name="Sibling env, viewer only", created_by=self.other_user)
        entry = self._sole_entry_for(
            file_type="dashboard", ref=str(dashboard.pk), path="Docs/Sibling env viewer", team=team2
        )
        self._grant_to_user("dashboard", str(dashboard.pk), "viewer", team=team2)

        response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{entry.id}/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        dashboard.refresh_from_db()
        self.assertFalse(dashboard.deleted)
        self.assertTrue(FileSystem.objects.filter(pk=entry.pk).exists())

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_none_access_hides_short_id_entries_from_a_sibling_environment(self, mock_flag):
        team2 = self._create_sibling_team()
        insight = Insight.objects.create(team=team2, name="Sibling env, denied", created_by=self.other_user)
        entry = self._sole_entry_for(
            file_type="insight", ref=insight.short_id, path="Docs/Sibling env denied", team=team2
        )
        # AccessControl rows are always keyed by pk, while insight entries reference the short_id
        self._create_access_control(resource="insight", resource_id=str(insight.pk), access_level="none", team=team2)

        list_response = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK, list_response.content)
        paths = {item["path"] for item in list_response.json()["results"]}
        self.assertNotIn("Docs/Sibling env denied", paths)

        delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{entry.id}/")
        self.assertEqual(delete_response.status_code, status.HTTP_404_NOT_FOUND, delete_response.content)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_destroy_does_not_collapse_access_levels_across_teams_sharing_a_ref(self, mock_flag):
        team2 = self._create_sibling_team()
        dashboard = Dashboard.objects.create(team=team2, name="Victim", created_by=self.other_user)
        self._grant_to_user("dashboard", str(dashboard.pk), "viewer", team=team2)
        self._sole_entry_for(file_type="dashboard", ref=str(dashboard.pk), path="Shared/Victim", team=team2)
        # Planted in the requester's own team, pointing at the victim's object via a caller-supplied ref
        FileSystem.objects.create(
            team=self.team,
            path="Shared/Planted",
            depth=2,
            type="dashboard",
            ref=str(dashboard.pk),
            created_by=self.user,
        )
        folder = FileSystem.objects.create(team=self.team, path="Shared", depth=1, type="folder", created_by=self.user)

        response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{folder.id}/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        dashboard.refresh_from_db()
        self.assertFalse(dashboard.deleted)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_destroy_does_not_translate_a_short_id_through_another_teams_object(self, mock_flag):
        team2 = self._create_sibling_team()
        victim_notebook = Notebook.objects.create(team=team2, short_id="colliding-id", created_by=self.other_user)
        self._grant_to_user("notebook", str(victim_notebook.pk), "viewer", team=team2)
        victim_entry = self._sole_entry_for(
            file_type="notebook", ref=victim_notebook.short_id, path="Docs/Victim notebook", team=team2
        )
        # Planted in the requester's own team: same short_id, but self.user is its creator here
        Notebook.objects.create(team=self.team, short_id="colliding-id", created_by=self.user)

        response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{victim_entry.id}/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        victim_notebook.refresh_from_db()
        self.assertFalse(victim_notebook.deleted)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_destroy_locks_and_deletes_a_shared_reference_once_per_object(self, mock_flag):
        dashboard = Dashboard.objects.create(team=self.team, name="Shared twice", created_by=self.other_user)
        FileSystem.objects.filter(team=self.team, type="dashboard", ref=str(dashboard.pk)).delete()
        FileSystem.objects.create(
            team=self.team, path="Shared/A", depth=2, type="dashboard", ref=str(dashboard.pk), created_by=self.user
        )
        FileSystem.objects.create(
            team=self.team, path="Shared/B", depth=2, type="dashboard", ref=str(dashboard.pk), created_by=self.user
        )
        folder = FileSystem.objects.create(team=self.team, path="Shared", depth=1, type="folder", created_by=self.user)

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{folder.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        dashboard.refresh_from_db()
        self.assertTrue(dashboard.deleted)

        deleted = response.json()["deleted"]
        dashboard_deletions = [
            item for item in deleted if item["type"] == "dashboard" and item["ref"] == str(dashboard.pk)
        ]
        self.assertEqual(len(dashboard_deletions), 1, deleted)

        reference_locks = [
            q for q in ctx.captured_queries if "FOR UPDATE" in q["sql"] and '"posthog_filesystem"."ref" IN' in q["sql"]
        ]
        self.assertEqual(len(reference_locks), 1, reference_locks)
        self.assertNotIn('"posthog_filesystem"."meta"', reference_locks[0]["sql"])

    def test_undo_delete_function_refuses_to_restore_a_live_object(self):
        flag = FeatureFlag.objects.create(
            team=self.team, key="live-flag", name="Live flag", created_by=self.other_user, deleted=False
        )

        with self.assertRaises(ValueError):
            undo_delete(type_string="feature_flag", ref=str(flag.pk), user=self.user, team=self.team)

        flag.refresh_from_db()
        self.assertFalse(flag.deleted)

    @parameterized.expand([("integer_pk", "dashboard"), ("uuid_pk", "hog_function/destination")])
    def test_undo_delete_refuses_a_ref_the_lookup_field_rejects(self, _name, file_type):
        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": file_type, "ref": "not-a-valid-ref"}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_a_ref_the_lookup_field_rejects_does_not_break_list_or_delete(self, mock_flag):
        # created_by=None is what an unfiled row looks like, and it's what forces the creator
        # lookup that pushes the raw ref into the query on the list path
        entry = FileSystem.objects.create(
            team=self.team,
            path="Docs/Broken ref",
            depth=2,
            type="dashboard",
            ref="not-a-number",
            created_by=None,
        )

        list_response = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK, list_response.content)

        delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{entry.id}/")
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK, delete_response.content)
        self.assertFalse(FileSystem.objects.filter(pk=entry.pk).exists())

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_environment_denied_at_project_level_is_neither_listed_nor_deletable(self, mock_flag):
        team2 = self._create_sibling_team()
        membership = OrganizationMembership.objects.get(organization=self.organization, user=self.user)
        self._create_access_control(
            resource="project",
            resource_id=str(team2.id),
            access_level="none",
            organization_member=membership,
            team=team2,
        )
        dashboard = Dashboard.objects.create(team=team2, name="Denied env", created_by=self.other_user)
        entry = self._sole_entry_for(file_type="dashboard", ref=str(dashboard.pk), path="Docs/Denied env", team=team2)

        list_response = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK, list_response.content)
        paths = {item["path"] for item in list_response.json()["results"]}
        self.assertNotIn("Docs/Denied env", paths)

        delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{entry.id}/")
        self.assertEqual(delete_response.status_code, status.HTTP_404_NOT_FOUND, delete_response.content)
        dashboard.refresh_from_db()
        self.assertFalse(dashboard.deleted)

    @parameterized.expand(
        [
            ("retired_row_without_cascading", "link", "?recursive=false", False),
            ("retired_row_with_cascading", "link", "", False),
            ("live_row_with_cascading", "dashboard", "", True),
        ]
    )
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_folder_delete_with_a_row_in_a_denied_environment(
        self, _name: str, child_type: str, query: str, expect_repaired_folder: bool, mock_flag: MagicMock
    ):
        team2 = self._create_sibling_team()
        membership = OrganizationMembership.objects.get(organization=self.organization, user=self.user)
        self._create_access_control(
            resource="project",
            resource_id=str(team2.id),
            access_level="none",
            organization_member=membership,
            team=team2,
        )
        folder = FileSystem.objects.create(team=self.team, path="Shared", type="folder", created_by=self.user)
        denied_child = FileSystem.objects.create(
            team=team2, path="Shared/abc123", type=child_type, ref="0190a1b2-0000-7000-8000-000000000002"
        )

        response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{folder.pk}/{query}")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.content)
        self.assertTrue(FileSystem.objects.filter(pk=denied_child.pk).exists())
        self.assertEqual(
            FileSystem.objects.filter(team=team2, path="Shared", type="folder").exists(), expect_repaired_folder
        )

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_list_queries_do_not_scale_with_environment_count(self, mock_flag):
        insight = Insight.objects.create(team=self.team, name="Denied insight", created_by=self.other_user)
        self._create_access_control(resource="insight", resource_id=str(insight.pk), access_level="none")

        with CaptureQueriesContext(connection) as one_environment:
            self.client.get(f"/api/projects/{self.team.id}/file_system/")

        added_environments = 3
        for _ in range(added_environments):
            self._create_sibling_team()

        with CaptureQueriesContext(connection) as several_environments:
            self.client.get(f"/api/projects/{self.team.id}/file_system/")

        extra = len(several_environments.captured_queries) - len(one_environment.captured_queries)
        # Each added environment costs one access-control preload. Anything beyond that means an
        # environment is being resolved more than once per request.
        self.assertLessEqual(extra, added_environments * 2, several_environments.captured_queries)

    def test_created_at_filters(self):
        """
        Verify we can filter by created_at greater-than and less-than.
        """
        # Create 3 files with different timestamps.
        with time_machine.travel("2020-01-01T10:00:00Z", tick=False):
            FileSystem.objects.create(team=self.team, path="OldFile", type="feature_flag", created_by=self.user)
        with time_machine.travel("2020-01-02T10:00:00Z", tick=False):
            FileSystem.objects.create(team=self.team, path="MidFile", type="feature_flag", created_by=self.user)
        with time_machine.travel("2020-01-03T10:00:00Z", tick=False):
            FileSystem.objects.create(team=self.team, path="NewFile", type="feature_flag", created_by=self.user)

        # 1) Filter with ?created_at__gt=2020-01-01T12:00:00Z
        #    => should exclude anything created on or before 2020-01-01T12:00:00Z
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?created_at__gt=2020-01-01T12:00:00Z")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        paths = [item["path"] for item in data["results"]]

        # Expect OldFile (created at 10:00) to be excluded
        self.assertIn("MidFile", paths)
        self.assertIn("NewFile", paths)
        self.assertNotIn("OldFile", paths)

        # 2) Filter with ?created_at__lt=2020-01-02T10:00:00Z
        #    => should include only items created before 2020-01-02T10:00:00Z
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/?created_at__lt=2020-01-02T10:00:00Z")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        paths = [item["path"] for item in data["results"]]

        # Expect only OldFile (created at 2020-01-01T10:00:00Z)
        self.assertIn("OldFile", paths)
        self.assertNotIn("MidFile", paths)
        self.assertNotIn("NewFile", paths)

        # 3) Combine both ?created_at__gt=... & ?created_at__lt=...
        #    => only items between these two timestamps
        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/"
            f"?created_at__gt=2020-01-01T12:00:00Z&created_at__lt=2020-01-03T00:00:00Z"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        data = response.json()
        paths = [item["path"] for item in data["results"]]

        # Only MidFile (created at 2020-01-02T10:00:00Z) matches this range
        self.assertIn("MidFile", paths)
        self.assertNotIn("OldFile", paths)
        self.assertNotIn("NewFile", paths)

    def test_list_includes_users_array(self):
        """
        Verify that the list endpoint returns a 'users' array containing distinct user objects.
        """
        for file in FileSystem.objects.all():
            file.delete()
        # Create another user in the same org/team
        second_user = User.objects.create_and_join(self.organization, "second@posthog.com", "testpass")

        # Create two files with different created_by users
        FileSystem.objects.create(
            team=self.team, path="File1", type="feature_flag", created_by=self.user, meta={"created_by": self.user.pk}
        )
        FileSystem.objects.create(
            team=self.team,
            path="File2",
            type="feature_flag",
            created_by=second_user,
            meta={"created_by": second_user.pk},
        )

        # Request the list
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        response_data = response.json()

        # 1) Check "results" shape
        self.assertIn("results", response_data)
        self.assertEqual(response_data["count"], 2)
        self.assertEqual(len(response_data["results"]), 2)

        # 2) Check that "users" is present & correct
        self.assertIn("users", response_data)
        users = response_data["users"]
        self.assertEqual(len(users), 2, "Should have 2 distinct users")

        # Collect user IDs from "users" array
        user_ids_in_response = {u["id"] for u in users}

        self.assertIn(self.user.id, user_ids_in_response)
        self.assertIn(second_user.id, user_ids_in_response)

        # 3) Verify each FileSystem item has "created_by" referencing the correct user
        results_by_path = {item["path"]: item for item in response_data["results"]}
        file1_data = results_by_path["File1"]
        file2_data = results_by_path["File2"]

        self.assertEqual(file1_data["meta"]["created_by"], self.user.pk)
        self.assertEqual(file2_data["meta"]["created_by"], second_user.pk)


@pytest.mark.django_db
class TestFileSystemProjectScoping(APIBaseTest):
    """
    - Any *non-hog_function* item belonging to **any team in the same project**
      must be visible & editable.
    - Items whose type starts with "hog_function/" are **team-scoped** and
      must be hidden from sibling teams.
    """

    def setUp(self):
        super().setUp()
        self.user.is_staff = True
        self.user.save()

        self.team2 = Team.objects.create(
            project=self.project,
            organization=self.organization,
            api_token="token-env-2",
            name="Env-2",
        )

        project_other = Project.objects.create(
            id=Team.objects.increment_id_sequence(),
            organization=self.organization,
        )
        self.team3 = Team.objects.create(
            id=project_other.id,
            project=project_other,
            organization=self.organization,
            api_token="token-other",
            name="Other-Project-Team",
        )

        # visible everywhere inside the project
        self.doc_t1 = FileSystem.objects.create(
            team=self.team, path="Shared/Doc-T1", type="feature_flag", created_by=self.user
        )
        self.doc_t2 = FileSystem.objects.create(
            team=self.team2, path="Shared/Doc-T2", type="feature_flag", created_by=self.user
        )
        # never visible from self.team
        self.doc_t3 = FileSystem.objects.create(
            team=self.team3, path="Shared/Doc-T3", type="feature_flag", created_by=self.user
        )

        # hog_function – team-scoped
        self.hog_t1 = FileSystem.objects.create(
            team=self.team, path="Functions/Hog-T1", type="hog_function/source", created_by=self.user
        )
        self.hog_t2 = FileSystem.objects.create(
            team=self.team2, path="Functions/Hog-T2", type="hog_function/source", created_by=self.user
        )
        self.hog_t3 = FileSystem.objects.create(
            team=self.team3, path="Functions/Hog-T3", type="hog_function/source", created_by=self.user
        )

    # LIST
    def test_list_scopes_correctly(self):
        resp = self.client.get(f"/api/projects/{self.team.id}/file_system/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        paths = {item["path"] for item in resp.json()["results"]}

        # Non-hog_function items from *both* teams in the project
        self.assertIn("Shared/Doc-T1", paths)
        self.assertIn("Shared/Doc-T2", paths)
        # But not from a different project
        self.assertNotIn("Shared/Doc-T3", paths)

        # hog_function only from the *current* team
        self.assertIn("Functions/Hog-T1", paths)
        self.assertNotIn("Functions/Hog-T2", paths)
        self.assertNotIn("Functions/Hog-T3", paths)

    # RETRIEVE
    def test_retrieve_non_hog_function_from_other_team_is_allowed(self):
        url = f"/api/projects/{self.team.id}/file_system/{self.doc_t2.id}/"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())
        self.assertEqual(resp.json()["path"], "Shared/Doc-T2")

    def test_retrieve_hog_function_from_other_team_is_forbidden(self):
        url = f"/api/projects/{self.team.id}/file_system/{self.hog_t2.id}/"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    # UPDATE (PATCH)
    def test_update_non_hog_function_from_other_team_is_allowed(self):
        url = f"/api/projects/{self.team.id}/file_system/{self.doc_t2.id}/"
        resp = self.client.patch(url, {"path": "Shared/Doc-T2-Renamed"})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.json())

        self.doc_t2.refresh_from_db()
        self.assertEqual(self.doc_t2.path, "Shared/Doc-T2-Renamed")

    def test_update_hog_function_from_other_team_is_forbidden(self):
        url = f"/api/projects/{self.team.id}/file_system/{self.hog_t2.id}/"
        resp = self.client.patch(url, {"path": "Functions/Hog-T2-Renamed"})
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)


@pytest.mark.django_db
class TestMoveRepairsLeftoverHogFunctions(APIBaseTest):
    """
    When a folder is moved we copy / delete only the rows that belong to the
    *current* team. `hog_function/*` rows owned by *other* teams stay where they
    are – so the code must recreate the folder hierarchy they still depend on.
    """

    def setUp(self):
        super().setUp()

        # Keep permissions out of the picture
        self.user.is_staff = True
        self.user.save()

        # Second team in **the same project**
        self.team2 = Team.objects.create(
            project=self.project,
            organization=self.organization,
            api_token="token-env-2",
            name="Env 2",
        )
        self.other_user = User.objects.create_and_join(self.organization, "other@example.com", "pass")

        # ── Build a small tree ────────────────────────────────────────────
        # Team-1 items (will be moved)
        self.folder_t1 = FileSystem.objects.create(
            team=self.team,
            path="Shared",
            depth=1,
            type="folder",
            created_by=self.user,
        )
        self.doc_t1 = FileSystem.objects.create(
            team=self.team,
            path="Shared/Doc-1.txt",
            depth=2,
            type="feature_flag",
            created_by=self.user,
        )

        # Team-2 HOG function (stays behind)
        self.hog_t2 = FileSystem.objects.create(
            team=self.team2,
            path="Shared/Hog-func.js",
            depth=2,
            type="hog_function/source",
            created_by=self.other_user,
        )

    # ------------------------------------------------------------------ #
    #  TEST
    # ------------------------------------------------------------------ #
    def test_move_recreates_folder_for_leftover_items(self):
        move_url = f"/api/projects/{self.team.id}/file_system/{self.folder_t1.id}/move"
        response = self.client.post(move_url, {"new_path": "SharedRenamed"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        # ─── Team-1 items moved ------------------------------------------------
        self.doc_t1.refresh_from_db()
        self.assertEqual(self.doc_t1.path, "SharedRenamed/Doc-1.txt")

        # ─── Team-2 hog_function stayed in place ------------------------------
        self.hog_t2.refresh_from_db()
        self.assertEqual(self.hog_t2.path, "Shared/Hog-func.js")

        # ─── Parent folders exist for both teams ------------------------------
        #  • Team-1 now has “SharedRenamed”
        self.assertTrue(
            FileSystem.objects.filter(team=self.team, path="SharedRenamed", type="folder").exists(),
            "Folder for team-1 after move is missing",
        )
        #  • Team-2 still has “Shared” (re-created by the repair step)
        folder_t2_qs = FileSystem.objects.filter(team=self.team2, path="Shared", type="folder")
        self.assertTrue(folder_t2_qs.exists(), "Left-behind hog_function lost its parent folder")
        folder = folder_t2_qs.first()
        assert folder is not None
        self.assertEqual(folder.depth, 1)

        #  • Team-1 should *not* have a leftover “Shared” folder any more
        self.assertFalse(
            FileSystem.objects.filter(team=self.team, path="Shared", type="folder").exists(),
            "Old folder for team-1 should have been moved away",
        )


@pytest.mark.django_db
class TestDestroyRepairsLeftoverHogFunctions(APIBaseTest):
    def setUp(self):
        super().setUp()

        # Ignore ACL complications
        self.user.is_staff = True
        self.user.save()

        # -- another team in the *same* project --------------------------------
        self.team2 = Team.objects.create(
            project=self.project,
            organization=self.organization,
            api_token="token-env-2",
            name="Env-2",
        )
        self.other_user = User.objects.create_and_join(self.organization, "other@example.com", "pass")

        # -- build an initial tree ---------------------------------------------
        # Folder + file for *team 1*  (will be deleted)
        self.folder_t1 = FileSystem.objects.create(
            team=self.team,
            path="Shared",
            depth=1,
            type="folder",
            created_by=self.user,
        )
        dashboard_t1 = Dashboard.objects.create(team=self.team, name="Doc-1", created_by=self.user)
        self.doc_t1 = FileSystem.objects.create(
            team=self.team,
            path="Shared/Doc-1.txt",
            depth=2,
            type="dashboard",
            ref=str(dashboard_t1.id),
            created_by=self.user,
        )

        # Hog-function file for *team 2*  (stays behind; no parent folder yet)
        self.hog_t2 = FileSystem.objects.create(
            team=self.team2,
            path="Shared/Hog-func.js",
            depth=2,
            type="hog_function/source",
            created_by=self.other_user,
        )

    def test_destroy_folder_repairs_for_leftover_items(self):
        delete_url = f"/api/projects/{self.team.id}/file_system/{self.folder_t1.id}/"
        resp = self.client.delete(delete_url)
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)

        self.assertFalse(
            FileSystem.objects.filter(team=self.team, path__startswith="Shared").exists(),
            "Team-1 rows should have been deleted",
        )

        self.assertTrue(
            FileSystem.objects.filter(id=self.hog_t2.id).exists(),
            "Leftover hog_function row was deleted erroneously",
        )

        folder_t2_qs = FileSystem.objects.filter(team=self.team2, path="Shared", type="folder")
        self.assertTrue(
            folder_t2_qs.exists(),
            "Destroy did not recreate the folder hierarchy for leftovers",
        )
        folder = folder_t2_qs.first()
        assert folder is not None
        assert folder.depth == 1

    def test_delete_and_restore_activity_logs_for_supported_file_types(self):
        cases: list[RestoreTestCase] = [
            {
                "file_type": "insight",
                "scope": "Insight",
                "factory": self._prepare_insight_case,
                "supports_restore": True,
            },
            {
                "file_type": "dashboard",
                "scope": "Dashboard",
                "factory": self._prepare_dashboard_case,
                "supports_restore": True,
            },
            {
                "file_type": "notebook",
                "scope": "Notebook",
                "factory": self._prepare_notebook_case,
                "supports_restore": True,
            },
            {
                "file_type": "experiment",
                "scope": "Experiment",
                "factory": self._prepare_experiment_case,
                "supports_restore": True,
            },
            {
                "file_type": "survey",
                "scope": "Survey",
                "factory": self._prepare_survey_case,
                "supports_restore": False,
            },
            {
                "file_type": "session_recording_playlist",
                "scope": "SessionRecordingPlaylist",
                "factory": self._prepare_session_recording_playlist_case,
                "supports_restore": True,
            },
            {
                "file_type": "cohort",
                "scope": "Cohort",
                "factory": self._prepare_cohort_case,
                "supports_restore": True,
            },
            {
                "file_type": f"hog_function/{HogFunctionType.DESTINATION}",
                "scope": "HogFunction",
                "factory": self._prepare_hog_function_case,
                "supports_restore": True,
                "extra_restore_fields": ["enabled"],
            },
            {
                "file_type": "early_access_feature",
                "scope": "EarlyAccessFeature",
                "factory": self._prepare_early_access_feature_case,
                "supports_restore": False,
            },
        ]

        for case in cases:
            with self.subTest(file_type=case["file_type"]):
                ActivityLog.objects.all().delete()
                FileSystem.objects.filter(team=self.team).delete()

                data = case["factory"]()
                fs_entry = data["fs_entry"]

                delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{fs_entry.pk}/")
                self.assertEqual(delete_response.status_code, status.HTTP_200_OK, delete_response.json())

                delete_log = (
                    ActivityLog.objects.filter(scope=case["scope"], item_id=data["item_id"], activity="deleted")
                    .order_by("-created_at")
                    .first()
                )
                self.assertIsNotNone(delete_log, f"Expected delete log for {case['scope']}")
                assert delete_log is not None
                delete_detail = cast(dict[str, Any], delete_log.detail or {})
                self.assertTrue(delete_detail.get("name"), f"Expected delete log name for {case['scope']}")

                if case["supports_restore"]:
                    undo_payload = {
                        "items": [
                            {
                                "type": case["file_type"],
                                "ref": data["ref"],
                                "path": data["path"],
                            }
                        ]
                    }

                    undo_response = self.client.post(
                        f"/api/projects/{self.team.id}/file_system/undo_delete/",
                        undo_payload,
                        format="json",
                    )
                    self.assertEqual(undo_response.status_code, status.HTTP_200_OK, undo_response.json())

                    restore_log = (
                        ActivityLog.objects.filter(
                            scope=case["scope"],
                            item_id=data["item_id"],
                            activity=case.get("restore_activity", "restored"),
                        )
                        .order_by("-created_at")
                        .first()
                    )
                    self.assertIsNotNone(restore_log, f"Expected restore log for {case['scope']}")

                    assert restore_log is not None

                    detail = cast(dict[str, Any], restore_log.detail or {})
                    self.assertTrue(detail.get("name"), f"Expected restore log name for {case['scope']}")
                    changes = cast(Iterable[Mapping[str, Any]], detail.get("changes", []))
                    self.assertTrue(
                        any(change.get("field") == "deleted" and change.get("after") is False for change in changes),
                        f"Expected deleted change for {case['scope']} restore",
                    )

                    for field in case.get("extra_restore_fields", []):
                        self.assertTrue(
                            any(change.get("field") == field for change in changes),
                            f"Expected {field} change for {case['scope']} restore",
                        )

    @parameterized.expand([("one_insight", 1), ("folder_of_insights", 2)])
    def test_deleting_insights_removes_their_alerts_with_one_cleanup(self, _name: str, insight_count: int):
        alerts = [
            AlertConfiguration.objects.create(
                team=self.team,
                insight=Insight.objects.create(team=self.team, saved=True, name=f"Alerted {index}"),
                name=f"Alert {index}",
                calculation_interval="daily",
            )
            for index in range(insight_count)
        ]
        entries = [
            self._ensure_file_system_entry(
                file_type="insight", ref=alert.insight.short_id, fallback_name=alert.insight.short_id
            )
            for alert in alerts
        ]
        target = entries[0]
        if insight_count > 1:
            target = FileSystem.objects.create(
                team=self.team, path="Alerted", depth=1, type="folder", created_by=self.user
            )
            for entry in entries:
                entry.path = f"Alerted/{entry.ref}"
                entry.depth = 2
                entry.save()

        with patch("products.alerts.backend.platform_native_cleanup.start_native_cleanup") as start_cleanup:
            with self.captureOnCommitCallbacks(execute=True):
                delete_response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{target.pk}/")

        self.assertIn(delete_response.status_code, (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT))
        for alert in alerts:
            self.assertTrue(Insight.objects_including_soft_deleted.get(pk=alert.insight_id).deleted)
            self.assertFalse(AlertConfiguration.objects.filter(pk=alert.pk).exists())
        start_cleanup.assert_called_once()
        ((insights_by_team,), _) = start_cleanup.call_args
        self.assertEqual(
            {team: sorted(ids) for team, ids in insights_by_team.items()},
            {self.team.id: sorted(alert.insight_id for alert in alerts)},
        )

    def _ensure_file_system_entry(self, *, file_type: str, ref: str, fallback_name: str) -> FileSystem:
        fs_entry = (
            FileSystem.objects.filter(team=self.team, type=file_type, ref=ref, shortcut=False)
            .order_by("created_at")
            .first()
        )
        if fs_entry is not None:
            return fs_entry

        path = f"Manual/{file_type}/{fallback_name}"
        depth = len([segment for segment in path.split("/") if segment])
        return FileSystem.objects.create(
            team=self.team,
            path=path,
            depth=depth,
            type=file_type,
            ref=ref,
            created_by=self.user,
        )

    def _prepare_insight_case(self):
        insight = Insight.objects.create(
            team=self.team,
            saved=True,
            name="File system insight",
            created_by=self.user,
        )
        fs_entry = self._ensure_file_system_entry(
            file_type="insight", ref=insight.short_id, fallback_name=insight.short_id
        )
        return {
            "fs_entry": fs_entry,
            "item_id": str(insight.id),
            "ref": insight.short_id,
            "path": fs_entry.path,
        }

    def _prepare_dashboard_case(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Dashboard", created_by=self.user)
        fs_entry = self._ensure_file_system_entry(
            file_type="dashboard", ref=str(dashboard.id), fallback_name=str(dashboard.id)
        )
        return {
            "fs_entry": fs_entry,
            "item_id": str(dashboard.id),
            "ref": str(dashboard.id),
            "path": fs_entry.path,
        }

    def _prepare_notebook_case(self):
        notebook = Notebook.objects.create(team=self.team, title="Notebook", created_by=self.user)
        fs_entry = self._ensure_file_system_entry(
            file_type="notebook", ref=notebook.short_id, fallback_name=notebook.short_id
        )
        return {
            "fs_entry": fs_entry,
            "item_id": notebook.short_id,
            "ref": notebook.short_id,
            "path": fs_entry.path,
        }

    def _prepare_experiment_case(self):
        feature_flag = FeatureFlag.objects.create(team=self.team, key="exp-flag", created_by=self.user)
        experiment_id = create_experiment(
            team_id=self.team.id,
            name="Experiment",
            feature_flag_id=feature_flag.id,
            created_by_id=self.user.id,
        )
        fs_entry = self._ensure_file_system_entry(
            file_type="experiment", ref=str(experiment_id), fallback_name=str(experiment_id)
        )
        return {
            "fs_entry": fs_entry,
            "item_id": str(experiment_id),
            "ref": str(experiment_id),
            "path": fs_entry.path,
        }

    def _prepare_survey_case(self):
        survey = Survey.objects.create(
            team=self.team,
            name="Customer feedback",
            type=Survey.SurveyType.POPOVER,
            questions=[],
            created_by=self.user,
        )
        fs_entry = self._ensure_file_system_entry(file_type="survey", ref=str(survey.id), fallback_name=survey.name)
        return {
            "fs_entry": fs_entry,
            "item_id": str(survey.id),
            "ref": str(survey.id),
            "path": fs_entry.path,
        }

    def _prepare_session_recording_playlist_case(self):
        playlist = create_playlist_row(team_id=self.team.id, name="Playlist", created_by_id=self.user.id)
        fs_entry = self._ensure_file_system_entry(
            file_type="session_recording_playlist",
            ref=playlist.short_id,
            fallback_name=playlist.short_id,
        )
        return {
            "fs_entry": fs_entry,
            "item_id": str(playlist.id),
            "ref": playlist.short_id,
            "path": fs_entry.path,
        }

    def _prepare_cohort_case(self):
        cohort = Cohort.objects.create(team=self.team, name="Cohort", groups=[], is_static=True)
        fs_entry = self._ensure_file_system_entry(file_type="cohort", ref=str(cohort.id), fallback_name=str(cohort.id))
        return {
            "fs_entry": fs_entry,
            "item_id": str(cohort.id),
            "ref": str(cohort.id),
            "path": fs_entry.path,
        }

    def _prepare_hog_function_case(self):
        hog_function = HogFunction.objects.create(
            team=self.team,
            name="Destination",
            created_by=self.user,
            type=HogFunctionType.DESTINATION,
            enabled=True,
            hog="return 1",
        )
        file_type = f"hog_function/{hog_function.type}"
        fs_entry = self._ensure_file_system_entry(
            file_type=file_type, ref=str(hog_function.id), fallback_name=str(hog_function.id)
        )
        return {
            "fs_entry": fs_entry,
            "item_id": str(hog_function.id),
            "ref": str(hog_function.id),
            "path": fs_entry.path,
        }

    def _prepare_early_access_feature_case(self):
        feature = EarlyAccessFeature.objects.create(
            team=self.team,
            name="Early feature",
            stage=EarlyAccessFeature.Stage.BETA,
        )
        fs_entry = self._ensure_file_system_entry(
            file_type="early_access_feature",
            ref=str(feature.id),
            fallback_name=str(feature.id),
        )
        return {
            "fs_entry": fs_entry,
            "item_id": str(feature.id),
            "ref": str(feature.id),
            "path": fs_entry.path,
        }


class TestFileSystemSerializerInputValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("meta_null", {"path": "a", "type": "doc", "meta": None}, "meta"),
            ("meta_list", {"path": "a", "type": "doc", "meta": [1, 2, 3]}, "meta"),
            ("meta_number", {"path": "a", "type": "doc", "meta": 5}, "meta"),
            ("meta_string", {"path": "a", "type": "doc", "meta": "nope"}, "meta"),
            ("meta_too_large", {"path": "a", "type": "doc", "meta": {"k": "x" * (MAX_META_BYTES + 1)}}, "meta"),
            ("path_too_long", {"path": "x" * (MAX_PATH_LENGTH + 1), "type": "doc"}, "path"),
            ("path_too_many_segments", {"path": "/".join(["s"] * (MAX_PATH_SEGMENTS + 1)), "type": "doc"}, "path"),
            ("path_only_slashes", {"path": "/ //", "type": "doc"}, "path"),
        ]
    )
    def test_rejects_out_of_bounds_input(self, _name: str, payload: dict[str, Any], field: str) -> None:
        serializer = FileSystemSerializer(data=payload)

        self.assertFalse(serializer.is_valid())
        self.assertIn(field, serializer.errors)

    @parameterized.expand(
        [
            ("meta_dict", {"path": "a/b", "type": "doc", "meta": {"created_by": 1}}),
            ("meta_absent", {"path": "a/b", "type": "doc"}),
            ("meta_empty", {"path": "a/b", "type": "doc", "meta": {}}),
            ("path_at_segment_limit", {"path": "/".join(["s"] * MAX_PATH_SEGMENTS), "type": "doc"}),
        ]
    )
    def test_accepts_in_bounds_input(self, _name: str, payload: dict[str, Any]) -> None:
        serializer = FileSystemSerializer(data=payload)

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        [
            ("leading_trailing_and_double_slashes", "/a//b/", "a/b"),
            ("blank_segment", "a/   /b", "a/b"),
            ("escaped_slash_kept", "a/Q4 \\/ Q1", "a/Q4 \\/ Q1"),
        ]
    )
    def test_normalizes_path(self, _name: str, path: str, expected: str) -> None:
        serializer = FileSystemSerializer(data={"path": path, "type": "doc"})

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["path"], expected)


class TestFileSystemInputValidationAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.user.is_staff = True
        self.user.save()
        self.url = f"/api/projects/{self.team.id}/file_system/"

    def test_create_with_too_many_path_segments_is_rejected_and_writes_nothing(self):
        response = self.client.post(self.url, {"path": "/".join(["s"] * (MAX_PATH_SEGMENTS + 1)), "type": "doc"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(FileSystem.objects.filter(team=self.team).count(), 0)

    @parameterized.expand(["move", "link"])
    def test_action_with_too_many_path_segments_is_rejected_and_writes_nothing(self, action_name: str):
        item_id = self.client.post(self.url, {"path": "Start", "type": "doc"}).json()["id"]

        response = self.client.post(
            f"{self.url}{item_id}/{action_name}/",
            {"new_path": "/".join(["s"] * (MAX_PATH_SEGMENTS + 1))},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(FileSystem.objects.filter(team=self.team).count(), 1)

    def test_move_stores_a_normalized_path_under_its_folder(self):
        item_id = self.client.post(self.url, {"path": "Start", "type": "doc"}).json()["id"]

        response = self.client.post(f"{self.url}{item_id}/move/", {"new_path": "/Demo//Deep/Item/"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(FileSystem.objects.get(id=item_id).path, "Demo/Deep/Item")
        self.assertTrue(FileSystem.objects.filter(team=self.team, path="Demo/Deep", type="folder").exists())

    @parameterized.expand(
        [
            ("rejects_a_taken_path", True, "Finance", status.HTTP_409_CONFLICT, ["Finance", "Growth", "Growth/Flag"]),
            (
                "renames_to_a_free_path",
                True,
                "Marketing",
                status.HTTP_200_OK,
                ["Finance", "Marketing", "Marketing/Flag"],
            ),
            ("merges_by_default", False, "Finance", status.HTTP_200_OK, ["Finance", "Finance/Flag"]),
        ]
    )
    def test_move_folder_with_reject_merge(
        self, _name: str, reject_merge: bool, new_path: str, expected_status: int, expected_paths: list[str]
    ) -> None:
        folder = FileSystem.objects.create(team=self.team, path="Growth", type="folder", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Growth/Flag", type="feature_flag", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Finance", type="folder", created_by=self.user)

        response = self.client.post(
            f"{self.url}{folder.pk}/move/", {"new_path": new_path, "reject_merge": reject_merge}
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == status.HTTP_409_CONFLICT:
            self.assertEqual(response.json()["code"], "folder_exists")
        self.assertEqual(
            sorted(FileSystem.objects.filter(team=self.team).values_list("path", flat=True)), expected_paths
        )

    @patch("posthog.api.file_system.file_system.FileSystemViewSet._reject_folder_at", return_value=None)
    def test_move_folder_with_reject_merge_rejects_a_path_taken_after_the_check(self, _mock: MagicMock) -> None:
        folder = FileSystem.objects.create(team=self.team, path="Growth", type="folder", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Growth/Flag", type="feature_flag", created_by=self.user)
        FileSystem.objects.create(team=self.team, path="Finance", type="folder", created_by=self.user)

        response = self.client.post(f"{self.url}{folder.pk}/move/", {"new_path": "Finance", "reject_merge": True})

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.json())
        self.assertEqual(response.json()["code"], "folder_exists")
        self.assertEqual(
            sorted(FileSystem.objects.filter(team=self.team).values_list("path", flat=True)),
            ["Finance", "Growth", "Growth/Flag"],
        )

    def test_move_to_a_blank_path_is_rejected(self):
        item_id = self.client.post(self.url, {"path": "Start", "type": "doc"}).json()["id"]

        response = self.client.post(f"{self.url}{item_id}/move/", {"new_path": "   "})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(FileSystem.objects.get(id=item_id).path, "Start")

    @parameterized.expand([("too_many_segments", "s/" * (MAX_PATH_SEGMENTS + 1)), ("too_long", "x" * 4001)])
    def test_undo_delete_rejects_an_unbounded_restore_path(self, _name: str, path: str):
        # undo_delete re-creates parent folders through the same per-segment loop as create/move,
        # so its restore path needs the same bound. Asserted on the serializer rather than the
        # endpoint because an unresolvable ref would 400 on its own and mask the bound.
        serializer = UndoDeleteItemSerializer(data={"type": "doc", "ref": "1", "path": path})

        self.assertFalse(serializer.is_valid())
        self.assertIn("path", serializer.errors)

    @parameterized.expand([("null", None), ("list", ["poison"]), ("string", "poison")])
    def test_list_survives_a_row_with_non_object_meta(self, _name: str, meta: Any):
        FileSystem.objects.create(team=self.team, path="!", type="doc", created_by=self.user, meta=meta)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["path"] for row in response.json()["results"]], ["!"])


class TestFileSystemInsightType(SimpleTestCase):
    @parameterized.expand(
        [
            ("TrendsQuery", None, "trends"),
            ("FunnelsQuery", None, "funnels"),
            ("RetentionQuery", None, "retention"),
            ("PathsQuery", None, "paths"),
            ("PathsV2Query", None, "paths"),
            ("LifecycleQuery", None, "lifecycle"),
            ("StickinessQuery", None, "stickiness"),
            ("HogQLQuery", None, "hog"),
            ("HogQuery", None, "hog"),
            (None, "RETENTION", "retention"),
            (None, "JOURNEYS", "paths"),
            (None, None, "trends"),
            ("HogQLQuery", "TRENDS", "hog"),
        ]
    )
    def test_insight_type(self, query_kind: str | None, legacy_type: str | None, expected: str) -> None:
        self.assertEqual(get_file_system_insight_type(query_kind, legacy_type), expected)


TREE_READ_PATHS: list[tuple[str, str, dict[str, str]]] = [
    ("list", "", {"limit": "10"}),
    ("list_in_folder", "", {"parent": "Unfiled", "depth": "2", "limit": "10"}),
    ("list_search", "", {"search": "Unfiled", "limit": "10"}),
    ("typed_list", "", {"type": "dashboard", "limit": "10"}),
    ("typed_list_by_created_at", "", {"type": "dashboard", "order_by": "-created_at", "limit": "10"}),
    ("typed_list_by_last_viewed", "", {"type": "notebook", "order_by": "-last_viewed_at", "limit": "10"}),
    ("recents", "", {"order_by": "-last_viewed_at", "limit": "10"}),
    ("recents_search", "", {"order_by": "-last_viewed_at", "search": "welcome", "limit": "10"}),
    ("search", "search/", {"search": "welcome"}),
    ("unfiled", "unfiled/", {}),
    ("frequent", "frequent/", {}),
    ("most_viewed", "most_viewed/", {}),
]


SMALL_PROJECT = 100
LARGE_PROJECT = 1000
LINEAR_GROWTH_LIMIT = 1.5 * LARGE_PROJECT / SMALL_PROJECT


def _files_returned(body: Any) -> int:
    if isinstance(body, list):
        return len(body)
    if "results" in body:
        return len(body["results"])
    return body["count"]


class TestFileSystemReadsAtScale(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": "access_control", "name": "access_control"},
            {"key": "role_based_access", "name": "role_based_access"},
        ]
        self.organization.save()
        self.items = 0
        folders = ["Docs", "Docs/Dashboards", "Unfiled", "Unfiled/Insights"]
        FileSystem.objects.bulk_create(
            [FileSystem(team=self.team, path=path, depth=path.count("/") + 1, type="folder") for path in folders]
        )

    def _grow_project_to(self, items: int) -> None:
        new_items = range(self.items, items)
        now = timezone.now()
        FileSystem.objects.bulk_create(
            [
                FileSystem(team=self.team, path=path, depth=path.count("/") + 1, type=file_type, ref=f"{file_type}-{i}")
                for i in new_items
                for path, file_type in [
                    (f"Unfiled/Insights/Welcome insight {i}", "insight"),
                    (f"Docs/Welcome note {i}", "notebook"),
                    (f"Docs/Dashboards/Welcome dashboard {i}", "dashboard"),
                ]
            ]
        )
        FileSystemViewLog.objects.bulk_create(
            [
                FileSystemViewLog(
                    team=self.team,
                    user=self.user,
                    type="notebook",
                    ref=f"notebook-{i}",
                    viewed_at=now,
                    view_days=[now.date(), (now - timedelta(days=1)).date()],
                )
                for i in new_items
            ]
        )
        Insight.objects.bulk_create(
            [Insight(team=self.team, name=f"Unfiled insight {i}", created_by=self.user) for i in new_items]
        )
        self.items = items
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE posthog_filesystem, posthog_filesystemviewlog, posthog_dashboarditem")

    def _tree_rows_read(self, action: str, params: dict[str, str]) -> int:
        # The planner must see the rows this transaction inserted. When autoanalyze last saw the tree
        # empty, it scans the whole table however large the project has grown, and the read count then
        # says nothing about the query. Fresh statistics make the measurement independent of the tests
        # that ran before.
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE posthog_filesystem, posthog_filesystemviewlog")
        before = self._tree_rows_read_in_this_transaction()
        response = self.client.get(f"/api/projects/{self.team.id}/file_system/{action}", params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertGreater(_files_returned(response.json()), 0, f"{action or 'list'} {params} returned no files")
        return self._tree_rows_read_in_this_transaction() - before

    def _tree_rows_read_in_this_transaction(self) -> int:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT seq_tup_read + coalesce(idx_tup_fetch, 0) FROM pg_stat_xact_user_tables"
                " WHERE relid = 'posthog_filesystem'::regclass"
            )
            row = cursor.fetchone()
        assert row is not None
        return row[0]

    @parameterized.expand(TREE_READ_PATHS)
    def test_tree_reads_grow_no_faster_than_the_project(self, _name: str, action: str, params: dict[str, str]) -> None:
        self._grow_project_to(SMALL_PROJECT)
        small = self._tree_rows_read(action, params)
        self._grow_project_to(LARGE_PROJECT)
        large = self._tree_rows_read(action, params)

        self.assertLessEqual(
            large,
            LINEAR_GROWTH_LIMIT * max(small, 1),
            f"{action or 'list'} {params} read {small} tree rows with {SMALL_PROJECT} items per type "
            f"and {large} with {LARGE_PROJECT}, so it scans the tree once per row",
        )
