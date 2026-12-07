from collections import defaultdict
from collections.abc import Collection
from datetime import datetime

from django.db import connection, transaction

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.event_usage import report_user_or_team_action
from posthog.models import Team, User
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.schema_enums import ProductKey

from products.wizard.backend.facade.contracts import (
    RecordWizardScanInput,
    WizardDetectedWarehouseSource,
    WizardScanResult,
    WizardScanTool,
)
from products.wizard.backend.logic.discovery import discovery_to_mapping
from products.wizard.backend.models import WizardDetectedTool, WizardScan
from products.wizard.backend.observability.config import (
    WIZARD_POSTHOG_ALTERNATIVE_DETECTED_EVENT,
    WIZARD_POSTHOG_ALTERNATIVE_REMOVED_EVENT,
)
from products.wizard.backend.tool_catalog.catalog import classify_tool, kinds_alternative_to


@frozen
class _PostHogAlternativeSighting:
    kind: str
    alternative_to: tuple[str, ...]
    first_detection: bool
    # Seen again after a scan of the workspace no longer found it.
    returned: bool
    signal_sources: tuple[str, ...]


@frozen
class _PostHogAlternativeRemoval:
    kind: str
    alternative_to: tuple[str, ...]


@frozen
class _ScanChanges:
    sightings: tuple[_PostHogAlternativeSighting, ...]
    removals: tuple[_PostHogAlternativeRemoval, ...]


def _signals_json(tool: WizardScanTool) -> list[dict[str, str | None]]:
    return [{"source": signal.source, "name": signal.name, "file": signal.file} for signal in tool.signals]


def _classify(row: WizardDetectedTool) -> None:
    classification = classify_tool(row.kind)
    row.warehouse_source_type = classification.warehouse_source_type if classification else None
    row.alternative_to = list(classification.alternative_to) if classification else []


def _apps_by_kind(tools: tuple[WizardScanTool, ...]) -> dict[str, list[str]]:
    apps: dict[str, set[str]] = {}
    for tool in tools:
        paths = apps.setdefault(tool.kind, set())
        if tool.app is not None:
            paths.add(tool.app)
    return {kind: sorted(paths) for kind, paths in apps.items()}


def record_scan(params: RecordWizardScanInput) -> WizardScanResult:
    # A scan can repeat the same kind when the wizard matches it in two manifests. The first wins.
    tools: dict[str, WizardScanTool] = {}
    for tool in params.tools:
        tools.setdefault(tool.kind, tool)
    # A kind repeated once per app keeps every app that uses it.
    apps = _apps_by_kind(params.tools)

    # A child environment's scans are stored under its parent team. The lookup, the created row and the lock
    # must use the same id, or a replayed session misses its stored scan and fails on the unique constraint.
    team_id = resolve_effective_team_id(params.team_id)

    with transaction.atomic():
        _lock_workspace(team_id, params.workspace_fingerprint)
        scan, created = WizardScan.objects.for_team(team_id, canonical=True).get_or_create(
            team_id=team_id,
            session_id=params.session_id,
            defaults={
                "created_by_id": params.created_by_id,
                "workspace_fingerprint": params.workspace_fingerprint,
                "program": params.program,
                "wizard_version": params.wizard_version,
                "scanned_at": params.scanned_at,
                "detected_count": len(tools),
                "discovery": discovery_to_mapping(params.discovery) if params.discovery is not None else None,
            },
        )
        if not created:
            return WizardScanResult(id=scan.id, created=False)

        # Tool state follows the newest scan of the workspace. A scan that arrives after a newer one is stored,
        # but it changes nothing, even when the newer scan found no tools at all. Both reads use the writer, because
        # a lagging read replica can miss the scan or tool rows that the previous holder of the lock committed.
        newer_scan_exists = (
            WizardScan.objects.for_team(team_id, canonical=True)
            .using("default")
            .filter(workspace_fingerprint=params.workspace_fingerprint, scanned_at__gt=scan.scanned_at)
            .exists()
        )
        if not newer_scan_exists:
            existing = {
                row.kind: row
                for row in WizardDetectedTool.objects.for_team(team_id, canonical=True)
                .using("default")
                .filter(workspace_fingerprint=params.workspace_fingerprint)
            }
            changes = _apply_scan(scan, tools, apps, existing, complete=params.complete)
            # robust: the scan is already stored, so an analytics failure must not turn the request into a 500.
            # A lambda rather than functools.partial, because Django logs a robust callback's failure through
            # its __qualname__, which a partial does not have.
            transaction.on_commit(lambda: _report_posthog_alternative_changes(scan, changes), robust=True)

    return WizardScanResult(id=scan.id, created=True)


def _lock_workspace(team_id: int, workspace_fingerprint: str) -> None:
    # Scans of one workspace from different sessions write the same tool rows. Without the lock, two first scans
    # both insert a row and one fails on the unique constraint, and the newest-scan check can miss a scan that
    # commits in between. The lock ends with the transaction.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))", [team_id, f"wizard-scan:{workspace_fingerprint}"]
        )


def _apply_scan(
    scan: WizardScan,
    tools: dict[str, WizardScanTool],
    apps: dict[str, list[str]],
    existing: dict[str, WizardDetectedTool],
    *,
    complete: bool,
) -> _ScanChanges:
    scanned_at: datetime = scan.scanned_at
    to_create: list[WizardDetectedTool] = []
    to_update: list[WizardDetectedTool] = []
    sightings: list[_PostHogAlternativeSighting] = []
    removals: list[_PostHogAlternativeRemoval] = []

    for kind, tool in tools.items():
        row = existing.get(kind)
        returned = row is not None and row.removed_at is not None
        if row is None:
            row = WizardDetectedTool(
                team_id=scan.team_id,
                workspace_fingerprint=scan.workspace_fingerprint,
                kind=kind,
                first_seen_scan=scan,
                first_seen_at=scanned_at,
            )
            to_create.append(row)
        else:
            to_update.append(row)
        row.signals = _signals_json(tool)
        row.apps = apps.get(kind, [])
        row.last_seen_scan = scan
        row.last_seen_at = scanned_at
        row.removed_in_scan = None
        row.removed_at = None
        _classify(row)
        if row.alternative_to:
            sightings.append(
                _PostHogAlternativeSighting(
                    kind=kind,
                    alternative_to=tuple(row.alternative_to),
                    first_detection=kind not in existing,
                    returned=returned,
                    signal_sources=tuple(sorted({signal.source for signal in tool.signals})),
                )
            )

    for kind, row in existing.items():
        if complete and kind not in tools and row.removed_at is None:
            row.removed_in_scan = scan
            row.removed_at = scanned_at
            to_update.append(row)
            if row.alternative_to:
                removals.append(
                    _PostHogAlternativeRemoval(
                        kind=kind,
                        alternative_to=tuple(row.alternative_to),
                    )
                )

    # Scoped explicitly, because the ambient team context is not always the scanned team.
    tools_of_team = WizardDetectedTool.objects.for_team(scan.team_id)
    tools_of_team.bulk_create(to_create)
    tools_of_team.bulk_update(
        to_update,
        [
            "signals",
            "apps",
            "warehouse_source_type",
            "alternative_to",
            "last_seen_scan",
            "last_seen_at",
            "removed_in_scan",
            "removed_at",
        ],
    )
    return _ScanChanges(sightings=tuple(sightings), removals=tuple(removals))


def _report_posthog_alternative_changes(scan: WizardScan, changes: _ScanChanges) -> None:
    if not changes.sightings and not changes.removals:
        return
    team = Team.objects.select_related("organization").get(id=scan.team_id)
    user = User.objects.filter(id=scan.created_by_id).first() if scan.created_by_id else None
    scan_properties = {
        "program": scan.program,
        "wizard_version": scan.wizard_version,
        "wizard_session_id": scan.session_id,
        "workspace_fingerprint": scan.workspace_fingerprint,
    }

    def report(event: str, properties: dict[str, object]) -> None:
        report_user_or_team_action(
            event,
            {**scan_properties, **properties},
            user=user,
            team=team,
            # The user's current organization can differ from the scanned project's.
            organization=team.organization,
        )

    for sighting in changes.sightings:
        report(
            WIZARD_POSTHOG_ALTERNATIVE_DETECTED_EVENT,
            {
                "kind": sighting.kind,
                "alternative_to": list(sighting.alternative_to),
                "first_detection": sighting.first_detection,
                "returned": sighting.returned,
                "signal_sources": list(sighting.signal_sources),
            },
        )
    for removal in changes.removals:
        report(
            WIZARD_POSTHOG_ALTERNATIVE_REMOVED_EVENT,
            {
                "kind": removal.kind,
                "alternative_to": list(removal.alternative_to),
            },
        )
    if any(ProductKey.WORKFLOWS in sighting.alternative_to for sighting in changes.sightings):
        _set_organization_email_providers(str(team.organization_id))


def _set_organization_email_providers(organization_id: str) -> None:
    # Removed tools count too, so a later scan that finds fewer providers keeps the ones found before. Matched by
    # kind rather than the stored `alternative_to`, which is empty on rows written before a provider was tagged.
    providers = sorted(
        WizardDetectedTool.objects.unscoped()
        .using("default")
        .filter(team__organization_id=organization_id, kind__in=kinds_alternative_to(ProductKey.WORKFLOWS))
        .order_by()
        .values_list("kind", flat=True)
        .distinct()
    )
    posthoganalytics.group_identify("organization", organization_id, properties={"email_providers": providers})


def organization_has_detected_tool(*, organization_id: str, kinds: Collection[str]) -> bool:
    # Reads across teams on purpose: the question is whether any project in the organization uses the tool.
    return (
        WizardDetectedTool.objects.unscoped()
        .filter(team__organization_id=organization_id, kind__in=kinds, removed_at__isnull=True)
        .exists()
    )


# A Postgres that runs on Supabase would otherwise show up as both, and import the same tables twice.
def _superseded(kind: str, kinds_in_workspace: set[str]) -> bool:
    classification = classify_tool(kind)
    return classification is not None and any(other in kinds_in_workspace for other in classification.superseded_by)


def list_detected_warehouse_sources(
    team_id: int, *, seen_since: datetime | None = None
) -> tuple[WizardDetectedWarehouseSource, ...]:
    rows = WizardDetectedTool.objects.for_team(team_id).filter(
        removed_at__isnull=True,
        warehouse_source_type__isnull=False,
    )
    if seen_since is not None:
        rows = rows.filter(last_seen_at__gte=seen_since)

    detected = list(
        rows.order_by("-last_seen_at").only(
            "kind", "workspace_fingerprint", "warehouse_source_type", "first_seen_at", "last_seen_at"
        )
    )
    kinds_by_workspace: dict[str, set[str]] = defaultdict(set)
    for row in detected:
        kinds_by_workspace[row.workspace_fingerprint].add(row.kind)

    # One workspace per row, so two repositories of one project can report the same source.
    sources: dict[str, WizardDetectedWarehouseSource] = {}
    for row in detected:
        source_type = row.warehouse_source_type
        if not source_type or _superseded(row.kind, kinds_by_workspace[row.workspace_fingerprint]):
            continue
        sources.setdefault(
            source_type,
            WizardDetectedWarehouseSource(
                kind=row.kind,
                warehouse_source_type=source_type,
                first_seen_at=row.first_seen_at,
                last_seen_at=row.last_seen_at,
            ),
        )
    return tuple(sources.values())
