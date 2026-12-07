import json
import dataclasses
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any
from uuid import UUID

from django.db import IntegrityError, connection

import structlog
from pydantic import TypeAdapter, ValidationError

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.models.team import Team

from products.tasks.backend.facade import api as tasks_facade

from ...merge_check.sources import GitHubReader, LandedChange, read_diff_by_path
from ..facade.contracts import AdapterVerdict, IntakeOutcome, InvalidAdapterVerdict
from ..facade.enums import DocsRequestSource
from ..feature_flags import is_agent_launch_enabled, is_facts_brief_flag_enabled
from ..settings import WriterSettings, writer_settings
from . import facts_limits
from .caps import (
    OPEN_PULL_REQUEST_CAP,
    WriterCapReached,
    alert_cap_reached,
    cap_for,
    daily_run_cap_reached,
    in_flight_task_ids,
)
from .grounding import UNREAD_PULL_REQUEST_NUMBER, read_source_diffs
from .launch import docs_url_path_of, routed_page_keys_of, rules_file_paths, start_writer
from .pull_requests import (
    FREE_PAGES,
    GITHUB_READ_ERRORS,
    OpenDocsPullRequest,
    OpenPullRequestsUnavailable,
    PageClaim,
    WriterPullRequestFailed,
    author_opt_in_state,
    capture_writer_event,
    close_pull_request_to_rerun,
    docs_github,
    is_stacked_rerun_wanted,
    open_docs_pull_requests,
    open_pull_request_page_claim,
    source_github,
    source_github_by_change,
    source_repository_github,
    stacked_task_ids_by_pull_request,
    stored_published_pull_request,
)
from .records import (
    BASE_SHA_STATE_KEY,
    LEGACY_HELD_REQUESTS_STATE_KEY,
    PULL_REQUEST_STATE_KEY,
    DocsRequest,
    SourceChange,
    batched_request_state_key,
    source_change_of,
    stacked_on_state_key,
    stored_request,
    task_request,
    with_withheld_fields,
)
from .routing import PageRouting, route_request
from .server_commit import DocsCommitFailed, base_tree, docs_branch_head
from .writer_change import docs_folders_of

logger = structlog.get_logger(__name__)

VERDICT_EVENT = "knowledge_writer verdict"
MAX_RULES_FILE_BYTES = 256 * 1024
MAX_RULES_TOTAL_BYTES = 1024 * 1024
DOCS_READ_ERRORS = (*GITHUB_READ_ERRORS, OpenPullRequestsUnavailable, DocsCommitFailed)

_verdict_validator = TypeAdapter(AdapterVerdict)


def parse_verdict(payload: object) -> AdapterVerdict:
    try:
        return _verdict_validator.validate_python(payload)
    except (ValidationError, ValueError) as error:
        raise InvalidAdapterVerdict(str(error)) from error


def submit(payload: object, *, team_id: int) -> IntakeOutcome:
    verdict = parse_verdict(payload)
    outcome = intake_outcome(verdict, team_id=team_id, decide=launch_outcome)
    log_intake_outcome(verdict, outcome, team_id=team_id)
    return outcome


def submit_to_queue(payload: object, *, team_id: int, enqueue: Callable[[DocsRequest], None]) -> IntakeOutcome:
    def queued_outcome(verdict: AdapterVerdict, writer: WriterSettings, team_id: int) -> IntakeOutcome:
        if verdict.request is None:
            return IntakeOutcome(status="no_docs")
        refusal = launch_refusal(verdict.request, writer, Team.objects.get(id=team_id))
        if refusal is not None:
            return refusal
        enqueue(verdict.request)
        return IntakeOutcome(status="queued")

    verdict = parse_verdict(payload)
    outcome = intake_outcome(verdict, team_id=team_id, decide=queued_outcome)
    log_intake_outcome(verdict, outcome, team_id=team_id)
    return outcome


def log_intake_outcome(verdict: AdapterVerdict, outcome: IntakeOutcome, *, team_id: int) -> None:
    logger.info(
        "knowledge_writer_intake_outcome",
        source=verdict.source,
        subject_id=verdict.subject_id,
        team_id=team_id,
        failure_reason=verdict.failure_reason,
        dedupe_id=verdict.request.dedupe_id if verdict.request else None,
        status=outcome.status,
        task_id=str(outcome.task_id) if outcome.task_id else None,
    )


class WriterLaunchDeferred(Exception):
    pass


def intake_outcome(
    verdict: AdapterVerdict, *, team_id: int, decide: Callable[[AdapterVerdict, WriterSettings, int], IntakeOutcome]
) -> IntakeOutcome:
    writer = writer_settings()
    if writer is None or writer.team_id != team_id:
        return IntakeOutcome(status="unconfigured")
    outcome = decide(verdict, writer, team_id)
    capture_verdict(verdict, team_id=team_id)
    return outcome


def launch_outcome(verdict: AdapterVerdict, writer: WriterSettings, team_id: int) -> IntakeOutcome:
    if verdict.request is None:
        return IntakeOutcome(status="no_docs")
    return launch_request(verdict.request, writer, team_id=team_id)


def read_facts_source_diff(github: GitHubReader | None, source: SourceChange) -> str | None:
    if github is None or source.repository is None or source.commit_sha is None:
        return None
    try:
        landed = LandedChange(
            repository=source.repository,
            after=source.commit_sha,
            pull_request_number=UNREAD_PULL_REQUEST_NUMBER,
        )
        diff_by_path = read_diff_by_path(github, landed, max_diff_bytes=facts_limits.MAX_PRECHECK_DIFF_BYTES)
    except Exception:
        logger.warning("knowledge_writer_facts_source_diff_failed", commit_sha=source.commit_sha, exc_info=True)
        return None
    chunks: list[str] = []
    for rel_path, patch_text in diff_by_path.items():
        body = patch_text if patch_text.endswith("\n") else f"{patch_text}\n"
        norm_rel = rel_path.lstrip("/")
        chunks.append(body if body.startswith("diff --git ") else f"diff --git a/{norm_rel} b/{norm_rel}\n{body}")
    return "".join(chunks) or None


@frozen
class QueuedLaunch:
    request: DocsRequest
    replacing_task_id: UUID | None = None


@frozen
class BatchLaunch:
    outcome: IntakeOutcome
    held_back_dedupe_ids: tuple[str, ...] = ()


@frozen
class RoutedLaunch:
    queued: QueuedLaunch
    routing: PageRouting


def queued_launch(
    serialized_request: str, *, withheld_fields: Mapping[str, Any], replacing_task_id: UUID | None
) -> QueuedLaunch:
    request = with_withheld_fields(stored_request(json.loads(serialized_request)), withheld_fields)
    return QueuedLaunch(request=request, replacing_task_id=replacing_task_id)


def launch_queued_requests(queued: Sequence[QueuedLaunch], *, team_id: int) -> BatchLaunch:
    writer = writer_settings()
    if writer is None or writer.team_id != team_id:
        return BatchLaunch(outcome=IntakeOutcome(status="unconfigured"))
    launched = batch_already_running(queued, writer) or launch_batch(queued, writer, team_id=team_id)
    if launched.outcome.status == "duplicate":
        launched = batch_already_running(queued, writer) or launched
    logger.info(
        "knowledge_writer_queue_launch",
        team_id=team_id,
        dedupe_ids=[launch.request.dedupe_id for launch in queued],
        held_back_dedupe_ids=list(launched.held_back_dedupe_ids),
        status=launched.outcome.status,
        task_id=str(launched.outcome.task_id) if launched.outcome.task_id else None,
    )
    return launched


def batch_already_running(queued: Sequence[QueuedLaunch], writer: WriterSettings) -> BatchLaunch | None:
    task_ids_by_dedupe_id = {
        launch.request.dedupe_id: request_task_ids(
            launch.request.dedupe_id, writer, replacing_task_id=launch.replacing_task_id
        )
        for launch in queued
    }
    running_task_ids = in_flight_task_ids(writer).intersection(set().union(*task_ids_by_dedupe_id.values()))
    if not running_task_ids:
        return None
    return BatchLaunch(
        outcome=IntakeOutcome(status="started", task_id=next(iter(running_task_ids))),
        held_back_dedupe_ids=tuple(dedupe_id for dedupe_id, task_ids in task_ids_by_dedupe_id.items() if not task_ids),
    )


def request_task_ids(dedupe_id: str, writer: WriterSettings, *, replacing_task_id: UUID | None = None) -> set[UUID]:
    batch_task_ids = tasks_facade.owner_origin_task_ids_with_state_entry(
        team_id=writer.team_id,
        created_by_id=writer.user_id,
        origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER,
        key=batched_request_state_key(dedupe_id),
    )
    own_task = tasks_facade.get_task_by_origin_key(writer.team_id, dedupe_id, include_latest_run=False)
    own_task_ids = set() if own_task is None else {own_task.id}
    return (batch_task_ids | own_task_ids) - {replacing_task_id}


def release_request(dedupe_id: str, writer: WriterSettings) -> None:
    for task_id in request_task_ids(dedupe_id, writer):
        tasks_facade.update_task_state_entry(
            task_id, writer.team_id, batched_request_state_key(dedupe_id), lambda _stored: (None, None)
        )
    tasks_facade.release_task_origin_key(writer.team_id, dedupe_id)


def is_launch_shadowed(request: DocsRequest, team: Team) -> bool:
    if request.source == DocsRequestSource.FACTS_BRIEF and not is_facts_brief_flag_enabled(team):
        return True
    return not is_agent_launch_enabled(team)


def launch_refusal(
    request: DocsRequest, writer: WriterSettings, team: Team, *, replacing_task_id: UUID | None = None
) -> IntakeOutcome | None:
    task_ids = request_task_ids(request.dedupe_id, writer, replacing_task_id=replacing_task_id)
    if task_ids:
        return IntakeOutcome(status="duplicate", task_id=next(iter(task_ids)))
    if is_launch_shadowed(request, team):
        return IntakeOutcome(status="shadow")
    if daily_run_cap_reached(writer, request.source):
        alert_cap_reached("daily_run", team_id=team.id, dedupe_id=request.dedupe_id)
        return IntakeOutcome(status="capped")
    return None


def launch_request(
    request: DocsRequest,
    writer: WriterSettings,
    *,
    team_id: int,
    replacing_task_id: UUID | None = None,
) -> IntakeOutcome:
    launch = QueuedLaunch(request=request, replacing_task_id=replacing_task_id)
    return launch_batch((launch,), writer, team_id=team_id).outcome


def launch_batch(queued: Sequence[QueuedLaunch], writer: WriterSettings, *, team_id: int) -> BatchLaunch:
    team = Team.objects.get(id=team_id)
    outcome = IntakeOutcome(status="duplicate")
    routed: list[RoutedLaunch] = []
    for launch in queued:
        refusal = launch_refusal(launch.request, writer, team, replacing_task_id=launch.replacing_task_id)
        routing = (
            None
            if refusal
            else route_request(launch.request, team_id=team_id, github=source_repository_github(team_id))
        )
        if routing is not None and routing.is_every_page_in_source_repository:
            refusal = IntakeOutcome(status="docs_in_source_repo")
        if routing is None or refusal is not None:
            outcome = refusal or outcome
            logger.info(
                "knowledge_writer_request_refused",
                team_id=team_id,
                dedupe_id=launch.request.dedupe_id,
                status=outcome.status,
            )
            continue
        routed.append(RoutedLaunch(queued=launch, routing=routing))
    try:
        routed = [routed_launch for routed_launch in routed if is_still_wanted(routed_launch.queued, writer)]
        if not routed:
            return BatchLaunch(outcome=outcome)
        base_sha = docs_base_sha(writer)
        open_pull_requests = open_docs_pull_requests(writer)
    except (*DOCS_READ_ERRORS, WriterPullRequestFailed) as error:
        raise WriterLaunchDeferred("the docs repository could not be read") from error
    if base_sha is None:
        return BatchLaunch(outcome=IntakeOutcome(status="unconfigured"))
    if open_pull_requests is None:
        requests = [routed_launch.queued.request for routed_launch in routed]
        return BatchLaunch(outcome=capped_outcome("open_pull_request_lookup", requests, team.id))
    withdrawn_numbers = withdrawn_pull_request_numbers(routed, writer)
    open_pull_requests = [
        listed
        for listed in open_pull_requests
        if listed.writer_pull_request is None or listed.writer_pull_request.number not in withdrawn_numbers
    ]
    stacked_numbers = stacked_task_ids_by_pull_request(writer).keys()
    claimable = [listed for listed in open_pull_requests if not is_retargeted_stack(listed, stacked_numbers)]
    claims = [page_claim_of(routed_launch, claimable, writer) for routed_launch in routed]
    batch = [
        routed_launch
        for routed_launch, claim in zip(routed, claims)
        if routed_launch is routed[0] or (claim == claims[0] and is_batchable(routed[0], routed_launch))
    ]
    held_back_dedupe_ids = tuple(
        routed_launch.queued.request.dedupe_id for routed_launch in routed if routed_launch not in batch
    )
    listed_open_count = sum(1 for listed in open_pull_requests if listed.writer_pull_request is not None)
    started = launch_routed_batch(batch, writer, claims[0], base_sha, listed_open_count, team=team)
    return BatchLaunch(outcome=started, held_back_dedupe_ids=held_back_dedupe_ids)


def is_still_wanted(queued: QueuedLaunch, writer: WriterSettings) -> bool:
    if queued.replacing_task_id is None or is_stacked_rerun_wanted(queued.replacing_task_id, writer):
        return True
    logger.info("knowledge_writer_rerun_not_needed", team_id=writer.team_id, dedupe_id=queued.request.dedupe_id)
    return False


def withdrawn_pull_request_numbers(routed: Sequence[RoutedLaunch], writer: WriterSettings) -> set[int]:
    published = [
        stored_published_pull_request(routed_launch.queued.replacing_task_id, writer.team_id)
        for routed_launch in routed
        if routed_launch.queued.replacing_task_id is not None
    ]
    return {pull_request.number for pull_request in published if pull_request is not None}


def is_retargeted_stack(listed: OpenDocsPullRequest, stacked_numbers: Collection[int]) -> bool:
    writer_pull_request = listed.writer_pull_request
    is_on_default_branch = listed.stacked_base_branch is None
    return writer_pull_request is not None and is_on_default_branch and writer_pull_request.number in stacked_numbers


def page_claim_of(
    routed_launch: RoutedLaunch, open_pull_requests: Sequence[OpenDocsPullRequest], writer: WriterSettings
) -> PageClaim:
    if routed_launch.queued.request.product_slug:
        return FREE_PAGES
    return open_pull_request_page_claim(
        routed_page_keys_of(routed_launch.routing, docs_url_path_of(writer)),
        open_pull_requests,
        docs_folders_of(writer, routed_launch.queued.request.docs_content_root),
        [routed_launch.queued.request.source_url],
        is_docs_feedback(routed_launch.queued.request),
    )


def is_batchable(lead: RoutedLaunch, other: RoutedLaunch) -> bool:
    lead_request, other_request = lead.queued.request, other.queued.request
    if lead_request.docs_content_root != other_request.docs_content_root:
        return False
    if bool(lead.routing.page_urls) != bool(other.routing.page_urls):
        return False
    if is_docs_feedback(lead_request) or is_docs_feedback(other_request):
        return False
    if lead_request.product_slug or other_request.product_slug:
        return False
    lead_opt_in = author_opt_in_state(lead_request.source_author_login)
    return lead_opt_in is not None and lead_opt_in == author_opt_in_state(other_request.source_author_login)


def is_docs_feedback(request: DocsRequest) -> bool:
    return request.source == DocsRequestSource.DOCS_FEEDBACK


def launch_routed_batch(
    batch: Sequence[RoutedLaunch],
    writer: WriterSettings,
    claim: PageClaim,
    base_sha: str,
    listed_open_count: int,
    *,
    team: Team,
) -> IntakeOutcome:
    requests = [routed_launch.queued.request for routed_launch in batch]
    request = requests[0]
    page_urls = tuple(dict.fromkeys(url for routed_launch in batch for url in routed_launch.routing.page_urls))
    routing = PageRouting(page_urls=page_urls)
    try:
        rules_text_by_path = docs_rules_texts(writer, base_sha, rules_file_paths(request, routing, writer))
        joined_head_branch = claim.joined.pull_request.head_branch if claim.joined is not None else None
        if is_open_pull_request_cap_reached(writer, listed_open_count, joined_head_branch, request.source):
            return capped_outcome("open_pull_request", requests, team.id)
        for routed_launch in batch:
            if routed_launch.queued.replacing_task_id is not None:
                close_pull_request_to_rerun(routed_launch.queued.replacing_task_id, writer)
    except (*DOCS_READ_ERRORS, WriterPullRequestFailed) as error:
        raise WriterLaunchDeferred("the docs repository could not be read or changed") from error
    source_change = source_change_of(request)
    facts_source_diff = (
        read_facts_source_diff(source_github(team.id, source_change, writer.docs_repository), source_change)
        if request.product_slug and request.facts_base_sha
        else None
    )
    try:
        task_id = start_writer(
            request,
            routing,
            team=team,
            writer=writer,
            base_sha=claim.start_sha or base_sha,
            default_sha=base_sha,
            source_diff=read_source_diffs(source_github_by_change(team.id, requests, writer.docs_repository)),
            facts_source_diff=facts_source_diff,
            rules_text_by_path=rules_text_by_path,
            before_task_create=lambda: admit_launch(
                writer,
                listed_open_count,
                tuple(
                    routed_launch.queued.request.dedupe_id
                    for routed_launch in batch
                    if routed_launch.queued.replacing_task_id is not None
                ),
                request.source,
                joined_head_branch=joined_head_branch,
            ),
            joined_pull_request=claim.joined.pull_request if claim.joined is not None else None,
            stacked_pull_request=claim.stacked,
            extra_requests=requests[1:],
            product_slug=request.product_slug,
            facts_base_sha=request.facts_base_sha,
            facts_branch=request.facts_branch,
        )
    except WriterCapReached:
        return capped_outcome("open_pull_request", requests, team.id)
    except IntegrityError:
        return IntakeOutcome(status="duplicate")
    return IntakeOutcome(status="started", task_id=task_id)


def capped_outcome(cap: str, requests: Sequence[DocsRequest], team_id: int) -> IntakeOutcome:
    for request in requests:
        alert_cap_reached(cap, team_id=team_id, dedupe_id=request.dedupe_id)
    return IntakeOutcome(status="capped")


@frozen
class WriterRunTask:
    task_id: UUID
    docs_repository: str


def writer_task_of_run(task_run_id: UUID, *, team_id: int) -> WriterRunTask | None:
    run = tasks_facade.get_task_run(task_run_id, team_id)
    if run is None or run.task_origin_product != tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER:
        return None
    launched_on = tasks_facade.get_task_repository_state(run.task_id, team_id, run.created_by_id)
    if launched_on is None or not launched_on.repository:
        return None
    return WriterRunTask(task_id=run.task_id, docs_repository=launched_on.repository)


def task_ids_stacked_on(docs_repository: str, pull_request_number: int, *, team_id: int, user_id: int) -> set[UUID]:
    return tasks_facade.owner_origin_task_ids_with_state_entry(
        team_id=team_id,
        created_by_id=user_id,
        origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER,
        key=stacked_on_state_key(docs_repository, pull_request_number),
    )


def relaunch_run_without_base(task_run_id: UUID, *, team_id: int) -> bool:
    writer = writer_settings()
    run = tasks_facade.get_task_run(task_run_id, team_id)
    if writer is None or writer.team_id != team_id or run is None:
        return False
    if run.task_origin_product != tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER:
        return False
    if tasks_facade.read_task_state_entry(run.task_id, team_id, BASE_SHA_STATE_KEY) is not None:
        return False
    if tasks_facade.read_task_state_entry(run.task_id, team_id, PULL_REQUEST_STATE_KEY) is not None:
        return False
    try:
        request = task_request(run.task_id, team_id)
    except ValidationError:
        return False
    outcome = launch_request(request, writer, team_id=team_id, replacing_task_id=run.task_id)
    logger.info(
        "knowledge_writer_run_relaunched",
        task_run_id=str(task_run_id),
        team_id=team_id,
        dedupe_id=request.dedupe_id,
        status=outcome.status,
        task_id=str(outcome.task_id) if outcome.task_id else None,
    )
    return outcome.status in ("started", "duplicate")


def drain_legacy_held_requests() -> None:
    writer = writer_settings()
    if writer is None:
        return
    held_task_ids = tasks_facade.owner_origin_task_ids_with_state_entry(
        team_id=writer.team_id,
        created_by_id=writer.user_id,
        origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER,
        key=LEGACY_HELD_REQUESTS_STATE_KEY,
    )
    for task_id in held_task_ids:
        if not relaunch_requests_held_on(task_id, writer):
            return


def relaunch_requests_held_on(task_id: UUID, writer: WriterSettings) -> bool:
    held = tasks_facade.read_task_state_entry(task_id, writer.team_id, LEGACY_HELD_REQUESTS_STATE_KEY)
    for entry in held if isinstance(held, list) else []:
        if not is_held_entry_settled(task_id, entry, writer):
            return False
        remove_held_entry(task_id, entry, writer.team_id)
    return True


def is_held_entry_settled(task_id: UUID, entry: object, writer: WriterSettings) -> bool:
    log = logger.bind(held_on_task_id=str(task_id), team_id=writer.team_id)
    try:
        request = stored_request(entry)
    except ValidationError:
        log.warning("knowledge_writer_held_request_unreadable")
        return True
    try:
        outcome = launch_request(request, writer, team_id=writer.team_id)
    except Exception as error:
        log.warning("knowledge_writer_held_request_failed", error_type=type(error).__name__)
        capture_exception(error, {"team_id": writer.team_id, "dedupe_id": request.dedupe_id})
        return False
    log.info("knowledge_writer_held_request_launched", dedupe_id=request.dedupe_id, status=outcome.status)
    return outcome.status not in ("capped", "shadow")


def remove_held_entry(task_id: UUID, entry: object, team_id: int) -> None:
    def remove(current: object) -> tuple[object, None]:
        held = current if isinstance(current, list) else []
        return [kept for kept in held if kept != entry] or None, None

    tasks_facade.update_task_state_entry(task_id, team_id, LEGACY_HELD_REQUESTS_STATE_KEY, remove)


def is_open_pull_request_cap_reached(
    writer: WriterSettings, open_pull_request_count: int, joined_head_branch: str | None, source: DocsRequestSource
) -> bool:
    if joined_head_branch is not None:
        return False
    return open_pull_request_count + len(in_flight_task_ids(writer)) >= cap_for(source, OPEN_PULL_REQUEST_CAP)


def admit_launch(
    writer: WriterSettings,
    open_pull_request_count: int,
    replaced_dedupe_ids: Sequence[str],
    source: DocsRequestSource,
    *,
    joined_head_branch: str | None = None,
) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"knowledge-writer-open-pull-request-cap:{writer.team_id}:{writer.user_id}"],
        )
    if is_open_pull_request_cap_reached(writer, open_pull_request_count, joined_head_branch, source):
        raise WriterCapReached("open_pull_request")
    for dedupe_id in replaced_dedupe_ids:
        release_request(dedupe_id, writer)


def docs_base_sha(writer: WriterSettings) -> str | None:
    github = docs_github(writer.team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        return None
    return docs_branch_head(github, writer.docs_repository)


def docs_rules_texts(writer: WriterSettings, base_sha: str, rules_paths: frozenset[str]) -> dict[str, str]:
    github = docs_github(writer.team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        return {}
    texts = base_tree(github, writer.docs_repository, base_sha, rules_paths, max_text_bytes=MAX_RULES_FILE_BYTES).texts
    kept_texts: dict[str, str] = {}
    kept_bytes = 0
    for path in sorted(texts, key=lambda rules_path: (rules_path.count("/"), rules_path)):
        text = texts[path]
        if text is None or kept_bytes + len(text.encode()) > MAX_RULES_TOTAL_BYTES:
            continue
        kept_texts[path] = text
        kept_bytes += len(text.encode())
    return kept_texts


def capture_verdict(verdict: AdapterVerdict, *, team_id: int) -> None:
    request = verdict.request
    trace = verdict.trace
    capture_writer_event(
        VERDICT_EVENT,
        team_id=team_id,
        event_key=f"{verdict.source}:{verdict.subject_id}:{verdict.check_id}",
        failure_log="knowledge_writer_verdict_capture_failed",
        properties={
            "source": verdict.source,
            "subject_id": verdict.subject_id,
            "needs_docs": verdict.needs_docs,
            "reason": verdict.reason,
            "failure_reason": verdict.failure_reason,
            "change_kind": request.change_kind if request else None,
            "repository": trace.repository if trace else None,
            "pull_request_number": trace.pull_request_number if trace else None,
            "low_confidence": trace.low_confidence if trace else False,
            "criteria": [dataclasses.asdict(row) for row in trace.criteria] if trace else [],
            "dedupe_id": request.dedupe_id if request else None,
            "requested_by": request.requested_by if request else None,
            "requested_by_user_id": request.requested_by_user_id if request else None,
            "team_id": team_id,
        },
    )
