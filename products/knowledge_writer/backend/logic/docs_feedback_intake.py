from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin

import httpx
import structlog
from pydantic import ValidationError

from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.models.team import Team

from products.signals.backend.facade import api as signals_facade

from ...merge_check.gather import read_docs_tree
from ...merge_check.sources import GitHubReader, UnexpectedGitHubResponse, read_github_or_none, repository_contents_path
from ..adapters.docs_feedback import (
    SCOUT_SOURCE_ID,
    SCOUT_SOURCE_PRODUCT,
    SCOUT_TAG,
    DocsFeedbackAdapter,
    DocsFeedbackFinding,
    DocsFeedbackRecord,
)
from ..facade.contracts import DocsRequest
from ..feature_flags import docs_feedback_flag_state
from ..settings import WriterSettings, docs_source_for, writer_settings
from . import intake
from .docs_feedback_scout import is_scout_skill_reviewed
from .docs_pages import docs_page_key
from .pull_requests import GITHUB_READ_ERRORS, docs_github
from .writer_change import docs_folders_of

logger = structlog.get_logger(__name__)


class DocsFeedbackRecordNotReady(Exception):
    pass


class DocsFeedbackRecordInvalid(Exception):
    pass


class DocsFeedbackFlagUnavailable(Exception):
    pass


class DocsFeedbackFindingsDeferred(Exception):
    pass


class DocsFeedbackScoutSkillEdited(Exception):
    pass


RETRYABLE_FINDING_ERRORS = (
    *GITHUB_READ_ERRORS,
    httpx.HTTPError,
    intake.WriterLaunchDeferred,
)
FINDING_ERRORS = (UnexpectedGitHubResponse, ValueError)


def run_docs_feedback_intake(*, team_id: int, run_id: str, enqueue: Callable[[DocsRequest], None]) -> list[str]:
    writer = writer_settings()
    if writer is None or writer.team_id != team_id:
        logger.info("knowledge_writer_docs_feedback_skipped", reason="writer_unavailable", run_id=run_id)
        return []
    is_docs_feedback_on = docs_feedback_flag_state(Team.objects.get(id=team_id))
    if is_docs_feedback_on is None:
        raise DocsFeedbackFlagUnavailable(run_id)
    if not is_docs_feedback_on:
        logger.info("knowledge_writer_docs_feedback_skipped", reason="docs_feedback_off", run_id=run_id)
        return []
    if not is_scout_skill_reviewed(team_id):
        capture_exception(DocsFeedbackScoutSkillEdited(run_id), {"team_id": team_id})
        return []
    record = signals_facade.latest_structured_output_for_source(
        team_id, SCOUT_SOURCE_PRODUCT, SCOUT_SOURCE_ID, tag=SCOUT_TAG
    )
    if record is None or record.run_id != run_id:
        raise DocsFeedbackRecordNotReady(run_id)
    try:
        raw_findings = DocsFeedbackRecord.model_validate(record.payload).findings
    except ValidationError as error:
        capture_exception(DocsFeedbackRecordInvalid(run_id), {"team_id": team_id, "errors": error.errors()})
        return []
    github = docs_github(writer.team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        logger.warning("knowledge_writer_docs_feedback_skipped", reason="docs_repository_unreadable", run_id=run_id)
        return []
    tree_paths, _ = read_docs_tree(github, writer.docs_repository, "HEAD")
    source_path_by_page_key = docs_source_path_by_page_key(tree_paths, docs_folders_of(writer, None))
    outcomes = [
        take_raw_finding(
            raw_finding,
            writer,
            github,
            source_path_by_page_key,
            team_id=team_id,
            check_id=record.run_id,
            enqueue=enqueue,
        )
        for raw_finding in raw_findings
    ]
    if "deferred" in outcomes:
        raise DocsFeedbackFindingsDeferred(run_id)
    return outcomes


def docs_source_path_by_page_key(tree_paths: list[str], docs_folders: tuple[str, ...]) -> dict[str, str]:
    source_path_by_page_key: dict[str, str] = {}
    for path in tree_paths:
        for docs_folder in docs_folders:
            page_key = docs_page_key(path, docs_folder)
            if page_key is not None:
                source_path_by_page_key.setdefault(page_key, path)
    return source_path_by_page_key


def take_raw_finding(
    raw_finding: dict[str, Any],
    writer: WriterSettings,
    github: GitHubReader,
    source_path_by_page_key: dict[str, str],
    *,
    team_id: int,
    check_id: str,
    enqueue: Callable[[DocsRequest], None],
) -> str:
    try:
        finding = DocsFeedbackFinding.model_validate(raw_finding)
    except ValidationError as error:
        capture_exception(DocsFeedbackRecordInvalid(check_id), {"team_id": team_id, "errors": error.errors()})
        return "invalid"
    return take_finding(
        finding, writer, github, source_path_by_page_key, team_id=team_id, check_id=check_id, enqueue=enqueue
    )


def take_finding(
    finding: DocsFeedbackFinding,
    writer: WriterSettings,
    github: GitHubReader,
    source_path_by_page_key: dict[str, str],
    *,
    team_id: int,
    check_id: str,
    enqueue: Callable[[DocsRequest], None],
) -> str:
    docs_url_prefix = docs_source_for(writer.docs_repository).docs_url_prefix
    page_url = urljoin(docs_url_prefix, finding.page_path)
    if not page_url.startswith(docs_url_prefix):
        return "failed"
    try:
        page_text = read_page(page_url, docs_url_prefix, source_path_by_page_key, writer, github)
        verdict = DocsFeedbackAdapter().assess(finding, page_url=page_url, page_text=page_text, check_id=check_id)
        if not verdict.needs_docs:
            intake.capture_verdict(verdict, team_id=team_id)
            return "no_docs"
        return intake.submit_to_queue(verdict, team_id=team_id, enqueue=enqueue).status
    except (*RETRYABLE_FINDING_ERRORS, *FINDING_ERRORS) as error:
        capture_exception(error, {"team_id": team_id, "page_url": page_url})
        return "deferred" if isinstance(error, RETRYABLE_FINDING_ERRORS) else "failed"


def read_page(
    page_url: str,
    docs_url_prefix: str,
    source_path_by_page_key: dict[str, str],
    writer: WriterSettings,
    github: GitHubReader,
) -> str | None:
    source_path = source_path_by_page_key.get(page_url.removeprefix(docs_url_prefix).strip("/"))
    contents_path = repository_contents_path(writer.docs_repository, source_path) if source_path else None
    if contents_path is None:
        return None
    response = read_github_or_none(
        github,
        contents_path,
        endpoint="/repos/{owner}/{repo}/contents/{path}",
        headers={"Accept": "application/vnd.github.raw"},
    )
    return response.text if response is not None else None
