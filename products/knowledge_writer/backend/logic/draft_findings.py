import re
import html
from collections.abc import Mapping, Sequence
from typing import Literal
from uuid import UUID

import structlog

from posthog.dataclasses import frozen
from posthog.models.integration import GitHubIntegration

from products.tasks.backend.facade import api as tasks_facade

from .launch import replace_entry_with
from .records import DraftContent, SourceChange

logger = structlog.get_logger(__name__)

ATTEMPTED_FINDINGS_STATE_KEY = "knowledge_writer_attempted_findings"
MAX_COMMENT_CHARACTERS = 65_536
HIDDEN_FILES_NOTE_CHARACTERS = 100
BACKTICK_RUN = re.compile(r"`+")

FindingStatus = Literal["posted", "already_attempted", "no_github", "failed"]


@frozen
class FindingDelivery:
    pull_request_url: str
    status: FindingStatus
    status_code: int | None = None


@frozen
class SourcePullRequest:
    repository: str
    number: int

    @property
    def key(self) -> str:
        return f"{self.repository.lower()}#{self.number}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repository}/pull/{self.number}"


def deliver_findings(
    github_by_source: Mapping[SourceChange, GitHubIntegration | None],
    content: DraftContent,
    page_urls: Sequence[str],
    *,
    task_id: UUID,
    team_id: int,
) -> list[FindingDelivery]:
    attempted_keys = stored_attempted_keys(task_id, team_id)
    body = finding_body(content, page_urls)
    deliveries: list[FindingDelivery] = []
    for source, github in github_by_source.items():
        if source.repository is None or source.pull_request_number is None:
            continue
        pull_request = SourcePullRequest(repository=source.repository, number=source.pull_request_number)
        if pull_request.key in attempted_keys:
            deliveries.append(FindingDelivery(pull_request_url=pull_request.url, status="already_attempted"))
            continue
        if github is None:
            deliveries.append(FindingDelivery(pull_request_url=pull_request.url, status="no_github"))
            continue
        attempted_keys.append(pull_request.key)
        tasks_facade.update_task_state_entry(
            task_id, team_id, ATTEMPTED_FINDINGS_STATE_KEY, replace_entry_with(list(attempted_keys))
        )
        deliveries.append(post_finding(github, pull_request, body))
    return deliveries


def stored_attempted_keys(task_id: UUID, team_id: int) -> list[str]:
    stored = tasks_facade.read_task_state_entry(task_id, team_id, ATTEMPTED_FINDINGS_STATE_KEY)
    if not isinstance(stored, list):
        return []
    return [key for key in stored if isinstance(key, str)]


def post_finding(github: GitHubIntegration, pull_request: SourcePullRequest, body: str) -> FindingDelivery:
    try:
        commented = github.comment_on_pull_request(pull_request.repository, pull_request.number, body)
    except Exception:
        logger.warning("knowledge_writer_finding_comment_raised", pull_request_url=pull_request.url, exc_info=True)
        commented = {"success": False}
    if commented.get("success"):
        return FindingDelivery(pull_request_url=pull_request.url, status="posted")
    status_code = commented.get("status_code")
    return FindingDelivery(
        pull_request_url=pull_request.url,
        status="failed",
        status_code=status_code if isinstance(status_code, int) else None,
    )


def finding_body(content: DraftContent, page_urls: Sequence[str]) -> str:
    listed_pages = "\n".join(f"- {url}" for url in page_urls)
    introduction = "\n\n".join(
        part
        for part in [
            "### Docs to update",
            "Knowledge Writer read this merged change and found docs it makes out of date.",
            listed_pages,
            "It drafted the docs change below but did not open a docs pull request. "
            "To ship it, apply the change in a docs pull request. If the docs are already right, ignore this comment.",
        ]
        if part
    )
    shown_blocks = blocks_within_limit(introduction, [file_block(drafted_file) for drafted_file in content.files])
    hidden_file_count = content.changed_file_count - len(shown_blocks)
    hidden_files_note = [f"Changed files not shown here: {hidden_file_count}."] if hidden_file_count > 0 else []
    return "\n\n".join([introduction, *shown_blocks, *hidden_files_note])


def blocks_within_limit(introduction: str, file_blocks: Sequence[str]) -> list[str]:
    remaining_characters = MAX_COMMENT_CHARACTERS - len(introduction) - HIDDEN_FILES_NOTE_CHARACTERS
    shown_blocks: list[str] = []
    for block in file_blocks:
        block_characters = len(block) + len("\n\n")
        if block_characters > remaining_characters:
            break
        shown_blocks.append(block)
        remaining_characters -= block_characters
    return shown_blocks


def file_block(drafted_file: dict) -> str:
    patch = str(drafted_file.get("patch") or "")
    longest_backtick_run = max((len(run) for run in BACKTICK_RUN.findall(patch)), default=0)
    fence = "`" * max(3, longest_backtick_run + 1)
    truncated_note = "\n\nThis diff is cut short." if drafted_file.get("is_patch_truncated") else ""
    return (
        f"<details>\n<summary><code>{html.escape(str(drafted_file.get('filename')))}</code></summary>\n\n"
        f"{fence}diff\n{patch}\n{fence}{truncated_note}\n\n</details>"
    )
