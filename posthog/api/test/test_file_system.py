from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid4

import unittest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.utils.dateparse import parse_datetime
from django.utils.timezone import now

from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory

from posthog.api.file_system.file_system_logging import log_api_file_system_view
from posthog.constants import AvailableFeature
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.file_system.agent_history import AgentFileAccess, AgentHistory
from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_view_log import FileSystemAgentViewLog, FileSystemViewLog
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.session_recordings.models.session_recording_playlist import SessionRecordingPlaylist

from products.access_control.backend.facade.testing import create_access_control
from products.actions.backend.facade.api import get_action
from products.actions.backend.facade.testing import create_action
from products.approvals.backend.models import ChangeRequest
from products.canvas.backend.facade.testing import create_canvas
from products.cdp.backend.models.hog_functions.hog_function import HogFunction, HogFunctionType
from products.cohorts.backend.models.cohort import Cohort
from products.dashboards.backend.models.dashboard import Dashboard
from products.early_access_features.backend.models import EarlyAccessFeature
from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.models import Insight
from products.surveys.backend.models import Survey
from products.tasks.backend.facade.api import create_private_channel


def _ensure_session_cookie(client) -> None:
    session = client.session
    session.save()
    client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key


def _create_feature_flag_case(testcase: APIBaseTest):
    flag = FeatureFlag.objects.create(
        team=testcase.team,
        key=f"test-flag-{uuid4().hex}",
        created_by=testcase.user,
    )
    url = f"/api/projects/{testcase.project.id}/feature_flags/{flag.id}/"
    return flag, url


def _feature_flag_view_target(testcase: APIBaseTest) -> tuple[str, str]:
    flag = FeatureFlag.objects.create(team=testcase.team, key=f"test-flag-{uuid4().hex}", created_by=testcase.user)
    representation = flag.get_file_system_representation()
    return representation.type, str(representation.ref)


def _experiment_view_target(testcase: APIBaseTest) -> tuple[str, str]:
    flag = FeatureFlag.objects.create(
        team=testcase.team,
        key=f"exp-{uuid4().hex}",
        created_by=testcase.user,
    )
    experiment_id = create_experiment(
        team_id=testcase.team.id,
        name="File system experiment",
        feature_flag_id=flag.id,
        created_by_id=testcase.user.id,
    )
    return "experiment", str(experiment_id)


@dataclass(frozen=True)
class FileSystemActivityCase:
    type_string: str
    scope: str
    create_instance: Callable[[Any], Any]
    ref_getter: Callable[[Any], str]
    item_id_getter: Callable[[Any], str]
    supports_restore: bool = True


FILE_SYSTEM_ACTIVITY_CASES: list[tuple[str, FileSystemActivityCase]] = [
    (
        "dashboard",
        FileSystemActivityCase(
            type_string="dashboard",
            scope="Dashboard",
            create_instance=lambda test: Dashboard.objects.create(
                team=test.team,
                name=f"Dashboard {uuid4().hex}",
                created_by=test.user,
            ),
            ref_getter=lambda instance: str(instance.id),
            item_id_getter=lambda instance: str(instance.id),
        ),
    ),
    (
        "action",
        FileSystemActivityCase(
            type_string="action",
            scope="Action",
            create_instance=lambda test: create_action(
                team=test.team,
                name="File system action",
                created_by=test.user,
            ),
            ref_getter=lambda instance: str(instance.id),
            item_id_getter=lambda instance: str(instance.id),
        ),
    ),
    (
        "feature_flag",
        FileSystemActivityCase(
            type_string="feature_flag",
            scope="FeatureFlag",
            create_instance=lambda test: FeatureFlag.objects.create(
                team=test.team,
                name="File system flag",
                key=f"ff-{uuid4().hex}",
                created_by=test.user,
            ),
            ref_getter=lambda instance: str(instance.id),
            item_id_getter=lambda instance: str(instance.id),
        ),
    ),
    (
        "experiment",
        FileSystemActivityCase(
            type_string="experiment",
            scope="Experiment",
            create_instance=lambda test: create_experiment(
                team_id=test.team.id,
                name="File system experiment",
                feature_flag_id=FeatureFlag.objects.create(
                    team=test.team,
                    key=f"exp-ff-{uuid4().hex}",
                    created_by=test.user,
                ).id,
                created_by_id=test.user.id,
            ),
            ref_getter=str,
            item_id_getter=str,
        ),
    ),
    (
        "insight",
        FileSystemActivityCase(
            type_string="insight",
            scope="Insight",
            create_instance=lambda test: Insight.objects.create(
                team=test.team,
                name="File system insight",
                saved=True,
                created_by=test.user,
                filters={"events": []},
            ),
            ref_getter=lambda instance: instance.short_id,
            item_id_getter=lambda instance: str(instance.id),
        ),
    ),
    (
        "session_recording_playlist",
        FileSystemActivityCase(
            type_string="session_recording_playlist",
            scope="SessionRecordingPlaylist",
            create_instance=lambda test: SessionRecordingPlaylist.objects.create(
                team=test.team,
                name="File system playlist",
                created_by=test.user,
                last_modified_by=test.user,
                type=SessionRecordingPlaylist.PlaylistType.COLLECTION,
            ),
            ref_getter=lambda instance: instance.short_id,
            item_id_getter=lambda instance: str(instance.id),
        ),
    ),
    (
        "cohort",
        FileSystemActivityCase(
            type_string="cohort",
            scope="Cohort",
            create_instance=lambda test: Cohort.objects.create(
                team=test.team,
                name="File system cohort",
                filters={"properties": []},
            ),
            ref_getter=lambda instance: str(instance.id),
            item_id_getter=lambda instance: str(instance.id),
        ),
    ),
    (
        "hog_function",
        FileSystemActivityCase(
            type_string=f"hog_function/{HogFunctionType.DESTINATION}",
            scope="HogFunction",
            create_instance=lambda test: HogFunction.objects.create(
                team=test.team,
                name="File system hog function",
                type=HogFunctionType.DESTINATION,
                hog="return []",
                created_by=test.user,
            ),
            ref_getter=lambda instance: str(instance.id),
            item_id_getter=lambda instance: str(instance.id),
        ),
    ),
    (
        "notebook",
        FileSystemActivityCase(
            type_string="notebook",
            scope="Notebook",
            create_instance=lambda test: Notebook.objects.create(
                team=test.team,
                title="File system notebook",
                created_by=test.user,
                last_modified_by=test.user,
            ),
            ref_getter=lambda instance: str(instance.short_id),
            item_id_getter=lambda instance: str(instance.short_id),
        ),
    ),
    (
        "survey",
        FileSystemActivityCase(
            type_string="survey",
            scope="Survey",
            create_instance=lambda test: Survey.objects.create(
                team=test.team,
                name=f"File system survey {uuid4().hex}",
                type=Survey.SurveyType.POPOVER,
                questions=[{"id": str(uuid4()), "type": "open", "question": "How are you?"}],
            ),
            ref_getter=lambda instance: str(instance.id),
            item_id_getter=lambda instance: str(instance.id),
            supports_restore=False,
        ),
    ),
    (
        "early_access_feature",
        FileSystemActivityCase(
            type_string="early_access_feature",
            scope="EarlyAccessFeature",
            create_instance=lambda test: EarlyAccessFeature.objects.create(
                team=test.team,
                name="File system EAF",
                stage=EarlyAccessFeature.Stage.DRAFT,
            ),
            ref_getter=lambda instance: str(instance.id),
            item_id_getter=lambda instance: str(instance.id),
            supports_restore=False,
        ),
    ),
]

RESTORABLE_FILE_SYSTEM_CASES = [case for case in FILE_SYSTEM_ACTIVITY_CASES if case[1].supports_restore]


class TestFileSystemOrdering(APIBaseTest):
    def test_order_by_last_viewed_at_desc(self) -> None:
        timestamp = now()

        FileSystem.objects.create(
            team=self.team,
            path="Testing/First",
            depth=2,
            type="insight",
            ref="first",
            shortcut=False,
            created_by=self.user,
            created_at=timestamp - timedelta(days=3),
        )
        FileSystem.objects.create(
            team=self.team,
            path="Testing/Second",
            depth=2,
            type="insight",
            ref="second",
            shortcut=False,
            created_by=self.user,
            created_at=timestamp - timedelta(days=2),
        )
        FileSystem.objects.create(
            team=self.team,
            path="Testing/Third",
            depth=2,
            type="insight",
            ref="third",
            shortcut=False,
            created_by=self.user,
            created_at=timestamp - timedelta(days=1),
        )
        FileSystem.objects.create(
            team=self.team,
            path="Testing/Fourth",
            depth=2,
            type="insight",
            ref="fourth",
            shortcut=False,
            created_by=self.user,
            created_at=timestamp - timedelta(hours=12),
        )

        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="insight",
            ref="first",
            viewed_at=timestamp - timedelta(hours=3),
        )
        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="insight",
            ref="second",
            viewed_at=timestamp - timedelta(hours=1),
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/file_system/",
            {"order_by": "-last_viewed_at", "not_type": "folder"},
        )

        assert response.status_code == status.HTTP_200_OK

        body = response.json()
        results = body["results"]
        # Recents is now view-log-first: it returns only items the user has actually viewed, newest
        # first. Never-viewed files (Third, Fourth) are not padded in. `count` reflects the returned
        # rows (no COUNT(*) over a join).
        paths = [item["path"] for item in results]
        assert paths == ["Testing/Second", "Testing/First"]
        assert body["count"] == 2

        assert parse_datetime(results[0]["last_viewed_at"]) == timestamp - timedelta(hours=1)
        assert parse_datetime(results[1]["last_viewed_at"]) == timestamp - timedelta(hours=3)

    def test_recents_excludes_shortcuts_and_stale_view_logs(self) -> None:
        timestamp = now()

        FileSystem.objects.create(
            team=self.team,
            path="Reports/Live",
            depth=2,
            type="insight",
            ref="live",
            shortcut=False,
            created_by=self.user,
        )
        # A shortcut shares (type, ref) with its canonical file; it must not show up as a duplicate.
        FileSystem.objects.create(
            team=self.team,
            path="Shortcuts/Live",
            depth=2,
            type="insight",
            ref="live",
            shortcut=True,
            created_by=self.user,
        )

        FileSystem.objects.create(
            team=self.team,
            path="Folders/Folder",
            depth=2,
            type="folder",
            ref="folder",
            shortcut=False,
            created_by=self.user,
        )

        FileSystemViewLog.objects.create(
            team=self.team, user=self.user, type="insight", ref="live", viewed_at=timestamp - timedelta(minutes=1)
        )
        # A view log whose canonical file was deleted must be skipped, not returned as a dead row.
        FileSystemViewLog.objects.create(
            team=self.team, user=self.user, type="insight", ref="gone", viewed_at=timestamp
        )
        # Folders are excluded by `not_type=folder`.
        FileSystemViewLog.objects.create(
            team=self.team, user=self.user, type="folder", ref="folder", viewed_at=timestamp
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/file_system/",
            {"order_by": "-last_viewed_at", "not_type": "folder"},
        )

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert [item["path"] for item in results] == ["Reports/Live"]

    def test_recents_ascending_returns_globally_oldest_within_limit(self) -> None:
        timestamp = now()

        # a viewed longest ago, c most recently.
        for ref, age_hours in (("a", 3), ("b", 2), ("c", 1)):
            FileSystem.objects.create(
                team=self.team, path=f"R/{ref}", depth=2, type="insight", ref=ref, shortcut=False, created_by=self.user
            )
            FileSystemViewLog.objects.create(
                team=self.team,
                user=self.user,
                type="insight",
                ref=ref,
                viewed_at=timestamp - timedelta(hours=age_hours),
            )

        response = self.client.get(
            f"/api/environments/{self.team.id}/file_system/",
            {"order_by": "last_viewed_at", "not_type": "folder", "limit": "2"},
        )

        assert response.status_code == status.HTTP_200_OK
        # Ascending + limit must pick the globally oldest two (a, b), oldest first — not the two most
        # recent reversed (b, c). Ordering and the slice both live in the view-log query.
        assert [item["ref"] for item in response.json()["results"]] == ["a", "b"]

    def test_recents_with_search_filters_viewed_items(self) -> None:
        timestamp = now()

        for path, ref in (("Revenue/Dashboard", "rev"), ("Growth/Dashboard", "growth")):
            FileSystem.objects.create(
                team=self.team, path=path, depth=2, type="insight", ref=ref, shortcut=False, created_by=self.user
            )
            FileSystemViewLog.objects.create(
                team=self.team, user=self.user, type="insight", ref=ref, viewed_at=timestamp - timedelta(minutes=1)
            )

        # Search-within-Recents shares the view-log-first path: it returns only viewed items whose
        # path matches the term.
        response = self.client.get(
            f"/api/environments/{self.team.id}/file_system/",
            {"order_by": "-last_viewed_at", "not_type": "folder", "search": "revenue"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert [item["path"] for item in response.json()["results"]] == ["Revenue/Dashboard"]


class TestFileSystemSearchNameOnly(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/environments/{self.team.id}/file_system/"
        FileSystem.objects.create(
            team=self.team,
            path="AlphaParent",
            depth=1,
            type="folder",
            ref="alpha-parent",
            shortcut=False,
            created_by=self.user,
        )
        FileSystem.objects.create(
            team=self.team,
            path="AlphaParent/Child",
            depth=2,
            type="folder",
            ref="alpha-child",
            shortcut=False,
            created_by=self.user,
        )

    def test_default_search_matches_parent_segments(self) -> None:
        response = self.client.get(self.url, {"search": "alphaparent", "type": "folder"})
        assert response.status_code == status.HTTP_200_OK
        paths = [item["path"] for item in response.json()["results"]]
        assert "AlphaParent" in paths
        assert "AlphaParent/Child" in paths

    def test_search_name_only_limits_to_basename(self) -> None:
        response = self.client.get(
            self.url,
            {"search": "alphaparent", "type": "folder", "search_name_only": "true"},
        )
        assert response.status_code == status.HTTP_200_OK
        paths = [item["path"] for item in response.json()["results"]]
        assert "AlphaParent" in paths
        assert "AlphaParent/Child" not in paths


class TestLogApiFileSystemView(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.factory = APIRequestFactory()
        # Any file-system-synced model serves; a flag is one this suite can create directly.
        self.viewed = FeatureFlag.objects.create(team=self.team, key="viewed-flag", created_by=self.user)

    @parameterized.expand(
        [
            ("anonymous_user", False, True, 0),
            ("missing_cookie", True, False, 0),
            ("authenticated_session", True, True, 1),
        ]
    )
    def test_log_api_file_system_view_conditions(
        self, _name: str, has_user: bool, has_cookie: bool, expected_count: int
    ) -> None:
        FileSystemViewLog.objects.all().delete()
        request = self.factory.get("/api/test/")
        request.user = self.user if has_user else AnonymousUser()
        if has_cookie:
            request.COOKIES[settings.SESSION_COOKIE_NAME] = "session-key"

        log_api_file_system_view(request, self.viewed)

        assert FileSystemViewLog.objects.count() == expected_count

    def test_log_api_file_system_view_skips_for_impersonated_session(self) -> None:
        FileSystemViewLog.objects.all().delete()
        request = self.factory.get("/api/test/")
        request.user = self.user
        request.COOKIES[settings.SESSION_COOKIE_NAME] = "session-key"

        with patch("posthog.api.file_system.file_system_logging.is_impersonated_session", return_value=True):
            log_api_file_system_view(request, self.viewed)

        assert FileSystemViewLog.objects.count() == 0


class TestFileSystemViewSetLogging(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        _ensure_session_cookie(self.client)


class TestFileSystemAgentHistory(APIBaseTest):
    def _mcp_client(self) -> APIClient:
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="Example key", secure_value=hash_key_value(key), scopes=["*"]
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}", HTTP_USER_AGENT="posthog/mcp-server")
        return client

    @parameterized.expand(
        [
            (True, True, "test", True),
            (True, True, "control", True),
            (True, True, False, False),
            (True, False, "test", False),
            (False, True, "test", False),
        ]
    )
    def test_mcp_records_only_authenticated_successful_object_accesses(
        self, key_auth: bool, mcp: bool, variant: str | bool, recorded: bool
    ) -> None:
        flag, url = _create_feature_flag_case(self)
        client = APIClient()
        headers = {"HTTP_USER_AGENT": "posthog/mcp-server" if mcp else "example-client"}
        if key_auth:
            key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                user=self.user, label="Example key", secure_value=hash_key_value(key), scopes=["*"]
            )
            headers["HTTP_AUTHORIZATION"] = f"Bearer {key}"
        else:
            client.force_login(self.user)
        client.credentials(**headers)
        with patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value=variant
        ):
            response = client.get(url)
            missing = client.get(f"/api/projects/{self.team.id}/feature_flags/999999999/")
        assert response.status_code == 200
        assert missing.status_code == 404
        logs = FileSystemAgentViewLog.objects.for_team(self.team.id).filter(team=self.team, user=self.user)
        assert list(logs.values_list("ref", flat=True)) == ([str(flag.id)] if recorded else [])
        if key_auth:
            assert not FileSystemViewLog.objects.filter(team=self.team, user=self.user).exists()

    @parameterized.expand(
        [(name, case) for name, case in FILE_SYSTEM_ACTIVITY_CASES if name in ("dashboard", "insight", "experiment")]
    )
    def test_mcp_records_supported_product_retrievals(self, name: str, case: FileSystemActivityCase) -> None:
        instance = case.create_instance(self)
        if name == "insight":
            FileSystem.objects.filter(team=self.team, ref=case.ref_getter(instance)).update(shortcut=None)
        client = self._mcp_client()
        endpoint = {"insight": "insights", "dashboard": "dashboards", "experiment": "experiments"}[name]
        with patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value="test"
        ):
            response = client.get(f"/api/projects/{self.team.id}/{endpoint}/{case.item_id_getter(instance)}/")
        assert response.status_code == 200, response.json()
        assert list(FileSystemAgentViewLog.objects.for_team(self.team.id).values_list("ref", flat=True)) == [
            case.ref_getter(instance)
        ]

    def test_mcp_records_writes_and_exact_key_lookup_without_recording_lists(self) -> None:
        _create_feature_flag_case(self)
        client = self._mcp_client()
        url = f"/api/projects/{self.team.id}/feature_flags/"
        with patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value="control"
        ):
            created = client.post(url, {"key": "example-created-flag", "name": "Example flag"}, format="json")
            assert created.status_code == 201, created.json()
            ref = str(created.json()["id"])
            updated = client.patch(f"{url}{ref}/", {"name": "Updated example flag"}, format="json")
            assert updated.status_code == 200
            assert client.get(url).status_code == 200
            assert client.get(url, {"key": "example-created-flag"}).status_code == 200
        assert list(FileSystemAgentViewLog.objects.for_team(self.team.id).values_list("ref", flat=True)) == [ref]

    def test_mcp_records_canvas_retrieval(self) -> None:
        channel = create_private_channel(self.team.id, self.user.id, name="Example channel", member_ids=[], star=False)
        assert channel is not None
        canvas_id = create_canvas(
            team_id=self.team.id,
            channel_id=channel.id,
            name="Example canvas",
            created_by_id=self.user.id,
        )
        client = self._mcp_client()
        with patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value="test"
        ):
            response = client.get(f"/api/projects/{self.team.id}/canvases/{canvas_id}/")
        assert response.status_code == 200, response.json()
        assert list(FileSystemAgentViewLog.objects.for_team(self.team.id).values_list("ref", flat=True)) == [
            str(canvas_id)
        ]

    def test_recording_failure_does_not_fail_the_object_request(self) -> None:
        _, url = _create_feature_flag_case(self)
        client = self._mcp_client()
        with (
            patch("posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value="test"),
            patch(
                "posthog.models.file_system.file_system_view_log.log_agent_file_system_view",
                side_effect=RuntimeError("Recording unavailable"),
            ),
        ):
            response = client.get(url)
        assert response.status_code == 200
        assert not FileSystemAgentViewLog.objects.for_team(self.team.id).exists()

    @parameterized.expand([("test",), ("control",), (False,)])
    def test_history_is_gated_and_preview_matches_both_variants(self, variant: str | bool) -> None:
        flag, _ = _create_feature_flag_case(self)
        moment = now()
        history = AgentHistory(
            accesses=(
                AgentFileAccess(
                    type="feature_flag",
                    ref=str(flag.id),
                    viewed_at=moment,
                    view_days=(moment.date() - timedelta(days=1), moment.date()),
                ),
            ),
            checked_at=moment,
        )
        with (
            patch(
                "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value=variant
            ),
            patch("posthog.api.file_system.file_system.get_agent_history", return_value=history) as history_source,
        ):
            recents = self.client.get(f"/api/projects/{self.team.id}/file_system/", {"order_by": "-last_viewed_at"})
            frequent = self.client.get(f"/api/projects/{self.team.id}/file_system/frequent/")
            history_source.side_effect = [history, AgentHistory(), AgentHistory()]
            preview = self.client.get(f"/api/projects/{self.team.id}/file_system/agent_recents_preview/")
        assert recents.status_code == frequent.status_code == preview.status_code == 200
        data = preview.json()
        assert data["browser_recents"] == data["frequent"] == []
        assert [item["ref"] for item in data["combined_recents"]] == [str(flag.id)]
        assert [item["ref"] for item in data["combined_frequent"]] == [str(flag.id)]
        preview_fields = {"id", "type", "ref", "path", "last_viewed_at"}
        assert [{key: item[key] for key in preview_fields} for item in recents.json()["results"]] == (
            data["combined_recents"] if variant == "test" else []
        )
        assert [{key: item[key] for key in preview_fields} for item in frequent.json()] == (
            data["combined_frequent"] if variant == "test" else []
        )
        assert data["latest_agent_access_at"] is not None
        assert data["agent_history_checked_at"] is not None
        assert not FileSystemViewLog.objects.filter(team=self.team, user=self.user).exists()

    @parameterized.expand([(True,), (False,)])
    def test_preview_bounds_output_and_hides_activity_without_visible_files(self, visible: bool) -> None:
        flag, _ = _create_feature_flag_case(self)
        files = FileSystem.objects.filter(team=self.team, type="feature_flag", ref=str(flag.id))
        if visible:
            files.update(path="x" * 20000, meta={"note": "x" * 990000})
        else:
            files.delete()
        moment = now()
        history = AgentHistory(
            accesses=(AgentFileAccess(type="feature_flag", ref=str(flag.id), viewed_at=moment, view_days=()),),
            checked_at=moment,
        )
        with patch("posthog.api.file_system.file_system.get_agent_history", return_value=history):
            response = self.client.get(f"/api/projects/{self.team.id}/file_system/agent_recents_preview/")
        assert response.status_code == 200
        data = response.json()
        assert (data["latest_agent_access_at"] is not None) == visible
        assert len(response.content) < 20000
        if visible:
            item = data["combined_recents"][0]
            assert set(item) == {"id", "type", "ref", "path", "last_viewed_at"}
            assert len(item["path"]) == 256
        else:
            assert data["combined_recents"] == []

    def test_preview_uses_authenticated_user_and_never_accepts_another_user_id(self) -> None:
        owner = self.user
        flag, _ = _create_feature_flag_case(self)
        moment = now()
        other_user = self._create_user("another@example.com")
        self.client.force_login(other_user)

        def history_for_user(team, user, **kwargs):
            if user.id == owner.id:
                return AgentHistory(
                    accesses=(
                        AgentFileAccess(
                            type="feature_flag", ref=str(flag.id), viewed_at=moment, view_days=(moment.date(),)
                        ),
                    )
                )
            return AgentHistory()

        with patch("posthog.api.file_system.file_system.get_agent_history", side_effect=history_for_user):
            response = self.client.get(
                f"/api/projects/{self.team.id}/file_system/agent_recents_preview/", {"user_id": owner.id}
            )
        assert response.status_code == 200
        assert response.json()["combined_recents"] == []
        assert response.json()["latest_agent_access_at"] is None


class TestFileSystemLogViewEndpoint(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        _ensure_session_cookie(self.client)

    @parameterized.expand(
        [
            ("feature_flag", _feature_flag_view_target, False),
            ("experiment", _experiment_view_target, True),
        ]
    )
    def test_log_view_endpoint_creates_entry(self, _name: str, view_target, requires_ee: bool) -> None:
        if requires_ee and not settings.EE_AVAILABLE:
            raise unittest.SkipTest("Enterprise features unavailable")

        FileSystemViewLog.objects.all().delete()

        file_type, ref = view_target(self)

        response = self.client.post(
            f"/api/environments/{self.team.id}/file_system/log_view/",
            {"type": file_type, "ref": ref},
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT

        log_entry = FileSystemViewLog.objects.get()
        assert log_entry.type == file_type
        assert log_entry.ref == ref

    def test_log_view_endpoint_rejects_impersonated_session(self) -> None:
        FileSystemViewLog.objects.all().delete()

        obj, _ = _create_feature_flag_case(self)
        representation = obj.get_file_system_representation()

        with patch("posthog.decorators.is_impersonated_session", return_value=True):
            response = self.client.post(
                f"/api/environments/{self.team.id}/file_system/log_view/",
                {"type": representation.type, "ref": str(representation.ref)},
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert FileSystemViewLog.objects.count() == 0

    def test_log_view_endpoint_lists_entries(self) -> None:
        FileSystemViewLog.objects.all().delete()

        earlier = now() - timedelta(hours=1)
        later = now()

        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="scene",
            ref="First",
            viewed_at=earlier,
        )
        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="scene",
            ref="Second",
            viewed_at=later,
        )
        data: dict = {"type": "scene", "limit": 10}
        response = self.client.get(
            f"/api/environments/{self.team.id}/file_system/log_view/",
            data=data,
        )

        assert response.status_code == status.HTTP_200_OK

        payload = response.json()
        assert [entry["ref"] for entry in payload] == ["Second", "First"]
        assert all(entry["type"] == "scene" for entry in payload)
        assert all("viewed_at" in entry for entry in payload)


class TestFileSystemDeletion(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        _ensure_session_cookie(self.client)

    def _assert_activity_log_count(self, scope: str, activity: str, item_id: str, expected: int = 1) -> None:
        count = ActivityLog.objects.filter(
            team_id=self.team.id,
            scope=scope,
            activity=activity,
            item_id=str(item_id),
        ).count()
        assert count == expected, f"Expected {expected} '{activity}' log entries for {scope} {item_id}, found {count}"

    def test_deleting_last_copy_soft_deletes_feature_flag(self) -> None:
        flag = FeatureFlag.objects.create(team=self.team, key="delete-flag", created_by=self.user)
        file_entry = FileSystem.objects.get(team=self.team, type="feature_flag", ref=str(flag.id))

        response = self.client.delete(
            f"/api/environments/{self.team.id}/file_system/{file_entry.id}/",
        )

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        assert payload["deleted"][0]["mode"] == "soft"
        assert payload["deleted"][0]["type"] == "feature_flag"
        assert payload["deleted"][0]["can_undo"] is True
        assert payload["deleted"][0]["path"] == file_entry.path

        flag.refresh_from_db()
        assert flag.deleted is True

    def test_deleting_non_last_copy_only_removes_entry(self) -> None:
        action = create_action(team=self.team, name="Delete action", created_by=self.user)
        primary_entry = FileSystem.objects.get(team=self.team, type="action", ref=str(action.id))
        duplicate_entry = FileSystem.objects.create(
            team=self.team,
            path="Unfiled/Actions/Extra copy",
            depth=3,
            type="action",
            ref=str(action.id),
            shortcut=False,
            created_by=self.user,
        )

        response = self.client.delete(
            f"/api/environments/{self.team.id}/file_system/{duplicate_entry.id}/",
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert FileSystem.objects.filter(team=self.team, type="action", ref=str(action.id)).count() == 1
        assert get_action(action_id=action.id, team_id=self.team.id).deleted is False
        assert FileSystem.objects.filter(id=primary_entry.id).exists()

    def test_deleting_unknown_type_raises_error(self) -> None:
        entry = FileSystem.objects.create(
            team=self.team,
            path="Unfiled/Unknown/Item",
            depth=3,
            type="unknown_type",
            ref="mystery",
            shortcut=False,
            created_by=self.user,
        )

        response = self.client.delete(
            f"/api/environments/{self.team.id}/file_system/{entry.id}/",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert FileSystem.objects.filter(id=entry.id).exists()

    def test_deleting_folder_with_unknown_type_aborts(self) -> None:
        folder = FileSystem.objects.create(
            team=self.team,
            path="Unfiled/Unknown",
            depth=2,
            type="folder",
            ref=None,
            shortcut=False,
            created_by=self.user,
        )
        FileSystem.objects.create(
            team=self.team,
            path="Unfiled/Unknown/Item",
            depth=3,
            type="unknown_type",
            ref="mystery",
            shortcut=False,
            created_by=self.user,
        )

        response = self.client.delete(
            f"/api/environments/{self.team.id}/file_system/{folder.id}/",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert FileSystem.objects.filter(team=self.team, path="Unfiled/Unknown/Item").exists()

    @parameterized.expand([("plain",), ("active_dependent_flag",), ("depends_on_inactive_flag",)])
    @patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=True)
    def test_undo_delete_restores_feature_flag(self, setup: str, _mock_approvals_enabled) -> None:
        flag = FeatureFlag.objects.create(team=self.team, key="undo-flag", created_by=self.user)
        if setup == "active_dependent_flag":
            FeatureFlag.objects.create(
                team=self.team,
                key="dependent-flag",
                created_by=self.user,
                filters={
                    "groups": [
                        {
                            "properties": [
                                {"key": str(flag.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                            ],
                            "rollout_percentage": 100,
                        }
                    ]
                },
            )
        elif setup == "depends_on_inactive_flag":
            # Restore skips the serializer's enable-side check, which refuses to turn on a flag
            # whose conditions depend on a disabled flag.
            dependency = FeatureFlag.objects.create(
                team=self.team, key="dependency-flag", created_by=self.user, active=False
            )
            flag.filters = {
                "groups": [
                    {
                        "properties": [
                            {
                                "key": str(dependency.id),
                                "type": "flag",
                                "value": True,
                                "operator": "flag_evaluates_to",
                            }
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            }
            flag.save()
        file_entry = FileSystem.objects.get(team=self.team, type="feature_flag", ref=str(flag.id))

        delete_response = self.client.delete(
            f"/api/environments/{self.team.id}/file_system/{file_entry.id}/",
        )

        assert delete_response.status_code == status.HTTP_200_OK
        flag.refresh_from_db()
        assert flag.deleted is True
        # Trash leaves active alone: deleted already stops the flag serving.
        assert flag.active is True

        undo_response = self.client.post(
            f"/api/environments/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "feature_flag", "ref": str(flag.id)}]},
        )

        assert undo_response.status_code == status.HTTP_200_OK
        assert FileSystem.objects.filter(team=self.team, type="feature_flag", ref=str(flag.id)).exists()
        # Re-fetch instead of refresh_from_db: mypy narrows the earlier truthy assert on deleted,
        # which makes asserting False on the same instance unreachable.
        restored = FeatureFlag.objects.get(pk=flag.pk)
        assert restored.active is True
        assert restored.deleted is False
        assert not ChangeRequest.objects.filter(team=self.team).exists()

    def test_undo_delete_refuses_feature_flag_targeting_deleted_cohort(self) -> None:
        cohort = Cohort.objects.create(team=self.team, name="Retired cohort", deleted=True)
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="undo-cohort-flag",
            created_by=self.user,
            filters={
                "groups": [
                    {"properties": [{"key": "id", "type": "cohort", "value": cohort.id}], "rollout_percentage": 100}
                ]
            },
        )
        file_entry = FileSystem.objects.get(team=self.team, type="feature_flag", ref=str(flag.id))
        delete_response = self.client.delete(f"/api/environments/{self.team.id}/file_system/{file_entry.id}/")
        assert delete_response.status_code == status.HTTP_200_OK

        undo_response = self.client.post(
            f"/api/environments/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "feature_flag", "ref": str(flag.id)}]},
        )

        assert undo_response.status_code == status.HTTP_400_BAD_REQUEST
        assert undo_response.json()["detail"] == (
            f"Cohort 'Retired cohort' (ID {cohort.id}) has been deleted. Restore the cohort, choose another cohort, or remove this condition."
        )
        assert FeatureFlag.objects_including_soft_deleted.get(pk=flag.pk).deleted is True

    @parameterized.expand([("hidden", 400), ("deleted", 400), ("viewable", 200)])
    def test_undo_delete_checks_the_cohorts_a_cohort_includes(self, included_state: str, expected_status: int) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        # A cohort's creator keeps access, so another member creates the included cohort.
        included = Cohort.objects.create(
            team=self.team,
            name="Included cohort",
            deleted=included_state == "deleted",
            groups=[{"properties": [{"key": "email", "value": "x@example.com", "type": "person"}]}],
            created_by=self._create_user("cohort-owner@example.com"),
        )
        if included_state == "hidden":
            create_access_control(
                team_id=self.team.id,
                resource="cohort",
                resource_id=str(included.pk),
                access_level="none",
                organization_member_id=self.organization_membership.id,
            )
        cohort = Cohort.objects.create(
            team=self.team,
            name="Outer cohort",
            created_by=self.user,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [{"type": "AND", "values": [{"type": "cohort", "key": "id", "value": included.pk}]}],
                }
            },
        )
        file_entry = FileSystem.objects.get(team=self.team, type="cohort", ref=str(cohort.id))
        delete_response = self.client.delete(f"/api/environments/{self.team.id}/file_system/{file_entry.id}/")
        assert delete_response.status_code == status.HTTP_200_OK

        undo_response = self.client.post(
            f"/api/environments/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "cohort", "ref": str(cohort.id)}]},
        )

        assert undo_response.status_code == expected_status, undo_response.json()
        if included_state == "hidden":
            assert undo_response.json()["detail"] == (
                f"This cohort can't be restored because it includes cohort with id {included.pk}, which you don't have access to."
            )
        elif included_state == "deleted":
            assert undo_response.json()["detail"] == (
                f"This cohort includes cohort 'Included cohort' (ID {included.pk}), which has been deleted. Restore that cohort first."
            )
        assert Cohort.objects.get(pk=cohort.pk).deleted is (expected_status != 200)

    @parameterized.expand([("exact_type", "cohort"), ("padded_type", " cohort ")])
    def test_undo_delete_restores_a_cohort_together_with_the_cohort_it_includes(
        self, _name: str, included_type: str
    ) -> None:
        # The outer cohort has the lower id, so a batch restores it before the cohort it includes.
        cohort = Cohort.objects.create(team=self.team, name="Outer cohort", created_by=self.user)
        included = Cohort.objects.create(
            team=self.team,
            name="Included cohort",
            groups=[{"properties": [{"key": "email", "value": "x@example.com", "type": "person"}]}],
            created_by=self.user,
        )
        assert cohort.pk < included.pk
        Cohort.objects.filter(pk=cohort.pk).update(
            filters={
                "properties": {
                    "type": "AND",
                    "values": [{"type": "AND", "values": [{"type": "cohort", "key": "id", "value": included.pk}]}],
                }
            }
        )
        for item in (cohort, included):
            file_entry = FileSystem.objects.get(team=self.team, type="cohort", ref=str(item.pk))
            delete_response = self.client.delete(f"/api/environments/{self.team.id}/file_system/{file_entry.id}/")
            assert delete_response.status_code == status.HTTP_200_OK

        undo_response = self.client.post(
            f"/api/environments/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "cohort", "ref": str(cohort.pk)}, {"type": included_type, "ref": str(included.pk)}]},
            format="json",
        )

        assert undo_response.status_code == status.HTTP_200_OK, undo_response.json()
        assert Cohort.objects.get(pk=included.pk).deleted is False
        assert Cohort.objects.get(pk=cohort.pk).deleted is False

    def test_undo_delete_restores_original_path(self) -> None:
        flag = FeatureFlag(team=self.team, key="undo-path-flag", created_by=self.user)
        flag._create_in_folder = "Restored/Flags"
        flag.save()
        file_entry = FileSystem.objects.get(team=self.team, type="feature_flag", ref=str(flag.id))
        original_path = file_entry.path

        delete_response = self.client.delete(
            f"/api/environments/{self.team.id}/file_system/{file_entry.id}/",
        )

        assert delete_response.status_code == status.HTTP_200_OK
        assert not FileSystem.objects.filter(team=self.team, type="feature_flag", ref=str(flag.id)).exists()

        undo_response = self.client.post(
            f"/api/environments/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "feature_flag", "ref": str(flag.id), "path": original_path}]},
        )

        assert undo_response.status_code == status.HTTP_200_OK
        restored_entry = FileSystem.objects.get(team=self.team, type="feature_flag", ref=str(flag.id))
        assert restored_entry.path == original_path

    @parameterized.expand(FILE_SYSTEM_ACTIVITY_CASES)
    def test_file_system_delete_emits_single_activity_log(self, _name: str, case: FileSystemActivityCase) -> None:
        ActivityLog.objects.all().delete()
        instance = case.create_instance(self)
        ActivityLog.objects.all().delete()

        ref = case.ref_getter(instance)
        item_id = case.item_id_getter(instance)
        entry = FileSystem.objects.get(team=self.team, type=case.type_string, ref=ref)

        response = self.client.delete(
            f"/api/environments/{self.team.id}/file_system/{entry.id}/",
        )

        assert response.status_code == status.HTTP_200_OK
        self._assert_activity_log_count(case.scope, "deleted", item_id)

    @parameterized.expand(RESTORABLE_FILE_SYSTEM_CASES)
    def test_file_system_restore_emits_single_activity_log(self, _name: str, case: FileSystemActivityCase) -> None:
        ActivityLog.objects.all().delete()
        instance = case.create_instance(self)
        ActivityLog.objects.all().delete()

        ref = case.ref_getter(instance)
        item_id = case.item_id_getter(instance)
        entry = FileSystem.objects.get(team=self.team, type=case.type_string, ref=ref)

        delete_response = self.client.delete(
            f"/api/environments/{self.team.id}/file_system/{entry.id}/",
        )

        assert delete_response.status_code == status.HTTP_200_OK

        undo_response = self.client.post(
            f"/api/environments/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": case.type_string, "ref": ref}]},
        )

        assert undo_response.status_code == status.HTTP_200_OK
        self._assert_activity_log_count(case.scope, "deleted", item_id)
        self._assert_activity_log_count(case.scope, "restored", item_id)

    def test_insight_restore_activity_log_includes_name(self) -> None:
        ActivityLog.objects.all().delete()
        insight = Insight.objects.create(
            team=self.team,
            name="File system insight",
            saved=True,
            created_by=self.user,
            filters={"events": []},
        )
        entry = FileSystem.objects.get(team=self.team, type="insight", ref=insight.short_id)

        self.client.delete(f"/api/environments/{self.team.id}/file_system/{entry.id}/")
        self.client.post(
            f"/api/environments/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "insight", "ref": insight.short_id}]},
        )

        log = ActivityLog.objects.get(scope="Insight", activity="restored", item_id=str(insight.id))
        assert log.detail["name"] == "File system insight"  # type: ignore

    def test_cohort_restore_activity_log_includes_name(self) -> None:
        ActivityLog.objects.all().delete()
        cohort = Cohort.objects.create(team=self.team, name="File system cohort", filters={"properties": []})
        entry = FileSystem.objects.get(team=self.team, type="cohort", ref=str(cohort.id))

        self.client.delete(f"/api/environments/{self.team.id}/file_system/{entry.id}/")
        self.client.post(
            f"/api/environments/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "cohort", "ref": str(cohort.id)}]},
        )

        log = ActivityLog.objects.get(scope="Cohort", activity="restored", item_id=str(cohort.id))
        assert log.detail["name"] == "File system cohort"  # type: ignore
