"""Isolation baseline: the backend products that may fail Hoglint's Isolated level.

Hoglint judges its Isolated level for every product, and `hoglint check --write-ledger` records each
product that passes as a `level:isolated <product>` line in `hoglint.ledger`. A product that passes
gets the test skip.

`products/isolation_baseline.txt` lists the backend products that did not pass the level when the
list was frozen. The list only shrinks:

  - a product that does not pass, missing from the baseline -> fail (a new product, or one that
    stopped passing, must pass the level)
  - a line added relative to the base commit                -> fail, even with DevEx review
  - a line for a product that passes, or for no product     -> a hint only, the line may stay

A line that is no longer needed may stay, so that a product that starts to pass the level does not
force an edit of this DevEx-owned file into an unrelated pull request. The stale line does not let
the product regress unnoticed: `hoglint check --write-ledger` keeps the product's `level:isolated`
line and exits 1 when the product stops passing, unless a person passes `--drop-levels`.

The added-line check reads the baseline at a base commit. `--base` names that commit, and CI passes
the pull request's base. A `--base` that git cannot resolve fails the check, so CI fails closed.
Without `--base`, the base is the merge base with origin/master. When origin/master is missing, the
added-line check is skipped with a hint, because a local run only previews the CI check.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field

import click

from .hoglint_status import IsolatedPasses
from .paths import ISOLATION_BASELINE, PRODUCTS_DIR, REPO_ROOT, backend_product_dirs

DEFAULT_BASE = "origin/master"

HEADER = """\
# Backend products that did not pass Hoglint's Isolated level when this list was
# frozen: the full Django backend suite still runs on every change they make.
#
# This list only shrinks. `hogli product:lint --all` fails on a line that is
# added relative to the pull request's base, even with DevEx review. A new
# product, or one that stops passing, must pass the Isolated level instead:
# `hogli product:bootstrap <name>` scaffolds a product that passes it from its
# first commit.
#
# Getting off this list: build the facade (contracts.py + real api.py) and fix
# what `hoglint watched --level isolated` names under the product's reasons.
# /isolating-product-facade-contracts walks the migration.
#
# A product that passes the level may keep its line. To remove the lines of
# the products that pass, run `hogli product:lint --regenerate-baseline`.
"""


@dataclass(frozen=True)
class BaselineCheck:
    issues: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)


def products_not_passing() -> list[str]:
    """Every backend product the ledger does not record as passing Hoglint's Isolated level."""
    passes = IsolatedPasses.read(REPO_ROOT).products
    return [product_dir.name for product_dir in backend_product_dirs() if product_dir.name not in passes]


def parse_baseline(text: str) -> set[str]:
    return {line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")}


def read_baseline() -> set[str]:
    if not ISOLATION_BASELINE.exists():
        return set()
    return parse_baseline(ISOLATION_BASELINE.read_text())


def write_baseline(names: set[str]) -> None:
    ISOLATION_BASELINE.write_text(HEADER + "\n" + "".join(f"{name}\n" for name in sorted(names)))


def regenerated_baseline(not_passing: set[str], baseline: set[str]) -> set[str]:
    """The lines of products that still do not pass. Never a line the baseline does not have."""
    return baseline & not_passing


def regenerate_baseline() -> None:
    not_passing = set(products_not_passing())
    baseline = read_baseline()
    kept = regenerated_baseline(not_passing, baseline)
    write_baseline(kept)
    click.echo(f"  Regenerated {ISOLATION_BASELINE.relative_to(PRODUCTS_DIR.parent)}")
    click.echo(f"  Removed {len(baseline - kept)} line(s), kept {len(kept)}.")
    for name in sorted(not_passing - kept):
        click.echo(f"  ✗ {name} does not pass the Isolated level and is not listed. It must pass the level.")


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=False)


def _baseline_at(commit: str) -> set[str]:
    path = ISOLATION_BASELINE.relative_to(REPO_ROOT).as_posix()
    result = _git("show", f"{commit}:{path}")
    # A base without the file has no lines, so every line on this branch counts as added.
    if result.returncode != 0:
        return set()
    return parse_baseline(result.stdout)


def read_base_baseline(base: str | None) -> tuple[set[str] | None, str]:
    """The baseline at the base commit, or None when no base commit is readable. The second value
    is an issue for an explicit base that git cannot resolve."""
    if base is not None:
        result = _git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
        if result.returncode != 0:
            return None, f"cannot resolve the base commit {base}, so added baseline lines cannot be checked"
        return _baseline_at(result.stdout.strip()), ""
    result = _git("merge-base", "HEAD", DEFAULT_BASE)
    if result.returncode != 0:
        return None, ""
    return _baseline_at(result.stdout.strip()), ""


def baseline_issues(not_passing: set[str], baseline: set[str], base_baseline: set[str] | None) -> list[str]:
    """`base_baseline` is None when no base commit was readable, which skips the added-line check."""
    issues = []
    for name in sorted(not_passing - baseline):
        issues.append(
            f"{name} does not pass Hoglint's Isolated level and is not in the baseline. A new product, "
            f"or one that stopped passing, must pass the level: fix what `hoglint watched --level isolated` "
            f"names for it"
        )
    if base_baseline is not None:
        for name in sorted(baseline - base_baseline):
            issues.append(
                f"{name} was added to the baseline, which only shrinks, even with DevEx review. "
                f"Make {name} pass Hoglint's Isolated level instead"
            )
    return issues


def removable_lines(not_passing: set[str], baseline: set[str]) -> list[str]:
    return sorted(baseline - not_passing)


def check_baseline(base: str | None) -> BaselineCheck:
    not_passing = set(products_not_passing())
    baseline = read_baseline()
    base_baseline, base_issue = read_base_baseline(base)
    issues = baseline_issues(not_passing, baseline, base_baseline)
    if base_issue:
        issues.append(base_issue)
    hints = [
        f"{name} passes the Isolated level or is no backend product, so its line can go: "
        f"`hogli product:lint --regenerate-baseline`"
        for name in removable_lines(not_passing, baseline)
    ]
    if base_baseline is None and not base_issue:
        hints.append(
            f"{DEFAULT_BASE} is not available, so added baseline lines were not checked. The pull request's CI run checks them"
        )
    return BaselineCheck(issues=issues, hints=hints)
