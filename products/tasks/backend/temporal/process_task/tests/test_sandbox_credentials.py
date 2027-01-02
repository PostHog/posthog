import os
import subprocess

import pytest
from unittest.mock import MagicMock, patch

from products.tasks.backend.logic.services.agentsh import GITHUB_ENV_FILE, OAUTH_ENV_FILE
from products.tasks.backend.logic.services.sandbox import ExecutionResult
from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import TaskProcessingContext
from products.tasks.backend.temporal.process_task.sandbox_credentials import (
    DEFAULT_REFRESH_INTERVAL_SECONDS,
    GitHubSandboxCredential,
    build_sandbox_credentials,
    clear_github_env_from_gitlab_sandbox,
    github_refresh_interval_seconds,
    replace_sandbox_credentials,
    set_git_remote_token,
)


def _ok(stdout: str = "") -> ExecutionResult:
    return ExecutionResult(stdout=stdout, stderr="", exit_code=0)


def _context(**overrides) -> TaskProcessingContext:
    defaults: dict = {
        "task_id": "task-id",
        "run_id": "run-id",
        "team_id": 1,
        "team_uuid": "team-uuid",
        "organization_id": "org-id",
        "github_integration_id": 123,
        "repository": "explore-science/paper-wizard-frontend",
        "distinct_id": "distinct",
    }
    defaults.update(overrides)
    return TaskProcessingContext(**defaults)


class TestGithubRefreshInterval:
    @pytest.mark.parametrize(
        "token,expected",
        [
            ("ghs_installationtoken", 20 * 60),
            ("ghu_usertoken", 2 * 60 * 60),
            ("gho_oauthtoken", DEFAULT_REFRESH_INTERVAL_SECONDS),
            ("unknown", DEFAULT_REFRESH_INTERVAL_SECONDS),
        ],
    )
    def test_interval_is_keyed_off_token_prefix(self, token, expected):
        assert github_refresh_interval_seconds(token) == expected


class TestSetGitRemoteToken:
    def test_rewrites_remote_with_fresh_token(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok()

        assert set_git_remote_token(sandbox, "explore-science/paper-wizard-frontend", "ghs_new") is True

        command = sandbox.execute.call_args[0][0]
        assert "git remote set-url origin" in command
        assert "x-access-token:ghs_new" in command
        assert "explore-science/paper-wizard-frontend" in command

    def test_removes_stale_token_when_current_credential_is_missing(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok()

        assert set_git_remote_token(sandbox, "owner/repo", None) is True

        command = sandbox.execute.call_args[0][0]
        assert "https://github.com/owner/repo.git" in command
        assert "x-access-token" not in command

    def test_rewrites_a_nested_gitlab_remote(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok()

        assert set_git_remote_token(sandbox, "Acme/Platform/API", None, gitlab_token="glpat-new") is True

        command = sandbox.execute.call_args[0][0]
        assert "/tmp/workspace/repos/acme/platform/api" in command
        assert "https://oauth2:glpat-new@gitlab.com/acme/platform/api.git" in command
        assert "github.com" not in command

    def test_returns_false_on_failure(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = ExecutionResult(stdout="", stderr="not a git repo", exit_code=128)

        assert set_git_remote_token(sandbox, "owner/repo", "ghs_new") is False


class TestClearGithubEnvFromGitlabSandbox:
    @pytest.fixture(autouse=True)
    def isolate_host_credentials(self, tmp_path, monkeypatch):
        # The scrub script finds credentials through these variables, and the tests run it on the host, so without this it deletes the developer's own `gh` login and rewrites their git config.
        monkeypatch.setenv("HOME", str(tmp_path / "isolated-home"))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        for name in ("XDG_CONFIG_HOME", "GH_CONFIG_DIR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            monkeypatch.delenv(name, raising=False)

    @pytest.mark.parametrize("preserve_egress_routes", [False, True])
    def test_clears_github_remotes_and_preserves_gitlab(self, tmp_path, monkeypatch, preserve_egress_routes):
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global.gitconfig"))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        github = tmp_path / "old" / "repo"
        gitlab = tmp_path / "new" / "repo"
        for repo in (github, gitlab):
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(github),
                "remote",
                "add",
                "origin",
                "https://x-access-token:fake@github.com/old/repo.git",
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(github),
                "config",
                "remote.origin.pushurl",
                "https://x-access-token:push@api.github.com/old/repo.git",
            ],
            check=True,
        )
        (github / ".git" / "shared.gitconfig").write_text(
            '[url "https://x-access-token:included@github.com/"]\n    insteadOf = gh:\n'
        )
        subprocess.run(
            ["git", "-C", str(github), "config", "include.path", "shared.gitconfig"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(gitlab), "remote", "add", "origin", "https://oauth2:fake@gitlab.com/new/repo.git"],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(github),
                "config",
                "http.https://gitlab.com/.extraheader",
                "Authorization: Basic gitlab",
            ],
            check=True,
        )
        nested = github / "node_modules" / "dep"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        subprocess.run(
            ["git", "-C", str(nested), "remote", "add", "origin", "https://x-access-token:nested@github.com/dep.git"],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(github),
                "config",
                "url.https://x-access-token:rewrite@github.com/.insteadOf",
                "https://github.com/",
            ],
            check=True,
        )
        relay_endpoint = "http://egress-relay-" + "1" * 32 + ":8080/v1/git/old/repo.git"
        subprocess.run(
            ["git", "-C", str(github), "config", f"url.{relay_endpoint}.insteadOf", "https://github.com/old/repo.git"],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(github),
                "config",
                "http.https://github.com/.extraheader",
                "Authorization: Basic stale",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(github), "config", "credential.https://github.com.helper", "!echo stale"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(github), "config", "credential.https://gitlab.com.helper", "!echo gitlab"],
            check=True,
        )
        submodule_config = github / ".git" / "modules" / "dep" / "config"
        submodule_config.parent.mkdir(parents=True)
        submodule_config.write_text(
            '[remote "origin"]\n    url = https://x-access-token:submodule@www.github.com./old/dep.git\n'
        )
        credentials = tmp_path / "credentials"
        credentials.write_text(
            "https://x-access-token:stored@github.com/old/repo.git\nhttps://oauth2:gitlab@gitlab.com/new/repo.git\n"
        )
        subprocess.run(
            ["git", "-C", str(github), "config", "credential.helper", f"store --file={credentials}"],
            check=True,
        )
        env_file = tmp_path / "agent-github-env"
        env_file.write_bytes(b"GITHUB_TOKEN=old\x00GH_TOKEN=old\x00KEEP=value\x00")
        scoped_credentials_file = tmp_path / "managed-github-env"
        scoped_credentials_file.write_bytes(b"GITHUB_TOKEN=synthetic-legacy-token\x00")
        sandbox = MagicMock()
        sandbox.write_file.return_value = _ok()

        def execute(command, *, home=None, **kwargs):
            if command.startswith("chmod "):
                return _ok()
            home = home or tmp_path / "home"
            command = command.replace(str(tmp_path / "home"), str(home))
            env = {**os.environ, "HOME": str(home)}
            result = subprocess.run(command, shell=True, capture_output=True, text=True, env=env)
            return ExecutionResult(stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode)

        sandbox.execute.side_effect = execute
        sandbox.execute_bounded.side_effect = execute
        sandbox.execute_in_task_filesystem.side_effect = lambda command, **kwargs: execute(
            command, home=tmp_path / "task-home", **kwargs
        )
        for home in (tmp_path / "home", tmp_path / "task-home"):
            (home / ".config" / "gh").mkdir(parents=True)
            (home / ".git-credentials").write_text("https://x-access-token:synthetic@github.com/old/repo.git\n")
            (home / ".config" / "gh" / "hosts.yml").write_text("github.com:\n  oauth_token: synthetic-token\n")
        with (
            patch(
                "products.tasks.backend.temporal.process_task.sandbox_credentials.DEFAULT_SANDBOX_WORKING_DIR",
                str(tmp_path),
            ),
            patch(
                "products.tasks.backend.temporal.process_task.sandbox_credentials.DEFAULT_SANDBOX_HOME",
                str(tmp_path / "home"),
            ),
            patch("products.tasks.backend.temporal.process_task.sandbox_credentials.ENV_FILE", str(env_file)),
            patch(
                "products.tasks.backend.temporal.process_task.sandbox_credentials.GITHUB_ENV_FILE",
                str(scoped_credentials_file),
            ),
        ):
            assert clear_github_env_from_gitlab_sandbox(sandbox, preserve_egress_routes=preserve_egress_routes) is True
        assert subprocess.check_output(
            ["git", "-C", str(github), "remote", "get-url", "origin"], text=True
        ).strip() == (relay_endpoint if preserve_egress_routes else "https://github.com/old/repo.git")
        assert (
            subprocess.check_output(["git", "-C", str(gitlab), "remote", "get-url", "origin"], text=True).strip()
            == "https://oauth2:fake@gitlab.com/new/repo.git"
        )
        config_result = subprocess.check_output(
            ["git", "-C", str(github), "config", "--get-regexp", "^(url|http)\\."], text=True
        ).splitlines()
        expected = ["http.https://gitlab.com/.extraheader Authorization: Basic gitlab"]
        if preserve_egress_routes:
            expected.append(f"url.{relay_endpoint}.insteadof https://github.com/old/repo.git")
        assert sorted(config_result) == sorted(expected)
        assert (
            subprocess.check_output(
                ["git", "-C", str(github), "config", "--get", "remote.origin.pushurl"], text=True
            ).strip()
            == "https://api.github.com/old/repo.git"
        )
        assert (
            subprocess.check_output(
                ["git", "config", "--file", str(submodule_config), "--get", "remote.origin.url"], text=True
            ).strip()
            == "https://www.github.com./old/dep.git"
        )
        assert (
            subprocess.check_output(
                ["git", "-C", str(github), "config", "--get", "credential.helper"], text=True
            ).strip()
            == f"store --file={credentials}"
        )
        assert (
            subprocess.run(
                ["git", "-C", str(github), "config", "--get", "credential.https://github.com.helper"],
                capture_output=True,
            ).returncode
            == 1
        )
        assert (
            subprocess.check_output(
                ["git", "-C", str(github), "config", "--get", "credential.https://gitlab.com.helper"], text=True
            ).strip()
            == "!echo gitlab"
        )
        assert credentials.read_text() == "https://oauth2:gitlab@gitlab.com/new/repo.git\n"
        assert env_file.read_bytes() == b"KEEP=value\x00"
        if preserve_egress_routes:
            assert scoped_credentials_file.read_bytes() == b""
            for home in (tmp_path / "home", tmp_path / "task-home"):
                assert (home / ".git-credentials").read_text() == ""
                assert not (home / ".config" / "gh" / "hosts.yml").exists()
            sandbox.execute.assert_not_called()
            sandbox.write_file.assert_not_called()
        else:
            assert sandbox.write_file.call_args.args[1] == b""
        assert (
            subprocess.check_output(["git", "-C", str(nested), "remote", "get-url", "origin"], text=True).strip()
            == "https://github.com/dep.git"
        )

    def test_missing_workspace_is_nothing_to_scrub(self, tmp_path):
        sandbox = MagicMock()
        sandbox.write_file.return_value = _ok()

        def execute(command, **kwargs):
            if command.startswith("chmod "):
                return _ok()
            result = subprocess.run(command, shell=True, capture_output=True, text=True)
            return ExecutionResult(stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode)

        sandbox.execute.side_effect = execute
        with (
            patch(
                "products.tasks.backend.temporal.process_task.sandbox_credentials.DEFAULT_SANDBOX_WORKING_DIR",
                str(tmp_path / "missing"),
            ),
            patch(
                "products.tasks.backend.temporal.process_task.sandbox_credentials.ENV_FILE",
                str(tmp_path / "missing-env"),
            ),
            patch(
                "products.tasks.backend.temporal.process_task.sandbox_credentials.DEFAULT_SANDBOX_HOME",
                str(tmp_path / "missing-home"),
            ),
        ):
            assert clear_github_env_from_gitlab_sandbox(sandbox) is True

    def test_failed_remote_cleanup_fails_closed(self):
        sandbox = MagicMock()
        sandbox.write_file.return_value = _ok()
        sandbox.execute.side_effect = [ExecutionResult(stdout="", stderr="failed", exit_code=1), _ok()]
        assert clear_github_env_from_gitlab_sandbox(sandbox) is False
        assert sandbox.write_file.call_args.args[1] == b""

    @pytest.mark.parametrize("failed_namespace", ["task", "control"])
    def test_scoped_cleanup_failure_blocks_followup(self, failed_namespace):
        sandbox = MagicMock()
        failed = ExecutionResult(stdout="", stderr="failed", exit_code=1)
        sandbox.execute_in_task_filesystem.return_value = failed if failed_namespace == "task" else _ok()
        sandbox.execute_bounded.return_value = failed if failed_namespace == "control" else _ok()

        assert clear_github_env_from_gitlab_sandbox(sandbox, preserve_egress_routes=True) is False


class TestReplaceSandboxCredentials:
    def test_replaces_each_credential_domain_without_reading_existing_state(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok()
        sandbox.write_file.return_value = _ok()

        assert replace_sandbox_credentials(sandbox, "ghs_new", "oauth_new") is True

        assert sandbox.write_file.call_args_list[0].args == (
            GITHUB_ENV_FILE,
            b"GITHUB_TOKEN=ghs_new\x00GH_TOKEN=ghs_new\x00",
        )
        assert sandbox.write_file.call_args_list[1].args == (
            OAUTH_ENV_FILE,
            b"POSTHOG_PERSONAL_API_KEY=oauth_new\x00",
        )
        assert [call.args[0] for call in sandbox.execute.call_args_list] == [
            f"chmod 600 {GITHUB_ENV_FILE}",
            f"chmod 600 {OAUTH_ENV_FILE}",
        ]

    def test_empty_current_credentials_clear_both_files(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok()
        sandbox.write_file.return_value = _ok()

        assert replace_sandbox_credentials(sandbox, None, None) is True

        assert [call.args for call in sandbox.write_file.call_args_list] == [
            (GITHUB_ENV_FILE, b""),
            (OAUTH_ENV_FILE, b""),
        ]


class TestGitHubSandboxCredential:
    @pytest.fixture(autouse=True)
    def _github_task(self):
        with (
            patch(f"{MODULE}._is_gitlab_task", return_value=False),
            patch(f"{MODULE}._run_requires_scoped_git", return_value=False),
        ):
            yield

    def test_resolves_and_applies_token_and_reports_interval(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok("")
        sandbox.write_file.return_value = _ok()
        ctx = _context()

        with patch(
            "products.tasks.backend.temporal.process_task.sandbox_credentials.get_sandbox_github_token",
            return_value="ghs_resolved",
        ) as resolve:
            outcome = GitHubSandboxCredential().refresh(
                sandbox, ctx, MagicMock(stored_profile=None, repository_integration_id=None)
            )

        resolve.assert_called_once()
        assert outcome.refreshed is True
        assert outcome.kind == "github"
        assert outcome.next_refresh_seconds == 20 * 60
        # git remote rewrite ran with the fresh token.
        assert any("x-access-token:ghs_resolved" in str(c.args[0]) for c in sandbox.execute.call_args_list)
        sandbox.write_file.assert_called_once()

    def test_user_token_reports_longer_interval(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok("")
        sandbox.write_file.return_value = _ok()

        with patch(
            "products.tasks.backend.temporal.process_task.sandbox_credentials.get_sandbox_github_token",
            return_value="ghu_resolved",
        ):
            outcome = GitHubSandboxCredential().refresh(
                sandbox, _context(), MagicMock(stored_profile=None, repository_integration_id=None)
            )

        assert outcome.next_refresh_seconds == 2 * 60 * 60

    @pytest.mark.parametrize(
        "repository,discovery_scope",
        [
            (None, []),
            (None, ["acme/allowed"]),
            ("explore-science/paper-wizard-frontend", []),
            ("acme/first", ["acme/first", "acme/alternative"]),
        ],
    )
    def test_read_only_run_re_mints_read_only_token(self, repository, discovery_scope):
        # The team integration is attached to every task, so this periodic refresh would otherwise
        # resolve the full credential path and swap a downscoped token for the write-capable one
        # partway through the run. It must hold whether or not the run cloned a repository,
        # because a Signals scout with repositories pinned to it is read-only for its whole life.
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok("")
        sandbox.write_file.return_value = _ok()
        repositories = [repository, "acme/second"] if repository else []
        ctx = _context(
            repository=repository,
            state={
                "github_read_access": True,
                "repositories": repositories,
                "github_access_repositories": discovery_scope,
            },
        )

        with (
            patch(
                "products.tasks.backend.temporal.process_task.sandbox_credentials.get_readonly_github_token",
                return_value="ghs_readonly",
            ) as resolve_readonly,
            patch(
                "products.tasks.backend.temporal.process_task.sandbox_credentials.get_sandbox_github_token"
            ) as resolve_full,
        ):
            outcome = GitHubSandboxCredential().refresh(sandbox, ctx, MagicMock(repository_integration_id=None))

        resolve_readonly.assert_called_once_with(ctx.team_id, repositories=discovery_scope or ctx.repositories)
        resolve_full.assert_not_called()
        assert outcome.refreshed is True
        assert b"ghs_readonly" in sandbox.write_file.call_args.args[1]
        # Every cloned checkout embeds the token in its own `origin` URL, so a repo-backed refresh
        # has to rewrite each remote or the expired token stays in the secondary checkouts and
        # every later `git fetch` there fails.
        rewritten = [
            str(c.args[0]) for c in sandbox.execute.call_args_list if "x-access-token:ghs_readonly" in str(c.args[0])
        ]
        assert len(rewritten) == len(repositories)
        assert all(any(repository in command for command in rewritten) for repository in repositories)

    def test_no_op_without_github_credentials(self):
        sandbox = MagicMock()
        ctx = _context(github_integration_id=None, github_user_integration_id=None)

        outcome = GitHubSandboxCredential().refresh(sandbox, ctx, MagicMock(repository_integration_id=None))

        assert outcome.refreshed is False
        sandbox.execute.assert_not_called()
        sandbox.write_file.assert_not_called()

    def test_deleted_integration_raises_credential_unavailable(self):
        from products.tasks.backend.exceptions import CredentialUnavailableError

        task = MagicMock(stored_profile=None, repository_integration_id=None)
        task.github_integration_id = None
        task.github_user_integration_id = None

        with (
            patch(f"{MODULE}.is_caller_token_run", return_value=False),
            patch(f"{MODULE}.get_sandbox_github_token") as resolve,
        ):
            with pytest.raises(CredentialUnavailableError):
                GitHubSandboxCredential().refresh(MagicMock(), _context(), task)

        resolve.assert_not_called()

    def test_fresh_task_ids_take_precedence_over_ctx_snapshot(self):
        sandbox = MagicMock()
        sandbox.execute.return_value = _ok("")
        sandbox.write_file.return_value = _ok()
        task = MagicMock(stored_profile=None, repository_integration_id=None)
        task.github_integration_id = 456
        task.github_user_integration_id = None

        with patch(f"{MODULE}.get_sandbox_github_token", return_value="ghs_fresh") as resolve:
            outcome = GitHubSandboxCredential().refresh(sandbox, _context(), task)

        assert outcome.refreshed is True
        assert resolve.call_args.args[0] == 456
        assert resolve.call_args.kwargs["github_user_integration_id"] is None

    def test_caller_token_run_with_deleted_integration_is_not_orphaned(self):
        from products.tasks.backend.temporal.process_task.utils import PrAuthorshipMode

        sandbox = MagicMock()
        sandbox.execute.return_value = _ok("")
        sandbox.write_file.return_value = _ok()
        task = MagicMock(repository_integration_id=None)
        task.github_integration_id = None
        task.github_user_integration_id = None

        with (
            patch(f"{MODULE}.get_pr_authorship_mode", return_value=PrAuthorshipMode.USER),
            patch(f"{MODULE}.is_caller_token_run", return_value=True),
            patch(f"{MODULE}.get_sandbox_github_token", return_value="ghu_caller"),
        ):
            outcome = GitHubSandboxCredential().refresh(sandbox, _context(), task)

        assert outcome.refreshed is True

    def test_scheduled_refresh_skips_when_sandbox_bound_to_different_actor(self):
        # Applying the token this refresh resolved would resurrect the owner's identity over the
        # current actor's session, so it must stop before resolving one at all.
        from products.tasks.backend.temporal.process_task.utils import mark_sandbox_github_identity

        sandbox = MagicMock()
        sandbox.id = "sb-transition"
        task = MagicMock(repository_integration_id=None)
        task.github_integration_id = 123
        task.created_by_id = 2  # run owner
        task.created_by.id = 2
        mark_sandbox_github_identity("sb-transition", 99)  # transitioned to a different actor

        with patch(f"{MODULE}.get_sandbox_github_token") as resolve:
            outcome = GitHubSandboxCredential().refresh(sandbox, _context(run_id="run-transition"), task)

        assert outcome.refreshed is False
        resolve.assert_not_called()  # never resolved or applied the owner's token
        sandbox.execute.assert_not_called()
        sandbox.write_file.assert_not_called()

    @pytest.mark.parametrize(
        "state,stays_alive",
        [
            ({"interaction_origin": "slack", "slack_actor_user_id": 2}, True),
            ({}, False),
        ],
    )
    def test_actor_without_github_access_keeps_the_loop_alive_only_on_slack(self, state, stays_alive):
        from posthog.models.user_integration import ReauthorizationRequired

        from products.tasks.backend.exceptions import CredentialUnavailableError
        from products.tasks.backend.temporal.process_task.utils import PrAuthorshipMode

        sandbox = MagicMock()
        sandbox.id = "sb-actor-without-access"
        task = MagicMock(repository_integration_id=None)
        task.github_integration_id = 123
        task.created_by_id = 2
        task.created_by.id = 2

        with (
            patch(f"{MODULE}.get_pr_authorship_mode", return_value=PrAuthorshipMode.BOT),
            patch(f"{MODULE}.is_caller_token_run", return_value=False),
            patch(f"{MODULE}.get_sandbox_github_token", side_effect=ReauthorizationRequired("no access")),
        ):
            if stays_alive:
                outcome = GitHubSandboxCredential().refresh(sandbox, _context(state=state), task)
                assert outcome.refreshed is False
                assert outcome.next_refresh_seconds == DEFAULT_REFRESH_INTERVAL_SECONDS
            else:
                with pytest.raises(CredentialUnavailableError):
                    GitHubSandboxCredential().refresh(sandbox, _context(state=state), task)


class TestGitHubCredentialForGitLabTask:
    def test_refresh_skips_a_task_that_moved_to_gitlab(self):
        sandbox = MagicMock()
        ctx = _context()
        with patch(f"{MODULE}.get_sandbox_github_token") as get_token:
            outcome = GitHubSandboxCredential().refresh(sandbox, ctx, MagicMock(repository_integration_id=5))

        assert outcome.refreshed is False
        get_token.assert_not_called()
        sandbox.execute.assert_not_called()


class TestBuildSandboxCredentials:
    def test_includes_github_when_credentials_present(self):
        credentials = build_sandbox_credentials(_context())
        assert [c.kind for c in credentials] == ["github"]

    def test_checkout_free_read_access_is_refreshed(self):
        ctx = _context(
            repository=None,
            github_integration_id=None,
            github_user_integration_id=None,
            state={"github_read_access": True},
        )
        assert [credential.kind for credential in build_sandbox_credentials(ctx)] == ["github"]

    def test_empty_without_github_credentials(self):
        ctx = _context(github_integration_id=None, github_user_integration_id=None)
        assert build_sandbox_credentials(ctx) == []


MODULE = "products.tasks.backend.temporal.process_task.sandbox_credentials"


class TestSharedUserIntegrationRefresh:
    @pytest.fixture(autouse=True)
    def _github_task(self):
        with (
            patch(f"{MODULE}._is_gitlab_task", return_value=False),
            patch(f"{MODULE}._run_requires_scoped_git", return_value=False),
        ):
            yield

    def _as_user_integration_run(self, stack):
        from products.tasks.backend.temporal.process_task.utils import PrAuthorshipMode

        stack.enter_context(patch(f"{MODULE}.get_pr_authorship_mode", return_value=PrAuthorshipMode.USER))
        stack.enter_context(patch(f"{MODULE}.is_caller_token_run", return_value=False))

    def test_refresh_applies_coordinated_token(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import USER_TOKEN_REFRESH_INTERVAL_SECONDS

        with contextlib.ExitStack() as stack:
            self._as_user_integration_run(stack)
            stack.enter_context(patch(f"{MODULE}.resolve_user_github_integration_for_task", return_value=MagicMock()))
            resolve = stack.enter_context(patch(f"{MODULE}.resolve_coordinated_user_token", return_value="ghu_fresh"))
            apply = stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox", return_value=True))

            sandbox = MagicMock()
            outcome = GitHubSandboxCredential().refresh(sandbox, _context(), MagicMock(repository_integration_id=None))

            assert outcome.refreshed is True
            assert outcome.next_refresh_seconds == USER_TOKEN_REFRESH_INTERVAL_SECONDS
            resolve.assert_called_once()
            apply.assert_called_once_with(sandbox, ["explore-science/paper-wizard-frontend"], "ghu_fresh")

    def test_refresh_reports_not_refreshed_when_no_token(self):
        import contextlib

        with contextlib.ExitStack() as stack:
            self._as_user_integration_run(stack)
            stack.enter_context(patch(f"{MODULE}.resolve_user_github_integration_for_task", return_value=MagicMock()))
            stack.enter_context(patch(f"{MODULE}.resolve_coordinated_user_token", return_value=None))
            apply = stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox"))

            outcome = GitHubSandboxCredential().refresh(
                MagicMock(), _context(), MagicMock(repository_integration_id=None)
            )

            assert outcome.refreshed is False
            apply.assert_not_called()

    def test_reauthorization_falls_back_to_installation_token(self):
        import contextlib

        from posthog.models.user_integration import ReauthorizationRequired

        with contextlib.ExitStack() as stack:
            self._as_user_integration_run(stack)
            stack.enter_context(patch(f"{MODULE}.resolve_user_github_integration_for_task", return_value=MagicMock()))
            stack.enter_context(
                patch(f"{MODULE}.resolve_coordinated_user_token", side_effect=ReauthorizationRequired("expired"))
            )
            installation_token = stack.enter_context(patch(f"{MODULE}.get_github_token", return_value="ghs_team"))
            apply = stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox", return_value=True))
            task = MagicMock(repository_integration_id=None)
            task.github_integration_id = 456
            task.team_id = 9

            sandbox = MagicMock()
            outcome = GitHubSandboxCredential().refresh(sandbox, _context(), task)

            assert outcome.refreshed is True
            assert outcome.next_refresh_seconds == 20 * 60
            installation_token.assert_called_once_with(9, 456, repositories=["explore-science/paper-wizard-frontend"])
            apply.assert_called_once_with(sandbox, ["explore-science/paper-wizard-frontend"], "ghs_team")

    def test_reauthorization_without_team_integration_raises_credential_unavailable(self):
        import contextlib

        from posthog.models.user_integration import ReauthorizationRequired

        from products.tasks.backend.exceptions import CredentialUnavailableError

        with contextlib.ExitStack() as stack:
            self._as_user_integration_run(stack)
            stack.enter_context(patch(f"{MODULE}.resolve_user_github_integration_for_task", return_value=MagicMock()))
            stack.enter_context(
                patch(f"{MODULE}.resolve_coordinated_user_token", side_effect=ReauthorizationRequired("expired"))
            )
            task = MagicMock(repository_integration_id=None)
            task.github_integration_id = None

            with pytest.raises(CredentialUnavailableError):
                GitHubSandboxCredential().refresh(MagicMock(), _context(), task)

    @pytest.mark.parametrize(
        "caller_token,state,token",
        [
            (True, {}, "ghu_caller"),
            (False, {"github_token_scope": "push"}, "ghs_scoped_push"),
            (False, {"github_token_scope": "read"}, "ghs_scoped_read"),
        ],
    )
    def test_pinned_credential_run_skips_coordinated_path(self, caller_token, state, token):
        import contextlib

        from products.tasks.backend.temporal.process_task.utils import PrAuthorshipMode

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch(f"{MODULE}.get_pr_authorship_mode", return_value=PrAuthorshipMode.USER))
            stack.enter_context(patch(f"{MODULE}.is_caller_token_run", return_value=caller_token))
            resolve = stack.enter_context(patch(f"{MODULE}.resolve_user_github_integration_for_task"))
            stack.enter_context(patch(f"{MODULE}.get_sandbox_github_token", return_value=token))
            apply = stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox", return_value=True))

            sandbox = MagicMock()
            sandbox.id = "sb-own"
            outcome = GitHubSandboxCredential().refresh(
                sandbox, _context(state=state), MagicMock(repository_integration_id=None)
            )

            assert outcome.refreshed is True
            resolve.assert_not_called()
            apply.assert_called_once_with(sandbox, ["explore-science/paper-wizard-frontend"], token)


class TestApplyTokenLocked:
    @pytest.fixture(autouse=True)
    def unrestricted_run(self):
        with patch(f"{MODULE}._run_requires_scoped_git", return_value=False):
            yield

    def _lock(self, stack, *, acquired, gitlab_task=False):
        lock = MagicMock()
        lock.acquire.return_value = acquired
        get_client = stack.enter_context(patch(f"{MODULE}.get_client"))
        get_client.return_value.lock.return_value = lock
        stack.enter_context(patch(f"{MODULE}._is_gitlab_task", return_value=gitlab_task))
        return lock

    def test_skips_a_task_that_moved_to_gitlab(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import _apply_token_locked

        with contextlib.ExitStack() as stack:
            self._lock(stack, acquired=True, gitlab_task=True)
            stack.enter_context(patch(f"{MODULE}.get_sandbox_github_identity_user", return_value=None))
            apply = stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox"))
            sandbox = MagicMock()
            sandbox.id = "sb-1"

            assert _apply_token_locked(sandbox, ["org/repo"], "ghu_x", "run-1", 7, task_id="task-1") is False
            apply.assert_not_called()

    def test_applies_while_sandbox_still_bound_to_the_token_owner(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import _apply_token_locked

        with contextlib.ExitStack() as stack:
            self._lock(stack, acquired=True)
            stack.enter_context(patch(f"{MODULE}.get_sandbox_github_identity_user", return_value=None))
            apply = stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox", return_value=True))
            sandbox = MagicMock()
            sandbox.id = "sb-1"

            assert _apply_token_locked(sandbox, ["org/repo"], "ghu_x", "run-1", 7, task_id="task-1") is True
            apply.assert_called_once_with(sandbox, ["org/repo"], "ghu_x")

    def test_skips_when_a_transition_rebound_the_sandbox_to_another_actor(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import _apply_token_locked

        with contextlib.ExitStack() as stack:
            self._lock(stack, acquired=True)
            # Marker moved to actor 99 under the lock — the owner (7) token must not overwrite it.
            stack.enter_context(patch(f"{MODULE}.get_sandbox_github_identity_user", return_value=99))
            apply = stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox"))
            sandbox = MagicMock()
            sandbox.id = "sb-1"

            assert _apply_token_locked(sandbox, ["org/repo"], "ghu_x", "run-1", 7, task_id="task-1") is False
            apply.assert_not_called()

    def test_fails_closed_without_applying_when_the_lock_is_contended(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import _apply_token_locked

        with contextlib.ExitStack() as stack:
            lock = self._lock(stack, acquired=False)
            apply = stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox"))
            sandbox = MagicMock()
            sandbox.id = "sb-1"

            assert _apply_token_locked(sandbox, ["org/repo"], "ghu_x", "run-1", 7, task_id="task-1") is False
            apply.assert_not_called()
            lock.release.assert_not_called()

    def test_lock_is_leased_long_enough_to_outlive_a_writer_past_the_old_30s_lease(self):
        # A credential write does a git-remote rewrite + env-file write + chmod, each an in-sandbox
        # exec bounded by a 30s timeout, so it can run well past the old 30s lease. The redis lock
        # must be leased for that whole worst case, or the lease expires mid-write and a concurrent
        # refresh could acquire and interleave.
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import (
            _CREDENTIAL_LOCK_TTL_SECONDS,
            _apply_token_locked,
        )

        assert _CREDENTIAL_LOCK_TTL_SECONDS == 5 * 60
        assert _CREDENTIAL_LOCK_TTL_SECONDS > 2 * 30  # clears a 30s git-remote + 30s chmod worst case

        with contextlib.ExitStack() as stack:
            get_client = stack.enter_context(patch(f"{MODULE}.get_client"))
            lock = MagicMock()
            lock.acquire.return_value = True
            get_client.return_value.lock.return_value = lock
            stack.enter_context(patch(f"{MODULE}._is_gitlab_task", return_value=False))
            stack.enter_context(patch(f"{MODULE}.get_sandbox_github_identity_user", return_value=None))
            stack.enter_context(patch(f"{MODULE}.apply_github_credentials_to_sandbox", return_value=True))
            sandbox = MagicMock()
            sandbox.id = "sb-1"

            _apply_token_locked(sandbox, ["org/repo"], "ghu_x", "run-1", 7, task_id="task-1")

            # The lock is leased for the full worst-case write, not the old 30s.
            get_client.return_value.lock.assert_called_once()
            assert get_client.return_value.lock.call_args.kwargs["timeout"] == _CREDENTIAL_LOCK_TTL_SECONDS


class TestResolveCoordinatedUserToken:
    def _patch_lock(self, stack, *, acquired: bool):
        lock = MagicMock()
        lock.acquire.return_value = acquired
        get_client = stack.enter_context(patch(f"{MODULE}.get_client"))
        get_client.return_value.lock.return_value = lock
        return lock

    def test_valid_token_returned_without_locking(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import resolve_coordinated_user_token

        with contextlib.ExitStack() as stack:
            get_client = stack.enter_context(patch(f"{MODULE}.get_client"))
            propagate = stack.enter_context(patch(f"{MODULE}._propagate_user_token"))
            integration = MagicMock()
            integration.user_access_token_expired.return_value = False
            integration.get_usable_user_access_token.return_value = "ghu_current"

            assert resolve_coordinated_user_token(integration) == "ghu_current"
            get_client.return_value.lock.assert_not_called()
            propagate.assert_not_called()

    def test_expired_token_minted_and_propagated_under_lock(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import resolve_coordinated_user_token

        with contextlib.ExitStack() as stack:
            lock = self._patch_lock(stack, acquired=True)
            integration = MagicMock()
            integration.integration.id = 7
            integration.user_access_token_expired.return_value = True
            current = MagicMock()
            current.user_access_token_expired.return_value = True
            current.get_usable_user_access_token.return_value = "ghu_fresh"
            stack.enter_context(patch(f"{MODULE}.UserGitHubIntegration", return_value=current))
            propagate = stack.enter_context(patch(f"{MODULE}._propagate_user_token", return_value=2))

            assert resolve_coordinated_user_token(integration) == "ghu_fresh"
            current.get_usable_user_access_token.assert_called_once()
            propagate.assert_called_once_with(7, "ghu_fresh")
            lock.release.assert_called_once()

    def test_acquired_but_already_fresh_does_not_propagate(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import resolve_coordinated_user_token

        with contextlib.ExitStack() as stack:
            lock = self._patch_lock(stack, acquired=True)
            integration = MagicMock()
            integration.integration.id = 7
            integration.user_access_token_expired.return_value = True
            current = MagicMock()
            current.user_access_token_expired.return_value = False  # a prior holder already minted
            current.get_usable_user_access_token.return_value = "ghu_already_fresh"
            stack.enter_context(patch(f"{MODULE}.UserGitHubIntegration", return_value=current))
            propagate = stack.enter_context(patch(f"{MODULE}._propagate_user_token"))

            assert resolve_coordinated_user_token(integration) == "ghu_already_fresh"
            propagate.assert_not_called()
            lock.release.assert_called_once()

    def test_contended_lock_returns_current_without_minting(self):
        import contextlib

        from products.tasks.backend.temporal.process_task.sandbox_credentials import resolve_coordinated_user_token

        with contextlib.ExitStack() as stack:
            lock = self._patch_lock(stack, acquired=False)
            integration = MagicMock()
            integration.integration.id = 7
            integration.user_access_token_expired.return_value = True
            sibling = MagicMock()
            sibling.user_access_token = "ghu_sibling_fresh"
            stack.enter_context(patch(f"{MODULE}.UserGitHubIntegration", return_value=sibling))
            propagate = stack.enter_context(patch(f"{MODULE}._propagate_user_token"))

            assert resolve_coordinated_user_token(integration) == "ghu_sibling_fresh"
            sibling.get_usable_user_access_token.assert_not_called()
            propagate.assert_not_called()
            lock.release.assert_not_called()


@pytest.mark.django_db
class TestLiveSandboxRegistry:
    def test_scopes_to_in_progress_runs_with_a_sandbox_for_the_integration(self):
        from posthog.models import Organization, Team
        from posthog.models.user import User
        from posthog.models.user_integration import UserIntegration

        from products.tasks.backend.models import Task, TaskRun
        from products.tasks.backend.temporal.process_task.sandbox_credentials import (
            _live_sandboxes_for_user_integration,
        )

        org = Organization.objects.create(name="o")
        team = Team.objects.create(organization=org, name="t")
        user = User.objects.create(email="reg@test.com")
        integration = UserIntegration.objects.create(
            user=user, kind=UserIntegration.IntegrationKind.GITHUB, integration_id="i1", config={}, sensitive_config={}
        )
        other = UserIntegration.objects.create(
            user=user, kind=UserIntegration.IntegrationKind.GITHUB, integration_id="i2", config={}, sensitive_config={}
        )

        def _task(repo):
            return Task.objects.create(team=team, created_by=user, repository=repo, github_user_integration=integration)

        live = _task("org/live")
        live_run = TaskRun.objects.create(
            task=live,
            team=team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_id": "sb-live", "pr_authorship_mode": "user"},
        )
        no_sandbox = _task("org/nosandbox")
        TaskRun.objects.create(task=no_sandbox, team=team, status=TaskRun.Status.IN_PROGRESS, state={})
        done = _task("org/done")
        TaskRun.objects.create(task=done, team=team, status=TaskRun.Status.COMPLETED, state={"sandbox_id": "sb-done"})
        other_task = Task.objects.create(
            team=team, created_by=user, repository="org/other", github_user_integration=other
        )
        TaskRun.objects.create(
            task=other_task, team=team, status=TaskRun.Status.IN_PROGRESS, state={"sandbox_id": "sb-other"}
        )
        # Bot-authored — uses an installation token, never the user integration's rotating token.
        bot = _task("org/bot")
        TaskRun.objects.create(
            task=bot,
            team=team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_id": "sb-bot", "pr_authorship_mode": "bot"},
        )
        # Authorized by a caller-supplied token — excluded so we never overwrite its credential.
        caller = _task("org/caller")
        TaskRun.objects.create(
            task=caller,
            team=team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_id": "sb-caller", "pr_authorship_mode": "user", "github_credential_source": "caller_token"},
        )
        scoped = _task("org/scoped")
        TaskRun.objects.create(
            task=scoped,
            team=team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_id": "sb-scoped", "pr_authorship_mode": "user", "github_token_scope": "push"},
        )

        gitlab = _task("group/project")
        gitlab.repository_integration_id = 123
        gitlab.save()
        TaskRun.objects.create(
            task=gitlab,
            team=team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_id": "sb-gitlab", "pr_authorship_mode": "user"},
        )
        result = _live_sandboxes_for_user_integration(integration.id)

        assert {(r.run_id, r.sandbox_id, r.repository) for r in result} == {
            (str(live_run.id), "sb-live", "org/live"),
        }

    def test_owner_token_propagation_requires_a_persisted_slack_actor(self):
        from posthog.models import Organization, Team
        from posthog.models.user import User
        from posthog.models.user_integration import UserIntegration

        from products.tasks.backend.models import Task, TaskRun
        from products.tasks.backend.temporal.process_task.sandbox_credentials import (
            _live_sandboxes_for_user_integration,
        )

        organization = Organization.objects.create(name="slack propagation org")
        team = Team.objects.create(organization=organization, name="slack propagation team")
        owner = User.objects.create(email="slack-owner@example.com")
        other_actor = User.objects.create(email="slack-actor@example.com")
        integration = UserIntegration.objects.create(
            user=owner, kind=UserIntegration.IntegrationKind.GITHUB, integration_id="i", config={}, sensitive_config={}
        )

        def create_slack_run(name: str, actor_user_id: int | None) -> TaskRun:
            task = Task.objects.create(
                team=team, created_by=owner, repository=f"org/{name}", github_user_integration=integration
            )
            state: dict[str, str | int] = {
                "sandbox_id": name,
                "pr_authorship_mode": "user",
                "interaction_origin": "slack",
            }
            if actor_user_id is not None:
                state["slack_actor_user_id"] = actor_user_id
            return TaskRun.objects.create(task=task, team=team, status=TaskRun.Status.IN_PROGRESS, state=state)

        unstamped_run = create_slack_run("sb-unstamped", None)
        owner_run = create_slack_run("sb-owner", owner.id)
        create_slack_run("sb-other", other_actor.id)

        result = _live_sandboxes_for_user_integration(integration.id)

        assert [(run.run_id, run.sandbox_id) for run in result] == [(str(owner_run.id), "sb-owner")]
        assert all(run.run_id != str(unstamped_run.id) for run in result)

    def test_propagation_rechecks_provider_after_selection(self):
        from posthog.models import Organization, Team
        from posthog.models.user import User
        from posthog.models.user_integration import UserIntegration

        from products.tasks.backend.models import Task, TaskRun
        from products.tasks.backend.temporal.process_task.sandbox_credentials import (
            _live_sandboxes_for_user_integration,
            _propagate_user_token,
        )

        org = Organization.objects.create(name="o")
        team = Team.objects.create(organization=org, name="t")
        owner = User.objects.create(email="transition@example.com")
        integration = UserIntegration.objects.create(
            user=owner, kind=UserIntegration.IntegrationKind.GITHUB, integration_id="i", config={}, sensitive_config={}
        )
        task = Task.objects.create(
            team=team, created_by=owner, repository="org/repo", github_user_integration=integration
        )
        TaskRun.objects.create(
            task=task,
            team=team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_id": "sb-transition", "pr_authorship_mode": "user"},
        )
        selected = _live_sandboxes_for_user_integration(integration.id)
        assert len(selected) == 1
        Task.objects.filter(id=task.id).update(repository_integration_id=123)
        sandbox = MagicMock()
        sandbox.is_running.return_value = True
        lock = MagicMock()
        lock.acquire.return_value = True
        with (
            patch(f"{MODULE}._live_sandboxes_for_user_integration", return_value=selected),
            patch("products.tasks.backend.logic.services.sandbox.get_sandbox_class_for_sandbox_id") as sandbox_class,
            patch(f"{MODULE}.get_client") as get_client,
            patch(f"{MODULE}.apply_github_credentials_to_sandbox") as apply,
        ):
            get_client.return_value.lock.return_value = lock
            sandbox_class.return_value.get_by_id.return_value = sandbox
            assert _propagate_user_token(integration.id, "fake-token") == 0
        apply.assert_not_called()

    @pytest.mark.parametrize("marker,included", [("none", True), ("owner", True), ("other", False)])
    def test_actor_transition_gates_owner_token_propagation(self, marker, included):
        from posthog.models import Organization, Team
        from posthog.models.user import User
        from posthog.models.user_integration import UserIntegration

        from products.tasks.backend.models import Task, TaskRun
        from products.tasks.backend.temporal.process_task.sandbox_credentials import (
            _live_sandboxes_for_user_integration,
        )
        from products.tasks.backend.temporal.process_task.utils import mark_sandbox_github_identity

        org = Organization.objects.create(name="o")
        team = Team.objects.create(organization=org, name="t")
        owner = User.objects.create(email="owner@test.com")
        other = User.objects.create(email="other@test.com")
        integration = UserIntegration.objects.create(
            user=owner, kind=UserIntegration.IntegrationKind.GITHUB, integration_id="i1", config={}, sensitive_config={}
        )
        task = Task.objects.create(
            team=team, created_by=owner, repository="org/repo", github_user_integration=integration
        )
        run = TaskRun.objects.create(
            task=task,
            team=team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_id": "sb-x", "pr_authorship_mode": "user"},
        )
        # An unset marker (no transition yet) and one bound to the owner both propagate; a marker
        # bound to a different per-message actor means the sandbox was logged out / rebound, so the
        # owner's rotating token must not overwrite it.
        if marker == "owner":
            mark_sandbox_github_identity("sb-x", owner.id)
        elif marker == "other":
            mark_sandbox_github_identity("sb-x", other.id)

        result = _live_sandboxes_for_user_integration(integration.id)

        assert (
            [(r.run_id, r.sandbox_id, r.repository) for r in result] == [(str(run.id), "sb-x", "org/repo")]
        ) is included
