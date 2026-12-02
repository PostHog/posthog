"""Deletes the copies that the mirror wrote for one integration kind from the credentials service.

This is the rollback of the dual write: turn the kind off in the rollout flag, then purge it.
`POST /v1/integrations/mirror/purge` deletes one page of copies per request, in `legacy_id` order.
Only the worker deployment (`posthog-worker-django`) holds the `mirror_purge` op, so the
`purge_integration_mirror` management command enqueues the task here and never calls the service.
"""

from collections.abc import Sequence
from typing import Any, TypeGuard

from django.conf import settings
from django.db import InterfaceError, OperationalError
from django.db.models import Count

import structlog
from celery import Task, shared_task
from prometheus_client import Counter

from posthog.celery_queues import CeleryQueue
from posthog.dataclasses import frozen
from posthog.integrations.backend.service_transport import (
    IntegrationServiceError,
    IntegrationServiceUnavailable,
    ServiceTransport,
)
from posthog.integrations.rollout import ALL_KINDS, confirmed_dual_write_kinds
from posthog.models.integration.model import Integration
from posthog.scoping_audit import skip_team_scope_audit

logger = structlog.get_logger(__name__)

PURGE_PATH = "/mirror/purge"
# The limits of the service route.
MAX_PURGE_PAGE_SIZE = 500
MAX_PURGE_TEAM_IDS = 1000
# At most 1M copies in one run, so that a bad cursor cannot loop forever. Run the command again to continue.
MAX_PURGE_PAGES = 2000
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 60

PURGE_ROWS = Counter(
    "integrations_mirror_purge_rows_total",
    "Number of mirrored integration copies that the purge task deleted from the credentials service, by kind.",
    labelnames=["kind"],
)
PURGE_RUNS = Counter(
    "integrations_mirror_purge_runs_total",
    "Number of purge task runs, by kind and result "
    "(complete, page_limit, refused, retry, gave_up, failed, unconfigured).",
    labelnames=["kind", "result"],
)


@frozen
class PurgePage:
    purged: int
    legacy_ids: tuple[int, ...]
    next_after_legacy_id: int | None


@frozen
class PurgeSummary:
    purged: int
    pages: int
    # False when the run stopped at `MAX_PURGE_PAGES` before the last page.
    complete: bool


@frozen
class PurgePlan:
    kind: str
    # None purges the copies of the kind in every team.
    team_ids: tuple[int, ...] | None
    # Django rows of the kind, by team. Only the selected teams when `team_ids` is set.
    django_rows: dict[int, int]
    # The selected teams for which the rollout flag still enables the kind.
    enabled_team_ids: tuple[int, ...]
    # The selected teams whose flag could not be evaluated. The guard counts them as enabled.
    unknown_team_ids: tuple[int, ...] = ()

    @property
    def guarded_team_ids(self) -> tuple[int, ...]:
        """The teams whose flag the guard checks: the named teams, or every team with a Django row of the kind."""
        return self.team_ids if self.team_ids is not None else tuple(sorted(self.django_rows))

    @property
    def blocked(self) -> bool:
        """True when the guard refuses the purge: the kind is on, or not known to be off, for a selected team."""
        return bool(self.enabled_team_ids or self.unknown_team_ids)


def _is_int(value: object) -> TypeGuard[int]:
    # A JSON `true` is a bool, which Python also counts as an int.
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_page(answer: Any, after_legacy_id: int | None) -> PurgePage:
    if not isinstance(answer, dict) or not {"purged", "legacy_ids", "next_after_legacy_id"} <= answer.keys():
        raise IntegrationServiceError("bad_response", "the purge route did not answer a page")
    purged, legacy_ids, cursor = answer["purged"], answer["legacy_ids"], answer["next_after_legacy_id"]
    if (
        not _is_int(purged)
        or not isinstance(legacy_ids, list)
        or not all(_is_int(legacy_id) for legacy_id in legacy_ids)
        or purged != len(legacy_ids)
        or (cursor is not None and (not _is_int(cursor) or not legacy_ids or cursor != legacy_ids[-1]))
    ):
        raise IntegrationServiceError("bad_response", "the purge route answered a page it does not document")
    if cursor is not None and after_legacy_id is not None and cursor <= after_legacy_id:
        raise IntegrationServiceError("bad_response", "the purge cursor did not advance")
    return PurgePage(purged=purged, legacy_ids=tuple(legacy_ids), next_after_legacy_id=cursor)


def purge_page(
    transport: ServiceTransport,
    kind: str,
    *,
    team_ids: Sequence[int] | None,
    after_legacy_id: int | None,
    limit: int = MAX_PURGE_PAGE_SIZE,
) -> PurgePage:
    """Deletes one page of the copies of `kind`, after `after_legacy_id`, in `team_ids` or in every team."""
    token = transport.token("mirror_purge", team_id=None, kinds=[kind])
    body: dict[str, Any] = {"kind": kind, "after_legacy_id": after_legacy_id, "limit": limit}
    if team_ids is not None:
        body["team_ids"] = list(team_ids)
    return _parse_page(transport.json("POST", PURGE_PATH, token, body=body), after_legacy_id)


def purge_kind(
    kind: str,
    team_ids: Sequence[int] | None = None,
    *,
    transport: ServiceTransport | None = None,
    max_pages: int = MAX_PURGE_PAGES,
    page_size: int = MAX_PURGE_PAGE_SIZE,
) -> PurgeSummary:
    """Pages the purge route until it answers its last page, or until `max_pages` pages."""
    transport = transport or ServiceTransport()
    if team_ids is None:
        chunks: list[list[int] | None] = [None]
    else:
        unique = sorted(set(team_ids))
        chunks = [unique[start : start + MAX_PURGE_TEAM_IDS] for start in range(0, len(unique), MAX_PURGE_TEAM_IDS)]
    purged = pages = 0
    for chunk in chunks:
        after: int | None = None
        while True:
            if pages >= max_pages:
                return PurgeSummary(purged=purged, pages=pages, complete=False)
            page = purge_page(transport, kind, team_ids=chunk, after_legacy_id=after, limit=page_size)
            pages += 1
            purged += page.purged
            PURGE_ROWS.labels(kind=kind).inc(page.purged)
            if page.next_after_legacy_id is None:
                break
            after = page.next_after_legacy_id
    return PurgeSummary(purged=purged, pages=pages, complete=True)


def django_rows_by_team(kind: str, team_ids: Sequence[int] | None = None) -> dict[int, int]:
    """Counts the Django rows of `kind` per team, source rows included."""
    rows = Integration._base_manager.filter(kind=kind)
    if team_ids is not None:
        rows = rows.filter(team_id__in=team_ids)
    return dict(rows.order_by().values("team_id").annotate(count=Count("id")).values_list("team_id", "count"))


def plan_purge(kind: str, team_ids: Sequence[int] | None = None) -> PurgePlan:
    selected = None if team_ids is None else tuple(sorted(set(team_ids)))
    django_rows = django_rows_by_team(kind, selected)
    guarded = selected if selected is not None else tuple(sorted(django_rows))
    kinds_by_team = confirmed_dual_write_kinds(guarded)
    unknown = tuple(team_id for team_id in guarded if kinds_by_team[team_id] is None)
    enabled = tuple(
        team_id
        for team_id in guarded
        if (kinds := kinds_by_team[team_id]) is not None and (kind in kinds or ALL_KINDS in kinds)
    )
    return PurgePlan(
        kind=kind, team_ids=selected, django_rows=django_rows, enabled_team_ids=enabled, unknown_team_ids=unknown
    )


@shared_task(bind=True, ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value, max_retries=MAX_RETRIES)
@skip_team_scope_audit
def purge_integration_mirror(self: Task, kind: str, team_ids: list[int] | None = None, force: bool = False) -> None:
    ids = {
        "kind": kind,
        "team_count": None if team_ids is None else len(team_ids),
        "force": force,
        "attempt": self.request.retries,
    }
    if not settings.CREDENTIALS_SERVICE_URL:
        PURGE_RUNS.labels(kind=kind, result="unconfigured").inc()
        logger.warning("integration_mirror_purge_unconfigured", **ids)
        return
    try:
        if not force:
            # The flag can change between the command and this run.
            plan = plan_purge(kind, team_ids)
            if plan.blocked:
                PURGE_RUNS.labels(kind=kind, result="refused").inc()
                logger.warning(
                    "integration_mirror_purge_refused",
                    **ids,
                    enabled_team_count=len(plan.enabled_team_ids),
                    unknown_team_count=len(plan.unknown_team_ids),
                    enabled_team_ids=list(plan.enabled_team_ids[:20]),
                    unknown_team_ids=list(plan.unknown_team_ids[:20]),
                )
                return
        summary = purge_kind(kind, team_ids)
    except (IntegrationServiceUnavailable, OperationalError, InterfaceError) as error:
        # A purge is idempotent, so a retry starts again from the first page.
        error_code = getattr(error, "code", None) or type(error).__name__
        if self.request.retries >= self.max_retries:
            PURGE_RUNS.labels(kind=kind, result="gave_up").inc()
            logger.warning("integration_mirror_purge_gave_up", **ids, error_code=error_code)
            return
        PURGE_RUNS.labels(kind=kind, result="retry").inc()
        raise self.retry(countdown=RETRY_DELAY_SECONDS)
    except Exception as error:
        # The type and the service code only: a message could quote a value.
        PURGE_RUNS.labels(kind=kind, result="failed").inc()
        logger.warning(
            "integration_mirror_purge_failed",
            **ids,
            error_type=type(error).__name__,
            error_code=getattr(error, "code", None),
        )
        return
    result = "complete" if summary.complete else "page_limit"
    PURGE_RUNS.labels(kind=kind, result=result).inc()
    logger.info("integration_mirror_purge_finished", **ids, result=result, purged=summary.purged, pages=summary.pages)
