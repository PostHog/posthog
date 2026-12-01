from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid4

import unittest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.utils.dateparse import parse_datetime
from django.utils.timezone import now

from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIRequestFactory

from posthog.api.file_system.file_system_logging import AGENT_RECENTS_RECORDING_FLAG, log_api_file_system_view
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_view_log import FileSystemAgentViewLog, FileSystemViewLog
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.session_recordings.models.session_recording_playlist import SessionRecordingPlaylist

from products.actions.backend.facade.api import get_action
from products.actions.backend.facade.testing import create_action
from products.approvals.backend.models import ChangeRequest
from products.cdp.backend.models.hog_functions.hog_function import HogFunction, HogFunctionType
from products.cohorts.backend.models.cohort import Cohort
from products.dashboards.backend.models.dashboard import Dashboard
from products.early_access_features.backend.models import EarlyAccessFeature
from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.models import Insight
from products.surveys.backend.models import Survey


def _ensure_session_cookie(client) -> None:
    session = client.session
    session.save()
    client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key


def _create_feature_flag_case(testcase: "TestFileSystemViewSetLogging"):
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
        flag_patch = patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value=True
        )
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        # Any file-system-synced model serves; a flag is one this suite can create directly.
        self.viewed = FeatureFlag.objects.create(team=self.team, key="viewed-flag", created_by=self.user)

    @parameterized.expand(
        [
            ("anonymous_user", False, True, "", 0),
            ("missing_cookie", True, False, "", 0),
            ("authenticated_session", True, True, "", 1),
            ("agent", True, False, "mcp", 1),
            ("agent_normalized_header", True, False, " MCP ", 1),
            ("anonymous_agent", False, False, "mcp", 0),
        ]
    )
    def test_log_api_file_system_view_conditions(
        self, _name: str, has_user: bool, has_cookie: bool, client: str, expected_count: int
    ) -> None:
        FileSystemViewLog.objects.all().delete()
        request = self.factory.get("/api/test/", HTTP_X_POSTHOG_CLIENT=client)
        request.user = self.user if has_user else AnonymousUser()
        if has_cookie:
            request.COOKIES[settings.SESSION_COOKIE_NAME] = "session-key"

        log_api_file_system_view(request, self.viewed)

        if client.strip().lower() == "mcp":
            assert FileSystemAgentViewLog.objects.for_team(self.team.id).count() == expected_count
            assert FileSystemViewLog.objects.count() == 0
        else:
            assert FileSystemViewLog.objects.count() == expected_count
            assert FileSystemAgentViewLog.objects.for_team(self.team.id).count() == 0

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

    @parameterized.expand(
        [
            (action, variant)
            for action in (
                "retrieve",
                "retrieve_by_key",
                "retrieve_by_upper_key",
                "missing_key",
                "create",
                "partial_update",
                "list",
                "failed_update",
            )
            for variant in ("test", "control", False)
        ]
    )
    def test_agent_object_access_updates_recents(self, action: str, variant: str | bool) -> None:
        flag_patch = patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag",
            side_effect=lambda key, *args, **kwargs: True if key == AGENT_RECENTS_RECORDING_FLAG else variant,
        )
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="Agent", user=self.user, secure_value=hash_key_value(key), scopes=["*"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}", HTTP_X_POSTHOG_CLIENT="mcp")
        flag, detail_url = _create_feature_flag_case(self)
        base_url = f"/api/projects/{self.team.id}/feature_flags/"
        FileSystemViewLog.objects.all().delete()

        if action == "create":
            response = self.client.post(
                base_url, {"key": "agent-created-flag", "filters": {"groups": [{"properties": []}]}}
            )
        elif action == "partial_update":
            response = self.client.patch(detail_url, {"name": "Agent updated flag"})
        elif action == "failed_update":
            response = self.client.patch(detail_url, {"key": ""})
        elif action in {"retrieve_by_key", "retrieve_by_upper_key", "missing_key"}:
            key_filter = "missing-flag" if action == "missing_key" else flag.key
            if action == "retrieve_by_upper_key":
                key_filter = key_filter.upper()
            response = self.client.get(base_url, {"key": key_filter})
        else:
            response = self.client.get(detail_url if action == "retrieve" else base_url)

        if action in {"list", "failed_update", "missing_key"}:
            assert response.status_code == (400 if action == "failed_update" else 200)
            assert not FileSystemViewLog.objects.exists()
            assert not FileSystemAgentViewLog.objects.for_team(self.team.id).exists()
            return

        assert response.status_code == (201 if action == "create" else 200), response.data
        flag_id = response.data["id"] if action == "create" else flag.id
        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/", {"order_by": "-last_viewed_at", "not_type": "folder"}
        )
        assert response.status_code == 200
        expected = [("feature_flag", str(flag_id))] if variant == "test" else []
        assert [(item["type"], item["ref"]) for item in response.json()["results"]] == expected
        assert not FileSystemViewLog.objects.exists()
        log = FileSystemAgentViewLog.objects.for_team(self.team.id).get()
        assert log.user_id == self.user.id
        assert log.team_id == self.team.id
        with patch("posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value=False):
            response = self.client.get(f"/api/projects/{self.team.id}/file_system/", {"order_by": "-last_viewed_at"})
        assert response.json()["results"] == []

    def test_recording_flag_stops_agent_history(self) -> None:
        flag, detail_url = _create_feature_flag_case(self)
        with patch("posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value=False):
            response = self.client.get(detail_url, HTTP_X_POSTHOG_CLIENT="mcp")
        assert response.status_code == 200
        assert not FileSystemAgentViewLog.objects.for_team(self.team.id).filter(ref=str(flag.id)).exists()

    def test_preview_uses_production_queries_without_changing_history(self) -> None:
        flag, detail_url = _create_feature_flag_case(self)
        with patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag",
            side_effect=lambda key, *args, **kwargs: key == AGENT_RECENTS_RECORDING_FLAG,
        ):
            response = self.client.get(detail_url, HTTP_X_POSTHOG_CLIENT="mcp")
            assert response.status_code == 200
            browser = self.client.get(
                f"/api/projects/{self.team.id}/file_system/", {"order_by": "-last_viewed_at"}
            ).json()["results"]
            response = self.client.get(f"/api/projects/{self.team.id}/file_system/agent_recents_preview/")
            assert response.status_code == 200, response.json()
            preview = response.json()
        with patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value="test"
        ):
            combined = self.client.get(
                f"/api/projects/{self.team.id}/file_system/", {"order_by": "-last_viewed_at"}
            ).json()["results"]

        assert preview["browser_recents"] == browser == []
        assert preview["combined_recents"] == combined
        assert [row["ref"] for row in combined] == [str(flag.id)]
        assert preview["latest_agent_access_at"] is not None
        assert not FileSystemViewLog.objects.filter(user=self.user).exists()
        assert FileSystemAgentViewLog.objects.for_team(self.team.id).filter(user=self.user).count() == 1

    def test_preview_keeps_history_scoped_to_request_user(self) -> None:
        flag, detail_url = _create_feature_flag_case(self)
        with patch("posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag", return_value=True):
            assert self.client.get(detail_url, HTTP_X_POSTHOG_CLIENT="mcp").status_code == 200
        other_user = self._create_user("other@example.com")
        self.client.force_login(other_user)
        response = self.client.get(
            f"/api/projects/{self.team.id}/file_system/agent_recents_preview/", {"user_id": self.user.id}
        )

        assert response.status_code == 200, response.json()
        assert response.json()["browser_recents"] == []
        assert response.json()["combined_recents"] == []
        assert response.json()["latest_agent_access_at"] is None
        assert FileSystemAgentViewLog.objects.for_team(self.team.id).get(user=self.user).ref == str(flag.id)

    @parameterized.expand([("test",), ("control",), (False,)])
    def test_agent_frequency_is_gated_and_preview_matches_both_variants(self, variant: str | bool) -> None:
        flag, detail_url = _create_feature_flag_case(self)
        moment = now()
        with patch(
            "posthog.api.file_system.file_system_logging.posthoganalytics.get_feature_flag",
            side_effect=lambda key, *args, **kwargs: True if key == AGENT_RECENTS_RECORDING_FLAG else variant,
        ):
            for day in (1, 0):
                with time_machine.travel(moment - timedelta(days=day), tick=False):
                    assert self.client.get(detail_url, HTTP_X_POSTHOG_CLIENT="mcp").status_code == 200
            frequent = self.client.get(f"/api/projects/{self.team.id}/file_system/frequent/")
            preview = self.client.get(f"/api/projects/{self.team.id}/file_system/agent_recents_preview/")

        assert frequent.status_code == preview.status_code == 200
        data = preview.json()
        assert data["frequent"] == []
        assert [row["ref"] for row in data["combined_frequent"]] == [str(flag.id)]
        assert frequent.json() == (data["combined_frequent"] if variant == "test" else data["frequent"])
        assert not FileSystemViewLog.objects.filter(team=self.team, user=self.user).exists()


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

        obj, _ = _create_feature_flag_case(self)  # type: ignore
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
