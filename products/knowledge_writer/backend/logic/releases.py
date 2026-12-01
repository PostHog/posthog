import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from posthog.dataclasses import frozen

from ...merge_check.sources import (
    GitHubReader,
    LandedChange,
    reached_default_branch,
    read_diff_by_path,
    read_github,
    read_github_or_none,
    repository_contents_path,
)

RELEASE_NOTE_PATH = re.compile(r"(^|/)(\.changeset|\.sampo/changesets)/[^/]+\.md$|(^|/)CHANGELOG\.md$", re.IGNORECASE)
CHANGELOG_PATH = re.compile(r"(^|/)CHANGELOG\.md$", re.IGNORECASE)
FRONTMATTER_PATTERN = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
MARKDOWN_PUNCTUATION_PATTERN = re.compile(r"[`*_>#\[\]()-]")
WHITESPACE_PATTERN = re.compile(r"\s+")
RELEASING_WINDOW = timedelta(days=90)
SIBLING_WINDOW = timedelta(minutes=30)
MIN_SNIPPET_CHARACTERS = 20
SNIPPET_CHARACTERS = 80
RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 20


@frozen
class ShippedRelease:
    tag: str
    url: str


@frozen
class ShipState:
    is_shipped: bool
    releases: tuple[ShippedRelease, ...] = ()


@frozen
class ReleaseNotesAdded:
    snippets: tuple[str, ...]
    fragment_paths: tuple[str, ...]


@frozen
class PublishedRelease:
    tag: str
    url: str
    published_at: datetime
    normalized_notes: str


SHIPPED_AT_MERGE = ShipState(is_shipped=True)
NOT_SHIPPED = ShipState(is_shipped=False)


def normalized_text(text: str) -> str:
    return WHITESPACE_PATTERN.sub(" ", MARKDOWN_PUNCTUATION_PATTERN.sub(" ", text)).strip().lower()


def added_note_text(path: str, diff: str) -> str:
    added_lines = "\n".join(
        line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")
    )
    if CHANGELOG_PATH.search(path):
        return added_lines
    return FRONTMATTER_PATTERN.sub("", added_lines + "\n")


def release_notes_added(diff_by_path: Mapping[str, str]) -> ReleaseNotesAdded:
    note_text_by_path = {
        path: normalized_text(added_note_text(path, diff))
        for path, diff in diff_by_path.items()
        if RELEASE_NOTE_PATH.search(path)
    }
    return ReleaseNotesAdded(
        snippets=tuple(
            text[:SNIPPET_CHARACTERS] for text in note_text_by_path.values() if len(text) >= MIN_SNIPPET_CHARACTERS
        ),
        fragment_paths=tuple(
            path for path, text in note_text_by_path.items() if text and not CHANGELOG_PATH.search(path)
        ),
    )


def was_published_before(listed_release: dict, moment: datetime) -> bool:
    return bool(listed_release.get("published_at")) and datetime.fromisoformat(listed_release["published_at"]) < moment


def listed_releases_since(github: GitHubReader, repository: str, since: datetime) -> list[dict] | None:
    listed_releases: list[dict] = []
    for page in range(1, MAX_RELEASE_PAGES + 1):
        listed_page = read_github(
            github,
            f"/repos/{repository}/releases",
            endpoint="/repos/{owner}/{repo}/releases",
            params={"per_page": RELEASES_PER_PAGE, "page": page},
        ).json()
        listed_releases.extend(listed_page)
        if len(listed_page) < RELEASES_PER_PAGE or any(was_published_before(listed, since) for listed in listed_page):
            return listed_releases
    return None


def published_releases(github: GitHubReader, repository: str, *, since: datetime) -> list[PublishedRelease] | None:
    listed_releases = listed_releases_since(github, repository, since)
    if listed_releases is None:
        return None
    releases = [
        PublishedRelease(
            tag=release["tag_name"],
            url=release["html_url"],
            published_at=datetime.fromisoformat(release["published_at"]),
            normalized_notes=normalized_text(release.get("body") or ""),
        )
        for release in listed_releases
        if not release.get("draft") and not release.get("prerelease") and release.get("published_at")
    ]
    return sorted(releases, key=lambda release: release.published_at)


def commit_time(github: GitHubReader, change: LandedChange) -> datetime:
    commit = read_github(
        github, f"/repos/{change.repository}/commits/{change.after}", endpoint="/repos/{owner}/{repo}/commits/{sha}"
    ).json()
    return datetime.fromisoformat(commit["commit"]["committer"]["date"])


def is_path_gone(github: GitHubReader, repository: str, path: str) -> bool:
    contents_path = repository_contents_path(repository, path)
    return (
        contents_path is not None
        and read_github_or_none(github, contents_path, endpoint="/repos/{owner}/{repo}/contents/{path}") is None
    )


def carrying_releases(releases: Sequence[PublishedRelease], snippets: Sequence[str]) -> list[PublishedRelease]:
    return [release for release in releases if any(snippet in release.normalized_notes for snippet in snippets)]


def shipped_with(carrying: Sequence[PublishedRelease], *, now: datetime) -> ShipState:
    first_published_at = carrying[0].published_at
    if now - first_published_at < SIBLING_WINDOW:
        return NOT_SHIPPED
    return ShipState(
        is_shipped=True,
        releases=tuple(
            ShippedRelease(tag=release.tag, url=release.url)
            for release in carrying
            if release.published_at - first_published_at <= SIBLING_WINDOW
        ),
    )


def reached_default_branch_of(github: GitHubReader, change: LandedChange) -> bool:
    repository = read_github(github, f"/repos/{change.repository}", endpoint="/repos/{owner}/{repo}").json()
    return reached_default_branch(github, change.repository, {"base": {"repo": repository}}, change.after)


def ship_state(github: GitHubReader, change: LandedChange, *, now: datetime) -> ShipState:
    notes = release_notes_added(read_diff_by_path(github, change))
    if not notes.snippets:
        return SHIPPED_AT_MERGE
    merged_at = commit_time(github, change)
    releases = published_releases(github, change.repository, since=merged_at)
    if releases is None:
        return NOT_SHIPPED
    if not any(release.published_at >= now - RELEASING_WINDOW for release in releases):
        return SHIPPED_AT_MERGE
    releases_after_merge = [release for release in releases if release.published_at > merged_at]
    carrying = carrying_releases(releases_after_merge, notes.snippets)
    if carrying:
        return shipped_with(carrying, now=now)
    if not releases_after_merge:
        return NOT_SHIPPED
    return ShipState(
        is_shipped=all(is_path_gone(github, change.repository, path) for path in notes.fragment_paths)
        and reached_default_branch_of(github, change)
    )
