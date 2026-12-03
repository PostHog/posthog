from typing import Literal

from posthog.dataclasses import frozen


@frozen
class KnowledgeUsageByTeam:
    """Business knowledge usage in a period, as (team_id, total) rows per meter, for the usage report."""

    chunks: list[tuple[int, int]]
    queries: list[tuple[int, int]]


@frozen
class KnowledgeHit:
    document_title: str
    heading_path: str
    url: str
    content: str


@frozen
class DocsPage:
    """One PostHog documentation page from the docs library, with its matching text."""

    title: str
    url: str
    text: str


# "off" means the library is not configured or the organization is not on the flag, so the caller never asked it.
DocsLibraryOutcome = Literal["off", "throttled", "failed", "empty", "found"]


@frozen
class DocsLibrarySearch:
    """The pages a docs library search found, and why there are none when the list is empty."""

    outcome: DocsLibraryOutcome
    pages: list[DocsPage]
