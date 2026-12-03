import os
import subprocess
from pathlib import Path

import pytest
from unittest.mock import Mock, patch

from posthog.models.integration import GitHubIntegration

from products.tasks.backend.facade.repo_activity import RepositoryCommitActivityError, open_repository_history
from products.tasks.backend.logic.services.repository_history import _ROOT
from products.tasks.backend.logic.services.sandbox import ExecutionResult, SandboxConfig, SandboxTemplate


class _LocalSandbox:
    def __init__(self, path: Path, config: SandboxConfig, repositories: Path) -> None:
        self.path = path
        self.config = config
        self.id = config.name
        self.destroyed = False
        path.mkdir()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(path),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
        }
        if not config.block_network:
            self.env.update(config.environment_variables or {})
            self.env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0=f"url.{repositories.as_uri()}/.insteadOf",
                GIT_CONFIG_VALUE_0="https://x-access-token:fixture-token@github.com/example/",
            )

    def execute_bounded(self, command: str, *, timeout_seconds: int, max_output_bytes: int) -> ExecutionResult:
        result = subprocess.run(
            ["bash", "-c", command.replace(_ROOT, str(self.path / "history"))],
            cwd=self.path,
            env=self.env,
            capture_output=True,
            timeout=timeout_seconds,
        )
        assert len(result.stdout) <= max_output_bytes
        return ExecutionResult(exit_code=result.returncode, stdout=result.stdout.decode(), stderr="")

    def read_file(self, path: str, *, max_bytes: int) -> bytes:
        with Path(path.replace(_ROOT, str(self.path / "history"))).open("rb") as stream:
            return stream.read(max_bytes + 1)

    def write_file(self, path: str, payload: bytes, *, timeout_seconds: int | None = None) -> ExecutionResult:
        Path(path.replace(_ROOT, str(self.path / "history"))).write_bytes(payload)
        return ExecutionResult(exit_code=0, stdout="", stderr="")

    def destroy(self) -> None:
        self.destroyed = True


@pytest.fixture
def local_git(tmp_path: Path):
    repos = tmp_path / "remotes"
    repos.mkdir()
    sandboxes: list[_LocalSandbox] = []

    def create(config: SandboxConfig) -> _LocalSandbox:
        box = _LocalSandbox(tmp_path / f"box-{len(sandboxes)}", config, repos)
        sandboxes.append(box)
        return box

    github = Mock(spec=GitHubIntegration)
    github.organization.return_value = "example"
    github.mint_scoped_installation_credential.return_value.token = "fixture-token"
    module = "products.tasks.backend.logic.services.repository_history"
    with (
        patch(f"{module}.get_sandbox_class", return_value=Mock(create=create)),
        patch(f"{module}.IntegrationManager") as manager,
        patch(f"{module}.GitHubIntegration", return_value=github),
    ):

        def lookup(team_id: int, integration_id: int) -> Mock:
            assert (team_id, integration_id) == (11, 42)
            return Mock()

        manager.github.oauth.get.side_effect = lookup
        yield github, repos, sandboxes


def _git(repo: Path, *args: str, old: bool = False, author_email: str = "ada+docs@example.com") -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Ada Example",
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": "Ada Example",
        "GIT_COMMITTER_EMAIL": "ada+docs@example.com",
    }
    if old:
        env.update(GIT_AUTHOR_DATE="2001-02-01T10:00:00Z", GIT_COMMITTER_DATE="2001-02-01T10:00:00Z")
    return subprocess.check_output(["git", "-C", str(repo), *args], env=env, text=True)


def _repo(repos: Path, name: str, *, recent: bool) -> Path:
    repo = repos / f"{name}.git"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    (repo / "old.txt").write_text("baseline")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Old release", old=True)
    if recent:
        (repo / "version.txt").write_text("1")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "Start the release")
        (repo / "docs").mkdir()
        (repo / "docs" / "notes.md").write_text("text deliberately outside the exported history")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "Document the release")
    return repo


def test_offline_history_has_real_authors_paths_and_trees_without_blobs_or_credentials(local_git, monkeypatch) -> None:
    monkeypatch.setattr("products.tasks.backend.logic.services.repository_history._CHUNK_BYTES", 64)
    github, repos, sandboxes = local_git
    _repo(repos, "project", recent=True)
    with open_repository_history(
        team_id=11, integration_id=42, repositories=["example/missing", "example/project"]
    ) as workspace:
        assert workspace.repositories == ("example/project",)
        assert "ada+docs@example.com" in workspace.shortlog("example/project", timeout_seconds=5)
        with pytest.raises(RepositoryCommitActivityError, match="deadline"):
            workspace.log("example/project", timeout_seconds=0)
        text = workspace.log("example/project", "docs/", author="ada+docs@example.com")
        assert "Document the release" in text and "docs/notes.md" in text
        assert "Old release" not in workspace.log("example/project")
        assert workspace.log("example/project", author="ada.docs@example.com") == ""
        assert workspace.log("example/project", path="docs/*.md") == ""
        with pytest.raises(ValueError):
            workspace.shortlog("example/missing")
        offline = sandboxes[0]
        assert offline.config.template == SandboxTemplate.SLIM_BASE and offline.config.block_network
        assert not offline.config.environment_variables and offline.config.snapshot_id is None
        workspace_repo = offline.path / "history" / "repo-1"
        assert set(_git(workspace_repo, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype)").split()) == {
            "commit",
            "tree",
        }
        assert not _git(workspace_repo, "remote")
        assert not (workspace_repo / "docs" / "notes.md").exists()
        assert (workspace_repo / ".git" / "shallow").is_file()
    assert all(box.destroyed for box in sandboxes)
    github.mint_scoped_installation_credential.assert_called_with(
        {"contents": "read", "metadata": "read"}, repositories=["project"]
    )


def test_changed_paths_belong_to_the_exact_commit_even_when_authors_share_a_name(local_git) -> None:
    _github, repos, _sandboxes = local_git
    repo = _repo(repos, "project", recent=True)
    boundary = _git(repo, "rev-parse", "HEAD^").strip()
    docs = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "build.sh").write_text("true")
    _git(repo, "add", "build.sh")
    _git(repo, "commit", "-qm", "Build the release", author_email="ada+build@example.com")
    build = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "commit", "--allow-empty", "-qm", "Record approval")
    empty = _git(repo, "rev-parse", "HEAD").strip()
    tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()

    with open_repository_history(team_id=11, integration_id=42, repositories=["example/project"]) as workspace:
        assert workspace.show_commit("example/project", docs) == "docs/notes.md"
        assert workspace.show_commit("example/project", build) == "build.sh"
        for unavailable in (boundary, empty, tree, "01" * 20):
            assert workspace.show_commit("example/project", unavailable) == ""
        assert workspace.log("example/project", path="old.txt") == ""
        assert "old.txt" not in workspace.log("example/project")
        for invalid in ("HEAD", docs[:8], docs + "^", docs + "\n", "z" * 40):
            with pytest.raises(ValueError):
                workspace.show_commit("example/project", invalid)


def test_initial_commit_of_complete_history_keeps_its_added_paths(local_git) -> None:
    _github, repos, _sandboxes = local_git
    repo = repos / "new.git"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    (repo / "README.md").write_text("New project")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Start project")
    root = _git(repo, "rev-parse", "HEAD").strip()
    with open_repository_history(team_id=11, integration_id=42, repositories=["example/new"]) as workspace:
        assert workspace.show_commit("example/new", root) == "README.md"
        assert "README.md" in workspace.log("example/new", path="README.md")


def test_old_history_is_available_but_unreadable_sources_fail_and_cleanup(local_git) -> None:
    github, repos, sandboxes = local_git
    _repo(repos, "archive", recent=False)
    empty = repos / "empty.git"
    empty.mkdir()
    _git(empty, "init", "-q")
    with open_repository_history(
        team_id=11, integration_id=42, repositories=["example/archive", "example/empty"]
    ) as workspace:
        assert workspace.repositories == ("example/archive", "example/empty")
        for repository in workspace.repositories:
            assert workspace.shortlog(repository) == workspace.log(repository) == ""
    with pytest.raises(RepositoryCommitActivityError):
        with open_repository_history(team_id=11, integration_id=42, repositories=["example/missing"]):
            pytest.fail("unavailable history must not be presented as an empty result")
    assert all(box.destroyed for box in sandboxes)


def test_incomplete_pack_transfer_is_discarded(local_git, monkeypatch) -> None:
    github, repos, sandboxes = local_git
    _repo(repos, "project", recent=True)
    monkeypatch.setattr(_LocalSandbox, "read_file", lambda self, path, max_bytes: b"")
    with pytest.raises(RepositoryCommitActivityError):
        with open_repository_history(team_id=11, integration_id=42, repositories=["example/project"]):
            pytest.fail("an incomplete pack must not be made available")
    assert all(box.destroyed for box in sandboxes)
    assert not (sandboxes[0].path / "history" / "repo-0").exists()


def test_opening_without_repositories_needs_no_sandbox_and_out_of_scope_names_are_rejected(local_git) -> None:
    github, _repos, sandboxes = local_git
    with open_repository_history(team_id=11, integration_id=42, repositories=[]) as workspace:
        assert workspace.repositories == ()
    with pytest.raises(ValueError):
        with open_repository_history(team_id=11, integration_id=42, repositories=["other/project"]):
            pytest.fail("a repository outside the installation must not be prepared")
    assert not sandboxes
    github.mint_scoped_installation_credential.assert_not_called()
