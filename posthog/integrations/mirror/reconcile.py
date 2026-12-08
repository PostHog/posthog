"""Compares the Django `posthog_integration` rows of one kind with their mirrored copies in the credentials service.

Each request to `POST /v1/integrations/mirror/digests` sends a new random salt. Django computes the same salted
content digest of its own rows, so the two stores compare content without any secret leaving either side.
A mismatch counts only when a second read, `settle_seconds` later, still shows it: a write that is in flight
when the first read runs looks like a mismatch for a moment. The second read runs in its own task, queued with a
countdown, so no worker waits out the delay. Repairs enqueue `mirror_integration_row` with origin `repair`.
Logs and metrics carry ids and categories only, never values or digests.
"""

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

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
from posthog.integrations.mirror.digests import DigestClient, DigestResult, new_salt
from posthog.integrations.mirror.metrics import MIRROR_RECONCILE_REPAIRS
from posthog.integrations.mirror.snapshot import _MIRRORED_FIELDS, MirrorUpsert, RefusedRow, snapshot_of
from posthog.integrations.mirror.tasks import mirror_integration_row
from posthog.integrations.rollout import ALL_KINDS, NO_KINDS, dual_write_kinds_for_teams, flag_payload_kinds
from posthog.metrics import pushed_metrics_registry
from posthog.models.integration.model import Integration, integration_kind_choices
from posthog.scoping_audit import skip_team_scope_audit

logger = structlog.get_logger(__name__)

DEFAULT_SETTLE_SECONDS = 90
# The service decrypts each secret of a page before it answers. A small page answers within the 5 s request
# timeout of the transport, also with a cold key cache.
PAGE_ROWS = 200
# Per run, over all its kinds. The confirm task gets the ids of the candidates as task arguments, and the worker
# keeps them in memory. The scan counts each mismatch above the limit under its first category, unconfirmed.
# Use the backfill for more missing rows than this.
MAX_CANDIDATES = 10_000
# The one Pushgateway group that holds the counts of every kind.
PUSHGATEWAY_JOB = "integrations_mirror_reconcile"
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
class ScanResult:
    # The rows that are not candidates, by category. Mismatches above `MAX_CANDIDATES` count here, unconfirmed.
    counts: dict[Category, int]
    # The legacy ids of the mismatches that the confirm pass reads again.
    candidates: list[int]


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


def _django_chunks(
    kind: str, *, after: int | None, upper: int | None, chunk: int
) -> Iterator[tuple[list[Integration], int | None]]:
    """The Django rows of `kind` with `after < id <= upper` in chunks, each with the largest id it covers.

    A full chunk covers up to its last id. The last chunk covers up to `upper`, or every id when `upper` is None.
    """
    queryset = _rows().filter(kind=kind)
    if upper is not None:
        queryset = queryset.filter(id__lte=upper)
    while True:
        page = list((queryset if after is None else queryset.filter(id__gt=after))[:chunk])
        if len(page) < chunk:
            yield page, upper
            return
        yield page, page[-1].id
        after = page[-1].id


def _compare(
    kind: str, django_rows: Iterable[Integration], service_rows: Sequence[DigestResult], salt: bytes
) -> list[Finding]:
    service = {result.legacy_id: result for result in service_rows}
    found: list[Finding] = []
    for row in django_rows:
        category = classify(row, service.pop(row.id, None), salt)
        found.append(Finding(legacy_id=row.id, team_id=row.team_id, category=category))
    for result in service.values():
        found.append(Finding(legacy_id=result.legacy_id, team_id=result.team_id, category=classify(None, result, salt)))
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
    """Merges both stores by legacy id. Each comparison holds at most one Django chunk and one service page."""
    after: int | None = None
    while True:
        salt = new_salt()
        page = client.digests(kind, salt=salt, after_legacy_id=after, limit=page_size)
        upper = page.next_after_legacy_id
        service_ids = [result.legacy_id for result in page.results]
        start = 0
        # The last page holds every Django row after the cursor, so it can span many chunks.
        for django_rows, covered in _django_chunks(kind, after=after, upper=upper, chunk=page_size):
            end = len(service_ids) if covered is None else bisect_right(service_ids, covered)
            yield from _compare(kind, django_rows, page.results[start:end], salt)
            start = end
        if upper is None:
            return
        after = upper


def scan_kind(
    kind: str,
    *,
    client: DigestClient | None = None,
    page_size: int = PAGE_ROWS,
    max_candidates: int | None = None,
) -> ScanResult:
    """The first pass over every row of `kind` in both stores.

    Raises `IntegrationServiceUnavailable` when the service fails, so a failed run reports nothing.
    """
    client = client or DigestClient()
    limit = MAX_CANDIDATES if max_candidates is None else max_candidates
    counts: Counter[Category] = Counter()
    candidates: list[int] = []
    unconfirmed = 0
    for finding in _scan(kind, client, page_size):
        if finding.category in MISMATCHES and len(candidates) < limit:
            candidates.append(finding.legacy_id)
            continue
        counts[finding.category] += 1
        if finding.category in MISMATCHES:
            unconfirmed += 1
    if unconfirmed:
        logger.warning("integrations_reconcile_candidates_capped", kind=kind, unconfirmed=unconfirmed, limit=limit)
    return ScanResult(counts=dict(counts), candidates=candidates)


def _confirm(kind: str, client: DigestClient, legacy_ids: Sequence[int], page_size: int) -> dict[int, Finding]:
    confirmed: dict[int, Finding] = {}
    for start in range(0, len(legacy_ids), page_size):
        chunk = legacy_ids[start : start + page_size]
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


def confirm_kind(
    kind: str,
    candidates: Sequence[int],
    counts: Mapping[Category, int],
    *,
    repair: bool = False,
    force: bool = False,
    client: DigestClient | None = None,
    page_size: int = PAGE_ROWS,
) -> ReconcileReport:
    """Reads the candidates of a scan again, keeps the mismatches that are still there and, with `repair`, repairs them.

    A `content` repair also needs `force`. `metadata`, `service_ahead` and `digest_error` are never repaired.
    """
    if force and not repair:
        raise ValueError("force needs repair")
    client = client or DigestClient()
    totals: Counter[Category] = Counter(counts)
    second = _confirm(kind, client, candidates, page_size) if candidates else {}
    findings: list[Finding] = []
    for legacy_id in candidates:
        # A row gone from both stores matches.
        finding = second.get(legacy_id)
        category = finding.category if finding else Category.MATCH
        totals[category] += 1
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
        counts={category: totals[category] for category in Category},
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


def push_counts(reports: Sequence[ReconcileReport], failed: int) -> None:
    """Replaces the pushed counts with the counts of one hourly run, in one Pushgateway group.

    Each push costs the gateway work for every series it holds, and the gateway takes one push at a time. So the
    group holds a fixed set of series plus one series per confirmed mismatch, also when every kind is enrolled.
    """
    totals: Counter[Category] = Counter()
    with pushed_metrics_registry(PUSHGATEWAY_JOB) as registry:
        mismatches = Gauge(
            "integrations_mirror_reconcile_rows",
            "Confirmed mismatches of the last hourly reconcile, by kind and category. Only non-zero counts.",
            labelnames=["kind", "category"],
            registry=registry,
        )
        categories = Gauge(
            "integrations_mirror_reconcile_category_rows",
            "Rows of the last hourly reconcile, by category, summed over its kinds.",
            labelnames=["category"],
            registry=registry,
        )
        kinds = Gauge(
            "integrations_mirror_reconcile_kinds",
            "Kinds in the last hourly reconcile, by outcome. A failed kind has no counts in that run.",
            labelnames=["outcome"],
            registry=registry,
        )
        for report in reports:
            totals.update(report.counts)
            for category, count in report.counts.items():
                if category in MISMATCHES and count:
                    mismatches.labels(kind=report.kind, category=category.value).set(count)
        for category in Category:
            categories.labels(category=category.value).set(totals[category])
        kinds.labels(outcome="reconciled").set(len(reports))
        kinds.labels(outcome="failed").set(failed)


def known_kinds() -> list[str]:
    """Every kind a row can have: the public kinds and the kinds that products register."""
    return [kind for kind, _ in integration_kind_choices()]


def _kinds_with_rows() -> set[str]:
    return set(Integration._base_manager.using(DEFAULT_DB_ALIAS).order_by().values_list("kind", flat=True).distinct())


def enrolled_kinds() -> list[str]:
    """The kinds that the hourly run reconciles.

    A kind that a payload of the rollout flag names stays in, also when no Django row of the kind is left.
    A payload with every kind (`*`) adds the kinds that have Django rows and one hourly slice of known kinds.
    The daily sweep catches service-only rows without scanning every empty kind on every run.
    When the flag definitions are not loaded, they are the kinds that at least one team with a Django row of
    that kind dual writes.
    """
    named = flag_payload_kinds()
    if named is not None:
        named_kinds = set(named - {ALL_KINDS})
        if ALL_KINDS in named:
            named_kinds |= _kinds_with_rows()
            named_kinds.update(sorted(known_kinds())[datetime.now(UTC).hour :: 24])
        return sorted(named_kinds)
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
def reconcile_integration_kinds(
    kinds: list[str],
    repair: bool = False,
    force: bool = False,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    push: bool = False,
) -> None:
    """The first pass over each kind, one kind after the other. It queues one confirm pass for all of them.

    Hourly runs skip failed kinds so the others continue. Manual runs propagate failures.
    """
    if not settings.CREDENTIALS_SERVICE_URL:
        return
    if force and not repair:
        raise ValueError("force needs repair")
    scans: dict[str, dict[str, object]] = {}
    failed: list[str] = []
    budget = MAX_CANDIDATES
    for kind in kinds:
        try:
            scan = scan_kind(kind, max_candidates=budget)
        except Exception as error:
            if not push:
                raise
            logger.warning("integrations_reconcile_scan_failed", kind=kind, error_type=type(error).__name__)
            failed.append(kind)
            continue
        budget -= len(scan.candidates)
        scans[kind] = {
            "candidates": scan.candidates,
            "counts": {category.value: count for category, count in scan.counts.items()},
        }
    has_candidates = any(scan["candidates"] for scan in scans.values())
    confirm_integration_kinds.apply_async(
        kwargs={"scans": scans, "failed": failed, "repair": repair, "force": force, "push": push},
        countdown=settle_seconds if has_candidates else 0,
    )


@shared_task(ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value)
@skip_team_scope_audit
def confirm_integration_kinds(
    scans: dict[str, dict[str, Any]],
    failed: list[str] | None = None,
    repair: bool = False,
    force: bool = False,
    push: bool = False,
) -> None:
    """The second pass. With `push`, it replaces the pushed counts with the counts of these kinds.

    Only the hourly run pushes, because it holds every enrolled kind. A push for fewer kinds would remove the
    counts of the others.
    """
    if not settings.CREDENTIALS_SERVICE_URL:
        return
    reports: list[ReconcileReport] = []
    failed_kinds = list(failed or [])
    for kind, scan in scans.items():
        first_pass = {Category(category): count for category, count in scan["counts"].items()}
        try:
            reports.append(confirm_kind(kind, scan["candidates"], first_pass, repair=repair, force=force))
        except Exception as error:
            if not push:
                raise
            logger.warning("integrations_reconcile_confirm_failed", kind=kind, error_type=type(error).__name__)
            failed_kinds.append(kind)
    if push:
        if failed_kinds and not reports:
            raise RuntimeError("No integration kinds could be reconciled")
        push_counts(reports, failed=len(failed_kinds))


@shared_task(ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value)
@skip_team_scope_audit
def reconcile_integrations_kind(kind: str, **_: Any) -> None:
    """Does nothing. It drains the messages that the per-kind hourly run queued before one run held every kind."""


@shared_task(ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value)
@skip_team_scope_audit
def confirm_integrations_kind(kind: str, **_: Any) -> None:
    """Does nothing. It drains the messages that the per-kind hourly run queued before one run held every kind."""


@shared_task(ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value)
@skip_team_scope_audit
def reconcile_enrolled_integration_kinds() -> None:
    """The hourly check: counts only, no repair."""
    if not settings.CREDENTIALS_SERVICE_URL:
        return
    reconcile_integration_kinds.delay(kinds=enrolled_kinds(), push=True)
