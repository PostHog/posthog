"""
Celery tasks for data_catalog.

Async entrypoints that call the logic layer.
Keep task functions thin - only call logic functions.
"""

from uuid import UUID

from celery import Task, shared_task

from posthog.celery_queues import CeleryQueue
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded, limit_concurrency
from posthog.models.scoping import team_scope

from ..logic.lineage import sync_metric_lineage
from ..logic.metric_embeddings import refresh_metric_embedding
from ..models.metric import Metric


@shared_task(
    name="posthog.tasks.data_catalog.sync_metric_lineage",
    ignore_result=True,
    queue=CeleryQueue.DEFAULT.value,
)
def sync_metric_lineage_task(metric_id: str, team_id: int) -> None:
    with team_scope(team_id):
        metric = Metric.objects.for_team(team_id).filter(pk=metric_id).select_related("team").first()
        if metric is None:
            return
        sync_metric_lineage(metric)


@shared_task(
    name="posthog.tasks.data_catalog.refresh_metric_embedding",
    ignore_result=True,
    queue=CeleryQueue.DEFAULT.value,
    autoretry_for=(Exception,),
    retry_backoff=30,
    max_retries=3,
)
def refresh_metric_embedding_task(metric_id: str, team_id: int) -> None:
    with team_scope(team_id):
        metric = Metric.objects.for_team(team_id).filter(pk=metric_id).select_related("team__organization").first()
        if metric is None:
            return
        refresh_metric_embedding(metric)


PROBE_SLOT_WAIT_SECONDS = 60
# After this many waits, a busy slot counts as a retry, so `max_retries` ends the task.
MAX_PROBE_SLOT_WAITS = 60


@shared_task(
    name="posthog.tasks.data_catalog.probe_join_candidates",
    bind=True,
    ignore_result=True,
    queue=CeleryQueue.LONG_RUNNING.value,
    autoretry_for=(Exception,),
    retry_backoff=60,
    max_retries=6,
)
def probe_join_candidates_task(
    self: Task, team_id: int, source_id: str, candidate_ids: list[str], user_id: int, slot_waits: int = 0
) -> None:
    try:
        _probe_join_candidates(team_id, source_id, candidate_ids, user_id)
    except ConcurrencyLimitExceeded:
        if slot_waits >= MAX_PROBE_SLOT_WAITS:
            raise
        # A setup can send more batches than the limit lets through in the time that the retries cover.
        # So a wait for a free slot does not count as a retry.
        self.apply_async(
            args=[team_id, source_id, candidate_ids, user_id],
            kwargs={"slot_waits": slot_waits + 1},
            countdown=PROBE_SLOT_WAIT_SECONDS,
            retries=self.request.retries,
        )


# The agents of one setup send many batches at the same time, and no query limiter covers a Celery task.
@limit_concurrency(2, key=lambda team_id, *args: team_id, limit_name="per_team")
def _probe_join_candidates(team_id: int, source_id: str, candidate_ids: list[str], user_id: int) -> None:
    from ..logic.join_probe import (  # noqa: PLC0415 -- keeps the HogQL query stack off the Celery import path
        probe_candidates,
    )

    with team_scope(team_id):
        probe_candidates(
            team_id, UUID(source_id), [UUID(candidate_id) for candidate_id in candidate_ids], user_id=user_id
        )
