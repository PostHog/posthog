"""Compares the Django `posthog_integration` rows of one kind with their mirrored copies in the credentials service.

Each request to `POST /v1/integrations/mirror/digests` sends a new random salt. Django computes the same salted
content digest of its own rows, so the two stores compare content without any secret leaving either side.
A mismatch counts only when a second read, `settle_seconds` later, still shows it: a write that is in flight
when the first read runs looks like a mismatch for a moment. Repairs enqueue `mirror_integration_row` with
origin `repair`. Logs and metrics carry ids and categories only, never values or digests.
"""

import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from enum import StrEnum

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS
from django.db.models import QuerySet

import structlog
from celery import shared_task
from prometheus_client import Gauge

from posthog.celery_queues import CeleryQueue
from posthog.dataclasses import frozen
from posthog.integrations.mirror.canonical import DigestParts, content_digest
from posthog.integrations.mirror.client import MirrorOrigin
from posthog.integrations.mirror.digests import MAX_DIGEST_ROWS, DigestClient, DigestResult, new_salt
from posthog.integrations.mirror.metrics import MIRROR_RECONCILE_REPAIRS
from posthog.integrations.mirror.snapshot import _MIRRORED_FIELDS, MirrorUpsert, RefusedRow, snapshot_of
from posthog.integrations.mirror.tasks import mirror_integration_row
from posthog.integrations.rollout import ALL_KINDS, NO_KINDS, dual_write_kinds_for_teams
from posthog.metrics import pushed_metrics_registry
from posthog.models.integration.model import Integration
from posthog.scoping_audit import skip_team_scope_audit

logger = structlog.get_logger(__name__)

DEFAULT_SETTLE_SECONDS = 90
# Per category and run, so the first pass of a new kind does not flood the logs with every missing row.
MAX_LOGGED_PER_CATEGORY = 50


class Category(StrEnum):
    MATCH = "match"
    MISSING_IN_SERVICE = "missing_in_service"
    SERVICE_BEHIND = "service_behind"
    ORPHAN_IN_SERVICE = "orphan_in_service"
    # Same version, different digest.
    CONTENT = "content"
    # The team, the creator or the deleted flag differ.
    METADATA = "metadata"
    # The service holds a newer version than Django. Never repaired: a repair would send the older row.
    SERVICE_AHEAD = "service_ahead"
    # The service cannot read the stored secret, or Django cannot digest its row.
    DIGEST_ERROR = "digest_error"
    # The team does not dual write the kind, so its rows are not expected to match.
    NOT_ENROLLED = "not_enrolled"


MISMATCHES = frozenset(set(Category) - {Category.MATCH, Category.NOT_ENROLLED})


@frozen
class Repair:
    deleted: bool
    force: bool


# `force` makes the service replace a row with the same version, which a `content` repair needs.
REPAIRS: dict[Category, Repair] = {
    Category.MISSING_IN_SERVICE: Repair(deleted=False, force=False),
    Category.SERVICE_BEHIND: Repair(deleted=False, force=False),
    Category.ORPHAN_IN_SERVICE: Repair(deleted=True, force=False),
    Category.CONTENT: Repair(deleted=False, force=True),
}


@frozen
class Finding:
    legacy_id: int
    team_id: int
    category: Category


@frozen
class ReconcileReport:
    kind: str
    # Every category, zero included. A mismatch that the confirm pass dropped counts under its new category.
    counts: dict[Category, int]
    # The mismatches that the confirm pass kept.
    findings: list[Finding]
    repairs: dict[Category, int]


def django_digest(row: MirrorUpsert, salt: bytes) -> str:
    """The content digest of a Django row, as the service computes it for the mirrored copy."""
    return content_digest(
        salt,
        DigestParts(
            config=row.config,
            errors=row.errors,
            external_id=row.integration_id,
            sensitive_config=row.sensitive_config,
            unreadable_keys=row.legacy_unreadable_keys,
        ),
    )


def classify(django: Integration | None, service: DigestResult | None, salt: bytes) -> Category:
    if django is None:
        return Category.MATCH if service is None or service.deleted else Category.ORPHAN_IN_SERVICE
    if service is None:
        return Category.MISSING_IN_SERVICE
    if service.deleted or service.team_id != django.team_id:
        return Category.METADATA
    if service.source_version < django.row_version:
        return Category.SERVICE_BEHIND
    if service.source_version > django.row_version:
        return Category.SERVICE_AHEAD
    if service.digest is None:
        return Category.DIGEST_ERROR
    try:
        snapshot = snapshot_of(django)
    except RefusedRow:
        return Category.DIGEST_ERROR
    if service.created_by_id != django.created_by_id:
        return Category.METADATA
    if service.digest != django_digest(snapshot, salt):
        return Category.CONTENT
    return Category.MATCH


def _rows() -> QuerySet[Integration]:
    return Integration._base_manager.using(DEFAULT_DB_ALIAS).only(*_MIRRORED_FIELDS).order_by("id")


def _django_range(kind: str, *, after: int | None, upper: int | None, chunk: int) -> Iterator[Integration]:
    """The Django rows of `kind` with `after < id <= upper`, read in chunks. No bound when the value is None."""
    queryset = _rows().filter(kind=kind)
    if upper is not None:
        queryset = queryset.filter(id__lte=upper)
    while True:
        page = list((queryset if after is None else queryset.filter(id__gt=after))[:chunk])
        yield from page
        if len(page) < chunk:
            return
        after = page[-1].id


def _compare(
    kind: str, django_rows: Iterable[Integration], service_rows: Sequence[DigestResult], salt: bytes
) -> list[Finding]:
    service = {row.legacy_id: row for row in service_rows}
    found: list[Finding] = []
    for row in django_rows:
        found.append(
            Finding(legacy_id=row.id, team_id=row.team_id, category=classify(row, service.pop(row.id, None), salt))
        )
    for row in service.values():
        found.append(Finding(legacy_id=row.legacy_id, team_id=row.team_id, category=classify(None, row, salt)))
    return _apply_enrollment(kind, found)


def _apply_enrollment(kind: str, found: list[Finding]) -> list[Finding]:
    """Turns a mismatch of a team that does not dual write `kind` into `not_enrolled`."""
    team_ids = {finding.team_id for finding in found if finding.category in MISMATCHES}
    if not team_ids:
        return found
    kinds_by_team = dual_write_kinds_for_teams(team_ids)

    def enrolled(team_id: int) -> bool:
        kinds = kinds_by_team.get(team_id, NO_KINDS)
        return ALL_KINDS in kinds or kind in kinds

    return [
        Finding(legacy_id=finding.legacy_id, team_id=finding.team_id, category=Category.NOT_ENROLLED)
        if finding.category in MISMATCHES and not enrolled(finding.team_id)
        else finding
        for finding in found
    ]


def _scan(kind: str, client: DigestClient, page_size: int) -> Iterator[Finding]:
    after: int | None = None
    while True:
        salt = new_salt()
        page = client.digests(kind, salt=salt, after_legacy_id=after, limit=page_size)
        upper = page.next_after_legacy_id
        # The last page holds every Django row after the cursor, so it reads them in chunks.
        django_rows = _django_range(kind, after=after, upper=upper, chunk=page_size)
        yield from _compare(kind, django_rows, page.results, salt)
        if upper is None:
            return
        after = upper


def _confirm(kind: str, client: DigestClient, legacy_ids: Sequence[int]) -> dict[int, Finding]:
    confirmed: dict[int, Finding] = {}
    for start in range(0, len(legacy_ids), MAX_DIGEST_ROWS):
        chunk = legacy_ids[start : start + MAX_DIGEST_ROWS]
        salt = new_salt()
        page = client.digests(kind, salt=salt, legacy_ids=chunk)
        django_rows = _rows().filter(kind=kind, id__in=chunk)
        for finding in _compare(kind, django_rows, page.results, salt):
            confirmed[finding.legacy_id] = finding
    return confirmed


def _enqueue_repairs(kind: str, findings: Iterable[Finding], *, force: bool) -> Counter[Category]:
    repairs: Counter[Category] = Counter()
    for finding in findings:
        plan = REPAIRS.get(finding.category)
        if plan is None or (plan.force and not force):
            continue
        mirror_integration_row.delay(
            team_id=finding.team_id,
            kind=kind,
            legacy_id=finding.legacy_id,
            deleted=plan.deleted,
            origin=MirrorOrigin.REPAIR.value,
            force=plan.force,
        )
        MIRROR_RECONCILE_REPAIRS.labels(kind=kind, category=finding.category.value).inc()
        repairs[finding.category] += 1
    return repairs


def reconcile_kind(
    kind: str,
    *,
    repair: bool = False,
    force: bool = False,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    client: DigestClient | None = None,
    sleep: Callable[[float], None] = time.sleep,
    page_size: int = MAX_DIGEST_ROWS,
) -> ReconcileReport:
    """Compares every row of `kind` in both stores and, with `repair`, enqueues mirror tasks for the mismatches.

    A `content` repair also needs `force`. `metadata`, `service_ahead` and `digest_error` are never repaired.
    Raises `IntegrationServiceUnavailable` when the service fails, so a failed run reports nothing.
    """
    if force and not repair:
        raise ValueError("force needs repair")
    client = client or DigestClient()
    counts: Counter[Category] = Counter()
    candidates: list[Finding] = []
    for finding in _scan(kind, client, page_size):
        if finding.category in MISMATCHES:
            candidates.append(finding)
        else:
            counts[finding.category] += 1

    findings: list[Finding] = []
    if candidates:
        sleep(settle_seconds)
        second = _confirm(kind, client, [finding.legacy_id for finding in candidates])
        for candidate in candidates:
            # A row gone from both stores matches.
            finding = second.get(candidate.legacy_id)
            category = finding.category if finding else Category.MATCH
            counts[category] += 1
            if finding and category in MISMATCHES:
                findings.append(finding)

    repairs = _enqueue_repairs(kind, findings, force=force) if repair else Counter()

    logged: Counter[Category] = Counter()
    for finding in findings:
        if logged[finding.category] < MAX_LOGGED_PER_CATEGORY:
            logged[finding.category] += 1
            logger.warning(
                "integrations_reconcile_mismatch",
                kind=kind,
                category=finding.category.value,
                legacy_id=finding.legacy_id,
                team_id=finding.team_id,
            )
    report = ReconcileReport(
        kind=kind,
        counts={category: counts[category] for category in Category},
        findings=findings,
        repairs=dict(repairs),
    )
    logger.info(
        "integrations_reconcile_finished",
        kind=kind,
        repair=repair,
        force=force,
        counts={category.value: count for category, count in report.counts.items() if count},
        repairs={category.value: count for category, count in report.repairs.items()},
    )
    return report


def push_counts(report: ReconcileReport) -> None:
    # One group per kind, so each run replaces only the counts of its own kind.
    with pushed_metrics_registry(f"integrations_mirror_reconcile_{report.kind}") as registry:
        gauge = Gauge(
            "integrations_mirror_reconcile_rows",
            "Rows of the last reconcile run of an integration kind, by category, after the confirm pass.",
            labelnames=["kind", "category"],
            registry=registry,
        )
        for category, count in report.counts.items():
            gauge.labels(kind=report.kind, category=category.value).set(count)


def enrolled_kinds() -> list[str]:
    """The kinds that at least one team with a Django row of that kind dual writes."""
    kinds_by_team: defaultdict[int, set[str]] = defaultdict(set)
    pairs = Integration._base_manager.using(DEFAULT_DB_ALIAS).order_by().values_list("team_id", "kind").distinct()
    for team_id, kind in pairs:
        kinds_by_team[team_id].add(kind)
    enrolled = dual_write_kinds_for_teams(kinds_by_team)
    kinds: set[str] = set()
    for team_id, team_kinds in kinds_by_team.items():
        team_enrolled = enrolled.get(team_id, NO_KINDS)
        kinds |= team_kinds if ALL_KINDS in team_enrolled else team_kinds & team_enrolled
    return sorted(kinds)


@shared_task(ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value)
@skip_team_scope_audit
def reconcile_integrations_kind(
    kind: str, repair: bool = False, force: bool = False, settle_seconds: float = DEFAULT_SETTLE_SECONDS
) -> None:
    if not settings.CREDENTIALS_SERVICE_URL:
        return
    push_counts(reconcile_kind(kind, repair=repair, force=force, settle_seconds=settle_seconds))


@shared_task(ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value)
@skip_team_scope_audit
def reconcile_enrolled_integration_kinds() -> None:
    """The hourly check: counts only, no repair."""
    if not settings.CREDENTIALS_SERVICE_URL:
        return
    for kind in enrolled_kinds():
        reconcile_integrations_kind.delay(kind=kind)
