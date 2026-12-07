"""Hold a change that adds a third-party package name until team-devex approves it."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from change_prover.scan import COMMIT_SHA, LOCKFILE_READERS, blob, git

APPROVING_TEAM = "team-devex"
FIRST_PARTY_PREFIXES = {"npm": "@posthog/", "go": "github.com/posthog/"}


@dataclass(frozen=True, order=True)
class PackageName:
    ecosystem: str
    name: str

    @property
    def first_party(self) -> bool:
        prefix = FIRST_PARTY_PREFIXES.get(self.ecosystem)
        return prefix is not None and self.name.lower().startswith(prefix)

    def __str__(self) -> str:
        return f"{self.ecosystem}:{self.name}"


@dataclass(frozen=True)
class ApprovalRequest:
    base: str
    head: str
    approved_commits: tuple[str, ...]
    summary_path: str | None


def lockfile_paths(ref: str) -> list[str]:
    paths = git("ls-tree", "-r", "--name-only", "-z", ref).split("\0")
    return [path for path in paths if path.rpartition("/")[2] in LOCKFILE_READERS]


def package_names(ref: str) -> set[PackageName]:
    names: set[PackageName] = set()
    for path in lockfile_paths(ref):
        read = LOCKFILE_READERS[path.rpartition("/")[2]]
        names.update(PackageName(package.ecosystem, package.name) for package in read(blob(ref, path)))
    return {name for name in names if not name.first_party}


def unapproved(
    base: set[PackageName], head: set[PackageName], approved: Iterable[set[PackageName]]
) -> list[PackageName]:
    pending = head - base
    for names in approved:
        pending -= names
    return sorted(pending)


def summary(added: list[PackageName], pending: list[PackageName]) -> str:
    if not added:
        return "### New dependencies\n\nThis change adds no third-party package name.\n"
    lines = ["### New dependencies", "", f"This change adds {len(added)} third-party package names:", ""]
    lines += [f"- `{name}`{'' if name in pending else ' (approved)'}" for name in added]
    if pending:
        lines += [
            "",
            f"A member of {APPROVING_TEAM} has to approve the pull request at a commit that already has "
            "every name above. A later commit that adds another name needs a new approval.",
        ]
    return "\n".join(lines) + "\n"


def check(request: ApprovalRequest) -> tuple[str, bool]:
    for commit in (request.base, request.head, *request.approved_commits):
        if not COMMIT_SHA.fullmatch(commit):
            raise ValueError(f"not a commit SHA: {commit!r}")
    base, head = package_names(request.base), package_names(request.head)
    added = sorted(head - base)
    pending = unapproved(base, head, (package_names(commit) for commit in request.approved_commits))
    text = summary(added, pending)
    if request.summary_path:
        with Path(request.summary_path).open("a") as handle:
            handle.write(text)
    return text, bool(pending)
