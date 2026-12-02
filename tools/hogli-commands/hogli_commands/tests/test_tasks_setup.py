from __future__ import annotations

import os
import json
import fcntl
import contextlib
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
_EXAMPLE_JWT = "-----BEGIN PRIVATE KEY-----\\nZXhhbXBsZQ==\\n-----END PRIVATE KEY-----"
_EXAMPLE = (
    "SANDBOX_PROVIDER=docker\nSANDBOX_MCP_URL=http://host.docker.internal:8787/mcp\n"
    f'SANDBOX_JWT_PRIVATE_KEY="{_EXAMPLE_JWT}"\n'
)
_NEW_JWT = "-----BEGIN PRIVATE KEY-----\\nbmV3a2V5\\n-----END PRIVATE KEY-----"
_MY_JWT = "-----BEGIN PRIVATE KEY-----\\nbXlrZXk=\\n-----END PRIVATE KEY-----"
_CONFIGURED = (
    f"SANDBOX_PROVIDER=MODAL_DOCKER\nMODAL_TOKEN_ID={_MODAL_ID}\nMODAL_TOKEN_SECRET={_MODAL_SECRET}\n"
    "SANDBOX_AI_GATEWAY_URL=https://ai-gateway.us.posthog.com\nSANDBOX_AI_GATEWAY_PRODUCTS=*\n"
    f"SANDBOX_AI_GATEWAY_DEV_TOKEN={_OLD_TOKEN}\nSANDBOX_API_URL=https://{_DNS}\n"
    f"SANDBOX_MCP_URL=https://{_DNS}:10000/mcp\n"
    f'SANDBOX_JWT_PRIVATE_KEY="{_MY_JWT}"\n'
)


@dataclass
class Sandbox:
    root: Path
    op_installed: bool = True
    op_accounts: str = '[{"url": "posthog.1password.com"}]'
    op_calls: list[dict[str, Any]] = field(default_factory=list)
    token_expires_in: timedelta = timedelta(hours=12)
    token_remaining_usd: float | None = None
    terminal: bool = False
    funnel_up: bool = False
    funnel_starts: list[bool] = field(default_factory=list)
    minted: list[tuple[float | None, int | None]] = field(default_factory=list)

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

    def op_account_list(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command == ["op", "account", "list", "--format", "json"], f"unexpected subprocess: {command}"
        box.op_calls.append(kwargs)
        return subprocess.CompletedProcess(command, 0, box.op_accounts, "")

    def token_status(_host: str, token: str, *, timeout_seconds: float) -> dict[str, Any]:
        expires = datetime.now(UTC) + (timedelta(days=7) if token == _NEW_TOKEN else box.token_expires_in)
        remaining_usd = None if token == _NEW_TOKEN else box.token_remaining_usd
        return {"status": "live", "expires_at": expires.isoformat(), "remaining_usd": remaining_usd}

    def mint_token(_host: str, *, cap_usd: float | None, ttl_seconds: int | None) -> dict[str, Any]:
        box.minted.append((cap_usd, ttl_seconds))
        return {"token": _NEW_TOKEN}

    monkeypatch.setattr(setup, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(setup.shutil, "which", lambda name: "/bin/op" if name == "op" and box.op_installed else None)
    monkeypatch.setattr(subprocess, "run", op_account_list)
    monkeypatch.setattr(_shared.gateway, "token_status", token_status)
    monkeypatch.setattr(_shared.gateway, "mint_token", mint_token)
    monkeypatch.setattr(setup.coder, "tailscale_self_dns", lambda: _DNS)
    monkeypatch.setattr(setup, "_terminal", lambda: box.terminal)
    monkeypatch.setattr(setup.funnel, "is_up", lambda: box.funnel_up)
    monkeypatch.setattr(setup, "_start_funnel", lambda: box.funnel_starts.append(True))
    monkeypatch.setattr(_shared, "_today", lambda: "20261127")
    monkeypatch.setattr(setup, "_new_jwt_key", lambda: _NEW_JWT)
    for key in list(os.environ):
        if key.startswith(("SANDBOX_", "MODAL_")):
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
    return setup.build_plan(
        texts, _EXAMPLE, environ or {}, funnel_host, False, False, products=products, op_ready=sandbox.op_installed
    )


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

    assert "keep SANDBOX_AI_GATEWAY_PRODUCTS slack_app .env · your list, kept, lacks posthog_code" in _flat(
        result.stdout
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


@pytest.mark.parametrize(
    "line,key,value",
    [
        ("SANDBOX_PROVIDER=docker\n", "SANDBOX_PROVIDER", "MODAL_DOCKER"),
        (f"SANDBOX_AI_GATEWAY_DEV_TOKEN={_OLD_TOKEN}\n", "SANDBOX_AI_GATEWAY_DEV_TOKEN", _NEW_TOKEN),
    ],
)
def test_a_key_set_in_both_files_is_updated_in_both(sandbox: Sandbox, line: str, key: str, value: str) -> None:
    sandbox.token_expires_in = timedelta(hours=1)
    sandbox.write(".env", line)
    sandbox.write(".env.local", line)

    result = sandbox.run("--yes")

    assert result.exit_code == 0, result.output
    assert [env_file.values(sandbox.read(name))[key] for name in (".env", ".env.local")] == [[value], [value]]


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
        f"MODAL_TOKEN_ID={setup.MODAL_OP_ITEM}/MODAL_TOKEN_ID\n"
        f"MODAL_TOKEN_SECRET={setup.MODAL_OP_ITEM}/MODAL_TOKEN_SECRET\n"
        "SANDBOX_AI_GATEWAY_URL=https://ai-gateway.us.posthog.com\n"
        f'SANDBOX_AI_GATEWAY_PRODUCTS=*\nSANDBOX_JWT_PRIVATE_KEY="{_NEW_JWT}"\nSANDBOX_API_URL=https://{_DNS}\n'
        f"SANDBOX_MCP_URL=https://{_DNS}:10000/mcp\nSANDBOX_AI_GATEWAY_DEV_TOKEN={_NEW_TOKEN}\n"
    )
    assert sandbox.minted == [(50.0, 7 * 24 * 60 * 60)]


def test_backup_is_taken_once_from_the_original(sandbox: Sandbox) -> None:
    sandbox.write(".env", "SANDBOX_PROVIDER=docker\n")
    sandbox.run("--yes")
    sandbox.write(".env", sandbox.read(".env") + "SANDBOX_LLM_GATEWAY_URL=http://localhost:3308\n")

    sandbox.run("--yes")

    backups = [name for name in sandbox.snapshot() if name.startswith(".env.bak-tasks-setup-")]
    assert len(backups) == 1
    assert sandbox.read(backups[0]) == "SANDBOX_PROVIDER=docker\n"


def test_written_env_files_and_backups_are_owner_only(sandbox: Sandbox) -> None:
    sandbox.write(".env.local", "SANDBOX_PROVIDER=docker\n")
    (sandbox.root / ".env.local").chmod(0o644)

    sandbox.run("--yes")

    modes = {path.name: path.stat().st_mode & 0o777 for path in sandbox.root.glob(".env.local*")}
    assert modes == {".env.local": 0o600, ".env.local.bak-tasks-setup-20261127": 0o600}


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
    assert "replacing your SANDBOX_PROVIDER in .env" in result.stdout
    assert sandbox.snapshot() == before


@pytest.mark.parametrize("args,exit_code", [(("--yes",), 0), (("--yes", "--non-interactive"), 1)])
@pytest.mark.parametrize("op_installed,env", [(False, ""), (True, f"MODAL_TOKEN_ID={_MODAL_ID}\n")])
def test_modal_keys_become_a_remaining_step_without_op_or_with_half_a_token(
    sandbox: Sandbox, args: tuple[str, ...], exit_code: int, op_installed: bool, env: str
) -> None:
    sandbox.op_installed = op_installed
    sandbox.write(".env", env)

    result = sandbox.run(*args)

    assert result.exit_code == exit_code, result.output
    assert setup.MODAL_STEP in _flat(result.stdout)
    assert "MODAL_TOKEN_SECRET" not in env_file.values(sandbox.read(".env.local"))


@pytest.mark.parametrize(
    "names,removed",
    [
        ("SANDBOX_AI_GATEWAY_DEV_TOKEN MODAL_TOKEN_ID MODAL_TOKEN_SECRET", (_OLD_TOKEN, _MODAL_ID, _MODAL_SECRET)),
        ("SANDBOX_AI_GATEWAY_DEV_TOKEN", (_OLD_TOKEN,)),
    ],
)
def test_lent_secrets_leave_disk_and_backups_without_a_mint(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, names: str, removed: tuple[str, ...]
) -> None:
    sandbox.write(".env", _CONFIGURED)
    sandbox.write(".env.bak-tasks-setup-20261101", _CONFIGURED)
    lent = {
        "DEVBOX_SECRETS_LENT": "1",
        "DEVBOX_SECRETS_NAMES": names,
        "SANDBOX_AI_GATEWAY_DEV_TOKEN": _NEW_TOKEN,
        "MODAL_TOKEN_ID": _MODAL_ID,
        "MODAL_TOKEN_SECRET": _MODAL_SECRET,
    }
    for key, value in lent.items():
        monkeypatch.setenv(key, value)

    result = sandbox.run("--json", "--yes")

    report = json.loads(result.stdout)
    on_disk = "".join(sandbox.snapshot().values())
    assert result.exit_code == 0, result.output
    assert sandbox.minted == []
    assert [secret for secret in removed if secret in on_disk] == []
    assert [secret for secret in (_MODAL_ID, _MODAL_SECRET) if secret not in removed and secret not in on_disk] == []
    assert not {"modal", "token"} & {item["topic"] for item in report["remaining"]}
    assert report["restart"] == _shared.LENT_RESTART_COMMAND


@pytest.mark.parametrize(
    "env", ["", "MODAL_TOKEN_ID=\nMODAL_TOKEN_SECRET=\n", "MODAL_TOKEN_ID= # later\nMODAL_TOKEN_SECRET= # later\n"]
)
def test_missing_modal_token_is_written_as_1password_refs_to_env_local(sandbox: Sandbox, env: str) -> None:
    sandbox.write(".env", env)

    result = sandbox.run("--yes")

    assert result.exit_code == 0, result.output
    written = env_file.values(sandbox.read(".env.local"))
    assert written["MODAL_TOKEN_ID"] == [f"{setup.MODAL_OP_ITEM}/MODAL_TOKEN_ID"]
    assert written["MODAL_TOKEN_SECRET"] == [f"{setup.MODAL_OP_ITEM}/MODAL_TOKEN_SECRET"]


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
@pytest.mark.parametrize("expires_in,remaining_usd", [(timedelta(hours=1), None), (timedelta(hours=12), 0.0)])
def test_unattended_runs_list_the_token_mint_instead_of_opening_a_browser(
    sandbox: Sandbox, args: tuple[str, ...], exit_code: int, expires_in: timedelta, remaining_usd: float | None
) -> None:
    sandbox.write(".env", _CONFIGURED)
    sandbox.token_expires_in = expires_in
    sandbox.token_remaining_usd = remaining_usd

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
        "Plan\n"
        "  update   SANDBOX_PROVIDER             docker → MODAL_DOCKER\n"
        "           .env · like production\n"
        "  disable  SANDBOX_LLM_GATEWAY_URL      http://localhost:3308 → (commented out)\n"
        "           .env.local · legacy, retired\n"
        "  8 unchanged (--verbose to show)\n"
        "\n"
        "1 to update · 1 to disable · 8 unchanged\n"
        "\n"
        "[DRY-RUN] Nothing changed.\n"
    )


@pytest.mark.parametrize(
    "line,disabled",
    [
        ("OBJECT_STORAGE_PUBLIC_ENDPOINT=https://abc.ngrok-free.app\n", True),
        ("OBJECT_STORAGE_PUBLIC_ENDPOINT=http://localhost:19000\n", False),
        ("SANDBOX_API_URL=https://abc.ngrok-free.app\n", False),
        ("WEBHOOK_URL=https://abc.ngrok.io/hook\n", True),
        ("NOTES=my-ngrok-account\n", False),
        ("NGROK_AUTHTOKEN=2abcngrokxyz\n", False),
        ("OBJECT_STORAGE_PUBLIC_ENDPOINT=https://ngrok.example.com\n", False),
    ],
)
def test_ngrok_values_are_commented_out(sandbox: Sandbox, line: str, disabled: bool) -> None:
    sandbox.write(".env", _CONFIGURED + line)

    sandbox.run("--yes")

    assert (f"{_shared.DISABLE_MARKER}{line}" in sandbox.read(".env")) is disabled


@pytest.mark.parametrize("args", [("--dry-run",), ("--dry-run", "--json")])
def test_disable_rows_show_only_the_url_origin(sandbox: Sandbox, args: tuple[str, ...]) -> None:
    sandbox.write(".env", _CONFIGURED + "WEBHOOK_URL=https://user:hunter2@abc.ngrok.app/hook?key=s3cret\n")

    result = sandbox.run(*args)

    assert ("https://abc.ngrok.app" in result.stdout, "hunter2" in result.stdout, "s3cret" in result.stdout) == (
        True,
        False,
        False,
    )


@pytest.mark.parametrize("current,kept", [(None, False), (_EXAMPLE_JWT, False), (_MY_JWT, True)])
def test_the_sandbox_jwt_key_is_per_machine(sandbox: Sandbox, current: str | None, kept: bool) -> None:
    configured = _CONFIGURED.replace(f'SANDBOX_JWT_PRIVATE_KEY="{_MY_JWT}"\n', "")
    sandbox.write(".env", configured + (f'SANDBOX_JWT_PRIVATE_KEY="{current}"\n' if current else ""))

    result = sandbox.run("--yes")

    written = env_file.values(sandbox.read(".env") + sandbox.read(".env.local"))["SANDBOX_JWT_PRIVATE_KEY"]
    assert (written[-1], "PRIVATE KEY" in result.stdout) == (_MY_JWT if kept else _NEW_JWT, False)


_REAL_EXAMPLE_JWT = setup._new_jwt_key()
_REAL_MY_JWT = setup._new_jwt_key()
_REAL_OTHER_JWT = setup._new_jwt_key()


def _public(private_key: str) -> str:
    public = setup._public_pem(private_key)
    assert public is not None
    return public.replace("\n", "\\n")


@pytest.mark.parametrize(
    "key,value,disabled",
    [
        ("SANDBOX_JWT_PUBLIC_KEY", _public(_REAL_EXAMPLE_JWT), True),
        ("SANDBOX_JWT_PUBLIC_KEY", _public(_REAL_OTHER_JWT), True),
        ("SANDBOX_JWT_PUBLIC_KEY", _public(_REAL_MY_JWT), False),
        ("SANDBOX_JWT_PUBLIC_KEY_SECONDARY", _public(_REAL_EXAMPLE_JWT), True),
        ("SANDBOX_JWT_PUBLIC_KEY_SECONDARY", _public(_REAL_OTHER_JWT), False),
        ("SANDBOX_JWT_PRIVATE_KEY_SECONDARY", _REAL_EXAMPLE_JWT, True),
        ("SANDBOX_JWT_PRIVATE_KEY_SECONDARY", _REAL_OTHER_JWT, False),
    ],
)
def test_jwt_keys_that_trust_the_example_key_are_disabled(
    sandbox: Sandbox, key: str, value: str, disabled: bool
) -> None:
    sandbox.write(".env.example", _EXAMPLE.replace(_EXAMPLE_JWT, _REAL_EXAMPLE_JWT))
    configured = _CONFIGURED.replace(_MY_JWT, _REAL_MY_JWT)
    sandbox.write(".env", configured + f'{key}="{value}"\n')

    sandbox.run("--yes")

    assert (key not in env_file.values(sandbox.read(".env"))) == disabled


def test_a_generated_jwt_key_is_a_writable_rsa_key() -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    value = setup._new_jwt_key()

    key = serialization.load_pem_private_key(value.replace("\\n", "\n").encode(), password=None)
    assert (env_file.is_safe_value(value), isinstance(key, rsa.RSAPrivateKey)) == (True, True)


def test_long_keys_keep_a_space_before_their_value(sandbox: Sandbox) -> None:
    sandbox.write(".env", _CONFIGURED + "OBJECT_STORAGE_PUBLIC_ENDPOINT=https://abc.ngrok.app\n")

    result = sandbox.run("--dry-run")

    assert "OBJECT_STORAGE_PUBLIC_ENDPOINT https://" in result.stdout


@pytest.mark.parametrize("args,shows_kept", [((), False), (("--verbose",), True)])
def test_unchanged_keys_collapse_unless_verbose(sandbox: Sandbox, args: tuple[str, ...], shows_kept: bool) -> None:
    sandbox.write(".env", _CONFIGURED)

    result = sandbox.run("--dry-run", *args)

    assert ("  keep     MODAL_TOKEN_SECRET" in result.stdout) is shows_kept
    assert ("9 unchanged (--verbose to show)" in result.stdout) is not shows_kept


@pytest.mark.parametrize("no_color,has_ansi", [("", True), ("1", False)])
def test_colour_follows_the_terminal_and_no_color(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, no_color: str, has_ansi: bool
) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)

    result = sandbox.run("--dry-run", color=True)

    assert ("\x1b[" in result.stdout) is has_ansi


def test_json_reports_the_plan_checks_and_steps_with_secrets_masked(sandbox: Sandbox) -> None:
    sandbox.write(".env", _CONFIGURED.replace(f"SANDBOX_API_URL=https://{_DNS}\n", ""))
    sandbox.token_expires_in = timedelta(hours=1)

    result = sandbox.run("--json", "--yes", "--non-interactive")

    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    rows = {row["key"]: row for row in report["plan"]}
    assert rows["SANDBOX_API_URL"]["action"] == "add"
    assert rows["MODAL_TOKEN_SECRET"]["current"] == "…lue2"
    assert report["writes"] == [{"file": ".env.local", "backup": None}]
    assert {check["label"]: check["ok"] for check in report["checks"]}["Modal token set"] is True
    assert [step["topic"] for step in report["remaining"]] == ["token"]
    assert report["restart"] == _shared.RESTART_COMMAND
    assert not [secret for secret in _SECRETS if secret in result.stdout]


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize(
    "lock,restart",
    [
        ("held", _shared.RESTART_DETACHED_COMMAND),
        ("stale", _shared.RESTART_COMMAND),
        (None, _shared.RESTART_COMMAND),
    ],
)
def test_restart_hint_follows_a_detached_stack(sandbox: Sandbox, lock: str | None, restart: str, as_json: bool) -> None:
    sandbox.write(".env", _CONFIGURED.replace(f"SANDBOX_API_URL=https://{_DNS}\n", ""))
    lock_path = sandbox.root / setup.PHROCS_LOCK
    if lock is not None:
        lock_path.parent.mkdir(parents=True)
        lock_path.touch()

    with lock_path.open("a") if lock == "held" else contextlib.nullcontext() as held:
        if held is not None:
            fcntl.flock(held, fcntl.LOCK_EX)
        result = sandbox.run(*(["--json"] if as_json else []), "--yes", "--non-interactive")

    assert result.exit_code == 0, result.output
    if as_json:
        assert json.loads(result.stdout)["restart"] == restart
    else:
        assert f"  {restart}\n" in result.stdout


def test_op_without_an_account_leaves_a_manual_step_and_never_prompts(sandbox: Sandbox) -> None:
    sandbox.op_accounts = "[]"

    result = sandbox.run("--yes")

    assert result.exit_code == 0, result.output
    assert setup.MODAL_STEP in _flat(result.stdout)
    assert "MODAL_TOKEN_ID" not in env_file.values(sandbox.read(".env.local"))
    assert [(call["start_new_session"], call["stdin"]) for call in sandbox.op_calls] == [(True, subprocess.DEVNULL)]


def test_dry_run_never_runs_op(sandbox: Sandbox) -> None:
    result = sandbox.run("--dry-run")

    assert result.exit_code == 0, result.output
    assert sandbox.op_calls == []


@pytest.mark.parametrize(
    "terminal,funnel_up,args,answer,started",
    [
        (True, False, (), "y\n", True),
        (True, False, (), "n\n", False),
        (True, True, (), "y\n", False),
        (False, False, (), "y\n", False),
        (True, False, ("--json",), "y\n", False),
        (True, False, ("--non-interactive",), "y\n", False),
        (True, False, ("--yes",), "y\n", False),
    ],
)
def test_setup_offers_to_start_the_funnel_only_when_it_can(
    sandbox: Sandbox, terminal: bool, funnel_up: bool, args: tuple[str, ...], answer: str, started: bool
) -> None:
    sandbox.write(".env", _CONFIGURED)
    sandbox.terminal = terminal
    sandbox.funnel_up = funnel_up

    sandbox.run(*args, answer=answer)

    assert bool(sandbox.funnel_starts) is started
