"""Isolation check: every new product passes Hoglint's Isolated level, and no product loses it.

Hoglint judges its Isolated level for every product, and `hoglint check --write-ledger` records each
product that passes as a `level:isolated <product>` line in `hoglint.ledger`. A product that passes
gets the test skip.

At a commit, a product fails when it has a tracked `products/<name>/backend/**/*.py` and the ledger
at that commit has no `level:isolated` line for it. The check compares the head with a base commit:

  - a product that fails at the head must fail at the base too. A new product, a product that
    stopped passing, and a product that a split or a rename creates must pass the level.
  - a product that had a backend at the base and has none at the head must be gone entirely, with no
    tracked file left under `products/<name>/`. Removing the backend files of a product that stays
    would take it out of the count without retiring it, so that fails.

No file in the repo exempts a product. The rule changes only through a change to this module.

The head is the index (`git ls-files`) and the working tree's ledger. The base is read from git
(`git ls-tree`, `git show`), never from the working tree. `--base` names the base, and CI passes the
pull request's base. A base that git cannot resolve or read fails the check, so CI fails closed.
Without `--base`, the base is the merge base with origin/master. When origin/master is missing, the
check is skipped with a hint, because a local run only previews the CI check.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .hoglint_status import LEDGER_FILE, IsolatedPasses
from .paths import REPO_ROOT

DEFAULT_BASE = "origin/master"
WATCHED_COMMAND = "hoglint watched --level isolated"

# Names that start with "." or "_" are not products, the same rule as `is_backend_product_dir`.
# The backend rule keeps out `.py` files elsewhere in a product, such as products/mobile/scripts/.
PRODUCT_FILE = re.compile(r"^products/([^/._][^/]*)/")
BACKEND_FILE = re.compile(r"^products/([^/._][^/]*)/backend/.+\.py$")
# Git lists a symlinked directory or a submodule as one entry, so the files behind it never show up
# as `.py` paths. Such an entry at the product root, at `backend/` or under it counts as a backend,
# whatever its name, because a name-based exemption would hide a backend behind a link with that name.
BACKEND_LINK = re.compile(r"^products/([^/._][^/]*)(/backend(/.*)?)?$")
SYMLINK_MODE = "120000"
SUBMODULE_MODE = "160000"


class UnreadableCommit(Exception):
    pass


@dataclass(frozen=True)
class ProductsAt:
    """The products at one commit: those with any tracked file, those with a tracked backend `.py`,
    and those the ledger records as passing the Isolated level."""

    products: frozenset[str]
    backends: frozenset[str]
    passing: frozenset[str]

    @property
    def failing(self) -> frozenset[str]:
        return self.backends - self.passing

    @staticmethod
    def from_paths(paths: list[str], passing: frozenset[str], symlinks: frozenset[str] = frozenset()) -> ProductsAt:
        products: set[str] = set()
        backends: set[str] = set()
        for path in paths:
            product = PRODUCT_FILE.match(path)
            if product:
                products.add(product.group(1))
            backend = BACKEND_FILE.match(path)
            if backend:
                backends.add(backend.group(1))
            link = BACKEND_LINK.match(path)
            if link and path in symlinks:
                backends.add(link.group(1))
        return ProductsAt(frozenset(products), frozenset(backends), passing)


def parse_git_entries(output: str) -> tuple[list[str], frozenset[str]]:
    """Paths and the one-entry links (symlinks, submodules) from `git ls-files -s -z` or `git ls-tree -r -z`. Both print `<mode> ...<TAB><path>`
    per NUL-terminated entry. `-z` keeps paths raw: Git's default output quotes and escapes non-ASCII names,
    which would no longer match the product patterns."""
    paths: list[str] = []
    symlinks: set[str] = set()
    for entry in output.split("\0"):
        if not entry:
            continue
        meta, _, path = entry.partition("\t")
        paths.append(path)
        if meta.split(" ", 1)[0] in (SYMLINK_MODE, SUBMODULE_MODE):
            symlinks.add(path)
    return paths, frozenset(symlinks)


@dataclass(frozen=True)
class IsolationCheck:
    issues: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)


def isolation_issues(base: ProductsAt, head: ProductsAt) -> list[str]:
    issues = []
    for name in sorted(head.failing - base.failing):
        if name in base.backends:
            problem = f"{name} passed Hoglint's Isolated level at the base and does not pass it now"
        else:
            problem = f"{name} is a new backend product that does not pass Hoglint's Isolated level"
        issues.append(
            f"{problem}. Every new product must pass the level and no product may lose it. "
            f"`{WATCHED_COMMAND}` lists what keeps it below the level under groups.{name}.reasons"
        )
    for name in sorted(base.backends - head.backends):
        if name in head.products:
            issues.append(
                f"{name} had a backend at the base and has none now, but products/{name}/ still has tracked "
                f"files. To retire the product, remove products/{name}/ entirely. Otherwise keep its backend"
            )
    return issues


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo_root, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        last_line = (result.stderr.strip().splitlines() or [f"exit code {result.returncode}"])[-1]
        raise UnreadableCommit(f"`git {' '.join(args)}` failed: {last_line}")
    return result.stdout


def resolve_base(repo_root: Path, base: str | None) -> str | None:
    """The base commit, or None when no base was given and origin/master is missing."""
    if base is not None:
        try:
            return _git(repo_root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").strip()
        except UnreadableCommit:
            raise UnreadableCommit(f"git cannot resolve the base commit {base}")
    try:
        return _git(repo_root, "merge-base", "HEAD", DEFAULT_BASE).strip()
    except UnreadableCommit:
        return None


def read_commit(repo_root: Path, commit: str) -> ProductsAt:
    paths, symlinks = parse_git_entries(_git(repo_root, "ls-tree", "-r", "-z", commit, "--", "products"))
    ledger = _git(repo_root, "show", f"{commit}:{LEDGER_FILE}")
    return ProductsAt.from_paths(paths, IsolatedPasses.parse(ledger).products, symlinks)


def read_head(repo_root: Path) -> ProductsAt:
    paths, symlinks = parse_git_entries(_git(repo_root, "ls-files", "-s", "-z", "--", "products"))
    passes = IsolatedPasses.read(repo_root)
    if not passes.exists:
        raise UnreadableCommit(f"the working tree has no {LEDGER_FILE}")
    return ProductsAt.from_paths(paths, passes.products, symlinks)


def check_isolation(base: str | None, repo_root: Path = REPO_ROOT) -> IsolationCheck:
    try:
        base_commit = resolve_base(repo_root, base)
        if base_commit is None:
            return IsolationCheck(
                hints=[
                    f"{DEFAULT_BASE} is not available, so the isolation check was skipped. "
                    f"The pull request's CI run checks it"
                ]
            )
        base_products = read_commit(repo_root, base_commit)
        head_products = read_head(repo_root)
    except UnreadableCommit as error:
        return IsolationCheck(issues=[f"The isolation check cannot read its input, so it fails: {error}"])
    return IsolationCheck(issues=isolation_issues(base_products, head_products))
