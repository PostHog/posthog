"""Tests for the hogli devbox commands."""

from __future__ import annotations

import os
import csv
import sys
import json
import time
import errno
import shlex
import signal
import hashlib
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from hogli.cli import cli
from hogli_commands import worktrees
from hogli_commands.devbox import (
    box_checks,
    cli as devbox_cli,
    coder,
    config as devbox_config,
    dotfiles as devbox_dotfiles,
    gh_login,
    herdr as devbox_herdr,
    hogland as devbox_hogland,
    mutagen as devbox_mutagen,
    secrets_lend,
    sync as devbox_sync,
    trunk_login,
    worktree as devbox_worktree,
)

# Captured at import, before the autouse fixture in conftest.py replaces it.
_REAL_FORGET_HERDR_MACHINE = devbox_herdr.forget_machine
runner = CliRunner()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def agent_ready_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(devbox_cli, "wait_for_agent_ready", lambda name: "ready")


@pytest.fixture(autouse=True)
def isolated_worktree_boxes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(devbox_config, "get_worktree_boxes_path", lambda: tmp_path / "worktree-boxes.json")


@pytest.fixture
def devbox_config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_path = tmp_path / "hogli_devbox.json"
    monkeypatch.setattr(devbox_config, "get_config_path", lambda: config_path)
    return config_path


@pytest.fixture
def recorded_properties(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    recorded: dict[str, object] = {}
    monkeypatch.setattr(coder.telemetry, "add_command_properties", lambda **props: recorded.update(props))
    return recorded


@pytest.fixture
def stub_mutagen_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(devbox_mutagen, "ensure_mutagen_installed", lambda **kw: None)
    monkeypatch.setattr(devbox_mutagen, "ensure_daemon_with_shim", lambda: None)
    monkeypatch.setattr(devbox_mutagen, "ensure_user_mutagen_config", lambda: Path("/tmp/mutagen.yml"))


class TestDevboxConfig:
    """Test persisted devbox preferences."""

    def test_save_git_identity_persists_trimmed_values(self, devbox_config_path: Path) -> None:
        devbox_config.save_git_identity(" PostHog Engineer ", " test-user@example.com ")

        assert devbox_config.load_config() == {
            "git_name": "PostHog Engineer",
            "git_email": "test-user@example.com",
        }
        assert json.loads(devbox_config_path.read_text()) == {
            "git_name": "PostHog Engineer",
            "git_email": "test-user@example.com",
        }

    def test_save_dotfiles_uri_persists_trimmed_value(self, devbox_config_path: Path) -> None:
        devbox_config.save_dotfiles_uri(" https://github.com/user/dotfiles ")

        config = devbox_config.load_config()
        assert config["dotfiles_uri"] == "https://github.com/user/dotfiles"

    def test_save_dotfiles_uri_merges_with_existing_config(self, devbox_config_path: Path) -> None:
        devbox_config.save_git_identity("PostHog Engineer", "test-user@example.com")
        devbox_config.save_dotfiles_uri("https://github.com/user/dotfiles")

        config = devbox_config.load_config()
        assert config == {
            "git_name": "PostHog Engineer",
            "git_email": "test-user@example.com",
            "dotfiles_uri": "https://github.com/user/dotfiles",
        }

    def test_clear_dotfiles_uri_removes_only_dotfiles(self, devbox_config_path: Path) -> None:
        devbox_config.save_git_identity("PostHog Engineer", "test-user@example.com")
        devbox_config.save_dotfiles_uri("https://github.com/user/dotfiles")

        devbox_config.clear_dotfiles_uri()

        config = devbox_config.load_config()
        assert config == {
            "git_name": "PostHog Engineer",
            "git_email": "test-user@example.com",
        }

    def test_clear_dotfiles_uri_is_noop_when_unset(self, devbox_config_path: Path) -> None:
        devbox_config.save_git_identity("PostHog Engineer", "test-user@example.com")

        devbox_config.clear_dotfiles_uri()

        config = devbox_config.load_config()
        assert config == {
            "git_name": "PostHog Engineer",
            "git_email": "test-user@example.com",
        }

    def test_clear_git_identity_leaves_dotfiles_intact(self, devbox_config_path: Path) -> None:
        devbox_config.save_git_identity("PostHog Engineer", "test-user@example.com")
        devbox_config.save_dotfiles_uri("https://github.com/user/dotfiles")

        devbox_config.clear_git_identity()

        config = devbox_config.load_config()
        assert config == {"dotfiles_uri": "https://github.com/user/dotfiles"}

    def test_save_region_persists_alongside_other_fields(self, devbox_config_path: Path) -> None:
        devbox_config.save_git_identity("PostHog Engineer", "test-user@example.com")
        devbox_config.save_region("eu-central-1")

        config = devbox_config.load_config()
        assert config == {
            "git_name": "PostHog Engineer",
            "git_email": "test-user@example.com",
            "region": "eu-central-1",
        }

    def test_clear_region_leaves_other_fields_intact(self, devbox_config_path: Path) -> None:
        devbox_config.save_git_identity("PostHog Engineer", "test-user@example.com")
        devbox_config.save_region("eu-central-1")

        devbox_config.clear_region()

        config = devbox_config.load_config()
        assert config == {
            "git_name": "PostHog Engineer",
            "git_email": "test-user@example.com",
        }

    def test_clear_region_is_noop_when_unset(self, devbox_config_path: Path) -> None:
        devbox_config.save_git_identity("PostHog Engineer", "test-user@example.com")

        devbox_config.clear_region()

        config = devbox_config.load_config()
        assert config == {
            "git_name": "PostHog Engineer",
            "git_email": "test-user@example.com",
        }


class TestUserSecrets:
    """Test the per-user Coder secret helpers used for Git signing."""

    def test_upsert_creates_when_secret_does_not_exist(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[list[str], str | None]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((args, kwargs.get("input")))  # type: ignore[arg-type]
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(coder.subprocess, "run", fake_run)
        monkeypatch.setattr(coder, "_resolve_coder", lambda args: args)

        coder.upsert_user_secret("API_KEY", "v1", env_name="API_KEY")

        assert calls == [(["coder", "secret", "create", "API_KEY", "--env", "API_KEY"], "v1")]

    def test_upsert_falls_back_to_update_when_create_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            returncode = 1 if "create" in args else 0
            return subprocess.CompletedProcess(args, returncode, "", "")

        monkeypatch.setattr(coder.subprocess, "run", fake_run)
        monkeypatch.setattr(coder, "_resolve_coder", lambda args: args)

        coder.upsert_user_secret("API_KEY", "v2", env_name="API_KEY")

        assert calls == [
            ["coder", "secret", "create", "API_KEY", "--env", "API_KEY"],
            ["coder", "secret", "update", "API_KEY", "--env", "API_KEY"],
        ]

    def test_upsert_pipes_value_via_stdin_never_argv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Security invariant: the value MUST be piped on stdin, never as a
        # CLI flag. coder secret create's --value would expose it in argv /
        # /proc/<pid>/cmdline / ps aux.
        calls: list[tuple[list[str], str | None]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((args, kwargs.get("input")))  # type: ignore[arg-type]
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(coder.subprocess, "run", fake_run)
        monkeypatch.setattr(coder, "_resolve_coder", lambda args: args)

        coder.upsert_user_secret("API_KEY", "super-secret", env_name="API_KEY", description="api creds")

        argv, stdin = calls[0]
        assert stdin == "super-secret"
        assert "--value" not in argv
        assert "super-secret" not in argv
        assert argv[: argv.index("--env")] == ["coder", "secret", "create", "API_KEY"]
        assert "--description" in argv and argv[argv.index("--description") + 1] == "api creds"

    def test_upsert_exits_when_both_create_and_update_fail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 2, "", "boom")

        monkeypatch.setattr(coder.subprocess, "run", fake_run)
        monkeypatch.setattr(coder, "_resolve_coder", lambda args: args)

        with pytest.raises(SystemExit) as excinfo:
            coder.upsert_user_secret("API_KEY", "v3", env_name="API_KEY")
        assert excinfo.value.code == 2

    def test_user_secret_exists_matches_by_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            coder,
            "_run",
            lambda args, **kw: subprocess.CompletedProcess(args, 0, '[{"name":"API_KEY"},{"name":"OTHER"}]', ""),
        )
        assert coder.user_secret_exists("API_KEY") is True
        assert coder.user_secret_exists("MISSING") is False

    def test_user_secret_exists_returns_false_on_cli_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "_run", lambda args, **kw: subprocess.CompletedProcess(args, 1, "", "auth required"))
        assert coder.user_secret_exists("API_KEY") is False

    def test_user_secret_exists_returns_false_on_invalid_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "_run", lambda args, **kw: subprocess.CompletedProcess(args, 0, "not json", ""))
        assert coder.user_secret_exists("API_KEY") is False


class TestResolveTailscale:
    """Test Tailscale CLI resolution with macOS app bundle fallback."""

    def test_prefers_path_binary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder.shutil, "which", lambda cmd: "/usr/local/bin/tailscale")
        assert coder._resolve_tailscale() == "/usr/local/bin/tailscale"

    def test_falls_back_to_macos_app_bundle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder.shutil, "which", lambda cmd: None)
        monkeypatch.setattr(coder.sys, "platform", "darwin")
        monkeypatch.setattr(coder.os.path, "isfile", lambda path: path == coder._MACOS_TAILSCALE_CLI)
        assert coder._resolve_tailscale() == coder._MACOS_TAILSCALE_CLI

    def test_returns_none_when_not_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder.shutil, "which", lambda cmd: None)
        monkeypatch.setattr(coder.sys, "platform", "darwin")
        monkeypatch.setattr(coder.os.path, "isfile", lambda path: False)
        assert coder._resolve_tailscale() is None

    def test_skips_macos_path_on_linux(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder.shutil, "which", lambda cmd: None)
        monkeypatch.setattr(coder.sys, "platform", "linux")
        assert coder._resolve_tailscale() is None

    def test_tailscale_env_sets_cli_flag_for_app_bundle(self) -> None:
        env = coder._tailscale_env(coder._MACOS_TAILSCALE_CLI)
        assert env is not None
        assert env["TAILSCALE_BE_CLI"] == "1"

    def test_tailscale_env_returns_none_for_path_binary(self) -> None:
        assert coder._tailscale_env("/usr/local/bin/tailscale") is None

    def test_tailscale_status_uses_resolved_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "_resolve_tailscale", lambda: coder._MACOS_TAILSCALE_CLI)

        captured_args: list[list[str]] = []
        captured_env: list[object] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured_args.append(args)
            captured_env.append(kwargs.get("env"))
            return subprocess.CompletedProcess(args, 0, '{"BackendState": "Running"}', "")

        monkeypatch.setattr(coder.subprocess, "run", fake_run)

        status = coder._tailscale_status()

        assert status == {"BackendState": "Running"}
        assert captured_args[0][0] == coder._MACOS_TAILSCALE_CLI
        env = captured_env[0]
        assert isinstance(env, dict)
        assert env["TAILSCALE_BE_CLI"] == "1"

    def test_ensure_tailscale_connected_says_not_installed_when_missing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(coder, "tailscale_connected", lambda: False)
        monkeypatch.setattr(coder, "_resolve_tailscale", lambda: None)
        monkeypatch.setattr(coder.sys, "platform", "linux")

        with pytest.raises(SystemExit):
            coder.ensure_tailscale_connected()

        out = capsys.readouterr().out
        assert "not installed" in out
        # The install hint must be present so the user can act without searching.
        assert "tailscale.com/install.sh" in out

    def test_ensure_tailscale_connected_install_hint_is_macos_specific(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(coder, "tailscale_connected", lambda: False)
        monkeypatch.setattr(coder, "_resolve_tailscale", lambda: None)
        monkeypatch.setattr(coder.sys, "platform", "darwin")

        with pytest.raises(SystemExit):
            coder.ensure_tailscale_connected()

        out = capsys.readouterr().out
        assert "brew install --cask tailscale" in out

    def test_ensure_tailscale_connected_says_not_connected_when_daemon_down(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(coder, "tailscale_connected", lambda: False)
        monkeypatch.setattr(coder, "_resolve_tailscale", lambda: "/usr/local/bin/tailscale")
        monkeypatch.setattr(coder, "_tailscale_cli_missing_on_macos", lambda: False)
        monkeypatch.setattr(coder.sys, "platform", "linux")

        with pytest.raises(SystemExit):
            coder.ensure_tailscale_connected()

        out = capsys.readouterr().out
        assert "installed but not connected" in out
        # On Linux the connect hint must mention `tailscale up`, not the macOS app.
        assert "tailscale up" in out

    def test_ensure_tailscale_connected_emits_symlink_hint_on_macos_when_cli_only_in_app_bundle(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(coder, "tailscale_connected", lambda: False)
        monkeypatch.setattr(coder, "_resolve_tailscale", lambda: coder._MACOS_TAILSCALE_CLI)
        monkeypatch.setattr(coder, "_tailscale_cli_missing_on_macos", lambda: True)

        with pytest.raises(SystemExit):
            coder.ensure_tailscale_connected()

        out = capsys.readouterr().out
        assert "not on your PATH" in out
        assert "ln -sfn" in out
        assert coder._MACOS_TAILSCALE_CLI in out


class TestTailscaleRoutesAccepted:
    """Test auto-enabling subnet route acceptance for devbox connectivity."""

    def test_detects_routes_not_accepted_from_health_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            coder,
            "_tailscale_status",
            lambda: {"Health": ["Some peers are advertising routes but --accept-routes is false"]},
        )
        assert coder._tailscale_routes_accepted() is False

    def test_ensure_noop_when_already_accepted(
        self, monkeypatch: pytest.MonkeyPatch, recorded_properties: dict[str, object]
    ) -> None:
        monkeypatch.setattr(coder, "_tailscale_routes_accepted", lambda: True)
        calls: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr(coder.subprocess, "run", fake_run)

        coder.ensure_tailscale_routes_accepted()

        assert calls == []
        assert recorded_properties == {}

    def test_ensure_invokes_tailscale_set_accept_routes(
        self, monkeypatch: pytest.MonkeyPatch, recorded_properties: dict[str, object]
    ) -> None:
        monkeypatch.setattr(coder, "_tailscale_routes_accepted", lambda: False)
        monkeypatch.setattr(coder, "_resolve_tailscale", lambda: coder._MACOS_TAILSCALE_CLI)
        monkeypatch.setattr(coder.sys, "platform", "darwin")
        captured: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured.append(args)
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr(coder.subprocess, "run", fake_run)

        coder.ensure_tailscale_routes_accepted()

        assert captured == [[coder._MACOS_TAILSCALE_CLI, "set", "--accept-routes"]]
        assert recorded_properties == {"devbox_routes_were_off": True}


class TestCoderConfig:
    """Test config and runtime preflight helpers."""

    @pytest.mark.parametrize(
        "env_key, env_value, expected_url",
        [
            ("HOGLI_DEVBOX_CODER_URL", "https://env.example.com", "https://env.example.com"),
            ("CODER_URL", "https://coder-env.example.com", "https://coder-env.example.com"),
        ],
    )
    def test_get_coder_url_prefers_env_over_manifest(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env_key: str,
        env_value: str,
        expected_url: str,
    ) -> None:
        monkeypatch.delenv("HOGLI_DEVBOX_CODER_URL", raising=False)
        monkeypatch.delenv("CODER_URL", raising=False)
        monkeypatch.setenv(env_key, env_value)

        with patch(
            "hogli_commands.devbox.coder.load_manifest", return_value={"metadata": {"devbox": {"coder_url": "ignored"}}}
        ):
            assert coder.get_coder_url() == expected_url

    def test_get_coder_url_falls_back_to_manifest_metadata(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("HOGLI_DEVBOX_CODER_URL", raising=False)
        monkeypatch.delenv("CODER_URL", raising=False)

        with patch(
            "hogli_commands.devbox.coder.load_manifest",
            return_value={"metadata": {"devbox": {"coder_url": "https://manifest.example.com"}}},
        ):
            assert coder.get_coder_url() == "https://manifest.example.com"

    def test_runtime_ready_requires_setup_when_coder_missing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(coder, "ensure_coder_reachable", lambda: None)
        monkeypatch.setattr(coder, "coder_installed", lambda: False)

        with pytest.raises(SystemExit):
            coder.ensure_runtime_ready()

        assert "Run `hogli devbox:setup`." in capsys.readouterr().out

    def test_run_build_raises_if_stdout_pipe_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder.subprocess, "Popen", lambda *args, **kwargs: MagicMock(stdout=None))

        with pytest.raises(RuntimeError, match="stdout pipe was not opened"):
            coder._run_build(["coder", "start", "devbox-test-user"])

    @pytest.mark.parametrize(
        "signum, expected, terminal_closes",
        [
            (signal.SIGINT, KeyboardInterrupt, False),
            (signal.SIGTERM, SystemExit, False),
            (signal.SIGHUP, SystemExit, False),
            (signal.SIGHUP, SystemExit, True),
        ],
    )
    def test_run_build_interrupts_coder_when_hogli_is_stopped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        signum: int,
        expected: type[BaseException],
        terminal_closes: bool,
    ) -> None:
        canceled_marker = tmp_path / "canceled"
        fake_coder = (
            "import os, signal, sys, time\n"
            "def cancel(*_):\n"
            f"    os.kill(os.getppid(), {int(signum)})\n"
            f"    open({str(canceled_marker)!r}, 'w').close()\n"
            "    sys.exit(1)\n"
            "signal.signal(signal.SIGINT, cancel)\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n"
        )
        monkeypatch.setattr(coder, "_resolve_coder", lambda args: [sys.executable, "-c", fake_coder])
        real_echo = coder.click.echo
        terminal_closed = False

        def echo_then_signal(message: object = None, **kwargs: Any) -> None:
            nonlocal terminal_closed
            if terminal_closed:
                raise OSError(errno.EIO, "Input/output error")
            real_echo(message, **kwargs)
            if message == "ready\n":
                terminal_closed = terminal_closes
                os.kill(os.getpid(), signum)

        monkeypatch.setattr(coder.click, "echo", echo_then_signal)

        with pytest.raises(expected) as raised:
            coder._run_build(["coder", "create", "devbox-test-user"], verbose=True)

        assert canceled_marker.exists()
        if expected is SystemExit:
            assert raised.value.code == 128 + signum


class TestCoderVersion:
    """Test Coder CLI version pinning and mismatch warnings."""

    def test_get_server_version_queries_buildinfo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("HOGLI_DEVBOX_CODER_VERSION", raising=False)
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"version": "v2.30.5+abc123"}

        with patch("hogli_commands.devbox.coder.requests.get", return_value=mock_resp) as mock_get:
            assert coder.get_server_version() == "2.30.5"
            mock_get.assert_called_once_with("https://coder.example.com/api/v2/buildinfo", timeout=5)

    @pytest.mark.parametrize(
        "raw_version, expected",
        [
            ("v1.0.0", "1.0.0"),
            ("v2.30.5+3b2ded6", "2.30.5"),
            ("1.0.0+abc123", "1.0.0"),
            ("v0.1.0-rc1+build.42", "0.1.0-rc1"),
        ],
    )
    def test_get_installed_coder_version_normalizes(
        self, monkeypatch: pytest.MonkeyPatch, raw_version: str, expected: str
    ) -> None:
        monkeypatch.setattr(
            coder,
            "_run",
            lambda args, capture_output=False: subprocess.CompletedProcess(
                args, 0, json.dumps({"version": raw_version}), ""
            ),
        )
        assert coder.get_installed_coder_version() == expected

    def test_warn_version_mismatch_prints_warning(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(coder, "get_server_version", lambda: "1.0.0")
        monkeypatch.setattr(coder, "get_installed_coder_version", lambda: "2.0.0")
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")

        coder._warn_version_mismatch()
        output = capsys.readouterr().out
        assert "v2.0.0" in output
        assert "v1.0.0" in output
        assert "curl -fsSL https://coder.example.com/install.sh | sh" in output

    def test_ensure_coder_installed_uses_deployment_install_script(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        managed_dir = tmp_path / "bin"
        monkeypatch.setattr(coder, "coder_installed", lambda: False)
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(coder, "get_server_version", lambda: "1.0.0")
        monkeypatch.setattr(coder, "_MANAGED_CODER_DIR", managed_dir)

        captured_cmd: list[str] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured_cmd.extend(args)
            managed_dir.mkdir(parents=True, exist_ok=True)
            (managed_dir / "coder").touch()
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(coder.subprocess, "run", fake_run)

        coder.ensure_coder_installed()
        full_cmd = " ".join(captured_cmd)
        assert "set -o pipefail" in full_cmd
        assert "curl -fsSL https://coder.example.com/install.sh" in full_cmd
        assert f"--prefix {tmp_path}" in full_cmd

    def test_ensure_coder_installed_fails_when_binary_missing_after_install(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(coder, "coder_installed", lambda: False)
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(coder, "get_server_version", lambda: "1.0.0")
        monkeypatch.setattr(coder, "_MANAGED_CODER_DIR", tmp_path / "bin")

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(coder.subprocess, "run", fake_run)

        with pytest.raises(SystemExit):
            coder.ensure_coder_installed()

    def test_ensure_coder_authenticated_fails_fast_when_not_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "coder_installed", lambda: False)
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")

        def boom(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise AssertionError("should not invoke coder when not installed")

        monkeypatch.setattr(coder.subprocess, "run", boom)

        with pytest.raises(SystemExit):
            coder.ensure_coder_authenticated()

    def test_ensure_coder_authenticated_points_at_a_terminal_without_stdin(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(coder, "_coder_whoami", lambda: subprocess.CompletedProcess([], 1, "", ""))
        monkeypatch.setattr(coder, "coder_installed", lambda: True)
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(coder, "coder_command_hint", lambda: "coder")
        monkeypatch.setattr(coder.sys.stdin, "isatty", lambda: False)

        def boom(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise AssertionError("coder login can't read a pasted token without a terminal")

        monkeypatch.setattr(coder, "_run", boom)

        monkeypatch.delenv("CODER_SESSION_TOKEN", raising=False)

        with pytest.raises(SystemExit):
            coder.ensure_coder_authenticated()

        output = capsys.readouterr().out
        assert "Run `coder login https://coder.example.com` in a terminal" in output
        assert "CODER_SESSION_TOKEN" in output
        assert "CODER_URL to https://coder.example.com" in output

    @pytest.mark.parametrize("entrypoint", ["ensure_runtime_ready", "get_username"])
    def test_runtime_login_failures_name_the_token_variables_without_a_terminal(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], entrypoint: str
    ) -> None:
        coder.get_username.cache_clear()
        monkeypatch.setattr(coder, "ensure_coder_reachable", lambda: None)
        monkeypatch.setattr(coder, "coder_installed", lambda: True)
        monkeypatch.setattr(coder, "_run", lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", ""))
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(coder.sys.stdin, "isatty", lambda: False)
        monkeypatch.delenv("CODER_SESSION_TOKEN", raising=False)

        with pytest.raises(SystemExit):
            getattr(coder, entrypoint)()

        output = capsys.readouterr().out
        assert "Run `hogli devbox:setup`." in output
        assert "CODER_SESSION_TOKEN" in output
        assert "CODER_URL to https://coder.example.com" in output

    @pytest.mark.parametrize("entrypoint", ["ensure_coder_authenticated", "ensure_runtime_ready", "get_username"])
    @pytest.mark.parametrize("coder_url_set", [True, False])
    def test_env_token_login_failure_shows_the_coder_error_instead_of_a_login_prompt(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        entrypoint: str,
        coder_url_set: bool,
    ) -> None:
        coder_error = "error: You are signed out or your session has expired. Please sign in again to continue."
        coder.get_username.cache_clear()
        monkeypatch.setattr(coder, "ensure_coder_reachable", lambda: None)
        monkeypatch.setattr(coder, "coder_installed", lambda: True)
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(coder.sys.stdin, "isatty", lambda: True)
        monkeypatch.setenv("CODER_SESSION_TOKEN", "expired-example-token")
        if coder_url_set:
            monkeypatch.setenv("CODER_URL", "https://coder.example.com")
        else:
            monkeypatch.delenv("CODER_URL", raising=False)

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            assert args[1] != "login", "coder login refuses to run while CODER_SESSION_TOKEN is set"
            return subprocess.CompletedProcess(
                args, 1, "", f"{coder_error}\nSuggestion: Try logging in using 'coder login'.\n"
            )

        monkeypatch.setattr(coder, "_run", fake_run)

        with pytest.raises(SystemExit):
            getattr(coder, entrypoint)()

        output = capsys.readouterr().out
        assert coder_error in output
        assert "rejected" not in output
        set_url_hint = "Set CODER_URL to https://coder.example.com"
        assert (set_url_hint in output) is not coder_url_set
        if not coder_url_set:
            assert output.index(set_url_hint) < output.index(coder_error)
        assert "unset CODER_SESSION_TOKEN to use the login stored on disk" in output
        assert "expired-example-token" not in output

    def test_unreachable_coder_is_not_blamed_on_the_env_token(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        coder.get_username.cache_clear()
        monkeypatch.setattr(coder, "_run", lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", ""))
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(coder, "ensure_coder_reachable", lambda: coder._fail("Coder is unreachable."))
        monkeypatch.setenv("CODER_SESSION_TOKEN", "example-token")

        with pytest.raises(SystemExit):
            coder.get_username()

        output = capsys.readouterr().out
        assert "Coder is unreachable." in output
        assert "CODER_SESSION_TOKEN" not in output

    @pytest.mark.parametrize(
        "stored_url, expect_note",
        [
            (None, True),
            ("https://coder.example.com", False),
            ("https://other.example.com", True),
            ("https://unresponsive.example.com", True),
        ],
    )
    def test_setup_notes_when_the_login_lives_only_in_the_environment(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        stored_url: str | None,
        expect_note: bool,
    ) -> None:
        monkeypatch.setattr(coder, "coder_installed", lambda: True)
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(coder, "coder_command_hint", lambda: "coder")
        monkeypatch.setenv("CODER_SESSION_TOKEN", "example-token")
        monkeypatch.setenv("CODER_URL", "https://coder.example.com")
        stored_session_sent_to: list[str] = []

        def fake_coder(args: list[str], env: dict[str, str] | None = None, **kwargs: Any):
            environ = os.environ if env is None else env
            target = environ.get("CODER_URL") or stored_url
            if target == "https://unresponsive.example.com":
                assert kwargs.get("timeout"), "a probe without a timeout hangs setup"
                raise subprocess.TimeoutExpired(args, float(kwargs["timeout"]))
            if "CODER_SESSION_TOKEN" not in environ and stored_url and target != stored_url:
                stored_session_sent_to.append(target or "")
            logged_in = target is not None and ("CODER_SESSION_TOKEN" in environ or stored_url is not None)
            return subprocess.CompletedProcess(args, 0 if logged_in else 1, json.dumps([{"url": target}]), "")

        monkeypatch.setattr(coder.subprocess, "run", fake_coder)

        coder.ensure_coder_authenticated()

        output = capsys.readouterr().out
        assert "Coder login is ready." in output
        assert ("coder login --use-token-as-session https://coder.example.com" in output) is expect_note
        assert "example-token" not in output.replace("CODER_SESSION_TOKEN", "")
        assert stored_session_sent_to == []

    @pytest.mark.parametrize("user_bin_on_path", [True, False])
    def test_ensure_coder_on_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        user_bin_on_path: bool,
    ) -> None:
        managed_dir = tmp_path / "hogli-bin"
        managed_dir.mkdir()
        (managed_dir / "coder").write_text("#!/bin/sh\n")
        (managed_dir / "coder").chmod(0o755)
        user_bin = tmp_path / "local-bin"
        user_bin.mkdir()
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        monkeypatch.setattr(coder, "_MANAGED_CODER_DIR", managed_dir)
        monkeypatch.setattr(coder, "_USER_BIN_DIRS", (user_bin,))
        monkeypatch.setenv("PATH", os.pathsep.join([str(user_bin)] if user_bin_on_path else [str(other_dir)]))

        coder.ensure_coder_on_path()

        link = user_bin / "coder"
        if user_bin_on_path:
            assert link.resolve() == (managed_dir / "coder").resolve()
            coder.ensure_coder_on_path()
            assert link.resolve() == (managed_dir / "coder").resolve()
        else:
            assert not link.exists()
            assert 'export PATH="$HOME/.hogli/bin:$PATH"' in capsys.readouterr().out


class TestCoderReachable:
    """Test the Coder deployment reachability probe and diagnostic."""

    def test_coder_reachable_returns_false_on_request_exception(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")

        def boom(*a: object, **kw: object) -> object:
            raise coder.requests.ConnectionError("blackholed")

        monkeypatch.setattr(coder.requests, "get", boom)
        assert coder.coder_reachable() is False

    def test_ensure_coder_reachable_fails_when_unreachable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        recorded_properties: dict[str, object],
    ) -> None:
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(coder, "_probe_coder", lambda timeout=5.0: None)
        monkeypatch.setattr(coder, "tailscale_connected", lambda: True)
        monkeypatch.setattr(coder, "_tailscale_routes_accepted", lambda: True)
        monkeypatch.setattr(
            coder,
            "_diagnose_unreachable_coder",
            lambda: coder.CoderReachabilityDiagnosis(
                code="stubbed_code",
                cause="stubbed cause.",
                next_step="stubbed step.",
                facts=["fact: one"],
            ),
        )

        with pytest.raises(SystemExit):
            coder.ensure_coder_reachable()

        out = capsys.readouterr().out
        assert "Cannot reach https://coder.example.com" in out
        assert "stubbed cause." in out
        assert "stubbed step." in out
        assert "fact: one" in out
        assert recorded_properties == {"devbox_failure_cause": "stubbed_code"}

    @pytest.mark.parametrize(
        "probe_statuses, expected_tailscale_commands, exits",
        [
            ([200], [], False),
            ([None, 200], [["/usr/bin/tailscale", "set", "--accept-routes"]], False),
            ([None, None], [["/usr/bin/tailscale", "set", "--accept-routes"]], True),
            ([503], [], True),
        ],
    )
    def test_ensure_coder_reachable_changes_tailscale_only_when_coder_does_not_respond(
        self,
        monkeypatch: pytest.MonkeyPatch,
        probe_statuses: list[int | None],
        expected_tailscale_commands: list[list[str]],
        exits: bool,
    ) -> None:
        def response(status: int | None) -> coder.requests.Response | None:
            if status is None:
                return None
            resp = coder.requests.Response()
            resp.status_code = status
            return resp

        probes = iter(probe_statuses)
        monkeypatch.setattr(coder, "_probe_coder", lambda timeout=5.0: response(next(probes)))
        monkeypatch.setattr(
            coder,
            "_diagnose_unreachable_coder",
            lambda: coder.CoderReachabilityDiagnosis(code="stubbed_code", cause="", next_step="", facts=[]),
        )
        monkeypatch.setattr(coder, "tailscale_connected", lambda: True)
        monkeypatch.setattr(coder, "_tailscale_routes_accepted", lambda: False)
        monkeypatch.setattr(coder, "_resolve_tailscale", lambda: "/usr/bin/tailscale")
        monkeypatch.setattr(coder.os, "geteuid", lambda: 0)
        commands: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            commands.append(args)
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr(coder.subprocess, "run", fake_run)

        if exits:
            with pytest.raises(SystemExit):
                coder.ensure_coder_reachable()
        else:
            coder.ensure_coder_reachable()

        assert commands == expected_tailscale_commands


class TestDiagnoseUnreachableCoder:
    """Test the structured cause-and-next-step diagnosis for unreachable Coder."""

    @pytest.fixture(autouse=True)
    def _stub_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")

    def test_wrong_tailnet_dominates_every_other_cause(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A per-env tailnet fails DNS/TCP too, so its fixes would be red herrings."""
        monkeypatch.setattr(coder, "_tailscale_status", lambda: {"CurrentTailnet": {"Name": "dev"}})

        def must_not_run(*args: object, **kwargs: object) -> object:
            raise AssertionError("probes should be skipped when the tailnet is wrong")

        monkeypatch.setattr(coder, "_resolve_host_ip", must_not_run)
        monkeypatch.setattr(coder, "_tcp_reachable", must_not_run)

        diagnosis = coder._diagnose_unreachable_coder()
        assert diagnosis.code == "wrong_tailnet"
        assert "'dev'" in diagnosis.cause
        assert coder.EXPECTED_TAILNET in diagnosis.next_step
        assert "switch" in diagnosis.next_step
        assert "Tailscale tailnet: dev" in diagnosis.facts

    def test_unknown_tailnet_name_does_not_claim_wrong_tailnet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Only accuse the tailnet when we actually read a name — else keep probing."""
        monkeypatch.setattr(coder, "_tailscale_status", lambda: {"BackendState": "Running"})
        monkeypatch.setattr(coder, "_resolve_host_ip", lambda host: None)

        diagnosis = coder._diagnose_unreachable_coder()
        assert diagnosis.code == "dns_lookup_failed"
        assert "Tailscale tailnet: <unknown>" in diagnosis.facts

    def test_dns_failure_dominates_other_causes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "_tailscale_status", lambda: {"CurrentTailnet": {"Name": "posthog.com"}})
        monkeypatch.setattr(coder, "_resolve_host_ip", lambda host: None)

        def must_not_run(*args: object, **kwargs: object) -> bool:
            raise AssertionError("TCP probe should be skipped when DNS fails")

        monkeypatch.setattr(coder, "_tcp_reachable", must_not_run)

        diagnosis = coder._diagnose_unreachable_coder()
        assert diagnosis.code == "dns_lookup_failed"
        assert "DNS lookup" in diagnosis.cause
        assert "MagicDNS" in diagnosis.next_step
        # Exit nodes route all traffic through infra and mask the real DNS cause.
        assert "exit node" in diagnosis.next_step.lower()
        assert "1.1.1.1" in diagnosis.next_step
        assert "Tailscale tailnet: posthog.com" in diagnosis.facts

    def test_tcp_open_signals_tls_or_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "_tailscale_status", lambda: {"CurrentTailnet": {"Name": "posthog.com"}})
        monkeypatch.setattr(coder, "_resolve_host_ip", lambda host: "10.0.0.1")
        monkeypatch.setattr(coder, "_tcp_reachable", lambda host, port, timeout=3.0: True)

        diagnosis = coder._diagnose_unreachable_coder()
        assert diagnosis.code == "https_probe_failed"
        assert "HTTPS probe" in diagnosis.cause
        assert "clock" in diagnosis.next_step.lower()

    def test_no_subnet_routers_points_at_tailnet_or_grant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """On the right tailnet with no routes, the missing ACL grant is the suspect."""
        monkeypatch.setattr(
            coder,
            "_tailscale_status",
            lambda: {"CurrentTailnet": {"Name": "posthog.com"}, "Peer": {"k": {"PrimaryRoutes": None}}},
        )
        monkeypatch.setattr(coder, "_resolve_host_ip", lambda host: "10.0.0.1")
        monkeypatch.setattr(coder, "_tcp_reachable", lambda host, port, timeout=3.0: False)

        diagnosis = coder._diagnose_unreachable_coder()
        assert diagnosis.code == "no_subnet_routes_advertised"
        assert "No peer" in diagnosis.cause
        assert "Team DevEx" in diagnosis.next_step

    def test_routers_all_offline_says_relay_is_down(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            coder,
            "_tailscale_status",
            lambda: {
                "CurrentTailnet": {"Name": "posthog.com"},
                "Peer": {
                    "k": {"HostName": "subnet-router-us", "PrimaryRoutes": ["10.0.0.0/16"], "Online": False},
                },
            },
        )
        monkeypatch.setattr(coder, "_resolve_host_ip", lambda host: "10.0.0.1")
        monkeypatch.setattr(coder, "_tcp_reachable", lambda host, port, timeout=3.0: False)

        diagnosis = coder._diagnose_unreachable_coder()
        assert diagnosis.code == "subnet_router_offline"
        assert "subnet-router-us" in diagnosis.cause
        assert "Wait a minute" in diagnosis.next_step

    def test_routers_online_points_at_acl_or_vpn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            coder,
            "_tailscale_status",
            lambda: {
                "CurrentTailnet": {"Name": "posthog.com"},
                "Peer": {
                    "k": {"HostName": "subnet-router-us", "PrimaryRoutes": ["10.0.0.0/16"], "Online": True},
                },
            },
        )
        monkeypatch.setattr(coder, "_resolve_host_ip", lambda host: "10.0.0.1")
        monkeypatch.setattr(coder, "_tcp_reachable", lambda host, port, timeout=3.0: False)

        diagnosis = coder._diagnose_unreachable_coder()
        assert diagnosis.code == "tcp_blocked"
        assert "blocked" in diagnosis.cause.lower()
        assert "ACL" in diagnosis.next_step or "VPN" in diagnosis.next_step.upper()


class TestWorkspaceNaming:
    """Test workspace name derivation, label validation, and extraction."""

    def test_default_workspace_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.get_workspace_name() == "devbox-test-user"

    def test_labeled_workspace_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.get_workspace_name("api") == "devbox-test-user-api"

    def test_multi_segment_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.get_workspace_name("my-project") == "devbox-test-user-my-project"

    @pytest.mark.parametrize("bad_label", ["", "UPPER", "has space", "-leading", "trailing-"])
    def test_invalid_label_rejected(self, monkeypatch: pytest.MonkeyPatch, bad_label: str) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        with pytest.raises(SystemExit):
            coder.get_workspace_name(bad_label)

    def test_extract_label_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.extract_workspace_label("devbox-test-user") is None

    def test_extract_label_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.extract_workspace_label("devbox-test-user-api") == "api"

    def test_extract_label_hyphenated_username(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user-two")
        assert coder.extract_workspace_label("devbox-test-user-two") is None
        assert coder.extract_workspace_label("devbox-test-user-two-api") == "api"

    def test_extract_label_unrelated_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.extract_workspace_label("other-workspace") is None

    @pytest.mark.parametrize(
        "label, region, expected",
        [
            (None, "us-east-1", "devbox-test-user"),
            (None, "eu-central-1", "devbox-test-user-eu"),
            ("api", "us-east-1", "devbox-test-user-api"),
            ("api", "eu-central-1", "devbox-test-user-api-eu"),
            ("my-project", "eu-central-1", "devbox-test-user-my-project-eu"),
        ],
        ids=["default-us", "default-eu", "labeled-us", "labeled-eu", "hyphenated-labeled-eu"],
    )
    def test_workspace_name_encodes_region_suffix(
        self, monkeypatch: pytest.MonkeyPatch, label: str | None, region: str, expected: str
    ) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.get_workspace_name(label, region=region) == expected

    @pytest.mark.parametrize(
        "workspace_name, expected_region",
        [
            ("devbox-test-user", "us-east-1"),
            ("devbox-test-user-api", "us-east-1"),
            ("devbox-test-user-eu", "eu-central-1"),
            ("devbox-test-user-api-eu", "eu-central-1"),
        ],
        ids=["default-us", "labeled-us", "default-eu", "labeled-eu"],
    )
    def test_region_from_workspace_name(self, workspace_name: str, expected_region: str) -> None:
        assert coder.region_from_workspace_name(workspace_name) == expected_region

    @pytest.mark.parametrize("reserved", ["eu", "api-eu", "foo-eu"])
    def test_label_colliding_with_region_suffix_rejected(self, monkeypatch: pytest.MonkeyPatch, reserved: str) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        with pytest.raises(SystemExit):
            coder.get_workspace_name(reserved)

    @pytest.mark.parametrize(
        "workspace_name, expected_label",
        [
            ("devbox-test-user-eu", None),
            ("devbox-test-user-api-eu", "api"),
            ("devbox-test-user-my-project-eu", "my-project"),
        ],
        ids=["region-only-default", "labeled-with-region", "hyphenated-label-with-region"],
    )
    def test_extract_label_strips_region_suffix(
        self, monkeypatch: pytest.MonkeyPatch, workspace_name: str, expected_label: str | None
    ) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.extract_workspace_label(workspace_name) == expected_label

    @pytest.mark.parametrize(
        "user, label, expected",
        [
            ("alice", None, "devbox-alice"),
            ("alice", "api", "devbox-alice-api"),
        ],
    )
    def test_shared_workspace_name_ignores_caller_region(self, user: str, label: str | None, expected: str) -> None:
        # Shared workspace lookups never apply the caller's region pref:
        # the remote workspace's region belongs to its owner.
        assert coder.resolve_shared_workspace_name(user, label) == expected


class TestWorktreeLabel:
    @pytest.mark.parametrize(
        "username, region, expected",
        [
            ("test-user", "us-east-1", 15),
            ("test-user", "eu-central-1", 12),
            ("fifteen-chars-x", "us-east-1", 9),
        ],
        ids=["short-user-us", "short-user-eu", "long-user-us"],
    )
    def test_budget_fills_coder_name_limit(self, username: str, region: str, expected: int) -> None:
        assert devbox_worktree.label_budget(username, region) == expected

    @pytest.mark.parametrize(
        "branch, expected",
        [
            ("feat/session-replay", "feat-session-replay"),
            ("Fix_Cohort__Query", "fix-cohort-query"),
            ("worktree-agent-abc", "agent-abc"),
            ("worktree/brave-river-1a2b", "brave-river-1a2b"),
            ("test-user/hogli-wt-trial", "hogli-wt-trial"),
            ("Test-User/hogli-wt-trial", "hogli-wt-trial"),
            ("other-user/hogli-wt-trial", "other-user-hogli-wt-trial"),
        ],
        ids=[
            "slash",
            "case-and-underscores",
            "claude-worktree-prefix",
            "herdr-worktree-prefix",
            "own-username-prefix",
            "own-username-prefix-any-case",
            "other-username-prefix-kept",
        ],
    )
    def test_short_branch_becomes_readable_label(self, branch: str, expected: str) -> None:
        assert devbox_worktree.derive_label(branch, 25, owner="test-user") == expected

    @pytest.mark.parametrize(
        "branch, budget",
        [
            ("worktree-agent-afae8d7b61efe10c8", 9),
            ("feat/a-very-long-branch-name-about-replay", 15),
            ("fix-eu", 12),
            ("///", 12),
            ("release/2026-10", 4),
        ],
        ids=["truncated", "truncated-wider", "region-suffix", "no-alphanumerics", "hash-only-budget"],
    )
    def test_repaired_label_is_a_valid_workspace_name(
        self, monkeypatch: pytest.MonkeyPatch, branch: str, budget: int
    ) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        label = devbox_worktree.derive_label(branch, budget)

        assert len(label) <= budget
        name = coder.get_workspace_name(label, region="eu-central-1")
        assert coder.extract_workspace_label(name) == label

    def test_truncated_branches_with_shared_prefix_get_different_labels(self) -> None:
        first = devbox_worktree.derive_label("feat/session-replay-export", 9)
        second = devbox_worktree.derive_label("feat/session-replay-import", 9)
        assert first != second
        assert devbox_worktree.derive_label("feat/session-replay-export", 9) == first

    def test_budget_too_small_for_hash_fails(self) -> None:
        with pytest.raises(SystemExit):
            devbox_worktree.derive_label("feat/x", 3)


class TestWorktreeAutoProvision:
    @pytest.mark.parametrize(
        "worktree_name, source, enabled, expected",
        [
            ("zesty-gliding-bunny", "claude", {"claude"}, True),
            ("agent-afae8d7b", "claude", {"claude"}, False),
            ("agent-afae8d7b", "phw", {"phw"}, True),
            ("feat-x", "codex", {"claude", "phw"}, False),
            ("feat-x", "other", {"other"}, True),
        ],
        ids=["claude-session", "claude-subagent", "phw-named-agent", "source-not-enabled", "plain-git-worktree"],
    )
    def test_only_enabled_sources_get_a_box_and_never_subagents(
        self, worktree_name: str, source: str, enabled: set[str], expected: bool
    ) -> None:
        root = Path("/work") / worktree_name
        assert devbox_worktree.should_auto_provision(root, source, frozenset(enabled)) is expected

    @pytest.mark.parametrize(
        "herdr_installed, listed_plugins, expected_link",
        [
            pytest.param(True, [], True, id="links-from-the-main-checkout"),
            pytest.param(
                True,
                [{"plugin_id": "posthog.devbox", "plugin_root": "/elsewhere", "enabled": False}],
                False,
                id="keeps-an-existing-link-and-its-disabled-state",
            ),
            pytest.param(False, [], False, id="herdr-not-installed"),
        ],
    )
    def test_auto_with_herdr_links_the_plugin_once(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        herdr_installed: bool,
        listed_plugins: list[dict[str, object]],
        expected_link: bool,
    ) -> None:
        main = tmp_path / "main"
        (main / "tools" / "herdr-devbox-plugin").mkdir(parents=True)
        (main / "tools" / "herdr-devbox-plugin" / "herdr-plugin.toml").write_text("")
        monkeypatch.setattr(devbox_config, "get_config_path", lambda: tmp_path / "config.json")
        monkeypatch.setattr(devbox_worktree, "_detect_local_posthog_checkout", lambda: tmp_path / "wt")
        monkeypatch.setattr(
            devbox_herdr.shutil, "which", lambda name: "/bin/herdr" if herdr_installed and name == "herdr" else None
        )
        herdr_calls: list[list[str]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "git":
                return subprocess.CompletedProcess(command, 0, stdout=f"{main / '.git'}\n", stderr="")
            herdr_calls.append(command)
            listing = {"id": "cli", "result": {"type": "plugin_list", "plugins": listed_plugins}}
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(listing), stderr="")

        monkeypatch.setattr(devbox_worktree.subprocess, "run", fake_run)

        result = runner.invoke(cli, ["devbox:worktree", "--auto", "claude,herdr"])

        assert result.exit_code == 0, result.output
        links = [call for call in herdr_calls if call[1:3] == ["plugin", "link"]]
        assert links == (
            [["/bin/herdr", "plugin", "link", str(main / "tools" / "herdr-devbox-plugin")]] if expected_link else []
        )

    @pytest.mark.parametrize(
        "saved_cleanup, on_clean, expected_cleanup",
        [
            pytest.param(None, "delete", "delete", id="saves-the-action"),
            pytest.param("delete", "keep", None, id="keep-clears-the-action"),
        ],
    )
    def test_auto_also_saves_on_clean(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        saved_cleanup: str | None,
        on_clean: str,
        expected_cleanup: str | None,
    ) -> None:
        monkeypatch.setattr(devbox_config, "get_config_path", lambda: tmp_path / "config.json")
        if saved_cleanup is not None:
            devbox_config.save_worktree_box_cleanup(saved_cleanup)

        result = runner.invoke(cli, ["devbox:worktree", "--auto", "off", "--on-clean", on_clean])

        assert result.exit_code == 0, result.output
        assert devbox_config.saved_worktree_box_cleanup() == expected_cleanup

    @pytest.mark.parametrize(
        "existing_settings, expected_settings",
        [
            pytest.param(None, devbox_worktree._CONDUCTOR_SCRIPTS, id="writes-the-local-settings"),
            pytest.param(
                '[scripts]\nsetup = "./my-setup.sh"\n',
                '[scripts]\nsetup = "./my-setup.sh"\n',
                id="keeps-the-users-own-scripts",
            ),
        ],
    )
    def test_auto_with_conductor_adds_scripts_only_to_uncommitted_settings(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        existing_settings: str | None,
        expected_settings: str,
    ) -> None:
        main = tmp_path / "main"
        settings_path = main / ".conductor" / "settings.local.toml"
        main.mkdir()
        if existing_settings is not None:
            settings_path.parent.mkdir()
            settings_path.write_text(existing_settings)
        monkeypatch.setattr(devbox_config, "get_config_path", lambda: tmp_path / "config.json")
        monkeypatch.setattr(devbox_worktree, "_detect_local_posthog_checkout", lambda: tmp_path / "wt")
        monkeypatch.setattr(
            devbox_worktree.subprocess,
            "run",
            lambda command, **kwargs: subprocess.CompletedProcess(command, 0, stdout=f"{main / '.git'}\n", stderr=""),
        )

        result = runner.invoke(cli, ["devbox:worktree", "--auto", "conductor"])

        assert result.exit_code == 0, result.output
        assert settings_path.read_text() == expected_settings

    @pytest.mark.parametrize(
        "source_arg, enabled, first_spawn_fails, expected_starts",
        [
            pytest.param("t3code", "t3code", False, 1, id="tool-hook-declares-an-enabled-source"),
            pytest.param(None, "t3code", False, 0, id="husky-hook-sees-only-the-folder"),
            pytest.param("t3code", "claude", False, 0, id="declared-source-not-enabled"),
            pytest.param("t3code", "t3code", True, 1, id="failed-spawn-releases-the-claim"),
        ],
    )
    def test_auto_starts_at_most_one_box_per_worktree(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        source_arg: str | None,
        enabled: str,
        first_spawn_fails: bool,
        expected_starts: int,
    ) -> None:
        root = tmp_path / "wt"
        (root / "admin").mkdir(parents=True)
        (root / ".git").write_text("gitdir: elsewhere\n")
        monkeypatch.setattr(devbox_config, "get_config_path", lambda: tmp_path / "config.json")
        devbox_config.save_worktree_auto_sources([enabled])
        monkeypatch.setattr(devbox_worktree, "_detect_local_posthog_checkout", lambda: root)
        monkeypatch.setattr(devbox_worktree, "_git_dir", lambda root: root / "admin")
        monkeypatch.setattr(devbox_worktree, "worktree_source", lambda root: "other")
        starts: list[list[str]] = []
        attempts: list[list[str]] = []
        real_popen = subprocess.Popen

        def fake_popen(command: list[str], *args: object, **kwargs: object) -> object:
            if "devbox:worktree" not in command:
                return real_popen(command, *args, **kwargs)
            attempts.append(command)
            if first_spawn_fails and len(attempts) == 1:
                raise OSError("spawn failed")
            starts.append(command)
            return MagicMock()

        monkeypatch.setattr(devbox_worktree.subprocess, "Popen", fake_popen)
        args = ["devbox:worktree:auto", *(["--source", source_arg] if source_arg else [])]

        for attempt in range(2):
            result = runner.invoke(cli, args)
            assert result.exit_code == (1 if first_spawn_fails and attempt == 0 else 0), result.output

        assert len(starts) == expected_starts

    @pytest.mark.parametrize(
        "saved_cleanup, expected_prunes",
        [
            pytest.param("delete", 1, id="saved-action-prunes"),
            pytest.param(None, 0, id="no-saved-action-leaves-boxes-alone"),
        ],
    )
    def test_auto_prunes_boxes_of_removed_worktrees_only_with_a_saved_action(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        saved_cleanup: str | None,
        expected_prunes: int,
    ) -> None:
        monkeypatch.setattr(devbox_config, "get_config_path", lambda: tmp_path / "config.json")
        monkeypatch.setattr(devbox_config, "get_worktree_boxes_path", lambda: tmp_path / "boxes.json")
        monkeypatch.setattr(devbox_worktree, "_detect_local_posthog_checkout", lambda: tmp_path)
        if saved_cleanup is not None:
            devbox_config.save_worktree_box_cleanup(saved_cleanup)
        devbox_config.record_worktree_box(
            tmp_path / "removed",
            devbox_config.WorktreeBoxRecord(workspace="devbox-test-user-removed", git_dir=str(tmp_path / "admin")),
        )
        spawned: list[list[str]] = []
        monkeypatch.setattr(
            devbox_worktree.subprocess, "Popen", lambda command, **kwargs: spawned.append(command) or MagicMock()
        )

        result = runner.invoke(cli, ["devbox:worktree:auto"])

        assert result.exit_code == 0, result.output
        assert len([command for command in spawned if "devbox:worktree:prune" in command]) == expected_prunes

    def test_prune_does_nothing_while_another_prune_holds_the_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(devbox_config, "get_worktree_boxes_path", lambda: tmp_path / "boxes.json")
        monkeypatch.setattr(devbox_worktree, "_detect_local_posthog_checkout", lambda: tmp_path)
        pruned: list[str] = []
        monkeypatch.setattr(
            devbox_worktree, "prune_boxes_of_removed_worktrees", lambda *args: pruned.append("pruned") or []
        )

        with devbox_config.worktree_prune_lock() as first_holds_lock:
            result = runner.invoke(cli, ["devbox:worktree:prune"])

        assert first_holds_lock
        assert result.exit_code == 0, result.output
        assert pruned == []


class TestDevboxWorktreeCommand:
    @pytest.fixture
    def worktree_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        root = tmp_path / "wt"
        root.mkdir()
        (root / ".git").write_text("gitdir: elsewhere\n")
        (root / "admin").mkdir()
        monkeypatch.setattr(devbox_config, "get_worktree_boxes_path", lambda: tmp_path / "boxes.json")
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_worktree, "get_username", lambda: "test-user")
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(devbox_worktree, "_detect_local_posthog_checkout", lambda: root)
        monkeypatch.setattr(devbox_worktree, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_worktree, "_preferred_region", lambda: "us-east-1")
        monkeypatch.setattr(devbox_worktree.mutagen, "sync_list", lambda label_selector=None: [])
        monkeypatch.setattr(devbox_worktree, "_git_dir", lambda root: root / "admin")
        return root

    @pytest.mark.parametrize(
        "label, existing, expected_exit, expected_box",
        [
            pytest.param(
                None,
                ["devbox-test-user-feat-eu", "devbox-test-user-feat"],
                0,
                "devbox-test-user-feat-eu",
                id="registered-box-wins-over-same-label-in-preferred-region",
            ),
            pytest.param(
                "feat",
                ["devbox-test-user-feat-eu", "devbox-test-user-feat"],
                0,
                "devbox-test-user-feat-eu",
                id="registered-label-passed-explicitly",
            ),
            pytest.param(
                "other",
                ["devbox-test-user-feat-eu"],
                1,
                "devbox-test-user-feat-eu",
                id="new-label-refused-while-registered-box-exists",
            ),
            pytest.param("other", [], 0, "devbox-test-user-other", id="new-label-allowed-once-registered-box-is-gone"),
            pytest.param(
                "shared",
                ["devbox-test-user-shared"],
                1,
                "devbox-test-user-feat-eu",
                id="label-of-another-worktrees-box-refused",
            ),
            pytest.param(None, None, 1, "devbox-test-user-feat-eu", id="listing-failure-refused"),
        ],
    )
    def test_keeps_the_registered_box_through_start_and_sync(
        self,
        monkeypatch: pytest.MonkeyPatch,
        worktree_root: Path,
        label: str | None,
        existing: list[str] | None,
        expected_exit: int,
        expected_box: str,
    ) -> None:
        workspaces = (
            None
            if existing is None
            else [{"name": name, "id": f"id-{name}", "latest_build": {"status": "running"}} for name in existing]
        )
        monkeypatch.setattr(devbox_worktree, "fetch_user_workspaces", lambda: workspaces)
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: workspaces or [])
        devbox_config.record_worktree_box(
            worktree_root,
            devbox_config.WorktreeBoxRecord(
                workspace="devbox-test-user-feat-eu", git_dir="admin", workspace_id="id-devbox-test-user-feat-eu"
            ),
        )
        devbox_config.record_worktree_box(
            worktree_root.parent / "other-worktree",
            devbox_config.WorktreeBoxRecord(
                workspace="devbox-test-user-shared", git_dir="admin", workspace_id="id-devbox-test-user-shared"
            ),
        )
        started: list[str] = []
        synced: list[str] = []

        def fake_start(workspace: str, region: str, verbose: bool, start_app: bool | None = None) -> None:
            started.append(devbox_cli.resolve_workspace_name(workspace, region=region)[0])

        monkeypatch.setattr(devbox_worktree, "devbox_start", fake_start)
        monkeypatch.setattr(devbox_worktree, "ensure_sync_session", lambda name, *a, **kw: synced.append(name))

        result = runner.invoke(cli, ["devbox:worktree", *(["--label", label] if label else [])])

        assert result.exit_code == expected_exit, result.output
        expected_calls = [expected_box] if expected_exit == 0 else []
        assert (started, synced) == (expected_calls, expected_calls)
        assert devbox_config.load_worktree_boxes()[str(worktree_root)].workspace == expected_box

    @pytest.mark.parametrize(
        "live_id, expected_exit",
        [
            pytest.param("id-of-the-old-box", 0, id="adopts-the-box-it-replaces-and-resets-its-mirror"),
            pytest.param("id-of-a-recreated-box", 1, id="refuses-a-same-name-box-it-did-not-set-up"),
        ],
    )
    def test_worktree_recreated_at_the_same_path(
        self, monkeypatch: pytest.MonkeyPatch, worktree_root: Path, live_id: str, expected_exit: int
    ) -> None:
        name = "devbox-test-user-wt"
        workspaces = [{"name": name, "id": live_id, "latest_build": {"status": "stopped"}}]
        monkeypatch.setattr(devbox_worktree, "fetch_user_workspaces", lambda: workspaces)
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: workspaces)
        devbox_config.record_worktree_box(
            worktree_root,
            devbox_config.WorktreeBoxRecord(
                workspace=name,
                git_dir="admin",
                workspace_id="id-of-the-old-box",
                worktree_id="id-of-the-removed-worktree",
            ),
        )
        started: list[str] = []
        terminated: list[str] = []
        monkeypatch.setattr(
            devbox_worktree,
            "devbox_start",
            lambda workspace, region, verbose, start_app=None: started.append(workspace),
        )
        monkeypatch.setattr(devbox_worktree, "ensure_sync_session", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_worktree.mutagen, "sync_terminate", terminated.append)

        result = runner.invoke(cli, ["devbox:worktree"])

        assert result.exit_code == expected_exit, result.output
        adopted = expected_exit == 0
        assert started == (["wt"] if adopted else [])
        assert terminated == ([devbox_worktree.mutagen.workspace_label_selector(name)] if adopted else [])
        record = devbox_config.load_worktree_boxes()[str(worktree_root)]
        assert (record.worktree_id != "id-of-the-removed-worktree") is adopted

    def test_box_of_a_worktree_removed_during_setup_is_stopped_instead_of_synced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path
    ) -> None:
        main = tmp_path / "main"
        main.mkdir()
        _git(main, "init", "-q", "-b", "master")
        _git(main, "commit", "-q", "--allow-empty", "-m", "init")
        root = tmp_path / "wt"
        _git(main, "worktree", "add", "-q", "-b", "feat", str(root))
        name = "devbox-test-user-feat"
        workspaces: list[dict[str, Any]] = []
        monkeypatch.setattr(devbox_config, "get_worktree_boxes_path", lambda: tmp_path / "boxes.json")
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_worktree, "get_username", lambda: "test-user")
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(devbox_worktree, "_detect_local_posthog_checkout", lambda: root)
        monkeypatch.setattr(devbox_worktree, "_preferred_region", lambda: "us-east-1")
        monkeypatch.setattr(devbox_mutagen, "sync_list", lambda label_selector=None: [])
        monkeypatch.setattr(devbox_mutagen, "sync_terminate", lambda selector: None)
        for module in (devbox_worktree, worktrees):
            monkeypatch.setattr(module, "ensure_runtime_ready", lambda: None)
            monkeypatch.setattr(module, "fetch_user_workspaces", lambda: workspaces)
        stopped: list[str] = []
        synced: list[str] = []
        monkeypatch.setattr(worktrees, "stop_workspace", stopped.append)
        monkeypatch.setattr(devbox_worktree, "ensure_sync_session", lambda name, *a, **kw: synced.append(name))

        def start_while_the_app_removes_the_worktree(
            workspace: str, region: str, verbose: bool, start_app: bool | None = None
        ) -> None:
            workspaces.append({"name": name, "id": "id-new-box", "latest_build": {"status": "running"}})
            _git(main, "worktree", "remove", "--force", str(root))

        monkeypatch.setattr(devbox_worktree, "devbox_start", start_while_the_app_removes_the_worktree)

        result = runner.invoke(cli, ["devbox:worktree"])

        assert result.exit_code == 0, result.output
        assert (stopped, synced) == ([name], [])

    @pytest.mark.parametrize("box_exists", [False, True], ids=["before-the-box-exists", "while-the-box-is-set-up"])
    def test_label_claimed_by_another_worktree_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, worktree_root: Path, box_exists: bool
    ) -> None:
        other = worktree_root.parent / "other-worktree"
        other.mkdir()
        devbox_config.record_worktree_box(
            other, devbox_config.WorktreeBoxRecord(workspace="devbox-test-user-shared", git_dir="admin")
        )
        workspaces = (
            [{"name": "devbox-test-user-shared", "id": "id-shared", "latest_build": {"status": "running"}}]
            if box_exists
            else []
        )
        monkeypatch.setattr(devbox_worktree, "fetch_user_workspaces", lambda: workspaces)
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: workspaces)
        monkeypatch.setattr(devbox_worktree, "devbox_start", lambda **kwargs: pytest.fail("started a claimed box"))

        result = runner.invoke(cli, ["devbox:worktree", "--label", "shared"])

        assert result.exit_code == 1, result.output
        assert str(other) in result.output
        assert str(worktree_root) not in devbox_config.load_worktree_boxes()

    @pytest.mark.parametrize(
        "recorded_id, live_boxes, dry_run, expected_exit",
        [
            pytest.param("box-1", [{"name": "wt-feat", "id": "box-1"}], False, 1, id="live-box-blocks-the-switch"),
            pytest.param(None, [{"name": "wt-feat", "id": "box-1"}], False, 1, id="live-box-with-unrecorded-id-blocks"),
            pytest.param("box-1", [], False, 0, id="deleted-box-switches-and-drops-its-mirror"),
            pytest.param("box-1", [], True, 0, id="dry-run-keeps-registration-and-mirror"),
        ],
    )
    def test_switching_provider_away_from_hogland(
        self,
        monkeypatch: pytest.MonkeyPatch,
        worktree_root: Path,
        recorded_id: str | None,
        live_boxes: list[dict[str, str]],
        dry_run: bool,
        expected_exit: int,
    ) -> None:
        devbox_config.record_worktree_box(
            worktree_root,
            devbox_config.WorktreeBoxRecord(
                workspace="wt-feat", git_dir="admin", workspace_id=recorded_id, provider="hogland"
            ),
        )
        monkeypatch.setattr(devbox_worktree.hogland, "ensure_cli", lambda: None)
        monkeypatch.setattr(devbox_worktree.hogland, "fetch_devboxes", lambda: live_boxes)
        monkeypatch.setattr(devbox_worktree, "fetch_user_workspaces", lambda: [])
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
        monkeypatch.setattr(devbox_worktree, "devbox_start", lambda **kwargs: None)
        monkeypatch.setattr(devbox_worktree, "ensure_sync_session", lambda *a, **kw: None)
        terminated: list[str] = []
        monkeypatch.setattr(devbox_worktree.mutagen, "sync_terminate", terminated.append)

        result = runner.invoke(
            cli, ["devbox:worktree", "--provider", "coder", "--label", "feat", *(["--dry-run"] if dry_run else [])]
        )

        assert result.exit_code == expected_exit, result.output
        switched = expected_exit == 0 and not dry_run
        expected_record = "devbox-test-user-feat" if switched else "wt-feat"
        assert devbox_config.load_worktree_boxes()[str(worktree_root)].workspace == expected_record
        assert terminated == ([devbox_worktree.mutagen.workspace_label_selector("wt-feat")] if switched else [])

    @pytest.mark.parametrize(
        "args, devboxes, clone_reply, marker_on_box, expected_exit, expected_hogland, app_started, output_has",
        [
            pytest.param(
                ["--clone-from", "base", "-y"],
                [{"name": "wt-base", "current_box_id": "box-base"}],
                (0, '{"action": "cloned"}', ""),
                False,
                0,
                [["devbox", "clone", "wt-base", "wt-feat"], ["devbox", "up", "wt-feat", "--no-connect"]],
                False,
                "Cloning Hogland devbox 'wt-base' into 'wt-feat'",
                id="clone-from-running-box",
            ),
            pytest.param(
                ["--clone-from", "base", "-y"],
                [{"name": "wt-base", "latest_snapshot_id": "snap-1"}],
                None,
                False,
                1,
                [],
                False,
                "'wt-base' is hibernated",
                id="clone-from-hibernated-box-refused",
            ),
            pytest.param(
                ["--clone-from", "base", "-y"],
                [{"name": "wt-base", "current_box_id": "box-base"}],
                (1, "", 'Error: unknown command "clone" for "hogland devbox"'),
                False,
                1,
                [["devbox", "clone", "wt-base", "wt-feat"]],
                False,
                "brew upgrade",
                id="outdated-hogland-cli-asks-for-upgrade",
            ),
            pytest.param(
                ["--start-app"],
                [],
                None,
                False,
                0,
                [["devbox", "up", "wt-feat", "--no-connect"]],
                True,
                "App    started",
                id="start-app-on-new-box",
            ),
            pytest.param(
                ["--no-start-app"],
                [{"name": "wt-feat", "current_box_id": "box-feat"}],
                None,
                True,
                0,
                [["devbox", "up", "wt-feat", "--no-connect"]],
                True,
                "App    started",
                id="saved-start-app-survives-flag-on-existing-box",
            ),
        ],
    )
    def test_hogland_clone_and_start_app(
        self,
        monkeypatch: pytest.MonkeyPatch,
        worktree_root: Path,
        tmp_path: Path,
        args: list[str],
        devboxes: list[dict[str, str]],
        clone_reply: tuple[int, str, str] | None,
        marker_on_box: bool,
        expected_exit: int,
        expected_hogland: list[list[str]],
        app_started: bool,
        output_has: str,
    ) -> None:
        box_home = tmp_path / "box"
        box_repo = box_home / "posthog"
        (box_repo / "bin").mkdir(parents=True)
        hogli_stub = box_repo / "bin" / "hogli"
        hogli_stub.write_text('#!/bin/sh\necho "$@ (flox: ${FLOX_ENV:-off})" >> "$HOME/hogli-calls"\n')
        hogli_stub.chmod(0o755)
        flox_stub = box_home / "tools" / "flox"
        flox_stub.parent.mkdir()
        flox_stub.write_text(
            '#!/bin/sh\n[ "$1" = activate ] && [ "$2" = -- ] || exit 2\nshift 2\nFLOX_ENV=on exec "$@"\n'
        )
        flox_stub.chmod(0o755)
        if marker_on_box:
            (box_home / ".config" / "hogli").mkdir(parents=True)
            (box_home / ".config" / "hogli" / "start-app").touch()
        monkeypatch.setattr(devbox_hogland, "REMOTE_REPO_PATH", str(box_repo))
        monkeypatch.setattr(devbox_hogland.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(devbox_hogland, "_SSH_DIR", tmp_path / "hogland-ssh")
        monkeypatch.setattr(devbox_worktree, "ensure_hogland_sync_session", lambda *a, **kw: None)
        box_events = box_home / "hogli-calls"

        def flush_sync(selector: str) -> None:
            with box_events.open("a") as events_file:
                events_file.write("sync flushed\n")

        monkeypatch.setattr(devbox_worktree.mutagen, "sync_flush", flush_sync)
        hogland_calls: list[list[str]] = []
        up_reply = '{"box": {"id": "box-new", "status": "running", "public_ip": "10.0.0.1", "guest_ssh_port": 22}}'
        real_run = subprocess.run

        def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[0] == "hogland" and argv[1:3] == ["devbox", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps(devboxes), "")
            if argv[0] == "hogland":
                hogland_calls.append(argv[1:])
                code, out, err = clone_reply if argv[2] == "clone" and clone_reply else (0, up_reply, "")
                return subprocess.CompletedProcess(argv, code, out, err)
            if argv[0] == "ssh":
                shell, login_flag, script = shlex.split(argv[-1])
                assert (shell, login_flag) == ("bash", "-lc")
                return real_run(
                    ["bash", "--noprofile", "--norc", "-c", script],
                    capture_output=True,
                    text=True,
                    env={"HOME": str(box_home), "PATH": f"{flox_stub.parent}:{os.environ['PATH']}"},
                )
            return subprocess.CompletedProcess(argv, 1, "", "")

        monkeypatch.setattr(devbox_hogland.subprocess, "run", fake_run)

        result = runner.invoke(cli, ["devbox:worktree", "--provider", "hogland", "--label", "feat", *args])

        assert result.exit_code == expected_exit, result.output
        assert output_has in result.output
        assert hogland_calls == expected_hogland
        events = box_events.read_text() if box_events.exists() else ""
        assert events == ("sync flushed\nup -d -y (flox: on)\n" if app_started else "")


class TestWorkspaceRegion:
    """Reading the region back from the workspace `region` metadata item."""

    @pytest.mark.parametrize(
        "workspace, expected",
        [
            # Region item present on a resource.
            (
                {"latest_build": {"resources": [{"metadata": [{"key": "region", "value": "eu-central-1"}]}]}},
                "eu-central-1",
            ),
            # Region item sits among other metadata items.
            (
                {
                    "latest_build": {
                        "resources": [
                            {"metadata": [{"key": "cpu", "value": "8"}, {"key": "region", "value": "us-east-1"}]}
                        ]
                    }
                },
                "us-east-1",
            ),
            # Region item lives on a later resource.
            (
                {
                    "latest_build": {
                        "resources": [
                            {"metadata": [{"key": "cpu", "value": "8"}]},
                            {"metadata": [{"key": "region", "value": "us-east-1"}]},
                        ]
                    }
                },
                "us-east-1",
            ),
            # No metadata at all (box created before the item existed).
            ({"latest_build": {"resources": [{"metadata": []}]}}, None),
            ({"latest_build": {"resources": []}}, None),
            ({"latest_build": {}}, None),
            ({}, None),
            # Empty value is treated as unknown.
            (
                {"latest_build": {"resources": [{"metadata": [{"key": "region", "value": ""}]}]}},
                None,
            ),
            # Malformed metadata entries are ignored, not crashed on.
            (
                {
                    "latest_build": {
                        "resources": [{"metadata": ["not-a-dict", {"key": "region", "value": "us-east-1"}]}]
                    }
                },
                "us-east-1",
            ),
        ],
        ids=[
            "single-item",
            "among-others",
            "later-resource",
            "empty-metadata",
            "no-resources",
            "no-build-resources",
            "empty-payload",
            "empty-value",
            "malformed-entry-skipped",
        ],
    )
    def test_get_workspace_region(self, workspace: dict[str, object], expected: str | None) -> None:
        assert coder.get_workspace_region(workspace) == expected


def _parse_parameter_flags(args: list[str]) -> dict[str, str]:
    """Extract `key=value` pairs from `--parameter` flags in argv."""
    out: dict[str, str] = {}
    for flag, value in zip(args, args[1:]):
        if flag == "--parameter":
            key, _, val = value.partition("=")
            out[key] = val
    return out


def _flag_value(args: list[str], flag: str) -> str | None:
    """Return the value paired with the given flag in argv, or None."""
    for cur, nxt in zip(args, args[1:]):
        if cur == flag:
            return nxt
    return None


def _stub_create_workspace(captured: dict[str, str | None]) -> Callable[..., None]:
    """Stub for ``devbox_cli.create_workspace`` that records its forwarded kwargs.

    Tracks every CLI-facing kwarg so devbox:start tests can assert on the
    specific subset they care about without redeclaring the signature.
    """

    def stub(
        name: str,
        disk_size: int | None,
        *,
        git_name: str | None = None,
        git_email: str | None = None,
        dotfiles_uri: str | None = None,
        region: str = coder.DEFAULT_REGION,
        template: str = coder.DEFAULT_TEMPLATE,
        preset: str = coder.DEFAULT_PRESET,
        start_app: bool | None = None,
        verbose: bool = False,
    ) -> None:
        captured.update(
            {
                "name": name,
                "disk_size": str(disk_size),
                "git_name": git_name,
                "git_email": git_email,
                "dotfiles_uri": dotfiles_uri,
                "region": region,
                "template": template,
                "preset": preset,
                "start_app": str(start_app),
            }
        )

    return stub


def _fake_run_build_capturing(captured: dict[str, object]) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Return a `_run_build` stub that records its argv and reports success."""

    def fake(args: list[str], *, verbose: bool = False) -> subprocess.CompletedProcess[str]:
        captured["args"] = args
        captured["verbose"] = verbose
        return subprocess.CompletedProcess(args, 0, "", "")

    return fake


_DOTFILES = "https://github.com/user/dotfiles"
_REPO = "https://github.com/PostHog/posthog"


class TestWorkspaceCreation:
    """Test Coder workspace creation parameter passing and template selection."""

    @pytest.mark.parametrize(
        "kwargs, available_presets, expected_template, expected_preset, expected_params",
        [
            # Default opts out of presets so a vanilla create never claims a
            # prebuild; the resolved preset is the NO_PRESET sentinel.
            (
                {},
                ["Default (warm)", "Cold"],
                "posthog-linux",
                "none",
                {"repo": _REPO, "workspace_region": "us-east-1"},
            ),
            # An explicit warm preset that the template defines flows through to
            # the coder argv unchanged, alongside all optional params.
            (
                {
                    "preset": "Default (warm)",
                    "git_name": "PostHog Engineer",
                    "git_email": "test-user@example.com",
                    "dotfiles_uri": _DOTFILES,
                },
                ["Default (warm)"],
                "posthog-linux",
                "Default (warm)",
                {
                    "repo": _REPO,
                    "workspace_region": "us-east-1",
                    "git_name": "PostHog Engineer",
                    "git_email": "test-user@example.com",
                    "dotfiles_uri": _DOTFILES,
                },
            ),
            (
                {"template": "posthog-microvm"},
                ["Default (warm)"],
                "posthog-microvm",
                "none",
                {"repo": _REPO, "workspace_region": "us-east-1"},
            ),
            # Resolution fallback to "none" is exhaustively covered by
            # TestTemplatePresetResolution; one case here is enough to prove
            # the resolved value flows through to the coder argv. The requested
            # preset is not among the template's presets, so it falls back.
            (
                {"template": "posthog-microvm", "preset": "Default (warm)"},
                ["Cold only"],
                "posthog-microvm",
                "none",
                {"repo": _REPO, "workspace_region": "us-east-1"},
            ),
            # A non-default region is forwarded verbatim as workspace_region.
            (
                {"region": "eu-central-1"},
                ["Default (warm)"],
                "posthog-linux",
                "none",
                {"repo": _REPO, "workspace_region": "eu-central-1"},
            ),
        ],
        ids=[
            "defaults",
            "explicit-preset-all-optionals",
            "custom-template",
            "resolver-fallback-flows-through",
            "explicit-region",
        ],
    )
    def test_create_workspace_forwards_params_and_template(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kwargs: dict[str, str],
        available_presets: list[str],
        expected_template: str,
        expected_preset: str,
        expected_params: dict[str, str],
    ) -> None:
        captured: dict[str, object] = {}
        monkeypatch.setattr(coder, "_run_build", _fake_run_build_capturing(captured))
        monkeypatch.setattr(coder, "_list_template_presets", lambda template: list(available_presets))

        coder.create_workspace("devbox-test-user", None, **kwargs)

        args = captured["args"]
        assert args[:3] == ["coder", "create", "devbox-test-user"]
        assert _flag_value(args, "--template") == expected_template
        # `--preset` must always be forwarded -- newer coder versions otherwise
        # prompt interactively for a preset, which `--yes` does not bypass.
        assert _flag_value(args, "--preset") == expected_preset
        assert "--use-parameter-defaults" in args
        assert _flag_value(args, "--automatic-updates") == "always"
        assert "--yes" in args
        # Security invariant: the Claude OAuth token is a Coder user secret
        # (env-injected at workspace start); it must never be forwarded as a
        # --parameter flag where it would leak into argv / process listings.
        params = _parse_parameter_flags(args)
        assert "claude_oauth_token" not in params
        assert params == expected_params

    @pytest.mark.parametrize("build_status, fails", [("running", False), ("failed", True)], ids=["built", "failed"])
    def test_update_workspace_fails_when_its_build_fails(
        self, monkeypatch: pytest.MonkeyPatch, build_status: str, fails: bool
    ) -> None:
        monkeypatch.setattr(coder, "_run_build", _fake_run_build_capturing({}))
        monkeypatch.setattr(
            coder, "get_workspace", lambda name: {"name": name, "latest_build": {"status": build_status}}
        )

        if fails:
            with pytest.raises(SystemExit):
                coder.update_workspace("devbox-test-user")
        else:
            coder.update_workspace("devbox-test-user")

    @pytest.mark.parametrize(
        "returncode, build_status, output, shortage",
        [
            (1, "failed", "api error InsufficientInstanceCapacity: Insufficient capacity.", True),
            (1, "failed", "Error: Missing required provider", False),
            (0, "failed", "api error InsufficientInstanceCapacity: Insufficient capacity.", True),
        ],
        ids=["start-capacity", "start-other-error", "update-exits-0-on-capacity"],
    )
    def test_failed_build_reports_a_capacity_shortage_only_for_capacity_errors(
        self, monkeypatch: pytest.MonkeyPatch, returncode: int, build_status: str, output: str, shortage: bool
    ) -> None:
        monkeypatch.setattr(
            coder, "_run_build", lambda args, verbose=False: subprocess.CompletedProcess(args, returncode, output, "")
        )
        monkeypatch.setattr(
            coder, "get_workspace", lambda name: {"name": name, "latest_build": {"status": build_status}}
        )
        build = coder.update_workspace if returncode == 0 else coder.start_workspace

        with pytest.raises(SystemExit) as raised:
            build("devbox-test-user")

        assert isinstance(raised.value, coder.CapacityShortage) is shortage

    def test_clone_workspace_forwards_source_and_creation_flags(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}
        monkeypatch.setattr(coder, "_run_build", _fake_run_build_capturing(captured))

        coder.clone_workspace("devbox-test-user-copy", source_instance_id="i-0abc", disk_size=200, region="us-east-1")

        args = captured["args"]
        assert args[:3] == ["coder", "create", "devbox-test-user-copy"]
        assert _flag_value(args, "--preset") == "none"
        assert "--use-parameter-defaults" in args
        assert _flag_value(args, "--automatic-updates") == "always"
        assert "--yes" in args
        assert _parse_parameter_flags(args) == {
            "clone_source_instance_id": "i-0abc",
            "disk_size": "200",
            "workspace_region": "us-east-1",
        }

    @pytest.mark.parametrize(
        "start_app, expected",
        [(True, "true"), (False, "false"), (None, None)],
        ids=["enable", "disable", "omit"],
    )
    def test_create_workspace_forwards_start_app_parameter(
        self, monkeypatch: pytest.MonkeyPatch, start_app: bool | None, expected: str | None
    ) -> None:
        captured: dict[str, object] = {}
        monkeypatch.setattr(coder, "_run_build", _fake_run_build_capturing(captured))
        monkeypatch.setattr(coder, "_list_template_presets", lambda template: ["Default (warm)"])

        coder.create_workspace("devbox-test-user", 100, start_app=start_app)

        params = _parse_parameter_flags(captured["args"])
        if expected is None:
            assert coder.AUTO_START_APP_PARAMETER not in params
        else:
            assert params[coder.AUTO_START_APP_PARAMETER] == expected

    @pytest.mark.parametrize(
        "outputs, dropped, raises",
        [
            # Single unknown param dropped, retry succeeds.
            (
                [
                    (1, 'parameter "dotfiles_uri" is not present in the template\n'),
                    (0, ""),
                ],
                {"dotfiles_uri"},
                False,
            ),
            # Two unknown params reported one at a time; each is dropped in
            # turn before the final call succeeds.
            (
                [
                    (1, 'parameter "dotfiles_uri" is not present in the template\n'),
                    (1, 'parameter "git_name" is not present in the template\n'),
                    (0, ""),
                ],
                {"dotfiles_uri", "git_name"},
                False,
            ),
            # The magic phrase appearing inside a parameter value (not at the
            # start of a line) must not trigger a retry. _PARAM_NOT_PRESENT_RE
            # anchors the match to the start of a line.
            (
                [(1, "echoed back: --parameter foo='parameter \"dotfiles_uri\" is not present'\n")],
                set(),
                True,
            ),
            # Any other build failure aborts immediately.
            (
                [(1, "terraform apply failed\n")],
                set(),
                True,
            ),
        ],
        ids=["single-drop", "multi-drop", "phrase-in-value-no-retry", "unrelated-error-no-retry"],
    )
    def test_create_workspace_param_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        outputs: list[tuple[int, str]],
        dropped: set[str],
        raises: bool,
    ) -> None:
        queue = list(outputs)
        calls: list[list[str]] = []

        def fake_run_build(args: list[str], *, verbose: bool = False) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            rc, stdout = queue.pop(0)
            return subprocess.CompletedProcess(args, rc, stdout, "")

        monkeypatch.setattr(coder, "_run_build", fake_run_build)
        monkeypatch.setattr(coder, "_list_template_presets", lambda template: ["Default (warm)"])

        def go() -> None:
            coder.create_workspace(
                "devbox-test-user",
                100,
                git_name="PostHog Engineer",
                dotfiles_uri=_DOTFILES,
            )

        if raises:
            with pytest.raises(SystemExit):
                go()
        else:
            go()

        assert len(calls) == len(outputs)
        assert dropped.isdisjoint(_parse_parameter_flags(calls[-1]))


_CAPACITY_LOG = "api error InsufficientInstanceCapacity: Insufficient capacity."


class TestCapacityFallback:
    @pytest.mark.parametrize(
        "first_build_shortage, fallback_results, expected_starts, exits",
        [
            (False, {}, [], False),
            (True, {"m7g.4xlarge": ("succeeded", "", "")}, ["m7g.4xlarge"], False),
            (
                True,
                {"m7g.4xlarge": ("failed", _CAPACITY_LOG, ""), "m6g.4xlarge": ("succeeded", "", "")},
                ["m7g.4xlarge", "m6g.4xlarge"],
                False,
            ),
            (
                True,
                {"m7g.4xlarge": ("failed", "", _CAPACITY_LOG), "m6g.4xlarge": ("succeeded", "", "")},
                ["m7g.4xlarge", "m6g.4xlarge"],
                False,
            ),
            (
                True,
                {"m7g.4xlarge": ("failed", _CAPACITY_LOG, ""), "m6g.4xlarge": ("failed", _CAPACITY_LOG, "")},
                ["m7g.4xlarge", "m6g.4xlarge"],
                True,
            ),
            (True, {"m7g.4xlarge": ("failed", "Error: Missing required provider", "")}, ["m7g.4xlarge"], True),
        ],
        ids=[
            "no-shortage",
            "next-type-starts",
            "last-type-starts",
            "shortage-only-in-job-error",
            "every-type-short",
            "other-error-stops",
        ],
    )
    def test_shortage_starts_the_box_on_the_template_s_other_instance_types(
        self,
        monkeypatch: pytest.MonkeyPatch,
        first_build_shortage: bool,
        fallback_results: dict[str, tuple[str, str, str]],
        expected_starts: list[str],
        exits: bool,
    ) -> None:
        starts: list[str] = []
        build_results: dict[str, tuple[str, str, str]] = {}

        def fake_request(method: str, url: str, **kwargs: Any) -> MagicMock:
            path = url.removeprefix("https://coder.example.com/api/v2")
            if path == "/workspacebuilds/b-failed/parameters":
                body: object = [{"name": "instance_type", "value": "m8g.4xlarge"}, {"name": "repo", "value": _REPO}]
            elif path == "/templateversions/tv-1/rich-parameters":
                options = [{"value": t} for t in ("m8g.4xlarge", "m7g.4xlarge", "m6g.4xlarge")]
                body = [{"name": "instance_type", "options": options}]
            elif method == "POST" and path == "/workspaces/ws-1/builds":
                instance_type = kwargs["json"]["rich_parameter_values"][0]["value"]
                starts.append(instance_type)
                status, _, job_error = build_results[f"b-{instance_type}"] = fallback_results[instance_type]
                body = {"id": f"b-{instance_type}", "job": {"status": status, "error": job_error}}
            elif path.endswith("/logs"):
                status, log_output, _ = build_results[path.split("/")[2]]
                assert status != "succeeded", "a successful build must not need its logs"
                body = [{"output": log_output}]
            else:
                raise AssertionError(f"unexpected {method} {path}")
            return MagicMock(ok=True, json=MagicMock(return_value=body))

        def first_build() -> None:
            if first_build_shortage:
                raise coder.CapacityShortage(1)

        monkeypatch.setattr(coder.requests, "request", fake_request)
        monkeypatch.setattr(
            coder,
            "_run",
            lambda args, **kw: subprocess.CompletedProcess(
                args, 0, '[{"url": "https://coder.example.com"}]' if "whoami" in args else "token\n", ""
            ),
        )
        monkeypatch.setattr(
            coder,
            "get_workspace",
            lambda name: {"id": "ws-1", "latest_build": {"id": "b-failed", "template_version_id": "tv-1"}},
        )

        if exits:
            with pytest.raises(SystemExit):
                coder.run_with_capacity_fallback("devbox-test-user", first_build)
        else:
            coder.run_with_capacity_fallback("devbox-test-user", first_build)

        assert starts == expected_starts

    @pytest.mark.parametrize(
        "transient",
        [coder.requests.ConnectionError("reset"), MagicMock(ok=False, status_code=503)],
        ids=["connection-error", "http-503"],
    )
    def test_build_wait_polls_again_after_a_transient_failure(
        self, monkeypatch: pytest.MonkeyPatch, transient: object
    ) -> None:
        polls = iter(
            [transient, MagicMock(ok=True, status_code=200, json=lambda: {"id": "b-1", "job": {"status": "succeeded"}})]
        )

        def fake_request(method: str, url: str, **kwargs: Any) -> object:
            if method == "POST":
                return MagicMock(ok=True, json=lambda: {"id": "b-1", "job": {"status": "running"}})
            reply = next(polls)
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr(coder.requests, "request", fake_request)
        monkeypatch.setattr(coder, "BUILD_POLL_INTERVAL", 0)
        monkeypatch.setattr(coder._CoderApi, "__init__", lambda self: None)
        api = coder._CoderApi()
        api._base_url, api._headers = "https://coder.example.com/api/v2", {}

        assert api.start_on_instance_type("ws-1", "m7g.4xlarge").job_status == "succeeded"

    @pytest.mark.parametrize(
        "env_token, expected", [("env-token", "env-token"), (None, "stored-token")], ids=["env", "stored-login"]
    )
    def test_api_authenticates_with_the_token_the_cli_uses(
        self, monkeypatch: pytest.MonkeyPatch, env_token: str | None, expected: str
    ) -> None:
        if env_token is None:
            monkeypatch.delenv("CODER_SESSION_TOKEN", raising=False)
        else:
            monkeypatch.setenv("CODER_SESSION_TOKEN", env_token)
        monkeypatch.setattr(
            coder,
            "_run",
            lambda args, **kw: subprocess.CompletedProcess(
                args, 0, '[{"url": "https://coder.example.com"}]' if "whoami" in args else "stored-token\n", ""
            ),
        )
        request = MagicMock(return_value=MagicMock(ok=True, json=MagicMock(return_value=[])))
        monkeypatch.setattr(coder.requests, "request", request)

        coder._CoderApi().instance_type("b-1")

        assert request.call_args.kwargs["headers"] == {"Coder-Session-Token": expected}


class TestTemplatePresetResolution:
    """Test the runtime preset resolution that suppresses coder's picker."""

    @pytest.mark.parametrize(
        "rc, stdout, stderr, expected, warning_expected",
        [
            (0, '[{"name": "Default (warm)"}, {"name": "Cold"}]', "", ["Default (warm)", "Cold"], False),
            (1, "", "auth: token expired", [], True),
            (1, "", "", [], True),
            (0, '{"error": "no presets"}', "", [], False),
            (0, "not json", "", [], False),
            (0, '[{"name": "Default (warm)"}, {"description": "no-name"}]', "", ["Default (warm)"], False),
        ],
        ids=[
            "happy",
            "non-zero-exit-with-stderr",
            "non-zero-exit-bare",
            "non-list-json",
            "invalid-json",
            "skip-nameless",
        ],
    )
    def test_list_template_presets_parses_coder_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        rc: int,
        stdout: str,
        stderr: str,
        expected: list[str],
        warning_expected: bool,
    ) -> None:
        def fake_run(args: list[str], *, capture_output: bool = False) -> subprocess.CompletedProcess[str]:
            assert args[:4] == ["coder", "templates", "presets", "list"]
            return subprocess.CompletedProcess(args, rc, stdout, stderr)

        monkeypatch.setattr(coder, "_run", fake_run)

        assert coder._list_template_presets(coder.DEFAULT_TEMPLATE) == expected
        output = capsys.readouterr().out
        if warning_expected:
            assert "Warning: failed to list presets" in output
            if stderr:
                assert stderr in output
        else:
            assert "Warning" not in output

    @pytest.mark.parametrize(
        "requested, presets, expected, warning_expected",
        [
            ("Default (warm)", ["Default (warm)", "Cold"], "Default (warm)", False),
            ("none", ["Default (warm)"], "none", False),
            ("Default (warm)", ["Cold only"], "none", True),
            ("Default (warm)", [], "none", False),
            ("Missing", ["Default (warm)"], "none", True),
        ],
        ids=["match", "explicit-none", "default-missing", "no-presets", "user-supplied-missing"],
    )
    def test_resolve_template_preset(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        requested: str,
        presets: list[str],
        expected: str,
        warning_expected: bool,
    ) -> None:
        monkeypatch.setattr(coder, "_list_template_presets", lambda template: list(presets))

        result = coder.resolve_template_preset("posthog-linux", requested)

        assert result == expected
        output = capsys.readouterr().out
        if warning_expected:
            assert "Warning" in output
        else:
            assert "Warning" not in output


def _running_build(agent: dict[str, str]) -> dict[str, object]:
    return {"status": "running", "resources": [{"agents": [agent]}]}


class TestWaitForAgentReady:
    @pytest.mark.parametrize(
        "builds, expected",
        [
            ([_running_build({"lifecycle_state": "starting"}), _running_build({"lifecycle_state": "ready"})], "ready"),
            (
                [_running_build({"lifecycle_state": "starting"}), _running_build({"lifecycle_state": "start_error"})],
                "start_error",
            ),
            (
                [_running_build({"lifecycle_state": "created"}), _running_build({"lifecycle_state": "start_timeout"})],
                "start_timeout",
            ),
            ([_running_build({"lifecycle_state": "starting"}), {"status": "stopped", "resources": []}], "stopped"),
            ([{"status": "failed", "resources": []}], "build_failed"),
            ([_running_build({"lifecycle_state": "created", "status": "timeout"})], "agent_timeout"),
            ([_running_build({"lifecycle_state": "starting"}), None], "unavailable"),
            ([_running_build({"lifecycle_state": "starting"})] * 10, "wait_timeout"),
        ],
        ids=[
            "ready",
            "script-failed",
            "script-timed-out",
            "stopped",
            "build-failed",
            "agent-never-connected",
            "box-gone",
            "never-ready",
        ],
    )
    def test_returns_when_startup_scripts_settle(
        self, monkeypatch: pytest.MonkeyPatch, builds: list[dict[str, object] | None], expected: str
    ) -> None:
        polls = iter(builds)
        clock = iter(range(0, 1000, 5))

        def list_workspaces(*, timeout: float | None = None) -> list[dict[str, object]]:
            build = next(polls)
            return [] if build is None else [{"name": "devbox-test-user", "latest_build": build}]

        monkeypatch.setattr(coder, "_list_workspaces", list_workspaces)
        monkeypatch.setattr(coder.time, "monotonic", lambda: next(clock))
        monkeypatch.setattr(coder.time, "sleep", lambda seconds: None)

        assert coder.wait_for_agent_ready("devbox-test-user", timeout=50) == expected


class TestResolveWorkspaceName:
    """Test the CLI workspace resolution logic."""

    def test_explicit_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
        # Own-label resolution fetches the workspace list to allow cross-region
        # fallback, so `workspaces` comes back populated even when the target
        # isn't found.
        name, workspaces = devbox_cli.resolve_workspace_name("api")
        assert name == "devbox-test-user-api"
        assert workspaces == []

    def test_explicit_shared_label_skips_workspace_fetch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Shared targets (`@user[/label]`) skip the own-workspace list call."""
        calls: list[str] = []
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: calls.append("listed") or [])
        name, workspaces = devbox_cli.resolve_workspace_name("@alice/api")
        assert name == "devbox-alice-api"
        assert workspaces is None
        assert calls == []

    def test_own_label_falls_back_to_cross_region_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """If preferred-region name doesn't exist, find a workspace with the same label in another region."""
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "_preferred_region", lambda: "eu-central-1")
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [{"name": "devbox-test-user-api"}],  # us-region workspace, no -eu suffix
        )
        name, workspaces = devbox_cli.resolve_workspace_name("api")
        # Preferred-region name would be `devbox-test-user-api-eu`; fallback finds the us workspace.
        assert name == "devbox-test-user-api"
        assert workspaces == [{"name": "devbox-test-user-api"}]

    def test_multiple_workspaces_falls_back_to_other_region_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With no default in the preferred region, the other region's default wins over failing."""
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "_preferred_region", lambda: "eu-central-1")
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [{"name": "devbox-test-user"}, {"name": "devbox-test-user-api"}],
        )
        name, _ = devbox_cli.resolve_workspace_name(None)
        assert name == "devbox-test-user"

    @pytest.mark.parametrize("name", ["devbox-test-user-eu", "devbox-test-user-api-eu"])
    def test_exact_workspace_name_resolves_before_label_validation(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [{"name": name}])

        assert devbox_cli.resolve_workspace_name(name)[0] == name

    def test_own_label_prefers_preferred_region_when_both_exist(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "_preferred_region", lambda: "eu-central-1")
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [{"name": "devbox-test-user-api"}, {"name": "devbox-test-user-api-eu"}],
        )
        name, _ = devbox_cli.resolve_workspace_name("api")
        assert name == "devbox-test-user-api-eu"

    def test_preferred_region_falls_back_when_saved_value_unknown(
        self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path
    ) -> None:
        # Simulate a hand-edited config with a region that's no longer in REGIONS.
        devbox_config_path.write_text(json.dumps({"region": "ap-southeast-2"}))
        assert devbox_cli._preferred_region() == coder.DEFAULT_REGION

    def test_no_workspaces_returns_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli, "get_workspace_name", lambda label=None, region=coder.DEFAULT_REGION: "devbox-test-user"
        )
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
        name, workspaces = devbox_cli.resolve_workspace_name(None)
        assert name == "devbox-test-user"
        assert workspaces == []

    def test_single_workspace_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [{"name": "devbox-test-user-api"}])
        name, workspaces = devbox_cli.resolve_workspace_name(None)
        assert name == "devbox-test-user-api"
        assert len(workspaces) == 1

    def test_multiple_workspaces_prefers_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli, "get_workspace_name", lambda label=None, region=coder.DEFAULT_REGION: "devbox-test-user"
        )
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [{"name": "devbox-test-user"}, {"name": "devbox-test-user-api"}],
        )
        name, workspaces = devbox_cli.resolve_workspace_name(None)
        assert name == "devbox-test-user"
        assert len(workspaces) == 2

    def test_multiple_workspaces_no_default_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli, "get_workspace_name", lambda label=None, region=coder.DEFAULT_REGION: "devbox-test-user"
        )
        monkeypatch.setattr(
            devbox_cli, "extract_workspace_label", lambda name: name.split("-", 2)[-1] if name.count("-") > 1 else None
        )
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [{"name": "devbox-test-user-api"}, {"name": "devbox-test-user-web"}],
        )
        with pytest.raises(SystemExit):
            devbox_cli.resolve_workspace_name(None)

    @pytest.fixture
    def worktree_with_box(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "_preferred_region", lambda: "us-east-1")
        workspaces = [
            {
                "name": name,
                "id": f"id-{name}",
                "template_name": coder.DEFAULT_TEMPLATE,
                "latest_build": {"status": "running"},
            }
            for name in ("devbox-test-user", "devbox-test-user-feat", "devbox-test-user-api")
        ]
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: workspaces)
        monkeypatch.setattr(devbox_cli, "fetch_user_workspaces", lambda: workspaces)
        root = tmp_path / "wt"
        (root / "frontend").mkdir(parents=True)
        (root / ".git").write_text("gitdir: elsewhere\n")
        nested = root / ".claude" / "worktrees" / "agent-1"
        nested.mkdir(parents=True)
        (nested / ".git").write_text("gitdir: elsewhere\n")
        devbox_config.record_worktree_box(
            root,
            devbox_config.WorktreeBoxRecord(
                workspace="devbox-test-user-feat", git_dir="admin", workspace_id="id-devbox-test-user-feat"
            ),
        )
        return root

    @pytest.mark.parametrize(
        "cwd, workspace, record, expected",
        [
            pytest.param("wt/frontend", None, None, "devbox-test-user-feat", id="worktree-subdirectory"),
            pytest.param("wt", "api", None, "devbox-test-user-api", id="explicit-label-wins"),
            pytest.param("wt", "@alice", None, "devbox-alice", id="shared-target-wins"),
            pytest.param("wt", "@test-user", None, "devbox-test-user", id="own-username-targets-the-default-box"),
            pytest.param(".", None, None, "devbox-test-user", id="outside-registered-worktree"),
            pytest.param(
                "wt/.claude/worktrees/agent-1", None, None, "devbox-test-user", id="nested-unregistered-worktree"
            ),
            pytest.param(
                "wt",
                None,
                {"workspace": "wt-feat", "provider": "hogland"},
                "devbox-test-user",
                id="hogland-box-is-not-a-coder-workspace",
            ),
            pytest.param("wt", None, {"workspace": "devbox-test-user-gone"}, None, id="registered-box-is-gone"),
            pytest.param(
                "wt",
                None,
                {"workspace": "devbox-test-user-feat", "workspace_id": "id-of-a-deleted-box"},
                None,
                id="another-box-recreated-under-the-name",
            ),
            pytest.param(
                "wt",
                None,
                {
                    "workspace": "devbox-test-user-feat",
                    "workspace_id": "id-devbox-test-user-feat",
                    "worktree_id": "id-of-a-worktree-moved-away",
                },
                "devbox-test-user",
                id="new-checkout-at-a-moved-worktrees-path",
            ),
        ],
    )
    def test_default_target_is_the_box_of_the_current_worktree(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        worktree_with_box: Path,
        cwd: str,
        workspace: str | None,
        record: dict[str, str] | None,
        expected: str | None,
    ) -> None:
        if record is not None:
            devbox_config.record_worktree_box(
                worktree_with_box, devbox_config.WorktreeBoxRecord(git_dir="admin", **record)
            )
        monkeypatch.chdir(tmp_path / cwd)

        if expected is None:
            with pytest.raises(SystemExit):
                devbox_cli.resolve_workspace_name(workspace)
            return
        assert devbox_cli.resolve_workspace_name(workspace)[0] == expected
        captured = capsys.readouterr()
        picked_by_worktree = workspace is None and expected == "devbox-test-user-feat"
        notice = "Using this worktree's devbox 'devbox-test-user-feat'. Pass `-n @test-user` for your default box."
        assert (notice in captured.err) is picked_by_worktree
        assert "Using this worktree's devbox" not in captured.out

    def test_own_username_never_selects_a_labeled_box(
        self, monkeypatch: pytest.MonkeyPatch, worktree_with_box: Path
    ) -> None:
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [{"name": "devbox-test-user-feat"}])

        assert devbox_cli.resolve_workspace_name("@test-user")[0] == "devbox-test-user"

    @pytest.mark.parametrize(
        "args, deleted, expected",
        [
            pytest.param(
                ["devbox:status", "@test-user"],
                "devbox-test-user",
                "Run 'hogli devbox:start @test-user' to create one.",
                id="status",
            ),
            pytest.param(
                ["devbox:cleanup:disk", "@test-user"],
                "devbox-test-user",
                "Run 'hogli devbox:start @test-user' to create one.",
                id="command-that-needs-the-box",
            ),
            pytest.param(
                ["devbox:status", "feat"],
                "devbox-test-user-feat",
                "Run `hogli devbox:worktree` to create it again.",
                id="the-worktrees-own-box",
            ),
        ],
    )
    def test_missing_box_hint_names_the_command_that_creates_it(
        self, monkeypatch: pytest.MonkeyPatch, worktree_with_box: Path, args: list[str], deleted: str, expected: str
    ) -> None:
        workspaces = devbox_cli.list_user_workspaces()
        workspaces[:] = [ws for ws in workspaces if ws["name"] != deleted]
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.chdir(worktree_with_box)

        result = runner.invoke(cli, args)

        assert expected in result.output, result.output

    @pytest.mark.parametrize(
        "args, expected",
        [
            pytest.param([], "Run `hogli devbox:update` to apply it.", id="the-worktrees-eu-box-needs-no-target"),
            pytest.param(["api"], "Run `hogli devbox:update api` to apply it.", id="another-labeled-box"),
            pytest.param(["@test-user"], "Run `hogli devbox:update @test-user` to apply it.", id="the-default-box"),
        ],
    )
    def test_printed_commands_target_the_box_they_describe(
        self, monkeypatch: pytest.MonkeyPatch, worktree_with_box: Path, args: list[str], expected: str
    ) -> None:
        workspaces = devbox_cli.list_user_workspaces()
        workspaces.append(
            {"name": "devbox-test-user-feat-eu", "id": "id-feat-eu", "template_name": coder.DEFAULT_TEMPLATE}
        )
        for workspace in workspaces:
            workspace.update(latest_build={"status": "stopped"}, outdated=True)
        devbox_config.record_worktree_box(
            worktree_with_box,
            devbox_config.WorktreeBoxRecord(
                workspace="devbox-test-user-feat-eu", git_dir="admin", workspace_id="id-feat-eu"
            ),
        )
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "_render_sync_status", lambda name: "not configured")
        monkeypatch.chdir(worktree_with_box)

        result = runner.invoke(cli, ["devbox:status", *args])

        assert expected in result.output, result.output

    def test_moved_worktree_keeps_its_box(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree_with_box: Path
    ) -> None:
        admin = tmp_path / "admin"
        admin.mkdir()
        moved = tmp_path / "moved"
        moved.mkdir()
        (moved / ".git").write_text(f"gitdir: {admin}\n")
        devbox_config.record_worktree_box(
            worktree_with_box,
            devbox_config.WorktreeBoxRecord(
                workspace="devbox-test-user-feat",
                git_dir=str(admin),
                workspace_id="id-devbox-test-user-feat",
                worktree_id=devbox_config.ensure_worktree_id(admin),
            ),
        )
        monkeypatch.chdir(moved)

        assert devbox_cli.resolve_workspace_name(None)[0] == "devbox-test-user-feat"

    def test_listing_failure_in_a_worktree_stops_instead_of_retargeting(
        self, monkeypatch: pytest.MonkeyPatch, worktree_with_box: Path
    ) -> None:
        monkeypatch.setattr(devbox_cli, "fetch_user_workspaces", lambda: None)
        monkeypatch.chdir(worktree_with_box)

        with pytest.raises(SystemExit):
            devbox_cli.resolve_workspace_name(None)

    @pytest.mark.parametrize(
        "args, expected",
        [
            pytest.param(
                ["devbox:sync", "@test-user", "--status"], "hogli-workspace=devbox-test-user", id="sync-status"
            ),
            pytest.param(["devbox:cleanup:disk", "@test-user"], "devbox-test-user", id="cleanup-disk"),
            pytest.param(["devbox:cleanup:disk"], "devbox-test-user-feat", id="cleanup-disk-picks-the-worktrees-box"),
            pytest.param(["devbox:cleanup:disk", "@alice"], None, id="cleanup-disk-refuses-another-user"),
        ],
    )
    def test_own_username_runs_guarded_commands_on_the_default_box(
        self, monkeypatch: pytest.MonkeyPatch, worktree_with_box: Path, args: list[str], expected: str | None
    ) -> None:
        targets: list[str] = []

        def list_sessions(label_selector: str) -> list[dict[str, Any]]:
            targets.append(label_selector)
            return []

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "coder_ssh_alias_configured", lambda name: True)
        monkeypatch.setattr(devbox_cli, "exec_replace", lambda name, command, **kwargs: targets.append(name))
        monkeypatch.setattr(devbox_sync.mutagen, "sync_list", list_sessions)
        monkeypatch.delenv("CODER_WORKSPACE_NAME", raising=False)
        monkeypatch.chdir(worktree_with_box)

        result = runner.invoke(cli, args)

        if expected is None:
            assert result.exit_code != 0
            assert targets == []
        else:
            assert result.exit_code == 0, result.output
            assert targets == [expected]

    @pytest.mark.parametrize(
        "status, expected",
        [
            pytest.param("running", "Clone 'devbox-test-user' -> 'devbox-test-user-copy'.", id="running"),
            pytest.param("stopped", "`hogli devbox:start @test-user`", id="stopped-source-hint"),
        ],
    )
    def test_clone_from_a_worktree_copies_the_default_box(
        self, monkeypatch: pytest.MonkeyPatch, worktree_with_box: Path, status: str, expected: str
    ) -> None:
        devbox_cli.list_user_workspaces()[0]["latest_build"]["status"] = status
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.chdir(worktree_with_box)

        result = runner.invoke(cli, ["devbox:clone", "--as", "copy"], input="n\n")

        assert expected in result.output, result.output


class TestDevboxCommands:
    """Test the Click command contract for devbox commands."""

    def test_devbox_help_lists_setup_and_runtime_commands(self) -> None:
        result = runner.invoke(cli, ["--help"])

        assert result.exit_code == 0
        assert "devbox:setup" in result.output
        assert "devbox:open" in result.output
        assert "devbox:logs" in result.output

    def test_plain_devbox_command_lists_available_workspace_commands(self) -> None:
        result = runner.invoke(cli, ["devbox"])

        assert result.exit_code == 0
        assert "hogli devbox:setup" in result.output
        assert "hogli devbox:start" in result.output
        assert "hogli devbox:list" in result.output
        assert "hogli devbox:restart" in result.output
        assert "hogli devbox:update" in result.output
        assert "hogli devbox:destroy" in result.output

    def test_devbox_setup_runs_explicit_setup_steps(
        self, monkeypatch: pytest.MonkeyPatch, stub_mutagen_setup: None
    ) -> None:
        calls: list[str] = []

        monkeypatch.setattr(devbox_cli, "ensure_coder_reachable", lambda setup_hint="": calls.append("reachable"))
        monkeypatch.setattr(devbox_cli, "ensure_coder_installed", lambda **kw: calls.append("install"))
        monkeypatch.setattr(devbox_cli, "ensure_coder_authenticated", lambda: calls.append("login"))
        monkeypatch.setattr(devbox_cli, "list_user_secrets", lambda: [])
        monkeypatch.setattr(
            devbox_cli,
            "maybe_configure_ssh",
            lambda configure_ssh, **kw: calls.append(f"ssh:{configure_ssh}"),
        )
        monkeypatch.setattr(
            devbox_cli,
            "maybe_configure_git_identity",
            lambda configure_git_identity: calls.append(f"git:{configure_git_identity}"),
        )
        monkeypatch.setattr(
            devbox_cli,
            "maybe_configure_git_signing",
            lambda configure_git_signing, **kw: calls.append(f"signing:{configure_git_signing}"),
        )
        monkeypatch.setattr(
            devbox_cli,
            "maybe_configure_region",
            lambda configure_region: calls.append(f"region:{configure_region}"),
        )
        monkeypatch.setattr(
            devbox_cli,
            "maybe_configure_dotfiles",
            lambda configure_dotfiles: calls.append(f"dotfiles:{configure_dotfiles}"),
        )
        monkeypatch.setattr(
            devbox_cli,
            "maybe_configure_claude",
            lambda configure_claude, **kw: calls.append(f"claude:{configure_claude}"),
        )
        monkeypatch.setattr(devbox_cli, "print_setup_summary", lambda: calls.append("summary"))

        result = runner.invoke(
            cli,
            [
                "devbox:setup",
                "--skip-configure-ssh",
                "--skip-configure-git-identity",
                "--skip-configure-git-signing",
                "--skip-configure-region",
                "--skip-configure-dotfiles",
                "--skip-configure-claude",
            ],
        )

        assert result.exit_code == 0
        assert calls == [
            "reachable",
            "install",
            "login",
            "ssh:False",
            "git:False",
            "signing:False",
            "region:False",
            "dotfiles:False",
            "claude:False",
            "summary",
        ]

    def test_devbox_setup_threads_resolved_identity_agent_into_ssh_config(
        self, monkeypatch: pytest.MonkeyPatch, stub_mutagen_setup: None
    ) -> None:
        captured: dict[str, object] = {}

        monkeypatch.setattr(devbox_cli, "ensure_coder_reachable", lambda setup_hint="": None)
        monkeypatch.setattr(devbox_cli, "ensure_coder_installed", lambda **kw: None)
        monkeypatch.setattr(devbox_cli, "ensure_coder_authenticated", lambda: None)
        monkeypatch.setattr(devbox_cli, "_resolve_local_identity_agent_for_coder", lambda: "/tmp/resolved.sock")
        monkeypatch.setattr(devbox_cli, "list_user_secrets", lambda: [])
        monkeypatch.setattr(devbox_cli, "maybe_configure_git_identity", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_git_signing", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_region", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_dotfiles", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_claude", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "print_setup_summary", lambda: None)
        monkeypatch.setattr(
            devbox_cli,
            "maybe_configure_ssh",
            lambda *, configure_ssh, identity_agent_socket=None, **_: captured.update(
                {"identity_agent_socket": identity_agent_socket}
            ),
        )

        result = runner.invoke(cli, ["devbox:setup", "--skip-configure-git-identity"])

        assert result.exit_code == 0
        assert captured == {"identity_agent_socket": "/tmp/resolved.sock"}

    def test_devbox_setup_uses_coder_profile_as_prompt_defaults(
        self,
        monkeypatch: pytest.MonkeyPatch,
        devbox_config_path: Path,
        stub_mutagen_setup: None,
    ) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_coder_reachable", lambda setup_hint="": None)
        monkeypatch.setattr(devbox_cli, "ensure_coder_installed", lambda **kw: None)
        monkeypatch.setattr(devbox_cli, "ensure_coder_authenticated", lambda: None)
        monkeypatch.setattr(devbox_cli, "_resolve_local_identity_agent_for_coder", lambda: None)
        monkeypatch.setattr(devbox_cli, "list_user_secrets", lambda: [])
        monkeypatch.setattr(devbox_cli, "maybe_configure_ssh", lambda configure_ssh, **kw: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_git_signing", lambda configure_git_signing, **kw: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_region", lambda configure_region: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_dotfiles", lambda configure_dotfiles: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_claude", lambda configure_claude, **kw: None)
        monkeypatch.setattr(devbox_cli, "print_setup_summary", lambda: None)
        monkeypatch.setattr(devbox_cli, "get_default_git_identity", lambda: ("Coder User", "coder@example.com"))

        # No Y/n gate -- prompts shown directly with coder profile defaults
        result = runner.invoke(
            cli,
            ["devbox:setup", "--skip-configure-ssh"],
            input="\n\n",
        )

        assert result.exit_code == 0
        assert "Saved Git identity for new workspaces: Coder User <coder@example.com>" in result.output
        assert json.loads(devbox_config_path.read_text()) == {
            "git_name": "Coder User",
            "git_email": "coder@example.com",
        }

    def test_devbox_setup_renders_compact_status_for_saved_settings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        devbox_config_path: Path,
        stub_mutagen_setup: None,
    ) -> None:
        devbox_config_path.write_text(json.dumps({"git_name": "Existing User", "git_email": "existing@example.com"}))

        monkeypatch.setattr(devbox_cli, "ensure_coder_reachable", lambda setup_hint="": None)
        monkeypatch.setattr(devbox_cli, "ensure_coder_installed", lambda **kw: None)
        monkeypatch.setattr(devbox_cli, "ensure_coder_authenticated", lambda: None)
        monkeypatch.setattr(devbox_cli, "_resolve_local_identity_agent_for_coder", lambda: None)
        monkeypatch.setattr(devbox_cli, "list_user_secrets", lambda: [])
        monkeypatch.setattr(devbox_cli, "maybe_configure_ssh", lambda configure_ssh, **kw: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_git_signing", lambda configure_git_signing, **kw: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_region", lambda configure_region: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_dotfiles", lambda configure_dotfiles: None)
        monkeypatch.setattr(devbox_cli, "maybe_configure_claude", lambda configure_claude, **kw: None)
        monkeypatch.setattr(devbox_cli, "print_setup_summary", lambda: None)

        result = runner.invoke(cli, ["devbox:setup", "--skip-configure-ssh"])

        assert result.exit_code == 0
        assert "Currently configured:" in result.output
        assert "Git identity" in result.output
        assert "Existing User <existing@example.com>" in result.output

    def test_devbox_start_creates_workspace_with_default_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_cli, "load_config", lambda: {})
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start"])

        assert result.exit_code == 0
        assert captured == {
            "name": "devbox-test-user",
            "disk_size": "None",
            "git_name": None,
            "git_email": None,
            "dotfiles_uri": None,
            "region": coder.DEFAULT_REGION,
            "template": coder.DEFAULT_TEMPLATE,
            "preset": coder.DEFAULT_PRESET,
            "start_app": "None",
        }

    def test_devbox_start_forwards_larger_disk_size(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_cli, "load_config", lambda: {})
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start", "--disk", "200"])

        assert result.exit_code == 0, result.output
        assert captured["disk_size"] == "200"

    def test_devbox_start_with_name_creates_labeled_workspace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(
            devbox_cli,
            "resolve_workspace_name",
            lambda ws, **kw: (f"devbox-test-user-{ws}" if ws else "devbox-test-user", []),
        )
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: "api")
        monkeypatch.setattr(
            devbox_cli,
            "load_config",
            lambda: {
                "git_name": "PostHog Engineer",
                "git_email": "test-user@example.com",
                "dotfiles_uri": "https://github.com/user/dotfiles",
            },
        )
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start", "api"])

        assert result.exit_code == 0
        assert captured["name"] == "devbox-test-user-api"
        assert captured["git_name"] == "PostHog Engineer"
        assert captured["git_email"] == "test-user@example.com"
        assert captured["dotfiles_uri"] == "https://github.com/user/dotfiles"
        assert captured["region"] == coder.DEFAULT_REGION
        assert captured["template"] == coder.DEFAULT_TEMPLATE
        assert captured["preset"] == coder.DEFAULT_PRESET
        assert "devbox:ssh api" in result.output

    def test_devbox_start_forwards_template_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_cli, "load_config", lambda: {})
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start", "-t", "posthog-microvm"])

        assert result.exit_code == 0, result.output
        assert captured["template"] == "posthog-microvm"
        assert captured["preset"] == coder.DEFAULT_PRESET

    def test_devbox_start_forwards_preset_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_cli, "load_config", lambda: {})
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start", "--preset", "none"])

        assert result.exit_code == 0, result.output
        assert captured["preset"] == "none"

    def test_devbox_start_forwards_region_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
        monkeypatch.setattr(devbox_cli, "load_config", lambda: {})
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start", "--region", "eu-central-1"])

        assert result.exit_code == 0, result.output
        assert captured["region"] == "eu-central-1"
        assert "region=eu-central-1" in result.output

    @pytest.mark.parametrize(
        "flag, expected",
        [("--start-app", "True"), ("--no-start-app", "False")],
        ids=["enable", "disable"],
    )
    def test_devbox_start_forwards_start_app_flag(
        self, monkeypatch: pytest.MonkeyPatch, flag: str, expected: str
    ) -> None:
        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_cli, "load_config", lambda: {})
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start", flag])

        assert result.exit_code == 0, result.output
        assert captured["start_app"] == expected

    def test_devbox_start_rejects_unknown_region(self) -> None:
        # click.Choice rejects the value during option parsing, before the
        # command body runs, so no runtime collaborators need stubbing.
        result = runner.invoke(cli, ["devbox:start", "--region", "ap-southeast-2"])

        assert result.exit_code != 0
        assert "ap-southeast-2" in result.output

    def test_devbox_start_defaults_to_saved_region(
        self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path
    ) -> None:
        """When no --region is given, devbox:start should honor the saved preference."""
        devbox_config.save_region("eu-central-1")

        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        # Real resolve_workspace_name so the -eu suffix gets applied.
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start"])

        assert result.exit_code == 0, result.output
        assert captured["region"] == "eu-central-1"
        assert captured["name"] == "devbox-test-user-eu"
        assert "region=eu-central-1" in result.output

    def test_devbox_start_explicit_region_overrides_saved_preference(
        self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path
    ) -> None:
        """An explicit --region flag should win over the saved preference for both region and name."""
        devbox_config.save_region("us-east-1")

        captured: dict[str, str | None] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start", "--region", "eu-central-1"])

        assert result.exit_code == 0, result.output
        assert captured["region"] == "eu-central-1"
        assert captured["name"] == "devbox-test-user-eu"

    @pytest.mark.parametrize(
        "saved_region, boxes, expected_resumed, expected_hint",
        [
            (None, ["devbox-test-user"], "devbox-test-user", None),
            (None, ["devbox-test-user-eu"], "devbox-test-user-eu", None),
            (
                "eu-central-1",
                ["devbox-test-user"],
                "devbox-test-user",
                "hogli devbox:start --region eu-central-1",
            ),
            (
                "eu-central-1",
                ["devbox-test-user", "devbox-test-user-api"],
                "devbox-test-user",
                "hogli devbox:start --region eu-central-1",
            ),
        ],
        ids=["matching-region", "other-region-no-pref", "other-region-with-pref", "multi-box-other-region-default"],
    )
    def test_devbox_start_bare_resumes_existing_box(
        self,
        monkeypatch: pytest.MonkeyPatch,
        devbox_config_path: Path,
        saved_region: str | None,
        boxes: list[str],
        expected_resumed: str,
        expected_hint: str | None,
    ) -> None:
        """A bare start resumes the box the user has -- a saved pref alone never abandons it.

        When the resumed default is outside the saved pref, a hint says how to
        create one there explicitly; otherwise no hint is printed.
        """
        if saved_region is not None:
            devbox_config.save_region(saved_region)

        captured: dict[str, str | None] = {}
        resumed: list[str] = []

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [{"name": name, "latest_build": {"status": "stopped"}} for name in boxes],
        )
        monkeypatch.setattr(
            devbox_cli,
            "_start_existing_workspace",
            lambda name, ws, start_app=None, verbose=False, check_setup=False: resumed.append(name),
        )
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start"])

        assert result.exit_code == 0, result.output
        assert resumed == [expected_resumed]
        assert captured == {}
        if expected_hint is None:
            assert "--region" not in result.output
        else:
            assert expected_hint in result.output

    @pytest.mark.parametrize(
        "existing_boxes",
        [
            ["devbox-test-user"],
            ["devbox-test-user", "devbox-test-user-api"],
        ],
        ids=["single-box", "multiple-boxes"],
    )
    def test_devbox_start_explicit_region_creates_default_alongside_existing_boxes(
        self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path, existing_boxes: list[str]
    ) -> None:
        """`--region` targets that region's default directly, creating it even when other boxes exist."""
        captured: dict[str, str | None] = {}
        resumed: list[str] = []

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [{"name": name, "latest_build": {"status": "stopped"}} for name in existing_boxes],
        )
        monkeypatch.setattr(
            devbox_cli,
            "_start_existing_workspace",
            lambda name, ws, start_app=None, verbose=False, check_setup=False: resumed.append(name),
        )
        monkeypatch.setattr(devbox_cli, "create_workspace", _stub_create_workspace(captured))

        result = runner.invoke(cli, ["devbox:start", "--region", "eu-central-1"])

        assert result.exit_code == 0, result.output
        assert resumed == []
        assert captured["name"] == "devbox-test-user-eu"
        assert captured["region"] == "eu-central-1"

    def test_devbox_restart_calls_restart_workspace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(
            devbox_cli,
            "restart_workspace",
            lambda name, verbose=False: captured.update({"name": name, "verbose": verbose}),
        )

        result = runner.invoke(cli, ["devbox:restart"])

        assert result.exit_code == 0
        assert "Restarting" in result.output
        assert captured["name"] == "devbox-test-user"

    def test_devbox_update_applies_when_outdated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "outdated": True, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(
            devbox_cli,
            "update_workspace",
            lambda name, verbose=False: captured.update({"name": name}),
        )

        result = runner.invoke(cli, ["devbox:update"])

        assert result.exit_code == 0
        assert "Updating" in result.output
        assert captured["name"] == "devbox-test-user"

    def test_devbox_update_skips_when_up_to_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "outdated": False, "latest_build": {"status": "running"}},
        )

        result = runner.invoke(cli, ["devbox:update"])

        assert result.exit_code == 0
        assert "already up to date" in result.output

    def test_local_port_check_ignores_missing_ipv6_support(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ipv4_socket = MagicMock()
        ipv4_socket.__enter__.return_value = ipv4_socket

        ipv6_socket = MagicMock()
        ipv6_socket.__enter__.return_value = ipv6_socket
        ipv6_socket.bind.side_effect = OSError(errno.EAFNOSUPPORT, "Address family not supported")

        sockets = iter([ipv4_socket, ipv6_socket])
        monkeypatch.setattr(devbox_cli.socket, "socket", lambda *args, **kwargs: next(sockets))

        assert devbox_cli._local_port_is_available(8010) is True

    def test_devbox_status_shows_update_hint_when_outdated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"latest_build": {"status": "running", "resources": []}, "outdated": True},
        )
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)

        result = runner.invoke(cli, ["devbox:status"])

        assert result.exit_code == 0
        assert "devbox:update" in result.output

    @pytest.mark.parametrize(
        "status, resources, expected",
        [
            (
                "running",
                [{"metadata": [{"key": "region", "value": "eu-central-1"}]}],
                "Region:  eu-central-1",
            ),
            ("stopped", [], "Region:  unknown"),
        ],
        ids=["region-present", "region-absent"],
    )
    def test_devbox_status_shows_region(
        self, monkeypatch: pytest.MonkeyPatch, status: str, resources: list, expected: str
    ) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"latest_build": {"status": status, "resources": resources}},
        )
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)

        result = runner.invoke(cli, ["devbox:status"])

        assert result.exit_code == 0
        assert expected in result.output

    def test_devbox_list_shows_region_column(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [
                {
                    "name": "devbox-test-user",
                    "latest_build": {
                        "status": "running",
                        "resources": [{"metadata": [{"key": "region", "value": "eu-central-1"}]}],
                    },
                },
                {"name": "devbox-test-user-api", "latest_build": {"status": "stopped", "resources": []}},
            ],
        )
        monkeypatch.setattr(devbox_cli, "list_shared_workspaces", lambda: [])
        monkeypatch.setattr(devbox_cli, "get_shared_users", lambda name: [])
        monkeypatch.setattr(
            devbox_cli,
            "extract_workspace_label",
            lambda name: None if name == "devbox-test-user" else "api",
        )

        result = runner.invoke(cli, ["devbox:list"])

        assert result.exit_code == 0
        assert "REGION" in result.output
        assert "eu-central-1" in result.output
        # The box without region metadata renders the unknown placeholder.
        assert "unknown" in result.output

    @staticmethod
    def _forward(monkeypatch: pytest.MonkeyPatch, name: str, busy: set[int], args: list[str] | None = None) -> Any:
        captured: dict[str, int] = {}
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: (name, []))
        monkeypatch.setattr(devbox_cli, "_local_port_is_available", lambda port: port not in busy)
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(devbox_cli, "get_username", lambda: "test-user")
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(
            devbox_cli,
            "port_forward_replace",
            lambda name, local_port, remote_port: captured.update(
                {"local_port": local_port, "remote_port": remote_port}
            ),
        )
        result = runner.invoke(cli, ["devbox:forward", *(args or [])])
        result.captured = captured
        return result

    def test_devbox_forward_keeps_8010_for_the_default_box(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = self._forward(monkeypatch, "devbox-test-user", busy=set())

        assert result.exit_code == 0
        assert "Forwarding devbox-test-user:8010 -> localhost:8010" in result.output
        assert "Without forwarding, open https://app--devbox-test-user--test-user.coder.example.com" in result.output
        assert result.captured == {"local_port": 8010, "remote_port": 8010}

    @pytest.mark.parametrize("name", ["devbox-test-user", "devbox-test-user-feature-x"])
    def test_devbox_forward_picks_a_free_port_kept_per_box(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        busy = {8010}
        first = self._forward(monkeypatch, name, busy=busy)
        again = self._forward(monkeypatch, name, busy=busy)
        busy.add(first.captured["local_port"])
        bumped = self._forward(monkeypatch, name, busy=busy)

        assert first.exit_code == again.exit_code == bumped.exit_code == 0
        assert 18000 <= first.captured["local_port"] < 19000
        assert again.captured == first.captured
        assert bumped.captured["local_port"] not in busy

    def test_devbox_forward_gives_each_box_its_own_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ports = {
            self._forward(monkeypatch, f"devbox-test-user-{label}", busy=set()).captured["local_port"]
            for label in ("a", "b", "c")
        }

        assert len(ports) == 3

    def test_devbox_forward_fails_early_when_the_chosen_port_is_in_use(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = self._forward(monkeypatch, "devbox-test-user", busy={8010}, args=["--port", "8010"])

        assert result.exit_code == 1
        assert "Local port 8010 is already in use." in result.output
        assert "rerun without --port" in result.output
        assert result.captured == {}

    def test_devbox_forward_hides_the_app_url_for_a_shared_box(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = self._forward(monkeypatch, "devbox-other", busy=set(), args=["@other"])

        assert result.exit_code == 0
        assert "app--" not in result.output

    @pytest.mark.parametrize(
        "owner, expected",
        [
            ("test-user", "App:     https://app--devbox-test-user--test-user.coder.example.com (healthy)"),
            ("someone-else", None),
        ],
    )
    def test_devbox_status_shows_the_app_url_of_your_own_box(
        self, monkeypatch: pytest.MonkeyPatch, owner: str, expected: str | None
    ) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(coder, "get_coder_url", lambda: "https://coder.example.com")
        monkeypatch.setattr(devbox_cli, "get_username", lambda: "test-user")
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {
                "owner_name": owner,
                "latest_build": {
                    "status": "stopped",
                    "resources": [
                        {"agents": [{"status": "connected", "apps": [{"slug": "app", "health": "healthy"}]}]}
                    ],
                },
            },
        )

        result = runner.invoke(cli, ["devbox:status"])

        assert result.exit_code == 0
        if expected is None:
            assert "App:" not in result.output
        else:
            assert expected in result.output


class TestDevboxOpenHerdr:
    @pytest.fixture
    def herdr_calls(self, monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[list[str]]]:
        def install(
            machines: list[dict], spaces: list[dict], *, connecting_polls: int = 0, add_times_out: bool = False
        ) -> list[list[str]]:
            calls: list[list[str]] = []
            remaining = {"polls": connecting_polls}

            def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                if args[0] not in ("hc", "herdr-app"):
                    raise AssertionError(f"unexpected command: {args}")
                calls.append(args)
                stdout = "{}"
                if args[:3] == ["hc", "machine", "add"]:
                    if add_times_out:
                        raise subprocess.TimeoutExpired(args, 300)
                    machines.append({"name": args[5], "target": args[3]})
                elif args[:3] == ["hc", "machine", "ls"]:
                    state = "connecting" if remaining["polls"] > 0 else "connected"
                    remaining["polls"] = max(remaining["polls"] - 1, 0)
                    stdout = json.dumps({"machines": [{**m, "state": state} for m in machines]})
                elif args[:2] == ["herdr-app", "ls"]:
                    stdout = json.dumps({"spaces": spaces})
                elif args[:2] == ["herdr-app", "do"] and remaining["polls"] > 0:
                    return subprocess.CompletedProcess(args, 1, '{"error": "no machine"}', "")
                return subprocess.CompletedProcess(args, 0, stdout, "")

            monkeypatch.setattr(devbox_herdr.subprocess, "run", fake_run)
            monkeypatch.setattr(devbox_herdr.shutil, "which", lambda name: f"/usr/local/bin/{name}")
            monkeypatch.setattr(devbox_herdr, "_POLL_INTERVAL", 0)
            monkeypatch.setattr(devbox_herdr, "_WINDOW_SEES_MACHINE_TIMEOUT", 0)
            return calls

        return install

    @pytest.fixture
    def running_workspace(self, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
        def install(status: str) -> None:
            monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
            monkeypatch.setattr(coder, "get_username", lambda: "test-user")
            monkeypatch.setattr(
                devbox_cli,
                "resolve_workspace_name",
                lambda ws, **kw: (
                    "devbox-test-user",
                    [{"name": "devbox-test-user", "latest_build": {"status": status}}],
                ),
            )
            monkeypatch.setattr(devbox_cli, "coder_ssh_alias_configured", lambda name: True)
            monkeypatch.setattr(devbox_cli.mutagen, "sync_list", lambda **kw: [])

        return install

    def test_adds_the_machine_and_opens_a_space_in_the_repo(
        self, herdr_calls: Callable[..., list[list[str]]], running_workspace: Callable[[str], None]
    ) -> None:
        running_workspace("running")
        calls = herdr_calls(machines=[], spaces=[])

        result = runner.invoke(cli, ["devbox:open", "--herdr"])

        assert result.exit_code == 0, result.output
        assert [
            "hc",
            "machine",
            "add",
            "coder.devbox-test-user",
            "--name",
            "devbox-test-user",
            "--install",
            "--json",
        ] in calls
        space_new = next(call for call in calls if call[:3] == ["herdr-app", "do", "space.new"])
        assert json.loads(space_new[3]) == {
            "name": "devbox-test-user",
            "machine": "devbox-test-user",
            "folder": "/home/coder/posthog",
        }

    @pytest.mark.parametrize(
        "target", ["coder.devbox-test-user", "devbox-test-user.coder"], ids=["alias-prefix", "hostname-suffix"]
    )
    def test_reuses_the_machine_and_space_already_in_herdr_once_it_reconnects(
        self, herdr_calls: Callable[..., list[list[str]]], running_workspace: Callable[[str], None], target: str
    ) -> None:
        running_workspace("running")
        calls = herdr_calls(
            machines=[{"name": "box", "target": target}],
            spaces=[{"id": "box/sp1", "machine": "box"}, {"id": "sp2", "machine": None}],
            connecting_polls=2,
        )

        result = runner.invoke(cli, ["devbox:open", "--herdr"])

        assert result.exit_code == 0, result.output
        assert not any(call[:3] == ["hc", "machine", "add"] for call in calls)
        assert not any(call[:3] == ["herdr-app", "do", "space.new"] for call in calls)
        assert ["herdr-app", "do", "space.select", json.dumps({"id": "box/sp1"})] in calls

    def test_stopped_devbox_points_at_devbox_start(
        self, herdr_calls: Callable[..., list[list[str]]], running_workspace: Callable[[str], None]
    ) -> None:
        running_workspace("stopped")
        calls = herdr_calls(machines=[], spaces=[])

        result = runner.invoke(cli, ["devbox:open", "--herdr"])

        assert result.exit_code == 1
        assert "Devbox 'devbox-test-user' is stopped. Start it with `hogli devbox:start`" in result.output
        assert calls == []

    @pytest.mark.parametrize(
        ("registered_worktree", "expected_warning"),
        [
            (None, "Sync is active for 'devbox-test-user'"),
            ("/work/posthog-feature", "'devbox-test-user' mirrors the worktree at /work/posthog-feature"),
        ],
        ids=["standalone-box", "worktree-box"],
    )
    def test_sync_warning_points_a_worktree_box_at_its_worktree(
        self,
        monkeypatch: pytest.MonkeyPatch,
        herdr_calls: Callable[..., list[list[str]]],
        running_workspace: Callable[[str], None],
        registered_worktree: str | None,
        expected_warning: str,
    ) -> None:
        running_workspace("running")
        herdr_calls(machines=[], spaces=[])
        monkeypatch.setattr(devbox_cli.mutagen, "sync_list", lambda **kw: [{"name": "ph-x"}])
        registry = (
            {}
            if registered_worktree is None
            else {registered_worktree: devbox_config.WorktreeBoxRecord(workspace="devbox-test-user", git_dir="admin")}
        )
        monkeypatch.setattr(devbox_cli, "load_worktree_boxes", lambda: registry)

        result = runner.invoke(cli, ["devbox:open", "--herdr"])

        assert result.exit_code == 0, result.output
        assert expected_warning in result.output

    def test_forgetting_a_deleted_box_removes_only_its_own_machine(
        self, herdr_calls: Callable[..., list[list[str]]]
    ) -> None:
        calls = herdr_calls(
            machines=[
                {"name": "renamed-by-user", "target": "coder.devbox-test-user"},
                {"name": "added-by-hand", "target": "devbox-test-user.coder"},
                {"name": "devbox-test-user-other", "target": "coder.devbox-test-user-other"},
            ],
            spaces=[],
        )

        _REAL_FORGET_HERDR_MACHINE("devbox-test-user")

        assert [call for call in calls if call[:3] == ["hc", "machine", "rm"]] == [
            ["hc", "machine", "rm", "renamed-by-user"],
            ["hc", "machine", "rm", "added-by-hand"],
        ]

    @pytest.mark.parametrize(
        "failure",
        [
            subprocess.CompletedProcess(["hc"], 1, "", "daemon not running"),
            subprocess.TimeoutExpired(["hc"], 30),
            OSError("bad interpreter"),
        ],
        ids=["exits-nonzero", "times-out", "cannot-start"],
    )
    def test_forgetting_warns_when_herdr_machines_cannot_be_listed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        failure: subprocess.CompletedProcess[str] | Exception,
    ) -> None:
        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if isinstance(failure, Exception):
                raise failure
            return failure

        monkeypatch.setattr(devbox_herdr.subprocess, "run", fake_run)
        monkeypatch.setattr(devbox_herdr.shutil, "which", lambda name: f"/usr/local/bin/{name}")

        _REAL_FORGET_HERDR_MACHINE("devbox-test-user")

        assert "could not list Herdr machines to remove 'devbox-test-user'" in capsys.readouterr().out

    def test_a_timed_out_hc_call_fails_with_a_message(
        self, herdr_calls: Callable[..., list[list[str]]], running_workspace: Callable[[str], None]
    ) -> None:
        running_workspace("running")
        herdr_calls(machines=[], spaces=[], add_times_out=True)

        result = runner.invoke(cli, ["devbox:open", "--herdr"])

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert "Couldn't add 'devbox-test-user' to Herdr." in result.output
        assert "timed out after 300s" in result.output


@pytest.fixture
def stub_setup_environment(monkeypatch: pytest.MonkeyPatch, stub_mutagen_setup: None) -> None:
    """No-op every external dependency in ``devbox_setup`` so reset/gate tests can run hermetically."""
    for name in ("ensure_coder_reachable", "ensure_coder_authenticated"):
        monkeypatch.setattr(devbox_cli, name, lambda *a, **kw: None)
    monkeypatch.setattr(devbox_cli, "ensure_coder_installed", lambda **kw: None)
    monkeypatch.setattr(devbox_cli, "ensure_coder_on_path", lambda: None)
    monkeypatch.setattr(devbox_cli, "_resolve_local_identity_agent_for_coder", lambda: None)
    monkeypatch.setattr(devbox_cli, "maybe_configure_ssh", lambda *a, **kw: None)
    monkeypatch.setattr(devbox_cli, "maybe_configure_git_identity", lambda *a, **kw: None)
    monkeypatch.setattr(devbox_cli, "maybe_configure_git_signing", lambda *a, **kw: None)
    monkeypatch.setattr(devbox_cli, "maybe_configure_region", lambda *a, **kw: None)
    monkeypatch.setattr(devbox_cli, "maybe_configure_dotfiles", lambda *a, **kw: None)
    monkeypatch.setattr(devbox_cli, "maybe_configure_claude", lambda *a, **kw: None)
    monkeypatch.setattr(devbox_cli, "print_setup_summary", lambda: None)
    monkeypatch.setattr(devbox_cli, "list_user_secrets", lambda: [])
    monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
    monkeypatch.setattr(devbox_cli, "_confirm_run_setup", lambda: True)


@pytest.fixture
def stub_config_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the runtime guards that ``devbox:config:*`` commands call before doing work."""
    monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
    monkeypatch.setattr(devbox_cli, "_ensure_user_secrets_supported", lambda: None)
    monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
    monkeypatch.setattr(devbox_cli, "list_user_secrets", lambda: [])


class TestDevboxConfigCommands:
    """Cover the ``devbox:config:show`` and ``devbox:config:rm`` commands."""

    def test_show_reports_when_nothing_configured(
        self,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        result = runner.invoke(cli, ["devbox:config:show"])

        assert result.exit_code == 0
        assert "Nothing configured yet" in result.output

    def test_show_renders_saved_settings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        devbox_config_path.write_text(
            json.dumps(
                {
                    "git_name": "PostHog Engineer",
                    "git_email": "engineer@example.com",
                    "dotfiles_uri": "https://github.com/user/dotfiles",
                }
            )
        )
        monkeypatch.setattr(devbox_cli, "list_user_secrets", lambda: [{"name": coder.GIT_SIGNING_KEY_SECRET}])

        result = runner.invoke(cli, ["devbox:config:show"])

        assert result.exit_code == 0
        assert "Currently configured:" in result.output
        assert "PostHog Engineer <engineer@example.com>" in result.output
        assert "https://github.com/user/dotfiles" in result.output
        assert "Git signing" in result.output
        auto_line = next(line for line in result.output.splitlines() if "Automatic worktree boxes" in line)
        assert auto_line.split()[-1] == "off"

    def test_rm_dotfiles_clears_config(
        self,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        devbox_config.save_dotfiles_uri("https://github.com/user/dotfiles")

        result = runner.invoke(cli, ["devbox:config:rm", "dotfiles"])

        assert result.exit_code == 0, result.output
        assert devbox_config.load_config() == {}
        assert "Cleared saved dotfiles repo" in result.output

    def test_rm_git_identity_clears_only_identity_keys(
        self,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        devbox_config.save_git_identity("PostHog Engineer", "engineer@example.com")
        devbox_config.save_dotfiles_uri("https://github.com/user/dotfiles")

        result = runner.invoke(cli, ["devbox:config:rm", "git-identity"])

        assert result.exit_code == 0, result.output
        assert devbox_config.load_config() == {"dotfiles_uri": "https://github.com/user/dotfiles"}
        assert "Cleared saved Git identity" in result.output

    def test_rm_region_clears_only_region(
        self,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        devbox_config.save_git_identity("Eng", "eng@example.com")
        devbox_config.save_region("eu-central-1")

        result = runner.invoke(cli, ["devbox:config:rm", "region"])

        assert result.exit_code == 0, result.output
        assert devbox_config.load_config() == {"git_name": "Eng", "git_email": "eng@example.com"}
        assert "Cleared saved region preference" in result.output

    def test_show_renders_saved_region(
        self,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        devbox_config.save_region("eu-central-1")

        result = runner.invoke(cli, ["devbox:config:show"])

        assert result.exit_code == 0
        assert "Region" in result.output
        assert "eu-central-1" in result.output

    @pytest.mark.parametrize(
        "key,expected_secret",
        [
            ("git-signing", coder.GIT_SIGNING_KEY_SECRET),
            ("claude", coder.CLAUDE_CODE_OAUTH_ENV),
        ],
        ids=["git-signing", "claude"],
    )
    def test_rm_secret_keys_delete_the_right_coder_secret(
        self,
        monkeypatch: pytest.MonkeyPatch,
        stub_config_runtime: None,
        key: str,
        expected_secret: str,
    ) -> None:
        deleted: list[str] = []
        monkeypatch.setattr(
            devbox_cli,
            "delete_user_secret",
            lambda name: deleted.append(name) or subprocess.CompletedProcess(["coder"], 0, "", ""),
        )

        result = runner.invoke(cli, ["devbox:config:rm", key])

        assert result.exit_code == 0, result.output
        assert deleted == [expected_secret]

    def test_rm_multiple_keys_clears_each(
        self,
        monkeypatch: pytest.MonkeyPatch,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        devbox_config.save_git_identity("Eng", "eng@example.com")
        devbox_config.save_dotfiles_uri("https://x/y")
        deleted: list[str] = []
        monkeypatch.setattr(
            devbox_cli,
            "delete_user_secret",
            lambda name: deleted.append(name) or subprocess.CompletedProcess(["coder"], 0, "", ""),
        )

        result = runner.invoke(cli, ["devbox:config:rm", "git-identity", "claude"])

        assert result.exit_code == 0, result.output
        assert devbox_config.load_config() == {"dotfiles_uri": "https://x/y"}
        assert deleted == [coder.CLAUDE_CODE_OAUTH_ENV]

    def test_rm_all_clears_every_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        devbox_config.save_git_identity("Eng", "eng@example.com")
        devbox_config.save_dotfiles_uri("https://x/y")
        deleted: list[str] = []
        monkeypatch.setattr(
            devbox_cli,
            "delete_user_secret",
            lambda name: deleted.append(name) or subprocess.CompletedProcess(["coder"], 0, "", ""),
        )

        result = runner.invoke(cli, ["devbox:config:rm", "--all"])

        assert result.exit_code == 0, result.output
        assert devbox_config.load_config() == {}
        assert deleted == [coder.GIT_SIGNING_KEY_SECRET, coder.CLAUDE_CODE_OAUTH_ENV]

    def test_rm_with_no_args_fails_with_valid_keys_hint(self, stub_config_runtime: None) -> None:
        result = runner.invoke(cli, ["devbox:config:rm"])

        assert result.exit_code != 0
        assert "git-identity" in result.output
        assert "git-signing" in result.output
        assert "region" in result.output
        assert "dotfiles" in result.output
        assert "claude" in result.output

    def test_rm_with_unknown_key_fails_with_valid_keys_hint(self, stub_config_runtime: None) -> None:
        result = runner.invoke(cli, ["devbox:config:rm", "bogus"])

        assert result.exit_code != 0
        assert "Unknown key" in result.output
        assert "bogus" in result.output

    def test_rm_rejects_all_combined_with_positional_keys(self, stub_config_runtime: None) -> None:
        result = runner.invoke(cli, ["devbox:config:rm", "--all", "dotfiles"])

        assert result.exit_code != 0
        assert "--all" in result.output

    def test_rm_is_idempotent_for_already_empty_local_state(
        self,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        # No config file written and no secrets stubbed -- clearing should still succeed.
        result = runner.invoke(cli, ["devbox:config:rm", "dotfiles"])

        assert result.exit_code == 0, result.output
        assert "Nothing to clear: dotfiles was not set." in result.output
        # When nothing actually fired, the restart hint is misleading -- suppress it.
        assert "Restart any running devbox" not in result.output

    def test_rm_prints_restart_hint_only_when_something_actually_cleared(
        self,
        monkeypatch: pytest.MonkeyPatch,
        devbox_config_path: Path,
        stub_config_runtime: None,
    ) -> None:
        # Only dotfiles is set; the secret deletions report nothing-to-do.
        devbox_config.save_dotfiles_uri("https://github.com/user/dotfiles")
        monkeypatch.setattr(
            devbox_cli,
            "delete_user_secret",
            lambda name: subprocess.CompletedProcess(["coder"], 1, "", "not found"),
        )

        result = runner.invoke(cli, ["devbox:config:rm", "--all"])

        assert result.exit_code == 0, result.output
        # dotfiles fired -> hint present; the no-op secret deletions don't suppress it.
        assert "Cleared saved dotfiles repo" in result.output
        assert "Nothing to delete:" in result.output
        assert "Restart any running devbox" in result.output


class TestDevboxSetupGate:
    """Cover the Y/n gate at the top of ``hogli devbox:setup``."""

    def test_gate_bypassed_when_explicit_configure_flag_passed(
        self, monkeypatch: pytest.MonkeyPatch, stub_setup_environment: None
    ) -> None:
        gate_calls: list[None] = []
        monkeypatch.setattr(devbox_cli, "_confirm_run_setup", lambda: gate_calls.append(None) or True)

        result = runner.invoke(cli, ["devbox:setup", "--skip-configure-ssh"])

        assert result.exit_code == 0
        assert gate_calls == []

    def test_gate_shown_when_no_flags_and_aborts_on_no(
        self, monkeypatch: pytest.MonkeyPatch, stub_setup_environment: None
    ) -> None:
        monkeypatch.setattr(devbox_cli, "_confirm_run_setup", lambda: False)
        configure_calls: list[str] = []
        monkeypatch.setattr(
            devbox_cli,
            "maybe_configure_git_identity",
            lambda *a, **kw: configure_calls.append("git"),
        )

        result = runner.invoke(cli, ["devbox:setup"])

        assert result.exit_code == 0
        assert configure_calls == []
        assert "Aborted" in result.output

    def test_gate_helper_returns_true_when_stdin_is_not_a_tty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli.sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(
            devbox_cli.click,
            "confirm",
            lambda *a, **kw: pytest.fail("click.confirm must not be called when stdin is not a TTY"),
        )

        assert devbox_cli._confirm_run_setup() is True


class TestStartExistingWorkspace:
    @pytest.fixture(autouse=True)
    def _no_sync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_mutagen, "sync_list", lambda **kw: [])

    @pytest.mark.parametrize(
        "outdated, expected", [(False, ["start"]), (True, ["update"])], ids=["current", "outdated"]
    )
    def test_stopped_workspace_updates_only_when_outdated(
        self, monkeypatch: pytest.MonkeyPatch, outdated: bool, expected: list[str]
    ) -> None:
        calls: list[str] = []
        monkeypatch.setattr(devbox_cli, "start_workspace", lambda name, verbose=False: calls.append("start"))
        monkeypatch.setattr(devbox_cli, "update_workspace", lambda name, verbose=False: calls.append("update"))
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)

        devbox_cli._start_existing_workspace(
            "devbox-test-user", {"latest_build": {"status": "stopped"}, "outdated": outdated}, verbose=False
        )

        assert calls == expected

    def test_start_app_flag_is_rejected_before_any_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for build in ("start_workspace", "update_workspace"):
            monkeypatch.setattr(devbox_cli, build, lambda name, verbose=False: pytest.fail("no build expected"))

        with pytest.raises(SystemExit):
            devbox_cli._start_existing_workspace(
                "devbox-test-user", {"latest_build": {"status": "stopped"}}, start_app=True, verbose=False
            )

    @pytest.mark.parametrize(
        "status, paused, expected",
        [
            ("stopped", True, ["start", "resume"]),
            ("stopped", False, ["start"]),
            ("running", True, []),
        ],
        ids=["stopped-paused", "stopped-unpaused", "running-paused"],
    )
    def test_resumes_the_sync_devbox_stop_paused_once_the_box_started(
        self, monkeypatch: pytest.MonkeyPatch, status: str, paused: bool, expected: list[str]
    ) -> None:
        calls: list[str] = []
        monkeypatch.setattr(devbox_cli, "start_workspace", lambda name, verbose=False: calls.append("start"))
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_mutagen, "sync_list", lambda **kw: [{"name": "ph-x", "paused": paused}])
        monkeypatch.setattr(devbox_mutagen, "sync_resume", lambda selector: calls.append("resume"))

        devbox_cli._start_existing_workspace("devbox-test-user", {"latest_build": {"status": status}}, verbose=False)

        assert calls == expected

    @pytest.mark.parametrize(
        "box_answer, workspace_arg, expected, unexpected",
        [
            (
                "HOGLI_CHECK 0 0\nHOGLI_CHECK 1 0\nHOGLI_CHECK 2 0\nHOGLI_CHECK 3 0\n",
                [],
                ["Box setup: Claude Code login, GitHub CLI login, Trunk CLI login, Dotfiles are ready."],
                ["Missing"],
            ),
            (
                "Welcome to the box!\nHOGLI_CHECK 1 1\nHOGLI_CHECK 0 0\nHOGLI_CHECK 2 3\nHOGLI_CHECK 3 1\n",
                [],
                [
                    "Missing GitHub CLI login. Run `hogli devbox:gh:login`.",
                    "Run `hogli devbox:exec --flox -- true, then hogli devbox:trunk:login`.",
                    "Missing Dotfiles. Run `hogli devbox:dotfiles`.",
                ],
                ["Claude Code login"],
            ),
            (
                "HOGLI_CHECK 0 1\nHOGLI_CHECK 1 124\n",
                [],
                [
                    "Missing Claude Code login. Run `hogli devbox:claude:login`.",
                    "Couldn't check GitHub CLI login.",
                    "Couldn't check Trunk CLI login.",
                ],
                [],
            ),
            (subprocess.TimeoutExpired("ssh", 30), [], ["Couldn't check box setup."], ["Missing"]),
            ("motd only\n", [], ["Couldn't check box setup."], ["Missing"]),
            ("HOGLI_CHECK 0 1\n", ["@bob"], [], ["Box setup", "Missing", "Couldn't check"]),
        ],
        ids=["all_ready", "missing_after_profile_junk", "missing_and_unknown", "timeout", "no_markers", "other_box"],
    )
    def test_start_reports_missing_box_setup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        box_answer: str | Exception,
        workspace_arg: list[str],
        expected: list[str],
        unexpected: list[str],
    ) -> None:
        def fake_run_in_workspace(name: str, command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
            if isinstance(box_answer, Exception):
                raise box_answer
            return subprocess.CompletedProcess([], 0, box_answer, "")

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli, "get_workspace", lambda name, workspaces=None: {"latest_build": {"status": "running"}}
        )
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_cli, "get_username", lambda: "test-user")
        monkeypatch.setattr(box_checks, "coder_ssh_alias_configured", lambda name: True)
        monkeypatch.setattr(box_checks, "run_in_workspace", fake_run_in_workspace)

        result = runner.invoke(cli, ["devbox:start", *workspace_arg])

        assert result.exit_code == 0, result.output
        for text in expected:
            assert text in result.output
        for text in unexpected:
            assert text not in result.output


class TestDevboxStop:
    @pytest.fixture(autouse=True)
    def _stubs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))

    @pytest.mark.parametrize(
        "status, sessions, pause_fails, stop_fails, expected, exit_code",
        [
            ("running", [{"paused": False}], False, False, ["pause", "stop"], 0),
            ("stopped", [{"paused": False}], False, False, ["pause"], 0),
            ("running", [], False, False, ["stop"], 0),
            ("running", [{"paused": True}], False, False, ["stop"], 0),
            ("running", [{"paused": False}], True, False, ["pause", "stop"], 0),
            ("running", [{"paused": False}], False, True, ["pause", "stop", "resume"], 1),
            ("running", [{"paused": True}], False, True, ["stop"], 1),
        ],
        ids=[
            "running",
            "already-stopped",
            "no-sync",
            "sync-already-paused",
            "pause-fails-box-still-stops",
            "stop-fails-sync-resumes",
            "stop-fails-user-pause-kept",
        ],
    )
    def test_pauses_the_sync_around_the_stop(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        sessions: list[dict[str, bool]],
        pause_fails: bool,
        stop_fails: bool,
        expected: list[str],
        exit_code: int,
    ) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        calls: list[str] = []

        def record(call: str, fails: bool = False) -> Callable[..., None]:
            def run(*args: object, **kwargs: object) -> None:
                calls.append(call)
                if fails:
                    raise SystemExit(1)

            return run

        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": status}},
        )
        monkeypatch.setattr(devbox_mutagen, "sync_list", lambda **kw: sessions)
        monkeypatch.setattr(devbox_mutagen, "sync_pause", record("pause", pause_fails))
        monkeypatch.setattr(devbox_mutagen, "sync_resume", record("resume"))
        monkeypatch.setattr(devbox_cli, "stop_workspace", record("stop", stop_fails))

        result = runner.invoke(cli, ["devbox:stop"])

        assert result.exit_code == exit_code, result.output
        assert calls == expected


class TestDevboxList:
    """Test the devbox:list command."""

    def test_devbox_list_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
        monkeypatch.setattr(devbox_cli, "list_shared_workspaces", lambda: [])

        result = runner.invoke(cli, ["devbox:list"])

        assert result.exit_code == 0
        assert "No devboxes found" in result.output

    def test_devbox_list_shows_workspaces(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: "api" if "api" in name else None)
        monkeypatch.setattr(devbox_cli, "list_shared_workspaces", lambda: [])
        monkeypatch.setattr(devbox_cli, "get_shared_users", lambda name: [])
        monkeypatch.setattr(
            devbox_cli,
            "list_user_workspaces",
            lambda: [
                {"name": "devbox-test-user", "latest_build": {"status": "running"}},
                {"name": "devbox-test-user-api", "latest_build": {"status": "stopped"}},
            ],
        )

        result = runner.invoke(cli, ["devbox:list"])

        assert result.exit_code == 0
        assert "(default)" in result.output
        assert "api" in result.output
        assert "devbox-test-user-api" in result.output

    def test_devbox_list_shows_shared_workspaces(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "list_user_workspaces", lambda: [])
        monkeypatch.setattr(
            devbox_cli,
            "list_shared_workspaces",
            lambda: [
                {
                    "name": "devbox-alice",
                    "latest_build": {"status": "running"},
                    "owner_name": "alice",
                },
            ],
        )

        result = runner.invoke(cli, ["devbox:list"])

        assert result.exit_code == 0
        assert "Shared with you" in result.output
        assert "devbox-alice" in result.output
        assert "from alice" in result.output


class TestWorkspaceTargetParsing:
    """Test @user workspace target resolution."""

    @pytest.mark.parametrize(
        "target, expected",
        [
            ("@alice", "devbox-alice"),
            ("@alice/ml-lab", "devbox-alice-ml-lab"),
            ("@bob/test", "devbox-bob-test"),
        ],
    )
    def test_parse_workspace_target_shared(self, monkeypatch: pytest.MonkeyPatch, target: str, expected: str) -> None:
        assert coder.parse_workspace_target(target) == expected

    def test_parse_workspace_target_own_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        assert coder.parse_workspace_target("api") == "devbox-test-user-api"


class TestDevboxShare:
    """Test the devbox:share command."""

    @pytest.mark.parametrize(
        "box_status, auth_method, interactive, logout_answer, expected_calls, expected_output",
        [
            ("running", "claude.ai", True, "y\n", ["logout", "share"], "Logged out of Claude Code"),
            ("running", "claude.ai", True, "n\n", ["share"], "logged in to Claude Code as jane@example.com"),
            ("running", "claude.ai", False, "", [], "Run `hogli devbox:claude:logout` first"),
            ("running", "none", True, "", ["share"], "can use your Claude Code login"),
            ("stopped", None, True, "", [], "--keep-claude-login"),
        ],
        ids=["logs_out_first", "keeps_login", "no_terminal_refuses", "not_logged_in", "stopped_box_refuses"],
    )
    def test_share_grants_access(
        self,
        monkeypatch: pytest.MonkeyPatch,
        box_status: str,
        auth_method: str | None,
        interactive: bool,
        logout_answer: str,
        expected_calls: list[str],
        expected_output: str,
    ) -> None:
        captured: dict[str, object] = {}
        calls: list[str] = []

        def fake_run_in_workspace(name: str, command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
            if "gh" in command:
                return subprocess.CompletedProcess([], 0, '{"hosts":{}}\n', "")
            if "trunk" in command[-1]:
                return subprocess.CompletedProcess([], 1, "", "Not logged in.")
            if "devbox-secrets" in command[-1]:
                return subprocess.CompletedProcess([], 0, "checked\n", "")
            if "logout" in command[-1]:
                calls.append("logout")
                return subprocess.CompletedProcess([], 0, "", "")
            status = {"loggedIn": auth_method != "none", "authMethod": auth_method, "email": "jane@example.com"}
            return subprocess.CompletedProcess([], 0, json.dumps(status), "")

        def fake_share(name: str, users: list[str], role: str = "use") -> None:
            calls.append("share")
            captured.update({"name": name, "users": users, "role": role})

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": box_status}},
        )
        monkeypatch.setattr(devbox_cli, "run_in_workspace", fake_run_in_workspace)
        monkeypatch.setattr(devbox_cli, "share_workspace", fake_share)
        monkeypatch.setattr(devbox_cli, "_can_prompt", lambda: interactive)
        monkeypatch.setattr(devbox_cli, "_claude_token_secret_is_set", lambda: False)

        result = runner.invoke(cli, ["devbox:share", "--user", "alice"], input=logout_answer)

        shared = "share" in expected_calls
        assert (result.exit_code == 0) == shared, result.output
        assert calls == expected_calls
        assert expected_output in result.output
        if shared:
            assert captured == {"name": "devbox-test-user", "users": ["alice"], "role": "use"}

    @pytest.mark.parametrize(
        "token_secret_set, logout_exit, expected_calls, expected_exit",
        [
            (True, 0, ["logout", "share"], 0),
            (False, 1, ["logout"], 1),
        ],
        ids=["token_secret_does_not_hide_stored_login", "failed_logout_blocks_share"],
    )
    def test_share_logs_out_the_stored_login(
        self,
        monkeypatch: pytest.MonkeyPatch,
        token_secret_set: bool,
        logout_exit: int,
        expected_calls: list[str],
        expected_exit: int,
    ) -> None:
        calls: list[str] = []
        status_commands: list[str] = []

        def fake_run_in_workspace(name: str, command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
            if "gh" in command:
                return subprocess.CompletedProcess([], 0, '{"hosts":{}}\n', "")
            if "trunk" in command[-1]:
                return subprocess.CompletedProcess([], 1, "", "Not logged in.")
            if "devbox-secrets" in command[-1]:
                return subprocess.CompletedProcess([], 0, "checked\n", "")
            if "logout" in command[-1]:
                calls.append("logout")
                return subprocess.CompletedProcess([], logout_exit, "", "")
            status_commands.append(command[-1])
            status = {"loggedIn": True, "authMethod": "claude.ai", "email": "jane@example.com"}
            return subprocess.CompletedProcess([], 0, json.dumps(status), "")

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(devbox_cli, "run_in_workspace", fake_run_in_workspace)
        monkeypatch.setattr(devbox_cli, "share_workspace", lambda name, users, role="use": calls.append("share"))
        monkeypatch.setattr(devbox_cli, "_can_prompt", lambda: True)
        monkeypatch.setattr(devbox_cli, "_claude_token_secret_is_set", lambda: token_secret_set)

        result = runner.invoke(cli, ["devbox:share", "--user", "alice"], input="y\n")

        assert result.exit_code == expected_exit, result.output
        assert calls == expected_calls
        assert status_commands == ["env -u CLAUDE_CODE_OAUTH_TOKEN claude auth status --json"]

    @pytest.mark.parametrize(
        "accounts, interactive, logout_exit, expected_calls, expected_output",
        [
            (
                ["jane", "jane-bot"],
                True,
                0,
                ["gh-logout:jane", "gh-logout:jane-bot", "share"],
                "Logged out of the GitHub",
            ),
            (["jane"], False, 0, [], "Run `hogli devbox:gh:logout` first"),
            (["jane"], True, 1, ["gh-logout:jane"], "wasn't shared"),
            (None, True, 0, [], "--keep-gh-login"),
        ],
        ids=["logs_out_every_account", "no_terminal_refuses", "failed_logout_blocks_share", "unknown_login_refuses"],
    )
    def test_share_handles_a_gh_login(
        self,
        monkeypatch: pytest.MonkeyPatch,
        accounts: list[str] | None,
        interactive: bool,
        logout_exit: int,
        expected_calls: list[str],
        expected_output: str,
    ) -> None:
        calls: list[str] = []

        def fake_run_in_workspace(name: str, command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
            assert command[:5] == ["env", "-u", "GH_TOKEN", "-u", "GITHUB_TOKEN"]
            if "logout" in command:
                calls.append(f"gh-logout:{command[command.index('--user') + 1]}")
                return subprocess.CompletedProcess([], logout_exit, "", "")
            if accounts is None:
                return subprocess.CompletedProcess([], 1, "", "error connecting to api.github.com")
            hosts = {"github.com": [{"login": login, "state": "success"} for login in accounts]}
            return subprocess.CompletedProcess([], 0, json.dumps({"hosts": hosts}), "")

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(devbox_cli, "_warn_about_claude_login_before_sharing", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "_refuse_to_share_lent_secrets", lambda name: None)
        monkeypatch.setattr(devbox_cli, "_warn_about_trunk_login_before_sharing", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "run_in_workspace", fake_run_in_workspace)
        monkeypatch.setattr(devbox_cli, "share_workspace", lambda name, users, role="use": calls.append("share"))
        monkeypatch.setattr(devbox_cli, "_can_prompt", lambda: interactive)

        result = runner.invoke(cli, ["devbox:share", "--user", "alice"], input="y\n")

        assert (result.exit_code == 0) == ("share" in expected_calls), result.output
        assert calls == expected_calls
        assert expected_output in result.output

    @pytest.mark.parametrize(
        "whoami_exit, whoami_err, interactive, logout_exit, expected_calls, expected_output",
        [
            (
                0,
                "\x1b[32m✔\x1b[0m Logged in as Jane (jane@example.com)",
                True,
                0,
                ["trunk-logout", "share"],
                "Logged out of the Trunk",
            ),
            (0, "✔ Logged in as Jane (jane@example.com)", False, 0, [], "Run `hogli devbox:trunk:logout` first"),
            (0, "✔ Logged in as Jane (jane@example.com)", True, 1, ["trunk-logout"], "wasn't shared"),
            (1, "error connecting to api.trunk.io", True, 0, [], "--keep-trunk-login"),
            (devbox_cli.TRUNK_MISSING_EXIT, "", True, 0, ["share"], "Shared"),
            (devbox_cli.TRUNK_LOGIN_WITHOUT_CLI_EXIT, "", True, 0, [], "--keep-trunk-login"),
        ],
        ids=[
            "logs_out",
            "no_terminal_refuses",
            "failed_logout_blocks_share",
            "unknown_login_refuses",
            "no_trunk_binary_shares",
            "login_file_without_binary_refuses",
        ],
    )
    def test_share_handles_a_trunk_login(
        self,
        monkeypatch: pytest.MonkeyPatch,
        whoami_exit: int,
        whoami_err: str,
        interactive: bool,
        logout_exit: int,
        expected_calls: list[str],
        expected_output: str,
    ) -> None:
        calls: list[str] = []

        def fake_run_in_workspace(name: str, command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
            assert command[:2] == ["bash", "-c"]
            if "logout" in command[-1]:
                calls.append("trunk-logout")
                return subprocess.CompletedProcess([], logout_exit, "", "")
            return subprocess.CompletedProcess([], whoami_exit, "", whoami_err)

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(devbox_cli, "_warn_about_claude_login_before_sharing", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "_warn_about_gh_login_before_sharing", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "_refuse_to_share_lent_secrets", lambda name: None)
        monkeypatch.setattr(devbox_cli, "run_in_workspace", fake_run_in_workspace)
        monkeypatch.setattr(devbox_cli, "share_workspace", lambda name, users, role="use": calls.append("share"))
        monkeypatch.setattr(devbox_cli, "_can_prompt", lambda: interactive)

        result = runner.invoke(cli, ["devbox:share", "--user", "alice"], input="y\n")

        assert (result.exit_code == 0) == ("share" in expected_calls), result.output
        assert calls == expected_calls
        assert expected_output in result.output

    @pytest.mark.parametrize(
        "login_module, command",
        [(gh_login, "devbox:gh:login"), (trunk_login, "devbox:trunk:login")],
        ids=["gh", "trunk"],
    )
    @pytest.mark.parametrize(
        "status_exit, status_out, expected_output",
        [
            (0, "USER  GROUP  ROLE\n-  eng  use\n", "group eng"),
            (1, "", "Couldn't check who"),
        ],
        ids=["shared_with_a_group", "status_lookup_fails"],
    )
    def test_login_refuses_a_shared_box(
        self,
        monkeypatch: pytest.MonkeyPatch,
        login_module: Any,
        command: str,
        status_exit: int,
        status_out: str,
        expected_output: str,
    ) -> None:
        monkeypatch.setattr(login_module, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(login_module, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(login_module, "_ensure_ssh_alias", lambda name: None)
        monkeypatch.setattr(
            coder, "get_sharing_status", lambda name: subprocess.CompletedProcess([], status_exit, status_out, "")
        )
        monkeypatch.setattr(login_module, "exec_replace", lambda *a, **kw: pytest.fail("logged in on a shared box"))

        result = runner.invoke(cli, [command])

        assert result.exit_code != 0
        assert expected_output in result.output

    @pytest.mark.parametrize(
        "box_uri, expected_commands, expected_output",
        [
            (
                "https://github.com/example/dotfiles.git",
                [["coder", "dotfiles", "-y", "https://github.com/example/dotfiles.git"]],
                "Applying https://github.com/example/dotfiles.git",
            ),
            (None, [], "was built without a dotfiles repo"),
        ],
        ids=["box_repo", "no_box_repo"],
    )
    def test_dotfiles_applies_the_box_repo(
        self,
        monkeypatch: pytest.MonkeyPatch,
        box_uri: str | None,
        expected_commands: list[list[str]],
        expected_output: str,
    ) -> None:
        commands: list[list[str]] = []
        # The laptop's saved repo differs from the box's: the box's own repo must win.
        monkeypatch.setattr(
            devbox_config, "load_config", lambda: {"dotfiles_uri": "https://github.com/example/other.git"}
        )
        monkeypatch.setattr(devbox_dotfiles, "workspace_dotfiles_uri", lambda name: box_uri)
        monkeypatch.setattr(devbox_dotfiles, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_dotfiles, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_dotfiles, "_ensure_ssh_alias", lambda name: None)
        monkeypatch.setattr(devbox_dotfiles, "exec_replace", lambda name, command: commands.append(command))

        result = runner.invoke(cli, ["devbox:dotfiles"])

        assert (result.exit_code == 0) == bool(expected_commands), result.output
        assert commands == expected_commands
        assert expected_output in result.output

    def test_unshare_revokes_and_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(
            devbox_cli,
            "unshare_workspace",
            lambda name, users: captured.update({"name": name, "users": users}),
        )

        result = runner.invoke(cli, ["devbox:unshare", "--user", "alice"])

        assert result.exit_code == 0
        assert captured == {"name": "devbox-test-user", "users": ["alice"]}
        assert "Revoked" in result.output
        assert "Restart" in result.output

    def test_unshare_without_user_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )

        result = runner.invoke(cli, ["devbox:unshare"])

        assert result.exit_code != 0
        assert "--user" in result.output

    def test_unshare_with_positional_username_hints_to_use_user_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)

        result = runner.invoke(cli, ["devbox:unshare", "georgesa"])

        assert result.exit_code != 0
        assert "--user georgesa" in result.output

    def test_share_list_shows_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(
            devbox_cli,
            "get_sharing_status",
            lambda name: subprocess.CompletedProcess([], 0, "alice  use\nbob  admin\n", ""),
        )

        result = runner.invoke(cli, ["devbox:share", "--list"])

        assert result.exit_code == 0
        assert "alice" in result.output
        assert "bob" in result.output

    def test_share_without_user_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )

        result = runner.invoke(cli, ["devbox:share"])

        assert result.exit_code != 0
        assert "--user" in result.output

    def test_share_with_positional_username_hints_to_use_user_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)

        result = runner.invoke(cli, ["devbox:share", "georgesa"])

        assert result.exit_code != 0
        assert "--user georgesa" in result.output


class TestSharingFunctions:
    """Test coder.py sharing subprocess wrappers."""

    def test_share_workspace_builds_correct_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured_args: list[str] = []

        def fake_run(args: list[str], capture_output: bool = False) -> subprocess.CompletedProcess[str]:
            captured_args.extend(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(coder, "_run", fake_run)

        coder.share_workspace("devbox-test-user", ["alice", "bob"], role="admin")
        assert captured_args == ["coder", "sharing", "share", "devbox-test-user", "--user", "alice:admin,bob:admin"]

    def test_list_shared_workspaces_parses_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ws_data = [{"name": "devbox-alice", "latest_build": {"status": "running"}}]
        monkeypatch.setattr(
            coder,
            "_run",
            lambda args, capture_output=False: subprocess.CompletedProcess(args, 0, json.dumps(ws_data), ""),
        )

        result = coder.list_shared_workspaces()
        assert len(result) == 1
        assert result[0]["name"] == "devbox-alice"


class TestServerSupportsUserSecrets:
    """Test the >=2.33 gate for Coder user secrets."""

    @pytest.mark.parametrize(
        "version, expected",
        [
            ("2.32.5", False),
            ("2.33.0", True),
            ("2.33.1", True),
            ("3.0.0", True),
            ("2.33.0-rc1", True),
            ("1.0.0", False),
        ],
    )
    def test_version_gate(self, monkeypatch: pytest.MonkeyPatch, version: str, expected: bool) -> None:
        monkeypatch.setattr(coder, "get_server_version", lambda: version)
        assert coder.server_supports_user_secrets() is expected

    def test_returns_false_when_version_undetermined(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom() -> str:
            raise RuntimeError("offline")

        monkeypatch.setattr(coder, "get_server_version", boom)
        assert coder.server_supports_user_secrets() is False


class TestCoderUserSecrets:
    """Test the coder.py wrappers around `coder secret list/create/delete`."""

    def test_list_user_secrets_parses_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        payload = [{"name": "CLAUDE_CODE_OAUTH_TOKEN", "env_name": "CLAUDE_CODE_OAUTH_TOKEN"}]
        monkeypatch.setattr(
            coder,
            "_run",
            lambda args, capture_output=False: subprocess.CompletedProcess(args, 0, json.dumps(payload), ""),
        )
        secrets = coder.list_user_secrets()
        assert secrets is not None
        assert secrets[0]["name"] == "CLAUDE_CODE_OAUTH_TOKEN"

    def test_list_user_secrets_returns_none_on_cli_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            coder,
            "_run",
            lambda args, capture_output=False: subprocess.CompletedProcess(args, 1, "", "unsupported"),
        )
        assert coder.list_user_secrets() is None

    def test_has_claude_oauth_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(coder, "list_user_secrets", lambda: [{"name": "CLAUDE_CODE_OAUTH_TOKEN"}])
        assert coder.has_claude_oauth_secret() is True
        monkeypatch.setattr(coder, "list_user_secrets", lambda: [{"name": "OTHER"}])
        assert coder.has_claude_oauth_secret() is False
        monkeypatch.setattr(coder, "list_user_secrets", lambda: None)
        assert coder.has_claude_oauth_secret() is False

    def test_delete_user_secret_passes_yes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[list[str]] = []

        def fake_run(args: list[str], capture_output: bool = False) -> subprocess.CompletedProcess[str]:
            captured.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(coder, "_run", fake_run)
        coder.delete_user_secret("CLAUDE_CODE_OAUTH_TOKEN")
        assert captured == [["coder", "secret", "delete", "CLAUDE_CODE_OAUTH_TOKEN", "--yes"]]


class TestSetupRegion:
    """Test the region-preference step in devbox:setup."""

    def test_skip_flag_short_circuits(self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path) -> None:
        echoed: list[str] = []
        monkeypatch.setattr(devbox_cli.click, "echo", lambda msg="", **kw: echoed.append(str(msg)))

        devbox_cli.maybe_configure_region(False)

        assert any("Skipping region" in line for line in echoed)
        assert devbox_config.load_config().get("region") is None

    def test_skip_flag_silent_when_already_set(self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path) -> None:
        devbox_config.save_region("eu-central-1")
        echoed: list[str] = []
        monkeypatch.setattr(devbox_cli.click, "echo", lambda msg="", **kw: echoed.append(str(msg)))

        devbox_cli.maybe_configure_region(False)

        # The compact status block at the top of devbox_setup owns the
        # "already set" line, so this helper stays silent.
        assert echoed == []
        assert devbox_config.load_config()["region"] == "eu-central-1"

    def test_skips_when_region_already_saved_and_no_explicit_flag(
        self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path
    ) -> None:
        devbox_config.save_region("eu-central-1")
        prompts: list[str] = []
        monkeypatch.setattr(devbox_cli.click, "prompt", lambda *a, **kw: prompts.append("called") or "")

        devbox_cli.maybe_configure_region(None)

        assert prompts == []

    def test_prompts_and_persists_when_unset(self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path) -> None:
        monkeypatch.setattr(devbox_cli.click, "prompt", lambda *a, **kw: "eu-central-1")

        devbox_cli.maybe_configure_region(None)

        assert devbox_config.load_config()["region"] == "eu-central-1"

    def test_explicit_configure_flag_reprompts_even_when_set(
        self, monkeypatch: pytest.MonkeyPatch, devbox_config_path: Path
    ) -> None:
        devbox_config.save_region("us-east-1")
        monkeypatch.setattr(devbox_cli.click, "prompt", lambda *a, **kw: "eu-central-1")

        devbox_cli.maybe_configure_region(True)

        assert devbox_config.load_config()["region"] == "eu-central-1"


class TestSetupClaude:
    """Test the Claude Code step in devbox:setup."""

    @staticmethod
    def _answer_prompts(monkeypatch: pytest.MonkeyPatch, *, choice: str | None, token: str = "") -> None:
        """Answer the choice prompt with `choice` (None takes the default) and the token prompt with `token`."""

        def fake_prompt(text: str, **kw: Any) -> str:
            if "token" in text.lower():
                return token
            return kw["default"] if choice is None else choice

        monkeypatch.setattr(devbox_cli.click, "prompt", fake_prompt)
        monkeypatch.setattr(devbox_cli.click, "confirm", lambda *a, **kw: kw.get("default", False))
        monkeypatch.setattr(devbox_cli.click, "pause", lambda *a, **kw: None)

    @pytest.mark.parametrize(
        "secrets_supported, legacy_token",
        [(True, None), (True, "legacy-token"), (False, None)],
        ids=["fresh", "legacy_keychain_token", "old_server"],
    )
    def test_defaults_store_nothing(
        self, monkeypatch: pytest.MonkeyPatch, secrets_supported: bool, legacy_token: str | None
    ) -> None:
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: secrets_supported)
        monkeypatch.setattr(devbox_cli, "has_claude_oauth_secret", lambda: False)
        monkeypatch.setattr(devbox_cli, "_read_legacy_keychain_token", lambda: legacy_token)
        self._answer_prompts(monkeypatch, choice=None)
        upserts: list[str] = []
        monkeypatch.setattr(devbox_cli, "upsert_user_secret", lambda name, value, **kw: upserts.append(value))
        echoed: list[str] = []
        monkeypatch.setattr(devbox_cli.click, "echo", lambda msg="", **kw: echoed.append(str(msg)))

        devbox_cli.maybe_configure_claude(None)

        assert upserts == []
        assert any("hogli devbox:claude:login" in line for line in echoed)

    def test_skips_silently_when_secret_already_exists(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The compact status block at the top of devbox_setup now owns the
        # "Claude token: configured" line, so this helper returns silently on
        # the already-set path rather than re-stating the same info.
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)
        monkeypatch.setattr(devbox_cli, "has_claude_oauth_secret", lambda: True)

        upserts: list[tuple[str, str]] = []
        monkeypatch.setattr(devbox_cli, "upsert_user_secret", lambda name, value, **kw: upserts.append((name, value)))
        echoed: list[str] = []
        monkeypatch.setattr(devbox_cli.click, "echo", lambda msg="", **kw: echoed.append(str(msg)))

        devbox_cli.maybe_configure_claude(None)
        assert upserts == []
        assert echoed == []

    def test_skip_flag_short_circuits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)

        called: list[str] = []
        monkeypatch.setattr(devbox_cli, "has_claude_oauth_secret", lambda: called.append("listed") or False)

        echoed: list[str] = []
        monkeypatch.setattr(devbox_cli.click, "echo", lambda msg="", **kw: echoed.append(str(msg)))

        devbox_cli.maybe_configure_claude(False)
        assert any("Skipping" in line for line in echoed)
        assert called == []

    def test_migrates_legacy_keychain_token_into_user_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)
        monkeypatch.setattr(devbox_cli, "has_claude_oauth_secret", lambda: False)
        monkeypatch.setattr(devbox_cli, "_read_legacy_keychain_token", lambda: "legacy-token")
        monkeypatch.setattr(devbox_cli.click, "confirm", lambda *a, **kw: True)

        deleted: list[bool] = []
        monkeypatch.setattr(devbox_cli, "_delete_legacy_keychain_token", lambda: deleted.append(True) or True)

        upserts: list[tuple[str, str]] = []
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, **kw: upserts.append((name, value)),
        )

        echoed: list[str] = []
        monkeypatch.setattr(devbox_cli.click, "echo", lambda msg="", **kw: echoed.append(str(msg)))

        devbox_cli.maybe_configure_claude(None)

        assert upserts == [("CLAUDE_CODE_OAUTH_TOKEN", "legacy-token")]
        assert deleted == [True]

    @pytest.mark.parametrize("token, expected", [("fresh-token", ["fresh-token"]), ("", [])])
    def test_token_choice_stores_the_pasted_token(
        self, monkeypatch: pytest.MonkeyPatch, token: str, expected: list[str]
    ) -> None:
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)
        monkeypatch.setattr(devbox_cli, "has_claude_oauth_secret", lambda: False)
        monkeypatch.setattr(devbox_cli, "_read_legacy_keychain_token", lambda: None)
        monkeypatch.setattr(devbox_cli.click, "echo", lambda *a, **kw: None)
        self._answer_prompts(monkeypatch, choice="token", token=token)

        upserts: list[str] = []
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, **kw: upserts.append(value),
        )

        devbox_cli.maybe_configure_claude(None)
        assert upserts == expected


class TestDevboxSecretCommands:
    """Test the devbox:secret:list / set / rm wrappers."""

    def test_secret_list_renders_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)
        monkeypatch.setattr(
            devbox_cli,
            "list_user_secrets",
            lambda: [
                {"name": "CLAUDE_CODE_OAUTH_TOKEN", "env_name": "CLAUDE_CODE_OAUTH_TOKEN", "description": "claude"},
                {"name": "GH_TOKEN", "env_name": "GH_TOKEN", "description": "github"},
            ],
        )

        result = runner.invoke(cli, ["devbox:secret:list"])
        assert result.exit_code == 0
        assert "CLAUDE_CODE_OAUTH_TOKEN" in result.output
        assert "GH_TOKEN" in result.output

    def test_secret_list_fails_on_old_server(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: False)

        result = runner.invoke(cli, ["devbox:secret:list"])
        assert result.exit_code != 0
        assert "does not support user secrets" in result.output

    def test_secret_set_upserts_from_prompt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)
        captured: dict[str, object] = {}

        def fake_upsert(name: str, value: str, *, env_name=None, description=None) -> None:
            captured["name"] = name
            captured["value"] = value
            captured["env_name"] = env_name

        monkeypatch.setattr(devbox_cli, "upsert_user_secret", fake_upsert)

        result = runner.invoke(cli, ["devbox:secret:set", "GH_TOKEN"], input="ghp-value\nghp-value\n")

        assert result.exit_code == 0
        assert captured == {"name": "GH_TOKEN", "value": "ghp-value", "env_name": "GH_TOKEN"}

    def test_secret_set_reads_value_from_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)
        source = tmp_path / "secret.txt"
        source.write_text("file-value\n")  # trailing newline must be stripped

        captured: dict[str, object] = {}
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, **kw: captured.update({"name": name, "value": value}),
        )

        result = runner.invoke(cli, ["devbox:secret:set", "GH_TOKEN", "--file", str(source)])
        assert result.exit_code == 0, result.output
        assert captured == {"name": "GH_TOKEN", "value": "file-value"}

    def test_secret_rm_calls_delete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)

        captured: list[str] = []

        def fake_delete(name: str) -> subprocess.CompletedProcess[str]:
            captured.append(name)
            return subprocess.CompletedProcess([], 0, "", "")

        monkeypatch.setattr(devbox_cli, "delete_user_secret", fake_delete)

        result = runner.invoke(cli, ["devbox:secret:rm", "GH_TOKEN"])
        assert result.exit_code == 0
        assert captured == ["GH_TOKEN"]


class TestResolveLocalSigningKey:
    """Test reading user.signingkey from the engineer's local git config."""

    def test_returns_literal_ssh_string(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "ssh-ed25519 AAAA user@host\n", ""),
        )
        assert devbox_cli._resolve_local_signing_key() == "ssh-ed25519 AAAA user@host"

    def test_strips_key_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0, "key::ecdsa-sha2-nistp256 AAAA GitHub-Commit-Signing@host\n", ""
            ),
        )
        assert devbox_cli._resolve_local_signing_key() == "ecdsa-sha2-nistp256 AAAA GitHub-Commit-Signing@host"

    @pytest.mark.parametrize("configured_name", ["id_ed25519.pub", "id_ed25519", "signing-key"])
    def test_reads_public_file_when_value_is_path(
        self, configured_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "id_ed25519").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        (tmp_path / "id_ed25519.pub").write_text("ssh-ed25519 AAAAFROMFILE user@host\n")
        (tmp_path / "signing-key").write_text("ssh-ed25519 AAAAFROMFILE user@host\n")
        monkeypatch.setattr(
            devbox_cli.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, str(tmp_path / configured_name), ""),
        )
        assert devbox_cli._resolve_local_signing_key() == "ssh-ed25519 AAAAFROMFILE user@host"

    def test_returns_none_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", ""))
        assert devbox_cli._resolve_local_signing_key() is None

    def test_returns_none_when_path_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        missing = str(tmp_path / "absent.pub")
        monkeypatch.setattr(
            devbox_cli.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, missing, ""),
        )
        assert devbox_cli._resolve_local_signing_key() is None


class TestResolveLocalIdentityAgent:
    """Test reading IdentityAgent from `ssh -G <host>`."""

    def test_returns_socket_path_when_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0, "host coder.dev\nidentityagent /tmp/agent.sock\nidentityfile ~/.ssh/id_ed25519\n", ""
            ),
        )
        assert devbox_cli._resolve_local_identity_agent("coder.dev") == "/tmp/agent.sock"

    def test_returns_none_for_placeholder_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "identityagent SSH_AUTH_SOCK\n", ""),
        )
        assert devbox_cli._resolve_local_identity_agent("coder.dev") is None

    def test_returns_none_for_none_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "identityagent none\n", ""),
        )
        assert devbox_cli._resolve_local_identity_agent("coder.dev") is None

    def test_returns_none_when_ssh_g_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 255, "", "Bad host"),
        )
        assert devbox_cli._resolve_local_identity_agent("coder.dev") is None


class TestResolveIdentityAgentForCoder:
    """Test that the Coder-host IdentityAgent lookup ignores coder's own managed block."""

    CODER_BLOCK = (
        "# ------------START-CODER-----------\n"
        "Host coder.*\n"
        '\tIdentityAgent "/tmp/written-by-coder.sock"\n'
        "# ------------END-CODER------------\n"
    )

    def _patch_ssh_g(self, monkeypatch: pytest.MonkeyPatch, home: Path) -> list[list[str]]:
        """Resolve identityagent from whichever config `ssh -G` was pointed at."""
        calls: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            calls.append(args)
            config = Path(args[2]).read_text() if args[1] == "-F" else (home / ".ssh" / "config").read_text()
            for line in config.splitlines():
                if "IdentityAgent" in line:
                    return subprocess.CompletedProcess(args, 0, f"identityagent {line.split()[1].strip(chr(34))}\n", "")
            return subprocess.CompletedProcess(args, 0, "identityagent SSH_AUTH_SOCK\n", "")

        monkeypatch.setattr(devbox_cli.subprocess, "run", fake_run)
        monkeypatch.setattr(devbox_cli.Path, "home", lambda: home)
        return calls

    def test_prefers_the_engineers_own_socket_over_the_one_coder_wrote(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / ".ssh").mkdir()
        (tmp_path / ".ssh" / "config").write_text(self.CODER_BLOCK + 'Host *\n\tIdentityAgent "/tmp/mine.sock"\n')
        self._patch_ssh_g(monkeypatch, tmp_path)

        assert devbox_cli._resolve_local_identity_agent_for_coder() == "/tmp/mine.sock"

    def test_keeps_the_socket_coder_wrote_when_the_engineer_has_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / ".ssh").mkdir()
        (tmp_path / ".ssh" / "config").write_text(self.CODER_BLOCK)
        self._patch_ssh_g(monkeypatch, tmp_path)

        assert devbox_cli._resolve_local_identity_agent_for_coder() == "/tmp/written-by-coder.sock"


class TestDiagnoseSigningAgent:
    """Test the pre-flight check that devbox commits will actually sign."""

    PUBLIC_KEY = "ssh-ed25519 AAAAC3 user@host"
    FINGERPRINT = "SHA256:abc123"

    def _patch(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        identity_agent: str | None,
        env_sock: str | None,
        agent_keys: str | None,
    ) -> None:
        monkeypatch.setattr(devbox_cli, "_resolve_local_signing_key", lambda: self.PUBLIC_KEY)
        if env_sock is None:
            monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
        else:
            monkeypatch.setenv("SSH_AUTH_SOCK", env_sock)

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if args[0] == "ssh-keygen":
                return subprocess.CompletedProcess(args, 0, f"256 {self.FINGERPRINT} host (ED25519)\n", "")
            if args[0] == "ssh":
                value = identity_agent or "SSH_AUTH_SOCK"
                return subprocess.CompletedProcess(args, 0, f"identityagent {value}\n", "")
            if agent_keys is None:
                return subprocess.CompletedProcess(args, 1, "", "Could not open a connection")
            return subprocess.CompletedProcess(args, 0, agent_keys, "")

        monkeypatch.setattr(devbox_cli.subprocess, "run", fake_run)

    def test_ok_when_the_forwarded_agent_holds_the_signing_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch(
            monkeypatch,
            identity_agent=None,
            env_sock="/tmp/agent.sock",
            agent_keys=f"256 {self.FINGERPRINT} host (ED25519)\n",
        )

        assert devbox_cli._diagnose_signing_agent().ok

    @pytest.mark.parametrize(
        "identity_agent,env_sock,agent_keys,expected_detail",
        [
            pytest.param("none", "/tmp/agent.sock", "", "forwards no agent", id="identity-agent-none-wins"),
            pytest.param(None, None, "", "forwards no agent", id="no-agent-anywhere"),
            pytest.param(None, "/tmp/agent.sock", None, "no agent responding", id="dead-socket"),
            pytest.param(
                None,
                "/tmp/agent.sock",
                "256 SHA256:other host (ED25519)\n",
                "does not hold",
                id="agent-holds-a-different-key",
            ),
        ],
    )
    def test_reports_why_signing_will_fail(
        self,
        monkeypatch: pytest.MonkeyPatch,
        identity_agent: str | None,
        env_sock: str | None,
        agent_keys: str | None,
        expected_detail: str,
    ) -> None:
        self._patch(monkeypatch, identity_agent=identity_agent, env_sock=env_sock, agent_keys=agent_keys)

        status = devbox_cli._diagnose_signing_agent()

        assert not status.ok
        assert expected_detail in status.detail


class TestConfigSshArgs:
    """Test the `coder config-ssh` argument builder.

    Two encoding layers in play, both have to round-trip:

    1. ``coder config-ssh --ssh-option`` is a cobra ``StringSlice``, so each
       value is CSV-parsed before coder uses it. A bare ``"`` in a non-quoted
       CSV field crashes coder's parser; the encoder wraps any value with
       quotes/commas so it survives.
    2. ``~/.ssh/config`` itself: an unquoted ``IdentityAgent`` path with
       spaces (1Password's ``~/Library/Group Containers/...``) makes ``ssh``
       reject the config with "extra arguments at end of line."

    The tests below assert the CSV-encoded value coder receives *and* the
    SSH form it decodes back to.
    """

    _SOCKET_WITH_SPACES = "/Users/me/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"

    @staticmethod
    def _ssh_option_values(args: list[str]) -> list[str]:
        return [args[i + 1] for i, a in enumerate(args) if a == "--ssh-option"]

    @staticmethod
    def _csv_decode(field: str) -> str:
        return next(csv.reader([field]))[0]

    def test_disables_coder_autostart_over_ssh(self) -> None:
        assert "--disable-autostart" in coder._config_ssh_args(identity_agent_socket=None)

    def test_omits_identity_agent_when_socket_is_none(self) -> None:
        args = coder._config_ssh_args(identity_agent_socket=None)
        decoded = [self._csv_decode(v) for v in self._ssh_option_values(args)]
        assert decoded == ["ForwardAgent yes"]

    @pytest.mark.parametrize(
        "socket",
        [
            # 1Password's default path contains spaces; without quoting,
            # OpenSSH parses the trailing path components as "extra arguments"
            # and refuses to load the config file.
            "/Users/me/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock",
            "/tmp/agent.sock",
        ],
        ids=["spaces", "no-spaces"],
    )
    def test_identity_agent_socket_roundtrips_to_quoted_ssh_form(self, socket: str) -> None:
        args = coder._config_ssh_args(identity_agent_socket=socket)
        identity_option = next(v for v in self._ssh_option_values(args) if "IdentityAgent" in v)
        # After coder CSV-decodes it, ~/.ssh/config gets the SSH form -- an
        # IdentityAgent line with a quoted path. The quotes are what ssh needs
        # when the socket contains spaces; CSV encoding is what coder needs to
        # accept those quotes.
        assert self._csv_decode(identity_option) == f'IdentityAgent "{socket}"'


class TestEncodeSshOption:
    """Direct tests for the CSV-encoding helper backing `--ssh-option` values."""

    def test_plain_value_passes_through_unchanged(self) -> None:
        # QUOTE_MINIMAL only wraps fields that need it -- a plain option
        # should land as the literal string coder writes to the config.
        assert coder._encode_ssh_option("ForwardAgent yes") == "ForwardAgent yes"

    def test_value_with_embedded_quotes_is_csv_quoted_and_roundtrips(self) -> None:
        encoded = coder._encode_ssh_option('IdentityAgent "/path with space/sock"')
        # CSV-encoded: outer wrap + doubled internal quotes.
        assert encoded == '"IdentityAgent ""/path with space/sock"""'
        # And it round-trips through Go's CSV parser (which Python's csv module mirrors).
        assert next(csv.reader([encoded]))[0] == 'IdentityAgent "/path with space/sock"'

    def test_value_with_commas_is_csv_quoted(self) -> None:
        # Defensive: any SSH option containing the CSV delimiter must be quoted.
        encoded = coder._encode_ssh_option("ProxyCommand a,b")
        assert next(csv.reader([encoded]))[0] == "ProxyCommand a,b"


class TestSshReplace:
    """Verify devbox:ssh routes through the OpenSSH alias, not ``coder ssh``."""

    def test_host_alias_matches_coder_config_ssh_default(self) -> None:
        # `coder config-ssh` writes `Host coder.*` by default; the alias must match.
        assert coder._ssh_host_alias("devbox-foo") == "coder.devbox-foo"

    def test_execs_ssh_with_coder_host_alias(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(coder.os, "execvp", lambda file, args: captured.append((file, args)))

        coder.ssh_replace("devbox-foo")

        assert captured == [("ssh", ["ssh", coder._ssh_host_alias("devbox-foo")])]


class TestDevboxExec:
    @pytest.mark.parametrize(
        "flags, remote_command",
        [
            ([], "pnpm exec jest 'a b.test.ts'"),
            (
                ["--flox"],
                f"cd {coder.REMOTE_REPO_PATH} && exec flox activate -- pnpm exec jest 'a b.test.ts'",
            ),
        ],
    )
    def test_runs_command_on_the_box(
        self, monkeypatch: pytest.MonkeyPatch, flags: list[str], remote_command: str
    ) -> None:
        captured: list[list[str]] = []
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-foo", []))
        monkeypatch.setattr(devbox_cli, "coder_ssh_alias_configured", lambda name: True)
        monkeypatch.setattr(coder.os, "execvp", lambda file, args: captured.append(args))

        result = runner.invoke(cli, ["devbox:exec", *flags, "--", "pnpm", "exec", "jest", "a b.test.ts"])

        assert result.exit_code == 0, result.output
        assert captured == [["ssh", "coder.devbox-foo", remote_command]]


class TestDevboxClaudeCommands:
    @pytest.fixture(autouse=True)
    def _stub_runtime(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-foo", []))
        monkeypatch.setattr(devbox_cli, "coder_ssh_alias_configured", lambda name: True)

    @pytest.mark.parametrize("delete_secret", [True, False])
    def test_login_offers_to_delete_token_secret_then_opens_interactive_login(
        self, monkeypatch: pytest.MonkeyPatch, delete_secret: bool
    ) -> None:
        exec_args: list[list[str]] = []
        deleted: list[str] = []
        monkeypatch.setattr(devbox_cli, "server_supports_user_secrets", lambda: True)
        monkeypatch.setattr(devbox_cli, "has_claude_oauth_secret", lambda: True)
        monkeypatch.setattr(
            devbox_cli,
            "delete_user_secret",
            lambda name: deleted.append(name) or subprocess.CompletedProcess([], 0, "", ""),
        )
        monkeypatch.setattr(coder.os, "execvp", lambda file, args: exec_args.append(args))

        result = runner.invoke(cli, ["devbox:claude:login"], input="y\n" if delete_secret else "n\n")

        assert result.exit_code == 0, result.output
        assert deleted == (["CLAUDE_CODE_OAUTH_TOKEN"] if delete_secret else [])
        assert exec_args == [["ssh", "-t", "coder.devbox-foo", "bash -lc 'claude auth login'"]]

    def test_login_refuses_another_users_box(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "is_own_default_target", lambda target: False)

        result = runner.invoke(cli, ["devbox:claude:login", "@alice"])

        assert result.exit_code != 0
        assert "your own devbox" in result.output

    def test_status_prints_only_login_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        status = {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "email": "jane@example.com",
            "orgName": "Example Org",
            "subscriptionType": "max",
            "configDirectory": "/home/coder/.claude",
            "loginExpiresAt": "2027-01-01T00:00:00Z",
        }
        commands: list[list[str]] = []
        monkeypatch.setattr(
            devbox_cli,
            "run_in_workspace",
            lambda name, command, timeout: (
                commands.append(command)
                or subprocess.CompletedProcess([], 0, "banner from a login profile\n" + json.dumps(status), "")
            ),
        )

        result = runner.invoke(cli, ["devbox:claude:status"])

        assert result.exit_code == 0, result.output
        assert commands == [["bash", "-lc", "claude auth status --json"]]
        assert "jane@example.com" in result.output
        assert "Example Org" in result.output
        assert "max" in result.output
        assert "/home/coder/.claude" not in result.output
        assert "2027" not in result.output

    def test_status_fails_when_the_box_does_not_answer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli,
            "run_in_workspace",
            lambda name, command, timeout: subprocess.CompletedProcess([], 255, "", "Connection refused"),
        )

        result = runner.invoke(cli, ["devbox:claude:status"])

        assert result.exit_code != 0
        assert "Couldn't read the Claude Code login" in result.output


class TestSetupGitSigning:
    """Test the Git commit signing step in devbox:setup.

    Identity-agent threading into ssh config is not the wizard's job -- the
    top-level ``devbox_setup`` resolves and applies it via ``ssh -G`` on every
    run. The wizard only writes the user secret.
    """

    PUBLIC_KEY = "ssh-ed25519 AAAAC3 user@host"
    AGENT_SOCKET = "/tmp/test-agent.sock"

    def _patch_local_config(
        self, monkeypatch: pytest.MonkeyPatch, *, key: str | None, agent: str | None, secure_enclave: bool = False
    ) -> None:
        monkeypatch.setattr(devbox_cli, "signs_with_secure_enclave_key", lambda: secure_enclave)
        monkeypatch.setattr(devbox_cli, "_resolve_local_signing_key", lambda: key)
        monkeypatch.setattr(devbox_cli, "_resolve_local_identity_agent_for_coder", lambda: agent)
        monkeypatch.setattr(devbox_cli, "_forwarded_agent_socket", lambda: None)
        monkeypatch.setattr(
            devbox_cli,
            "_diagnose_signing_agent",
            lambda: devbox_cli.SigningAgentStatus(bool(agent), agent or "no agent"),
        )

    def test_skips_when_secret_already_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "user_secret_exists", lambda name: True)
        upserts: list[tuple[str, str, str | None]] = []
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, env_name=None, description=None: upserts.append((name, value, env_name)),
        )

        devbox_cli.maybe_configure_git_signing(None)

        assert upserts == []

    def test_pushes_local_signing_key_to_user_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "user_secret_exists", lambda name: False)
        self._patch_local_config(monkeypatch, key=self.PUBLIC_KEY, agent=self.AGENT_SOCKET)
        upserts: list[tuple[str, str, str | None]] = []
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, env_name=None, description=None: upserts.append((name, value, env_name)),
        )

        devbox_cli.maybe_configure_git_signing(None)

        assert upserts == [(coder.GIT_SIGNING_KEY_SECRET, self.PUBLIC_KEY, coder.GIT_SIGNING_KEY_SECRET)]

    def test_explicit_reconfigure_overrides_existing_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "user_secret_exists", lambda name: True)
        self._patch_local_config(monkeypatch, key=self.PUBLIC_KEY, agent=self.AGENT_SOCKET)
        upserts: list[tuple[str, str, str | None]] = []
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, env_name=None, description=None: upserts.append((name, value, env_name)),
        )

        devbox_cli.maybe_configure_git_signing(True)

        assert upserts == [(coder.GIT_SIGNING_KEY_SECRET, self.PUBLIC_KEY, coder.GIT_SIGNING_KEY_SECRET)]

    @pytest.mark.parametrize(
        "key, secure_enclave",
        [(None, False), ("sk-ecdsa-sha2-nistp256@openssh.com AAAANEW ssh:", True)],
        ids=["unset", "secure_enclave"],
    )
    def test_skips_when_the_local_key_cannot_sign_on_a_devbox(
        self, monkeypatch: pytest.MonkeyPatch, key: str | None, secure_enclave: bool
    ) -> None:
        monkeypatch.setattr(devbox_cli, "user_secret_exists", lambda name: False)
        self._patch_local_config(monkeypatch, key=key, agent=self.AGENT_SOCKET, secure_enclave=secure_enclave)
        upserts: list[tuple[str, str, str | None]] = []
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, env_name=None, description=None: upserts.append((name, value, env_name)),
        )

        devbox_cli.maybe_configure_git_signing(None)

        assert upserts == []

    @pytest.mark.parametrize(
        "github_keys, expected_upserts",
        [
            (
                [{"id": 1, "title": "Laptop agent key", "key": "ssh-ed25519 AAAAAGENT"}],
                [(coder.GIT_SIGNING_KEY_SECRET, "ssh-ed25519 AAAAAGENT", coder.GIT_SIGNING_KEY_SECRET)],
            ),
            ([{"id": 2, "title": "Other key", "key": "ssh-ed25519 AAAAOTHER"}], []),
        ],
        ids=["agent_key_registered_for_signing", "no_matching_signing_key"],
    )
    def test_secure_enclave_falls_back_to_an_agent_key_registered_on_github(
        self,
        monkeypatch: pytest.MonkeyPatch,
        github_keys: list[dict[str, object]],
        expected_upserts: list[tuple[str, str, str | None]],
    ) -> None:
        monkeypatch.setattr(devbox_cli, "user_secret_exists", lambda name: False)
        self._patch_local_config(monkeypatch, key=None, agent=self.AGENT_SOCKET, secure_enclave=True)
        monkeypatch.setattr(devbox_cli, "_forwarded_agent_socket", lambda: self.AGENT_SOCKET)

        monkeypatch.setenv("GH_TOKEN", "app-token-for-another-account")
        gh_calls: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["ssh-add", "-L"]:
                return subprocess.CompletedProcess(args, 0, "ssh-ed25519 AAAAAGENT laptop\nssh-rsa AAAARSA old\n", "")
            if args[0] == "gh":
                assert "GH_TOKEN" not in kwargs["env"]
                gh_calls.append(args)
                if args[:3] == ["gh", "api", "user"]:
                    return subprocess.CompletedProcess(args, 0, "jane\n", "")
                return subprocess.CompletedProcess(args, 0, json.dumps(github_keys), "")
            raise AssertionError(f"unexpected command: {args}")

        monkeypatch.setattr(devbox_cli.subprocess, "run", fake_run)
        monkeypatch.setattr(devbox_cli.click, "confirm", lambda *a, **kw: True)
        upserts: list[tuple[str, str, str | None]] = []
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, env_name=None, description=None: upserts.append((name, value, env_name)),
        )

        devbox_cli.maybe_configure_git_signing(None)

        assert gh_calls[-1] == ["gh", "api", "users/jane/ssh_signing_keys"]
        assert upserts == expected_upserts

    def test_rejects_rsa_keys_per_handbook(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "user_secret_exists", lambda name: False)
        self._patch_local_config(monkeypatch, key="ssh-rsa AAAAB3 old@host", agent=self.AGENT_SOCKET)
        upserts: list[tuple[str, str, str | None]] = []
        monkeypatch.setattr(
            devbox_cli,
            "upsert_user_secret",
            lambda name, value, env_name=None, description=None: upserts.append((name, value, env_name)),
        )

        devbox_cli.maybe_configure_git_signing(None)

        assert upserts == []


class TestMutagenReleaseUrl:
    """Test the platform -> mutagen release URL mapping."""

    @pytest.mark.parametrize(
        "system, machine, expected_suffix",
        [
            ("Darwin", "arm64", "mutagen_darwin_arm64_v0.18.1.tar.gz"),
            ("Darwin", "x86_64", "mutagen_darwin_amd64_v0.18.1.tar.gz"),
            ("Linux", "x86_64", "mutagen_linux_amd64_v0.18.1.tar.gz"),
            ("Linux", "aarch64", "mutagen_linux_arm64_v0.18.1.tar.gz"),
        ],
    )
    def test_url_per_platform(
        self, monkeypatch: pytest.MonkeyPatch, system: str, machine: str, expected_suffix: str
    ) -> None:
        monkeypatch.setattr(devbox_mutagen.platform, "system", lambda: system)
        monkeypatch.setattr(devbox_mutagen.platform, "machine", lambda: machine)
        url = devbox_mutagen._mutagen_release_url()
        assert url.endswith(expected_suffix)
        assert url.startswith("https://github.com/mutagen-io/mutagen/releases/download/")

    def test_unsupported_os_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_mutagen.platform, "system", lambda: "Windows")
        monkeypatch.setattr(devbox_mutagen.platform, "machine", lambda: "amd64")
        with pytest.raises(SystemExit):
            devbox_mutagen._mutagen_release_url()

    def test_unsupported_arch_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_mutagen.platform, "system", lambda: "Linux")
        monkeypatch.setattr(devbox_mutagen.platform, "machine", lambda: "riscv64")
        with pytest.raises(SystemExit):
            devbox_mutagen._mutagen_release_url()


class TestMutagenInstall:
    """Test the install + version-pinning flow for the managed mutagen binary."""

    def _pin_platform(self, monkeypatch: pytest.MonkeyPatch, payload: bytes) -> None:
        """Force a supported platform and pin its checksum to ``payload``'s hash."""
        monkeypatch.setattr(devbox_mutagen.platform, "system", lambda: "Linux")
        monkeypatch.setattr(devbox_mutagen.platform, "machine", lambda: "x86_64")
        monkeypatch.setattr(
            devbox_mutagen, "_MUTAGEN_SHA256", {("linux", "amd64"): hashlib.sha256(payload).hexdigest()}
        )

    def test_install_verifies_checksum_then_extracts(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        managed = tmp_path / "bin"
        monkeypatch.setattr(devbox_mutagen, "_MANAGED_MUTAGEN_DIR", managed)
        payload = b"fake-mutagen-tarball"
        self._pin_platform(monkeypatch, payload)

        calls: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[0] == "curl":
                out = Path(args[args.index("-o") + 1])
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(payload)
            elif args[0] == "tar":
                (managed / "mutagen").touch()
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(devbox_mutagen.subprocess, "run", fake_run)

        devbox_mutagen._install_mutagen()

        # curl downloads first, tar extracts only after the checksum passes.
        assert [c[0] for c in calls] == ["curl", "tar"]
        assert "mutagen" in calls[1] and "mutagen-agents.tar.gz" in calls[1]
        assert (managed / "mutagen").is_file()
        # the downloaded tarball is cleaned up after extraction.
        assert not list(managed.glob("*.tar.gz"))

    def test_install_aborts_on_checksum_mismatch(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        managed = tmp_path / "bin"
        monkeypatch.setattr(devbox_mutagen, "_MANAGED_MUTAGEN_DIR", managed)
        self._pin_platform(monkeypatch, b"expected")

        calls: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[0] == "curl":
                out = Path(args[args.index("-o") + 1])
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"tampered")
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(devbox_mutagen.subprocess, "run", fake_run)

        with pytest.raises(SystemExit):
            devbox_mutagen._install_mutagen()

        # tar must never run on an unverified tarball, and nothing is left on disk.
        assert [c[0] for c in calls] == ["curl"]
        assert not (managed / "mutagen").exists()
        assert not list(managed.glob("*.tar.gz"))

    def test_install_fails_when_no_pinned_checksum(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(devbox_mutagen, "_MANAGED_MUTAGEN_DIR", tmp_path / "bin")
        monkeypatch.setattr(devbox_mutagen.platform, "system", lambda: "Linux")
        monkeypatch.setattr(devbox_mutagen.platform, "machine", lambda: "x86_64")
        monkeypatch.setattr(devbox_mutagen, "_MUTAGEN_SHA256", {})

        ran: list[list[str]] = []
        monkeypatch.setattr(
            devbox_mutagen.subprocess,
            "run",
            lambda args, **kw: ran.append(args) or subprocess.CompletedProcess(args, 0, "", ""),
        )

        with pytest.raises(SystemExit):
            devbox_mutagen._install_mutagen()
        assert ran == []  # bail before any download

    def test_install_fails_when_binary_missing_after_install(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        managed = tmp_path / "bin"
        monkeypatch.setattr(devbox_mutagen, "_MANAGED_MUTAGEN_DIR", managed)
        payload = b"valid-tarball"
        self._pin_platform(monkeypatch, payload)

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if args[0] == "curl":
                out = Path(args[args.index("-o") + 1])
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(payload)
            # tar reports success but extracts nothing.
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(devbox_mutagen.subprocess, "run", fake_run)

        with pytest.raises(SystemExit):
            devbox_mutagen._install_mutagen()

    def test_ensure_skips_install_when_version_matches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_mutagen, "mutagen_installed", lambda: True)
        monkeypatch.setattr(devbox_mutagen, "get_installed_mutagen_version", lambda: devbox_mutagen._MUTAGEN_VERSION)
        installed: list[bool] = []
        monkeypatch.setattr(devbox_mutagen, "_install_mutagen", lambda **kw: installed.append(True))

        devbox_mutagen.ensure_mutagen_installed()
        assert installed == []

    def test_ensure_reinstalls_on_version_mismatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_mutagen, "mutagen_installed", lambda: True)
        monkeypatch.setattr(devbox_mutagen, "get_installed_mutagen_version", lambda: "0.17.0")
        installed: list[bool] = []
        monkeypatch.setattr(devbox_mutagen, "_install_mutagen", lambda **kw: installed.append(True))

        devbox_mutagen.ensure_mutagen_installed()
        assert installed == [True]

    def test_ensure_reinstalls_when_version_unreadable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Binary present but `mutagen version` fails (corrupt download) -> reinstall.
        monkeypatch.setattr(devbox_mutagen, "mutagen_installed", lambda: True)
        monkeypatch.setattr(devbox_mutagen, "get_installed_mutagen_version", lambda: None)
        installed: list[bool] = []
        monkeypatch.setattr(devbox_mutagen, "_install_mutagen", lambda **kw: installed.append(True))

        devbox_mutagen.ensure_mutagen_installed()
        assert installed == [True]


class TestMutagenSyncWrappers:
    """Test the thin subprocess wrappers around `mutagen sync ...`."""

    def test_sync_create_builds_one_way_safe_argv(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        captured: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(devbox_mutagen, "_run", fake_run)

        config_path = tmp_path / "mutagen.yml"
        config_path.write_text("sync:\n")
        devbox_mutagen.sync_create(
            name="ph-devbox-test-user",
            src="/local",
            dst="coder.devbox-test-user:/home/coder/posthog",
            config_path=config_path,
            labels={"hogli-workspace": "devbox-test-user"},
        )

        assert len(captured) == 1
        args = captured[0]
        # Design invariant: never run in two-way modes. Local is source of truth.
        assert "--mode" in args and args[args.index("--mode") + 1] == "one-way-safe"
        assert "--ignore-vcs" in args
        assert "--name" in args and args[args.index("--name") + 1] == "ph-devbox-test-user"
        assert "--label" in args and args[args.index("--label") + 1] == "hogli-workspace=devbox-test-user"
        assert args[-2:] == ["/local", "coder.devbox-test-user:/home/coder/posthog"]

    def test_sync_list_returns_empty_when_mutagen_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_mutagen, "mutagen_installed", lambda: False)
        assert devbox_mutagen.sync_list(label_selector="hogli-workspace=devbox-test-user") == []

    def test_sync_list_parses_json_template_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_mutagen, "mutagen_installed", lambda: True)
        sessions = [{"name": "ph-devbox-test-user", "paused": False, "status": "watching"}]
        monkeypatch.setattr(
            devbox_mutagen,
            "_run",
            lambda args, **kw: subprocess.CompletedProcess(args, 0, json.dumps(sessions), ""),
        )
        assert devbox_mutagen.sync_list(label_selector="hogli-workspace=devbox-test-user") == sessions

    def test_sync_list_returns_empty_on_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_mutagen, "mutagen_installed", lambda: True)
        monkeypatch.setattr(
            devbox_mutagen,
            "_run",
            lambda args, **kw: subprocess.CompletedProcess(args, 1, "", "no sessions"),
        )
        assert devbox_mutagen.sync_list(label_selector="missing") == []

    def test_lifecycle_uses_label_selector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[list[str]] = []
        # _label_op short-circuits when no session matches, so present one.
        monkeypatch.setattr(devbox_mutagen, "sync_list", lambda **kw: [{"name": "ph-x"}])
        monkeypatch.setattr(
            devbox_mutagen,
            "_run",
            lambda args, **kw: captured.append(args) or subprocess.CompletedProcess(args, 0, "", ""),
        )
        devbox_mutagen.sync_terminate("hogli-workspace=devbox-test-user")
        devbox_mutagen.sync_pause("hogli-workspace=devbox-test-user")
        devbox_mutagen.sync_resume("hogli-workspace=devbox-test-user")
        devbox_mutagen.sync_flush("hogli-workspace=devbox-test-user")
        verbs = [args[2] for args in captured]
        assert verbs == ["terminate", "pause", "resume", "flush"]
        for args in captured:
            assert "--label-selector" in args
            assert args[args.index("--label-selector") + 1] == "hogli-workspace=devbox-test-user"

    def test_terminate_swallows_no_sessions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A session matches the precheck but vanishes before the op runs (race):
        # mutagen exits 1 with a "no sessions" message, which must be swallowed.
        monkeypatch.setattr(devbox_mutagen, "sync_list", lambda **kw: [{"name": "ph-x"}])
        monkeypatch.setattr(
            devbox_mutagen,
            "_run",
            lambda args, **kw: subprocess.CompletedProcess(args, 1, "", "No sessions found"),
        )
        # Should not raise -- "no sessions" matching the selector is the expected
        # state when destroying a workspace without an active sync.
        devbox_mutagen.sync_terminate("hogli-workspace=missing")

    def test_label_op_noops_when_mutagen_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Lifecycle flags skip the install step, so a machine that never synced
        # must no-op rather than crash with FileNotFoundError from subprocess.
        monkeypatch.setattr(devbox_mutagen, "mutagen_installed", lambda: False)

        def fail_run(*a: object, **kw: object) -> subprocess.CompletedProcess[str]:
            raise AssertionError("_run must not be invoked when mutagen is absent")

        monkeypatch.setattr(devbox_mutagen, "_run", fail_run)
        # No exception, no subprocess.
        devbox_mutagen.sync_terminate("hogli-workspace=devbox-test-user")
        devbox_mutagen.sync_pause("hogli-workspace=devbox-test-user")


class TestKeepaliveShim:
    """Test the ssh keepalive shim that keeps sync alive across DERP path resets.

    mutagen hardcodes `-oServerAliveCountMax=1`; a single missed keepalive during
    a Tailscale path reset kills the sync. The shim rewrites the count upward and
    is wired into the daemon via MUTAGEN_SSH_PATH (see mutagen.py).
    """

    def test_run_injects_mutagen_ssh_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Any daemon mutagen auto-starts as a child of _run inherits this env --
        # the only channel that reaches the ssh-spawning daemon.
        captured: dict[str, object] = {}

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["env"] = kwargs.get("env")
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(devbox_mutagen.subprocess, "run", fake_run)
        monkeypatch.setattr(devbox_mutagen, "_mutagen_bin", lambda: "/x/mutagen")

        devbox_mutagen._run(["mutagen", "version"])

        env = captured["env"]
        assert isinstance(env, dict)
        assert env["MUTAGEN_SSH_PATH"] == str(devbox_mutagen._SSH_SHIM_DIR)

    @pytest.mark.parametrize(
        "target, bumped",
        [("coder.devbox-test-user", True), ("hogland.wt-test", True), ("nobody@127.0.0.1", False)],
        ids=["devbox-host-bumped", "hogland-host-bumped-with-config", "non-devbox-host-untouched"],
    )
    def test_shim_rewrites_ssh_options_only_for_devbox_hosts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: str, bumped: bool
    ) -> None:
        # End-to-end of the generated shim script: run it like mutagen would and
        # assert it bumps the keepalive ONLY for a coder.* (devbox) target, while
        # passing every other argument (and every non-devbox invocation) verbatim.
        shim_dir = tmp_path / "shim"
        log = tmp_path / "args.log"
        fake = tmp_path / "fakessh"
        fake.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > '" + str(log) + "'\n")
        fake.chmod(0o755)

        monkeypatch.setattr(devbox_mutagen, "_SSH_SHIM_DIR", shim_dir)
        monkeypatch.setattr(devbox_mutagen, "_resolve_real_ssh", lambda name: str(fake))
        devbox_mutagen.ensure_ssh_shim()

        incoming = [
            "-oConnectTimeout=5",
            "-oServerAliveInterval=10",
            "-oServerAliveCountMax=1",
            target,
            ".mutagen/agents/0.18.1/mutagen-agent",
            "synchronizer",
            "--log-level=info",
        ]
        result = subprocess.run([str(shim_dir / "ssh"), *incoming], capture_output=True, text=True)
        assert result.returncode == 0

        forwarded = log.read_text().splitlines()
        if bumped:
            rewrites = {
                "-oServerAliveCountMax=": f"-oServerAliveCountMax={devbox_mutagen._KEEPALIVE_COUNT}",
                "-oConnectTimeout=": f"-oConnectTimeout={devbox_mutagen._CONNECT_TIMEOUT_SECONDS}",
            }
            expected = [next((v for k, v in rewrites.items() if a.startswith(k)), a) for a in incoming]
            if target.startswith("hogland."):
                expected = ["-F", str(devbox_mutagen.hogland_ssh_config_path()), *expected]
            assert forwarded == expected
            assert "-oServerAliveCountMax=1" not in forwarded
            assert "-oConnectTimeout=5" not in forwarded
        else:
            # Non-devbox ssh must pass through byte-for-byte, keepalive included.
            assert forwarded == incoming

    @pytest.mark.parametrize(
        "target, disabled",
        [("coder.devbox-test-user", True), ("nobody@127.0.0.1", False)],
        ids=["devbox-host-disabled", "non-devbox-host-untouched"],
    )
    def test_shim_disables_coder_autostart_only_for_devbox_hosts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: str, disabled: bool
    ) -> None:
        shim_dir = tmp_path / "shim"
        log = tmp_path / "env.log"
        fake = tmp_path / "fakessh"
        fake.write_text(
            "#!/usr/bin/env bash\nprintf '%s' \"${CODER_SSH_DISABLE_AUTOSTART-unset}\" > '" + str(log) + "'\n"
        )
        fake.chmod(0o755)

        monkeypatch.setattr(devbox_mutagen, "_SSH_SHIM_DIR", shim_dir)
        monkeypatch.setattr(devbox_mutagen, "_resolve_real_ssh", lambda name: str(fake))
        devbox_mutagen.ensure_ssh_shim()

        env = {k: v for k, v in os.environ.items() if k != "CODER_SSH_DISABLE_AUTOSTART"}
        result = subprocess.run(
            [str(shim_dir / "ssh"), "-oServerAliveCountMax=1", target, "true"], capture_output=True, text=True, env=env
        )

        assert result.returncode == 0
        assert log.read_text() == ("true" if disabled else "unset")

    def test_ensure_ssh_shim_writes_both_executables_and_is_idempotent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        shim_dir = tmp_path / "shim"
        monkeypatch.setattr(devbox_mutagen, "_SSH_SHIM_DIR", shim_dir)
        monkeypatch.setattr(devbox_mutagen, "_resolve_real_ssh", lambda name: f"/usr/bin/{name}")

        devbox_mutagen.ensure_ssh_shim()
        ssh, scp = shim_dir / "ssh", shim_dir / "scp"
        assert ssh.exists() and scp.exists()
        # Owner-only: the daemon execs these, so no group/other access (0o700).
        assert ssh.stat().st_mode & 0o777 == 0o700
        assert scp.stat().st_mode & 0o777 == 0o700
        assert shim_dir.stat().st_mode & 0o077 == 0  # dir not group/other accessible
        assert f"-oServerAliveCountMax={devbox_mutagen._KEEPALIVE_COUNT}" in ssh.read_text()
        assert 'exec "/usr/bin/scp"' in scp.read_text()

        # Unchanged content must not rewrite the file (cheap, mtime-stable re-run).
        before = ssh.stat().st_mtime_ns
        devbox_mutagen.ensure_ssh_shim()
        assert ssh.stat().st_mtime_ns == before

    def test_write_owner_only_creates_0700_regardless_of_umask(self, tmp_path: Path) -> None:
        # The shim must be owner-only from creation, not via a post-write chmod
        # (which leaves a brief world-readable window). A permissive umask that
        # would make a plain write 0o666 must still yield 0o700.
        target = tmp_path / "ssh"
        old_umask = os.umask(0)
        try:
            devbox_mutagen._write_owner_only(target, "#!/bin/sh\n")
        finally:
            os.umask(old_umask)
        assert target.read_text() == "#!/bin/sh\n"
        assert target.stat().st_mode & 0o777 == 0o700
        assert not list(tmp_path.glob(".*.tmp"))  # temp renamed away, no leftover

    def test_resolve_real_ssh_never_returns_the_shim_dir(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        # A shim-dir ssh on PATH must never be picked, or the shim re-invokes
        # itself forever. Force the PATH fallback by hiding standard locations.
        shim_dir = tmp_path / "shim"
        shim_dir.mkdir()
        (shim_dir / "ssh").write_text("#!/bin/sh\n")
        monkeypatch.setattr(devbox_mutagen, "_SSH_SHIM_DIR", shim_dir)
        monkeypatch.setattr(devbox_mutagen.os.path, "isfile", lambda p: False)
        monkeypatch.setenv("PATH", str(shim_dir))

        # Only the shim dir is on PATH and it's excluded, so nothing resolves and
        # we fall back to the bare name -- crucially, never the shim's own ssh.
        assert devbox_mutagen._resolve_real_ssh("ssh") == "ssh"

    def test_daemon_uses_shim_matches_on_env(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(devbox_mutagen, "_daemon_pids", lambda: [111, 222])
        monkeypatch.setattr(
            devbox_mutagen,
            "_daemon_ssh_path",
            lambda pid: str(tmp_path) if pid == 222 else None,
        )
        assert devbox_mutagen._daemon_uses_shim(tmp_path) is True

        monkeypatch.setattr(devbox_mutagen, "_daemon_ssh_path", lambda pid: "/other")
        assert devbox_mutagen._daemon_uses_shim(tmp_path) is False

    @pytest.mark.parametrize(
        "ps_output, expected",
        [
            # `ps eww` env is space-delimited; a value with a space must not be
            # truncated, whether it's followed by another entry or ends the line.
            (
                "/Users/John Doe/.hogli/bin/mutagen daemon run "
                "XPC_SERVICE_NAME=0 MUTAGEN_SSH_PATH=/Users/John Doe/.hogli/mutagen-ssh-shim FOO=bar\n",
                "/Users/John Doe/.hogli/mutagen-ssh-shim",
            ),
            (
                "/x/mutagen daemon run MUTAGEN_SSH_PATH=/Users/John Doe/.hogli/mutagen-ssh-shim\n",
                "/Users/John Doe/.hogli/mutagen-ssh-shim",
            ),
            (
                "/x/mutagen daemon run MUTAGEN_SSH_PATH=/home/u/.hogli/mutagen-ssh-shim X=1\n",
                "/home/u/.hogli/mutagen-ssh-shim",
            ),
            ("/x/mutagen daemon run XPC_SERVICE_NAME=0\n", None),
        ],
        ids=["spaced-mid", "spaced-last", "plain", "absent"],
    )
    def test_daemon_ssh_path_parses_ps_env_with_spaces(
        self, monkeypatch: pytest.MonkeyPatch, ps_output: str, expected: str | None
    ) -> None:
        monkeypatch.setattr(devbox_mutagen.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(
            devbox_mutagen.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(a, 0, ps_output, ""),
        )
        assert devbox_mutagen._daemon_ssh_path(123) == expected

    def test_ensure_daemon_fast_path_does_not_touch_daemon(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(devbox_mutagen, "ensure_ssh_shim", lambda: tmp_path)
        monkeypatch.setattr(devbox_mutagen, "_daemon_uses_shim", lambda d: True)

        def fail_run(*a: object, **k: object) -> subprocess.CompletedProcess[str]:
            raise AssertionError("daemon must not be reset when the shim is already active")

        monkeypatch.setattr(devbox_mutagen, "_run", fail_run)
        devbox_mutagen.ensure_daemon_with_shim()  # no exception, no daemon churn

    def test_ensure_daemon_resets_when_shim_inactive(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        # A registered/launchd daemon's env can't carry the shim, so it must be
        # stopped, unregistered (so the restart forks an env-inheriting child),
        # then started fresh -- in that order.
        monkeypatch.setattr(devbox_mutagen, "ensure_ssh_shim", lambda: tmp_path)
        monkeypatch.setattr(devbox_mutagen, "_daemon_uses_shim", lambda d: False)
        calls: list[list[str]] = []
        monkeypatch.setattr(
            devbox_mutagen,
            "_run",
            lambda args, **k: calls.append(args[1:]) or subprocess.CompletedProcess(args, 0, "", ""),
        )

        devbox_mutagen.ensure_daemon_with_shim()

        assert calls == [["daemon", "stop"], ["daemon", "unregister"], ["daemon", "start"]]

    def test_ensure_daemon_warns_when_start_fails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(devbox_mutagen, "ensure_ssh_shim", lambda: tmp_path)
        monkeypatch.setattr(devbox_mutagen, "_daemon_uses_shim", lambda d: False)
        monkeypatch.setattr(
            devbox_mutagen,
            "_run",
            lambda args, **k: subprocess.CompletedProcess(args, 1, "", "boom"),
        )

        devbox_mutagen.ensure_daemon_with_shim()

        out = capsys.readouterr().out
        assert "keepalive shim" in out


class TestConflictCount:
    """Test that conflict counts include mutagen's truncated remainder."""

    @pytest.mark.parametrize(
        "session, expected",
        [
            # mutagen caps the inline list at 10 and reports the rest separately.
            ({"conflicts": [{}, {}], "excludedConflicts": 31}, 33),
            ({"conflicts": [], "excludedConflicts": 0}, 0),
            ({"conflicts": [{}]}, 1),  # no excludedConflicts key at all
            ({}, 0),
            ({"conflicts": [{}, {}], "excludedConflicts": "garbage"}, 2),  # falls back to shown
        ],
    )
    def test_sums_shown_and_excluded(self, session: dict, expected: int) -> None:
        assert devbox_mutagen.conflict_count(session) == expected


class TestWorkspaceLabels:
    """The create-side labels and the lookup-side selector must share one key."""

    def test_labels_and_selector_agree(self) -> None:
        labels = devbox_mutagen.workspace_labels("devbox-test-user")
        selector = devbox_mutagen.workspace_label_selector("devbox-test-user")
        assert labels == {"hogli-workspace": "devbox-test-user"}
        # Selector is exactly `key=value` for the single create-side label.
        ((key, value),) = labels.items()
        assert selector == f"{key}={value}"


class TestEnsureUserMutagenConfig:
    """Test that the user-side mutagen.yml is seeded from the packaged defaults."""

    def test_copies_defaults_when_absent(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        target = tmp_path / "mutagen.yml"
        monkeypatch.setattr(devbox_mutagen, "_USER_CONFIG_PATH", target)

        result = devbox_mutagen.ensure_user_mutagen_config()

        assert result == target
        assert target.is_file()
        contents = target.read_text()
        assert "one-way-safe" in contents
        # Lockfiles must NOT be ignored -- they need to reach the devbox so the
        # AMI's prewarmed deps can be reconciled on next start.
        assert "pnpm-lock.yaml" not in contents
        assert "uv.lock" not in contents
        assert "Cargo.lock" not in contents
        # The worktree `.git` *file* must be ignored (`vcs: true` only catches the
        # `.git/` directory). The flox venv lives under `.flox/cache`, so only
        # flox's machine-local subdirs are ignored -- NOT all of `.flox` (that
        # would drop the tracked `.flox/env` definition) and NOT the
        # hand-maintained `common/hogql_parser` C++ sources.
        assert "'.git'" in contents
        assert "'.flox/cache'" in contents
        assert "\n                - '.flox'\n" not in contents
        assert "'common/hogql_parser'" not in contents

    def test_preserves_existing_config(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        target = tmp_path / "mutagen.yml"
        target.write_text("custom: contents\n")
        monkeypatch.setattr(devbox_mutagen, "_USER_CONFIG_PATH", target)

        devbox_mutagen.ensure_user_mutagen_config()

        assert target.read_text() == "custom: contents\n"

    def test_refreshes_unmodified_copy_when_defaults_change(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        target = tmp_path / "mutagen.yml"
        monkeypatch.setattr(devbox_mutagen, "_USER_CONFIG_PATH", target)
        devbox_mutagen.ensure_user_mutagen_config()
        original = target.read_text()

        # Simulate a shipped bump to the packaged defaults.
        new_defaults = tmp_path / "new_defaults.yml"
        new_defaults.write_text(original + "\n# new ignore added upstream\n")
        monkeypatch.setattr(devbox_mutagen, "_PACKAGED_DEFAULTS", new_defaults)

        devbox_mutagen.ensure_user_mutagen_config()
        # An untouched copy is refreshed in place rather than left stale.
        assert target.read_text() == original + "\n# new ignore added upstream\n"

    def test_does_not_clobber_user_edits_on_defaults_change(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        target = tmp_path / "mutagen.yml"
        monkeypatch.setattr(devbox_mutagen, "_USER_CONFIG_PATH", target)
        devbox_mutagen.ensure_user_mutagen_config()

        target.write_text("# my hand-tuned ignores\n")  # user edits their copy
        new_defaults = tmp_path / "new_defaults.yml"
        new_defaults.write_text("sync: {}\n# new ignore added upstream\n")
        monkeypatch.setattr(devbox_mutagen, "_PACKAGED_DEFAULTS", new_defaults)

        devbox_mutagen.ensure_user_mutagen_config()
        assert target.read_text() == "# my hand-tuned ignores\n"  # preserved


class TestDevboxSyncCommand:
    """Test the devbox:sync orchestrator."""

    def test_status_prints_sessions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_sync, "resolve_workspace_name", lambda ws: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_sync.mutagen,
            "sync_list",
            lambda label_selector=None: [{"name": "ph-devbox-test-user", "status": "watching"}],
        )
        result = runner.invoke(cli, ["devbox:sync", "--status"])
        assert result.exit_code == 0, result.output
        assert "ph-devbox-test-user" in result.output

    def test_json_emits_summary_with_true_conflict_total(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_sync, "resolve_workspace_name", lambda ws: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_sync.mutagen,
            "sync_list",
            lambda label_selector=None: [
                {
                    "name": "ph-devbox-test-user",
                    "status": "watching",
                    "paused": False,
                    "conflicts": [{"root": "a.py"}, {"root": "b.py"}],
                    "excludedConflicts": 31,
                    "alpha": {"path": "/local"},
                    "beta": {"path": "coder.devbox-test-user:/home/coder/posthog"},
                }
            ],
        )
        result = runner.invoke(cli, ["devbox:sync", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert len(payload) == 1
        session = payload[0]
        # The whole point of the fix: 2 shown + 31 excluded, not a capped 2.
        assert session["conflicts"] == 33
        assert session["conflictPaths"] == ["a.py", "b.py"]
        assert session["state"] == "watching"
        assert session["beta"] == "coder.devbox-test-user:/home/coder/posthog"

    def test_json_rejects_lifecycle_combo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_sync, "resolve_workspace_name", lambda ws: ("devbox-test-user", []))
        result = runner.invoke(cli, ["devbox:sync", "--json", "--terminate"])
        assert result.exit_code != 0
        assert "json" in result.output.lower()

    def test_rejects_shared_at_user_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Syncing onto someone else's box would push your checkout over theirs;
        # the guard must fire before any resolution/create work.
        def boom(*a: object, **kw: object) -> tuple[str, None]:
            raise AssertionError("resolve_workspace_name must not run for @user targets")

        monkeypatch.setattr(devbox_sync, "resolve_workspace_name", boom)
        result = runner.invoke(cli, ["devbox:sync", "@alice/api"])
        assert result.exit_code != 0
        assert "@user" in result.output or "own devboxes" in result.output

    def test_terminate_invokes_label_scoped_terminate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_sync, "resolve_workspace_name", lambda ws: ("devbox-test-user", []))
        captured: list[str] = []
        monkeypatch.setattr(devbox_sync.mutagen, "sync_terminate", lambda sel: captured.append(sel))

        result = runner.invoke(cli, ["devbox:sync", "--terminate"])

        assert result.exit_code == 0, result.output
        assert captured == ["hogli-workspace=devbox-test-user"]

    def test_default_run_is_idempotent_when_session_already_exists(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_sync, "resolve_workspace_name", lambda ws: ("devbox-test-user", []))
        # The "inspect" hint calls _workspace_arg_suffix -> extract_workspace_label,
        # which shells out to `coder whoami`; stub it so the test is hermetic.
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_sync, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_mutagen_installed", lambda **kw: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_daemon_with_shim", lambda: None)
        monkeypatch.setattr(devbox_sync, "_ensure_ssh_config_for_workspace", lambda ws: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_user_mutagen_config", lambda: Path("/tmp/mutagen.yml"))
        monkeypatch.setattr(
            devbox_sync.mutagen,
            "sync_list",
            lambda label_selector=None: [{"name": "ph-devbox-test-user"}],
        )

        created: list[str] = []
        monkeypatch.setattr(devbox_sync.mutagen, "sync_create", lambda **kw: created.append(kw["name"]))

        result = runner.invoke(cli, ["devbox:sync"])

        assert result.exit_code == 0, result.output
        # Idempotent: don't recreate an existing session.
        assert created == []
        assert "Sync already running" in result.output

    def test_default_run_creates_one_way_sync(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(devbox_sync, "resolve_workspace_name", lambda ws: ("devbox-test-user", []))
        # The "inspect" hint calls _workspace_arg_suffix -> extract_workspace_label,
        # which shells out to `coder whoami`; stub it so the test is hermetic.
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_sync, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_mutagen_installed", lambda **kw: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_daemon_with_shim", lambda: None)
        monkeypatch.setattr(devbox_sync, "_ensure_ssh_config_for_workspace", lambda ws: None)
        config_path = tmp_path / "mutagen.yml"
        config_path.write_text("sync: {}\n")
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_user_mutagen_config", lambda: config_path)
        monkeypatch.setattr(devbox_sync.mutagen, "sync_list", lambda label_selector=None: [])
        checkout = tmp_path / "posthog"
        checkout.mkdir()
        monkeypatch.setattr(devbox_sync, "_detect_local_posthog_checkout", lambda: checkout)
        monkeypatch.setattr(devbox_sync, "_align_box_checkout", lambda name, path, requested: None)

        captured: dict[str, object] = {}
        monkeypatch.setattr(
            devbox_sync.mutagen,
            "sync_create",
            lambda **kw: captured.update(kw),
        )

        result = runner.invoke(cli, ["devbox:sync"])

        assert result.exit_code == 0, result.output
        assert captured["name"] == "ph-devbox-test-user"
        assert captured["src"] == str(checkout)
        assert captured["dst"] == "coder.devbox-test-user:/home/coder/posthog"
        assert captured["labels"] == {"hogli-workspace": "devbox-test-user"}

    @pytest.mark.parametrize(
        "box_head, box_dirty, flag, expect_checkout, expect_created",
        [
            pytest.param("master abc", False, [], True, True, id="clean_box_on_master_is_switched"),
            pytest.param("feat/x local", False, [], False, True, id="matching_box_is_left_alone"),
            pytest.param("master abc", True, [], False, True, id="dirty_box_is_left_alone_and_synced"),
            pytest.param("master abc", True, ["--checkout-branch"], False, False, id="dirty_box_fails_when_forced"),
            pytest.param("master abc", False, ["--no-checkout-branch"], False, True, id="opt_out_skips_box"),
        ],
    )
    def test_default_run_aligns_box_branch_before_first_mirror(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        box_head: str,
        box_dirty: bool,
        flag: list[str],
        expect_checkout: bool,
        expect_created: bool,
    ) -> None:
        monkeypatch.setattr(devbox_sync, "resolve_workspace_name", lambda ws: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_sync, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_mutagen_installed", lambda **kw: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_daemon_with_shim", lambda: None)
        monkeypatch.setattr(devbox_sync, "_ensure_ssh_config_for_workspace", lambda ws: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_user_mutagen_config", lambda: tmp_path / "mutagen.yml")
        monkeypatch.setattr(devbox_sync.mutagen, "sync_list", lambda label_selector=None: [])
        monkeypatch.setattr(devbox_sync, "_detect_local_posthog_checkout", lambda: tmp_path)
        monkeypatch.setattr(
            devbox_sync, "_read_local_head", lambda path: devbox_sync.GitHead(branch="feat/x", sha="local")
        )
        created: list[str] = []
        monkeypatch.setattr(devbox_sync.mutagen, "sync_create", lambda **kw: created.append(kw["name"]))

        remote_calls: list[list[str]] = []

        def fake_run_in_workspace(name: str, command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
            remote_calls.append(command)
            is_probe = command[2] == devbox_sync._PROBE_BOX_HEAD_SCRIPT
            stdout = f"{box_head} {int(box_dirty)}\n" if is_probe else ""
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

        monkeypatch.setattr(devbox_sync, "run_in_workspace", fake_run_in_workspace)

        result = runner.invoke(cli, ["devbox:sync", *flag])

        checkouts = [c for c in remote_calls if c[2] == devbox_sync._CHECKOUT_SCRIPT]
        assert checkouts == (
            [["bash", "-c", devbox_sync._CHECKOUT_SCRIPT, "hogli-sync", "feat/x", "local"]] if expect_checkout else []
        )
        assert (result.exit_code == 0) is expect_created, result.output
        assert created == (["ph-devbox-test-user"] if expect_created else [])

    def test_default_run_fails_when_workspace_stopped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A stopped box passes the SSH-config check but mutagen can't dial it;
        # surface a clear error before creating the session.
        monkeypatch.setattr(coder, "get_username", lambda: "test-user")
        monkeypatch.setattr(
            devbox_sync,
            "resolve_workspace_name",
            lambda ws: ("devbox-test-user", [{"name": "devbox-test-user"}]),
        )
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_mutagen_installed", lambda **kw: None)
        monkeypatch.setattr(devbox_sync.mutagen, "ensure_daemon_with_shim", lambda: None)
        monkeypatch.setattr(devbox_sync.mutagen, "sync_list", lambda label_selector=None: [])
        monkeypatch.setattr(devbox_sync, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_sync, "get_workspace", lambda name, workspaces: {"name": name})
        monkeypatch.setattr(devbox_sync, "get_workspace_status", lambda ws: "stopped")
        created: list[str] = []
        monkeypatch.setattr(devbox_sync.mutagen, "sync_create", lambda **kw: created.append(kw["name"]))

        result = runner.invoke(cli, ["devbox:sync"])

        assert result.exit_code != 0
        assert "not running" in result.output
        assert created == []

    def test_status_surfaces_conflicts_and_error(self) -> None:
        rendered = devbox_sync._format_session_status(
            {"name": "ph-x", "status": "watching", "conflicts": [{}, {}], "lastError": "boom"}
        )
        assert "conflicts: 2" in rendered
        assert "boom" in rendered

    def test_detect_local_checkout_walks_up_from_cwd(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        checkout = tmp_path / "ph"
        (checkout / "subdir").mkdir(parents=True)
        (checkout / "hogli.yaml").write_text("")
        (checkout / ".git").mkdir()
        monkeypatch.chdir(checkout / "subdir")
        assert devbox_sync._detect_local_posthog_checkout() == checkout.resolve()

    @pytest.mark.parametrize("detach, expected_branch", [(False, "feat/x"), (True, "HEAD")], ids=["branch", "detached"])
    def test_read_local_head_returns_branch_and_full_sha(
        self, tmp_path: Path, detach: bool, expected_branch: str
    ) -> None:
        _git(tmp_path, "init", "--quiet", "--initial-branch=feat/x")
        _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "init")
        sha = _git(tmp_path, "rev-parse", "HEAD")
        if detach:
            _git(tmp_path, "checkout", "--quiet", "--detach")

        assert devbox_sync._read_local_head(tmp_path) == devbox_sync.GitHead(branch=expected_branch, sha=sha)

    @pytest.mark.parametrize(
        "box_state, expected_exit, box_keeps_head",
        [
            ("detached-on-master", 0, False),
            ("detached-with-unsaved-commit", devbox_sync._CHECKOUT_DETACHED_UNSAVED, True),
            ("ignored-file-tracked-on-target", None, True),
        ],
        ids=["reachable-detached-head-is-switched", "unsaved-detached-commit-kept", "ignored-file-kept"],
    )
    def test_checkout_script_never_drops_box_work(
        self, tmp_path: Path, box_state: str, expected_exit: int | None, box_keeps_head: bool
    ) -> None:
        _git(tmp_path, "init", "--quiet", "--initial-branch=master")
        (tmp_path / ".gitignore").write_text(".env.local\n")
        _git(tmp_path, "add", ".gitignore")
        _git(tmp_path, "commit", "--quiet", "-m", "init")
        _git(tmp_path, "checkout", "--quiet", "-b", "feat/x")
        if box_state == "ignored-file-tracked-on-target":
            (tmp_path / ".env.local").write_text("from branch\n")
            _git(tmp_path, "add", "--force", ".env.local")
        _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "target")
        target = _git(tmp_path, "rev-parse", "HEAD")
        (tmp_path / ".env.local").unlink(missing_ok=True)
        _git(tmp_path, "checkout", "--quiet", "--detach", "master")
        if box_state == "detached-with-unsaved-commit":
            _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "box only")
        (tmp_path / ".env.local").write_text("box secret\n")
        box_head = _git(tmp_path, "rev-parse", "HEAD")

        script = devbox_sync._CHECKOUT_SCRIPT.replace(devbox_sync._REMOTE_REPO_PATH, str(tmp_path))
        result = subprocess.run(["bash", "-c", script, "hogli-sync", "feat/x", target], capture_output=True, text=True)

        if expected_exit is None:
            assert result.returncode != 0
        else:
            assert result.returncode == expected_exit, result.stderr
        assert _git(tmp_path, "rev-parse", "HEAD") == (box_head if box_keeps_head else target)
        assert (tmp_path / ".env.local").read_text() == "box secret\n"

    def test_checkout_script_runs_no_box_hook_while_fetching(self, tmp_path: Path) -> None:
        origin, box = tmp_path / "origin", tmp_path / "box"
        _git(tmp_path, "init", "--quiet", "--initial-branch=master", str(origin))
        _git(origin, "commit", "--quiet", "--allow-empty", "-m", "init")
        _git(tmp_path, "clone", "--quiet", str(origin), str(box))
        _git(origin, "checkout", "--quiet", "-b", "feat/x")
        _git(origin, "commit", "--quiet", "--allow-empty", "-m", "target")
        target = _git(origin, "rev-parse", "HEAD")
        marker = tmp_path / "hook-ran"
        for hook in ("reference-transaction", "post-checkout"):
            hook_path = box / ".hooks" / hook
            hook_path.parent.mkdir(exist_ok=True)
            hook_path.write_text(f"#!/bin/sh\ntouch {marker}\n")
            hook_path.chmod(0o755)
        _git(box, "config", "core.hooksPath", ".hooks")

        script = devbox_sync._CHECKOUT_SCRIPT.replace(devbox_sync._REMOTE_REPO_PATH, str(box))
        result = subprocess.run(["bash", "-c", script, "hogli-sync", "feat/x", target], capture_output=True, text=True)

        assert result.returncode == 0, result.stderr
        assert _git(box, "rev-parse", "HEAD") == target
        assert not marker.exists()

    def test_detect_local_checkout_fails_outside_repo(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit):
            devbox_sync._detect_local_posthog_checkout()

    def test_mutually_exclusive_lifecycle_flags(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = runner.invoke(cli, ["devbox:sync", "--pause", "--resume"])
        assert result.exit_code != 0
        assert "at most one" in result.output


class TestDevboxLifecycleSyncIntegration:
    """Verify cli.py commands wire into mutagen sync at the right moments."""

    def test_destroy_terminates_sync_before_deleting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(devbox_cli.click, "confirm", lambda *a, **kw: True)

        def fake_run_in_workspace(name: str, command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
            if "logout" in command[-1]:
                calls.append("claude-logout")
                return subprocess.CompletedProcess([], 0, "", "")
            return subprocess.CompletedProcess([], 0, json.dumps({"loggedIn": True, "authMethod": "claude.ai"}), "")

        monkeypatch.setattr(devbox_cli, "run_in_workspace", fake_run_in_workspace)
        monkeypatch.setattr(devbox_cli.mutagen, "sync_list", lambda label_selector=None: [{"name": "ph-x"}])
        monkeypatch.setattr(devbox_cli.mutagen, "sync_terminate", lambda sel: calls.append("terminate"))
        monkeypatch.setattr(devbox_cli, "delete_workspace", lambda name, verbose=False: calls.append("delete"))
        monkeypatch.setattr(devbox_cli.herdr_app, "forget_machine", lambda name: calls.append(f"forget-herdr:{name}"))

        result = runner.invoke(cli, ["devbox:destroy"])

        assert result.exit_code == 0, result.output
        # terminate MUST run before delete: the remote endpoint disappearing
        # mid-sync produces noisy daemon errors otherwise.
        assert calls == ["claude-logout", "terminate", "delete", "forget-herdr:devbox-test-user"]

    def test_destroy_proceeds_when_no_sync_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []

        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(devbox_cli.click, "confirm", lambda *a, **kw: True)
        monkeypatch.setattr(
            devbox_cli,
            "run_in_workspace",
            lambda name, command, timeout: subprocess.CompletedProcess([], 255, "", "Connection refused"),
        )
        monkeypatch.setattr(devbox_cli.mutagen, "sync_list", lambda label_selector=None: [])
        monkeypatch.setattr(
            devbox_cli.mutagen,
            "sync_terminate",
            lambda sel: calls.append("terminate"),
        )
        monkeypatch.setattr(devbox_cli, "delete_workspace", lambda name, verbose=False: calls.append("delete"))

        result = runner.invoke(cli, ["devbox:destroy"])

        assert result.exit_code == 0, result.output
        assert calls == ["delete"]

    def test_start_prints_sync_tip_when_no_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_cli, "load_config", lambda: {})
        monkeypatch.setattr(devbox_cli, "create_workspace", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli.mutagen, "sync_list", lambda label_selector=None: [])

        result = runner.invoke(cli, ["devbox:start"])

        assert result.exit_code == 0, result.output
        assert "hogli devbox:sync" in result.output

    def test_start_omits_sync_tip_when_session_exists(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-test-user", []))
        monkeypatch.setattr(devbox_cli, "get_workspace", lambda name, workspaces=None: None)
        monkeypatch.setattr(devbox_cli, "extract_workspace_label", lambda name: None)
        monkeypatch.setattr(devbox_cli, "load_config", lambda: {})
        monkeypatch.setattr(devbox_cli, "create_workspace", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli.mutagen, "sync_list", lambda label_selector=None: [{"name": "ph-x"}])

        result = runner.invoke(cli, ["devbox:start"])

        assert result.exit_code == 0, result.output
        assert "Tip: run `hogli devbox:sync" not in result.output


class TestRenderSyncStatus:
    """Test the one-line sync-state summary shown in devbox:list / devbox:status."""

    def test_not_configured_when_no_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(devbox_cli.mutagen, "sync_list", lambda label_selector=None: [])
        assert "not configured" in devbox_cli._render_sync_status("devbox-test-user")

    def test_conflicts_render_as_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.mutagen,
            "sync_list",
            lambda label_selector=None: [{"status": "watching", "conflicts": [{}, {}]}],
        )
        assert "2 conflicts" in devbox_cli._render_sync_status("devbox-test-user")

    def test_halted_status_is_not_green_healthy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.mutagen,
            "sync_list",
            lambda label_selector=None: [{"status": "halted-on-root-deletion"}],
        )
        rendered = devbox_cli._render_sync_status("devbox-test-user")
        assert "halted-on-root-deletion" in rendered
        assert "✗" in rendered

    def test_watching_status_is_healthy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            devbox_cli.mutagen,
            "sync_list",
            lambda label_selector=None: [{"status": "watching"}],
        )
        rendered = devbox_cli._render_sync_status("devbox-test-user")
        assert "watching" in rendered
        assert "●" in rendered


class TestHoglandEndpoint:
    @pytest.mark.parametrize(
        "known_box_id, box_id, key_reset",
        [
            pytest.param("box-1", "box-1", False, id="same-box-keeps-host-key"),
            pytest.param("box-1", "box-2", True, id="replacement-box-resets-host-key"),
            pytest.param(None, "box-1", True, id="unknown-box-resets-host-key"),
        ],
    )
    def test_host_key_resets_when_the_box_changes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        known_box_id: str | None,
        box_id: str,
        key_reset: bool,
    ) -> None:
        monkeypatch.setattr(devbox_hogland, "_SSH_DIR", tmp_path)
        (tmp_path / "known_hosts").write_text("hogland.wt-feat ssh-ed25519 AAAA\n")
        if known_box_id is not None:
            (tmp_path / "hosts").mkdir()
            (tmp_path / "hosts" / "wt-feat.box-id").write_text(known_box_id)
        endpoint = devbox_hogland.parse_endpoint(
            {
                "action": "noop-already-running",
                "box": {"id": box_id, "status": "running", "public_ip": "192.0.2.10", "guest_ssh_port": 2222},
            }
        )

        with patch.object(devbox_hogland.subprocess, "run") as run:
            devbox_hogland.write_ssh_entry("wt-feat", endpoint)

        assert run.called is key_reset
        assert (tmp_path / "hosts" / "wt-feat.box-id").read_text() == box_id

    @pytest.mark.parametrize(
        "label",
        ["feat\n    HostName 192.0.2.99", "../escape", "Feat", "-feat"],
        ids=["newline-injects-ssh-directive", "path-traversal", "uppercase", "leading-hyphen"],
    )
    def test_unsafe_label_is_refused(self, label: str) -> None:
        with pytest.raises(SystemExit):
            devbox_hogland.name_for_label(label)

    def test_box_without_ssh_fails(self) -> None:
        with pytest.raises(SystemExit):
            devbox_hogland.parse_endpoint({"action": "running", "box": {"id": "box-1", "status": "placing"}})


class TestDevboxSecretsLend:
    """`devbox:secrets:push` and the `devbox-secrets` script it installs on the box."""

    BOX_SCRIPT = Path(secrets_lend.__file__).with_name("devbox-secrets.sh")

    def _box(
        self, tmp_path: Path, *args: str, stdin: str = "", on_box: bool = True
    ) -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items() if key != "CODER_WORKSPACE_NAME"}
        env.update(HOME=str(tmp_path / "home"), DEVBOX_SECRETS_DIR=str(tmp_path / "shm"))
        if on_box:
            env["CODER_WORKSPACE_NAME"] = "devbox-alice"
        return subprocess.run(
            ["bash", str(self.BOX_SCRIPT), *args], input=stdin, capture_output=True, text=True, env=env
        )

    def test_push_sends_values_on_stdin_only(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        references = tmp_path / "devbox-secrets.env"
        references.write_text("# eval keys\nOPENAI_API_KEY=op://Vault/OpenAI/credential\n")
        ssh_calls: list[tuple[list[str], str]] = []

        def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["op", "inject"]:
                assert kwargs["input"] == "OPENAI_API_KEY={{ op://Vault/OpenAI/credential }}\n"
                return subprocess.CompletedProcess(args, 0, "OPENAI_API_KEY=sk-secret\n", "")
            ssh_calls.append((args, kwargs["input"]))
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(secrets_lend, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(secrets_lend, "resolve_workspace_name", lambda ws, **kw: ("devbox-foo", []))
        monkeypatch.setattr(secrets_lend, "coder_ssh_alias_configured", lambda name: True)
        monkeypatch.setattr(coder, "get_sharing_status", lambda name: subprocess.CompletedProcess([], 0, "", ""))
        monkeypatch.setattr(secrets_lend.subprocess, "run", fake_run)
        monkeypatch.setattr(secrets_lend.time, "time", lambda: 1000)

        result = runner.invoke(cli, ["devbox:secrets:push", "--hours", "2", "--file", str(references)])

        assert result.exit_code == 0, result.output
        store_args, store_stdin = ssh_calls[-1]
        assert store_args[-1] == "~/.local/bin/devbox-secrets store 8200"
        assert store_stdin == "OPENAI_API_KEY=sk-secret\n"
        assert all("sk-secret" not in " ".join(args) for args, _ in ssh_calls)
        assert "sk-secret" not in result.output

    def test_push_rejects_a_pasted_value_without_echoing_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        references = tmp_path / "devbox-secrets.env"
        references.write_text("OPENAI_API_KEY=sk-pasted-by-mistake\n")

        with pytest.raises(SystemExit):
            secrets_lend._read_references(references)

        assert "sk-pasted" not in capsys.readouterr().out

    @pytest.mark.parametrize(
        "status_exit, status_out, expected_output",
        [
            (0, "USER  GROUP  ROLE\nalice  -  use\n", "alice"),
            (0, "USER  GROUP  ROLE\n-  eng  use\n", "group eng"),
            (1, "", "Couldn't check who"),
        ],
        ids=["user_share", "group_share", "status_lookup_fails"],
    )
    def test_push_refuses_a_shared_box(
        self, monkeypatch: pytest.MonkeyPatch, status_exit: int, status_out: str, expected_output: str
    ) -> None:
        monkeypatch.setattr(secrets_lend, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(secrets_lend, "resolve_workspace_name", lambda ws, **kw: ("devbox-foo", []))
        monkeypatch.setattr(secrets_lend, "coder_ssh_alias_configured", lambda name: True)
        monkeypatch.setattr(
            coder, "get_sharing_status", lambda name: subprocess.CompletedProcess([], status_exit, status_out, "")
        )
        monkeypatch.setattr(secrets_lend, "_resolve", lambda refs: pytest.fail("resolved secrets for a shared box"))

        result = runner.invoke(cli, ["devbox:secrets:push"])

        assert result.exit_code != 0
        assert expected_output in result.output

    def test_push_refuses_a_multi_line_value_without_echoing_it(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        references = [
            secrets_lend.SecretReference("NOTES", "op://Vault/Notes/notesPlain"),
            secrets_lend.SecretReference("OPENAI_API_KEY", "op://Vault/OpenAI/credential"),
        ]
        injected = "NOTES=first line\nhunter2_SecretPart9\nOPENAI_API_KEY=sk\n"
        monkeypatch.setattr(
            secrets_lend.subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 0, injected, "")
        )

        with pytest.raises(SystemExit):
            secrets_lend._resolve(references)

        output = capsys.readouterr().out
        assert "NOTES" in output
        assert "hunter2" not in output

    def test_box_script_hands_secrets_to_one_command_until_they_expire(self, tmp_path: Path) -> None:
        in_an_hour = str(int(time.time()) + 3600)
        stored = self._box(tmp_path, "store", in_an_hour, stdin="OPENAI_API_KEY=sk 'quoted' $value\n")
        assert stored.returncode == 0, stored.stderr

        stored_env = (tmp_path / "shm/env").read_text()
        ran = self._box(tmp_path, "run", "--", "bash", "-c", 'printf %s "$OPENAI_API_KEY"')
        assert ran.stdout == "sk 'quoted' $value"
        marked = self._box(tmp_path, "run", "--", "bash", "-c", 'printf %s "$DEVBOX_SECRETS_LENT"')
        assert marked.stdout == "1"
        assert "OPENAI_API_KEY" in self._box(tmp_path, "status").stdout
        assert "devbox-secrets run --" in (tmp_path / "home/.claude/CLAUDE.md").read_text()

        failed = self._box(tmp_path, "store", in_an_hour, stdin="ANTHROPIC_API_KEY=new\nnot a name\n")
        assert failed.returncode != 0
        assert (tmp_path / "shm/env").read_text() == stored_env
        assert not list(tmp_path.glob(".devbox-secrets-staging.*"))

        (tmp_path / "shm/expires").write_text("1\n")
        expired = self._box(tmp_path, "run", "--", "true")
        assert expired.returncode != 0
        assert not (tmp_path / "shm").exists()

    def test_box_script_leaves_claude_md_alone_off_a_devbox(self, tmp_path: Path) -> None:
        stored = self._box(tmp_path, "store", str(int(time.time()) + 3600), stdin="OPENAI_API_KEY=sk\n", on_box=False)

        assert stored.returncode == 0, stored.stderr
        assert not (tmp_path / "home/.claude/CLAUDE.md").exists()

    def test_box_script_expiry_deletes_only_its_own_lend(self, tmp_path: Path) -> None:
        self._box(tmp_path, "store", str(int(time.time()) + 3600), stdin="OPENAI_API_KEY=sk\n")
        (tmp_path / "shm/expires").write_text("1000\n")

        self._box(tmp_path, "expire-at", "999")
        assert (tmp_path / "shm/env").exists()

        self._box(tmp_path, "expire-at", "1000")
        assert not (tmp_path / "shm").exists()

    @pytest.mark.parametrize(
        "probe_answer, expected_output",
        [
            ("stored\nchecked\n", "devbox:secrets:clear"),
            ("running\nchecked\n", "devbox-secrets run"),
            ("", "Couldn't check the devbox"),
        ],
        ids=["store_present", "command_still_holds_secrets", "probe_did_not_finish"],
    )
    def test_share_refuses_while_secrets_are_lent(
        self, monkeypatch: pytest.MonkeyPatch, probe_answer: str, expected_output: str
    ) -> None:
        shared: list[str] = []
        monkeypatch.setattr(devbox_cli, "ensure_runtime_ready", lambda: None)
        monkeypatch.setattr(devbox_cli, "resolve_workspace_name", lambda ws, **kw: ("devbox-foo", []))
        monkeypatch.setattr(
            devbox_cli,
            "get_workspace",
            lambda name, workspaces=None: {"name": name, "latest_build": {"status": "running"}},
        )
        monkeypatch.setattr(devbox_cli, "_warn_about_claude_login_before_sharing", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "_warn_about_gh_login_before_sharing", lambda *a, **kw: None)
        monkeypatch.setattr(devbox_cli, "_warn_about_trunk_login_before_sharing", lambda *a, **kw: None)
        monkeypatch.setattr(
            devbox_cli,
            "run_in_workspace",
            lambda name, command, timeout: subprocess.CompletedProcess([], 0, probe_answer, ""),
        )
        monkeypatch.setattr(devbox_cli, "share_workspace", lambda name, users, role="use": shared.append(name))

        result = runner.invoke(cli, ["devbox:share", "--user", "alice"])

        assert result.exit_code != 0
        assert expected_output in result.output
        assert shared == []
