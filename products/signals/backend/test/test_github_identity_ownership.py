import json
from io import BytesIO

from unittest.mock import MagicMock, patch

from requests import Response

from posthog.egress.limiter.policies import Priority
from posthog.models.integration import GitHubIntegration
from posthog.ownership.github_files import AuthenticatedRepoFiles

from products.signals.backend.github_identity.ownership import resolve_repository_ownership_evidence

_REVISION = "a" * 40
_MODULE = "products.signals.backend.github_identity.ownership"


def _commit(files: list[dict[str, str]]) -> Response:
    response = Response()
    response.status_code = 200
    response.raw = BytesIO(json.dumps({"files": files}).encode())
    return response


def _ownership_source(manifests: dict[str, str]) -> MagicMock:
    files = MagicMock(spec=AuthenticatedRepoFiles)
    files.head_sha = _REVISION
    files.read.side_effect = manifests.get
    return files


def test_pinned_paths_resolve_both_ownership_formats_without_transmitting_file_contents():
    github = MagicMock(spec=GitHubIntegration)
    github.api_request.return_value = _commit(
        [
            {"status": "modified", "filename": "README.md"},
            {"status": "renamed", "filename": "ui/screens/my view.py", "previous_filename": "old.py"},
            {"status": "added", "filename": "ui/private/hidden.py"},
            {"status": "removed", "filename": "removed.py"},
        ]
    )
    github.get_file_contents.return_value = {
        "content": "* @shared @example/general\n/ui/ @example/ui\nmy\\ view.py @designer # @bystander\n/ui/private/\n"
    }
    source = _ownership_source(
        {
            "owners.yaml": "version: 1\ngithub_org: shared-org\nowners: core\nalias_files: [area.yaml]\n",
            "ui/area.yaml": "owners: [ui, '@maintainer']\n",
            "ui/screens/owners.yaml": "version: 1\nowners: []\nstatus: deprecated\n",
            "ui/private/owners.yaml": "version: 1\nowners: []\ninherit: false\n",
        }
    )
    with patch(f"{_MODULE}.AuthenticatedRepoFiles", return_value=source):
        rows = resolve_repository_ownership_evidence(github, ["example/app"])

    assert {(row["source"], row["path"]): row["owners"] for row in rows} == {
        ("CODEOWNERS", "README.md"): ["@shared", "@example/general"],
        ("owners.yaml", "README.md"): ["@shared-org/core"],
        ("CODEOWNERS", "ui/screens/my view.py"): ["@designer"],
        ("owners.yaml", "ui/screens/my view.py"): ["@shared-org/ui", "@maintainer"],
    }
    assert all(row["repository"] == "example/app" and row["revision"] == _REVISION for row in rows)
    github.get_file_contents.assert_called_once_with("example/app", ".github/CODEOWNERS", ref=_REVISION)
    github.api_request.assert_called_once_with(
        "GET",
        f"/repos/example/app/commits/{_REVISION}",
        endpoint="/repos/{owner}/{repo}/commits/{sha}",
        params={"per_page": 12},
        priority=Priority.BATCH,
        stream=True,
    )


def test_no_ownership_files_and_empty_priority_file_do_not_invent_an_owner():
    github = MagicMock(spec=GitHubIntegration)
    github.api_request.side_effect = [_commit([{"status": "added", "filename": "app.py"}]) for _ in range(2)]
    manifests = {("example/empty", ".github/CODEOWNERS"): "", ("example/empty", "CODEOWNERS"): "* @ignored"}

    def codeowners(repository: str, location: str, ref: str) -> dict[str, str] | None:
        content = manifests.get((repository, location))
        return {"content": content} if content is not None else None

    github.get_file_contents.side_effect = codeowners
    with patch(f"{_MODULE}.AuthenticatedRepoFiles", return_value=_ownership_source({})):
        assert resolve_repository_ownership_evidence(github, ["example/missing", "example/empty"]) == []


def test_bounds_repositories_paths_and_owners_and_keeps_other_repositories_on_failure():
    github = MagicMock(spec=GitHubIntegration)
    github.api_request.side_effect = [
        OSError("temporarily unavailable"),
        _commit([]),
        _commit([{"filename": f"src/file-{i}.py", "status": "added"} for i in range(20)]),
    ]
    github.get_file_contents.return_value = {"content": "* " + " ".join(f"@developer-{i}" for i in range(10))}
    repositories = ["unsafe/../repo", "example/offline", "example/empty", "example/app", "example/skipped"]
    with patch(f"{_MODULE}.AuthenticatedRepoFiles", return_value=_ownership_source({})):
        rows = resolve_repository_ownership_evidence(github, repositories)

    assert len({row["path"] for row in rows}) == 12
    assert {row["repository"] for row in rows} == {"example/app"}
    assert all(row["owners"] == [f"@developer-{i}" for i in range(8)] for row in rows)
    assert github.api_request.call_count == 3
