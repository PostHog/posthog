import uuid as uuid_lib
import random
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime

from django.http import HttpRequest

import structlog
from celery import Task, shared_task

from posthog.helpers.impersonation import is_impersonated
from posthog.models.person import Person
from posthog.models.person.bulk_delete import (
    PERSON_DELETION_PERSONS_COUNTER,
    PERSON_DELETION_SLOT_STARVED_COUNTER,
    PersonDeletionStep,
    process_queued_person_deletion,
)
from posthog.models.user import User
from posthog.scoping_audit import skip_team_scope_audit
from posthog.tasks.utils import CeleryQueue

logger = structlog.get_logger(__name__)

# Small chunks keep a retry cheap: only the chunk holding a failing person is re-run.
PERSONS_PER_DELETION_TASK = 100


class PersonDeletionIncomplete(Exception):
    """Raised once the failed persons of a chunk have used up their retries."""


# Retries per chunk. Failed persons are retried through Celery's retry with the person list
# narrowed to them, never by re-running the original chunk: with the person kept, every person
# still resolves on a retry, so a chunk-wide re-run would start new recording workflows and
# training deletion for persons that already succeeded. A retry that carries only deferred persons
# does not count against this limit. Deferred persons that go with a failure retry share its limit.
MAX_DELETION_RETRIES = 3
GAVE_UP_LOGGED_DISTINCT_IDS = 1000
RETRY_BACKOFF_SECONDS = 60
RETRY_BACKOFF_MAX_SECONDS = 600
# A deferred chunk retries until it gets a slot and never reaches the give-up log, so past this many deferrals,
# 40 to 55 minutes of backoff, each deferral logs an error that names the starved persons.
SLOT_DEFERRALS_BEFORE_ERROR = 8


def _retry_countdown(retries: int) -> int:
    return min(RETRY_BACKOFF_SECONDS * 2**retries, RETRY_BACKOFF_MAX_SECONDS)


def _deferral_countdown(slot_deferrals: int) -> int:
    # The chunks of one large delete are deferred in the same moment. Without the spread they all come back
    # in the same moment too, find the same few slots taken, and leave the slots idle until the next round.
    backoff = _retry_countdown(slot_deferrals)
    return random.randint(backoff // 2, backoff)


def _log_if_giving_up(
    retries: int,
    team_id: int,
    person_uuids: list[str],
    delete_profile: bool,
    delete_recordings: bool,
    unmatched_distinct_ids: list[str],
) -> None:
    # The last attempt names every person it leaves undeleted, in the fields `person_deletion requeue` reads,
    # because nothing else records which persons a given-up deletion left behind. Unmatched distinct ids only
    # feed the AI training deletion, so they are logged for its owners and requeue does not read them.
    if retries < MAX_DELETION_RETRIES:
        return
    logger.error(
        "delete_persons_async gave up",
        team_id=team_id,
        person_uuids=person_uuids,
        delete_profile=delete_profile,
        delete_recordings=delete_recordings,
        gave_up_at=datetime.now(UTC).isoformat(),
        unmatched_distinct_ids=unmatched_distinct_ids[:GAVE_UP_LOGGED_DISTINCT_IDS],
        unmatched_distinct_id_count=len(unmatched_distinct_ids),
        retries=retries,
    )


def _chunks(items: list[str], size: int) -> Iterator[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def queue_person_deletion(
    team_id: int,
    persons: list[Person],
    *,
    delete_profile: bool,
    delete_recordings: bool,
    actor: User | None,
    request: HttpRequest | None,
    organization_id: uuid_lib.UUID | None,
    unmatched_distinct_ids: list[str] | None = None,
) -> int:
    """Enqueue the distinct-ID-dependent deletion steps for ``persons``; returns how many were queued.

    ``unmatched_distinct_ids`` ride on the first chunk so their replay session lookup runs in the
    task rather than in the request. They are sent even when no person resolved.
    """
    if not (delete_profile or delete_recordings):
        return 0
    uuids = [str(person.uuid) for person in persons]
    PERSON_DELETION_PERSONS_COUNTER.labels(path="queued", outcome="queued").inc(len(uuids))
    chunks = list(_chunks(uuids, PERSONS_PER_DELETION_TASK)) or ([[]] if unmatched_distinct_ids else [])
    was_impersonated = is_impersonated(request)
    for index, chunk in enumerate(chunks):
        delete_persons_async.delay(
            team_id=team_id,
            person_uuids=chunk,
            delete_profile=delete_profile,
            delete_recordings=delete_recordings,
            actor_id=actor.pk if actor is not None else None,
            organization_id=str(organization_id) if organization_id is not None else None,
            was_impersonated=was_impersonated,
            unmatched_distinct_ids=list(unmatched_distinct_ids or []) if index == 0 else [],
        )
    return len(uuids)


# Late ack plus reject-on-worker-lost redeliver the chunk when a worker restarts or is killed
# mid-run, instead of dropping a deletion the API already reported as queued. Redelivery is safe
# because every step is idempotent and deleted persons no longer resolve. There is deliberately no
# autoretry: a retry always goes through self.retry below, so a failed retry publish is rejected
# rather than re-running the original chunk.
@shared_task(
    bind=True,
    ignore_result=True,
    queue=CeleryQueue.LONG_RUNNING.value,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=MAX_DELETION_RETRIES,
)
@skip_team_scope_audit
def delete_persons_async(
    self: Task,
    team_id: int,
    person_uuids: list[str],
    delete_profile: bool,
    delete_recordings: bool,
    actor_id: int | None,
    organization_id: str | None,
    was_impersonated: bool,
    unmatched_distinct_ids: list[str] | None = None,
    slot_deferrals: int = 0,
) -> None:
    unmatched_distinct_ids = unmatched_distinct_ids or []
    retries = self.request.retries
    # Celery counts every retry, so the deferrals are taken out to count the failed attempts alone.
    failed_attempts = retries - slot_deferrals
    max_retries = MAX_DELETION_RETRIES + slot_deferrals
    logger.info(
        "delete_persons_async started",
        team_id=team_id,
        person_count=len(person_uuids),
        unmatched_distinct_id_count=len(unmatched_distinct_ids),
        delete_profile=delete_profile,
        delete_recordings=delete_recordings,
        retries=retries,
        slot_deferrals=slot_deferrals,
    )
    try:
        actor = User.objects.filter(pk=actor_id).first() if actor_id is not None else None
        result = process_queued_person_deletion(
            team_id,
            person_uuids,
            delete_profile=delete_profile,
            delete_recordings=delete_recordings,
            actor=actor,
            was_impersonated=was_impersonated,
            organization_id=uuid_lib.UUID(organization_id) if organization_id else None,
            unmatched_distinct_ids=unmatched_distinct_ids,
            # A retry under the first attempt's op id replays its recorded conflicts instead of trying again.
            run_id=f"{self.request.id}:{retries}",
        )
    except Exception as exc:
        # Nothing per person was recorded, so the same arguments go round again.
        logger.exception("delete_persons_async crashed", team_id=team_id, retries=retries)
        _log_if_giving_up(
            failed_attempts, team_id, person_uuids, delete_profile, delete_recordings, unmatched_distinct_ids
        )
        raise self.retry(exc=exc, countdown=_retry_countdown(failed_attempts), max_retries=max_retries)

    logger.info(
        "delete_persons_async finished",
        team_id=team_id,
        deleted_count=result.deleted_count,
        error_count=len(result.errors),
        deferred_count=len(result.deferred),
        retries=retries,
    )
    if not result.failures and not result.deferred:
        return

    failures_by_step = Counter(failure.step.value for failure in result.failures)
    failed_uuids = [str(u) for u in result.retryable_errors]
    deferred_uuids = [str(u) for u in result.deferred]
    # A training failure with no person is the unmatched distinct IDs; they come back on the retry.
    unmatched_failed = any(
        f.step is PersonDeletionStep.QUEUE_TRAINING_DELETION and f.person_uuid is None for f in result.failures
    )
    summary = ", ".join(f"{step}={count}" for step, count in failures_by_step.items())
    retry_kwargs = {
        "team_id": team_id,
        "delete_profile": delete_profile,
        "delete_recordings": delete_recordings,
        "actor_id": actor_id,
        "organization_id": organization_id,
        "was_impersonated": was_impersonated,
        "slot_deferrals": slot_deferrals,
    }
    if not failed_uuids and not unmatched_failed:
        if result.failures:
            # Every failed person is deleted and no longer resolves, so a retry would find nothing. The
            # step's own metric reports the failure, and the deletion sweep repairs an unpublished tombstone.
            logger.warning(
                "delete_persons_async finished with failures a retry cannot fix",
                team_id=team_id,
                retries=retries,
                failures_by_step=dict(failures_by_step),
            )
        if not deferred_uuids:
            return
        if slot_deferrals >= SLOT_DEFERRALS_BEFORE_ERROR:
            PERSON_DELETION_SLOT_STARVED_COUNTER.inc()
            logger.error(
                "delete_persons_async starved of a batch slot",
                team_id=team_id,
                person_uuids=deferred_uuids,
                delete_profile=delete_profile,
                delete_recordings=delete_recordings,
                slot_deferrals=slot_deferrals,
            )
        else:
            logger.info(
                "delete_persons_async deferring persons until a batch slot is free",
                team_id=team_id,
                deferred_count=len(deferred_uuids),
                slot_deferrals=slot_deferrals,
            )
        raise self.retry(
            kwargs={
                **retry_kwargs,
                "person_uuids": deferred_uuids,
                "unmatched_distinct_ids": [],
                "slot_deferrals": slot_deferrals + 1,
            },
            countdown=_deferral_countdown(slot_deferrals),
            max_retries=max_retries + 1,
        )
    # Deferred persons go with the failure retry, so they share its budget and are named in its give-up log.
    retried_uuids = failed_uuids + deferred_uuids
    logger.warning(
        "delete_persons_async retrying failed persons",
        team_id=team_id,
        retries=retries,
        failures_by_step=dict(failures_by_step),
        failed_person_uuids=failed_uuids[:20],
        deferred_count=len(deferred_uuids),
    )
    _log_if_giving_up(
        failed_attempts,
        team_id,
        retried_uuids,
        delete_profile,
        delete_recordings,
        unmatched_distinct_ids if unmatched_failed else [],
    )
    # Past max_retries this raises the exception given here instead of scheduling another run.
    raise self.retry(
        kwargs={
            **retry_kwargs,
            "person_uuids": retried_uuids,
            "unmatched_distinct_ids": unmatched_distinct_ids if unmatched_failed else [],
        },
        countdown=_retry_countdown(failed_attempts),
        max_retries=max_retries,
        exc=PersonDeletionIncomplete(
            f"team {team_id}: {len(failed_uuids)} persons failed after {failed_attempts + 1} attempts ({summary})"
        ),
    )
