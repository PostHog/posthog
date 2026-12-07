"""Integration tests for visual_review DRF views."""

from datetime import timedelta
from urllib.parse import quote, urlencode
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.helpers.trigram_search import MAX_SEARCH_LENGTH
from posthog.models import Team

from products.visual_review.backend.facade import api
from products.visual_review.backend.facade.contracts import (
    AGENT_QUARANTINE_MAX_DAYS,
    CreateRunInput,
    SnapshotManifestItem,
)
from products.visual_review.backend.facade.enums import (
    ActorType,
    BaselineMode,
    ReviewState,
    RunPurpose,
    RunStatus,
    RunType,
    SnapshotResult,
)
from products.visual_review.backend.logic import artifact_store, ci_status, errors, github_api, quarantine, runs
from products.visual_review.backend.models import Repo, Run, RunSnapshot
from products.visual_review.backend.presentation.serializers import FinalizeConflictSerializer
from products.visual_review.backend.tests.conftest import PRODUCT_DATABASES, VisualReviewTeamScopedTestMixin


class TestRepoViewSet(VisualReviewTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    @parameterized.expand(
        [
            ("installed", 12345, "org/my-repo", False, "fresh", status.HTTP_201_CREATED),
            ("installed_other_case", 12345, "Org/My-Repo", False, "fresh", status.HTTP_201_CREATED),
            ("not_installed", 777, "org/elsewhere", False, "fresh", status.HTTP_400_BAD_REQUEST),
            ("name_of_another_id", 12345, "org/other-repo", False, "fresh", status.HTTP_400_BAD_REQUEST),
            ("renamed_since_cached", 12345, "org/my-repo", False, "renamed", status.HTTP_400_BAD_REQUEST),
            ("taken_by_another_team", 12345, "org/my-repo", True, "fresh", status.HTTP_409_CONFLICT),
            ("rate_limited", 12345, "org/my-repo", False, "rate_limited", status.HTTP_429_TOO_MANY_REQUESTS),
        ]
    )
    def test_create_repo(self, _name: str, repo_id: int, full_name: str, taken: bool, github_state: str, expected: int):
        if taken:
            other_team = Team.objects.create(organization=self.organization, name="Other project")
            Repo.objects.unscoped().create(team_id=other_team.id, repo_external_id=12345, repo_full_name="org/my-repo")
        live_names = {12345: "org/my-repo", 23456: "org/other-repo"}
        if github_state == "renamed":
            live_names[12345] = "org/my-repo-renamed"

        def repository_by_id(method: str, path: str, **kwargs) -> MagicMock:
            repo_id_in_path = int(path.removeprefix("/repositories/"))
            if repo_id_in_path not in live_names:
                return MagicMock(status_code=404)
            return MagicMock(status_code=200, json=lambda: {"full_name": live_names[repo_id_in_path]})

        github = MagicMock()
        github.list_all_cached_repositories.return_value = [
            {"id": 12345, "name": "my-repo", "full_name": "org/my-repo"},
            {"id": 23456, "name": "other-repo", "full_name": "org/other-repo"},
        ]
        github.api_request.side_effect = repository_by_id
        if github_state == "rate_limited":
            github.list_all_cached_repositories.side_effect = GitHubRateLimitError("limited", retry_after=30)

        with patch.object(github_api, "get_github_integration_for_team", return_value=github):
            response = self.client.post(
                f"/api/projects/{self.team.id}/visual_review/repos/",
                {"repo_external_id": repo_id, "repo_full_name": full_name},
                format="json",
            )

        self.assertEqual(response.status_code, expected)
        created = Repo.objects.filter(team_id=self.team.id, repo_external_id=repo_id)
        if expected == status.HTTP_201_CREATED:
            self.assertEqual(response.json()["repo_full_name"], "org/my-repo")
            self.assertEqual(list(created.values_list("repo_full_name", flat=True)), ["org/my-repo"])
        else:
            self.assertFalse(created.exists())
        if expected == status.HTTP_429_TOO_MANY_REQUESTS:
            self.assertEqual(response["Retry-After"], "30")

    def test_create_repo_without_a_github_integration_is_refused(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/repos/",
            {"repo_external_id": 12345, "repo_full_name": "org/my-repo"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_list_repos(self):
        existing_count = self.client.get(f"/api/projects/{self.team.id}/visual_review/repos/").json()["count"]
        api.create_repo(team_id=self.team.id, repo_external_id=111, repo_full_name="org/first")
        api.create_repo(team_id=self.team.id, repo_external_id=222, repo_full_name="org/second")

        response = self.client.get(f"/api/projects/{self.team.id}/visual_review/repos/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"] - existing_count, 2)

    def test_retrieve_project(self):
        repo = api.create_repo(team_id=self.team.id, repo_external_id=333, repo_full_name="org/test")

        response = self.client.get(f"/api/projects/{self.team.id}/visual_review/repos/{repo.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["repo_full_name"], "org/test")

    def test_patch_repo_applies_every_setting_in_the_body(self):
        repo = api.create_repo(team_id=self.team.id, repo_external_id=555, repo_full_name="org/settings")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/visual_review/repos/{repo.id}/",
            {"enable_pr_comments": True, "debt_digest_enabled": True, "auto_quarantine_mode": "preview"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["enable_pr_comments"])
        self.assertTrue(data["debt_digest_enabled"])
        self.assertEqual(data["auto_quarantine_mode"], "preview")

    def test_patch_repo_refuses_a_baseline_path_outside_the_repo(self):
        repo = api.create_repo(team_id=self.team.id, repo_external_id=556, repo_full_name="org/settings")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/visual_review/repos/{repo.id}/",
            {"baseline_file_paths": {"storybook": "../outside.yml"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(api.get_repo(repo.id, team_id=self.team.id).baseline_file_paths, {})

    def test_retrieve_project_not_found(self):
        import uuid

        response = self.client.get(f"/api/projects/{self.team.id}/visual_review/repos/{uuid.uuid4()}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("head_known", True, "head_known", status.HTTP_204_NO_CONTENT, None, []),
            (
                "head_unknown",
                True,
                "head_unknown",
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "lift_commit_unknown",
                ["Button"],
            ),
            ("no_integration", True, "no_integration", status.HTTP_400_BAD_REQUEST, None, ["Button"]),
            ("rate_limited", True, "rate_limited", status.HTTP_429_TOO_MANY_REQUESTS, "rate_limited", ["Button"]),
            ("repeat_lift_while_head_unknown", False, "head_unknown", status.HTTP_204_NO_CONTENT, None, []),
        ]
    )
    def test_expire_quarantine_takes_only_an_identifier(
        self, _name, quarantined, github_state, expected_status, expected_code, expected_active
    ):
        repo = api.create_repo(team_id=self.team.id, repo_external_id=444, repo_full_name="org/expire")
        if quarantined:
            quarantine.quarantine_identifier(
                repo_id=repo.id,
                identifier="Button",
                run_type=RunType.STORYBOOK,
                reason="flaky",
                user_id=self.user.id,
                team_id=self.team.id,
            )
        github = MagicMock()
        github.get_default_branch.return_value = "master"
        github.api_request.return_value = MagicMock(status_code=200, json=lambda: {"sha": "abc123"})
        integration_error = None
        if github_state == "head_unknown":
            github.api_request.return_value = MagicMock(status_code=502)
        elif github_state == "no_integration":
            integration_error = errors.GitHubIntegrationNotFoundError("none")
        elif github_state == "rate_limited":
            github.get_default_branch.side_effect = GitHubRateLimitError("limited", retry_after=30)

        with patch.object(
            github_api, "get_github_integration_for_repo", return_value=github, side_effect=integration_error
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/visual_review/repos/{repo.id}/quarantine/{RunType.STORYBOOK}/expire",
                {"identifier": "Button"},
                format="json",
            )

        assert response.status_code == expected_status
        if expected_code:
            assert response.json()["code"] == expected_code
        active = quarantine.list_quarantined_identifiers(repo.id, team_id=self.team.id)
        assert [entry.identifier for entry in active] == expected_active

    @parameterized.expand(
        [
            ("agent_without_expiry", ActorType.AGENT, None, AGENT_QUARANTINE_MAX_DAYS),
            ("agent_past_the_cap", ActorType.AGENT, 365, AGENT_QUARANTINE_MAX_DAYS),
            ("agent_within_the_cap", ActorType.AGENT, 7, 7),
            ("human_without_expiry", ActorType.HUMAN, None, None),
            ("human_past_the_cap", ActorType.HUMAN, 365, 365),
        ]
    )
    def test_an_agent_quarantine_always_expires_within_the_cap(self, _name, source, requested_days, expected_days):
        repo = api.create_repo(team_id=self.team.id, repo_external_id=666, repo_full_name="org/agent")
        before = timezone.now()
        requested = None if requested_days is None else before + timedelta(days=requested_days)

        entry = quarantine.quarantine_identifier(
            repo_id=repo.id,
            identifier="Button",
            run_type=RunType.STORYBOOK,
            reason="flaky",
            user_id=self.user.id,
            team_id=self.team.id,
            expires_at=requested,
            source=source,
        )

        if expected_days is None:
            assert entry.expires_at is None
        else:
            window = timedelta(days=expected_days)
            assert entry.expires_at is not None
            assert before + window <= entry.expires_at <= timezone.now() + window

    @parameterized.expand(
        [
            ("without_a_reason", {}),
            ("with_a_past_expiry", {"reason": "flaky", "expires_at": "2020-01-01T00:00:00Z"}),
        ]
    )
    def test_opening_a_quarantine_rejects_bad_input(self, _name, body):
        repo = api.create_repo(team_id=self.team.id, repo_external_id=555, repo_full_name="org/open")
        quarantine.quarantine_identifier(
            repo_id=repo.id,
            identifier="Button",
            run_type=RunType.STORYBOOK,
            reason="flaky",
            user_id=self.user.id,
            team_id=self.team.id,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/repos/{repo.id}/quarantine/{RunType.STORYBOOK}",
            {"identifier": "Button", **body},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert [
            entry.identifier for entry in quarantine.list_quarantined_identifiers(repo.id, team_id=self.team.id)
        ] == ["Button"]


class TestRunViewSet(VisualReviewTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    def setUp(self):
        super().setUp()
        self.vr_project = api.create_repo(team_id=self.team.id, repo_external_id=99999, repo_full_name="org/test")

    @patch("products.visual_review.backend.storage.ArtifactStorage.get_presigned_upload_url")
    def test_create_run(self, mock_presigned):
        mock_presigned.return_value = {
            "url": "https://s3.example.com/upload",
            "fields": {"key": "value"},
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/runs/",
            {
                "repo_id": str(self.vr_project.id),
                "run_type": "storybook",
                "commit_sha": "abc123def456789",
                "branch": "main",
                "pr_number": 42,
                "snapshots": [
                    {"identifier": "Button-primary", "content_hash": "hash1", "width": 100, "height": 200},
                    {"identifier": "Card-default", "content_hash": "hash2", "width": 150, "height": 250},
                ],
                "baseline_hashes": {},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertIn("run_id", data)
        self.assertIn("uploads", data)
        self.assertEqual(len(data["uploads"]), 2)
        upload_hashes = {u["content_hash"] for u in data["uploads"]}
        self.assertEqual(upload_hashes, {"hash1", "hash2"})

    @patch("products.visual_review.backend.storage.StoryIndexStorage.get_presigned_upload_url")
    @patch("products.visual_review.backend.storage.StoryIndexStorage.exists", return_value=False)
    @patch("products.visual_review.backend.storage.ArtifactStorage.get_presigned_upload_url")
    def test_add_snapshots_records_the_story_index_and_asks_for_the_map(
        self, mock_artifact_presigned, _mock_exists, mock_index_presigned
    ):
        mock_artifact_presigned.return_value = {"url": "https://s3.example.com/upload", "fields": {"key": "png"}}
        mock_index_presigned.return_value = {"url": "https://s3.example.com/upload", "fields": {"key": "map"}}
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id, run_type=RunType.STORYBOOK, commit_sha="abc", branch="main", snapshots=[]
            ),
            team_id=self.team.id,
        )
        story_index_hash = "a" * 64

        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/runs/{create_result.run_id}/add-snapshots/",
            {
                "snapshots": [{"identifier": "Button-primary", "content_hash": "hash1", "width": 100, "height": 200}],
                "story_index_hash": story_index_hash,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json()["story_index_upload"],
            {"content_hash": story_index_hash, "url": "https://s3.example.com/upload", "fields": {"key": "map"}},
        )
        run = Run.objects.get(id=create_result.run_id)
        self.assertEqual(run.metadata["story_index_hash"], story_index_hash)

    def test_retrieve_run(self):
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id,
                run_type=RunType.STORYBOOK,
                commit_sha="abc123",
                branch="trunk-merge/pr-42",
                pr_number=42,
                purpose=RunPurpose.OBSERVE,
                snapshots=[],
            ),
            team_id=self.team.id,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/visual_review/runs/{create_result.run_id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["commit_sha"], "abc123")
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["purpose"], "observe")

    def test_get_run_snapshots(self):
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id,
                run_type=RunType.STORYBOOK,
                commit_sha="abc123",
                branch="main",
                snapshots=[
                    SnapshotManifestItem(identifier="Button", content_hash="h1"),
                    SnapshotManifestItem(identifier="Card", content_hash="h2"),
                ],
            ),
            team_id=self.team.id,
        )

        # The row shift the diff pipeline stored has to survive the trip
        # through the facade DTO and the serializer, because the badge and the
        # band overlays are built from it.
        RunSnapshot.objects.filter(run_id=create_result.run_id, identifier="Button").update(
            diff_metadata={
                "row_shift": {
                    "inserted_rows": 1,
                    "deleted_rows": 0,
                    "changed_rows": 0,
                    "residual_pixel_count": 0,
                    "residual_percentage": 0.0,
                    "raw_diff_percentage": 2.4,
                    "bands": [{"y": 210, "rows": 1, "kind": "inserted"}],
                }
            }
        )

        response = self.client.get(f"/api/projects/{self.team.id}/visual_review/runs/{create_result.run_id}/snapshots/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        results = data["results"]
        self.assertEqual(len(results), 2)
        identifiers = {s["identifier"] for s in results}
        self.assertEqual(identifiers, {"Button", "Card"})

        by_identifier = {s["identifier"]: s for s in results}
        row_shift = by_identifier["Button"]["row_shift"]
        self.assertEqual(row_shift["inserted_rows"], 1)
        self.assertEqual(row_shift["raw_diff_percentage"], 2.4)
        self.assertEqual(row_shift["bands"], [{"y": 210, "rows": 1, "kind": "inserted"}])
        self.assertIsNone(by_identifier["Card"]["row_shift"])

    def _create_run_with_results(self, results: dict[str, str]) -> tuple[str, dict[str, str]]:
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id,
                run_type=RunType.STORYBOOK,
                commit_sha="abc123",
                branch="main",
                snapshots=[
                    SnapshotManifestItem(identifier=identifier, content_hash=f"hash-{identifier}")
                    for identifier in results
                ],
            ),
            team_id=self.team.id,
        )
        run_id = str(create_result.run_id)
        for identifier, result in results.items():
            artifact, _ = artifact_store.get_or_create_artifact(
                repo_id=self.vr_project.id,
                content_hash=f"hash-{identifier}",
                storage_path=f"visual_review/hash-{identifier}",
            )
            RunSnapshot.objects.filter(run_id=run_id, identifier=identifier).update(
                result=result, current_artifact=artifact
            )
        snapshot_ids = {
            str(identifier): str(snapshot_id)
            for identifier, snapshot_id in RunSnapshot.objects.filter(run_id=run_id).values_list("identifier", "id")
        }
        return run_id, snapshot_ids

    @parameterized.expand(
        [
            ("quarantined_excluded_by_default", "Button", {}, {"Card", "Dialog"}, 1),
            (
                "quarantined_included_when_requested",
                "Button",
                {"include_quarantined": "true"},
                {"Button", "Card", "Dialog"},
                1,
            ),
            (
                "unchanged_excluded",
                "Button",
                {"include_quarantined": "true", "exclude_unchanged": "true"},
                {"Button", "Card"},
                1,
            ),
            ("unchanged_and_quarantined_excluded", "Button", {"exclude_unchanged": "true"}, {"Card"}, 1),
            ("one_snapshot_by_id", "Button", {"include_quarantined": "true", "snapshot_id": "Dialog"}, {"Dialog"}, 0),
            (
                "only_quarantined_with_unchanged",
                "Dialog",
                {"include_quarantined": "true", "quarantined_only": "true"},
                {"Dialog"},
                1,
            ),
        ]
    )
    def test_get_run_snapshots_filters(
        self, _name, quarantined_identifier, params, expected_identifiers, expected_quarantined_count
    ):
        run_id, snapshot_ids = self._create_run_with_results(
            {"Button": SnapshotResult.CHANGED, "Card": SnapshotResult.CHANGED, "Dialog": SnapshotResult.UNCHANGED}
        )
        quarantine.quarantine_identifier(
            repo_id=self.vr_project.id,
            identifier=quarantined_identifier,
            run_type=RunType.STORYBOOK,
            reason="flaky",
            user_id=self.user.id,
            team_id=self.team.id,
        )
        if "snapshot_id" in params:
            params = {**params, "snapshot_id": snapshot_ids[params["snapshot_id"]]}

        response = self.client.get(
            f"/api/projects/{self.team.id}/visual_review/runs/{run_id}/snapshots/?{urlencode(params)}"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert {s["identifier"] for s in data["results"]} == expected_identifiers
        assert data["count"] == len(expected_identifiers)
        assert data["quarantined_count"] == expected_quarantined_count

    @patch(
        "products.visual_review.backend.storage.ArtifactStorage.get_presigned_download_url",
        return_value="https://s3.example.com/download",
    )
    def test_get_run_snapshots_signs_urls_only_for_the_page(self, mock_presigned_download):
        run_id, _ = self._create_run_with_results(
            {"Button": SnapshotResult.CHANGED, "Card": SnapshotResult.UNCHANGED, "Dialog": SnapshotResult.UNCHANGED}
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/visual_review/runs/{run_id}/snapshots/?limit=1&offset=1"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 3
        assert [s["identifier"] for s in data["results"]] == ["Card"]
        assert data["next"] is not None
        assert mock_presigned_download.call_count == 1

    @patch("products.visual_review.backend.tasks.tasks.process_run_diffs.delay")
    def test_complete_run_no_changes(self, mock_delay):
        """Runs with no changes complete immediately without triggering diff task."""
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id,
                run_type=RunType.STORYBOOK,
                commit_sha="abc123",
                branch="main",
                snapshots=[],
            ),
            team_id=self.team.id,
        )

        complete_url = f"/api/projects/{self.team.id}/visual_review/runs/{create_result.run_id}/complete/"
        response = self.client.post(complete_url, {"check_run_id": "111"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["status"], "completed")
        mock_delay.assert_not_called()

        response = self.client.post(complete_url, {"check_run_id": "222"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run = Run.objects.get(id=create_result.run_id)
        self.assertEqual(run.metadata["github_check_run_id"], "222")

    def test_approve_run(self):
        # Create artifact directly via logic (API no longer exposes register_artifact)
        artifact_store.get_or_create_artifact(
            repo_id=self.vr_project.id,
            content_hash="new_hash",
            storage_path="visual_review/new_hash",
        )

        # Create run with changed snapshot
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id,
                run_type=RunType.STORYBOOK,
                commit_sha="abc123",
                branch="main",
                snapshots=[SnapshotManifestItem(identifier="Button", content_hash="new_hash")],
                baseline_hashes={"Button": "old_hash"},
            ),
            team_id=self.team.id,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/runs/{create_result.run_id}/approve/",
            {
                "snapshots": [{"identifier": "Button", "new_hash": "new_hash"}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Per-snapshot approval is DB only — run not finalized
        self.assertFalse(response.json()["run"]["approved"])
        self.assertEqual(response.json()["head_run"]["id"], str(create_result.run_id))

    def test_reject_list_and_undo_a_decision_through_the_api(self):
        Repo.objects.filter(id=self.vr_project.id).update(baseline_mode=BaselineMode.LEDGER)
        run = Run.objects.create(
            repo_id=self.vr_project.id,
            team_id=self.team.id,
            run_type=RunType.STORYBOOK,
            commit_sha="p1a",
            branch="feat",
            pr_number=1,
            status=RunStatus.COMPLETED,
        )
        RunSnapshot.objects.create(
            run=run,
            team_id=self.team.id,
            identifier="Button",
            result=SnapshotResult.CHANGED,
            baseline_hash="b0",
            current_hash="b1",
            review_state=ReviewState.PENDING,
        )
        runs_url = f"/api/projects/{self.team.id}/visual_review/runs/{run.id}"
        button = {"identifier": "Button", "new_hash": "b1"}

        with patch.object(github_api, "pull_request_state", return_value=None):
            no_reason = self.client.post(f"{runs_url}/reject/", {"snapshots": [button]}, format="json")
            rejected = self.client.post(
                f"{runs_url}/reject/", {"snapshots": [{**button, "reason": "Too blue"}]}, format="json"
            )
            wrong_hash = self.client.post(
                f"{runs_url}/approve/", {"snapshots": [{**button, "new_hash": "b2"}]}, format="json"
            )
            listed = self.client.get(f"{runs_url}/snapshots/?review_state=rejected")
            seen_seq = listed.json()["results"][0]["decision"]["seq"]
            cleared = self.client.post(
                f"{runs_url}/clear/", {"identifiers": ["Button"], "expected_seq": seen_seq}, format="json"
            )

        self.assertEqual(no_reason.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(rejected.status_code, status.HTTP_200_OK)
        self.assertEqual((rejected.json()["head_run"]["id"], rejected.json()["progress"]["rejected"]), (str(run.id), 1))
        self.assertEqual(wrong_hash.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            (wrong_hash.json()["code"], [s["identifier"] for s in wrong_hash.json()["snapshots"]]),
            ("hash_mismatch", ["Button"]),
        )
        decision = listed.json()["results"][0]["decision"]
        self.assertEqual((decision["state"], decision["via"], decision["reason"]), ("rejected", "web", "Too blue"))
        self.assertEqual(cleared.status_code, status.HTTP_200_OK)
        self.assertEqual(cleared.json()["progress"]["needs_review"], 1)

    def test_finalize_run(self):
        artifact_store.get_or_create_artifact(
            repo_id=self.vr_project.id,
            content_hash="new_hash",
            storage_path="visual_review/new_hash",
        )
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id,
                run_type=RunType.STORYBOOK,
                commit_sha="abc123",
                branch="main",
                snapshots=[SnapshotManifestItem(identifier="Button", content_hash="new_hash")],
                baseline_hashes={"Button": "old_hash"},
            ),
            team_id=self.team.id,
        )
        with (
            patch(
                "products.visual_review.backend.logic.baselines._resolve_baselines_with_merge_base",
                return_value=({"Button": "old_hash"}, 0),
            ),
            patch("products.visual_review.backend.tasks.tasks.process_run_diffs.delay"),
        ):
            runs.complete_run(create_result.run_id)
        runs.finish_processing(create_result.run_id)

        # No PR on this run, so nothing is pushed, but approve_all + finalize marks it approved.
        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/runs/{create_result.run_id}/finalize/",
            {"approve_all": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["run"]["approved"])

    def test_finalize_conflict_bodies_match_the_declared_conflict_schema(self):
        run_ids = []
        for commit_sha in ("abc123", "def456"):
            create_result = api.create_run(
                CreateRunInput(
                    repo_id=self.vr_project.id,
                    run_type=RunType.STORYBOOK,
                    commit_sha=commit_sha,
                    branch="feature/stale",
                    snapshots=[SnapshotManifestItem(identifier="Button", content_hash="new_hash")],
                    baseline_hashes={"Button": "new_hash"},
                ),
                team_id=self.team.id,
            )
            with (
                patch(
                    "products.visual_review.backend.logic.baselines._resolve_baselines_with_merge_base",
                    return_value=({"Button": "new_hash"}, 0),
                ),
                patch("products.visual_review.backend.tasks.tasks.process_run_diffs.delay"),
            ):
                runs.complete_run(create_result.run_id)
            run_ids.append(create_result.run_id)

        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/runs/{run_ids[0]}/finalize/", {}, format="json"
        )

        self.assertEqual((response.status_code, response.json()["code"]), (status.HTTP_409_CONFLICT, "stale_run"))
        declared = FinalizeConflictSerializer(data=response.json())
        self.assertTrue(declared.is_valid(), declared.errors)

    @parameterized.expand(
        [
            ("add_images_true", {"approve_all": True, "add_images_to_comment_on_pr": True}, True),
            ("add_images_false", {"approve_all": True, "add_images_to_comment_on_pr": False}, False),
            ("add_images_default", {"approve_all": True}, False),
        ]
    )
    def test_finalize_run_always_comments_and_forwards_add_images(
        self, _name: str, body: dict, expect_add_images: bool
    ):
        artifact_store.get_or_create_artifact(
            repo_id=self.vr_project.id,
            content_hash="new_hash",
            storage_path="visual_review/new_hash",
        )
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id,
                run_type=RunType.STORYBOOK,
                commit_sha="abc123",
                branch="main",
                snapshots=[SnapshotManifestItem(identifier="Button", content_hash="new_hash")],
                baseline_hashes={"Button": "old_hash"},
            ),
            team_id=self.team.id,
        )
        with (
            patch(
                "products.visual_review.backend.logic.baselines._resolve_baselines_with_merge_base",
                return_value=({"Button": "old_hash"}, 0),
            ),
            patch("products.visual_review.backend.tasks.tasks.process_run_diffs.delay"),
        ):
            runs.complete_run(create_result.run_id)
        runs.finish_processing(create_result.run_id)

        with (
            patch("products.visual_review.backend.logic.ci_status._post_commit_status"),
            patch("django.db.transaction.on_commit", side_effect=lambda fn, *a, **k: fn()),
            patch("products.visual_review.backend.tasks.tasks.post_approval_comment.delay") as delay,
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/visual_review/runs/{create_result.run_id}/finalize/",
                body,
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The comment is always dispatched; the flag only forwards whether to embed images.
        self.assertTrue(delay.called)
        self.assertEqual(delay.call_args.args[2], expect_add_images)

    @parameterized.expand(
        [
            ("posted", "visual_review:write", "a" * 40, ci_status.StatusPost.POSTED, status.HTTP_200_OK),
            (
                "refused_by_github",
                "visual_review:write",
                "a" * 40,
                ci_status.StatusPost.REFUSED,
                status.HTTP_502_BAD_GATEWAY,
            ),
            ("read_scope", "visual_review:read", "a" * 40, ci_status.StatusPost.POSTED, status.HTTP_403_FORBIDDEN),
            (
                "path_segments",
                "visual_review:write",
                "../../pulls/1",
                ci_status.StatusPost.POSTED,
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "fragment_suffix",
                "visual_review:write",
                "a" * 40 + "#x",
                ci_status.StatusPost.POSTED,
                status.HTTP_400_BAD_REQUEST,
            ),
            ("short_sha", "visual_review:write", "abc123", ci_status.StatusPost.POSTED, status.HTTP_400_BAD_REQUEST),
            (
                "uppercase_sha",
                "visual_review:write",
                "A" * 40,
                ci_status.StatusPost.POSTED,
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    def test_skip_reports_a_commit_that_needs_no_run(
        self, _name: str, scope: str, commit_sha: str, post, expected_status: int
    ):
        Repo.objects.filter(id=self.vr_project.id).update(
            baseline_mode=BaselineMode.LEDGER, commit_status_gate_enabled=True
        )
        key = self.create_personal_api_key_with_scopes([scope])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")

        with patch.object(ci_status, "_send_commit_status", return_value=post):
            response = self.client.post(
                f"/api/projects/{self.team.id}/visual_review/runs/skip/",
                {
                    "repo_id": str(self.vr_project.id),
                    "run_type": "storybook",
                    "commit_sha": commit_sha,
                    "branch": "feat",
                },
                format="json",
            )

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_200_OK:
            assert response.json()["outcome"] == "posted"
        if expected_status == status.HTTP_502_BAD_GATEWAY:
            assert "Re-run this job" in response.json()["detail"]
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert response.json()["attr"] == "commit_sha"

    def _changed_snapshot_for_tolerate(self) -> tuple[str, str]:
        artifact_store.get_or_create_artifact(
            repo_id=self.vr_project.id,
            content_hash="new_hash",
            storage_path="visual_review/new_hash",
        )
        create_result = api.create_run(
            CreateRunInput(
                repo_id=self.vr_project.id,
                run_type=RunType.STORYBOOK,
                commit_sha="abc123",
                branch="main",
                snapshots=[SnapshotManifestItem(identifier="Button", content_hash="new_hash")],
                baseline_hashes={"Button": "old_hash"},
            ),
            team_id=self.team.id,
        )
        snapshot = RunSnapshot.objects.get(run_id=create_result.run_id, identifier="Button")
        # The diff pipeline normally classifies the snapshot — short-circuit it here
        # so the test stays a permission-boundary test rather than an integration test.
        snapshot.result = SnapshotResult.CHANGED
        snapshot.save(update_fields=["result"])
        return str(create_result.run_id), str(snapshot.id)

    @parameterized.expand(
        [
            ("session_auth", None, status.HTTP_200_OK),
            ("personal_api_key_write_scope", "visual_review:write", status.HTTP_200_OK),
            ("personal_api_key_read_scope", "visual_review:read", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_mark_tolerated_permission_boundary(self, _name: str, scope: str | None, expected_status: int):
        run_id, snapshot_id = self._changed_snapshot_for_tolerate()

        if scope is not None:
            key = self.create_personal_api_key_with_scopes([scope])
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")

        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/runs/{run_id}/tolerate/",
            {"snapshot_id": snapshot_id},
            format="json",
        )

        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("unchanged_picture", "", SnapshotResult.UNCHANGED, status.HTTP_201_CREATED),
            ("unapproved_change", ReviewState.PENDING, SnapshotResult.CHANGED, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_lift_on_merge_records_a_request_or_explains_the_refusal(
        self, _name: str, review_state: str, result: str, expected_status: int
    ):
        quarantined = quarantine.quarantine_identifier(
            repo_id=self.vr_project.id,
            identifier="Button",
            run_type=RunType.STORYBOOK,
            reason="flaky",
            user_id=self.user.id,
            team_id=self.team.id,
        )
        run = Run.objects.create(
            team_id=self.team.id,
            repo_id=self.vr_project.id,
            run_type=RunType.STORYBOOK,
            branch="fix-flake",
            commit_sha="abc123",
            pr_number=7,
            status=RunStatus.COMPLETED,
        )
        snapshot = RunSnapshot.objects.create(
            team_id=self.team.id,
            run=run,
            identifier="Button",
            current_hash="h1",
            baseline_hash="h1" if result == SnapshotResult.UNCHANGED else "h0",
            result=result,
            review_state=review_state,
            is_quarantined=True,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/visual_review/runs/{run.id}/lift_on_merge/",
            {"identifier": snapshot.identifier},
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_201_CREATED:
            body = response.json()
            assert (body["quarantine_id"], body["pr_number"], body["expected_hash"], body["state"]) == (
                str(quarantined.id),
                7,
                "h1",
                "pending",
            )
            listed = self.client.get(f"/api/projects/{self.team.id}/visual_review/runs/{run.id}/quarantine_lifts/")
            assert [entry["id"] for entry in listed.json()] == [body["id"]]
        else:
            assert "Approve the new picture first" in response.json()["detail"]

    def _seed_history_row(
        self,
        sha: str,
        branch: str,
        content_hash: str,
        *,
        baseline_content_hash: str | None = None,
        run_type: str = RunType.STORYBOOK,
        run_status: str = RunStatus.COMPLETED,
        result: str = SnapshotResult.UNCHANGED,
        diff_metadata: dict | None = None,
    ) -> RunSnapshot:
        """Create one Run + one RunSnapshot directly, with full control over result and status."""
        artifact, _ = artifact_store.get_or_create_artifact(
            repo_id=self.vr_project.id,
            content_hash=content_hash,
            storage_path=f"visual_review/{content_hash}",
        )
        # History dedup keys on `baseline_artifact_id`, so tests must seed it.
        # Default to the same artifact as `current_` for trivial cases.
        baseline_artifact = artifact
        if baseline_content_hash is not None and baseline_content_hash != content_hash:
            baseline_artifact, _ = artifact_store.get_or_create_artifact(
                repo_id=self.vr_project.id,
                content_hash=baseline_content_hash,
                storage_path=f"visual_review/{baseline_content_hash}",
            )
        # Only one un-superseded run per (repo, branch, run_type) is allowed (partial unique
        # index). Supersede the prior latest with the new run's id before insert.
        new_id = uuid4()
        Run.objects.filter(
            repo_id=self.vr_project.id, branch=branch, run_type=run_type, superseded_by_id__isnull=True
        ).update(superseded_by_id=new_id)
        run = Run.objects.create(
            id=new_id,
            repo_id=self.vr_project.id,
            team_id=self.team.id,
            run_type=run_type,
            commit_sha=sha,
            branch=branch,
            status=run_status,
        )
        return RunSnapshot.objects.create(
            run=run,
            team_id=self.team.id,
            identifier="Button",
            current_hash=content_hash,
            current_artifact=artifact,
            baseline_artifact=baseline_artifact,
            result=result,
            diff_metadata=diff_metadata if diff_metadata is not None else {},
        )

    def _history_url(self, identifier: str, run_type: str = RunType.STORYBOOK) -> str:
        return (
            f"/api/projects/{self.team.id}/visual_review/repos/{self.vr_project.id}"
            f"/snapshots/{run_type}/{quote(identifier, safe='')}/"
        )

    def test_snapshot_history(self):
        """History returns one entry per *baseline transition* — every time
        the committed `.snapshots.yml` baseline actually moved.

        LAG-on-`baseline_artifact_id` (ASC) keeps the FIRST run of each
        baseline period, so the user sees the inception event plus every
        change since. Tolerated drift / pixel jitter (current_ flickers but
        baseline_ stays put) collapse naturally — no `result` filter needed.
        """
        # Two master runs sharing baseline `base-1` — collapse; the older
        # one is the inception event for that baseline period.
        self._seed_history_row(sha="aaa1111", branch="master", content_hash="hash-A", baseline_content_hash="base-1")
        self._seed_history_row(sha="aaa2222", branch="master", content_hash="hash-A", baseline_content_hash="base-1")
        # New baseline on main — distinct entry (transition to base-2).
        self._seed_history_row(
            sha="bbb1111",
            branch="main",
            content_hash="hash-B",
            baseline_content_hash="base-2",
            result=SnapshotResult.CHANGED,
        )
        # Tolerated drift on master: current_ flickers, baseline stays at
        # base-2 — must NOT create a new entry (the prod bug behind 252
        # fake events on a single tolerated-drift story). The pair aligned
        # with nothing moved, which is a row shift of zero, not a shift.
        self._seed_history_row(
            sha="ddd0000",
            branch="master",
            content_hash="hash-jitter",
            baseline_content_hash="base-2",
            diff_metadata={
                "row_shift": {
                    "inserted_rows": 0,
                    "deleted_rows": 0,
                    "changed_rows": 3,
                    "residual_pixel_count": 40,
                    "residual_percentage": 0.01,
                    "raw_diff_percentage": 0.01,
                    "bands": [],
                }
            },
        )
        # Absorbed shift on master: baseline stays at base-2, but the rows
        # moved, and that trace only lives in history — must be an entry.
        self._seed_history_row(
            sha="ddd0001",
            branch="master",
            content_hash="hash-shift",
            baseline_content_hash="base-2",
            diff_metadata={
                "row_shift": {
                    "inserted_rows": 1,
                    "deleted_rows": 0,
                    "changed_rows": 0,
                    "residual_pixel_count": 0,
                    "residual_percentage": 0.0,
                    "raw_diff_percentage": 3.2,
                    "bands": [{"y": 20, "rows": 1, "kind": "inserted"}],
                }
            },
        )
        # Master keeps absorbing a shift against the same baseline, with jitter
        # giving every run its own image: one entry per baseline period, not
        # one per run.
        self._seed_history_row(
            sha="ddd0002",
            branch="master",
            content_hash="hash-shift-jitter",
            baseline_content_hash="base-2",
            diff_metadata={
                "row_shift": {
                    "inserted_rows": 1,
                    "deleted_rows": 0,
                    "changed_rows": 0,
                    "residual_pixel_count": 0,
                    "residual_percentage": 0.0,
                    "raw_diff_percentage": 3.2,
                    "bands": [{"y": 20, "rows": 1, "kind": "inserted"}],
                }
            },
        )
        # An actionable layout change recurs on every run until its baseline
        # moves, so it rides the baseline transition instead of its shift.
        self._seed_history_row(
            sha="ddd0003",
            branch="master",
            content_hash="hash-layout",
            baseline_content_hash="base-2",
            result=SnapshotResult.CHANGED,
            diff_metadata={
                "row_shift": {
                    "inserted_rows": 40,
                    "deleted_rows": 0,
                    "changed_rows": 0,
                    "residual_pixel_count": 0,
                    "residual_percentage": 0.0,
                    "raw_diff_percentage": 12.0,
                    "bands": [{"y": 80, "rows": 40, "kind": "inserted"}],
                }
            },
        )

        # PR-branch run — filtered out by branch.
        self._seed_history_row(
            sha="ddd1111", branch="feat/something", content_hash="hash-feat", baseline_content_hash="base-3"
        )
        # Playwright run on master — filtered out by run_type.
        self._seed_history_row(
            sha="ccc1111",
            branch="master",
            content_hash="hash-pw",
            baseline_content_hash="base-pw",
            run_type=RunType.PLAYWRIGHT,
        )
        # Pending master run — filtered out by status (no baseline_artifact yet).
        self._seed_history_row(
            sha="eee1111",
            branch="master",
            content_hash="hash-pending",
            baseline_content_hash="base-pending",
            run_status=RunStatus.PENDING,
            result=SnapshotResult.NEW,
        )

        response = self.client.get(self._history_url("Button"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        results = body["results"]
        # Two baseline transitions: aaa1111 (inception, base-1) and bbb1111
        # (transition to base-2), plus the absorbed shift ddd0001. aaa2222
        # collapses into aaa1111's period; ddd0000 collapses into bbb1111's.
        self.assertEqual(body["count"], 3)
        # Output is newest-first.
        self.assertEqual([entry["commit_sha"] for entry in results], ["ddd0001", "bbb1111", "aaa1111"])
        self.assertEqual(results[0]["row_shift"]["inserted_rows"], 1)
        self.assertIsNone(results[1]["row_shift"])
        for entry in results:
            self.assertIn("snapshot_id", entry)
            self.assertIn("review_state", entry)
            self.assertIn("diff_percentage", entry)

    def test_snapshot_history_with_special_chars_in_identifier(self):
        """Identifiers with `--`, spaces and dots round-trip via percent-encoding.

        Note: identifiers containing `/` are NOT supported with this encoding scheme —
        ASGI servers decode `%2F` to `/` before URL routing, breaking the path regex.
        Don't ship snapshot identifiers with literal slashes.
        """
        response = self.client.get(self._history_url("Components-Button--default v2.0"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 0)


class TestRepoRunsSearch(VisualReviewTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    def setUp(self):
        super().setUp()
        self.vr_project = api.create_repo(team_id=self.team.id, repo_external_id=88888, repo_full_name="org/searchtest")
        # Two completed runs with no changes — both land in the "clean" review state.
        self.run_login = Run.objects.create(
            repo_id=self.vr_project.id,
            team_id=self.team.id,
            run_type=RunType.STORYBOOK,
            commit_sha="abc1234deadbeefcafef00d",
            branch="feature/login",
            pr_number=101,
            status=RunStatus.COMPLETED,
        )
        self.run_logout = Run.objects.create(
            repo_id=self.vr_project.id,
            team_id=self.team.id,
            run_type=RunType.PLAYWRIGHT,
            commit_sha="fed9876feedface00112233",
            branch="fix/logout",
            pr_number=202,
            status=RunStatus.COMPLETED,
        )

    def _runs_url(self, **params: str) -> str:
        base = f"/api/projects/{self.team.id}/visual_review/repos/{self.vr_project.id}/runs/"
        if not params:
            return base
        return f"{base}?{urlencode(params)}"

    def _team_runs_url(self, **params: str) -> str:
        base = f"/api/projects/{self.team.id}/visual_review/runs/"
        if not params:
            return base
        return f"{base}?{urlencode(params)}"

    def _branches(self, response_json: dict) -> set[str]:
        return {run["branch"] for run in response_json["results"]}

    @parameterized.expand(
        [
            # Exact substring on branch ("feature" stays below the fuzzy threshold for fix/logout).
            ("branch_substring", "feature", {"feature/login"}),
            # Exact substring on run type.
            ("run_type", "playwright", {"fix/logout"}),
            # Commit SHA matches by prefix.
            ("commit_sha_prefix", "abc1234", {"feature/login"}),
            # A substring that is not a prefix of the SHA must not match (prefix, not substring).
            ("commit_sha_mid_substring_excluded", "deadbeef", set()),
            # PR number matches exactly.
            ("pr_number", "101", {"feature/login"}),
            # Case-insensitive.
            ("case_insensitive", "FEATURE", {"feature/login"}),
            # A typo in the branch still matches via trigram similarity.
            ("fuzzy_branch_typo", "featuer", {"feature/login"}),
            # A typo in the run type still matches via trigram similarity.
            ("fuzzy_run_type_typo", "storybok", {"feature/login"}),
            ("no_match", "zzzznomatch", set()),
        ]
    )
    def test_search_filters_runs(self, _name: str, search: str, expected_branches: set[str]):
        response = self.client.get(self._runs_url(search=search))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._branches(response.json()), expected_branches)

    def test_exact_matches_hide_fuzzy_matches_and_set_match_type(self):
        # "login" is a substring of feature/login (exact) and a fuzzy match for fix/logout (similar).
        # With an exact match present, the fuzzy-only match is suppressed.
        results = self.client.get(self._runs_url(search="login")).json()["results"]

        self.assertEqual([run["branch"] for run in results], ["feature/login"])
        self.assertEqual([run["search_match_type"] for run in results], ["exact"])

    def test_match_type_is_null_without_search(self):
        results = self.client.get(self._runs_url()).json()["results"]

        self.assertTrue(results)
        self.assertTrue(all(run["search_match_type"] is None for run in results))

    def test_blank_search_returns_all_runs(self):
        response = self.client.get(self._runs_url(search=""))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._branches(response.json()), {"feature/login", "fix/logout"})

    def test_search_composes_with_review_state(self):
        """Search narrows within whichever review state is active, not the whole repo."""
        both = self.client.get(self._runs_url(review_state="clean"))
        self.assertEqual(self._branches(both.json()), {"feature/login", "fix/logout"})

        scoped = self.client.get(self._runs_url(review_state="clean", search="feature"))
        self.assertEqual(scoped.status_code, status.HTTP_200_OK)
        self.assertEqual(self._branches(scoped.json()), {"feature/login"})

        # A run that exists but is not in the requested state is excluded even on a match.
        other_state = self.client.get(self._runs_url(review_state="processing", search="feature"))
        self.assertEqual(self._branches(other_state.json()), set())

    @parameterized.expand(
        [
            ("repo_runs_unknown", "_runs_url", "approved"),
            ("repo_runs_empty", "_runs_url", ""),
            ("team_runs_unknown", "_team_runs_url", "approved"),
        ]
    )
    def test_unknown_review_state_is_rejected(self, _name: str, url_builder: str, review_state: str):
        response = self.client.get(getattr(self, url_builder)(review_state=review_state))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("needs_review", str(response.json()))

    def test_team_wide_endpoint_supports_search(self):
        # The project-wide endpoint (exposed as the MCP tool) shares the same search path.
        response = self.client.get(self._team_runs_url(search="feature"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._branches(response.json()), {"feature/login"})

    @parameterized.expand([("repo_scoped", "_runs_url"), ("team_wide", "_team_runs_url")])
    def test_overlong_search_is_rejected(self, _name: str, url_method: str):
        # Cap the term before it reaches the trigram comparison (pathological CPU cost).
        url = getattr(self, url_method)(search="x" * (MAX_SEARCH_LENGTH + 1))
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class TestMalformedUuid(VisualReviewTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    # 13 hex chars in the final group — the shape that reached us from an MCP client.
    BAD_UUID = "4c4e61e7-192b-44cd-a0bf-c9ee996998625"
    RUN_ID = "3f1c9f0e-2b7a-4a5f-9c1d-8e6b2a4f7d31"

    @parameterized.expand(
        [
            ("run_retrieve", "get", "runs/{bad}/", status.HTTP_404_NOT_FOUND),
            ("run_snapshots", "get", "runs/{bad}/snapshots/", status.HTTP_404_NOT_FOUND),
            ("repo_retrieve", "get", "repos/{bad}/", status.HTTP_404_NOT_FOUND),
            # A second path capture, declared in path_parameters next to pk.
            ("cancel_lift", "post", "runs/{run}/quarantine_lifts/{bad}/cancel/", status.HTTP_404_NOT_FOUND),
            # A parent path segment, declared in path_parameters by its bare name.
            ("repo_nested_runs", "get", "repos/{bad}/runs/", status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_malformed_uuid_is_a_404(self, _name: str, method: str, path: str, expected_status: int) -> None:
        suffix = path.format(bad=self.BAD_UUID, run=self.RUN_ID)
        response = getattr(self.client, method)(f"/api/projects/{self.team.id}/visual_review/{suffix}")

        assert response.status_code == expected_status, response.json()


class TestSnapshotLookupRequiresIdentifier(VisualReviewTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    # The guard runs before the run lookup, so these need no seeded run.
    RUN_ID = "3f1c9f0e-2b7a-4a5f-9c1d-8e6b2a4f7d31"

    @parameterized.expand(
        [
            ("snapshot_history", "snapshot-history"),
            ("tolerated_hashes", "tolerated-hashes"),
        ]
    )
    def test_missing_identifier_returns_400(self, _name: str, action: str) -> None:
        response = self.client.get(
            f"/api/projects/{self.team.id}/visual_review/runs/{self.RUN_ID}/{action}/",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()


class TestRunFinalizePersonalAPIKeyScopes(VisualReviewTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES
    CONFIG_AUTO_LOGIN = False

    def setUp(self):
        super().setUp()
        self.vr_project = api.create_repo(team_id=self.team.id, repo_external_id=77777, repo_full_name="org/scope-test")

    def _auth(self, value: str) -> dict:
        return {"HTTP_AUTHORIZATION": f"Bearer {value}"}

    def test_finalize_allowed_with_visual_review_write_scope(self):
        key = self.create_personal_api_key_with_scopes(["visual_review:write"])
        # Target a non-existent UUID; a 404 proves the scope gate was passed.
        url = f"/api/projects/{self.team.id}/visual_review/runs/{uuid4()}/finalize/"
        response = self.client.post(url, {}, format="json", **self._auth(key))
        assert response.status_code != 403, response.json()

    @parameterized.expand(
        [
            ("read_scope_cannot_satisfy_write", ["visual_review:read"]),
            ("unrelated_scope", ["insight:read"]),
            ("no_scopes", []),
        ]
    )
    def test_finalize_rejected_without_visual_review_write_scope(self, _name: str, scopes: list[str]):
        key = self.create_personal_api_key_with_scopes(scopes)
        url = f"/api/projects/{self.team.id}/visual_review/runs/{uuid4()}/finalize/"
        response = self.client.post(url, {}, format="json", **self._auth(key))
        assert response.status_code == 403, response.json()
