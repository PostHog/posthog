import re
from collections.abc import Mapping
from types import ModuleType
from typing import Any

import structlog

from posthog.github.installations import installation_id
from posthog.token_bucket import BucketUnavailable, Budget, consume, refund

from ...merge_check.sources import LandedChange, merged_pull_request_change
from ..feature_flags import WriterFlagUnreadable
from ..logic.docs_feedback_scout import is_scout_run
from ..logic.launch import HEAD_BRANCH_PREFIX
from ..settings import configured_writer_team_id, docs_source, source_repositories, writer_settings
from .contracts import DocsCommandRequest

logger = structlog.get_logger(__name__)

RUN_ID_PATTERN = re.compile(r"^[0-9a-f-]{36}$")
DOCS_FEEDBACK_INTAKE_BUDGET = Budget(burst=5, per_hour=1)


def writer_team_id() -> int | None:
    try:
        writer = writer_settings()
    except WriterFlagUnreadable:
        return None
    return writer.team_id if writer else None


def temporal_client() -> ModuleType:
    from ..temporal import client  # noqa: PLC0415 — keeps temporalio off the facade import path

    return client


def request_docs_for_pull_request(command: DocsCommandRequest, *, team_id: int, waiter_id: str | None) -> None:
    temporal_client().start_command_check(command, team_id=team_id, waiter_id=waiter_id)


def record_docs_feedback_ready(payload: Mapping[str, Any]) -> None:
    run_id = payload.get("run_id")
    team_id = configured_writer_team_id()
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.match(run_id):
        logger.info("knowledge_writer_docs_feedback_skipped", reason="invalid_ping")
        return
    if team_id is None:
        logger.info("knowledge_writer_docs_feedback_skipped", reason="no_writer_team")
        return
    if not is_scout_run(team_id, run_id):
        logger.info("knowledge_writer_docs_feedback_skipped", reason="not_a_scout_run", run_id=run_id)
        return
    budget_key = f"knowledge_writer:docs_feedback_intake_budget:{team_id}"
    decision = consume(budget_key, DOCS_FEEDBACK_INTAKE_BUDGET)
    if isinstance(decision, BucketUnavailable):
        raise DocsFeedbackBudgetUnavailable(decision.error)
    if not decision.allowed:
        logger.warning("knowledge_writer_docs_feedback_skipped", reason="over_budget", run_id=run_id)
        return
    try:
        temporal_client().start_docs_feedback_intake(run_id, team_id=team_id)
    except Exception:
        refund(budget_key, DOCS_FEEDBACK_INTAKE_BUDGET)
        raise


class DocsFeedbackBudgetUnavailable(Exception):
    pass


def record_pull_request_event(payload: Mapping[str, Any]) -> None:
    from ..temporal.client import (  # noqa: PLC0415 — keeps temporalio off the facade import path
        enqueue_reruns_stacked_on,
        signal_pull_request_closed,
    )

    docs_pull_request_number = closed_docs_pull_request_number(payload)
    if docs_pull_request_number is None:
        record_merged_pull_request(payload)
        return
    repository = payload["repository"]["full_name"]
    enqueue_reruns_stacked_on(repository, docs_pull_request_number)
    if is_writer_pull_request(payload):
        signal_pull_request_closed(repository, docs_pull_request_number)
        return
    record_merged_pull_request(payload)


def closed_docs_pull_request_number(payload: Mapping[str, Any]) -> int | None:
    configured_docs = docs_source()
    repository = (payload.get("repository") or {}).get("full_name")
    number = (payload.get("pull_request") or {}).get("number")
    if configured_docs is None or payload.get("action") != "closed" or not isinstance(number, int):
        return None
    if not isinstance(repository, str) or repository.lower() != configured_docs.docs_repository.lower():
        return None
    return number


def is_writer_pull_request(payload: Mapping[str, Any]) -> bool:
    head = payload["pull_request"].get("head") or {}
    head_repository = (head.get("repo") or {}).get("full_name")
    head_branch = head.get("ref")
    repository = payload["repository"]["full_name"]
    if not isinstance(head_repository, str) or head_repository.lower() != repository.lower():
        return False
    return isinstance(head_branch, str) and head_branch.startswith(HEAD_BRANCH_PREFIX)


def record_merged_pull_request(payload: Mapping[str, Any]) -> None:
    from ..temporal.client import start_merge_check  # noqa: PLC0415 — keeps temporalio off the facade import path

    watched_repositories = source_repositories()
    change = merged_pull_request_change(payload, watched_repositories)
    team_id = configured_writer_team_id()
    delivery_installation_id = installation_id(dict(payload))
    if change is None or team_id is None or delivery_installation_id is None:
        _log_skipped_merge_delivery(payload, watched_repositories, reason=_merge_delivery_skip_reason(change, team_id))
        return
    start_merge_check(change, team_id=team_id, installation_id=delivery_installation_id)


def _merge_delivery_skip_reason(change: LandedChange | None, team_id: int | None) -> str:
    if change is None:
        return "not_a_source_merge"
    if team_id is None:
        return "no_writer_team"
    return "no_installation"


def _log_skipped_merge_delivery(
    payload: Mapping[str, Any], watched_repositories: tuple[str, ...], *, reason: str
) -> None:
    pull_request = payload.get("pull_request") or {}
    repository = (payload.get("repository") or {}).get("full_name")
    is_watched_repository = isinstance(repository, str) and repository.lower() in {
        name.lower() for name in watched_repositories
    }
    if not is_watched_repository or payload.get("action") != "closed" or pull_request.get("merged") is not True:
        return
    logger.info(
        "knowledge_writer_merge_delivery_skipped",
        repository=repository,
        pull_request_number=pull_request.get("number"),
        reason=reason,
    )
