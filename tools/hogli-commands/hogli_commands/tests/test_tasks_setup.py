from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest

import click
from click.testing import CliRunner, Result
from hogli_commands import env_file, posthog_auth
from hogli_commands.tasks import _shared, setup

_DNS = "laptop.tail1234.ts.net"
_MODAL_ID = "ak-modalidsecretvalue1"
_MODAL_SECRET = "as-modalsecretsecretvalue2"
_OLD_TOKEN = "phe_oldtokensecretvalue3"
_NEW_TOKEN = "phe_newtokensecretvalue4"
_SECRETS = (_MODAL_ID, _MODAL_SECRET, _OLD_TOKEN, _NEW_TOKEN)
_EXAMPLE = "SANDBOX_PROVIDER=docker\nSANDBOX_MCP_URL=http://host.docker.internal:8787/mcp\n"
_CONFIGURED = (
    f"SANDBOX_PROVIDER=MODAL_DOCKER\nMODAL_TOKEN_ID={_MODAL_ID}\nMODAL_TOKEN_SECRET={_MODAL_SECRET}\n"
    "SANDBOX_AI_GATEWAY_URL=https://ai-gateway.us.posthog.com\nSANDBOX_AI_GATEWAY_PRODUCTS=*\n"
    f"SANDBOX_AI_GATEWAY_DEV_TOKEN={_OLD_TOKEN}\nSANDBOX_API_URL=https://{_DNS}\n"
    f"SANDBOX_MCP_URL=https://{_DNS}:10000/mcp\n"
)


@dataclass
class Sandbox:
    root: Path
    op_installed: bool = True
    op_accounts: str = '[{"url": "posthog.1password.com"}]'
    op_read: Literal["ok", "fail", "hang"] = "ok"
    op_calls: list[tuple[list[str], dict[str, Any]]] = field(default_factory=list)
    token_expires_in: timedelta = timedelta(days=5)
    terminal: bool = False
    minted: list[int | None] = field(default_factory=list)

    def write(self, name: str, text: str) -> None:
        (self.root / name).write_text(text)

    def read(self, name: str) -> str:
        return env_file.read(self.root / name)

    def snapshot(self) -> dict[str, str]:
        return {path.name: path.read_text() for path in sorted(self.root.iterdir())}

    def run(self, *args: str, answer: str | None = None, color: bool = False) -> Result:
        return CliRunner(mix_stderr=False).invoke(setup.tasks_setup, list(args), input=answer, color=color)


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    box = Sandbox(root=tmp_path)
    box.write(".env.example", _EXAMPLE)

    def op_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        box.op_calls.append((command, kwargs))
        if command[1:] == ["account", "list", "--format", "json"]:
            return subprocess.CompletedProcess(command, 0, box.op_accounts, "")
        assert command[:2] == ["/bin/op", "read"], f"unexpected subprocess: {command}"
        if box.op_read == "hang":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if box.op_read == "fail":
            return subprocess.CompletedProcess(command, 1, "", "[ERROR] You are not currently signed in.")
        value = {"MODAL_TOKEN_ID": _MODAL_ID, "MODAL_TOKEN_SECRET": _MODAL_SECRET}[command[-1].rsplit("/", 1)[1]]
        return subprocess.CompletedProcess(command, 0, value, "")

    def token_status(_host: str, token: str) -> dict[str, Any]:
        expires = datetime.now(UTC) + (timedelta(days=7) if token == _NEW_TOKEN else box.token_expires_in)
        return {"status": "live", "expires_at": expires.isoformat()}

    def mint_token(_host: str, *, cap_usd: float | None, ttl_seconds: int | None) -> dict[str, Any]:
        box.minted.append(ttl_seconds)
        return {"token": _NEW_TOKEN}

    monkeypatch.setattr(setup, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(setup.shutil, "which", lambda name: "/bin/op" if name == "op" and box.op_installed else None)
    monkeypatch.setattr(setup.subprocess, "run", op_run)
    monkeypatch.setattr(_shared.gateway, "token_status", token_status)
    monkeypatch.setattr(_shared.gateway, "mint_token", mint_token)
    monkeypatch.setattr(setup.coder, "tailscale_self_dns", lambda: _DNS)
    monkeypatch.setattr(setup, "_terminal", lambda: box.terminal)
    monkeypatch.setattr(_shared, "_today", lambda: "20261127")
    for key in (*_shared.LEGACY_KEYS, "SANDBOX_PROVIDER", "SANDBOX_API_URL"):
        monkeypatch.delenv(key, raising=False)
    return box


def _flat(text: str) -> str:
    return " ".join(text.split())


def _build(
    sandbox: Sandbox,
    *,
    funnel_host: str | None = None,
    environ: dict[str, str] | None = None,
    products: str | None = None,
) -> setup.Plan:
    texts = {name: sandbox.read(name) for name in (".env", ".env.local")}
    return setup.build_plan(texts, _EXAMPLE, environ or {}, funnel_host, False, False, products=products)


def _plan(sandbox: Sandbox, *, funnel_host: str | None = None) -> dict[tuple[str, str], setup.Row]:
    return {(row.key, row.file): row for row in _build(sandbox, funnel_host=funnel_host).rows}


@pytest.mark.parametrize(
    "env,env_local,key,expected",
    [
        ("", "", "SANDBOX_PROVIDER", (".env.local", "add", False)),
        ("SANDBOX_PROVIDER=MODAL_DOCKER\n", "", "SANDBOX_PROVIDER", (".env", "keep", False)),
        ("SANDBOX_PROVIDER=docker\n", "", "SANDBOX_PROVIDER", (".env", "update", False)),
        ("SANDBOX_PROVIDER=docker  # default\n", "", "SANDBOX_PROVIDER", (".env", "update", False)),
        ("SANDBOX_PROVIDER=modal\n", "", "SANDBOX_PROVIDER", (".env", "update", True)),
        ("SANDBOX_PROVIDER=\n", "", "SANDBOX_PROVIDER", (".env", "update", False)),
        ("", "SANDBOX_PROVIDER=modal\n", "SANDBOX_PROVIDER", (".env.local", "update", True)),
        ("SANDBOX_PROVIDER=docker\n", "SANDBOX_PROVIDER=modal\n", "SANDBOX_PROVIDER", (".env", "update", False)),
        ("", "SANDBOX_API_URL=https://old.ngrok.app\n", "SANDBOX_API_URL", (".env.local", "update", True)),
        ("SANDBOX_AI_GATEWAY_DEV_TOKEN=phe_expired\n", "", "SANDBOX_AI_GATEWAY_DEV_TOKEN", (".env", "update", False)),
        ("SANDBOX_AI_GATEWAY_DEV_TOKEN=sk-other\n", "", "SANDBOX_AI_GATEWAY_DEV_TOKEN", (".env", "update", True)),
        ("SANDBOX_LLM_GATEWAY_URL=http://localhost:3308\n", "", "SANDBOX_LLM_GATEWAY_URL", (".env", "disable", False)),
        (
            "",
            "SANDBOX_AI_GATEWAY_WORKER_URL=http://host.docker.internal:3308\n",
            "SANDBOX_AI_GATEWAY_WORKER_URL",
            (".env.local", "disable", False),
        ),
        (
            "SANDBOX_AI_GATEWAY_WORKER_URL=http://localhost:3308\n"
            "SANDBOX_AI_GATEWAY_WORKER_URL=https://gateway.internal.example.com\n",
            "",
            "SANDBOX_AI_GATEWAY_WORKER_URL",
            (".env", "disable", False),
        ),
    ],
)
def test_plan_writes_where_the_key_wins_and_flags_overwrites_of_custom_values(
    sandbox: Sandbox, env: str, env_local: str, key: str, expected: tuple[str, str, bool]
) -> None:
    sandbox.token_expires_in = timedelta(hours=1)
    sandbox.write(".env", env)
    sandbox.write(".env.local", env_local)

    row = next(row for (row_key, _file), row in _plan(sandbox).items() if row_key == key)

    assert (row.file, row.action, row.needs_force) == expected


def test_a_remote_worker_url_is_left_alone(sandbox: Sandbox) -> None:
    sandbox.write(".env", "SANDBOX_AI_GATEWAY_WORKER_URL=https://gateway.internal.example.com\n")

    assert "SANDBOX_AI_GATEWAY_WORKER_URL" not in {key for key, _file in _plan(sandbox)}


@pytest.mark.parametrize(
    "current,products,expected",
    [
        (None, None, ("add", "*")),
        ("", None, ("update", "*")),
        ("posthog_code", None, ("update", "*")),
        ("*", None, ("keep", "*")),
        ("slack_app", None, ("keep", "slack_app")),
        ("slack_app, posthog_code", None, ("keep", "slack_app, posthog_code")),
        ("*", "posthog_code,slack_app", ("update", "posthog_code,slack_app")),
        ("slack_app", "*", ("update", "*")),
    ],
)
def test_products_default_to_every_product_but_keep_an_explicit_list(
    sandbox: Sandbox, current: str | None, products: str | None, expected: tuple[str, str]
) -> None:
    if current is not None:
        sandbox.write(".env", f"SANDBOX_AI_GATEWAY_PRODUCTS={current}\n")

    row = next(row for row in _build(sandbox, products=products).rows if row.key == "SANDBOX_AI_GATEWAY_PRODUCTS")

    assert (row.action, row.new, row.needs_force) == (*expected, False)


def test_an_explicit_products_list_shows_in_the_plan_without_verbose(sandbox: Sandbox) -> None:
    sandbox.write(".env", _CONFIGURED.replace("PRODUCTS=*", "PRODUCTS=slack_app"))

    result = sandbox.run("--dry-run")

    assert (
        "keep SANDBOX_AI_GATEWAY_PRODUCTS slack_app .env · your explicit list, left alone, but it lacks posthog_code"
        in _flat(result.stdout)
    )


@pytest.mark.parametrize("value", ["", " , ", "posthog_code,*", "slack app"])
def test_products_option_rejects_an_unusable_list(sandbox: Sandbox, value: str) -> None:
    result = sandbox.run("--dry-run", "--products", value)

    assert result.exit_code == 2


def test_funnel_host_override_wins_over_tailscale(sandbox: Sandbox) -> None:
    rows = _plan(sandbox, funnel_host="other.tail1234.ts.net")

    assert rows["SANDBOX_MCP_URL", ".env.local"].new == "https://other.tail1234.ts.net:10000/mcp"


@pytest.mark.parametrize(
    "env", ["SANDBOX_PROVIDER=docker\nSANDBOX_LLM_GATEWAY_URL=http://localhost:3308\n", _CONFIGURED]
)
def test_dry_run_writes_nothing_and_mints_nothing(sandbox: Sandbox, env: str) -> None:
    sandbox.write(".env", env)
    before = sandbox.snapshot()

    result = sandbox.run("--dry-run", "--yes", "--force", "--non-interactive")

    assert result.exit_code == 0, result.output
    assert result.stdout.rstrip().endswith("[DRY-RUN] Nothing changed.")
    assert sandbox.snapshot() == before
    assert sandbox.minted == []


def test_apply_preserves_every_other_line_byte_for_byte(sandbox: Sandbox) -> None:
    original = (
        "# keep me\r\nexport OTHER='a b'\r\nSANDBOX_PROVIDER=docker\r\n\r\n"
        "SANDBOX_LLM_GATEWAY_URL=http://localhost:3308\r\nTRAILING=1"
    )
    sandbox.write(".env", original)

    result = sandbox.run("--yes")

    assert result.exit_code == 0, result.output
    assert sandbox.read(".env") == (
        "# keep me\r\nexport OTHER='a b'\r\nSANDBOX_PROVIDER=MODAL_DOCKER\r\n\r\n"
        "# disabled by hogli tasks:setup: SANDBOX_LLM_GATEWAY_URL=http://localhost:3308\r\nTRAILING=1"
    )


def test_new_keys_are_appended_to_env_local_under_a_header(sandbox: Sandbox) -> None:
    sandbox.write(".env.local", "MINE=1\n")

    sandbox.run("--yes")

    assert sandbox.read(".env.local") == (
        f"MINE=1\n\n{_shared.HEADER}\nSANDBOX_PROVIDER=MODAL_DOCKER\n"
        "SANDBOX_AI_GATEWAY_URL=https://ai-gateway.us.posthog.com\n"
        f"SANDBOX_AI_GATEWAY_PRODUCTS=*\nSANDBOX_API_URL=https://{_DNS}\n"
        f"SANDBOX_MCP_URL=https://{_DNS}:10000/mcp\nMODAL_TOKEN_ID={_MODAL_ID}\n"
        f"MODAL_TOKEN_SECRET={_MODAL_SECRET}\nSANDBOX_AI_GATEWAY_DEV_TOKEN={_NEW_TOKEN}\n"
    )
    assert sandbox.minted == [7 * 24 * 60 * 60]


def test_backup_is_taken_once_from_the_original(sandbox: Sandbox) -> None:
    sandbox.write(".env", "SANDBOX_PROVIDER=docker\n")
    sandbox.run("--yes")
    sandbox.write(".env", sandbox.read(".env") + "SANDBOX_LLM_GATEWAY_URL=http://localhost:3308\n")

    sandbox.run("--yes")

    backups = [name for name in sandbox.snapshot() if name.startswith(".env.bak-tasks-setup-")]
    assert len(backups) == 1
    assert sandbox.read(backups[0]) == "SANDBOX_PROVIDER=docker\n"


def test_second_run_is_a_no_op(sandbox: Sandbox) -> None:
    sandbox.write(".env", "SANDBOX_PROVIDER=docker\n")
    sandbox.run("--yes")
    before = sandbox.snapshot()

    result = sandbox.run("--non-interactive")

    assert result.exit_code == 0, result.output
    assert "Nothing to change." in result.stdout
    assert sandbox.snapshot() == before


@pytest.mark.parametrize("args", [("--dry-run",), ("--yes",), ("--yes", "--refresh-token")])
def test_secrets_never_reach_the_output(sandbox: Sandbox, args: tuple[str, ...]) -> None:
    sandbox.write(".env", f"MODAL_TOKEN_ID=ak-stale\nSANDBOX_AI_GATEWAY_DEV_TOKEN={_OLD_TOKEN}\n")

    result = sandbox.run(*args, "--force")

    assert result.exit_code == 0, result.output
    assert not [secret for secret in _SECRETS if secret in result.stdout + result.stderr]


@pytest.mark.parametrize(
    "args,terminal,message",
    [
        (("--non-interactive",), False, "--yes"),
        ((), False, "--yes"),
        (("--yes",), False, "--force"),
        (("--yes", "--non-interactive"), True, "--force"),
    ],
)
def test_refuses_without_consent_and_changes_nothing(
    sandbox: Sandbox, args: tuple[str, ...], terminal: bool, message: str
) -> None:
    sandbox.terminal = terminal
    sandbox.write(".env", "SANDBOX_PROVIDER=modal\n")
    before = sandbox.snapshot()

    result = sandbox.run(*args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert sandbox.snapshot() == before


def test_terminal_prompt_declined_changes_nothing(sandbox: Sandbox) -> None:
    sandbox.terminal = True
    sandbox.write(".env", "SANDBOX_PROVIDER=modal\n")
    before = sandbox.snapshot()

    result = sandbox.run(answer="n\n")

    assert result.exit_code == 1
    assert "replacing your own values for SANDBOX_PROVIDER in .env" in result.stdout
    assert sandbox.snapshot() == before


@pytest.mark.parametrize("args,exit_code", [(("--yes",), 0), (("--yes", "--non-interactive"), 1)])
@pytest.mark.parametrize(
    "op_state",
    [{"op_installed": False}, {"op_accounts": "[]"}, {"op_read": "fail"}, {"op_read": "hang"}],
)
def test_unusable_op_leaves_modal_keys_as_a_remaining_step(
    sandbox: Sandbox, args: tuple[str, ...], exit_code: int, op_state: dict[str, Any]
) -> None:
    for name, value in op_state.items():
        setattr(sandbox, name, value)

    result = sandbox.run(*args)

    assert result.exit_code == exit_code, result.output
    assert setup.MODAL_STEP in _flat(result.stdout)
    assert "MODAL_TOKEN_ID" not in env_file.values(sandbox.read(".env.local"))


def test_dry_run_never_runs_op_and_names_the_1password_item(sandbox: Sandbox) -> None:
    result = sandbox.run("--dry-run")

    assert result.exit_code == 0, result.output
    assert sandbox.op_calls == []
    assert "'Modal Development Token' in PostHog's General vault in 1Password" in _flat(result.stdout)


def test_op_runs_detached_from_the_terminal_with_a_short_timeout(sandbox: Sandbox) -> None:
    result = sandbox.run("--yes")

    assert result.exit_code == 0, result.output
    assert env_file.values(sandbox.read(".env.local"))["MODAL_TOKEN_ID"] == [_MODAL_ID]
    assert [command[1] for command, _kwargs in sandbox.op_calls] == ["account", "read", "read"]
    for _command, kwargs in sandbox.op_calls:
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["timeout"] <= 15


@pytest.mark.parametrize(
    "env,env_local,expected",
    [
        ("", "", {"MODAL_TOKEN_ID": ".env.local:manual", "MODAL_TOKEN_SECRET": ".env.local:manual"}),
        (
            f"MODAL_TOKEN_ID={_MODAL_ID}\nMODAL_TOKEN_SECRET=\n",
            "",
            {"MODAL_TOKEN_ID": ".env:keep", "MODAL_TOKEN_SECRET": ".env:manual"},
        ),
        (
            f"MODAL_TOKEN_ID={_MODAL_ID}\nMODAL_TOKEN_SECRET=\n",
            f"MODAL_TOKEN_SECRET={_MODAL_SECRET}\n",
            {"MODAL_TOKEN_ID": ".env:keep", "MODAL_TOKEN_SECRET": ".env:keep"},
        ),
    ],
)
def test_missing_op_still_lists_both_modal_keys_in_the_plan(
    sandbox: Sandbox, env: str, env_local: str, expected: dict[str, str]
) -> None:
    sandbox.op_installed = False
    sandbox.write(".env", env)
    sandbox.write(".env.local", env_local)

    plan = _build(sandbox, environ=dict.fromkeys(_shared.MODAL_KEYS, "exported-elsewhere"))

    modal_rows = {row.key: f"{row.file}:{row.action}" for row in plan.rows if row.key in _shared.MODAL_KEYS}
    assert modal_rows == expected
    assert not [row for row in plan.changes if row.key in _shared.MODAL_KEYS]
    assert not [step for step in plan.remaining if step.startswith("shell:MODAL_")]


@pytest.mark.parametrize("args,exit_code", [(("--non-interactive",), 1), (("--json",), 0)])
def test_unattended_runs_list_the_token_mint_instead_of_opening_a_browser(
    sandbox: Sandbox, args: tuple[str, ...], exit_code: int
) -> None:
    sandbox.write(".env", _CONFIGURED)
    sandbox.token_expires_in = timedelta(hours=3)

    result = sandbox.run(*args)

    assert result.exit_code == exit_code, result.output
    assert "hogli tasks:setup --refresh-token" in _flat(result.stdout)
    assert sandbox.minted == []


@pytest.mark.parametrize(
    "error", [posthog_auth.AuthError("browser approval timed out"), click.ClickException("gateway down")]
)
def test_a_failed_mint_still_writes_the_rest(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise error

    monkeypatch.setattr(_shared.gateway, "mint_token", fail)

    result = sandbox.run("--yes")

    assert result.exit_code == 0, result.output
    written = env_file.values(sandbox.read(".env.local"))
    assert written["SANDBOX_PROVIDER"] == ["MODAL_DOCKER"]
    assert "SANDBOX_AI_GATEWAY_DEV_TOKEN" not in written
    assert "hogli tasks:setup --refresh-token" in _flat(result.stdout)


@pytest.mark.parametrize("value", ["https://laptop.ts.net", "laptop", "bad host.ts.net"])
def test_funnel_host_rejects_anything_but_a_dns_name(sandbox: Sandbox, value: str) -> None:
    result = sandbox.run("--dry-run", "--funnel-host", value)

    assert result.exit_code == 2


def test_unsafe_value_becomes_a_manual_step_instead_of_a_write(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup.coder, "tailscale_self_dns", lambda: "odd host.ts.net")

    plan = _build(sandbox)

    assert "SANDBOX_API_URL" not in {row.key for row in plan.rows}
    assert "SANDBOX_API_URL" in plan.remaining["unsafe:SANDBOX_API_URL"]


def test_a_legacy_key_still_exported_after_disabling_asks_to_reactivate_flox(sandbox: Sandbox) -> None:
    sandbox.write(".env", f"{_shared.DISABLE_MARKER}SANDBOX_LLM_GATEWAY_URL=http://localhost:3308\n")

    plan = _build(sandbox, environ={"SANDBOX_LLM_GATEWAY_URL": "http://localhost:3308"})

    assert "re-activate flox" in plan.remaining["shell:SANDBOX_LLM_GATEWAY_URL"]


def test_writing_through_a_symlinked_env_file_updates_the_target(sandbox: Sandbox, tmp_path_factory: Any) -> None:
    target = tmp_path_factory.mktemp("main") / ".env.local"
    target.write_text("MINE=1\n")
    (sandbox.root / ".env.local").symlink_to(target)

    sandbox.run("--yes")

    assert (sandbox.root / ".env.local").is_symlink()
    assert env_file.values(target.read_text())["SANDBOX_PROVIDER"] == ["MODAL_DOCKER"]


def test_keys_added_on_a_later_run_reuse_the_existing_header(sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup.coder, "tailscale_self_dns", lambda: None)
    sandbox.run("--yes")
    monkeypatch.setattr(setup.coder, "tailscale_self_dns", lambda: _DNS)

    sandbox.run("--yes")

    text = sandbox.read(".env.local")
    assert text.count(_shared.HEADER) == 1
    assert text.endswith(f"SANDBOX_API_URL=https://{_DNS}\nSANDBOX_MCP_URL=https://{_DNS}:10000/mcp\n")


def test_plain_dry_run_output_is_stable_and_free_of_ansi(sandbox: Sandbox) -> None:
    sandbox.write(".env", _CONFIGURED.replace("SANDBOX_PROVIDER=MODAL_DOCKER", "SANDBOX_PROVIDER=docker"))
    sandbox.write(".env.local", "SANDBOX_LLM_GATEWAY_URL=http://localhost:3308\n")

    result = sandbox.run("--dry-run")

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "Plan for local Tasks runs on Modal\n"
        "  update   SANDBOX_PROVIDER             docker → MODAL_DOCKER\n"
        "           .env · Modal sandboxes, like production\n"
        "  disable  SANDBOX_LLM_GATEWAY_URL      http://localhost:3308 → (commented out)\n"
        "           .env.local · the legacy LLM gateway is retired for local runs\n"
        "  7 unchanged (--verbose to show)\n"
        "\n"
        "1 to update · 1 to disable · 7 unchanged\n"
        "\n"
        "[DRY-RUN] Nothing changed.\n"
    )


@pytest.mark.parametrize("args,shows_kept", [((), False), (("--verbose",), True)])
def test_unchanged_keys_collapse_unless_verbose(sandbox: Sandbox, args: tuple[str, ...], shows_kept: bool) -> None:
    sandbox.write(".env", _CONFIGURED)

    result = sandbox.run("--dry-run", *args)

    assert ("  keep     MODAL_TOKEN_SECRET" in result.stdout) is shows_kept
    assert ("8 unchanged (--verbose to show)" in result.stdout) is not shows_kept


@pytest.mark.parametrize("no_color,has_ansi", [("", True), ("1", False)])
def test_colour_follows_the_terminal_and_no_color(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, no_color: str, has_ansi: bool
) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)

    result = sandbox.run("--dry-run", color=True)

    assert ("\x1b[" in result.stdout) is has_ansi


def test_json_reports_the_plan_checks_and_steps_with_secrets_masked(sandbox: Sandbox) -> None:
    sandbox.write(".env", _CONFIGURED.replace(f"SANDBOX_API_URL=https://{_DNS}\n", ""))
    sandbox.token_expires_in = timedelta(hours=3)

    result = sandbox.run("--json", "--yes", "--non-interactive")

    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    rows = {row["key"]: row for row in report["plan"]}
    assert rows["SANDBOX_API_URL"]["action"] == "add"
    assert rows["MODAL_TOKEN_SECRET"]["current"] == "…lue2"
    assert report["writes"] == [{"file": ".env.local", "backup": None}]
    assert {check["label"]: check["ok"] for check in report["checks"]}["Modal token present"] is True
    assert [step["topic"] for step in report["remaining"]] == ["token"]
    assert report["restart"] == _shared.RESTART_COMMAND
    assert not [secret for secret in _SECRETS if secret in result.stdout]
