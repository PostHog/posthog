import random
from datetime import timedelta
from uuid import UUID

from celery import Task, shared_task
from clickhouse_driver.errors import ServerException
from redis.exceptions import RedisError

from posthog.clickhouse.cluster import TOO_MANY_MUTATIONS
from posthog.exceptions_capture import capture_exception
from posthog.tasks.utils import CeleryQueue

REQUEST_TIME_LIMIT = timedelta(hours=1)

STATIC_COHORT_REMOVAL_MAX_RETRIES = 8
STATIC_COHORT_REMOVAL_RETRY_BASE_SECONDS = 5
STATIC_COHORT_REMOVAL_RETRY_MAX_SECONDS = 300


# acks_late, so a worker that stops before it claims the request leaves the message to another worker. The
# claim makes a second delivery a no-op. No retry, because the request records the failure, and a new
# request retries it. The time limit can kill an `enable` before its resave queues the flags cache
# rebuilds it coalesced. The team is below `serving` then, so flags read no realtime membership for it,
# and the stamps that later make its cohorts usable come with their own rebuild.
@shared_task(
    ignore_result=True,
    acks_late=True,
    queue=CeleryQueue.LONG_RUNNING.value,
    time_limit=REQUEST_TIME_LIMIT.total_seconds(),
)
def process_realtime_cohort_request(team_id: int, request_id: str) -> None:
    from products.cohorts.backend.realtime_requests import (
        process_request,  # noqa: PLC0415 — realtime_requests imports this module to queue the task
    )

    process_request(team_id, UUID(request_id))


def _removal_retry_countdown(retries: int) -> float:
    # Jitter spreads a burst of removals, so their retries do not all meet the same unfinished mutation.
    countdown = min(STATIC_COHORT_REMOVAL_RETRY_BASE_SECONDS * 2**retries, STATIC_COHORT_REMOVAL_RETRY_MAX_SECONDS)
    return countdown + random.uniform(0, countdown / 2)


@shared_task(bind=True, ignore_result=True, max_retries=STATIC_COHORT_REMOVAL_MAX_RETRIES)
def remove_person_from_static_cohort_in_clickhouse(
    self: Task, team_id: int, cohort_id: int, person_id: int, person_uuid: str, row_ids: list[str] | None = None
) -> None:
    """Delete a removed member's ClickHouse rows once the table accepts the mutation.

    `person_static_cohort` refuses a mutation while another one is unfinished, so a removal that ClickHouse
    refused comes here after its Postgres delete. `row_ids` names the rows that existed at the removal. A task
    queued without them deletes every row of the person.
    """
    # The cohort model imports this module.
    from products.cohorts.backend.models.util import remove_person_from_static_cohort  # noqa: PLC0415
    from products.cohorts.backend.static_reconciliation import static_cohort_member_removal_pending  # noqa: PLC0415

    try:
        # An addition clears the removal mark, so a cleared mark means the person was added back. Postgres membership
        # cannot tell this, because a replica can lag the removal and a repair can copy the member back.
        if not static_cohort_member_removal_pending(cohort_id=cohort_id, person_uuid=person_uuid):
            return
        remove_person_from_static_cohort(
            UUID(person_uuid),
            cohort_id,
            team_id=team_id,
            row_ids=None if row_ids is None else [UUID(row_id) for row_id in row_ids],
        )
    except (ServerException, RedisError) as err:
        if isinstance(err, ServerException) and err.code != TOO_MANY_MUTATIONS:
            raise
        if self.request.retries >= STATIC_COHORT_REMOVAL_MAX_RETRIES:
            # The API already reported the removal as done, so a delete that never lands must reach error tracking.
            # The ClickHouse row keeps matching cohort queries, and a repair after the removal mark expires can copy
            # the member back into Postgres.
            capture_exception(
                err,
                additional_properties={"team_id": team_id, "cohort_id": cohort_id, "person_uuid": person_uuid},
            )
            raise
        raise self.retry(exc=err, countdown=_removal_retry_countdown(self.request.retries))
