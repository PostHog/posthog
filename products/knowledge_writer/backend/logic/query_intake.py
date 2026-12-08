from collections import defaultdict
from collections.abc import Callable
from datetime import datetime

import httpx
import structlog

from posthog.hogql.ast import Constant, Tuple
from posthog.hogql.errors import ExposedHogQLError, TransientQueryError
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.models.team import Team

from ...merge_check.gather import read_docs_tree
from ...merge_check.sources import UnexpectedGitHubResponse
from ..adapters.query import (
    MAX_PAGES_PER_RUN,
    MAX_ROW_CHARACTERS,
    MAX_ROWS_PER_REQUEST,
    MAX_ROWS_READ,
    QUERY_VIEW,
    READ_WINDOW,
    QueryAdapter,
    QueryRow,
    row_week,
)
from ..facade.contracts import DocsRequest
from ..settings import docs_source_for, writer_settings
from . import intake
from .docs_pages import docs_page_key
from .pull_requests import GITHUB_READ_ERRORS, docs_github
from .writer_change import docs_folders_of

logger = structlog.get_logger(__name__)


class QueryRequestsDeferred(Exception):
    pass


@frozen
class PageWeekGroup:
    page_url: str
    week: str
    rows: list[QueryRow]


RETRYABLE_REQUEST_ERRORS = (
    *GITHUB_READ_ERRORS,
    httpx.HTTPError,
    intake.WriterLaunchDeferred,
)
REQUEST_ERRORS = (UnexpectedGitHubResponse, ValueError)


def run_query_intake(*, now: datetime, enqueue: Callable[[DocsRequest], None]) -> list[str]:
    writer = writer_settings()
    if writer is None:
        logger.info("knowledge_writer_query_skipped", reason="writer_unavailable")
        return []
    github = docs_github(writer.team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        logger.warning("knowledge_writer_query_skipped", reason="docs_repository_unreadable")
        return []
    tree_paths, is_tree_truncated = read_docs_tree(github, writer.docs_repository, "HEAD")
    if is_tree_truncated:
        logger.warning("knowledge_writer_query_docs_tree_truncated", docs_repository=writer.docs_repository)
    docs_url_prefix = docs_source_for(writer.docs_repository).docs_url_prefix
    page_keys = docs_page_keys(tree_paths, docs_folders_of(writer, None))
    if not page_keys:
        return []
    rows = query_rows(
        Team.objects.get(id=writer.team_id), docs_url_prefix, page_keys, since=now - READ_WINDOW, until=now
    )
    if not rows:
        return []
    outcomes: list[str] = []
    for group in page_week_groups(rows, docs_url_prefix, page_keys):
        if len([outcome for outcome in outcomes if outcome != "duplicate"]) >= MAX_PAGES_PER_RUN:
            break
        outcomes.append(take_group(group, team_id=writer.team_id, check_id=now.date().isoformat(), enqueue=enqueue))
    if "deferred" in outcomes:
        raise QueryRequestsDeferred(writer.team_id)
    return outcomes


def query_rows(
    team: Team, docs_url_prefix: str, page_keys: frozenset[str], *, since: datetime, until: datetime
) -> list[QueryRow] | None:
    query = parse_select(
        "SELECT trim(replaceOne(cutQueryStringAndFragment(toString(page_url)), {docs_url_prefix}, ''), '/') "
        "AS page_key, left(toString(text), {max_characters}) AS text, toDateTime(at) AS at, "
        "count() OVER (PARTITION BY page_key, toYearWeek(at, 3)) AS page_week_rows FROM "
        f"{QUERY_VIEW} "
        "WHERE at >= {since} AND at <= {until} "
        "AND startsWith(cutQueryStringAndFragment(toString(page_url)), {docs_url_prefix}) AND page_key IN {page_keys} "
        "ORDER BY at DESC LIMIT {rows_per_page_week} BY page_key, toYearWeek(at, 3) LIMIT {limit}",
        placeholders={
            "max_characters": Constant(value=MAX_ROW_CHARACTERS),
            "since": Constant(value=since),
            "until": Constant(value=until),
            "docs_url_prefix": Constant(value=docs_url_prefix),
            "page_keys": Tuple(exprs=[Constant(value=page_key) for page_key in sorted(page_keys)]),
            "rows_per_page_week": Constant(value=MAX_ROWS_PER_REQUEST),
            "limit": Constant(value=MAX_ROWS_READ),
        },
    )
    try:
        response = execute_hogql_query(query=query, team=team, query_type="knowledge_writer_requests")
    except TransientQueryError:
        raise
    except ExposedHogQLError as error:
        logger.info("knowledge_writer_query_skipped", reason="query_unreadable", error_code=error.code_name)
        return None
    return [
        QueryRow(page_url=f"{docs_url_prefix}{page_key}", text=text, at=at, page_week_rows=page_week_rows)
        for page_key, text, at, page_week_rows in response.results or []
        if isinstance(page_key, str)
        and isinstance(page_week_rows, int)
        and isinstance(text, str)
        and text.strip()
        and isinstance(at, datetime)
    ]


def docs_page_keys(tree_paths: list[str], docs_folders: tuple[str, ...]) -> frozenset[str]:
    return frozenset(
        page_key
        for path in tree_paths
        for docs_folder in docs_folders
        if (page_key := docs_page_key(path, docs_folder)) is not None
    )


def page_week_groups(rows: list[QueryRow], docs_url_prefix: str, page_keys: frozenset[str]) -> list[PageWeekGroup]:
    rows_by_page_week: defaultdict[tuple[str, str], list[QueryRow]] = defaultdict(list)
    for row in rows:
        row_url = row.page_url.split("#", 1)[0].split("?", 1)[0]
        if not row_url.startswith(docs_url_prefix):
            continue
        page_key = row_url.removeprefix(docs_url_prefix).strip("/")
        if page_key not in page_keys:
            continue
        rows_by_page_week[(f"{docs_url_prefix}{page_key}", row_week(row.at))].append(row)
    ranked = sorted(
        rows_by_page_week.items(), key=lambda group: max(row.page_week_rows for row in group[1]), reverse=True
    )
    return [PageWeekGroup(page_url=page_url, week=week, rows=page_rows) for (page_url, week), page_rows in ranked]


def take_group(
    group: PageWeekGroup,
    *,
    team_id: int,
    check_id: str,
    enqueue: Callable[[DocsRequest], None],
) -> str:
    try:
        verdict = QueryAdapter().assess(group.page_url, group.week, group.rows, check_id=check_id)
        return intake.submit_to_queue(verdict, team_id=team_id, enqueue=enqueue).status
    except (*RETRYABLE_REQUEST_ERRORS, *REQUEST_ERRORS) as error:
        capture_exception(error, {"team_id": team_id, "page_url": group.page_url})
        return "deferred" if isinstance(error, RETRYABLE_REQUEST_ERRORS) else "failed"
