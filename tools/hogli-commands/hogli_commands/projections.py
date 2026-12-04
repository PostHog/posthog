"""Checked-in projections of Python modules into files other languages read.

A projection carries data that no API endpoint serves, such as the task model catalog,
from the Python module that owns it to TypeScript or JSON the web app, the desktop app or
the MCP server imports. When the frontend needs the values an API accepts or returns, a
typed serializer field and the generated ``*EnumApi`` do that job instead.

Every projection is an entry in ``PROJECTIONS``. Do not add a script for a new one:
write a renderer module next to the data, register it here, and run
``hogli build:projections``. ``posthog/test/repo_invariants/test_generated_files_are_registered.py``
fails on a ``*.generated.*`` file that no entry and no known pipeline produces.

A renderer is a Python file with a ``render()`` function that returns the full text of
each output, keyed by its repo-relative path. It raises ``ValueError`` to refuse a render,
and the runner reports the message and writes nothing. It never writes files and never parses
arguments; this module does both, so ``--check`` and the write path cannot disagree.

A renderer returns valid source and leaves the style to the formatter of the workspace
that owns the output: ruff for Python, oxfmt at the repo root, and Biome under
``products/desktop``, ``products/mobile`` and ``packages/agent``. The runner formats every
output that one of them reads before it compares or writes, so a generated file looks like the code around it
and no formatter needs an exemption for it.

Each projection has a tier. ``Tier.PREFLIGHT`` projections are pure and quick, so the
pre-push ``hogli ci:preflight`` checks them. ``Tier.CI`` projections are too slow or need too
much of the project environment to check on every push, for example because they set Django up.
Preflight only advises a regen for them, and the CI drift check, which runs every tier, fails
when one is stale.
"""

from __future__ import annotations

import os
import sys
import json
import runpy
import tomllib
import tempfile
import subprocess
import importlib.metadata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import yaml
import click
from hogli.manifest import REPO_ROOT

REGISTRY = "tools/hogli-commands/hogli_commands/projections.py"


class Tier(StrEnum):
    PREFLIGHT = "preflight"
    CI = "ci"


@dataclass(frozen=True)
class Projection:
    name: str
    # Repo-relative path of the renderer module. It is loaded by path, so a renderer
    # inside `posthog/` or `products/` does not import that package's `__init__`.
    renderer: str
    # Repo-relative globs whose change needs a regeneration. The renderer always counts.
    inputs: tuple[str, ...]
    # Repo-relative paths of every file the renderer returns.
    outputs: tuple[str, ...]
    # The renderer imports Django models, so the runner sets Django up before it loads the renderer.
    django: bool = False
    tier: Tier = Tier.PREFLIGHT

    def __post_init__(self) -> None:
        # Django setup needs the full project environment and its settings. A worktree for light
        # work can import posthog and still fail the setup, and the pre-push hook would then block
        # the push with a drift message for a file that is not stale.
        if self.django and self.tier is Tier.PREFLIGHT:
            raise ValueError(f"{self.name} sets Django up, so it must use Tier.CI")

    @property
    def triggers(self) -> tuple[str, ...]:
        return (self.renderer, *self.inputs)


PROJECTIONS: tuple[Projection, ...] = (
    Projection(
        name="taxonomy",
        renderer="posthog/taxonomy/projection.py",
        inputs=("posthog/taxonomy/*",),
        outputs=(
            "frontend/src/taxonomy/core-filter-definitions-by-group.json",
            "services/mcp/src/lib/trace-property-allowlist.generated.ts",
        ),
    ),
    Projection(
        name="object-tags",
        renderer="posthog/object_tags/projection.py",
        inputs=("posthog/object_tags/*",),
        outputs=(
            "products/desktop/packages/core/src/inbox/objectKinds.generated.ts",
            "packages/agent/packages/agent-contracts/src/objectTagKinds.generated.ts",
            "frontend/src/lib/components/AgentObjectTags/objectKinds.generated.ts",
            "products/mobile/src/features/chat/objectKinds.generated.ts",
        ),
    ),
    Projection(
        name="task-model-catalog",
        renderer="products/tasks/scripts/model_catalog_projection.py",
        inputs=("products/tasks/backend/model_catalog.py",),
        outputs=(
            "products/tasks/frontend/modelCatalog.generated.ts",
            "packages/agent/packages/agent-contracts/src/model-catalog.generated.ts",
        ),
    ),
    Projection(
        name="oauth-scopes",
        renderer="posthog/scopes_projection.py",
        inputs=("posthog/scopes/*",),
        outputs=(
            "services/mcp/src/lib/oauth-scopes.generated.ts",
            "frontend/src/lib/oauthScopes.generated.ts",
        ),
    ),
    Projection(
        name="scope-docs",
        renderer="posthog/scope_docs_projection.py",
        inputs=("posthog/scope_docs.py", "posthog/scopes/*", "products/*/backend/scopes.py"),
        outputs=("frontend/src/lib/scopeDocs.generated.ts",),
    ),
    Projection(
        name="cli-notices",
        renderer="posthog/cli_notices_projection.py",
        inputs=("posthog/cli_notices.py",),
        outputs=("hog/release/notices.generated.json",),
    ),
    Projection(
        name="commands",
        renderer="products/commands/backend/commands_projection.py",
        inputs=("products/commands/backend/logic/schema.py",),
        outputs=(
            "products/commands/commands.generated.json",
            "products/commands/COMMANDS.generated.md",
        ),
    ),
    Projection(
        name="integration-kinds",
        renderer="posthog/integrations/kinds_projection.py",
        inputs=(
            "posthog/integrations/catalogue.py",
            "posthog/integrations/contracts.py",
            "posthog/integrations/enums.py",
        ),
        outputs=("posthog/integrations/kinds_generated.py",),
    ),
    Projection(
        name="credentials-catalogue",
        renderer="posthog/integrations/catalogue_projection.py",
        inputs=(
            "services/credentials-service/src/catalogue.ts",
            "services/credentials-service/src/providers/*",
        ),
        outputs=("posthog/integrations/catalogue_generated.json",),
    ),
    Projection(
        name="schema-latest-versions",
        renderer="posthog/schema_migrations/latest_versions_projection.py",
        inputs=("posthog/schema_migrations/*", "posthog/schema.py"),
        outputs=("frontend/src/queries/schema/latest-versions.json",),
    ),
    Projection(
        name="cohort-seeder-flag-evaluations-json-documents",
        renderer="products/cohorts/backend/backfill/flag_evaluations_json_documents_projection.py",
        inputs=(
            "posthog/hogql/printer/events_json_document.py",
            "posthog/hogql/constants.py",
            "posthog/hogql/escape_sql.py",
            "posthog/clickhouse/events_json.py",
        ),
        outputs=("rust/cohort-seeder/src/clickhouse/flag_evaluations_json_documents.generated.json",),
        # The renderer loads the project settings through the HogQL printer package. Setting Django up
        # first loads them with TEST set. With TEST set, the app ready() hooks do not connect to Postgres.
        django=True,
        tier=Tier.CI,
    ),
    Projection(
        name="warehouse-source-fields",
        renderer="products/warehouse_sources/backend/temporal/data_imports/sources/common/fields_projection.py",
        inputs=(
            "products/warehouse_sources/sources/*",
            "products/warehouse_sources/backend/temporal/data_imports/sources/*",
            "products/warehouse_sources/backend/facade/*",
        ),
        outputs=(
            "products/warehouse_sources/backend/facade/credential_kinds.py",
            "products/warehouse_sources/backend/facade/credential_auth_types.py",
            "products/warehouse_sources/backend/temporal/data_imports/sources/field_classification.csv",
        ),
        django=True,
        tier=Tier.CI,
    ),
)


@dataclass(frozen=True)
class Formatter:
    package: str
    binary: str
    workspace: str
    config: str
    lockfile: str
    # Arguments that make the formatter read stdin and print to stdout. The output path
    # follows them, so the formatter picks the parser and config rules for that file.
    stdin_args: tuple[str, ...]


OXFMT = Formatter(
    package="oxfmt",
    binary="oxfmt",
    workspace=".",
    config=".oxfmtrc.json",
    lockfile="pnpm-lock.yaml",
    stdin_args=("--stdin-filepath",),
)
BIOME = Formatter(
    package="@biomejs/biome",
    binary="biome",
    workspace="products/desktop",
    config="products/desktop/biome.jsonc",
    lockfile="products/desktop/pnpm-lock.yaml",
    stdin_args=("format", "--stdin-file-path"),
)
AGENT_BIOME = Formatter(
    package="@biomejs/biome",
    binary="biome",
    workspace="packages/agent",
    config="packages/agent/biome.jsonc",
    lockfile="packages/agent/pnpm-lock.yaml",
    stdin_args=("format", "--stdin-file-path"),
)
MOBILE_BIOME = Formatter(
    package="@biomejs/biome",
    binary="biome",
    workspace="products/mobile",
    config="products/mobile/biome.json",
    lockfile="products/mobile/pnpm-lock.yaml",
    stdin_args=("format", "--stdin-file-path"),
)
# A Python package, not an npm one: the runner reads its version from uv.lock and runs it from the
# Python environment, which the Python CI job has without node_modules.
RUFF = Formatter(
    package="ruff",
    binary="ruff",
    workspace=".",
    config="pyproject.toml",
    lockfile="uv.lock",
    stdin_args=("format", "--stdin-filename"),
)
FORMATTERS = (OXFMT, BIOME, AGENT_BIOME, MOBILE_BIOME, RUFF)


# No formatter in the repo reads these, so the runner keeps the rendered text as it is.
UNFORMATTED_SUFFIXES = (".csv",)


def formatter_for(path: str) -> Formatter | None:
    if path.endswith(UNFORMATTED_SUFFIXES):
        return None
    if path.endswith(".py"):
        return RUFF
    for formatter in (BIOME, AGENT_BIOME, MOBILE_BIOME):
        if path.startswith(f"{formatter.workspace}/"):
            return formatter
    return OXFMT


def projections_of(tier: Tier | None) -> tuple[Projection, ...]:
    return tuple(projection for projection in PROJECTIONS if tier is None or projection.tier is tier)


def all_triggers(tier: Tier | None = None) -> tuple[str, ...]:
    # The registry and the formatter configs and lockfiles count too: each can change
    # what a projection writes.
    return (
        REGISTRY,
        *(path for formatter in FORMATTERS for path in (formatter.config, formatter.lockfile)),
        *(trigger for projection in projections_of(tier) for trigger in projection.triggers),
    )


def all_outputs(tier: Tier | None = None) -> tuple[str, ...]:
    return tuple(output for projection in projections_of(tier) for output in projection.outputs)


class OutputFormatter:
    """Runs rendered text through the formatter of the workspace that owns the output."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root
        self._commands: dict[Formatter, list[str]] = {}
        # An empty npm project. Inside the repo, npm reads package.json, takes the formatter
        # as already installed and runs nothing.
        self._npm_prefix = tempfile.TemporaryDirectory()

    def _locked_version(self, formatter: Formatter) -> str:
        if formatter == RUFF:
            lock = tomllib.loads((self.repo_root / formatter.lockfile).read_text())
            return next(package["version"] for package in lock["package"] if package["name"] == formatter.package)
        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
        lock = yaml.load((self.repo_root / formatter.lockfile).read_text(), Loader=loader)
        return lock["importers"]["."]["devDependencies"][formatter.package]["version"]

    def _command(self, formatter: Formatter) -> list[str]:
        # The installed copy when it matches the lockfile, so a local run stays offline.
        # CI's Python job has no node_modules, so it runs the locked version through npm.
        if formatter not in self._commands and formatter == RUFF:
            version = self._locked_version(formatter)
            installed_version: str | None
            try:
                installed_version = importlib.metadata.version(formatter.package)
            except importlib.metadata.PackageNotFoundError:
                installed_version = None
            if installed_version == version:
                self._commands[formatter] = [sys.executable, "-m", formatter.binary]
            else:
                self._commands[formatter] = ["uvx", f"{formatter.package}=={version}"]
        if formatter not in self._commands:
            version = self._locked_version(formatter)
            node_modules = self.repo_root / formatter.workspace / "node_modules"
            installed = node_modules / formatter.package / "package.json"
            if installed.exists() and json.loads(installed.read_text())["version"] == version:
                command = [str(node_modules / ".bin" / formatter.binary)]
            else:
                command = ["npm", "exec", "--yes", "--prefer-offline", f"--prefix={self._npm_prefix.name}"]
                command += [f"--package={formatter.package}@{version}", "--", formatter.binary]
            self._commands[formatter] = command
        return self._commands[formatter]

    def format(self, path: str, text: str) -> str:
        formatter = formatter_for(path)
        if formatter is None:
            return text
        result = subprocess.run(
            [*self._command(formatter), *formatter.stdin_args, str(self.repo_root / path)],
            input=text,
            cwd=self.repo_root / formatter.workspace,
            capture_output=True,
            encoding="utf-8",
            timeout=300,
            check=False,
        )
        if result.returncode != 0:
            raise click.ClickException(f"{formatter.binary} could not format {path}:\n{result.stderr or result.stdout}")
        return result.stdout


class ProjectionRunner:
    def __init__(self, repo_root: Path, projections: Iterable[Projection], formatter: OutputFormatter) -> None:
        self.repo_root = repo_root
        self.projections = tuple(projections)
        self.formatter = formatter

    def render(self, projection: Projection) -> dict[str, str]:
        # Ahead of site-packages, so a renderer that imports `posthog` reads this
        # checkout and not an installed copy of the same name.
        if str(self.repo_root) not in sys.path:
            sys.path.insert(0, str(self.repo_root))
        if projection.django:
            _setup_django()
        render: Callable[[], dict[str, str]] = runpy.run_path(str(self.repo_root / projection.renderer))["render"]
        try:
            rendered = render()
        except ValueError as error:
            raise click.ClickException(f"{projection.name}: {error}") from error
        if set(rendered) != set(projection.outputs):
            raise click.ClickException(
                f"{projection.renderer} rendered {sorted(rendered)}, but the registry declares "
                f"{sorted(projection.outputs)} for '{projection.name}'. Keep the two in step."
            )
        return {path: self.formatter.format(path, text) for path, text in rendered.items()}

    def stale(self, projection: Projection) -> list[str]:
        # Bytes, not text, so no newline translation can hide or invent a difference.
        return [path for path, contents in self.render(projection).items() if self._read(path) != contents.encode()]

    def write(self, projection: Projection) -> list[str]:
        written: list[str] = []
        for path, contents in self.render(projection).items():
            target = self.repo_root / path
            if self._read(path) == contents.encode():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents.encode())
            written.append(path)
        return written

    def _read(self, path: str) -> bytes | None:
        # None, not b"", so a missing file never matches an empty rendered output.
        target = self.repo_root / path
        return target.read_bytes() if target.exists() else None


def _setup_django() -> None:
    import django
    from django.apps import apps

    if apps.ready:
        return
    # TEST keeps app ready() hooks away from Redis, Kafka and Celery, which the CI drift check does not have.
    os.environ.setdefault("DEBUG", "1")
    os.environ.setdefault("TEST", "1")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "posthog.settings")
    django.setup()


def _select(only: tuple[str, ...], tier: Tier | None = None) -> tuple[Projection, ...]:
    names = {projection.name for projection in PROJECTIONS}
    unknown = sorted(set(only) - names)
    if unknown:
        raise click.BadParameter(f"unknown projection(s) {unknown}; known: {sorted(names)}", param_hint="--only")
    return tuple(projection for projection in projections_of(tier) if not only or projection.name in only)


@click.command(name="build:projections")
@click.option("--check", is_flag=True, help="Exit 1 if a checked-in output is out of date, without writing anything.")
@click.option("--only", multiple=True, metavar="NAME", help="Run only this projection. Repeat for several.")
@click.option(
    "--tier",
    type=click.Choice([tier.value for tier in Tier]),
    help="Run only the projections of this tier. Preflight checks the preflight tier, CI checks all.",
)
def cmd_build_projections(check: bool, only: tuple[str, ...], tier: str | None) -> None:
    """Regenerate the checked-in projections of Python modules (no dev stack needed)."""
    selected = _select(only, Tier(tier) if tier else None)
    runner = ProjectionRunner(REPO_ROOT, selected, OutputFormatter(REPO_ROOT))
    if check:
        stale = [(projection, path) for projection in runner.projections for path in runner.stale(projection)]
        if not stale:
            return
        # stdout, because ci:preflight reports `result.stdout or result.stderr`.
        for projection, path in stale:
            click.echo(f"{path} is out of date with {', '.join(projection.inputs)}.")
        click.echo("Run `hogli build:projections` and commit the result.")
        raise SystemExit(1)
    for projection in runner.projections:
        written = runner.write(projection)
        click.echo(f"{projection.name}: {'wrote ' + ', '.join(written) if written else 'already up to date'}")
