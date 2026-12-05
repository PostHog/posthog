"""Scheduled entrypoints for the AEO citation runner.

The dispatcher covers the teams with active prompts whose organization is active,
approved AI data processing, and is in the `aeo-citation-tracking` flag. Only people
with the early-access flag can add or turn on prompts. Each eligible team gets its own
long-running task so one slow team can't block another and a worker restart only
loses one team's in-flight run.

A run takes hours and a worker rollout kills it part way, so beat dispatches
several times a day and the runner skips the prompts a killed run already
covered. A per-team lease stops two dispatches from running at once.
"""

from __future__ import annotations

import time
import datetime as dt
import threading
import contextlib
from collections.abc import Iterator

from django.db import InterfaceError, OperationalError
from django.utils import timezone

import structlog
from celery import Task, shared_task
from redis.exceptions import LockError, LockNotOwnedError
from redis.lock import Lock

from posthog.celery_queues import CeleryQueue
from posthog.models.scoping import team_scope
from posthog.models.team import Team
from posthog.ph_client import feature_enabled_or_false
from posthog.redis import get_client
from posthog.scoping_audit import skip_team_scope_audit

from products.aeo.backend import auto_setup, jev, keyword_suggestions, run_stop, shadow, suggestions
from products.aeo.backend.catalog import recompute_own_citations, sync_brands_from_run
from products.aeo.backend.check_brands import enrich_check_brands, enrich_lock, has_stale_brands, has_unresolved_checks
from products.aeo.backend.check_keywords import enrich_check_keywords, has_pending_keyword_rows, keyword_enrich_lock
from products.aeo.backend.credits import out_of_ai_credits
from products.aeo.backend.facade.contracts import (
    AEO_CITATION_TRACKING_FLAG,
    SETUP_PROMPT_COUNT,
    KeywordSuggestionRequest,
    PromptSuggestionRequest,
    SetupRequest,
)
from products.aeo.backend.facts import (
    backfill_answer_snippets,
    backfill_facts,
    has_checks_without_answer_snippet,
    has_checks_without_facts,
)
from products.aeo.backend.models import AEOCitationCheck, AEOPrompt
from products.aeo.backend.run_stats import has_pending_run_stats, request_open_run_stats, write_pending_run_stats
from products.aeo.backend.runner import run_citation_checks
from products.aeo.backend.temporal.brand_sentiment import start_backlog_sentiment_scoring

logger = structlog.get_logger(__name__)


# A full run covers the whole prompt set: each prompt makes one web-search call per
# engine (about a minute each), AEO_RUN_CONCURRENCY prompts at a time. Ten hours
# leaves headroom for a slow day and still ends a hung run well before the next
# daily dispatch.
RUN_SOFT_TIME_LIMIT_SECONDS = 10 * 60 * 60
RUN_TIME_LIMIT_SECONDS = RUN_SOFT_TIME_LIMIT_SECONDS + 300
SUGGESTION_SOFT_TIME_LIMIT_SECONDS = 6 * 60
SUGGESTION_TIME_LIMIT_SECONDS = SUGGESTION_SOFT_TIME_LIMIT_SECONDS + 60

# The per-team lease is short and renewed by a side thread while the run is alive, instead of
# lasting the whole time limit. A worker that outlives its termination grace period is SIGKILLed,
# which skips every `finally`, so a lease as long as the time limit would block the catch-up
# dispatches for the rest of the day. Renewal does not depend on prompts completing, so a run
# stalled on slow engine retries keeps its lease.
RUN_LEASE_SECONDS = 10 * 60
RUN_LEASE_RENEW_SECONDS = 60
RUN_LEASE_WAIT_RETRIES = 40
RUN_LEASE_WAIT_SECONDS = 15

# One recompute per team at a time. The lock outlives the time limit, so a killed task cannot leave
# two passes writing the same checks.
RECOMPUTE_SOFT_TIME_LIMIT_SECONDS = 20 * 60
RECOMPUTE_TIME_LIMIT_SECONDS = RECOMPUTE_SOFT_TIME_LIMIT_SECONDS + 60
RECOMPUTE_LOCK_SECONDS = RECOMPUTE_TIME_LIMIT_SECONDS + 60
RECOMPUTE_RETRY_SECONDS = 60
# The brand rows pass reads every stored answer of a team once on a backfill, so it gets the same budget.
ENRICH_SOFT_TIME_LIMIT_SECONDS = RECOMPUTE_SOFT_TIME_LIMIT_SECONDS
ENRICH_TIME_LIMIT_SECONDS = ENRICH_SOFT_TIME_LIMIT_SECONDS + 60
ENRICH_LOCK_SECONDS = ENRICH_TIME_LIMIT_SECONDS + 60


def citation_tracking_enabled(team: Team) -> bool:
    """Shared by the dispatcher and the per-team task so a task queued directly cannot skip the gate."""
    organization = team.organization
    if not organization.is_active or organization.is_pending_deletion:
        return False
    if not organization.is_ai_data_processing_approved:
        return False
    # No person is behind this scheduled run; the team UUID keeps the flag call
    # well-formed and the organization group lets the flag target teams.
    return feature_enabled_or_false(
        AEO_CITATION_TRACKING_FLAG,
        str(team.uuid),
        groups={"organization": str(team.organization_id)},
        group_properties={"organization": {"id": str(team.organization_id)}},
    )


def citation_checks_can_run(team: Team) -> bool:
    if not citation_tracking_enabled(team):
        logger.info("aeo_citation_task_flag_disabled", team_id=team.id)
        return False
    if out_of_ai_credits(team):
        logger.info("aeo_citation_run_skipped_no_credits", team_id=team.id)
        return False
    return True


def sentiment_scoring_can_run(team: Team) -> bool:
    """The gate for sentiment scoring. The dispatcher checks it before it starts a backlog workflow, and every pass
    checks it again: a backlog workflow continues as new without the dispatcher, and a run's pass starts hours after
    the run's own gate."""
    if not AEOPrompt.objects.for_team(team.id).filter(active=True, archived_at__isnull=True).exists():
        return False
    return citation_tracking_enabled(team)


def _teams_with_active_prompts() -> list[Team]:
    active = AEOPrompt.objects.unscoped().filter(active=True, archived_at__isnull=True).values("team_id")
    return list(Team.objects.filter(id__in=active).select_related("organization").order_by("id"))


@shared_task(ignore_result=True)
@skip_team_scope_audit  # Team is the tenant, not tenant data; the per-team gate scopes what follows
def run_aeo_citation_checks_task() -> None:
    """Beat entrypoint: fan out one runner task per team with active prompts that passes the gate."""
    for team in _teams_with_active_prompts():
        if citation_checks_can_run(team):
            run_aeo_citation_checks_for_team_task.delay(team.id, queued_at=time.time())


@shared_task(ignore_result=True)
@skip_team_scope_audit  # Team is the tenant, not tenant data; the per-team gate scopes what follows
def score_aeo_sentiment_backlog_task() -> None:
    """Beat entrypoint: scores each enabled team's unscored answers, so answers that no run's scoring
    covered (a failed pass, or ones recorded before scoring existed) don't wait for the next run."""
    for team in _teams_with_active_prompts():
        if not sentiment_scoring_can_run(team):
            continue
        try:
            start_backlog_sentiment_scoring(team.id)
        except Exception:
            logger.exception("aeo_sentiment_backlog_start_failed", team_id=team.id)


@shared_task(ignore_result=True)
@skip_team_scope_audit  # Team is the tenant, not tenant data; the per-team gate scopes what follows
def start_pending_aeo_passes_task() -> None:
    """Beat entrypoint: start the passes that wait for each enabled team, such as a brand pass whose enqueue
    failed after an edit. It computes no stored result: each pass stores them when it finishes."""
    for team in _teams_with_active_prompts():
        if citation_tracking_enabled(team):
            start_pending_aeo_passes_for_team_task.delay(team.id)


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
@skip_team_scope_audit  # Team is the tenant; the reads go through AEOCitationCheck.objects.for_team
def start_pending_aeo_passes_for_team_task(team_id: int) -> None:
    try:
        team = Team.objects.select_related("organization").get(id=team_id)
    except Team.DoesNotExist:
        return
    # The task can wait in the queue behind long runs, so the gate may have closed since the beat checked it.
    if not citation_tracking_enabled(team):
        return
    # A long run shows its checks every sweep, and a run stopped before its last step gets its stats.
    request_open_run_stats(team.id, run_live=run_stop.checks_running(team.id))
    _start_pending_pass(team.id)


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
@skip_team_scope_audit  # Team is the tenant; the reads go through AEOCitationCheck.objects.for_team
def refresh_aeo_stored_results_for_team_task(team_id: int) -> None:
    """Store the views the page opens on. The reconcile and the brand and keyword passes start it when they
    finish, so the views are computed once for each change and never when nothing changed."""
    # The facade imports this module for its tasks, so the import cannot sit at the top.
    from products.aeo.backend.facade.api import refresh_stored_results  # noqa: PLC0415 -- breaks an import cycle

    try:
        team = Team.objects.get(id=team_id)
    except Team.DoesNotExist:
        return
    if _start_pending_pass(team.id):
        return
    refresh_stored_results(team.id, timezone_name=team.timezone)


def _start_pending_pass(team_id: int) -> bool:
    """Start the first pass the team's stored values wait for, and say whether one was started. Each pass
    starts the refresh again when it finishes."""
    # No count reads the snippet, so its backfill runs beside the other passes rather than ahead of them.
    if has_checks_without_answer_snippet(team_id):
        backfill_aeo_answer_snippets_task.delay(team_id)
    # Checks recorded before the stored flag or the fact rows existed would read as empty. The
    # reconcile fills both, so a deploy needs no manual backfill.
    # The oldest check tells for the flag: the reconcile fills every check without one together.
    oldest = AEOCitationCheck.objects.for_team(team_id).order_by("created_at", "id")
    if list(oldest.values_list("prompt_branded", flat=True)[:1]) == [None] or has_checks_without_facts(team_id):
        recompute_aeo_own_citations_task.delay(team_id)
        return True
    # Checks without brand rows, or brands whose rows predate an edit, would read as not named.
    if has_unresolved_checks(team_id) or has_stale_brands(team_id):
        enrich_aeo_check_brands_task.delay(team_id)
        return True
    # A keyword whose history is not matched yet, or a check without its keyword rows, would read as unused.
    if has_pending_keyword_rows(team_id):
        enrich_aeo_check_keywords_task.delay(team_id)
        return True
    # A run whose checks or brand rows changed since its stats were written would count the old ones.
    if has_pending_run_stats(team_id):
        write_aeo_run_stats_task.delay(team_id)
        return True
    return False


@shared_task(
    bind=True,
    ignore_result=True,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=RUN_SOFT_TIME_LIMIT_SECONDS,
    time_limit=RUN_TIME_LIMIT_SECONDS,
    # Celery's default of 3 would end a first run's wait for the lease long before the 40 tries it is allowed.
    max_retries=RUN_LEASE_WAIT_RETRIES,
)
@skip_team_scope_audit  # Team is the tenant, not tenant data; prompts are read via AEOPrompt.objects.for_team
def run_aeo_citation_checks_for_team_task(
    self: Task, team_id: int, wait_for_lease: bool = False, queued_at: float | None = None
) -> None:
    # A stop asked for after the run was queued ends it; a stop from before leaves it alone. A task queued without
    # the time counts from when it first runs.
    since = queued_at if queued_at is not None else time.time()
    try:
        team = Team.objects.select_related("organization").get(id=team_id)
    except Team.DoesNotExist:
        logger.warning("aeo_citation_task_unknown_team", team_id=team_id)
        run_stop.clear_run_queued(team_id)
        return
    # Re-check the gate here too, so this task fails closed even if it is queued
    # outside the dispatcher (which already checks before fan-out).
    if not citation_checks_can_run(team):
        run_stop.clear_run_queued(team_id)
        return
    # thread_local=False: the renewal thread must see the token the task thread acquired.
    lease = get_client().lock(run_stop.lease_key(team_id), timeout=RUN_LEASE_SECONDS, thread_local=False)
    if not lease.acquire(blocking=False):
        if wait_for_lease and self.request.retries < RUN_LEASE_WAIT_RETRIES:
            # Setup's first run must not be lost to a run still finishing, such as one stopped before a restart.
            raise self.retry(countdown=RUN_LEASE_WAIT_SECONDS, kwargs={"wait_for_lease": True, "queued_at": since})
        logger.info("aeo_citation_task_already_running", team_id=team_id)
        run_stop.clear_run_queued(team_id)
        return
    run_stop.clear_run_queued(team_id)
    stop_renewing = threading.Event()
    stop = threading.Event()
    renewer = threading.Thread(target=_renew_lease, args=(lease, stop_renewing, stop, team_id), daemon=True)
    stop_watcher = threading.Thread(
        target=run_stop.watch_for_stop, args=(team_id, stop_renewing, stop), kwargs={"since": since}, daemon=True
    )
    try:
        if run_stop.stop_requested(team_id, since=since):
            logger.info("aeo_citation_task_stopped_before_start", team_id=team_id)
            return
        renewer.start()
        stop_watcher.start()
        summary, _ = run_citation_checks(team, stop=stop)
        if summary.run_id:
            result = sync_brands_from_run(team.id, summary.run_id)
            logger.info("aeo_brand_sync_done", team_id=team_id, domains=result.domains, created=result.created)
            # The sync added brands the run's answers may name, and a brand edit during the run may have
            # changed what the runner matched, so the run's checks and the new brands are resolved again.
            try:
                enrich_aeo_check_brands_task.delay(team_id, summary.run_id)
            except Exception:
                logger.exception("aeo_check_brands_enqueue_failed", team_id=team_id)
            try:
                enrich_aeo_check_keywords_task.delay(team_id, summary.run_id)
            except Exception:
                logger.exception("aeo_check_keywords_enqueue_failed", team_id=team_id)
            # Repairs checks recorded against own domains that changed during the run, and any
            # recompute that a failed task or broker left undone. Queued rather than run inline, so it
            # keeps the recompute's time limit and lock.
            try:
                recompute_aeo_own_citations_task.delay(team_id)
            except Exception:
                logger.exception("aeo_own_citations_reconcile_enqueue_failed", team_id=team_id)
    except Exception:
        # The runner already absorbs per-prompt failures, so anything reaching here is
        # unexpected. Re-raise so Celery marks the task failed and alerting sees it.
        logger.exception("aeo_citation_task_failed", team_id=team_id)
        raise
    finally:
        stop_renewing.set()
        if renewer.is_alive():
            renewer.join(timeout=RUN_LEASE_RENEW_SECONDS)
        try:
            lease.release()
        except LockError:
            # The lease expired during a gap longer than its TTL and a later dispatch may own it now.
            logger.warning("aeo_citation_task_lease_expired", team_id=team_id)


@contextlib.contextmanager
def holding_run_lease(team_id: int) -> Iterator[threading.Event | None]:
    """Hold the task's run lease for a run started outside a task, so no task run overlaps it and the stats
    sweep sees it as live. Yields the event that ends the run once the lease is lost, or None when another
    run holds the lease."""
    lease = get_client().lock(run_stop.lease_key(team_id), timeout=RUN_LEASE_SECONDS, thread_local=False)
    if not lease.acquire(blocking=False):
        yield None
        return
    stop_renewing = threading.Event()
    stop = threading.Event()
    renewer = threading.Thread(target=_renew_lease, args=(lease, stop_renewing, stop, team_id), daemon=True)
    renewer.start()
    try:
        yield stop
    finally:
        stop_renewing.set()
        renewer.join(timeout=RUN_LEASE_RENEW_SECONDS)
        with contextlib.suppress(LockError):
            lease.release()


def _renew_lease(lease: Lock, stop: threading.Event, lost: threading.Event, team_id: int) -> None:
    """Keeps the lease alive until `stop`; sets `lost` once the lease is gone so the run ends
    instead of overlapping the dispatch that now owns it."""
    while not stop.wait(RUN_LEASE_RENEW_SECONDS):
        try:
            lease.reacquire()
        except LockNotOwnedError:
            logger.warning("aeo_citation_task_lease_lost", team_id=team_id)
            lost.set()
            return
        except Exception as error:
            # A Redis blip must not end renewal; the next tick retries well inside the TTL.
            logger.warning("aeo_citation_task_lease_renew_failed", team_id=team_id, error=str(error)[:300])


@shared_task(
    ignore_result=True,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=SUGGESTION_SOFT_TIME_LIMIT_SECONDS,
    time_limit=SUGGESTION_TIME_LIMIT_SECONDS,
)
@skip_team_scope_audit  # Team is the tenant; prompts are read via AEOPrompt.objects.for_team
def suggest_aeo_prompts_task(team_id: int, job_id: str, request: dict) -> None:
    try:
        suggestions.run_job(
            team_id,
            job_id,
            PromptSuggestionRequest(
                domain=request["domain"],
                brand=request["brand"],
                description=request["description"],
                competitors=tuple(request["competitors"]),
                topics=tuple(request["topics"]),
                count=request["count"],
            ),
        )
    except Exception:
        # Without this the client would poll a pending job until it expires.
        suggestions.fail_job(team_id, job_id, "Prompt suggestions failed. Try again in a minute.")
        logger.exception("aeo_prompt_suggestions_task_failed", team_id=team_id)
        raise


@shared_task(
    ignore_result=True,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=SUGGESTION_SOFT_TIME_LIMIT_SECONDS,
    time_limit=SUGGESTION_TIME_LIMIT_SECONDS,
)
@skip_team_scope_audit  # Team is the tenant; keywords, prompts and checks are read via for_team
def suggest_aeo_keywords_task(team_id: int, job_id: str, request: dict) -> None:
    try:
        keyword_suggestions.run_job(
            team_id,
            job_id,
            KeywordSuggestionRequest(
                domain=request["domain"],
                brand=request["brand"],
                description=request["description"],
                count=request["count"],
            ),
        )
    except Exception:
        # Without this the client would poll a pending job until it expires.
        keyword_suggestions.fail_job(team_id, job_id, keyword_suggestions.FAILED_ERROR)
        logger.exception("aeo_keyword_suggestions_task_failed", team_id=team_id)
        raise


@shared_task(
    ignore_result=True,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=auto_setup.SETUP_TASK_SOFT_TIME_LIMIT_SECONDS,
    time_limit=auto_setup.SETUP_TASK_TIME_LIMIT_SECONDS,
)
@skip_team_scope_audit  # Team is the tenant; brands, prompts, keywords and checks are read via for_team
def set_up_aeo_task(team_id: int, job_id: str, request: dict) -> None:
    try:
        auto_setup.run_job(
            team_id,
            job_id,
            SetupRequest(
                domain=request["domain"],
                brand=request["brand"],
                description=request["description"],
                # A task queued before this field existed carries no key and queues no run.
                run_first_check=request.get("run_first_check", False),
                only_first_run=request.get("only_first_run", False),
                activate_paused_prompts=request.get("activate_paused_prompts", False),
                prompt_count=request.get("prompt_count", SETUP_PROMPT_COUNT),
            ),
        )
    except Exception:
        # Without this the client would poll a pending job until it expires.
        auto_setup.fail_job(team_id, job_id, auto_setup.FAILED_ERROR)
        logger.exception("aeo_setup_task_failed", team_id=team_id)
        raise


class RecomputeAlreadyRunning(Exception):
    pass


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(OperationalError, InterfaceError, RecomputeAlreadyRunning),
    retry_backoff=RECOMPUTE_RETRY_SECONDS,
    max_retries=5,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=RECOMPUTE_SOFT_TIME_LIMIT_SECONDS,
    time_limit=RECOMPUTE_TIME_LIMIT_SECONDS,
)
@skip_team_scope_audit  # Team is the tenant; checks are read and written via AEOCitationCheck.objects.for_team
def recompute_aeo_own_citations_task(self: Task, team_id: int) -> None:
    # A recompute that is already running may have read the domains before this change, so wait for it
    # rather than skip. Its passes and this one only touch checks whose key is stale.
    lock = get_client().lock(f"aeo_own_citations_recompute:{team_id}", timeout=RECOMPUTE_LOCK_SECONDS)
    if not lock.acquire(blocking=False):
        raise RecomputeAlreadyRunning()
    try:
        changed = recompute_own_citations(team_id)
        logger.info("aeo_own_citations_recomputed", team_id=team_id, changed=changed)
        # Checks recorded before the fact rows existed get them here, once, with no command to run.
        if has_checks_without_facts(team_id):
            logger.info("aeo_check_facts_backfilled", team_id=team_id, checks=backfill_facts(team_id))
        try:
            refresh_aeo_stored_results_for_team_task.delay(team_id)
        except Exception:
            logger.exception("aeo_stored_results_refresh_enqueue_failed", team_id=team_id)
    finally:
        try:
            lock.release()
        except LockError:
            logger.warning("aeo_own_citations_recompute_lock_expired", team_id=team_id)


@shared_task(
    ignore_result=True,
    autoretry_for=(OperationalError, InterfaceError),
    retry_backoff=RECOMPUTE_RETRY_SECONDS,
    max_retries=5,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=RECOMPUTE_SOFT_TIME_LIMIT_SECONDS,
    time_limit=RECOMPUTE_TIME_LIMIT_SECONDS,
)
@skip_team_scope_audit  # Team is the tenant; checks are read and written via AEOCitationCheck.objects.for_team
def backfill_aeo_answer_snippets_task(team_id: int) -> None:
    """Store the answer snippet of checks recorded before it existed. The beat asks for it every 10 minutes
    until it is done, so a pass that finds another under way leaves the work to it."""
    lock = get_client().lock(f"aeo_answer_snippets_backfill:{team_id}", timeout=RECOMPUTE_LOCK_SECONDS)
    if not lock.acquire(blocking=False):
        return
    try:
        logger.info("aeo_answer_snippets_backfilled", team_id=team_id, checks=backfill_answer_snippets(team_id))
    finally:
        try:
            lock.release()
        except LockError:
            logger.warning("aeo_answer_snippets_backfill_lock_expired", team_id=team_id)


class EnrichAlreadyRunning(Exception):
    pass


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(OperationalError, InterfaceError, EnrichAlreadyRunning),
    retry_backoff=RECOMPUTE_RETRY_SECONDS,
    max_retries=5,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=ENRICH_SOFT_TIME_LIMIT_SECONDS,
    time_limit=ENRICH_TIME_LIMIT_SECONDS,
)
@skip_team_scope_audit  # Team is the tenant; checks, brands and brand rows are read and written via for_team
def enrich_aeo_check_brands_task(self: Task, team_id: int, run_id: str | None = None) -> None:
    """Resolve the brands of the team's answers: after a run, after a brand edit, and from the refresh
    when checks or brands wait for it. One pass per team at a time, so two never rewrite the same rows."""
    lock = enrich_lock(team_id, timeout=ENRICH_LOCK_SECONDS)
    if not lock.acquire(blocking=False):
        raise EnrichAlreadyRunning()
    try:
        result = enrich_check_brands(team_id, run_id=run_id)
        logger.info(
            "aeo_check_brands_enriched",
            team_id=team_id,
            brands_added=result.brands_added,
            stale_brands=result.stale.brands,
            stale_rows=result.stale.rows,
            backfilled_checks=result.unresolved.checks,
            run_checks=result.run.checks if result.run else 0,
        )
        try:
            refresh_aeo_stored_results_for_team_task.delay(team_id)
        except Exception:
            logger.exception("aeo_stored_results_refresh_enqueue_failed", team_id=team_id)
    finally:
        try:
            lock.release()
        except LockError:
            logger.warning("aeo_check_brands_enrich_lock_expired", team_id=team_id)


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value, soft_time_limit=5 * 60, time_limit=5 * 60 + 30)
@skip_team_scope_audit  # The payload carries everything the models read; nothing is written to team tables
def shadow_aeo_competitors_task(team_id: int, payload: dict) -> None:
    """Run the models the live competitor read did not use, and capture every model's decisions."""
    # The gate is read again here: the task can wait in the queue after the flag or AI approval is turned off.
    if jev.mode(team_id) is None:
        return
    shadow.run(team_id, payload)


@shared_task(ignore_result=True)
@skip_team_scope_audit  # The payload carries the review; nothing is read from team tables
def capture_aeo_brand_reviewed_task(team_id: int, review: dict) -> None:
    shadow.capture_brand_reviewed(team_id, review)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(OperationalError, InterfaceError, EnrichAlreadyRunning),
    retry_backoff=RECOMPUTE_RETRY_SECONDS,
    max_retries=5,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=ENRICH_SOFT_TIME_LIMIT_SECONDS,
    time_limit=ENRICH_TIME_LIMIT_SECONDS,
)
@skip_team_scope_audit  # Team is the tenant; checks, keywords and keyword rows are read and written via for_team
def enrich_aeo_check_keywords_task(self: Task, team_id: int, run_id: str | None = None) -> None:
    """Match the team's keywords against its answers: after a run, after keywords are added, and from the
    refresh when a keyword's history waits for it. One pass per team at a time."""
    lock = keyword_enrich_lock(team_id, timeout=ENRICH_LOCK_SECONDS)
    if not lock.acquire(blocking=False):
        raise EnrichAlreadyRunning()
    try:
        result = enrich_check_keywords(team_id, run_id=run_id)
        logger.info(
            "aeo_check_keywords_enriched",
            team_id=team_id,
            new_keywords=result.new.keywords,
            new_keyword_rows=result.new.rows,
            unmatched_checks=result.unmatched.checks,
            run_checks=result.run.checks if result.run else 0,
        )
        try:
            refresh_aeo_stored_results_for_team_task.delay(team_id)
        except Exception:
            logger.exception("aeo_stored_results_refresh_enqueue_failed", team_id=team_id)
    finally:
        try:
            lock.release()
        except LockError:
            logger.warning("aeo_check_keywords_enrich_lock_expired", team_id=team_id)


class RunStatsAlreadyRunning(Exception):
    pass


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(OperationalError, InterfaceError, RunStatsAlreadyRunning),
    retry_backoff=RECOMPUTE_RETRY_SECONDS,
    max_retries=5,
    queue=CeleryQueue.LONG_RUNNING.value,
    soft_time_limit=RECOMPUTE_SOFT_TIME_LIMIT_SECONDS,
    time_limit=RECOMPUTE_TIME_LIMIT_SECONDS,
)
@skip_team_scope_audit  # Team is the tenant; checks, brand rows and run stats are read and written via for_team
def write_aeo_run_stats_task(self: Task, team_id: int) -> None:
    """Write the stats of the team's runs that wait for them, the backfill of past runs included. Each run
    is saved as it is written, so a pass that the time limit stops resumes with the next run."""
    lock = get_client().lock(f"aeo_run_stats:{team_id}", timeout=RECOMPUTE_LOCK_SECONDS)
    if not lock.acquire(blocking=False):
        raise RunStatsAlreadyRunning()
    try:
        # Stops short of the soft limit, so the refresh below still runs.
        deadline = timezone.now() + dt.timedelta(seconds=RECOMPUTE_SOFT_TIME_LIMIT_SECONDS - 60)
        with team_scope(team_id):
            written = write_pending_run_stats(team_id, deadline=deadline)
        logger.info("aeo_run_stats_written", team_id=team_id, runs=written)
        try:
            refresh_aeo_stored_results_for_team_task.delay(team_id)
        except Exception:
            logger.exception("aeo_stored_results_refresh_enqueue_failed", team_id=team_id)
    finally:
        try:
            lock.release()
        except LockError:
            logger.warning("aeo_run_stats_lock_expired", team_id=team_id)
