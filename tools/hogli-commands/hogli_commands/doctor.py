from __future__ import annotations

import os
import re
import sys
import enum
import json
import time
import fcntl
import select
import shutil
import signal
import hashlib
import platform
import tempfile
import importlib
import subprocess
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Protocol

import yaml
import click
from hogli import telemetry
from hogli.manifest import REPO_ROOT, get_manifest

from . import hints
from .cargo_targets import (
    cargo_target_locked,
    configured_cargo_targets,
    idle_cargo_target,
    looks_like_cargo_target,
    shared_cargo_targets,
    unused_cargo_units,
    unused_legacy_cargo_target,
)
from .disk_usage import measure_disk_usage
from .git_dirs import git_common_dir
from .processes import process_cwds

MAX_SAMPLE_PATHS = 8

# Flox writes a fresh log per shell activation, and direnv re-activates on every
# `cd` into the tree (plus every agent/non-interactive shell), so the log dir can
# reach tens of GB well inside any age window. We bound it two ways: drop anything
# older than the age cutoff, then trim the oldest survivors past a total-size
# budget so churn alone can't balloon the directory.
FLOX_LOG_MAX_AGE_DAYS = 7
FLOX_LOG_MAX_TOTAL_BYTES = 512 * 1024 * 1024  # 512 MiB of recent logs is plenty for debugging

STALE_RUST_TARGET_DAYS = 7

PYTHON_CACHE_PATTERNS = ("__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache")
NODE_ARTIFACT_PATTERNS = (
    ".parcel-cache",
    ".eslintcache",
    ".turbo",
    ".yalc",
    ".typegen",
    "pnpm-error.log",
    "pnpm-debug.log",
    "frontend/.cache",
    "frontend/tmp",
    "frontend/dist",
    "frontend/storybook-static",
    "frontend/@posthog/apps-common/dist",
    "common/storybook/dist",
    "common/tailwind/dist",
    "common/plugin_transpiler/dist",
    "common/hogvm/typescript/.parcel-cache",
    "common/hogvm/typescript/dist",
    "nodejs/dist",
    "storybook-static",
    "playwright-report",
    "playwright/playwright-report",
    "playwright/test-results",
    "test-results",
    "frontend/__snapshots__/__diff_output__",
    "frontend/__snapshots__/__failures__",
    "products/*/dist",
    "products/*/storybook-static",
)


@dataclass
class CleanupItem:
    """Single file or directory slated for cleanup."""

    path: Path
    size: float
    is_dir: bool


@dataclass
class CleanupEstimate:
    """Data describing what a cleanup category would remove."""

    total_size: float
    items: list[CleanupItem] = field(default_factory=list)
    details: list[str] = field(default_factory=list)
    available: bool = True


@dataclass
class CleanupStats:
    """Result of executing a cleanup action."""

    freed: float = 0.0
    deleted_anything: bool = False


@dataclass
class CleanupCategory:
    """Metadata and handlers for a disk cleanup category."""

    id: str
    title: str
    description: Sequence[str]
    estimate: Callable[[Path], CleanupEstimate]
    cleanup: Callable[[CleanupEstimate, Path], CleanupStats]
    confirmation_prompt: str
    default_confirm: bool = True
    include_in_total: bool = True
    skip_if_empty: bool = True
    opt_in: bool = False
    dry_run_message: str | None = None
    post_cleanup_message: str | None = None


@dataclass
class CleanupResult:
    """Outcome of running a cleanup category (used for the summary)."""

    freed: float = 0.0
    ran_cleanup: bool = False
    deleted_anything: bool = False


@click.command(
    name="doctor:disk",
    help="Interactive disk space cleanup for common PostHog dev bloat",
)
@click.option("--dry-run", is_flag=True, help="Show what would be cleaned without deleting")
@click.option("--yes", "-y", is_flag=True, help="Auto-confirm all cleanup operations")
@click.option(
    "--area",
    multiple=True,
    type=click.Choice(
        [
            "flox-logs",
            "docker",
            "docker-volumes",
            "python",
            "staticfiles",
            "dagster",
            "node-artifacts",
            "cargo-units",
            "rust",
            "legacy-cargo-target",
            "sccache",
            "uv-cache",
            "pnpm-store",
            "nix-store",
            "git",
        ],
        case_sensitive=False,
    ),
    help=(
        "Specific cleanup area(s) to run. Can be specified multiple times. "
        "Without this, every area except docker-volumes runs."
    ),
)
def doctor_disk(
    dry_run: bool,
    yes: bool,
    area: tuple[str, ...],
) -> None:
    """Clean up disk space by pruning caches, build outputs, and containers.

    This command is tailored to the technologies used in the repository:
    - Flox environments (Python dependencies) and the Nix store behind them
    - Docker Compose services
    - Django + pytest + mypy/ruff caches, and collectstatic output
    - Dagster background job storage
    - pnpm/Vite/Tailwind/Storybook/Playwright build artifacts
    - Rust workspaces built with Cargo, plus the sccache compilation cache
    - Cargo build units in shared and local target dirs that no recent build needs
    - The old shared Cargo target at ~/.cargo/target
    - The uv and pnpm package caches shared across every worktree

    Several of these caches live outside the repository because the Flox env
    points the tools at them, so the biggest wins are not under the repo root.

    By default, runs every cleanup category except docker-volumes, which only
    runs when named with --area because pruning volumes drops local database
    data. Use --dry-run to preview what would be removed and --yes to skip
    prompts.
    """

    # Without a terminal, the first prompt would abort with a bare "Aborted!" that names no flag.
    if not dry_run and not yes and not sys.stdin.isatty():
        raise click.UsageError(
            "No terminal to answer the prompts. Pass --dry-run to preview, or --yes to clean every selected area."
        )

    click.echo("🔍 PostHog Disk Space Cleanup\n")

    if dry_run:
        click.echo("🚀 Running in DRY-RUN mode - no files will be deleted\n")

    all_categories: list[CleanupCategory] = [
        CleanupCategory(
            id="flox_logs",
            title="📁 Flox logs (.flox/log)",
            description=[
                f"Remove Flox CLI logs older than {FLOX_LOG_MAX_AGE_DAYS} days, then trim the",
                f"remainder past {_format_size(FLOX_LOG_MAX_TOTAL_BYTES)} (oldest first).",
                "Every shell activation writes a log, so these grow to tens of GB otherwise.",
            ],
            estimate=_estimate_flox_logs,
            cleanup=_cleanup_items,
            confirmation_prompt="Clean up old and oversized Flox logs?",
            dry_run_message=(
                f"Would remove Flox logs older than {FLOX_LOG_MAX_AGE_DAYS} days "
                f"and trim the rest past {_format_size(FLOX_LOG_MAX_TOTAL_BYTES)}"
            ),
        ),
        CleanupCategory(
            id="docker",
            title="🐳 Docker images, containers and build cache",
            description=[
                "Runs 'docker system prune -a' to drop every image no container uses.",
                "Stale images from old branches are usually the largest reclaim on the machine.",
                "Volumes are left alone here, so local database data survives.",
            ],
            estimate=_estimate_docker_usage,
            cleanup=_cleanup_docker,
            confirmation_prompt="Prune unused Docker images, containers and build cache?",
            skip_if_empty=False,
            dry_run_message="Would run: docker system prune -a -f",
        ),
        CleanupCategory(
            id="docker_volumes",
            title="🐳 Docker volumes (destructive)",
            description=[
                "Runs 'docker volume prune -a' to remove volumes no container uses.",
                "This drops your local ClickHouse, Postgres and Kafka data once the",
                "stack's containers are gone. You re-run migrations and reseed afterwards.",
            ],
            estimate=_estimate_docker_volumes,
            cleanup=_cleanup_docker_volumes,
            confirmation_prompt="Delete unused Docker volumes (local database data is lost)?",
            default_confirm=False,
            skip_if_empty=False,
            opt_in=True,
            dry_run_message="Would run: docker volume prune -a -f",
        ),
        CleanupCategory(
            id="python",
            title="🐍 Python caches (__pycache__, .mypy_cache, .pytest_cache, .ruff_cache)",
            description=[
                "Removes bytecode and analysis caches created by Django, pytest, mypy, and ruff.",
            ],
            estimate=_estimate_python_caches,
            cleanup=_cleanup_items,
            confirmation_prompt="Clean up Python caches?",
        ),
        CleanupCategory(
            id="staticfiles",
            title="🗂️  Django collectstatic output (staticfiles/)",
            description=[
                "Removes the STATIC_ROOT tree that 'manage.py collectstatic' writes.",
                "Each collect adds hashed copies of every asset, so it only grows.",
                "Regenerate with: python manage.py collectstatic",
            ],
            estimate=_estimate_staticfiles,
            cleanup=_cleanup_items,
            confirmation_prompt="Remove collectstatic output?",
        ),
        CleanupCategory(
            id="dagster",
            title="🔧 Dagster storage (runs older than 7 days)",
            description=[
                "Dagster jobs store logs in .dagster_home; old run data can accumulate quickly.",
            ],
            estimate=_estimate_dagster_storage,
            cleanup=_cleanup_items,
            confirmation_prompt="Clean up old Dagster run storage?",
        ),
        CleanupCategory(
            id="node_artifacts",
            title="📦 JS/TS build caches (pnpm, Vite, Tailwind, Storybook, Playwright)",
            description=[
                "Cleans build outputs and caches listed in .gitignore for the pnpm workspace.",
            ],
            estimate=_estimate_node_artifacts,
            cleanup=_cleanup_items,
            confirmation_prompt="Clean up JavaScript build caches and artifacts?",
        ),
        CleanupCategory(
            id="cargo_units",
            title="🦀 Cargo build units that no recent build needs",
            description=[
                f"Removes the units of a Cargo target dir that no unit compiled in the last {STALE_RUST_TARGET_DAYS} days needs,",
                "directly or through other units, and incremental caches not written since then.",
                "Covers CARGO_TARGET_DIR, build.target-dir in ~/.cargo/config.toml, ~/.cargo/target and this checkout.",
                "Cargo writes nothing when a build finds every unit fresh, so a project that only ran such",
                "builds in that time looks unused, and its next build recompiles what was removed.",
            ],
            estimate=_estimate_unused_cargo_units,
            cleanup=_cleanup_unused_cargo_units,
            confirmation_prompt="Remove the Cargo build units that no recent build needs?",
        ),
        CleanupCategory(
            id="rust",
            title="🦀 Rust Cargo targets",
            description=[
                "Runs 'cargo clean' in all Rust workspaces to remove build artifacts.",
                "Each worktree builds into its own rust/target, so this cleans only the current worktree.",
                "A CARGO_TARGET_DIR set in your shell is cleaned too.",
            ],
            estimate=_estimate_rust_targets,
            cleanup=_cleanup_rust,
            confirmation_prompt="Clean up Rust target directories?",
            include_in_total=False,
            skip_if_empty=False,
            dry_run_message="Would run: cargo clean in all Rust workspaces",
        ),
        CleanupCategory(
            id="legacy_cargo_target",
            title="🦀 Old shared Cargo target (~/.cargo/target)",
            description=[
                "Cargo built here while the Flox env set CARGO_TARGET_DIR to this directory.",
                f"Deleted only when CARGO_TARGET_DIR is not set and no build used it in {STALE_RUST_TARGET_DAYS} days.",
            ],
            estimate=_estimate_legacy_cargo_target,
            cleanup=_cleanup_legacy_cargo_target,
            confirmation_prompt="Delete the old shared Cargo target?",
            default_confirm=False,
        ),
        CleanupCategory(
            id="sccache",
            title="⚡ sccache compilation cache",
            description=[
                "The Flox env sets RUSTC_WRAPPER=sccache, so every Rust build fills this cache.",
                "It is bounded by its own max size, so clear it only when you need the space back.",
                "The next Rust build is a cold one after this.",
            ],
            estimate=_estimate_sccache,
            cleanup=_cleanup_sccache,
            confirmation_prompt="Clear the sccache compilation cache?",
            default_confirm=False,
        ),
        CleanupCategory(
            id="uv_cache",
            title="🐍 uv package cache",
            description=[
                "Runs 'uv cache prune' to drop cache entries no environment links to.",
                "Wheels your venvs still use are kept, so no reinstall follows.",
            ],
            estimate=_estimate_uv_cache,
            cleanup=_cleanup_uv_cache,
            confirmation_prompt="Prune unused entries from the uv cache?",
            skip_if_empty=False,
            dry_run_message="Would run: uv cache prune",
        ),
        CleanupCategory(
            id="pnpm_store",
            title="📦 pnpm store prune",
            description=[
                "Removes unreferenced packages from the global pnpm store.",
                "Safe alternative to deleting node_modules - no reinstall needed.",
            ],
            estimate=_estimate_pnpm_store,
            cleanup=_cleanup_pnpm_store,
            confirmation_prompt="Prune unused packages from pnpm store?",
            include_in_total=False,
            skip_if_empty=False,
            dry_run_message="Would run: pnpm store prune",
        ),
        CleanupCategory(
            id="nix_store",
            title="❄️  Nix store (Flox dependencies)",
            description=[
                "Runs 'nix-store --gc' to delete store paths no live Flox generation references.",
                "Every env rebuild leaves the old generation behind, so most of /nix goes stale.",
                "Rolling back to an older generation re-downloads it afterwards.",
            ],
            estimate=_estimate_nix_store,
            cleanup=_cleanup_nix_store,
            confirmation_prompt="Collect garbage in the Nix store?",
            default_confirm=False,
            dry_run_message="Would run: nix-store --gc",
        ),
        CleanupCategory(
            id="git",
            title="🧹 Git repository (.git)",
            description=[
                "Prunes stale remote branches, expires reflogs, and repacks objects.",
                "Combines: git remote prune + reflog expire + repack (gc --aggressive on a full clone).",
                "Can reclaim 25-40% of .git size (1-1.5GB in large repos).",
            ],
            estimate=_estimate_git,
            cleanup=_cleanup_git,
            confirmation_prompt="Run Git cleanup (prune + repack)?",
            include_in_total=False,
            skip_if_empty=False,
            dry_run_message="Would run: git remote prune + reflog expire (30 days) + repack (gc --aggressive on a full clone)",
        ),
    ]

    # Filter categories based on --area flag
    if area:
        # Convert area names (with hyphens) to category IDs (with underscores)
        enabled_ids = {area_name.replace("-", "_") for area_name in area}
        categories = [cat for cat in all_categories if cat.id in enabled_ids]
    else:
        categories = [cat for cat in all_categories if not cat.opt_in]

    results: list[CleanupResult] = []
    for category in categories:
        results.append(_run_category(category, REPO_ROOT, dry_run, yes, silent=False))

    total_freed = sum(result.freed for result in results)
    non_counted = [
        category.title
        for category, result in zip(categories, results)
        if not category.include_in_total and result.ran_cleanup
    ]

    click.echo("\n" + "━" * 60)
    click.echo("\n✨ Summary")
    if dry_run:
        click.echo("   [DRY-RUN] No files were actually deleted.")
    else:
        if total_freed > 0:
            click.echo(f"   Total space freed: {_format_size(total_freed)}")
        elif any(result.ran_cleanup for result in results):
            click.echo("   Cleanup completed but no measurable files were removed.")
        else:
            click.echo("   No cleanup actions were run.")

        if non_counted:
            titles = ", ".join(non_counted)
            click.echo(f"   Note: {titles} cleanup is not included in the total freed space.")

    if not dry_run:
        hints.record_check_run("doctor:disk")


def _run_category(
    category: CleanupCategory,
    repo_root: Path,
    dry_run: bool,
    auto_confirm: bool,
    silent: bool = False,
) -> CleanupResult:
    """Execute a cleanup category interactively and return the outcome."""

    if not silent:
        click.echo("\n" + "━" * 60)
        click.echo(f"\n{category.title}")

        for line in category.description:
            click.echo(f"   {line}")

    estimate = category.estimate(repo_root)

    if not silent:
        for detail in estimate.details:
            click.echo(detail)

    if not estimate.available:
        return CleanupResult()

    if estimate.total_size <= 0 and category.skip_if_empty and not estimate.items:
        if not silent and not estimate.details:
            click.echo("   ✓ Already clean (0 bytes)")
        return CleanupResult()

    if not silent and estimate.total_size > 0:
        click.echo(f"   Estimated size: {_format_size(estimate.total_size)}")

    prompt = (
        category.confirmation_prompt
        if category.confirmation_prompt.endswith("?")
        else f"{category.confirmation_prompt}?"
    )

    # In dry-run mode, always proceed without prompting
    if dry_run or auto_confirm or (not silent and click.confirm(f"\n   {prompt}", default=category.default_confirm)):
        if dry_run:
            if not silent:
                if category.dry_run_message:
                    click.echo(f"   [DRY-RUN] {category.dry_run_message}")
                if category.include_in_total and estimate.total_size > 0:
                    click.echo(f"   [DRY-RUN] Would clean {_format_size(estimate.total_size)}")
                elif not category.include_in_total:
                    click.echo("   [DRY-RUN] Would execute cleanup command.")
            return CleanupResult()

        stats = category.cleanup(estimate, repo_root)

        if not silent:
            if category.include_in_total:
                if stats.freed > 0:
                    click.echo(f"   ✓ Cleaned {_format_size(stats.freed)}")
                else:
                    click.echo("   ✓ Cleanup completed (no files removed)")

            if category.post_cleanup_message:
                click.echo(category.post_cleanup_message)

        return CleanupResult(
            freed=stats.freed if category.include_in_total else 0.0,
            ran_cleanup=True,
            deleted_anything=stats.deleted_anything,
        )

    if not silent:
        click.echo("   ⏭️  Skipped")
    return CleanupResult()


def _estimate_flox_logs(repo_root: Path) -> CleanupEstimate:
    """Select Flox logs to remove: everything past the age cutoff, plus the
    oldest survivors past the total-size budget.

    The returned items are deleted by the generic ``_cleanup_items`` handler.
    """

    flox_log_dir = repo_root / ".flox" / "log"
    if not flox_log_dir.exists():
        return CleanupEstimate(
            total_size=0.0,
            details=["   Flox log directory not found."],
            items=[],
        )

    logs: list[tuple[Path, int, float]] = []  # (path, size, mtime)
    for log in flox_log_dir.rglob("*.log"):
        try:
            stat = log.stat()
        except (FileNotFoundError, PermissionError, OSError):
            continue
        if not log.is_file():
            continue
        logs.append((log, stat.st_size, stat.st_mtime))

    if not logs:
        return CleanupEstimate(total_size=0.0, items=[], details=["   No Flox log files found."])

    doomed, retained_size = _select_flox_logs_to_remove(logs)

    details = [
        f"   Removes logs older than {FLOX_LOG_MAX_AGE_DAYS} days, then trims the rest "
        f"past {_format_size(FLOX_LOG_MAX_TOTAL_BYTES)}.",
        f"   Found {len(logs)} log file(s); {len(doomed)} to remove, keeping {_format_size(retained_size)}.",
    ]
    if doomed:
        details.extend(_describe_items(doomed, repo_root, "   Sample files:"))

    total = sum(item.size for item in doomed)
    return CleanupEstimate(total_size=total, items=doomed, details=details)


def _select_flox_logs_to_remove(logs: Sequence[tuple[Path, int, float]]) -> tuple[list[CleanupItem], float]:
    """Return the logs to delete and the retained size, applying age then budget.

    Deletes anything older than the age cutoff, then — oldest first — trims the
    survivors until the retained set fits within the size budget.
    """

    cutoff = time.time() - (FLOX_LOG_MAX_AGE_DAYS * 24 * 60 * 60)
    doomed: list[CleanupItem] = []
    survivors: list[tuple[Path, int, float]] = []
    for path, size, mtime in logs:
        if mtime < cutoff:
            doomed.append(CleanupItem(path, size, is_dir=False))
        else:
            survivors.append((path, size, mtime))

    survivors.sort(key=lambda entry: entry[2])  # oldest first
    retained_size = float(sum(size for _, size, _ in survivors))
    for path, size, _ in survivors:
        if retained_size <= FLOX_LOG_MAX_TOTAL_BYTES:
            break
        doomed.append(CleanupItem(path, size, is_dir=False))
        retained_size -= size

    return doomed, retained_size


def _estimate_python_caches(repo_root: Path) -> CleanupEstimate:
    """Identify Python cache directories such as __pycache__ and mypy caches."""

    items = list(_collect_python_cache_dirs(repo_root))
    total = sum(item.size for item in items)

    if items:
        details = [f"   Found {len(items)} Python cache director{'ies' if len(items) != 1 else 'y'}."]
        details.extend(_describe_items(items, repo_root, "   Sample cache locations:"))
    else:
        details = ["   No Python cache directories detected."]

    return CleanupEstimate(total_size=total, items=items, details=details)


def _estimate_dagster_storage(repo_root: Path) -> CleanupEstimate:
    """Collect Dagster storage files older than seven days."""

    storage_dir = repo_root / ".dagster_home" / "storage"
    if not storage_dir.exists():
        return CleanupEstimate(
            total_size=0.0,
            details=["   Dagster storage directory not found."],
            items=[],
        )

    items = list(_collect_old_dagster_files(storage_dir))
    total = sum(item.size for item in items)

    details = [
        "   Removes execution logs older than 7 days to keep Dagster lean.",
    ]
    if items:
        details.append(f"   Found {len(items)} file(s) older than 7 days in {storage_dir.relative_to(repo_root)}.")
        details.extend(_describe_items(items, repo_root, "   Sample files:"))
    else:
        details.append("   No Dagster files older than 7 days detected.")

    return CleanupEstimate(total_size=total, items=items, details=details)


def _estimate_node_artifacts(repo_root: Path) -> CleanupEstimate:
    """Collect Node.js/TypeScript build caches and artifacts listed in .gitignore."""

    items = _collect_paths_from_patterns(repo_root, NODE_ARTIFACT_PATTERNS)
    total = sum(item.size for item in items)

    if items:
        details = [
            "   Cleans pnpm/Vite/Tailwind/Storybook/Playwright caches and build outputs.",
            f"   Found {len(items)} path(s) matching known artifact locations.",
        ]
        details.extend(_describe_items(items, repo_root, "   Sample paths:"))
    else:
        details = ["   No JavaScript build caches detected."]

    return CleanupEstimate(total_size=total, items=items, details=details)


def _estimate_rust_targets(repo_root: Path) -> CleanupEstimate:
    """Identify Cargo workspaces and their target directories."""

    # Check if cargo is available
    try:
        subprocess.run(["cargo", "--version"], capture_output=True, check=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        return CleanupEstimate(
            total_size=0.0,
            items=[],
            details=["   Cargo not available; skipping."],
            available=False,
        )

    # Find all Cargo workspace roots (directories with Cargo.toml that have workspaces or are standalone)
    workspace_roots = _find_cargo_workspaces(repo_root)

    if not workspace_roots:
        return CleanupEstimate(
            total_size=0.0,
            items=[],
            details=["   No Cargo workspaces detected."],
        )

    # Collect target directories to estimate size
    items = _collect_rust_target_dirs(repo_root)
    total = sum(item.size for item in items)

    details = [
        f"   Found {len(workspace_roots)} Cargo workspace(s) to clean.",
    ]

    external = _cargo_target_dir()
    if external is not None:
        details.append(f"   CARGO_TARGET_DIR is {external}, shared by every checkout that builds with it set.")

    if items:
        details.append(f"   Total target directory size: {_format_size(total)}")
        details.extend(_describe_items(items, repo_root, "   Target directories:"))

    # Store workspace roots in items for cleanup function
    return CleanupEstimate(total_size=total, items=items, details=details)


def _estimate_pnpm_store(repo_root: Path) -> CleanupEstimate:
    """Check pnpm store - cleanup happens via pnpm store prune."""

    try:
        subprocess.run(["pnpm", "--version"], capture_output=True, check=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        return CleanupEstimate(
            total_size=0.0,
            items=[],
            details=["   pnpm not available; skipping."],
            available=False,
        )

    details = [
        "   Runs: pnpm store prune",
        "   Removes unreferenced packages from global store.",
        "   Safe operation - no reinstall needed.",
    ]

    return CleanupEstimate(total_size=0.0, items=[], details=details)


# `git repack -a -d` can delete commits in a partial clone. It walks refs with
# --exclude-promisor-objects, and that walk stops at each commit in a promisor pack.
# The repack then deletes the commits behind that point that are in an ordinary pack.
# Git expects to fetch them again, but `git fetch` does not, so it fails with
# "Could not read <sha>". Git's incremental-repack maintenance task moves fetched
# commits into ordinary packs. --keep-unreachable writes those commits into the new
# pack instead of deleting them.
_GIT_REPACK_ARGS = ["repack", "-a", "-d", "-l", "--keep-unreachable", "--threads=0"]


def _promisor_remote(repo_root: Path) -> str | None:
    """The remote a partial clone fetches missing objects from, or None for a full clone.

    Git defines a partial clone by this remote. The `.promisor` scan in `_git_health`
    stops at its pack cap, so it can miss the marker.
    """
    config = _run_output(
        ["git", "-C", str(repo_root), "config", "--get-regexp", r"^remote\..*\.promisor$|^extensions\.partialclone$"]
    )
    for line in (config or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "extensions.partialclone":
            return value
        if value != "false":
            return key.removeprefix("remote.").removesuffix(".promisor")
    return None


def _is_partial_clone(repo_root: Path) -> bool:
    return _promisor_remote(repo_root) is not None


def _estimate_git(repo_root: Path) -> CleanupEstimate:
    """Check .git directory size and estimate reclaimable space."""

    # Handle git worktrees by finding the main .git directory
    git_dir = repo_root / ".git"
    if git_dir.is_file():
        # It's a worktree, read the actual git dir path
        try:
            gitdir_content = git_dir.read_text().strip()
            if gitdir_content.startswith("gitdir: "):
                actual_git_path = Path(gitdir_content[8:])
                # Go up to the main .git directory (worktrees/xxx -> .git)
                git_dir = actual_git_path.parent.parent
        except (OSError, ValueError):
            # If reading or parsing .git file fails, fallback to default .git directory
            pass

    if not git_dir.exists() or not git_dir.is_dir():
        return CleanupEstimate(
            total_size=0.0,
            details=["   No .git directory found."],
            items=[],
            available=False,
        )

    # Get current size
    git_size, _ = _get_dir_size(git_dir)

    # Count packs and get object stats
    pack_count = (
        len(list((git_dir / "objects" / "pack").glob("*.pack"))) if (git_dir / "objects" / "pack").exists() else 0
    )

    repack = "repack" if _is_partial_clone(repo_root) else "gc --aggressive"
    details = [
        f"   Current .git size: {_format_size(git_size)}",
        f"   Pack files: {pack_count}",
        "   Estimated reclaimable: ~30% (25-40% typical)",
        f"   Operations: remote prune + reflog expire + {repack}",
    ]

    return CleanupEstimate(total_size=0.0, items=[], details=details)


_DOCKER_SIZE_UNITS = {"b": 1, "kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12, "pb": 10**15}
_DOCKER_SIZE_PATTERN = re.compile(r"([0-9]*\.?[0-9]+)\s*([kmgtp]?b)", re.IGNORECASE)

# `docker system prune -a --volumes` deletes the stopped stack containers first, which
# leaves the ClickHouse and Postgres volumes unreferenced, and then deletes those too.
# Images and build cache are the bulk of the reclaim anyway, so volumes get their own
# opt-in category rather than riding along with the routine cleanup.
_DOCKER_PRUNABLE_TYPES = ("Images", "Containers", "Build Cache")
_DOCKER_VOLUME_TYPE = "Local Volumes"

# A wedged daemon answers neither `info` nor `df`, and both run before we print anything,
# so without a bound the whole command looks hung. The prunes themselves stay unbounded.
_DOCKER_PROBE_TIMEOUT = 10


def _parse_docker_size(value: str) -> float:
    """Convert a `docker system df` size such as `26.5GB` to bytes (decimal units)."""

    match = _DOCKER_SIZE_PATTERN.search(value or "")
    if not match:
        return 0.0
    amount, unit = match.groups()
    try:
        return float(amount) * _DOCKER_SIZE_UNITS.get(unit.lower(), 1)
    except ValueError:
        return 0.0


def _docker_df_rows() -> list[dict[str, str]]:
    """Return one dict per `docker system df` row, or an empty list when unavailable."""

    try:
        result = subprocess.run(
            ["docker", "system", "df", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=_DOCKER_PROBE_TIMEOUT,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []

    rows: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            rows.append({str(key): str(value) for key, value in parsed.items()})
    return rows


def _docker_reclaimable(rows: Sequence[dict[str, str]], types: Sequence[str]) -> float:
    return sum(_parse_docker_size(row.get("Reclaimable", "")) for row in rows if row.get("Type") in types)


def _docker_total_size(rows: Sequence[dict[str, str]]) -> float:
    return sum(_parse_docker_size(row.get("Size", "")) for row in rows)


def _docker_running() -> bool:
    try:
        subprocess.run(["docker", "info"], capture_output=True, check=True, timeout=_DOCKER_PROBE_TIMEOUT)
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return True


def _docker_unavailable() -> CleanupEstimate:
    return CleanupEstimate(
        total_size=0.0,
        items=[],
        details=["   Docker not available or not running; skipping."],
        available=False,
    )


def _estimate_docker_usage(repo_root: Path) -> CleanupEstimate:
    """Summarise Docker disk usage via `docker system df`. Repo root unused (compat)."""

    if not _docker_running():
        return _docker_unavailable()

    rows = _docker_df_rows()

    details = ["   Current Docker disk usage:"]
    if rows:
        for row in rows:
            details.append(
                f"     {row.get('Type', '?'):<14} {row.get('Size', '?'):>10} total, "
                f"{row.get('Reclaimable', '0B')} reclaimable"
            )
    else:
        details.append("     (Unable to retrieve docker system df output)")

    details.append("   Command to run: docker system prune -a -f")
    details.append("   Volumes are left alone; add --area docker-volumes to prune those as well.")

    return CleanupEstimate(
        total_size=_docker_reclaimable(rows, _DOCKER_PRUNABLE_TYPES),
        items=[],
        details=details,
    )


def _estimate_docker_volumes(repo_root: Path) -> CleanupEstimate:
    """Report how much unreferenced Docker volume data exists. Repo root unused (compat)."""

    if not _docker_running():
        return _docker_unavailable()

    reclaimable = _docker_reclaimable(_docker_df_rows(), (_DOCKER_VOLUME_TYPE,))

    details = [
        f"   Unreferenced volume data: {_format_size(reclaimable)}",
        "   Command to run: docker volume prune -a -f",
        "   Afterwards: 'hogli up' recreates the volumes, then re-run migrations and reseed.",
    ]

    return CleanupEstimate(total_size=reclaimable, items=[], details=details)


def _estimate_staticfiles(repo_root: Path) -> CleanupEstimate:
    """Measure the Django STATIC_ROOT tree that collectstatic writes."""

    static_root = repo_root / "staticfiles"
    if not static_root.is_dir():
        return CleanupEstimate(total_size=0.0, items=[], details=["   No staticfiles directory found."])

    size, _ = _get_dir_size(static_root)
    if size <= 0:
        return CleanupEstimate(total_size=0.0, items=[], details=["   staticfiles directory is empty."])

    details = [
        f"   staticfiles/ holds {_format_size(size)} of collected assets.",
        "   Regenerate with: python manage.py collectstatic",
    ]
    return CleanupEstimate(
        total_size=size,
        items=[CleanupItem(static_root, size, is_dir=True)],
        details=details,
    )


def _sccache_cache_dir() -> Path | None:
    """Locate the sccache cache directory without starting the sccache server."""

    configured = os.environ.get("SCCACHE_DIR")
    if configured:
        return Path(configured).expanduser()

    for candidate in (
        Path.home() / "Library" / "Caches" / "Mozilla.sccache",
        Path.home() / ".cache" / "sccache",
    ):
        if candidate.is_dir():
            return candidate

    return None


def _holds_more_than_a_cache(path: Path) -> bool:
    """True when deleting *path* would take the home directory or the checkout with it.

    `SCCACHE_DIR` is the one directory this command deletes that an environment variable
    names outright, so a value one level too high turns a cache clear into `rm -rf` over
    unrelated work.
    """

    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return True

    if resolved == Path(resolved.anchor):
        return True

    for protected in (Path.home().resolve(), REPO_ROOT.resolve()):
        if resolved == protected or resolved in protected.parents:
            return True

    return False


def _estimate_sccache(repo_root: Path) -> CleanupEstimate:
    """Measure the sccache cache that the Flox env wires into every Rust build."""

    cache_dir = _sccache_cache_dir()
    if cache_dir is None or not cache_dir.is_dir():
        return CleanupEstimate(total_size=0.0, items=[], details=["   No sccache cache directory found."])

    if _holds_more_than_a_cache(cache_dir):
        return CleanupEstimate(
            total_size=0.0,
            items=[],
            details=[
                f"   SCCACHE_DIR points at {cache_dir}, which holds more than a cache.",
                "   Refusing to delete it. Point SCCACHE_DIR at a directory of its own.",
            ],
            available=False,
        )

    size, _ = _get_dir_size(cache_dir)
    if size <= 0:
        return CleanupEstimate(total_size=0.0, items=[], details=[f"   {cache_dir} is empty."])

    details = [
        f"   Cache location: {cache_dir}",
        f"   Current size: {_format_size(size)}",
        "   Lower SCCACHE_CACHE_SIZE instead if you want it to stay smaller by itself.",
    ]
    return CleanupEstimate(
        total_size=size,
        items=[CleanupItem(cache_dir, size, is_dir=True)],
        details=details,
    )


def _cleanup_sccache(estimate: CleanupEstimate, _: Path) -> CleanupStats:
    """Stop the sccache server, then delete its cache directory."""

    # The cache directory outlives the binary, so the estimate can find one to delete on a
    # machine where sccache is no longer installed.
    if shutil.which("sccache") is not None:
        subprocess.run(["sccache", "--stop-server"], capture_output=True, check=False)

    freed = _delete_items(estimate.items)
    return CleanupStats(freed=freed, deleted_anything=freed > 0)


def _uv_cache_dir() -> Path | None:
    result = subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return None
    location = result.stdout.strip()
    return Path(location) if location else None


def _estimate_uv_cache(repo_root: Path) -> CleanupEstimate:
    """Report the uv cache size. The prune itself decides what is removable."""

    try:
        subprocess.run(["uv", "--version"], capture_output=True, check=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        return CleanupEstimate(total_size=0.0, items=[], details=["   uv not available; skipping."], available=False)

    details: list[str] = []
    cache_dir = _uv_cache_dir()
    if cache_dir is not None and cache_dir.is_dir():
        size, _ = _get_dir_size(cache_dir)
        details.append(f"   Cache location: {cache_dir} ({_format_size(size)})")

    details.append("   Runs: uv cache prune")
    details.append("   Every worktree shares this cache, so each lockfile change adds to it.")

    return CleanupEstimate(total_size=0.0, items=[], details=details)


def _cleanup_uv_cache(_: CleanupEstimate, __: Path) -> CleanupStats:
    """Run `uv cache prune` and report the measured difference in cache size."""

    click.echo()
    cache_dir = _uv_cache_dir()
    before = _get_dir_size(cache_dir)[0] if cache_dir is not None else 0.0

    result = subprocess.run(["uv", "cache", "prune"], check=False)
    if result.returncode != 0:
        click.echo("   ⚠️  uv cache prune failed")
        return CleanupStats(deleted_anything=False)

    after = _get_dir_size(cache_dir)[0] if cache_dir is not None else 0.0
    click.echo("   ✓ uv cache pruned")
    return CleanupStats(freed=max(before - after, 0.0), deleted_anything=True)


# Flox writes a new environment generation on every rebuild and leaves the previous one in
# the store, held by a gcroot under the per-process cache directory. Those roots dangle
# once the process directory is gone, so most of the store sits unreachable but on disk.
_NIX_QUERY_CHUNK = 500
_NIX_INVALID_PATH_ERROR = "is not valid"

# Both probes run before the command prints anything, and either waits behind another
# process holding the store lock. The collection itself stays unbounded; it earns its time.
_NIX_PROBE_TIMEOUT = 120
_NIX_FREED_PATTERN = re.compile(r"([0-9]*\.?[0-9]+)\s*(B|KiB|MiB|GiB|TiB)\s+freed", re.IGNORECASE)
_NIX_FREED_UNITS = {"b": 1, "kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4}


@dataclass(frozen=True)
class NixStoreSize:
    """Bytes held by a set of store paths, and whether nix sized all of them."""

    total: float
    complete: bool


def _nix_dead_paths() -> list[str] | None:
    """List the store paths no live generation references, or None when nix could not answer."""

    try:
        result = subprocess.run(
            ["nix-store", "--gc", "--print-dead"],
            capture_output=True,
            text=True,
            check=False,
            timeout=_NIX_PROBE_TIMEOUT,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.startswith("/nix/store/")]


def _nix_paths_size(paths: Sequence[str]) -> NixStoreSize:
    total = 0.0
    complete = True
    for start in range(0, len(paths), _NIX_QUERY_CHUNK):
        chunk = _nix_chunk_size(paths[start : start + _NIX_QUERY_CHUNK])
        total += chunk.total
        complete = complete and chunk.complete
    return NixStoreSize(total=total, complete=complete)


def _nix_chunk_size(chunk: Sequence[str]) -> NixStoreSize:
    """Sum the store sizes of one batch, stepping over paths nix no longer considers valid.

    `nix-store -q --size` answers in argument order and then aborts on the first invalid
    path, so a single stale entry would otherwise cost us the whole batch. The sizes it
    already printed stay good, and the path after them is the one to skip. Any other
    failure ends the batch, because retrying it per path only repeats it.
    """

    total = 0.0
    remaining = list(chunk)

    while remaining:
        try:
            result = subprocess.run(
                ["nix-store", "-q", "--size", *remaining],
                capture_output=True,
                text=True,
                check=False,
                timeout=_NIX_PROBE_TIMEOUT,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return NixStoreSize(total=total, complete=False)
        answered = result.stdout.split()
        for token in answered:
            try:
                total += float(token)
            except ValueError:
                continue
        if result.returncode == 0:
            break
        if _NIX_INVALID_PATH_ERROR not in result.stderr:
            return NixStoreSize(total=total, complete=False)
        remaining = remaining[len(answered) + 1 :]

    return NixStoreSize(total=total, complete=True)


def _parse_nix_freed(text: str) -> float:
    match = _NIX_FREED_PATTERN.search(text or "")
    if not match:
        return 0.0
    amount, unit = match.groups()
    try:
        return float(amount) * _NIX_FREED_UNITS.get(unit.lower(), 1)
    except ValueError:
        return 0.0


def _estimate_nix_store(repo_root: Path) -> CleanupEstimate:
    """Size the store paths no live Flox generation references. Repo root unused (compat)."""

    if shutil.which("nix-store") is None:
        return CleanupEstimate(total_size=0.0, items=[], details=["   Nix not available; skipping."], available=False)

    click.echo("   Scanning the Nix store for unreachable paths...")
    dead = _nix_dead_paths()
    if dead is None:
        return CleanupEstimate(
            total_size=0.0,
            items=[],
            details=["   Could not read the Nix store. Retry when no other process holds the store lock."],
            available=False,
        )
    if not dead:
        return CleanupEstimate(total_size=0.0, items=[], details=["   No unreachable store paths."])

    size = _nix_paths_size(dead)
    measured = "about" if size.complete else "at least"
    details = [f"   {len(dead)} unreachable store path(s), {measured} {_format_size(size.total)}."]
    if not size.complete:
        details.append("   Some paths could not be measured, so the collection frees more than that.")
    details.append("   Command to run: nix-store --gc")
    return CleanupEstimate(total_size=size.total, items=[], details=details)


def _cleanup_nix_store(estimate: CleanupEstimate, _: Path) -> CleanupStats:
    """Run the Nix garbage collector and report what it freed."""

    click.echo()
    click.echo("   Running nix-store --gc (may take a few minutes)...")
    result = subprocess.run(["nix-store", "--gc"], capture_output=True, text=True, check=False)

    if result.returncode != 0:
        click.echo("   ⚠️  Nix garbage collection failed")
        return CleanupStats(deleted_anything=False)

    freed = _parse_nix_freed(result.stderr) or _parse_nix_freed(result.stdout) or estimate.total_size
    click.echo("   ✓ Nix store collected")
    return CleanupStats(freed=freed, deleted_anything=True)


def _cleanup_items(estimate: CleanupEstimate, _: Path) -> CleanupStats:
    """Delete all items in the estimate and report freed bytes."""

    freed = _delete_items(estimate.items)
    return CleanupStats(freed=freed, deleted_anything=freed > 0)


def _cleanup_git(_: CleanupEstimate, repo_root: Path) -> CleanupStats:
    """Execute git cleanup: prune remotes, expire reflogs, and repack."""

    click.echo()
    success = True

    # Step 1: Prune stale remote branches
    click.echo("   Running git remote prune origin...")
    result = subprocess.run(["git", "remote", "prune", "origin"], cwd=repo_root, check=False)
    if result.returncode != 0:
        success = False

    # Step 2: Expire old reflogs (keep 30 days for safety)
    click.echo("   Expiring old reflogs...")
    result = subprocess.run(["git", "reflog", "expire", "--expire=30.days.ago", "--all"], cwd=repo_root, check=False)
    if result.returncode != 0:
        success = False

    # Step 3: Repack
    if _is_partial_clone(repo_root):
        # Some git versions, 2.50 among them, make `git gc` delete the same commits as
        # `repack -a -d` when their pack is older than two weeks. See _GIT_REPACK_ARGS.
        click.echo("   Running git repack (may take a few minutes)...")
        result = subprocess.run(["git", *_GIT_REPACK_ARGS], cwd=repo_root, check=False)
    else:
        # Note: omit --prune=now to use git's safe 2-week default
        click.echo("   Running git gc --aggressive (may take 1-2 minutes)...")
        result = subprocess.run(["git", "gc", "--aggressive"], cwd=repo_root, check=False)
    if result.returncode != 0:
        success = False

    if success:
        click.echo("   ✓ Git cleanup completed")
    else:
        click.echo("   ⚠️  Git cleanup completed with some errors")

    return CleanupStats(deleted_anything=success)


def _cleanup_pnpm_store(_: CleanupEstimate, __: Path) -> CleanupStats:
    """Execute pnpm store prune command."""

    click.echo()
    result = subprocess.run(["pnpm", "store", "prune"], check=False)
    if result.returncode == 0:
        click.echo("   ✓ pnpm store pruned")
        return CleanupStats(deleted_anything=True)

    click.echo("   ⚠️  pnpm store prune failed")
    return CleanupStats(deleted_anything=False)


def _cleanup_docker(_: CleanupEstimate, __: Path) -> CleanupStats:
    """Prune unused images, containers and build cache, leaving volumes in place."""

    return _run_docker_prune(["docker", "system", "prune", "-a", "-f"], "Docker cleanup")


def _cleanup_docker_volumes(_: CleanupEstimate, __: Path) -> CleanupStats:
    """Delete every Docker volume no container references."""

    return _run_docker_prune(["docker", "volume", "prune", "-a", "-f"], "Docker volume cleanup")


def _run_docker_prune(command: Sequence[str], label: str) -> CleanupStats:
    """Run a docker prune, measuring freed space from `docker system df` either side."""

    click.echo()
    before = _docker_total_size(_docker_df_rows())
    result = subprocess.run(list(command), check=False)

    if result.returncode != 0:
        click.echo(f"   ⚠️  {label} failed")
        return CleanupStats(deleted_anything=False)

    after = _docker_total_size(_docker_df_rows())
    click.echo(f"   ✓ {label} completed")
    return CleanupStats(freed=max(before - after, 0.0), deleted_anything=True)


def _cleanup_rust(_: CleanupEstimate, repo_root: Path) -> CleanupStats:
    """Execute cargo clean in all Rust workspaces."""

    workspace_roots = _find_cargo_workspaces(repo_root)

    if not workspace_roots:
        return CleanupStats(deleted_anything=False)

    click.echo()
    success = True
    cleaned_any = False

    for workspace in workspace_roots:
        try:
            relative = workspace.relative_to(repo_root)
        except ValueError:
            relative = workspace

        click.echo(f"   Running cargo clean in {relative}...")
        result = subprocess.run(["cargo", "clean"], cwd=workspace, capture_output=True, check=False)

        if result.returncode == 0:
            cleaned_any = True
        else:
            success = False
            click.echo(f"   ⚠️  Failed to clean {relative}")

    if success and cleaned_any:
        click.echo("   ✓ Cargo cleanup completed")
    elif cleaned_any:
        click.echo("   ✓ Cargo cleanup completed with some errors")
    else:
        click.echo("   ⚠️  Cargo cleanup failed")

    return CleanupStats(deleted_anything=cleaned_any)


def _collect_python_cache_dirs(repo_root: Path) -> Iterable[CleanupItem]:
    """Yield CleanupItem objects for Python cache directories."""

    seen: set[Path] = set()
    for pattern in PYTHON_CACHE_PATTERNS:
        for cache_dir in repo_root.glob(f"**/{pattern}"):
            if any(part in {".git", "node_modules"} for part in cache_dir.parts):
                continue
            try:
                resolved = cache_dir.resolve()
            except (FileNotFoundError, PermissionError, RuntimeError):
                continue
            if resolved in seen or not cache_dir.is_dir():
                continue
            size, _ = _get_dir_size(cache_dir)
            if size <= 0:
                continue
            seen.add(resolved)
            yield CleanupItem(cache_dir, size, is_dir=True)


def _collect_old_dagster_files(storage_dir: Path) -> Iterable[CleanupItem]:
    """Yield Dagster files older than seven days."""

    cutoff = time.time() - (7 * 24 * 60 * 60)
    for item in storage_dir.rglob("*"):
        if not item.is_file():
            continue
        try:
            stat = item.stat()
        except (FileNotFoundError, PermissionError, OSError):
            continue
        if stat.st_mtime < cutoff and stat.st_size > 0:
            yield CleanupItem(item, stat.st_size, is_dir=False)


def _collect_paths_from_patterns(repo_root: Path, patterns: Sequence[str]) -> list[CleanupItem]:
    """Collect files/directories that match glob patterns relative to repo root."""

    items: list[CleanupItem] = []
    seen: set[Path] = set()

    for pattern in patterns:
        for path in repo_root.glob(pattern):
            try:
                resolved = path.resolve()
            except (FileNotFoundError, PermissionError, RuntimeError):
                continue
            if resolved in seen:
                continue
            seen.add(resolved)

            if path.is_dir():
                size, _ = _get_dir_size(path)
                if size <= 0:
                    continue
                items.append(CleanupItem(path, size, is_dir=True))
            else:
                try:
                    size = path.stat().st_size
                except (FileNotFoundError, PermissionError, OSError):
                    continue
                if size <= 0:
                    continue
                items.append(CleanupItem(path, size, is_dir=False))

    return items


def _cargo_target_dir() -> Path | None:
    """The target directory the shell points Cargo at with CARGO_TARGET_DIR, if set."""

    configured = os.environ.get("CARGO_TARGET_DIR")
    return Path(configured).expanduser() if configured else None


def _collect_rust_target_dirs(repo_root: Path) -> list[CleanupItem]:
    """Collect Cargo target directories in the repository and at CARGO_TARGET_DIR."""

    items: list[CleanupItem] = []
    seen: set[Path] = set()

    external = _cargo_target_dir()
    if external is not None and external.is_dir():
        try:
            resolved = external.resolve()
        except (FileNotFoundError, PermissionError, RuntimeError):
            resolved = None
        if resolved is not None:
            size, _ = _get_dir_size(external)
            if size > 0:
                seen.add(resolved)
                items.append(CleanupItem(external, size, is_dir=True))

    for target_dir in repo_root.glob("**/target"):
        if any(part in {".git", "node_modules"} for part in target_dir.parts):
            continue

        # Verify it's a Cargo target by checking for CACHEDIR.TAG or debug/release subdirs
        if (
            not (target_dir / "CACHEDIR.TAG").exists()
            and not (target_dir / "debug").exists()
            and not (target_dir / "release").exists()
        ):
            continue

        try:
            resolved = target_dir.resolve()
        except (FileNotFoundError, PermissionError, RuntimeError):
            continue
        if resolved in seen or not target_dir.is_dir():
            continue
        size, _ = _get_dir_size(target_dir)
        if size <= 0:
            continue
        seen.add(resolved)
        items.append(CleanupItem(target_dir, size, is_dir=True))

    return items


def _sweepable_cargo_targets(repo_root: Path) -> list[Path]:
    """Resolved Cargo targets outside every checkout, plus configured and local targets that their checkout's git ignores."""

    outside_checkouts = {shared.path for shared in shared_cargo_targets()}
    candidates = list(outside_checkouts)
    candidates += [
        configured.path for configured in configured_cargo_targets() if configured.path not in outside_checkouts
    ]
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "Cargo.toml", ":(glob)**/Cargo.toml"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=60,
            check=False,
        )
        manifests = listed.stdout.split("\0") if listed.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        manifests = []
    candidates += [(repo_root / manifest).parent / "target" for manifest in manifests if manifest]

    targets: dict[Path, None] = {}
    for target in candidates:
        try:
            resolved = target.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not looks_like_cargo_target(resolved):
            continue
        if target in outside_checkouts or _ignored_by_its_checkout(resolved):
            targets.setdefault(resolved, None)
    return list(targets)


def _ignored_by_its_checkout(path: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-q", "--", path.name],
            cwd=path.parent,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _unused_units_by_target(repo_root: Path) -> tuple[dict[Path, list[Path]], list[str]]:
    built_before_epoch = time.time() - STALE_RUST_TARGET_DAYS * 24 * 60 * 60
    unused_by_target: dict[Path, list[Path]] = {}
    skipped: list[str] = []
    for target in _sweepable_cargo_targets(repo_root):
        if not idle_cargo_target(target):
            skipped.append(f"   {target}: skipped, because a cargo, rustc or cargo-nextest process may be using it.")
            continue
        unused = unused_cargo_units(target, built_before_epoch)
        if unused is None:
            skipped.append(f"   {target}: skipped, because a Cargo fingerprint could not be read.")
        elif unused:
            unused_by_target[target] = unused
    return unused_by_target, skipped


def _estimate_unused_cargo_units(repo_root: Path) -> CleanupEstimate:
    unused_by_target, details = _unused_units_by_target(repo_root)
    items: list[CleanupItem] = []
    for target, unused in unused_by_target.items():
        target_items = [
            CleanupItem(path, float(measure_disk_usage([path]).freeable_bytes), is_dir=path.is_dir()) for path in unused
        ]
        details.append(
            f"   {target}: {len(target_items)} unit file(s) and cache(s), "
            f"{_format_size(sum(item.size for item in target_items))}"
        )
        items.extend(target_items)
    if not items and not details:
        details.append("   Nothing to remove.")
    return CleanupEstimate(total_size=sum(item.size for item in items), items=items, details=details)


def _cleanup_unused_cargo_units(estimate: CleanupEstimate, repo_root: Path) -> CleanupStats:
    # Holding Cargo's build lock makes a build that starts now wait, and the rescan under it drops units a build used during the prompt.
    estimated = {item.path: item for item in estimate.items}
    built_before_epoch = time.time() - STALE_RUST_TARGET_DAYS * 24 * 60 * 60
    freed = 0.0
    for target in _sweepable_cargo_targets(repo_root):
        with cargo_target_locked(target) as locked:
            if not locked or not idle_cargo_target(target):
                click.echo(f"   {target}: a build is running, so it is kept.")
                continue
            unused = unused_cargo_units(target, built_before_epoch) or []
            freed += _delete_items([estimated[path] for path in unused if path in estimated])
    return CleanupStats(freed=freed, deleted_anything=freed > 0)


def _estimate_legacy_cargo_target(_repo_root: Path) -> CleanupEstimate:
    pointer = f"   For the rust/target of other worktrees, run: hogli worktrees:clean --before {STALE_RUST_TARGET_DAYS}d --mode deps"
    target = unused_legacy_cargo_target(time.time() - STALE_RUST_TARGET_DAYS * 24 * 60 * 60)
    if target is None:
        return CleanupEstimate(total_size=0.0, items=[], details=["   Nothing to delete.", pointer])

    size, _ = _get_dir_size(target)
    return CleanupEstimate(
        total_size=size,
        items=[CleanupItem(target, size, is_dir=True)],
        details=[f"   {target} ({_format_size(size)})", pointer],
    )


def _cleanup_legacy_cargo_target(estimate: CleanupEstimate, repo_root: Path) -> CleanupStats:
    if unused_legacy_cargo_target(time.time() - STALE_RUST_TARGET_DAYS * 24 * 60 * 60) is None:
        click.echo("   A build used it while the prompt waited, so it is kept.")
        return CleanupStats()
    return _cleanup_items(estimate, repo_root)


def _find_cargo_workspaces(repo_root: Path) -> list[Path]:
    """Find all Cargo workspace roots in the repository.

    Returns directories containing Cargo.toml files that are workspace roots
    or standalone packages.
    """

    workspaces: list[Path] = []
    seen: set[Path] = set()

    for cargo_toml in repo_root.glob("**/Cargo.toml"):
        workspace_dir = cargo_toml.parent

        # Skip if in .git, node_modules, or .flox (dependencies)
        if any(part in {".git", "node_modules", ".flox"} for part in workspace_dir.parts):
            continue

        try:
            resolved = workspace_dir.resolve()
        except (FileNotFoundError, PermissionError, RuntimeError):
            continue

        if resolved in seen:
            continue

        # Check if this is a workspace root or standalone package
        # We look for workspace roots (rust/, cli/, funnel-udf/) and skip members
        try:
            cargo_content = cargo_toml.read_text()
        except (FileNotFoundError, PermissionError, OSError):
            continue

        # If it has [workspace], it's a workspace root
        # If it has package but no workspace.package reference in parent, it's standalone
        is_workspace_root = "[workspace]" in cargo_content

        # For simplicity, we'll run cargo clean on directories that either:
        # 1. Have [workspace] section (workspace roots)
        # 2. Have a target directory (standalone or workspace members with built artifacts)
        if is_workspace_root or (workspace_dir / "target").exists():
            seen.add(resolved)
            workspaces.append(workspace_dir)

    return workspaces


def _describe_items(items: Sequence[CleanupItem], repo_root: Path, heading: str) -> list[str]:
    """Return formatted lines describing a subset of cleanup items."""

    if not items:
        return []

    lines = [heading]
    for item in sorted(items, key=lambda entry: entry.path)[:MAX_SAMPLE_PATHS]:
        try:
            relative = item.path.relative_to(repo_root)
        except ValueError:
            relative = item.path
        lines.append(f"     - {relative} ({_format_size(item.size)})")

    if len(items) > MAX_SAMPLE_PATHS:
        lines.append(f"     … {len(items) - MAX_SAMPLE_PATHS} more")

    return lines


def _delete_items(items: Iterable[CleanupItem]) -> float:
    """Remove files and directories, returning the total freed bytes."""

    freed = 0.0
    for item in items:
        try:
            if item.is_dir:
                shutil.rmtree(item.path)
            else:
                item.path.unlink()
            freed += item.size
        except (FileNotFoundError, PermissionError, OSError):
            continue
    return freed


def _get_dir_size(path: Path, cap: float = float("inf")) -> tuple[float, bool]:
    """Compute directory size, stopping early once *cap* bytes is exceeded.

    Returns ``(accumulated_size, exceeded)``.
    """

    if not path.exists():
        return 0.0, False

    total = 0.0
    stack = [path]

    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                            if total > cap:
                                return total, True
                    except (FileNotFoundError, PermissionError, OSError):
                        continue
        except (FileNotFoundError, PermissionError, NotADirectoryError, OSError):
            continue

    return total, False


def _format_size(bytes_size: float) -> str:
    """Format bytes as a human-readable size string."""

    if bytes_size <= 0:
        return "0.0 B"

    for unit in ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]:
        if bytes_size < 1024.0:
            return f"{bytes_size:.1f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.1f} EiB"


# ---------------------------------------------------------------------------
# doctor:zombies — find and kill orphaned PostHog dev processes
# ---------------------------------------------------------------------------

# Executable basenames that should never be reported as PostHog dev processes.
# Matched against the first token's basename only (not the full args string)
# to avoid false positives from directory names like "/Users/x/code/github/...".
_EXCLUDED_EXECUTABLES: frozenset[str] = frozenset(
    {
        "vim",
        "nvim",
        "emacs",
        "code",
        "codium",
        "git",
        "ssh",
        "tmux",
        "screen",
        "mosh",
        "claude",
        "grep",
        "rg",
        "find",
        "ls",
        "cat",
        "head",
        "tail",
        "sed",
        "awk",
        "ps",
        "lsof",
        "flox-activations",
        "watchman",
        "hogli",
        "docker",
        "dockerd",
        "direnv",
    }
)


@dataclass
class DevProcess:
    """A detected PostHog dev process."""

    pid: int
    ppid: int
    name: str
    cmdline: str
    cpu_percent: float
    memory_rss_kb: int
    start_time: str
    is_orphan: bool
    category: str
    manager: str = ""  # e.g. "phrocs (PID 1234)" for managed processes


@click.command(
    name="doctor:zombies",
    help="Find and kill orphaned PostHog dev processes",
)
@click.option("--dry-run", is_flag=True, help="Show what would be killed without killing")
@click.option("--yes", "-y", is_flag=True, help="Auto-confirm kill of all orphaned processes")
@click.option("--all", "include_all", is_flag=True, help="Include processes under an active phrocs, not just orphans")
def doctor_zombies(dry_run: bool, yes: bool, include_all: bool) -> None:
    """Find and kill orphaned PostHog dev processes left behind after an unclean shutdown."""

    def _record() -> None:
        if not dry_run:
            hints.record_check_run("doctor:zombies")

    click.echo("Scanning for orphaned PostHog dev processes...\n")

    processes = _scan_posthog_processes(REPO_ROOT)

    if not processes:
        click.echo("No PostHog dev processes found. Nothing to clean up.")
        _record()
        return

    orphans = [p for p in processes if p.is_orphan]
    managed = [p for p in processes if not p.is_orphan]
    targets = processes if include_all else orphans

    if not targets:
        click.echo(f"No orphaned processes found ({len(managed)} process(es) under an active process manager).")
        click.echo("Use --all to include managed processes.")
        _record()
        return

    if include_all:
        # Show orphans and managed groups separately
        if orphans:
            _display_process_table(orphans, "Orphaned processes", REPO_ROOT, number_offset=0)
        if managed:
            # Group managed processes by their manager
            managers: dict[str, list[DevProcess]] = {}
            for p in managed:
                managers.setdefault(p.manager, []).append(p)
            offset = len(orphans)
            for mgr, procs in managers.items():
                _display_process_table(procs, f"Managed by {mgr}", REPO_ROOT, number_offset=offset)
                offset += len(procs)
    else:
        _display_process_table(orphans, "Orphaned processes", REPO_ROOT)

    if managed and not include_all:
        # Summarize managed groups
        managed_groups: dict[str, list[DevProcess]] = {}
        for p in managed:
            managed_groups.setdefault(p.manager, []).append(p)
        parts = [f"{len(procs)} under {mgr}" for mgr, procs in managed_groups.items()]
        click.echo(f"   ({', '.join(parts)} — use --all to include)\n")

    total_rss = sum(p.memory_rss_kb for p in targets)
    click.echo(f"   Total: {len(targets)} process(es) using ~{_format_rss(total_rss)}\n")

    if dry_run:
        click.echo("[DRY-RUN] No processes were killed.")
        return

    if yes:
        selected = targets
    elif not sys.stdin.isatty():
        raise click.UsageError("No terminal to answer the prompt. Pass --yes to kill these processes.")
    else:
        selected = _prompt_process_selection(targets)

    if not selected:
        click.echo("No processes selected. Nothing to do.")
        return

    killed_pids, failed = _kill_processes(selected)
    freed_rss = sum(p.memory_rss_kb for p in selected if p.pid in killed_pids)

    click.echo(f"\nSummary: killed {len(killed_pids)} process(es)")
    if freed_rss > 0:
        click.echo(f"   Freed ~{_format_rss(freed_rss)} RSS")
    if failed > 0:
        click.echo(f"   {failed} process(es) could not be killed")

    _record()


def _scan_posthog_processes(repo_root: Path) -> list[DevProcess]:
    """Find all processes related to the PostHog repo."""

    result = subprocess.run(
        ["ps", "-eo", "pid=,ppid=,pcpu=,rss=,lstart=,args="],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        click.echo("Failed to run ps command.")
        return []

    parsed = [p for line in result.stdout.strip().splitlines() if (p := _parse_ps_line(line)) is not None]

    # Build a full PID→(PPID, args) map for ancestor lookups
    all_procs: dict[int, tuple[int, str]] = {pid: (ppid, args) for pid, ppid, _, _, _, args in parsed}

    own_tree = _get_own_process_tree()
    repo_str = str(repo_root)
    repo_prefix = repo_str + "/"

    # Cheap first pass: keep processes that either name the repo path directly, or
    # are a known dev executable whose cwd still needs checking. Defer the cwd
    # lookups so they resolve in a single batched lsof call below instead of
    # spawning lsof once per process — the dominant cost on a busy machine.
    candidates: list[_PsLine] = []
    cwd_pids: set[int] = set()
    for entry in parsed:
        pid, _, _, _, _, args = entry
        if pid in own_tree or _is_excluded(args):
            continue
        repo_match = _matches_repo_path(args, repo_str, repo_prefix)
        if not (repo_match or _has_known_executable(args)):
            continue
        candidates.append(entry)
        if not repo_match:
            cwd_pids.add(pid)

    candidate_pids = {entry[0] for entry in candidates}
    owner_by_pid = {pid: _find_owner(pid, all_procs) for pid in candidate_pids}
    # launchd and a container's init also adopt live processes such as apps, login shells
    # and editor helpers. Only a dev process or a shell running a script counts as abandoned.
    abandonable_roots = {
        owner
        for owner in set(owner_by_pid.values())
        if all_procs[owner][0] <= 1
        and not _identify_manager(all_procs[owner][1])
        and (owner in candidate_pids or _is_scripted_shell(all_procs[owner][1]))
    }
    cwd_by_pid = process_cwds(sorted(cwd_pids | abandonable_roots))

    def runs_from_repo(pid: int) -> bool:
        cwd = cwd_by_pid.get(pid, "")
        return (
            cwd == repo_str
            or cwd.startswith(repo_prefix)
            or _matches_repo_path(all_procs[pid][1], repo_str, repo_prefix)
        )

    orphan_roots = {root for root in abandonable_roots if runs_from_repo(root)}

    processes: list[DevProcess] = []
    for entry in candidates:
        pid, ppid, cpu, rss, start_time, args = entry
        if not runs_from_repo(pid):
            continue
        owner = owner_by_pid[pid]
        is_orphan = owner in orphan_roots
        manager = "" if is_orphan else _describe_owner(pid, ppid, owner, all_procs)
        name = _extract_process_name(args)
        category = _categorize_process(args)

        processes.append(
            DevProcess(
                pid=pid,
                ppid=ppid,
                name=name,
                cmdline=args,
                cpu_percent=cpu,
                memory_rss_kb=rss,
                start_time=start_time,
                is_orphan=is_orphan,
                category=category,
                manager=manager,
            )
        )

    return processes


def _find_owner(pid: int, all_procs: dict[int, tuple[int, str]]) -> int:
    """Walk up from pid, the process itself included, to the nearest known process manager,
    or to the topmost ancestor in the process table when there is none."""

    visited: set[int] = {pid}
    current = pid

    while True:
        ppid, args = all_procs[current]
        # Check the manager before the parent: a detached phrocs is itself adopted by launchd.
        if _identify_manager(args):
            return current
        if ppid <= 1 or ppid not in all_procs or ppid in visited:
            return current
        visited.add(ppid)
        current = ppid


def _describe_owner(pid: int, ppid: int, owner: int, all_procs: dict[int, tuple[int, str]]) -> str:
    owner_args = all_procs[owner][1]
    manager_name = _identify_manager(owner_args)
    if manager_name:
        return f"{manager_name} (PID {owner})"
    if owner == pid:
        return f"PID {ppid}"
    return f"{_extract_process_name(owner_args)} (PID {owner})"


_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})


def _is_scripted_shell(args: str) -> bool:
    """Match a shell that runs a script or a `-c` command string, such as `bash -c ...` or
    `bash ./bin/start-backend`. An interactive shell has flags at most, such as `-zsh` or `zsh -il`."""
    shell, *rest = args.split() or [""]
    return shell.rsplit("/", 1)[-1].lstrip("-") in _SHELLS and any(not arg.startswith("-") for arg in rest)


_KNOWN_MANAGERS = (
    ("phrocs", "phrocs"),
    ("mprocs", "mprocs"),
    ("overmind", "overmind"),
    ("foreman", "foreman"),
    ("honcho", "honcho"),
    ("supervisord", "supervisord"),
    ("zellij", "zellij"),
    ("tmux", "tmux"),
    ("screen", "screen"),
    ("kitty", "kitty"),
    ("alacritty", "alacritty"),
    ("wezterm", "wezterm"),
    ("Terminal", "Terminal.app"),
    ("iTerm", "iTerm2"),
)


def _identify_manager(args: str) -> str | None:
    """Check if a command line belongs to a known process manager or terminal."""

    for keyword, display_name in _KNOWN_MANAGERS:
        if keyword in args:
            return display_name
    return None


_PsLine = tuple[int, int, float, int, str, str]


def _parse_ps_line(line: str) -> _PsLine | None:
    """Parse a single ps output line into (pid, ppid, cpu%, rss_kb, start_time, args)."""

    parts = line.split()
    # Need at least: pid ppid cpu rss + 5 date tokens + 1 args token = 10
    if len(parts) < 10:
        return None

    try:
        pid = int(parts[0])
        ppid = int(parts[1])
        cpu = float(parts[2])
        rss = int(parts[3])
    except (ValueError, IndexError):
        return None

    # lstart is always 5 tokens: Day Mon DD HH:MM:SS YYYY
    start_time = " ".join(parts[4:9])
    args = " ".join(parts[9:])

    return pid, ppid, cpu, rss, start_time, args


def _get_own_process_tree() -> set[int]:
    """Return PIDs of the current process and all its ancestors up to PID 1."""

    pids: set[int] = set()
    pid = os.getpid()

    # Walk up the PPID chain
    while pid > 1:
        pids.add(pid)
        result = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            break
        try:
            pid = int(result.stdout.strip())
        except ValueError:
            break

    return pids


def _matches_repo_path(args: str, repo_str: str, repo_prefix: str) -> bool:
    """Check if the command line references the exact repo path (not a prefix like posthog.com)."""

    idx = 0
    while True:
        idx = args.find(repo_str, idx)
        if idx == -1:
            return False
        end = idx + len(repo_str)
        # The character after repo_str (if any) must be / or whitespace, not e.g. ".com"
        if end >= len(args) or args[end] in ("/", " ", "\t"):
            return True
        idx = end


# `hogli watch` runs detached on purpose, so it has no process manager above it but is not a zombie.
_INTENDED_BACKGROUND_COMMANDS = ("-m hogli watch",)


def _is_excluded(args: str) -> bool:
    """Check if the executable basename is in the exclusion set, or the command runs in the background on purpose."""
    if not args or not args.strip():
        return False
    if any(command in args for command in _INTENDED_BACKGROUND_COMMANDS):
        return True
    basename = args.split()[0].rsplit("/", 1)[-1]
    return basename in _EXCLUDED_EXECUTABLES


def _has_known_executable(args: str) -> bool:
    """Check if the command starts with a known PostHog dev executable."""

    known = ("python", "node", "celery", "granian", "uvicorn", "dagster", "cargo", "air", "tsx", "esbuild", "pnpm")
    first_word = args.split()[0].rsplit("/", 1)[-1] if args else ""
    return first_word in known


def _extract_process_name(args: str) -> str:
    """Extract a short display name from a full command line."""

    first = args.split()[0] if args else ""
    return first.rsplit("/", 1)[-1]


def _categorize_process(args: str) -> str:
    """Return a category string based on the command line."""

    lower = args.lower()
    if any(kw in lower for kw in ("python", "celery", "granian", "uvicorn", "dagster", "gunicorn")):
        return "python"
    if any(kw in lower for kw in ("node", "tsx", "esbuild", "pnpm", "vite")):
        return "node"
    if any(
        kw in lower
        for kw in (
            "cargo",
            "capture",
            "feature-flags",
            "property-defs-rs",
            "cymbal",
            "cyclotron",
            "personhog",
            "batch-import",
        )
    ):
        return "rust"
    if any(kw in lower for kw in ("air", "livestream")):
        return "go"
    if "/bin/bash" in lower or "/bin/sh" in lower or "/bin/zsh" in lower:
        return "shell"
    return "other"


def _display_process_table(processes: list[DevProcess], heading: str, repo_root: Path, number_offset: int = 0) -> None:
    """Display a numbered table of processes."""

    click.echo(f"   {heading}:\n")
    click.echo(f"   {'#':>3}  {'PID':>7}  {'CPU%':>5}  {'MEM':>9}  COMMAND")

    repo_str = str(repo_root)
    max_cmd_width = 90
    for i, proc in enumerate(processes, number_offset + 1):
        summary = _summarize_cmdline(proc.cmdline, repo_str)
        if len(summary) > max_cmd_width:
            summary = summary[:max_cmd_width] + "..."
        click.echo(
            f"   {i:>3}  {proc.pid:>7}  {proc.cpu_percent:>4.1f}%  {_format_rss(proc.memory_rss_kb):>9}  {summary}"
        )

    click.echo()


# Patterns for cleaning up command lines for display
_NIX_STORE_BIN_RE = re.compile(r"/nix/store/[^/]+/bin/([^\s]+)")
_FLOX_BIN_RE = re.compile(r"\S*\.flox/(?:cache/venv|run/[^/]+\.[^/]+)/bin/([^\s]+)")
_NODE_MODULES_BIN_RE = re.compile(r"\S*node_modules/\.bin/(?:\.\./)?([^/]+)/dist/cli\.mjs")
_NODE_MODULES_PKG_RE = re.compile(r"\S*node_modules/\.pnpm/[^/]+/node_modules/([^/]+)/dist/\S+")
_TSX_LOADER_RE = re.compile(r"\s*--(?:require|import)\s+(?:file://)?\S*tsx/dist/\S+")
_FILE_URL_RE = re.compile(r"file:///")


def _summarize_cmdline(cmdline: str, repo_str: str) -> str:
    """Produce a short, human-readable version of a process command line."""

    s = cmdline

    # Replace nix store binary paths with just the binary name
    s = _NIX_STORE_BIN_RE.sub(r"\1", s)

    # Replace .flox/cache/venv/bin/X and .flox/run/.../bin/X with just X
    s = _FLOX_BIN_RE.sub(r"\1", s)

    # Strip tsx --require/--import loader boilerplate
    s = _TSX_LOADER_RE.sub("", s)

    # Replace node_modules/.bin/../pkg/dist/cli.mjs with just pkg
    s = _NODE_MODULES_BIN_RE.sub(r"\1", s)

    # Replace deep node_modules/.pnpm paths with just the package name
    s = _NODE_MODULES_PKG_RE.sub(r"\1", s)

    # Strip file:// prefixes
    s = _FILE_URL_RE.sub("", s)

    # Strip the repo root prefix from remaining paths
    s = s.replace(repo_str + "/", "")

    # Use python3 → python for consistency
    if s.startswith("python3 "):
        s = "python " + s[8:]

    # Collapse multiple spaces
    s = re.sub(r"  +", " ", s).strip()

    return s


def _prompt_process_selection(processes: list[DevProcess]) -> list[DevProcess]:
    """Prompt the user to select which processes to kill."""

    response = click.prompt(
        f"   Kill all {len(processes)} process(es)? [y/N]\n   Or enter specific numbers (e.g. 1,3,5)",
        default="n",
        show_default=False,
    )

    if response.lower() in ("y", "yes"):
        return processes

    if response.lower() in ("n", "no", "q", "quit"):
        return []

    # Parse comma-separated numbers, deduplicating
    selected: list[DevProcess] = []
    seen: set[int] = set()
    for part in response.split(","):
        part = part.strip()
        try:
            idx = int(part)
            if 1 <= idx <= len(processes):
                proc = processes[idx - 1]
                if proc.pid not in seen:
                    seen.add(proc.pid)
                    selected.append(proc)
            else:
                click.echo(f"   Ignoring out-of-range number: {idx}")
        except ValueError:
            click.echo(f"   Ignoring invalid input: {part}")

    return selected


def _kill_processes(processes: list[DevProcess]) -> tuple[set[int], int]:
    """Kill processes with SIGTERM, then SIGKILL for survivors. Returns (killed_pids, failed_count)."""

    # Build kill order: leaf processes first (those with no children in our list)
    parents = [p for p in processes if any(c.ppid == p.pid for c in processes)]
    leaves = [p for p in processes if p not in parents]
    ordered = leaves + parents

    click.echo(f"Sending SIGTERM to {len(ordered)} process(es)...")

    killed_pids: set[int] = set()
    failed = 0
    still_alive: list[DevProcess] = []

    for proc in ordered:
        try:
            os.kill(proc.pid, signal.SIGTERM)
            still_alive.append(proc)
        except ProcessLookupError:
            click.echo(f"   PID {proc.pid} ({proc.name}) already exited")
            killed_pids.add(proc.pid)
        except PermissionError:
            click.echo(f"   PID {proc.pid} ({proc.name}) permission denied")
            failed += 1

    # Poll for up to 5 seconds
    for _ in range(10):
        if not still_alive:
            break
        time.sleep(0.5)
        remaining: list[DevProcess] = []
        for proc in still_alive:
            try:
                os.kill(proc.pid, 0)
                remaining.append(proc)
            except ProcessLookupError:
                click.echo(f"   PID {proc.pid} ({proc.name}) terminated")
                killed_pids.add(proc.pid)
            except PermissionError:
                # Still alive but we lost permission somehow
                remaining.append(proc)
        still_alive = remaining

    # SIGKILL survivors
    for proc in still_alive:
        try:
            click.echo(f"   PID {proc.pid} ({proc.name}) did not exit after 5s, sending SIGKILL...")
            os.kill(proc.pid, signal.SIGKILL)
            killed_pids.add(proc.pid)
            click.echo(f"   PID {proc.pid} ({proc.name}) force-killed")
        except ProcessLookupError:
            click.echo(f"   PID {proc.pid} ({proc.name}) exited during escalation")
            killed_pids.add(proc.pid)
        except PermissionError:
            click.echo(f"   PID {proc.pid} ({proc.name}) permission denied for SIGKILL")
            failed += 1

    return killed_pids, failed


def _format_rss(rss_kb: int) -> str:
    """Format RSS in KB as a human-readable size string."""

    if rss_kb < 1024:
        return f"{rss_kb} KB"
    mb = rss_kb / 1024
    if mb < 1024:
        return f"{mb:.1f} MB"
    gb = mb / 1024
    return f"{gb:.1f} GB"


# ---------------------------------------------------------------------------
# doctor:ports — pre-flight port collision check
# ---------------------------------------------------------------------------

# The always-on infra ports from docker-compose.dev.yml whose bind failure
# aborts `docker compose up`. Update when those mappings change; services
# gated by `profiles:` (in docker-compose.dev.yml or the legacy
# docker-compose.profiles.yml overlay — e.g. temporal) are intentionally
# excluded, since they don't start by default.
_PREFLIGHT_PORTS: tuple[tuple[int, str], ...] = (
    (8010, "proxy"),
    (2181, "zookeeper"),
    (8123, "clickhouse-http"),
    (8443, "clickhouse-https"),
    (9000, "clickhouse-native"),
    (9440, "clickhouse-native-tls"),
    (9009, "clickhouse-interserver"),
    (9092, "kafka"),
    (5432, "postgres"),
    (6379, "redis"),
    (6399, "redis-cluster"),
    (19000, "objectstorage"),
    (19001, "objectstorage-master"),
)

_COMPOSE_NAME_RE = re.compile(r"[^a-zA-Z0-9_.-]")


def _sanitize_compose_name(name: str) -> str:
    """Strip anything outside the compose project name charset.

    Docker labels are attacker/environment-controllable strings headed for
    the terminal and a `docker compose` command line.
    """
    return _COMPOSE_NAME_RE.sub("", name)


def _compose_project_name() -> str:
    """The dev stack's compose project — pinned so worktrees share one stack."""
    return os.environ.get("COMPOSE_PROJECT_NAME") or "posthog"


@dataclass
class PortHolder:
    port: int
    name: str
    container: str | None = None  # docker container name, if docker-held
    project: str | None = None  # sanitized compose project name, if docker-held
    process_holder: str | None = None  # "COMMAND (pid N)", if lsof-held


def _scan_port_holders() -> list[PortHolder]:
    """Attribute each always-on infra port to whatever holds it.

    One `docker ps` covers every port; the Ports column looks like
    "127.0.0.1:8010->8000/tcp, :::8123->8123/tcp", or for a published range
    "0.0.0.0:19000-19001->19000-19001/tcp". Matching ":<port>-" covers both
    the plain form (":19000->") and a range start (":19000-19001->").
    """
    containers_output = (
        _run_output(["docker", "ps", "--format", '{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Ports}}']) or ""
    )
    container_lines = containers_output.splitlines()

    holders: list[PortHolder] = []
    unheld: list[tuple[int, str]] = []
    for port, name in _PREFLIGHT_PORTS:
        needle = f":{port}-"
        match = next((line for line in container_lines if needle in line), None)
        if match is None:
            unheld.append((port, name))
            continue
        parts = match.split("|", 2)
        container = parts[0]
        project = _sanitize_compose_name(parts[1]) if len(parts) > 1 else ""
        holders.append(PortHolder(port=port, name=name, container=container, project=project))

    if unheld:
        holders.extend(_scan_unheld_via_lsof(unheld))
    return holders


def _foreign_holders(holders: Sequence[PortHolder], project_name: str) -> list[PortHolder]:
    """Docker-held ports belonging to some compose project other than ours."""
    return [h for h in holders if h.container is not None and h.project != project_name]


def _scan_unheld_via_lsof(unheld: Sequence[tuple[int, str]]) -> list[PortHolder]:
    """One lsof pass for plain-process listeners on ports with no docker holder.

    Report only — killing arbitrary pids from a startup check is out of
    bounds (`doctor:zombies` already handles orphaned PostHog processes).
    """
    if shutil.which("lsof") is None:
        return [PortHolder(port=p, name=n) for p, n in unheld]

    portlist = ",".join(str(port) for port, _ in unheld)
    output = _run_output(["lsof", "-nP", f"-iTCP:{portlist}", "-sTCP:LISTEN"]) or ""
    lines = output.splitlines()

    holders: list[PortHolder] = []
    for port, name in unheld:
        holder = None
        needle = f":{port}"
        for line in lines:
            # lsof columns: COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME;
            # match NAME (e.g. "*:5432") ending in ":<port>".
            fields = line.split()
            if len(fields) < 9:
                continue
            if fields[8].endswith(needle) and fields[1].isdigit():
                # Strip control bytes a process name could smuggle to the terminal.
                command = re.sub(r"[\x00-\x1f\x7f]", "", fields[0])
                holder = f"{command} (pid {fields[1]})"
                break
        holders.append(PortHolder(port=port, name=name, process_holder=holder))
    return holders


def _containers_for_service(service: str) -> list[tuple[str, str]]:
    """(container ID, sanitized compose project) for every container in any
    state running `service`, across all compose projects on this machine.
    """
    output = (
        _run_output(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.service={service}",
                "--format",
                '{{.ID}}|{{.Label "com.docker.compose.project"}}',
            ]
        )
        or ""
    )
    pairs = []
    for line in output.splitlines():
        parts = line.split("|", 1)
        if len(parts) == 2:
            pairs.append((parts[0], _sanitize_compose_name(parts[1])))
    return pairs


def _posthog_shaped_projects(candidates: set[str]) -> set[str]:
    """Of the candidate foreign projects, keep only ones that look like a
    PostHog dev stack: a clickhouse container in any state (a partial stack
    may hold ports while its clickhouse is stopped). An unrelated project
    that happens to hold postgres/redis ports gets reported, not torn down.
    """
    clickhouse_projects = {project for _container_id, project in _containers_for_service("clickhouse")}
    return candidates & clickhouse_projects


def _confirm_stack_teardown(stack: str, timeout: float = 30.0) -> bool:
    """Prompt for teardown of a foreign compose stack, with a timeout.

    Runs on every `hogli start`, so a hung or piped stdin must never block;
    timeout, EOF, or any non-"y" answer means "leave it running".
    """
    click.echo(f"   Remove foreign stack '{stack}' (compose down, volumes kept)? [y/N] ", nl=False)
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    if not ready:
        click.echo()
        return False
    answer = sys.stdin.readline().strip()
    return answer.lower() == "y"


@click.command(
    name="doctor:ports",
    help="Pre-flight check for host ports the dev stack needs",
)
@click.option(
    "--yes", "-y", is_flag=True, help="Auto-confirm teardown of any foreign PostHog stack found holding a port"
)
def doctor_ports(yes: bool) -> None:
    """Report what's holding the dev stack's host ports, and in a TTY, offer
    to tear down a stale foreign PostHog stack. Fail-open: never blocks
    `bin/start`, non-interactive callers only ever see suggested commands.
    """
    if shutil.which("docker") is None:
        return

    project_name = _compose_project_name()
    holders = _scan_port_holders()

    foreign = _foreign_holders(holders, project_name)
    report_lines = [
        f"     • port {h.port} ({h.name}): container '{h.container}' from compose project '{h.project or '<none>'}'"
        for h in foreign
    ]
    report_lines += [
        f"     • port {h.port} ({h.name}): process {h.process_holder}"
        for h in holders
        if h.container is None and h.process_holder
    ]
    if not report_lines:
        return

    click.echo("⚠️  Some ports the dev stack needs are already held by something outside the")
    click.echo(f"   '{project_name}' compose project. 'docker compose up' will abort if any")
    click.echo("   of its containers fails to bind, and services here may be reported as 'missing':")
    for line in report_lines:
        click.echo(line)

    foreign_candidates = {h.project for h in foreign if h.project}
    if not foreign_candidates:
        return

    foreign_projects = _posthog_shaped_projects(foreign_candidates)
    if not foreign_projects:
        return

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not interactive:
        click.echo("   Tear a foreign stack down with:")

    for stack in sorted(foreign_projects):
        teardown = ["docker", "compose", "-p", stack, "-f", "docker-compose.dev.yml", "down", "--remove-orphans"]
        teardown_str = " ".join(teardown)
        if not interactive:
            click.echo(f"     {teardown_str}")
            continue
        confirmed = yes or _confirm_stack_teardown(stack)
        if not confirmed:
            click.echo(f"   Leaving '{stack}' running. Stop it later with:")
            click.echo(f"     {teardown_str}")
            continue
        click.echo(f"   Stopping compose project '{stack}'…")
        result = subprocess.run(teardown, check=False)
        if result.returncode == 0:
            click.echo(f"   Stopped '{stack}'.")
        else:
            click.echo(f"   ⚠️  Could not stop '{stack}' (see docker's output above) — its ports may still be held.")


# ---------------------------------------------------------------------------
# doctor:migrate-volumes — auto-salvage anonymous ClickHouse/ZooKeeper volumes
# ---------------------------------------------------------------------------

# (compose service, mount destination inside the container, named-volume
# suffix, human label). Must match the volumes: blocks for clickhouse/
# zookeeper in docker-compose.dev.yml.
_VOLUME_MIGRATIONS: tuple[tuple[str, str, str, str], ...] = (
    ("clickhouse", "/var/lib/clickhouse", "clickhouse-data", "ClickHouse data"),
    ("zookeeper", "/data", "zookeeper-data", "ZooKeeper snapshots"),
    ("zookeeper", "/datalog", "zookeeper-datalog", "ZooKeeper transaction log"),
    ("zookeeper", "/logs", "zookeeper-logs", "ZooKeeper server logs"),
)

# A prior install always has postgres's named volume, even after `docker compose
# down` removes every container — postgres has no `profiles:` gate either, so its
# absence is a reliable "this really is a fresh clone" signal.
_PRIOR_INSTALL_VOLUME_SUFFIX = "postgres-15-data"


@dataclass(frozen=True)
class VolumeMigrationStep:
    """One old anonymous volume to copy into its new named-volume replacement."""

    container_id: str
    source_volume: str
    dest_volume: str
    volume_suffix: str
    label: str


def _matching_containers(project_name: str, service: str) -> list[str]:
    """Container IDs (any state) for `service` under this compose project."""
    return [cid for cid, project in _containers_for_service(service) if project == project_name]


def _has_prior_install(project_name: str) -> bool:
    """Whether this looks like an existing install rather than a fresh clone.

    `docker compose down` removes containers but keeps volumes, so a developer
    who stopped the stack before updating has no clickhouse container left to
    check but still has this one.
    """
    return _run_output(["docker", "volume", "inspect", f"{project_name}_{_PRIOR_INSTALL_VOLUME_SUFFIX}"]) is not None


def _find_service_container(project_name: str, service: str) -> str | None:
    """Return the one container ID for `service` under this project, or None
    if there isn't exactly one — zero (already removed) and multiple
    (ambiguous) are both unsafe to guess from.
    """
    matches = _matching_containers(project_name, service)
    return matches[0] if len(matches) == 1 else None


def _container_mounts(container_id: str) -> list[dict[str, object]] | None:
    """Return the container's `docker inspect` Mounts array, or None if it
    can't be fetched or isn't the list shape `docker inspect` always gives
    for a live container (e.g. the container vanished between listing and
    inspecting it).
    """
    output = _run_output(["docker", "inspect", container_id, "--format", "{{json .Mounts}}"])
    if output is None:
        return None
    try:
        mounts = json.loads(output)
    except json.JSONDecodeError:
        return None
    return mounts if isinstance(mounts, list) else None


def _find_volume_mount(mounts: list[dict[str, object]], destination: str) -> str | None:
    """Return the single volume name backing `destination`, or None if it's
    missing, duplicated, or not a plain named/anonymous volume mount (e.g. a
    bind mount) — anything but a clean 1:1 match is unsafe to copy from.
    """
    matches: list[str] = []
    for m in mounts:
        name = m.get("Name")
        if m.get("Destination") == destination and m.get("Type") == "volume" and isinstance(name, str) and name:
            matches.append(name)
    return matches[0] if len(matches) == 1 else None


def _plan_volume_migration(project_name: str) -> list[VolumeMigrationStep] | None:
    """Resolve every old anonymous volume this migration needs, or None if
    any single one can't be pinned down unambiguously.

    ClickHouse and ZooKeeper state must move together — a replicated table
    with only one side restored fails with "replica already exists" — so any
    ambiguity anywhere aborts the whole plan rather than migrating one
    service and not the other. This function is read-only (no stop, no
    copy): the caller only commits to touching anything once the full plan
    resolves cleanly.
    """
    containers: dict[str, str] = {}
    for service, _destination, _suffix, _label in _VOLUME_MIGRATIONS:
        if service in containers:
            continue
        container_id = _find_service_container(project_name, service)
        if container_id is None:
            return None
        containers[service] = container_id

    mounts_by_container: dict[str, list[dict[str, object]] | None] = {}
    plan: list[VolumeMigrationStep] = []
    for service, destination, suffix, label in _VOLUME_MIGRATIONS:
        container_id = containers[service]
        if container_id not in mounts_by_container:
            mounts_by_container[container_id] = _container_mounts(container_id)
        mounts = mounts_by_container[container_id]
        if mounts is None:
            return None
        source_volume = _find_volume_mount(mounts, destination)
        if source_volume is None:
            return None
        dest_volume = f"{project_name}_{suffix}"
        if source_volume == dest_volume:
            # Already on the named volume: a retry after a partial migration must not
            # mount the same volume as both /from and /to, or the copy's `rm -rf /to/*`
            # would destroy the data it's supposed to be saving.
            return None
        plan.append(
            VolumeMigrationStep(
                container_id=container_id,
                source_volume=source_volume,
                dest_volume=dest_volume,
                volume_suffix=suffix,
                label=label,
            )
        )
    return plan


def _create_dest_volume(project_name: str, step: VolumeMigrationStep) -> bool:
    """Pre-create the destination with the labels compose stamps on its own
    volumes. Left to `docker run -v`'s auto-create, the volume has none, so
    compose warns it "was not created by Docker Compose" on every later `up`.
    """
    return _run_ok(
        [
            "docker",
            "volume",
            "create",
            "--label",
            f"com.docker.compose.project={project_name}",
            "--label",
            f"com.docker.compose.volume={step.volume_suffix}",
            step.dest_volume,
        ],
        timeout=15,
    )


def _copy_volume(source_volume: str, dest_volume: str) -> bool:
    """Copy `source_volume` into `dest_volume` via a throwaway alpine
    container. The command asserts the destination ended up non-empty —
    `cp -a` can exit 0 on a no-op copy just as easily as a real one, so a
    clean exit code alone doesn't prove data landed.
    """
    container = f"hogli-migrate-volumes-{os.getpid()}"
    ok = _run_ok(
        [
            "docker",
            "run",
            "--rm",
            "--name",
            container,
            "-v",
            f"{source_volume}:/from:ro",
            "-v",
            f"{dest_volume}:/to",
            "alpine",
            "sh",
            "-c",
            'rm -rf /to/* && cp -a /from/. /to/ && [ -n "$(ls -A /to)" ]',
        ],
        timeout=900,
    )
    if not ok:
        # A subprocess timeout kills the docker client, not the container it launched —
        # without removing it explicitly, the container keeps holding the destination
        # volume, so a later `docker volume rm -f` fails with "volume is in use" and
        # rollback silently leaves a torn copy behind.
        _run_output(["docker", "rm", "-f", container], timeout=30)
    return ok


def _remove_volumes(volume_names: Iterable[str]) -> None:
    names = list(volume_names)
    if names:
        _run_output(["docker", "volume", "rm", "-f", *names], timeout=15)


def _restart_containers(container_ids: Iterable[str]) -> None:
    ids = list(container_ids)
    if ids:
        _run_output(["docker", "start", *ids], timeout=30)


# ClickHouse needs time to flush a multi-GB dataset on shutdown; docker's 10s
# default SIGKILLs it mid-flush, so every developer's first start after the
# migration pays for crash recovery. The subprocess timeout is derived from this
# so raising the grace period can't leave the docker client killed before the
# container it's waiting on.
_STOP_GRACE_SECONDS = 60


def _execute_volume_migration(plan: Sequence[VolumeMigrationStep], project_name: str) -> bool:
    """Stop the old containers, copy every planned volume, and verify each
    one. A live `cp -a` against an actively-written ClickHouse/ZooKeeper data
    dir can read a torn snapshot, so the containers are stopped first — the
    same "stop the stack, then copy" order the manual salvage doc already
    tells developers to follow. Any failure, including an interrupt, rolls
    back: remove whatever new named volumes were already created and restart
    whatever was stopped, so `docker compose up` sees today's fallback
    situation (no named volumes yet) rather than a mix of migrated and
    un-migrated state.
    """
    container_ids = sorted({step.container_id for step in plan})
    if not _run_ok(
        ["docker", "stop", "-t", str(_STOP_GRACE_SECONDS), *container_ids],
        timeout=_STOP_GRACE_SECONDS + 30,
    ):
        # `docker stop` on multiple containers can partially succeed (e.g. one
        # already vanished) and still exit non-zero overall — restart whatever
        # did stop rather than leaving a working dev stack unexpectedly down.
        _restart_containers(container_ids)
        return False

    migrated: list[str] = []
    for step in plan:
        click.echo(f"   Migrating {step.label}…")
        try:
            copied = _create_dest_volume(project_name, step) and _copy_volume(step.source_volume, step.dest_volume)
        except BaseException:
            # Ctrl-C during a multi-GB copy must not leave a torn destination volume and
            # a stopped stack behind for the next run to mistake for a completed migration.
            _remove_volumes([*migrated, step.dest_volume])
            _restart_containers(container_ids)
            raise
        if not copied:
            click.echo(f"   ⚠️  {step.label} migration failed, rolling back…")
            # `docker run -v <dest>:/to ...` auto-creates the destination volume
            # before the container's command runs, so a failed (or partially
            # completed, e.g. disk-full mid-copy) attempt still leaves step's own
            # volume behind — remove it too, not just the ones that fully
            # succeeded, or a torn copy can survive rollback and later get
            # mistaken for a completed migration by the idempotency check.
            _remove_volumes([*migrated, step.dest_volume])
            _restart_containers(container_ids)
            return False
        migrated.append(step.dest_volume)
    return True


def _print_volume_reset_warning() -> None:
    click.echo("⚠️  Switching ClickHouse/ZooKeeper to named docker volumes. This first start")
    click.echo("   recreates them empty, so local ClickHouse data resets once (happens once")
    click.echo("   per machine). Run 'hogli migrations:run' after, or 'hogli dev:reset' for a")
    click.echo("   full wipe plus demo data. See 'Local ClickHouse suddenly empty' in")
    click.echo("   docs/published/handbook/engineering/developing-locally.md to salvage old data.")


_MIGRATION_LOCK_DIR = Path(tempfile.gettempdir())


@click.command(
    name="doctor:migrate-volumes",
    help="Auto-migrate ClickHouse/ZooKeeper data to the new named docker volumes",
)
def doctor_migrate_volumes() -> None:
    """One-time migration for the named-volume switch in docker-compose.dev.yml.

    ClickHouse and ZooKeeper moved from anonymous to named volumes so that
    recreating a container no longer wipes ZooKeeper's replica-registration
    state. The very first `docker compose up` after that switch would
    otherwise create the named volumes empty. This salvages the prior
    anonymous volumes into them automatically whenever the old→new mapping
    is unambiguous, and falls back to the same manual-salvage guidance as
    before when it isn't. Must run before `docker compose up` (see
    bin/start) — once that recreates the containers, the old anonymous
    volumes are no longer discoverable from their mounts. Fail-open, like
    doctor:ports: never blocks `bin/start`.
    """
    if shutil.which("docker") is None:
        return

    project_name = _compose_project_name()
    # `bin/start`'s own lock file is per-worktree, but every worktree shares this
    # compose project — without this, two worktrees starting at once could both plan
    # a migration for the same destination volumes, and one's failure rollback would
    # delete data the other just copied. Blocks rather than skips, so the second
    # worktree waits out the first's migration instead of racing it; the OS releases
    # the lock automatically if the holding process dies, so a crash can't wedge it.
    lock_path = _MIGRATION_LOCK_DIR / f"hogli-migrate-volumes-{project_name}.lock"
    try:
        # The path is predictable and, on Linux, sits in world-writable /tmp. Opening it
        # with "w" would follow a symlink planted there by another local user and truncate
        # whatever it points at. O_NOFOLLOW refuses the symlink outright, and omitting
        # O_TRUNC means there's nothing to destroy either way — the file is only ever a
        # flock handle, never written to.
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            _do_migrate_volumes(project_name)
    except OSError:
        return  # couldn't lock (e.g. interrupted, or a symlink squatting the path) — fail-open


def _do_migrate_volumes(project_name: str) -> None:
    # `docker volume inspect` exits non-zero unless *every* named volume exists, so a
    # migration interrupted partway through is retried instead of mistaken as finished.
    dest_volumes = [f"{project_name}_{suffix}" for _service, _dest, suffix, _label in _VOLUME_MIGRATIONS]
    if _run_output(["docker", "volume", "inspect", *dest_volumes]) is not None:
        return  # already migrated (or a fresh named-volume install) — nothing to do

    if not _matching_containers(project_name, "clickhouse"):
        # No clickhouse container left to salvage from — either a fresh clone, or a
        # stack that was stopped with `docker compose down` (which keeps volumes but
        # removes containers). Only warn in the latter case; a fresh clone has nothing
        # to lose and shouldn't see a reset notice.
        if _has_prior_install(project_name):
            _print_volume_reset_warning()
        return

    plan = _plan_volume_migration(project_name)
    if plan is not None and _execute_volume_migration(plan, project_name):
        click.echo("✅ Migrated ClickHouse/ZooKeeper data to the new named docker volumes automatically.")
        click.echo("   ClickHouse and ZooKeeper are stopped; run 'hogli start' to bring them back up.")
        return

    _print_volume_reset_warning()


# ---------------------------------------------------------------------------
# doctor — unified health check
# ---------------------------------------------------------------------------


class CheckStatus(enum.Enum):
    OK = "ok"
    WARNING = "warning"
    ERROR = "error"


@dataclass
class CheckResult:
    name: str
    status: CheckStatus
    summary: str
    remediation: str | None = None


_DISK_WARNING_THRESHOLD = 1024 * 1024 * 1024  # 1 GB


def _check_disk(repo_root: Path) -> CheckResult:
    """Fast disk usage probe for the doctor summary.

    Uses depth-limited globs (no ``**``) and early-exit size counting so the
    check completes in hundreds of milliseconds instead of seconds.  The
    detailed ``doctor:disk`` command still uses the full estimators.
    """
    budget = float(_DISK_WARNING_THRESHOLD)
    total = 0.0

    # Flox logs — already cheap (single-directory glob)
    flox_est = _estimate_flox_logs(repo_root)
    total += flox_est.total_size

    # collectstatic output — one known directory, capped so a huge tree exits early
    static_size, static_exceeded = _get_dir_size(repo_root / "staticfiles", cap=budget - total)
    total += static_size
    if static_exceeded:
        return CheckResult(
            name="Disk usage",
            status=CheckStatus.WARNING,
            summary=f">{_format_size(budget)} reclaimable",
            remediation="run `hogli doctor:disk`",
        )

    # Python caches — depth-limited instead of repo_root.glob("**/{pattern}")
    _SKIP_PARTS = {".git", "node_modules", ".venv", "venv"}
    seen: set[Path] = set()
    for pattern in PYTHON_CACHE_PATTERNS:
        for depth in ("*", "*/*", "*/*/*"):
            for cache_dir in repo_root.glob(f"{depth}/{pattern}"):
                if _SKIP_PARTS & set(cache_dir.parts):
                    continue
                try:
                    resolved = cache_dir.resolve()
                except (FileNotFoundError, PermissionError, RuntimeError):
                    continue
                if resolved in seen or not cache_dir.is_dir():
                    continue
                seen.add(resolved)
                size, exceeded = _get_dir_size(cache_dir, cap=budget - total)
                total += size
                if exceeded:
                    return CheckResult(
                        name="Disk usage",
                        status=CheckStatus.WARNING,
                        summary=f">{_format_size(budget)} reclaimable",
                        remediation="run `hogli doctor:disk`",
                    )

    # Node artifacts — patterns are mostly concrete paths; use capped sizing
    node_seen: set[Path] = set()
    for pattern in NODE_ARTIFACT_PATTERNS:
        for path in repo_root.glob(pattern):
            try:
                resolved = path.resolve()
            except (FileNotFoundError, PermissionError, RuntimeError):
                continue
            if resolved in node_seen:
                continue
            node_seen.add(resolved)
            if path.is_dir():
                size, exceeded = _get_dir_size(path, cap=budget - total)
                total += size
            else:
                try:
                    total += path.stat().st_size
                except (FileNotFoundError, PermissionError, OSError):
                    continue
            if total > budget:
                return CheckResult(
                    name="Disk usage",
                    status=CheckStatus.WARNING,
                    summary=f">{_format_size(budget)} reclaimable",
                    remediation="run `hogli doctor:disk`",
                )

    if total > 0:
        return CheckResult(
            name="Disk usage",
            status=CheckStatus.OK,
            summary=f"{_format_size(total)} reclaimable",
        )
    return CheckResult(name="Disk usage", status=CheckStatus.OK, summary="clean")


def _check_zombies(repo_root: Path) -> CheckResult:
    """Quick orphan process scan."""
    processes = _scan_posthog_processes(repo_root)
    orphans = [p for p in processes if p.is_orphan]
    if orphans:
        return CheckResult(
            name="Zombie processes",
            status=CheckStatus.WARNING,
            summary=f"{len(orphans)} orphaned",
            remediation="run `hogli doctor:zombies`",
        )
    return CheckResult(
        name="Zombie processes",
        status=CheckStatus.OK,
        summary="0 orphaned",
    )


# A blob:none clone writes a new promisor pack on each on-demand blob fetch.
# Pack lookup cost grows with the pack count, which makes `git fetch` and
# `git status` slow.
#
# Match Git's gc.autoPackLimit for geometric repacks; the legacy full repack
# rewrites large packs, so keep its existing higher threshold.
_GIT_PACK_WARNING_THRESHOLD = 50
_GIT_LEGACY_PACK_WARNING_THRESHOLD = 1000
_GIT_PACK_METRIC_CAP = 50_000

# `git maintenance run` reads an existing lock as "another run is in progress".
# It then exits 0 and prints nothing. A run killed by sleep or reboot leaves a lock
# behind, which disables every scheduled maintenance task until a person deletes it.
_GIT_MAINTENANCE_LOCK_STALE_SECONDS = 6 * 60 * 60


@dataclass(frozen=True)
class GitHealth:
    pack_count: int
    packs_capped: bool
    has_promisor: bool
    stale_lock: Path | None
    missing_commit_graph: bool


def _git_health(common_dir: Path, pack_cap: int) -> GitHealth:
    """Read git housekeeping state with a bounded amount of work.

    The scan stops counting packs past ``pack_cap``, so a neglected clone costs the
    same as a healthy one.
    """
    pack_dir = common_dir / "objects" / "pack"
    pack_count = 0
    has_promisor = False
    capped = False
    try:
        with os.scandir(pack_dir) as entries:
            for entry in entries:
                if entry.name.endswith(".pack"):
                    pack_count += 1
                    if pack_count > pack_cap:
                        capped = True
                        break
                elif not has_promisor and entry.name.endswith(".promisor"):
                    has_promisor = True
    except OSError:
        pass

    stale_lock = None
    lock_path = common_dir / "objects" / "maintenance.lock"
    try:
        age = time.time() - lock_path.stat().st_mtime
        if age > _GIT_MAINTENANCE_LOCK_STALE_SECONDS:
            stale_lock = lock_path
    except OSError:
        pass

    info_dir = common_dir / "objects" / "info"
    missing_commit_graph = (
        not (info_dir / "commit-graph").exists() and not (info_dir / "commit-graphs" / "commit-graph-chain").exists()
    )

    return GitHealth(
        pack_count=pack_count,
        packs_capped=capped,
        has_promisor=has_promisor,
        stale_lock=stale_lock,
        missing_commit_graph=missing_commit_graph,
    )


def _check_git_health(repo_root: Path) -> CheckResult:
    """Fast git housekeeping probe without Git object lookups."""
    common_dir = git_common_dir(repo_root)
    if common_dir is None:
        return CheckResult(name="Git housekeeping", status=CheckStatus.OK, summary="not a git checkout")

    threshold = _git_pack_warning_threshold(_supports_geometric_repack())
    health = _git_health(common_dir, threshold)
    packs_high = health.pack_count > threshold
    problems = []
    if health.stale_lock:
        problems.append("scheduled maintenance disabled by a stale lock")
    if packs_high:
        count = f"{health.pack_count}+" if health.packs_capped else str(health.pack_count)
        problems.append(f"{count} pack files")
    if health.missing_commit_graph:
        problems.append("no commit-graph")

    if problems:
        # The default path repacks in the background but never writes the graph, so
        # every case that involves a missing graph has to name the command that does.
        return CheckResult(
            name="Git housekeeping",
            status=CheckStatus.WARNING,
            summary=", ".join(problems),
            remediation="run `hogli doctor:git --fix`" if health.missing_commit_graph else "run `hogli doctor:git`",
        )
    return CheckResult(name="Git housekeeping", status=CheckStatus.OK, summary="clean")


def _check_docker() -> CheckResult:
    """Check whether the Docker daemon is reachable.

    Uses ``docker version`` instead of ``docker info`` — it only pings the
    daemon for its version string rather than fetching full system metadata,
    which is significantly faster (~200 ms vs ~1-3 s).
    """
    try:
        result = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            timeout=2,
        )
        if result.returncode == 0:
            return CheckResult(name="Docker", status=CheckStatus.OK, summary="daemon running")
        return CheckResult(
            name="Docker",
            status=CheckStatus.ERROR,
            summary="daemon not responding",
            remediation="start Docker Desktop or OrbStack",
        )
    except FileNotFoundError:
        return CheckResult(
            name="Docker",
            status=CheckStatus.ERROR,
            summary="not installed",
            remediation="install Docker Desktop or OrbStack",
        )
    except subprocess.TimeoutExpired:
        return CheckResult(
            name="Docker",
            status=CheckStatus.ERROR,
            summary="timed out",
            remediation="start Docker Desktop or OrbStack",
        )


def _check_migrations() -> CheckResult:
    """Check for unapplied Django migrations."""
    try:
        from hogli_commands.migrations import _compute_migration_diff

        diff = _compute_migration_diff()
        pending = len(diff.pending)
        orphaned = len(diff.orphaned)
        parts: list[str] = []
        if pending:
            parts.append(f"{pending} unapplied")
        if orphaned:
            parts.append(f"{orphaned} orphaned")
        if parts:
            return CheckResult(
                name="Migrations",
                status=CheckStatus.WARNING,
                summary=", ".join(parts),
                remediation="run `hogli migrations:sync`",
            )
        return CheckResult(name="Migrations", status=CheckStatus.OK, summary="in sync")
    except SystemExit:
        return CheckResult(
            name="Migrations",
            status=CheckStatus.ERROR,
            summary="could not connect to database",
            remediation="start the dev environment with `hogli start`",
        )
    except Exception as e:
        return CheckResult(
            name="Migrations",
            status=CheckStatus.ERROR,
            summary=str(e)[:60],
        )


def _check_ports() -> CheckResult:
    """Quick scan for a foreign stack holding a port the dev stack needs."""
    if shutil.which("docker") is None:
        return CheckResult(name="Port conflicts", status=CheckStatus.OK, summary="docker not installed")
    project_name = _compose_project_name()
    foreign = _foreign_holders(_scan_port_holders(), project_name)
    if foreign:
        return CheckResult(
            name="Port conflicts",
            status=CheckStatus.WARNING,
            summary=f"{len(foreign)} port(s) held by a foreign stack",
            remediation="run `hogli doctor:ports`",
        )
    return CheckResult(name="Port conflicts", status=CheckStatus.OK, summary="clear")


_STATUS_COLORS = {
    CheckStatus.OK: "green",
    CheckStatus.WARNING: "yellow",
    CheckStatus.ERROR: "red",
}

_STATUS_LABELS = {
    CheckStatus.OK: "OK",
    CheckStatus.WARNING: "WARNING",
    CheckStatus.ERROR: "ERROR",
}


def _print_check_result(result: CheckResult) -> None:
    """Print a single check result as a dotted status line."""
    label = _STATUS_LABELS[result.status]
    color = _STATUS_COLORS[result.status]
    name_padded = f"  {result.name} ".ljust(28, ".")
    status_text = click.style(f" {label}", fg=color, bold=True)
    click.echo(f"{name_padded}{status_text} ({result.summary})")
    if result.remediation:
        click.echo(f"{'':>30}{result.remediation}")


def _run_checks(repo_root: Path) -> list[CheckResult]:
    """Run all health checks concurrently and return results in declared order."""
    checks: list[Callable[[], CheckResult]] = [
        lambda: _check_disk(repo_root),
        lambda: _check_zombies(repo_root),
        lambda: _check_git_health(repo_root),
        _check_docker,
        _check_migrations,
        _check_ports,
    ]

    # Each check is I/O-bound and independent, so fan them out across threads.
    results: list[CheckResult | None] = [None] * len(checks)
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        future_to_idx = {pool.submit(fn): i for i, fn in enumerate(checks)}
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                results[idx] = future.result()
            except Exception as e:
                results[idx] = CheckResult(
                    name=f"Check {idx + 1}",
                    status=CheckStatus.ERROR,
                    summary=f"Check failed with error: {str(e)}",
                )

    return [r for r in results if r is not None]


# pgrep compiles this as a POSIX extended regular expression, which has no lazy
# quantifiers, so it must stay portable. Keep it loose on purpose: it is a cheap
# prefilter over the process table, and _process_belongs_to_repo decides. Encoding
# repository identity in the pattern is what made earlier versions wrong, because
# `git` takes global options before the subcommand and paths may contain spaces.
_GIT_HOUSEKEEPING_PGREP_PATTERN = r"git .*(gc|repack|maintenance|pack-objects)"


def _names_path(haystack: str, path: str) -> bool:
    """Whether text names a path, and not a sibling that merely starts the same way.

    A plain substring test reads `/work/posthog-copy` as `/work/posthog`, and a
    trailing boundary alone still reads `/tmp/work/posthog` as `/work/posthog`.
    An option value such as `--git-dir=<path>` puts an equals sign before the path.
    """
    return re.search(r"(?<![^\s='\"])" + re.escape(path) + r"(?=$|[\s/'\"])", haystack) is not None


def _is_within(candidate: Path, root: Path) -> bool:
    """Path containment by component, so `posthog-copy` is not inside `posthog`."""
    return candidate == root or candidate.is_relative_to(root)


def _process_cwd(pid: str) -> Path | None:
    """The working directory of another process, or None when it cannot be read.

    Linux exposes it directly. macOS needs lsof, which is not guaranteed to exist.
    """
    try:
        return Path(f"/proc/{pid}/cwd").resolve(strict=True)
    except OSError:
        pass
    if not shutil.which("lsof"):
        return None
    try:
        out = subprocess.run(
            ["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return next((Path(line[1:]) for line in out.splitlines() if line.startswith("n")), None)


def _common_dir_of(cwd: Path) -> Path | None:
    """The object store a directory belongs to, which is shared across linked worktrees."""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        return (cwd / result.stdout.strip()).resolve(strict=True)
    except OSError:
        return None


def _process_belongs_to_repo(pid: str, repo: str, common_dir: Path) -> bool:
    """Whether one git process works on this object store.

    Comparing object stores rather than paths catches a sibling linked worktree, which
    shares the store without naming the owning checkout anywhere.
    """
    try:
        cmdline = subprocess.run(["ps", "-p", pid, "-o", "command="], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True  # Cannot tell, so claim it and do nothing.
    if _names_path(cmdline.stdout, repo) or _names_path(cmdline.stdout, str(common_dir)):
        return True
    cwd = _process_cwd(pid)
    if cwd is None:
        # An unreadable working directory must not disable the repair. Every
        # invocation this code starts names the path, so an unknown one is not ours.
        return False
    return _is_within(cwd, Path(repo)) or _common_dir_of(cwd) == common_dir


def _git_housekeeping_running(main_worktree: Path, common_dir: Path) -> bool:
    """True while git already packs this repository.

    The pattern alone is machine wide, so an unrelated checkout running `git gc` would
    otherwise make this repository look busy, and the repair would skip itself.
    """
    try:
        result = subprocess.run(
            ["pgrep", "-f", _GIT_HOUSEKEEPING_PGREP_PATTERN],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return True  # Cannot tell, so assume yes and do nothing.
    if result.returncode > 1:
        # pgrep exits 1 for no match and 2 or more for its own errors, such as a
        # pattern its regex engine rejects. Reading that as "nothing is running"
        # silently disables the guard, so say so instead.
        click.secho(f"Could not scan for running git processes: {result.stderr.strip()}", fg="yellow", err=True)
        return True
    if result.returncode != 0:
        return False
    repo = str(main_worktree)
    return any(_process_belongs_to_repo(pid, repo, common_dir) for pid in result.stdout.split())


def _git_main_worktree(repo_root: Path, common_dir: Path) -> Path:
    """The checkout that owns the object store, which is what maintenance registers.

    Preferring the owner over ``repo_root`` keeps a machine with many linked worktrees
    from registering each one against the same object store. A separate git directory
    (``git init --separate-git-dir``) has no work tree above it, so fall back.
    """
    return common_dir.parent if common_dir.name == ".git" else repo_root


def _git_maintenance_registered(main_worktree: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "config", "--global", "--get-all", "maintenance.repo"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return True  # Cannot tell, so do not touch the user's global config.
    registered = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    return str(main_worktree) in registered or str(main_worktree.resolve()) in registered


def _git_version() -> str | None:
    version = re.match(r"git version (\d+\.\d+(?:\.\d+)?)", _run_output(["git", "--version"]) or "")
    return version[1] if version else None


def _supports_geometric_repack() -> bool:
    version = _git_version()
    return version is not None and tuple(map(int, version.split(".")[:2])) >= (2, 53)


def _git_pack_warning_threshold(geometric: bool) -> int:
    return _GIT_PACK_WARNING_THRESHOLD if geometric else _GIT_LEGACY_PACK_WARNING_THRESHOLD


def _configure_partial_clone_maintenance(main_worktree: Path, common_dir: Path) -> bool:
    """Returns True when it changed a setting. Exits when it cannot, so that maintenance is not registered with the tasks on."""
    # Auto-maintenance ignores promisor packs; scheduled geometric maintenance
    # can perform a full repack even when no new packs exist.
    config = ["git", "-C", str(main_worktree), "config", "--local"]
    acted = False
    # `hogli start` and the watcher can run this at the same time, and git refuses
    # a config write while another process holds `config.lock`.
    with (common_dir / "hogli-config.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for key in (
            "maintenance.gc.enabled",
            "maintenance.incremental-repack.enabled",
            "maintenance.geometric-repack.enabled",
        ):
            if _run_output([*config, "--type=bool", "--get", key]) == "false":
                continue
            if not _run_ok([*config, key, "false"]):
                click.secho(f"Could not set {key} to false. Run `git config {key} false` yourself.", fg="red", err=True)
                raise SystemExit(1)
            click.echo(f"Set {key} to false.")
            acted = True
    return acted


def _git_repack_lock(common_dir: Path) -> IO[str] | None:
    lock = (common_dir / "hogli-repack.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def _spawn_background_repack(
    main_worktree: Path, common_dir: Path, *, geometric: bool
) -> subprocess.Popen[bytes] | None:
    """Start the repack detached, at background priority.

    A repack takes minutes, and startup must not wait for it.
    """
    args = ["repack", "-d", "-l", "--geometric=2", "--write-midx"] if geometric else _GIT_REPACK_ARGS
    cmd = ["git", "-C", str(main_worktree), *args]
    # taskpolicy -b puts the repack in the background QoS band, which throttles its
    # IO as well as its CPU. Without it the repack competes with the dev stack.
    if shutil.which("taskpolicy"):
        cmd = ["taskpolicy", "-b", *cmd]
    else:
        cmd = ["nice", "-n", "19", *cmd]
    lock = _git_repack_lock(common_dir)
    if lock is None:
        return None
    with lock, (common_dir / "hogli-repack.log").open("a") as log:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            start_new_session=True,
            pass_fds=(lock.fileno(),),
        )


def _run_git(main_worktree: Path, args: list[str], label: str) -> bool:
    """Run one git repair step and report a failure.

    git writes its own diagnostics to stderr, so this adds only the step name.
    """
    result = subprocess.run(["git", "-C", str(main_worktree), *args], check=False)
    if result.returncode != 0:
        click.secho(f"{label} failed with exit code {result.returncode}.", fg="red", err=True)
        return False
    return True


def _write_commit_graph(main_worktree: Path) -> bool:
    """Fetch missing commits again, then write the graph.

    `commit-graph write --reachable` stops at the first commit it cannot read, and a
    partial clone does not lazy-fetch during that walk, so one absent commit leaves
    the repo with no commit-graph at all.
    """
    # An existing commit-graph can still list a deleted commit, and rev-list then
    # reads the commit from the graph and does not report it.
    missing = subprocess.run(
        ["git", "-C", str(main_worktree), "-c", "core.commitGraph=false", "rev-list", "--all", "--missing=print"],
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        check=False,
    )
    oids = [line[1:] for line in missing.stdout.splitlines() if line.startswith("?")]
    if oids:
        click.echo(f"  fetching {len(oids)} missing commits...")
        # A normal fetch does not send an ancestor of a commit the repo already has.
        # A lazy fetch can refuse a commit that the commit-graph lists, and a full clone
        # has no lazy fetch. --refetch skips negotiation and gets all of them in one pack.
        # After --refetch, git forces an auto gc and incremental-repack, which are the
        # repacks that lose commits.
        refetch = [
            "-c",
            "core.commitGraph=false",
            "fetch",
            "--refetch",
            "--no-auto-maintenance",
            "--no-write-fetch-head",
            _promisor_remote(main_worktree) or "origin",
            *oids,
        ]
        if not _run_git(main_worktree, refetch, "refetch of missing commits"):
            return False
    click.echo("  writing commit-graph...")
    return _run_git(
        main_worktree, ["commit-graph", "write", "--reachable", "--split", "--no-progress"], "commit-graph write"
    )


@click.command(
    name="doctor:git",
    help="Keep git housekeeping healthy so fetch and status stay fast",
)
@click.option("--fix", is_flag=True, help="Repack in the foreground and wait for it, instead of in the background")
@click.option("--wait", is_flag=True, hidden=True)
def doctor_git(fix: bool, wait: bool) -> None:
    """Repair git housekeeping, and run the slow part in the background.

    This runs on startup, so each step is instant or detached.
    ``--fix`` runs the repack in the foreground instead.
    """
    common_dir = git_common_dir(REPO_ROOT)
    if common_dir is None:
        click.echo("Not a git checkout, nothing to check.")
        return

    main_worktree = _git_main_worktree(REPO_ROOT, common_dir)
    geometric = _supports_geometric_repack()
    threshold = _git_pack_warning_threshold(geometric)
    health = _git_health(common_dir, threshold)
    packs_high = health.pack_count > threshold
    # Run the process scan only when a result depends on it.
    # --fix writes the same files scheduled maintenance does, so it needs the scan too.
    needs_scan = bool(health.stale_lock) or packs_high or fix
    busy = _git_housekeeping_running(main_worktree, common_dir) if needs_scan else False
    acted = False

    if health.stale_lock and not busy:
        try:
            health.stale_lock.unlink()
            click.secho("Removed a stale git maintenance lock.", fg="yellow")
            click.echo("Scheduled git maintenance was disabled for as long as it was there.")
            acted = True
        except FileNotFoundError:
            pass  # Another process removed it first.
        except OSError as e:
            # Reporting clean here would hide a lock that still disables every
            # scheduled task, which is the failure this check exists to remove.
            click.secho(f"Could not remove the stale git maintenance lock: {e}", fg="red", err=True)
            click.echo(f"Scheduled git maintenance stays disabled until {health.stale_lock} is gone.")
            acted = True

    if _is_partial_clone(main_worktree) and _configure_partial_clone_maintenance(main_worktree, common_dir):
        acted = True

    # A fresh clone has no registration, so none of git's own scheduled tasks run
    # and it never gets a commit-graph.
    if not _git_maintenance_registered(main_worktree):
        if _run_ok(["git", "-C", str(main_worktree), "maintenance", "start"], timeout=30):
            click.secho("Registered this repo for scheduled git maintenance.", fg="yellow")
            acted = True
        else:
            click.echo("Could not register scheduled git maintenance. Run `git maintenance start` yourself.")

    count = f"{health.pack_count}+" if health.packs_capped else str(health.pack_count)

    if fix:
        lock = None if busy else _git_repack_lock(common_dir)
        if lock is None:
            click.echo("Git is already packing this repository. Try again when it finishes.")
            return
        with lock:
            # A missing commit can prevent repacking, so restore the graph first.
            ok = _write_commit_graph(main_worktree)
            if ok and packs_high:
                click.echo(f"{count} pack files. Repacking in the foreground, which takes minutes.")
                ok = _run_git(main_worktree, _GIT_REPACK_ARGS, "repack")
            if ok and health.pack_count:
                ok = _run_git(main_worktree, ["multi-pack-index", "write", "--no-progress"], "multi-pack-index write")
        if not ok:
            click.secho("Repair stopped. The repository still needs work.", fg="red", err=True)
            raise SystemExit(1)
        click.secho("Done.", fg="green")
        hints.record_check_run("doctor:git")
        return

    if packs_high:
        before = _git_health(common_dir, _GIT_PACK_METRIC_CAP) if wait and telemetry.is_active() else health
        telemetry.add_command_properties(
            git_pack_count_before=before.pack_count,
            git_pack_count_before_capped=before.packs_capped,
            git_pack_threshold=threshold,
            git_repack_mode="geometric" if geometric else "full",
        )
        started = time.monotonic()
        process = None if busy else _spawn_background_repack(main_worktree, common_dir, geometric=geometric)
        if process is None:
            telemetry.add_command_properties(git_repack_outcome="busy")
            click.echo(f"{count} pack files. Git is already packing in the background.")
        else:
            click.secho(f"{count} pack files. Repacking in the background.", fg="yellow")
            if health.has_promisor:
                click.echo("This is a partial clone, so every on-demand blob fetch adds another pack.")
            click.echo("It runs at background priority and takes minutes. Carry on working.")
            if wait:
                status = process.wait()
                after = _git_health(common_dir, _GIT_PACK_METRIC_CAP)
                telemetry.add_command_properties(
                    git_repack_outcome="succeeded" if status == 0 else "failed",
                    git_repack_duration_seconds=round(time.monotonic() - started, 2),
                    git_pack_count_after=after.pack_count,
                    git_pack_count_after_capped=after.packs_capped,
                )
                if status != 0:
                    raise SystemExit(1)
            else:
                telemetry.add_command_properties(git_repack_outcome="queued")
    elif not acted:
        click.echo(f"Git housekeeping is clean ({count} pack files).")

    hints.record_check_run("doctor:git")


@click.command(name="doctor", help="Quick health check for your dev environment")
def doctor() -> None:
    """Run non-destructive checks and print a status summary."""
    click.echo("\nhogli doctor\n")

    results = _run_checks(REPO_ROOT)

    for result in results:
        _print_check_result(result)

    click.echo()

    warnings = sum(1 for r in results if r.status == CheckStatus.WARNING)
    errors = sum(1 for r in results if r.status == CheckStatus.ERROR)
    if warnings == 0 and errors == 0:
        click.secho("  All checks passed.", fg="green")
    else:
        parts: list[str] = []
        if errors:
            parts.append(f"{errors} error(s)")
        if warnings:
            parts.append(f"{warnings} warning(s)")
        click.secho(f"  {', '.join(parts)} found.", fg="yellow")

    click.echo()

    hints.record_check_run("doctor")


# ---------------------------------------------------------------------------
# doctor:report — paste-ready diagnostics dump for devex triage
# ---------------------------------------------------------------------------


def _run_output(cmd: Sequence[str], timeout: float = 5.0) -> str | None:
    """Run a command and return its trimmed stdout, or None on any failure."""
    try:
        result = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, check=False)
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _run_ok(cmd: Sequence[str], timeout: float = 5.0) -> bool:
    """Run a command and report whether it exited zero.

    Unlike `_run_output`, success doesn't depend on stdout being non-empty —
    for commands whose exit code alone carries the result (e.g. a shell
    script with no output on success), treating empty stdout as failure
    would misreport a clean run. On failure, echoes captured stderr so a
    docker-level error (permission denied, disk full, daemon hiccup) isn't
    silently lost before the caller falls back to the generic warning.
    """
    try:
        result = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, check=False)
    except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        click.echo(f"   ⚠️  {cmd[0]}: {exc}")
        return False
    if result.returncode != 0 and result.stderr.strip():
        click.echo(f"   ⚠️  {result.stderr.strip()}")
    return result.returncode == 0


def _format_kv_block(pairs: Sequence[tuple[str, str]]) -> list[str]:
    """Render label/value pairs as left-aligned ``label  value`` lines."""
    width = max((len(label) for label, _ in pairs), default=0)
    return [f"{label.ljust(width)}  {value}" for label, value in pairs]


def _system_info() -> list[tuple[str, str]]:
    """Collect OS, shell, and terminal context (terminal matters for TUI bugs)."""
    if platform.system() == "Darwin":
        mac_ver = platform.mac_ver()[0]
        os_desc = f"macOS {mac_ver} (Darwin {platform.release()})" if mac_ver else f"Darwin {platform.release()}"
    else:
        os_desc = platform.platform()
    return [
        ("os", os_desc),
        ("arch", platform.machine()),
        ("shell", os.environ.get("SHELL", "unknown")),
        ("term", os.environ.get("TERM", "unset")),
        ("term_program", os.environ.get("TERM_PROGRAM", "unset")),
        ("locale", os.environ.get("LANG", "unset")),
    ]


def _repo_info(repo_root: Path) -> list[tuple[str, str]]:
    """Collect git branch, HEAD, and working-tree dirtiness."""
    repo_str = str(repo_root)
    git = ["git", "-C", repo_str]
    branch = _run_output([*git, "rev-parse", "--abbrev-ref", "HEAD"]) or "unknown"
    commit = _run_output([*git, "log", "-1", "--format=%h %s"]) or "unknown"
    status = _run_output([*git, "status", "--porcelain"])
    dirty_count = len(status.splitlines()) if status else 0

    pairs = [
        ("path", repo_str),
        ("branch", branch),
        ("commit", commit),
        ("dirty", "clean" if dirty_count == 0 else f"{dirty_count} uncommitted file(s)"),
    ]
    if ".claude/worktrees/" in repo_str:
        pairs.append(("worktree", "yes"))
    return pairs


def _normalize_arch(value: str) -> str:
    """Map the many spellings of an architecture to a canonical token."""
    v = value.lower()
    if v in {"arm64", "aarch64"}:
        return "arm64"
    if v in {"x86_64", "x86-64", "amd64"}:
        return "x86_64"
    return v


def _binary_arches(path: str) -> set[str]:
    """Best-effort set of architectures a binary contains, via ``file``.

    Empty when ``file`` is unavailable or the arch is indeterminate — callers
    must treat empty as "unknown", not "mismatch", to avoid false alarms.
    """
    out = _run_output(["file", "-b", path])
    if not out:
        return set()
    lowered = out.lower()
    return {_normalize_arch(token) for token in ("arm64", "aarch64", "x86_64", "x86-64", "amd64") if token in lowered}


def _phrocs_info() -> tuple[str, str]:
    """Diagnose phrocs, which powers the ``hogli start`` TUI.

    A blank ``hogli start`` screen most often traces back to phrocs being
    missing, present-but-unrunnable, or built for the wrong architecture
    (e.g. an x86_64 binary under Rosetta on Apple Silicon), so surface all
    three explicitly rather than just the version.
    """
    path = shutil.which("phrocs")
    if not path:
        return ("phrocs", "MISSING — `hogli start` TUI needs it (see tools/phrocs/install.sh)")

    version = _run_output([path, "--version"]) or "installed (--version failed — binary may be broken)"

    arches = _binary_arches(path)
    host = _normalize_arch(platform.machine())
    arch_label = f" [{'/'.join(sorted(arches))}]" if arches else ""
    mismatch = f" — ARCH MISMATCH vs host {host}; likely blank-TUI cause" if arches and host not in arches else ""

    return ("phrocs", f"{version}{arch_label} ({path}){mismatch}")


def _toolchain_info(repo_root: Path) -> list[tuple[str, str]]:
    """Collect runtime/toolchain versions relevant to running the dev stack."""
    pairs: list[tuple[str, str]] = [("python", f"{platform.python_version()} ({sys.executable})")]

    node = _run_output(["node", "--version"])
    if node:
        nvmrc = repo_root / ".nvmrc"
        expected = nvmrc.read_text().strip() if nvmrc.exists() else ""
        suffix = ""
        if expected:
            actual_major = node.lstrip("v").split(".")[0]
            expected_major = expected.lstrip("v").split(".")[0]
            suffix = " (.nvmrc ok)" if actual_major == expected_major else f" (.nvmrc wants {expected})"
        pairs.append(("node", f"{node}{suffix}"))
    else:
        pairs.append(("node", "not found"))

    pairs.append(("pnpm", _run_output(["pnpm", "--version"]) or "not found"))

    flox_ver = _run_output(["flox", "--version"])
    if os.environ.get("FLOX_ENV_DESCRIPTION") or os.environ.get("FLOX_ENV"):
        pairs.append(("flox", f"active — {flox_ver}" if flox_ver else "active"))
    elif flox_ver:
        pairs.append(("flox", f"not active ({flox_ver} on PATH)"))
    else:
        pairs.append(("flox", "not on PATH"))

    docker_ver = _run_output(["docker", "version", "--format", "{{.Server.Version}}"], timeout=3.0)
    pairs.append(("docker", f"{docker_ver} (daemon running)" if docker_ver else "daemon not responding"))

    pairs.append(_phrocs_info())

    return pairs


def _checks_info(repo_root: Path) -> list[tuple[str, str]]:
    """Run the doctor health checks and flatten them into label/value pairs."""
    pairs: list[tuple[str, str]] = []
    for result in _run_checks(repo_root):
        value = f"{_STATUS_LABELS[result.status]} ({result.summary})"
        if result.remediation:
            value += f" → {result.remediation}"
        pairs.append((result.name.lower().replace(" ", "_"), value))
    return pairs


def _generated_config_path(repo_root: Path) -> Path:
    """Resolve the generated mprocs config phrocs renders, read-only.

    Mirrors ``hogli``'s lookup (the ``HOGLI_MPROCS_PATH`` override, else
    ``.posthog/.generated/mprocs.yaml`` at the repo root) without the worktree
    symlink-creating fallback — a diagnostic must not mutate the workspace.
    """
    override = os.environ.get("HOGLI_MPROCS_PATH")
    if override:
        return Path(override)
    return repo_root / ".posthog" / ".generated" / "mprocs.yaml"


def _phrocs_socket_path(repo_root: Path) -> Path:
    """Replicate phrocs' per-workspace IPC socket path (ipc.SocketPathFor):
    ``/tmp/phrocs-<first 4 bytes of sha256(real absolute cwd)>.sock``.
    """
    real = os.path.realpath(repo_root)
    digest = hashlib.sha256(real.encode()).digest()[:4].hex()
    return Path(f"/tmp/phrocs-{digest}.sock")


def _config_procs(config: Path) -> str:
    """Summarize a generated mprocs config's proc set; a parse failure is itself
    the diagnosis, since phrocs can't render an unparseable config."""
    try:
        data = yaml.safe_load(config.read_text())
    except (OSError, yaml.YAMLError) as exc:
        return f"unparseable: {str(exc)[:60]}"
    procs = data.get("procs") if isinstance(data, dict) else None
    if not isinstance(procs, dict):
        return "no procs"
    return f"{len(procs)} procs"


def _tail(path: Path, lines: int) -> list[str]:
    """Last ``lines`` lines of a text file, or [] if it can't be read."""
    try:
        content = path.read_text(errors="replace")
    except OSError:
        return []
    return content.splitlines()[-lines:]


def _iso_mtime(path: Path) -> str:
    # Diagnostics run when the env misbehaves, so the file can vanish between an
    # exists() check and this stat() — degrade instead of sinking the report.
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return "unavailable"


def _phrocs_runtime_pairs(repo_root: Path) -> list[tuple[str, str]]:
    """phrocs/start runtime state — the layer past the binary that explains a
    blank or broken ``hogli start`` TUI: the generated config phrocs renders,
    its IPC socket, and the terminal it draws into.
    """
    config = _generated_config_path(repo_root)
    pairs: list[tuple[str, str]] = []

    if config.exists():
        pairs.append(("generated_config", f"{config} ({_config_procs(config)}, {_iso_mtime(config)})"))
    else:
        pairs.append(("generated_config", f"MISSING ({config}) — run `hogli dev:generate`"))

    log = config.parent / "logs" / "phrocs.log"
    pairs.append(("phrocs_log", f"{log} ({_iso_mtime(log)})" if log.exists() else f"absent ({log})"))

    socket = _phrocs_socket_path(repo_root)
    pairs.append(
        ("ipc_socket", f"present ({socket}) — stale if no phrocs running" if socket.exists() else f"none ({socket})")
    )

    pairs.append(("stdout_tty", "yes" if sys.stdout.isatty() else "no — phrocs opens /dev/tty as a fallback"))
    try:
        size = os.get_terminal_size()
        pairs.append(("terminal_size", f"{size.columns}x{size.lines}"))
    except OSError:
        pairs.append(("terminal_size", "unavailable (no controlling terminal)"))

    return pairs


def _phrocs_runtime_block(repo_root: Path) -> list[str]:
    """The full verbose ``phrocs runtime`` section body: state pairs plus a tail
    of phrocs' own log (the highest-signal evidence when it started then died)."""
    block = _format_kv_block(_phrocs_runtime_pairs(repo_root))
    tail = _tail(_generated_config_path(repo_root).parent / "logs" / "phrocs.log", 15)
    if tail:
        block.append("")
        block.append("phrocs.log (last 15 lines):")
        block.extend(f"  {line}" for line in tail)
    return block


class _ManifestLike(Protocol):
    """The slice of ``hogli.manifest.Manifest`` the import probe relies on."""

    config: dict

    def get_all_commands(self) -> list[str]: ...

    def get_command_config(self, command_name: str) -> dict | None: ...


def _collect_import_targets(manifest: _ManifestLike) -> list[tuple[str, str, str | None]]:
    """Enumerate ``(label, module_path, attr)`` for every importable command + boot module.

    ``attr`` is the click command symbol for ``click:`` entries, or ``None`` for
    boot modules (which we only need to import, not resolve an attribute on).
    Command discovery and the metadata/config skip rules are delegated to the
    manifest API so this stays in lockstep with the framework's schema.
    """
    targets: list[tuple[str, str, str | None]] = []

    for cmd_name in manifest.get_all_commands():
        click_str = (manifest.get_command_config(cmd_name) or {}).get("click")
        if isinstance(click_str, str) and click_str.count(":") == 1:
            module_path, attr = click_str.split(":", 1)
            if module_path and attr:
                targets.append((cmd_name, module_path, attr))

    for module_path in manifest.config.get("boot_modules", []) or []:
        if isinstance(module_path, str) and module_path:
            targets.append((module_path, module_path, None))

    return targets


def _probe_command_imports(manifest: _ManifestLike) -> tuple[int, list[tuple[str, str]]]:
    """Import every command + boot module, returning ``(probed, failures)``.

    Surfaces broken modules that would otherwise fail opaquely at invoke time —
    a common cause of confusing ``hogli`` startup behaviour.
    """
    targets = _collect_import_targets(manifest)
    module_cache: dict[str, object] = {}
    failures: list[tuple[str, str]] = []

    for label, module_path, attr in targets:
        if module_path not in module_cache:
            try:
                module_cache[module_path] = importlib.import_module(module_path)
            except Exception as exc:
                module_cache[module_path] = exc
        module = module_cache[module_path]
        if isinstance(module, Exception):
            failures.append((label, f"{type(module).__name__}: {str(module)[:120]}"))
        elif attr is not None and not hasattr(module, attr):
            failures.append((label, f"missing attribute '{attr}'"))

    return len(targets), failures


def _build_report(repo_root: Path, manifest: _ManifestLike) -> str:
    """Assemble the full diagnostics report body (no surrounding code fence)."""
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines: list[str] = [f"hogli doctor:report — {timestamp}"]

    # Each collector shells out to independent binaries (git, node, docker, …),
    # so gather them concurrently — a single hung tool can't serialize the whole
    # report, which matters since this runs precisely when the env misbehaves.
    sections: list[tuple[str, Callable[[], list[tuple[str, str]]]]] = [
        ("System", _system_info),
        ("Repo", lambda: _repo_info(repo_root)),
        ("Toolchain", lambda: _toolchain_info(repo_root)),
        ("Checks", lambda: _checks_info(repo_root)),
    ]
    collected: list[list[tuple[str, str]]] = [[] for _ in sections]
    with ThreadPoolExecutor(max_workers=len(sections) + 1) as pool:
        # The import probe is independent of the section collectors, so run it in
        # the same batch rather than serially afterwards — it overlaps with the
        # slowest section instead of adding its cost on top.
        probe_future = pool.submit(_probe_command_imports, manifest)
        futures = {pool.submit(collect): i for i, (_, collect) in enumerate(sections)}
        for future in as_completed(futures):
            idx = futures[future]
            try:
                collected[idx] = future.result()
            except Exception as exc:
                # A diagnostic is run precisely when the env misbehaves — one
                # collector blowing up must not sink the whole report.
                collected[idx] = [("error", f"{type(exc).__name__}: {str(exc)[:120]}")]
        try:
            probed, failures = probe_future.result()
        except Exception as exc:
            # Same invariant as the section collectors above: the import probe
            # blowing up must not sink the whole report.
            probed, failures = 0, [("import probe", f"{type(exc).__name__}: {str(exc)[:120]}")]

    for (title, _), pairs in zip(sections, collected):
        lines.append("")
        lines.append(f"== {title} ==")
        lines.extend(_format_kv_block(pairs))

    # phrocs is the headline failure mode (blank `hogli start`), so group its
    # runtime state right after the toolchain/health sections.
    lines.append("")
    lines.append("== phrocs runtime ==")
    lines.extend(_phrocs_runtime_block(repo_root))

    lines.append("")
    lines.append("== Command imports ==")
    if not failures:
        lines.append(f"probed {probed} target(s): all import OK")
    else:
        lines.append(f"probed {probed} target(s): {len(failures)} FAILED")
        lines.extend(f"  {label}: {error}" for label, error in failures)

    return "\n".join(lines)


@click.command(
    name="doctor:report",
    help="Dump a paste-ready dev-environment diagnostics report for devex triage",
)
def doctor_report() -> None:
    """Collect environment, toolchain, health-check, command-import, and phrocs
    runtime diagnostics into a single copy-paste block to share with the devex team."""
    click.echo("\nGathering diagnostics…\n")
    report = _build_report(REPO_ROOT, get_manifest())

    click.echo("```text")
    click.echo(report)
    click.echo("```")
    click.echo()

    hints.record_check_run("doctor:report")
