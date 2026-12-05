import io
import tarfile
from types import SimpleNamespace

from posthog.test.base import BaseTest
from unittest.mock import patch

import requests_mock
from owners_yaml import TeamTestCensus

from posthog.models.team import Team

from products.engineering_analytics.backend.logic.census import CENSUS_EVENT, collect_repo_census, emit_census_events
from products.engineering_analytics.backend.tasks.tasks import emit_team_test_census, emit_test_ownership_census
from products.engineering_analytics.backend.tests._github_fixtures import create_github_source, enroll_team


def _tarball(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


_CONSUME = "posthog.egress.github.transport.consume_github_installation_sync"


def test_collect_repo_census_strips_the_tarball_prefix_and_ignores_traversal_members() -> None:
    body = _tarball(
        {
            "PostHog-posthog-abc123/owners.yaml": b"version: 1\nowners: []\n",
            "PostHog-posthog-abc123/products/a/owners.yaml": b"version: 1\nowners: [team-a]\n",
            "PostHog-posthog-abc123/products/a/test_api.py": b"",
            "PostHog-posthog-abc123/products/a/thing.test.tsx": b"",
            "PostHog-posthog-abc123/posthog/test_uncovered.py": b"",
            "PostHog-posthog-abc123/../escape/test_evil.py": b"",
        }
    )
    with requests_mock.Mocker() as http, patch(_CONSUME, return_value=True) as consume:
        http.get("https://api.github.com/repos/PostHog/posthog/tarball", content=body)
        rows = collect_repo_census("PostHog/posthog", "token", installation_id="12345")

    assert [(r.owner_team, r.pytest_file_count, r.jest_file_count) for r in rows] == [
        ("team-a", 1, 1),
        ("unowned", 1, 0),
    ]
    assert [call.args[0] for call in consume.call_args_list] == ["12345"]


def test_emit_census_events_captures_the_contract_layer_4_reads() -> None:
    team = SimpleNamespace(api_token="phc_test")
    rows = [TeamTestCensus(owner_team="team-a", pytest_file_count=1, jest_file_count=0)]

    with patch("products.engineering_analytics.backend.logic.census.capture_batch_internal") as capture:
        emit_census_events(team, "PostHog/posthog", rows)  # type: ignore[arg-type]

    kwargs = capture.call_args.kwargs
    assert kwargs["token"] == "phc_test"
    assert kwargs["events"] == [
        {
            "event": CENSUS_EVENT,
            "distinct_id": "eng_analytics_census:PostHog/posthog",
            "properties": {
                "repository": "PostHog/posthog",
                "owner_team": "team-a",
                "pytest_file_count": 1,
                "jest_file_count": 0,
                "test_file_count": 1,
            },
        }
    ]


class TestCensusFanOut(BaseTest):
    @patch("products.engineering_analytics.backend.tasks.tasks.emit_team_test_census.delay")
    def test_fans_out_only_to_enrolled_teams(self, mock_delay) -> None:
        unenrolled = Team.objects.create(organization=self.organization, name="unenrolled")
        create_github_source(self.team)
        create_github_source(unenrolled)
        enroll_team(self.team)

        emit_test_ownership_census()

        assert [call.kwargs["team_id"] for call in mock_delay.call_args_list] == [self.team.id]

    def test_a_shed_tarball_skips_that_repository_and_counts_the_others(self) -> None:
        installations = {"PostHog/shed": "111", "PostHog/granted": "222"}
        sources = [SimpleNamespace(repo=repo, synced=True) for repo in installations]
        body = _tarball({"PostHog-granted-abc123/products/a/test_api.py": b""})

        with (
            requests_mock.Mocker() as http,
            patch(_CONSUME, side_effect=lambda scope, **_: scope == "222"),
            patch("products.engineering_analytics.backend.tasks.tasks.list_github_sources", return_value=sources),
            patch(
                "products.engineering_analytics.backend.tasks.tasks.GitHubIntegration.first_for_team_repository",
                side_effect=lambda team_id, repo, **_: SimpleNamespace(
                    installation_access_token="token", github_installation_id=installations[repo]
                ),
            ),
            patch("products.engineering_analytics.backend.logic.census.capture_batch_internal") as capture,
        ):
            shed = http.get("https://api.github.com/repos/PostHog/shed/tarball", content=body)
            http.get("https://api.github.com/repos/PostHog/granted/tarball", content=body)
            emit_team_test_census(team_id=self.team.id)

        assert not shed.called
        assert [
            [event["properties"]["repository"] for event in call.kwargs["events"]] for call in capture.call_args_list
        ] == [["PostHog/granted"]]
