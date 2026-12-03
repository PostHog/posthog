"""Auto-detecting test runner for hogli.

Detects the test type from a file path and dispatches to the correct runner
(pytest, Jest, Playwright, cargo test, go test) with appropriate options.
"""

from __future__ import annotations

import os
import json
import shlex
import tomllib
import platform
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import click
from hogli.command_types import _run
from hogli.manifest import REPO_ROOT

from hogli_commands.change_detection import changed_files

_PYTHON_ROOTS = ("posthog/", "ee/", "products/", "common/", "dags/", "tools/", "services/")

_DESKTOP_ROOT = "products/desktop"
_AGENT_WORKSPACE_ROOT = "packages/agent"
_NESTED_VITEST_ROOTS = (_DESKTOP_ROOT, _AGENT_WORKSPACE_ROOT)
_MCP_ROOT = "services/mcp"
_MCP_VITEST_CONFIGS_BY_DIR = (
    ("tests/hono", "vitest.hono.config.mts"),
    ("tests/live", "vitest.live.config.mts"),
)
_MCP_INTEGRATION_CONFIG = "vitest.integration.config.mts"

# CI runs each product with these arguments from products/<name>/. PRODUCT_PYTEST_ARGV in
# .github/scripts/turbo-discover.js holds the same list for the CI matrix, so change both.
PRODUCT_PYTEST_ARGV = ("-c", "../../pytest.ini", "--rootdir", "../..", "-v", "--tb=short", ".")


def _is_test_file(path: str, rs_cfg_test: set[str] | None = None) -> bool:
    """Check if a file path looks like a test file for any supported language.

    Args:
        path: Repo-relative file path.
        rs_cfg_test: Pre-computed set of .rs files containing #[cfg(test)].
            When provided, avoids reading each .rs file from disk.
    """
    name = PurePosixPath(path).name
    if path.endswith(".py"):
        return name.startswith("test_")
    if path.endswith((".test.ts", ".test.tsx")):
        return True
    if path.endswith(".spec.ts") and path.startswith("playwright/"):
        return True
    if path.endswith("_test.go"):
        return True
    if path.endswith(".rs"):
        if path.endswith("_test.rs") or "/tests/" in path:
            return True
        if rs_cfg_test is not None:
            return path in rs_cfg_test
    return False


def _batch_find_rs_cfg_test(dir_path: str) -> set[str]:
    """Batch-find .rs files containing inline #[cfg(test)] with a single grep."""
    try:
        result = subprocess.run(
            ["grep", "-rl", "--include=*.rs", r"#\[cfg(test)\]", dir_path],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        return {line for line in result.stdout.strip().splitlines() if line}
    except OSError:
        return set()


def _find_test_files_for_source(path: str) -> list[str]:
    """Given a non-test source file, find corresponding test files using naming conventions.

    Returns repo-relative paths to test files that exist on disk.
    """
    p = PurePosixPath(path)
    stem = p.stem
    suffix = p.suffix
    parent = str(p.parent)

    candidates: list[str] = []

    if suffix == ".py":
        test_name = f"test_{stem}.py"
        candidates.append(str(PurePosixPath(parent) / test_name))
        candidates.append(str(PurePosixPath(parent) / "test" / test_name))
        candidates.append(str(PurePosixPath(parent) / "tests" / test_name))

    elif suffix in (".ts", ".tsx"):
        candidates.append(str(PurePosixPath(parent) / f"{stem}.test{suffix}"))
        if suffix == ".ts":
            candidates.append(str(PurePosixPath(parent) / f"{stem}.test.tsx"))

    elif suffix == ".go":
        candidates.append(str(PurePosixPath(parent) / f"{stem}_test.go"))

    elif suffix == ".rs":
        candidates.append(str(PurePosixPath(parent) / f"{stem}_test.rs"))
        parts = PurePosixPath(parent).parts
        if "src" in parts:
            src_idx = len(parts) - 1 - list(reversed(parts)).index("src")
            tests_parent = PurePosixPath(*parts[:src_idx]) / "tests"
            candidates.append(str(tests_parent / f"{stem}.rs"))
            candidates.append(str(tests_parent / f"{stem}_test.rs"))

    rs_cfg_test = _batch_find_rs_cfg_test(parent) if suffix == ".rs" else None
    return [c for c in candidates if (REPO_ROOT / c).is_file() and _is_test_file(c, rs_cfg_test=rs_cfg_test)]


def _find_test_files(dir_path: str) -> list[str]:
    """Find all test files recursively in a directory."""
    abs_dir = REPO_ROOT / dir_path
    rs_cfg_test = _batch_find_rs_cfg_test(dir_path)

    test_files = []
    for p in sorted(abs_dir.rglob("*")):
        if p.is_file():
            try:
                rel = str(p.relative_to(REPO_ROOT))
            except ValueError:
                continue
            if _is_test_file(rel, rs_cfg_test=rs_cfg_test):
                test_files.append(rel)
    return test_files


@dataclass
class TestRunConfig:
    """Result of test type detection."""

    test_type: str
    command: list[str]
    description: str
    env: dict[str, str] = field(default_factory=dict)
    cwd: Path | None = None

    @property
    def env_or_none(self) -> dict[str, str] | None:
        return self.env or None


_DIRECTORY_HINT_MIN_FILES = 10
_PYTEST_VERBOSITY_ARGS = {"-q", "--quiet", "-v", "-vv", "-vvv", "--verbose", "-s", "--capture"}
_DEV_STACK_BAKE_MANIFEST = Path("/opt/posthog/dev-stack-bake.json")


def _in_cloud_task_sandbox() -> bool:
    return bool(os.environ.get("POSTHOG_TASK_RUN_ID")) and not os.environ.get("HOGLI_TEST_VERBOSE")


def _seeded_test_database_ready() -> bool:
    try:
        import psycopg

        with psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            user=os.environ.get("PGUSER", "posthog"),
            password=os.environ.get("PGPASSWORD", "posthog"),
            dbname="test_posthog",
            connect_timeout=2,
        ) as connection:
            row = connection.execute("SELECT to_regclass('posthog_team')").fetchone()
            return bool(row and row[0] is not None)
    except Exception:
        return False


def _warn_if_dev_stack_is_down(command: list[str]) -> None:
    if command[:1] != ["pytest"] or not os.environ.get("POSTHOG_TASK_RUN_ID"):
        return
    if not _DEV_STACK_BAKE_MANIFEST.exists() or _seeded_test_database_ready():
        return
    click.secho(
        "The migrated test_posthog database is not reachable, so a test that needs one will "
        "fail or replay every migration. This image ships it: run `bootstrap-dev-stack`, then "
        "`hogli start -y -d && hogli wait`. Do not start your own database container, because "
        "it takes the port the baked stack needs. See docs/internal/cloud-task-sandbox.md.",
        fg="yellow",
    )


def _quiet_pytest_in_cloud_sandbox(command: list[str], extra_args: list[str]) -> list[str]:
    """A cloud task agent reads pytest output as tokens, so in a sandbox the default swaps
    ``-s`` (stream every print) and the product run's ``-v`` (one line per test) for ``-q``
    unless the agent chose a verbosity."""
    if command[:1] != ["pytest"] or not _in_cloud_task_sandbox():
        return command
    if any(arg.split("=", 1)[0] in _PYTEST_VERBOSITY_ARGS for arg in extra_args):
        return command
    return ["-q" if arg in ("-s", "-v") else arg for arg in command]


def _hint_scoped_run(dir_path: str) -> None:
    if not _in_cloud_task_sandbox():
        return
    file_count = len(_find_test_files(dir_path))
    if file_count < _DIRECTORY_HINT_MIN_FILES:
        return
    click.secho(
        f"Running every test under {dir_path} ({file_count} files). For changes on this branch, "
        "`hogli test --changed` or a single test file is faster and quieter.",
        fg="yellow",
    )


def _python_env() -> dict[str, str]:
    """Environment variables needed for Python test runs."""
    env: dict[str, str] = {"REDIS_URL": "redis:///"}
    if platform.system() == "Darwin":
        env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
    return env


def _resolve_to_repo_relative(file_path: str) -> str:
    """Convert absolute or relative path to repo-relative path.

    Handles pytest node IDs (path::Class::method) by only resolving
    the file path portion, then reattaching the node ID.
    """
    node_id_suffix = ""
    if "::" in file_path:
        parts = file_path.split("::", 1)
        file_path = parts[0]
        node_id_suffix = "::" + parts[1]

    path = Path(file_path)
    if path.is_absolute():
        try:
            rel = path.relative_to(REPO_ROOT)
        except ValueError:
            return str(path) + node_id_suffix
        return str(rel) + node_id_suffix

    # Relative path: resolve from cwd then make repo-relative
    resolved = Path.cwd() / path
    try:
        rel = resolved.relative_to(REPO_ROOT)
        return str(rel) + node_id_suffix
    except ValueError:
        return file_path + node_id_suffix


def _find_nearest(file_path: str, target_filename: str) -> Path | None:
    """Walk upward from file_path to find the nearest file with target_filename.

    If file_path points to a directory, starts the search there.
    If it points to a file, starts from its parent directory.
    Stops at REPO_ROOT to avoid escaping the repo.
    """
    repo_root = REPO_ROOT.resolve()
    path = Path(file_path)
    if path.is_absolute():
        abs_path = path.resolve()
    else:
        abs_path = (repo_root / path).resolve()
    try:
        abs_path.relative_to(repo_root)
    except ValueError:
        return None

    current = abs_path if abs_path.is_dir() else abs_path.parent
    while True:
        candidate = current / target_filename
        if candidate.exists():
            return candidate
        if current == repo_root or current.parent == current:
            break
        current = current.parent

    return None


def _parse_cargo_package_name(cargo_toml: Path) -> str | None:
    """Extract the package name from a Cargo.toml [package] section."""
    try:
        data = tomllib.loads(cargo_toml.read_text())
        return data.get("package", {}).get("name")
    except (tomllib.TOMLDecodeError, OSError):
        return None


def _parse_package_json_name(package_json: Path) -> str | None:
    """Extract the name field from a package.json."""
    try:
        data = json.loads(package_json.read_text())
        return data.get("name")
    except (json.JSONDecodeError, OSError):
        return None


@dataclass
class _RustTestFilter:
    """Filter for targeting a specific Rust test scope."""

    # Module filter for unit tests (e.g. "utils::throttler"), used with `-- <filter>`
    module: str | None = None
    # Integration test binary name (e.g. "events"), used with `--test <name>`
    integration_test: str | None = None


def _rust_module_filter(file_only: str, crate_toml: Path, node_id: str | None = None) -> _RustTestFilter:
    """Derive a cargo test filter from a .rs file or directory path.

    For ``crate/src/utils/throttler.rs``, returns a module filter ``utils::throttler``.
    For ``crate/tests/events.rs``, returns an integration test filter ``events``.
    Returns an empty filter for paths where narrowing doesn't apply (e.g. lib.rs, crate root).
    """
    abs_path = REPO_ROOT / file_only

    # Integration test files live under <crate>/tests/
    tests_dir = crate_toml.parent / "tests"
    try:
        rel = abs_path.relative_to(tests_dir)
        stem = PurePosixPath(rel).stem
        if not abs_path.is_dir() and stem != "mod":
            return _RustTestFilter(integration_test=stem)
    except ValueError:
        pass

    # Unit tests live under <crate>/src/
    src_dir = crate_toml.parent / "src"
    try:
        rel = abs_path.relative_to(src_dir)
    except ValueError:
        return _RustTestFilter()

    parts = list(rel.parts)

    # For files: strip .rs extension and skip crate-root entry points
    if not abs_path.is_dir():
        parts[-1] = PurePosixPath(parts[-1]).stem
        if parts[-1] in ("mod", "lib", "main"):
            parts.pop()

    if not parts:
        return _RustTestFilter()

    if node_id:
        parts.append(node_id)

    return _RustTestFilter(module="::".join(parts))


def _find_workspace_toml(crate_toml: Path) -> Path | None:
    """Walk up from a crate's Cargo.toml to find the workspace root Cargo.toml."""
    parent = crate_toml.parent.parent
    while parent == REPO_ROOT or REPO_ROOT in parent.parents:
        candidate = parent / "Cargo.toml"
        try:
            is_workspace = candidate.exists() and "[workspace]" in candidate.read_text()
        except OSError:
            is_workspace = False
        if is_workspace:
            return candidate
        if parent == parent.parent:
            break
        parent = parent.parent
    return None


def _detect_rust_test(file_only: str, node_id: str | None = None) -> TestRunConfig:
    """Detect Rust test configuration by finding the nearest Cargo.toml.

    If the nearest Cargo.toml is a crate inside a workspace, uses the workspace
    root manifest with ``-p <package>`` to target the specific crate.
    Accepts an optional node_id (test function name) to filter to a single test.
    """
    crate_toml = _find_nearest(file_only, "Cargo.toml")
    if not crate_toml:
        raise click.UsageError(f"No Cargo.toml found for: {file_only}")

    package_name = _parse_cargo_package_name(crate_toml)
    workspace_toml = _find_workspace_toml(crate_toml)

    manifest = workspace_toml or crate_toml
    manifest_path = str(manifest.relative_to(REPO_ROOT))
    command = ["cargo", "test", f"--manifest-path={manifest_path}"]

    if workspace_toml and package_name:
        command.extend(["-p", package_name])

    test_filter = _rust_module_filter(file_only, crate_toml, node_id)
    if test_filter.integration_test:
        command.extend(["--test", test_filter.integration_test])
        if node_id:
            command.extend(["--", node_id])
    elif test_filter.module:
        command.extend(["--", test_filter.module])

    # Build description
    filter_label = test_filter.integration_test or test_filter.module
    parts = ["Rust test (cargo test"]
    if workspace_toml and package_name:
        parts.append(f" -p {package_name}")
    parts.append(")")
    if filter_label:
        parts.append(f" ({filter_label})")
    desc = "".join(parts)

    return TestRunConfig(test_type="rust", command=command, description=desc)


def _detect_go_test(file_only: str) -> TestRunConfig:
    """Detect Go test configuration by finding the nearest go.mod.

    Accepts any .go file, go.mod, or directory. Runs ``go test`` from the
    module root directory (where go.mod lives) so Go can resolve packages.
    """
    go_mod = _find_nearest(file_only, "go.mod")
    if not go_mod:
        raise click.UsageError(f"No go.mod found for: {file_only}")

    mod_root = go_mod.parent
    mod_root_rel = str(mod_root.relative_to(REPO_ROOT))

    # Compute the test target relative to the module root
    abs_path = REPO_ROOT / file_only
    if abs_path.is_dir():
        try:
            pkg_rel = str(abs_path.relative_to(mod_root))
            target = f"./{pkg_rel}/..." if pkg_rel != "." else "./..."
        except ValueError:
            target = "./..."
    elif PurePosixPath(file_only).name == "go.mod":
        target = "./..."
    else:
        # Single file — run tests in its package directory
        try:
            pkg_rel = str(abs_path.parent.relative_to(mod_root))
            target = f"./{pkg_rel}/..." if pkg_rel != "." else "./..."
        except ValueError:
            target = "./..."

    return TestRunConfig(
        test_type="go",
        command=["go", "test", target],
        cwd=mod_root,
        description=f"Go test (in {mod_root_rel}, go test {target})",
    )


def _nested_vitest_root(path: str) -> str | None:
    for workspace_root in _NESTED_VITEST_ROOTS:
        if path == workspace_root or path.startswith(workspace_root + "/"):
            return workspace_root
    return None


def _detect_desktop_vitest(path: str, node_id: str | None = None) -> TestRunConfig:
    """Detect Vitest configuration for a nested standalone workspace.

    products/desktop and packages/agent are standalone pnpm workspaces whose packages
    test with Vitest; the root Jest config does not collect them, so run vitest from the
    nearest package (its own config and deps). For a workspace root itself, defer to its
    `pnpm test` (turbo), which is what desktop CI runs.
    """
    workspace_root = _nested_vitest_root(path) or _DESKTOP_ROOT
    package_json = _find_nearest(path, "package.json")
    pkg_dir = str(package_json.parent.relative_to(REPO_ROOT)) if package_json else None
    if pkg_dir is None or pkg_dir in (workspace_root, "products", "packages", "."):
        return TestRunConfig(
            test_type="vitest",
            command=["pnpm", "--dir", workspace_root, "test"],
            description=f"{workspace_root} tests via turbo (nested workspace)",
        )

    rel = str(PurePosixPath(path).relative_to(pkg_dir))
    command = ["pnpm", "--dir", pkg_dir, "exec", "vitest", "run"]
    if rel != ".":
        command.append(rel)
    if node_id:
        command.extend(["-t", node_id])

    return TestRunConfig(
        test_type="vitest",
        command=command,
        description=f"Vitest (in {pkg_dir})",
    )


def _is_under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def _mcp_vitest_config(rel: str) -> str | None:
    for directory, config in _MCP_VITEST_CONFIGS_BY_DIR:
        if _is_under(rel, directory):
            return config
    if rel.endswith(".integration.test.ts"):
        return _MCP_INTEGRATION_CONFIG
    return None


def _detect_mcp_vitest(path: str, node_id: str | None = None) -> TestRunConfig:
    rel = str(PurePosixPath(path).relative_to(_MCP_ROOT))
    command = ["pnpm", "--dir", _MCP_ROOT, "exec", "vitest", "run"]
    config = _mcp_vitest_config(rel)
    if config:
        command.extend(["--config", config])
    if rel != ".":
        command.append(rel)
    if node_id:
        command.extend(["-t", node_id])
    return TestRunConfig(
        test_type="vitest",
        command=command,
        description=f"Vitest (in {_MCP_ROOT}, {config or 'default config'})",
    )


def _standalone_uv_project(path: str) -> str | None:
    lockfile = _find_nearest(path, "uv.lock")
    repo_root = REPO_ROOT.resolve()
    if lockfile is None or lockfile.parent == repo_root:
        return None
    return str(lockfile.parent.relative_to(repo_root))


def _detect_uv_project_test(path: str, project_dir: str, node_id: str | None = None) -> TestRunConfig:
    target = str(PurePosixPath(path).relative_to(project_dir))
    if node_id:
        target = f"{target}::{node_id}"
    return TestRunConfig(
        test_type="uv-project",
        command=["uv", "run", "--project", ".", "--all-groups", "--all-extras", "pytest", "-s", target],
        description=f"pytest in the {project_dir} uv project",
        env={"UV_PROJECT_ENVIRONMENT": ""},
        cwd=REPO_ROOT / project_dir,
    )


# Collected by the @posthog/frontend jest config (its `roots` in frontend/jest.config.ts). These quill
# packages declare no jest of their own, so their tests only run from the frontend.
_FRONTEND_JEST_COLLECTED_PREFIXES = (
    "products/",
    "packages/quill/packages/primitives/",
    "packages/quill/packages/components/",
    "packages/quill/packages/tokens/",
    "common/esbuilder/",
)


def _bun_test_script(package_json: Path) -> str | None:
    """The name of the package.json script that runs `bun test`, if the package has one."""
    try:
        scripts = json.loads(package_json.read_text()).get("scripts", {})
    except (json.JSONDecodeError, OSError):
        return None
    return next((name for name, command in scripts.items() if "bun test" in command), None)


def _detect_bun_test(
    file_only: str, package_json: Path, pkg_name: str, script: str, node_id: str | None = None
) -> TestRunConfig:
    pkg_dir = package_json.parent.relative_to(REPO_ROOT)
    rel = str(PurePosixPath(file_only).relative_to(pkg_dir))
    command = ["pnpm", f"--filter={pkg_name}", "run", script]
    if rel != ".":
        # Bun reads an argument without `./` as a name filter, not as a path.
        command.append(f"./{rel}")
    if node_id:
        command.extend(["-t", node_id])
    return TestRunConfig(
        test_type="bun",
        command=command,
        description=f"Bun test (via {pkg_name} {script})",
    )


def _detect_jest_test(file_only: str, file_path: str, node_id: str | None = None) -> TestRunConfig:
    """Detect Jest test configuration by finding the nearest package.json.

    Tests under products/ and common/esbuilder/ are collected by the root @posthog/frontend
    jest config (its `roots` include both), which carries the path aliases and transforms they
    rely on. Their own package.json has no jest config, so route them to @posthog/frontend;
    jest treats the path as a testPathPattern and matches it there.

    A package whose scripts run `bun test` uses `bun:test`, which Jest cannot run, so
    its tests go to that script instead.
    """
    if _nested_vitest_root(file_only):
        return _detect_desktop_vitest(file_only, node_id)
    if _is_under(file_only, _MCP_ROOT):
        return _detect_mcp_vitest(file_only, node_id)
    if file_only.startswith(_FRONTEND_JEST_COLLECTED_PREFIXES):
        pkg_name: str | None = "@posthog/frontend"
    else:
        package_json = _find_nearest(file_only, "package.json")
        if not package_json:
            raise click.UsageError(f"No package.json found for: {file_path}")
        pkg_name = _parse_package_json_name(package_json)
        if not pkg_name:
            raise click.UsageError(f"No name field in {package_json.relative_to(REPO_ROOT)}")
        bun_script = _bun_test_script(package_json)
        if bun_script:
            return _detect_bun_test(file_only, package_json, pkg_name, bun_script, node_id)

    command = ["pnpm", f"--filter={pkg_name}", "exec", "jest", file_only]
    if node_id:
        command.extend(["--testNamePattern", node_id])

    return TestRunConfig(
        test_type="jest",
        command=command,
        description=f"Jest test (via {pkg_name})",
    )


def _detect_product_folder(dir_path: str) -> TestRunConfig | None:
    """A whole product folder runs the command CI runs for it, so a local run collects the same
    tests and skips the same subtrees (products/conftest.py)."""
    normalized = dir_path.rstrip("/")
    parts = PurePosixPath(normalized).parts
    if len(parts) != 2 or parts[0] != "products":
        return None
    # products/desktop is its own Vitest workspace, not a backend product.
    if _nested_vitest_root(normalized):
        return None
    product_dir = REPO_ROOT / "products" / parts[1]
    if not product_dir.is_dir():
        return None
    return TestRunConfig(
        test_type="product",
        command=["pytest", *PRODUCT_PYTEST_ARGV],
        description=f"Product tests from products/{parts[1]} (pytest, as CI runs them)",
        env=_python_env(),
        cwd=product_dir,
    )


def _detect_directory(dir_path: str) -> TestRunConfig:
    """Detect test type for a directory and run all tests in it."""
    # Go: directory contains or is under a go.mod
    if _find_nearest(dir_path, "go.mod"):
        return _detect_go_test(dir_path)

    # Rust: directory contains or is under a Cargo.toml
    if _find_nearest(dir_path, "Cargo.toml"):
        return _detect_rust_test(dir_path)

    # Nested standalone workspaces: Vitest, not the root pytest/Jest routing
    normalized = dir_path.rstrip("/")
    if _nested_vitest_root(normalized):
        return _detect_desktop_vitest(normalized)
    if _is_under(normalized, _MCP_ROOT):
        return _detect_mcp_vitest(normalized)
    uv_project = _standalone_uv_project(normalized)
    if uv_project:
        return _detect_uv_project_test(normalized, uv_project)

    product = _detect_product_folder(normalized)
    if product is not None:
        return product

    # Playwright: directory is under playwright/
    if dir_path.startswith("playwright/") or dir_path == "playwright":
        return TestRunConfig(
            test_type="playwright",
            command=["pnpm", "exec", "playwright", "test", dir_path],
            description="Playwright E2E tests",
        )

    # Python: directory is under a known Python root
    if any(dir_path.startswith(root) or dir_path == root.rstrip("/") for root in _PYTHON_ROOTS):
        return TestRunConfig(
            test_type="python",
            command=["pytest", "-s", dir_path],
            description="Python tests (pytest)",
            env=_python_env(),
        )

    # Jest: directory has a package.json nearby
    if _find_nearest(dir_path, "package.json"):
        return _detect_jest_test(dir_path, dir_path)

    raise click.UsageError(
        f"Could not detect test type for directory: {dir_path}\n\n"
        "Supported: Python, Jest, Bun, Playwright, Rust, Go, and product directories"
    )


def runs_on_playwright(file_path: str) -> bool:
    """Whether `hogli test <file_path>` hands the path to Playwright, resolved from the current directory."""
    try:
        return detect_test_type(_resolve_to_repo_relative(file_path)).test_type == "playwright"
    except click.UsageError:
        return False


def detect_test_type(file_path: str) -> TestRunConfig:
    """Detect the test type from a file or directory path and return run configuration.

    Accepts files, directories, and pytest node IDs (path::Class::method).
    Rules are evaluated in priority order; first match wins.
    """
    # Split node ID (path::selector) — used by Python (pytest) and Rust (cargo test)
    if "::" in file_path:
        file_only, node_id = file_path.split("::", 1)
    else:
        file_only, node_id = file_path, None

    abs_path = REPO_ROOT / file_only

    # Directory: detect type from context
    if abs_path.is_dir():
        return _detect_directory(file_only)

    p = PurePosixPath(file_only)
    ext = p.suffix

    # 1. Playwright E2E tests
    if p.parts and p.parts[0] == "playwright" and file_only.endswith(".spec.ts"):
        return TestRunConfig(
            test_type="playwright",
            command=["pnpm", "exec", "playwright", "test", file_path],
            description="Playwright E2E test",
        )

    # 2. Python tests
    if ext == ".py" and any(file_only.startswith(root) for root in _PYTHON_ROOTS):
        uv_project = _standalone_uv_project(file_only)
        if uv_project:
            return _detect_uv_project_test(file_only, uv_project, node_id)
        return TestRunConfig(
            test_type="python",
            command=["pytest", "-s", file_path],
            description="Python test (pytest)",
            env=_python_env(),
        )

    # 3. Jest tests (*.test.ts, *.test.tsx) — finds nearest package.json to determine pnpm filter
    if file_only.endswith((".test.ts", ".test.tsx")):
        return _detect_jest_test(file_only, file_path, node_id)

    # 4. Rust tests — finds nearest Cargo.toml; supports node IDs (path.rs::test_name)
    if ext == ".rs":
        return _detect_rust_test(file_only, node_id)

    # 5. Go — any .go file or go.mod; finds nearest go.mod and runs from module root
    if ext == ".go" or PurePosixPath(file_only).name == "go.mod":
        return _detect_go_test(file_only)

    raise click.UsageError(
        f"Could not detect test type for: {file_path}\n\n"
        "Supported patterns:\n"
        "  Files:       *.py, *.test.ts(x), *.spec.ts, *.rs, *.go, go.mod\n"
        "  Directories: any directory under a supported test root\n"
        "  Node IDs:    path/to/test.py::TestClass::test_method\n"
        "               path/to/file.rs::test_function_name\n"
        "               path/to/file.test.ts::test name pattern"
    )


# ---------------------------------------------------------------------------
# --changed: find test files changed on the current branch and run them
# ---------------------------------------------------------------------------


def _get_changed_files() -> list[str]:
    """Files changed on the current branch vs master, plus uncommitted changes.

    ``--changed`` is meaningless on master, so guard that here; the diffing itself
    is delegated to the shared change-detection module."""
    branch = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if branch == "master":
        raise click.UsageError("Cannot use --changed on the master branch.")
    # Drop deleted/renamed-away paths — pytest errors on files that no longer exist.
    return [f for f in changed_files() if (REPO_ROOT / f).exists()]


def _detect_all(test_files: list[str]) -> list[tuple[str, TestRunConfig]]:
    """Detect test type for each file, skipping files with unknown types."""
    results: list[tuple[str, TestRunConfig]] = []
    for f in test_files:
        try:
            results.append((f, detect_test_type(f)))
        except click.UsageError:
            click.secho(f"  Skipping (unknown type): {f}", fg="yellow")
    return results


def _has_mixed_extensions(dir_path: str) -> bool:
    """Quick check whether a directory contains files with more than one test-relevant extension."""
    abs_dir = REPO_ROOT / dir_path
    extensions: set[str] = set()
    for p in abs_dir.rglob("*"):
        if p.is_file():
            ext = p.suffix
            if ext in (".py", ".ts", ".tsx", ".go", ".rs"):
                extensions.add(ext)
                if len(extensions) > 1:
                    return True
    return False


def _check_multi_type(dir_path: str) -> tuple[list[tuple[str, TestRunConfig]], set[str]] | None:
    """Check if a directory contains test files of multiple types.

    Uses a cheap extension check to skip the expensive per-file detection in
    the common single-type case. Returns None when only one (or zero) types
    are found.
    """
    if not _has_mixed_extensions(dir_path):
        return None

    test_files = _find_test_files(dir_path)
    if not test_files:
        return None

    detected = _detect_all(test_files)
    types = {config.test_type for _, config in detected}
    if len(types) > 1:
        return detected, types
    return None


def _run_grouped(detected: list[tuple[str, TestRunConfig]], extra_args: list[str]) -> None:
    """Group pre-detected test files by type and run each group with its appropriate runner."""
    groups: dict[str, list[tuple[str, TestRunConfig]]] = {}
    for f, config in detected:
        groups.setdefault(config.test_type, []).append((f, config))

    for test_type, entries in groups.items():
        if test_type == "python":
            # pytest can take multiple files at once
            cfg = entries[0][1]
            command = cfg.command[:-1] + [f for f, _ in entries]
            click.secho(f"Running {len(entries)} Python test file(s)...", fg="cyan")
            _warn_if_dev_stack_is_down(command)
            _run(_quiet_pytest_in_cloud_sandbox(command, extra_args) + extra_args, env=cfg.env_or_none, cwd=cfg.cwd)
        elif test_type == "jest":
            # Sub-group by package so each pnpm --filter is correct
            by_package: dict[str, tuple[TestRunConfig, list[str]]] = {}
            for f, cfg in entries:
                pkg = cfg.command[1]  # e.g. "--filter=@posthog/frontend"
                if pkg not in by_package:
                    by_package[pkg] = (cfg, [])
                by_package[pkg][1].append(f)
            for pkg, (cfg, pkg_files) in by_package.items():
                command = cfg.command[:-1] + pkg_files
                click.secho(f"Running {len(pkg_files)} Jest test file(s) ({pkg})...", fg="cyan")
                _run(command + extra_args, env=cfg.env_or_none, cwd=cfg.cwd)
        elif test_type == "uv-project":
            by_project: dict[Path | None, list[TestRunConfig]] = {}
            for _, cfg in entries:
                by_project.setdefault(cfg.cwd, []).append(cfg)
            for configs in by_project.values():
                cfg = configs[0]
                command = cfg.command[:-1] + [c.command[-1] for c in configs]
                click.secho(f"Running {len(configs)} Python test file(s) ({cfg.description})...", fg="cyan")
                _run(command + extra_args, env=cfg.env_or_none, cwd=cfg.cwd)
        elif test_type == "bun":
            targets_by_script: dict[tuple[str, ...], list[str]] = {}
            for _, cfg in entries:
                targets_by_script.setdefault(tuple(cfg.command[:-1]), []).append(cfg.command[-1])
            for script_command, targets in targets_by_script.items():
                click.secho(f"Running {len(targets)} Bun test file(s) ({script_command[1]})...", fg="cyan")
                _run([*script_command, *targets, *extra_args])
        else:
            # Go runs a whole package per file, so every test file of one package detects the same command.
            already_run: set[tuple[tuple[str, ...], Path | None]] = set()
            for f, cfg in entries:
                run_key = (tuple(cfg.command), cfg.cwd)
                if run_key in already_run:
                    continue
                already_run.add(run_key)
                click.secho(f"Running: {f}", fg="cyan")
                _run(cfg.command + extra_args, env=cfg.env_or_none, cwd=cfg.cwd)


@dataclass(frozen=True, kw_only=True, slots=True)
class ChangedTests:
    directly_changed: set[str]
    discovered: set[str]
    skipped_playwright_specs: set[str]

    @property
    def all_files(self) -> list[str]:
        return sorted(self.directly_changed | self.discovered)


def changed_test_files(*, skip_playwright: bool = False) -> ChangedTests:
    """The changed test files, and the test files found for changed source files."""
    changed = _get_changed_files()

    directly_changed = {f for f in changed if _is_test_file(f)}

    discovered: set[str] = set()
    for f in changed:
        if not _is_test_file(f):
            discovered.update(_find_test_files_for_source(f))

    playwright_specs: set[str] = set()
    if skip_playwright:
        playwright_specs = {f for f in directly_changed | discovered if f.startswith("playwright/")}
        directly_changed -= playwright_specs
        discovered -= playwright_specs

    return ChangedTests(
        directly_changed=directly_changed, discovered=discovered, skipped_playwright_specs=playwright_specs
    )


def _run_changed(extra_args: list[str], skip_playwright: bool = False) -> None:
    """Find changed test files and tests for changed source files, then run them."""
    tests = changed_test_files(skip_playwright=skip_playwright)
    if tests.skipped_playwright_specs:
        click.secho(f"Skipping {len(tests.skipped_playwright_specs)} Playwright spec(s).", fg="yellow")
    directly_changed = tests.directly_changed
    discovered = tests.discovered

    all_test_files = tests.all_files

    if not all_test_files:
        click.secho("No test files found for changes on this branch.", fg="yellow")
        raise SystemExit(0)

    if directly_changed:
        click.secho(f"Found {len(directly_changed)} changed test file(s):", fg="cyan")
        for f in sorted(directly_changed):
            click.echo(f"  {f}")

    newly_discovered = discovered - directly_changed
    if newly_discovered:
        click.secho(f"Found {len(newly_discovered)} test file(s) for changed source files:", fg="cyan")
        for f in sorted(newly_discovered):
            click.echo(f"  {f}")

    click.echo()
    _run_grouped(_detect_all(all_test_files), extra_args)


def _run_config(config: TestRunConfig, extra_args: list[str]) -> None:
    click.secho(f"Detected: {config.description}", fg="cyan")
    _warn_if_dev_stack_is_down(config.command)
    _run(
        _quiet_pytest_in_cloud_sandbox(config.command, extra_args) + extra_args, env=config.env_or_none, cwd=config.cwd
    )


def _run_product_setup_script(product_dir: Path) -> None:
    # pytest does not run a product's prebackend:test script, which prepares what its tests need
    # (canvas installs its builder's node_modules there). CI runs the same install in its own step.
    package_json = product_dir / "package.json"
    if not package_json.exists():
        return
    scripts = json.loads(package_json.read_text()).get("scripts", {})
    if "prebackend:test" in scripts:
        _run(["pnpm", "run", "prebackend:test"], cwd=product_dir)


def _run_product(config: TestRunConfig, extra_args: list[str]) -> None:
    """Run a product's Python tests as CI does, then each other test type in the folder (Jest, Go,
    and the rest) through the grouped runner, so the folder stays fully covered.

    Extra arguments go to pytest only, because the other runners reject pytest's flags. Every stage
    runs even when an earlier one fails, and the command then exits with the first failure.
    """
    assert config.cwd is not None
    detected = _detect_all(_find_test_files(config.cwd.relative_to(REPO_ROOT).as_posix()))
    has_python_tests = any(file_config.test_type == "python" for _, file_config in detected)
    other_types: dict[str, list[tuple[str, TestRunConfig]]] = {}
    for test_file, file_config in detected:
        if file_config.test_type != "python":
            other_types.setdefault(file_config.test_type, []).append((test_file, file_config))
    failure: SystemExit | None = None
    # A folder with only other test types skips pytest, which would exit 5 because it collects nothing.
    # A folder with no tests at all still runs pytest, so that the command reports exit 5.
    if has_python_tests or not other_types:
        try:
            _run_product_setup_script(config.cwd)
            _run_config(config, extra_args)
        except SystemExit as error:
            failure = error
    for entries in other_types.values():
        try:
            _run_grouped(entries, [])
        except SystemExit as error:
            failure = failure or error
    if failure is not None:
        raise failure


# ---------------------------------------------------------------------------
# --watch: re-run tests on file changes
# ---------------------------------------------------------------------------


def _run_watch(file_path: str, extra_args: list[str]) -> None:
    """Run tests in watch mode, re-executing on file changes."""
    resolved = _resolve_to_repo_relative(file_path)
    config = detect_test_type(resolved)

    if config.test_type in ("python", "product"):
        # Use nodemon for Python, matching bin/tests behavior. A product run starts in its own
        # folder, so the watch dirs are absolute.
        watch_dirs = [str(REPO_ROOT / d) for d in ("posthog", "common/hogvm/python", "ee", "dags", "products")]

        # Build the inner command as a properly shell-escaped string for nodemon --exec
        inner_parts = list(config.command) + list(extra_args)
        env_prefix_parts = [f"{k}={shlex.quote(v)}" for k, v in config.env.items()] if config.env else []
        inner_cmd = " ".join(env_prefix_parts + [shlex.quote(arg) for arg in inner_parts])

        # Build nodemon as a list to avoid shell=True
        nodemon_cmd: list[str] = ["nodemon"]
        for d in watch_dirs:
            nodemon_cmd.extend(["-w", d])
        nodemon_cmd.extend(["--ext", "py", "--exec", inner_cmd])

        if config.test_type == "product":
            assert config.cwd is not None
            _run_product_setup_script(config.cwd)
        click.secho(f"Watching: {config.description}", fg="cyan")
        _run(nodemon_cmd, cwd=config.cwd)

    elif config.test_type == "jest":
        # Jest has built-in --watch
        click.secho(f"Watching: {config.description}", fg="cyan")
        _run([*config.command, "--watch", *extra_args], env=config.env_or_none, cwd=config.cwd)

    else:
        raise click.UsageError(
            f"Watch mode is not supported for {config.test_type} tests.\n"
            "Supported: Python (nodemon) and Jest (--watch)."
        )


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


@click.command(
    name="test",
    help=(
        "Auto-detect test type and run the correct test runner.\n\n"
        "Accepts files, directories, and pytest node IDs. Detects Python "
        "(pytest), Jest, Bun, Playwright, Rust (cargo test), Go (go test), and "
        "product directories (the pytest command CI runs, then the product's other tests, such as Jest and Go; "
        "extra arguments go to pytest only) "
        "based on file extension or directory context.\n\n"
        "Extra arguments are passed through to the underlying test runner.\n\n"
        "Examples:\n\n"
        "\b\n"
        "  hogli test posthog/api/test/test_user.py                          # single Python file\n"
        "  hogli test posthog/api/test/test_user.py::TestUser::test_create   # single Python test\n"
        "  hogli test posthog/api/test/test_user.py --watch                  # re-run on changes\n"
        "  hogli test frontend/src/lib/utils.test.ts                         # single Jest file\n"
        '  hogli test "frontend/src/lib/utils.test.ts::my test name"         # Jest by name pattern\n'
        "  hogli test hog/src/core/paths.test.ts                             # Bun test in hog\n"
        "  hogli test playwright/e2e/sql-editor.spec.ts                      # Playwright spec\n"
        "  hogli test cli/src/utils/throttler.rs                             # single Rust module\n"
        "  hogli test cli/src/utils/throttler.rs::test_create                # single Rust test\n"
        "  hogli test --changed                                              # tests for branch changes\n"
        "  hogli test products/alerts/                                       # all tests in a product"
    ),
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.argument("file_path", required=False, type=click.Path())
@click.option("--changed", is_flag=True, help="Run tests changed on this branch, plus tests for changed source files")
@click.option(
    "--skip-playwright",
    is_flag=True,
    help="With --changed, leave out Playwright specs, which need a running stack",
)
@click.option("--watch", is_flag=True, help="Re-run tests on file changes (Python and Jest)")
@click.pass_context
def test_command(ctx: click.Context, file_path: str | None, changed: bool, skip_playwright: bool, watch: bool) -> None:
    """Auto-detect test type and run the correct test runner."""
    if changed:
        if file_path:
            raise click.UsageError("Cannot combine --changed with a file path.")
        if watch:
            raise click.UsageError("Cannot combine --changed with --watch.")
        _run_changed(list(ctx.args), skip_playwright=skip_playwright)
        return

    if not file_path:
        raise click.UsageError(
            "Missing argument FILE_PATH.\n\nUsage: hogli test [OPTIONS] FILE_PATH\n       hogli test --changed"
        )

    if watch:
        _run_watch(file_path, list(ctx.args))
        return

    resolved = _resolve_to_repo_relative(file_path)
    abs_path = REPO_ROOT / resolved

    # For directories, check if multiple test types are present and run each group.
    if abs_path.is_dir():
        _hint_scoped_run(resolved)
        product = _detect_product_folder(resolved)
        if product is not None:
            _run_product(product, list(ctx.args))
            return
        multi_type = _check_multi_type(resolved)
        if multi_type is not None:
            detected, types = multi_type
            click.secho(
                f"Found {len(detected)} test file(s) across {len(types)} type(s)",
                fg="cyan",
            )
            _run_grouped(detected, list(ctx.args))
            return

    _run_config(detect_test_type(resolved), list(ctx.args))
