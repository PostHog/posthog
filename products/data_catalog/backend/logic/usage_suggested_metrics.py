"""The Suggested list of a usage scan: proposals and uncovered measures, ranked when the scan writes them."""

import hashlib
import dataclasses
from collections.abc import Iterable, Sequence
from uuid import UUID

from django.db import transaction
from django.db.models.fields.json import KeyTransform

from pydantic import TypeAdapter

from posthog.hogql.database.schema.information_schema import references_denied_table

from posthog.dataclasses import frozen

from ..facade.contracts import ProposedMetric, SectionFailure, SuggestedMetric, SuggestedMetricsPage, UncoveredGroup
from ..facade.enums import ShapeOutcome, UsageSection
from ..models import UsageSnapshot
from .usage_snapshots import (
    STORED_SAMPLE_SQL_CHARS,
    ShownCharts,
    UsageReader,
    done_snapshots_newest_first,
    shown_charts,
    tables_named,
    write_payload_sections,
)

# A read hides the rows that the reader may not see, and the next rows take their place, so the scan keeps
# more rows than the list shows.
STORED_SUGGESTED_METRICS = 200
# The list shows at most this many rows, so its count and its search stop there too.
SHOWN_SUGGESTED_METRICS = 70

_ROWS_ADAPTER = TypeAdapter(list[SuggestedMetric])
_FAILURES_ADAPTER = TypeAdapter(list[SectionFailure])


@frozen
class _Candidate:
    row: SuggestedMetric
    source: ProposedMetric | UncoveredGroup


def _proposal_key(proposal: ProposedMetric) -> str:
    # The drafter can give two proposals one name, and the definition keeps them apart.
    return f"proposal-{proposal.name}-{hashlib.sha256(proposal.definition.encode()).hexdigest()[:8]}"


def _proposal_row(proposal: ProposedMetric) -> SuggestedMetric:
    return SuggestedMetric(
        key=_proposal_key(proposal),
        is_proposal=True,
        name=proposal.name,
        measure=None,
        description=proposal.description,
        sql=proposal.definition,
        measures=proposal.measures,
        outcome=ShapeOutcome.UNCOVERED,
        matched_metric_id=None,
        complexity=proposal.complexity,
        priority=proposal.priority,
        people=proposal.people,
        built=proposal.built,
        views=proposal.views,
        charts=proposal.charts,
        other_charts=proposal.other_charts,
        surfaces=proposal.surfaces,
        agents=proposal.agents,
        proposal_key=None,
        tables=None,
    )


def _group_row(group: UncoveredGroup, proposal_key: str | None) -> SuggestedMetric:
    return SuggestedMetric(
        key=group.fingerprint_digest,
        is_proposal=False,
        name=group.draft_name,
        measure=group.measure,
        description=group.draft_description or "",
        sql=group.draft_definition or group.sample_sql,
        measures=1,
        outcome=group.outcome,
        matched_metric_id=group.matched_metric_id,
        complexity=group.complexity,
        priority=group.priority,
        people=group.distinct_people,
        built=group.built,
        views=group.views,
        charts=[],
        other_charts=0,
        surfaces=[],
        agents=None,
        proposal_key=proposal_key,
        tables=None,
    )


def _tables_of_all(sqls: Iterable[str]) -> frozenset[str] | None:
    tables: set[str] = set()
    for sql in sqls:
        named = tables_named(sql)
        if named is None:
            return None
        tables |= named
    return frozenset(tables)


def _group_tables(group: UncoveredGroup) -> frozenset[str] | None:
    # The scan may have cut a sample query of this length, and the cut part can name any table.
    if len(group.sample_sql) >= STORED_SAMPLE_SQL_CHARS:
        return None
    return _tables_of_all([group.sample_sql, *([group.draft_definition] if group.draft_definition else [])])


def _proposal_tables(proposal: ProposedMetric, groups: dict[str, UncoveredGroup]) -> frozenset[str] | None:
    # A read hides a proposal when it hides one of the merged measures, so the SQL of each measure counts too.
    members = [groups[digest] for digest in proposal.fingerprint_digests if digest in groups]
    if not members or len(members) < len(proposal.fingerprint_digests):
        return None
    tables = _tables_of_all([proposal.definition])
    if tables is None:
        return None
    for member in members:
        member_tables = _group_tables(member)
        if member_tables is None:
            return None
        tables |= member_tables
    return tables


def build_suggested_metrics(
    uncovered: Sequence[UncoveredGroup], proposed_metrics: Sequence[ProposedMetric]
) -> list[SuggestedMetric]:
    """The top rows of the Suggested list, ranked by priority, then complexity, people, built and views.

    The rows are proposals and every measure that no catalog metric covers. Each row carries the tables
    its SQL names, so a read can filter the rows for a reader without parsing SQL.
    """
    proposal_keys = {
        digest: _proposal_key(proposal) for proposal in proposed_metrics for digest in proposal.fingerprint_digests
    }
    candidates = [
        *(_Candidate(row=_proposal_row(proposal), source=proposal) for proposal in proposed_metrics),
        *(
            _Candidate(row=_group_row(group, proposal_keys.get(group.fingerprint_digest)), source=group)
            for group in uncovered
            if group.outcome != ShapeOutcome.COVERED
        ),
    ]
    candidates.sort(
        key=lambda candidate: (
            -candidate.row.priority,
            -candidate.row.complexity,
            -candidate.row.people,
            -candidate.row.built,
            -candidate.row.views,
            candidate.row.key,
        )
    )
    stored = candidates[:STORED_SUGGESTED_METRICS]
    # A read shows a merged measure on its own only when the reader may not see its proposal. A proposal can
    # rank below its measures, so each stored measure's proposal is stored too, even past the cut.
    merged_into = {candidate.row.proposal_key for candidate in stored if candidate.row.proposal_key}
    stored += [candidate for candidate in candidates[STORED_SUGGESTED_METRICS:] if candidate.row.key in merged_into]
    groups = {group.fingerprint_digest: group for group in uncovered}
    rows = []
    for candidate in stored:
        tables = (
            _proposal_tables(candidate.source, groups)
            if isinstance(candidate.source, ProposedMetric)
            else _group_tables(candidate.source)
        )
        rows.append(dataclasses.replace(candidate.row, tables=None if tables is None else sorted(tables)))
    return rows


def write_suggested_metrics(team_id: int, snapshot_id: UUID, rows: list[SuggestedMetric]) -> None:
    UsageSnapshot.objects.for_team(team_id).filter(id=snapshot_id).update(
        suggested_metrics=_ROWS_ADAPTER.dump_python(rows, mode="json")
    )


def write_uncovered_sections(
    team_id: int,
    snapshot_id: UUID,
    *,
    uncovered: list[UncoveredGroup],
    proposed_metrics: list[ProposedMetric],
    suggested_metrics: list[SuggestedMetric],
) -> None:
    """Write the uncovered and proposed sections and the Suggested list built from them, all or none.

    A read takes a scan with no list for one whose list was never built, so the list must not fail alone.
    """
    with transaction.atomic():
        write_payload_sections(team_id, snapshot_id, uncovered=uncovered, proposed_metrics=proposed_metrics)
        write_suggested_metrics(team_id, snapshot_id, suggested_metrics)


def _readable(row: SuggestedMetric, reader: UsageReader, denied_tables: set[str]) -> bool:
    if row.matched_metric_id is not None and row.matched_metric_id not in reader.visible_metric_ids:
        return False
    return not denied_tables or (row.tables is not None and not references_denied_table(row.tables, denied_tables))


def visible_suggested_metrics(rows: Sequence[SuggestedMetric], reader: UsageReader) -> list[SuggestedMetric]:
    """The rows that the reader may see, in rank order, up to the rows that the list shows.

    A row is hidden when the reader may not see its matched metric, or when its SQL names a table that the
    reader is denied. A measure is hidden too when the reader sees the proposal that merges it, because the
    proposal row shows it.
    """
    if not reader.may_read_queries:
        return []
    denied_tables = set(reader.denied_tables)
    readable = [row for row in rows if _readable(row, reader, denied_tables)]
    proposal_keys = {row.key for row in readable if row.is_proposal}
    shown = [row for row in readable if row.proposal_key not in proposal_keys]
    return shown[:SHOWN_SUGGESTED_METRICS]


def _matches(row: SuggestedMetric, search: str) -> bool:
    needle = search.casefold()
    return any(needle in text.casefold() for text in (row.name or "", row.measure or "", row.description))


def suggested_metrics_page(
    team_id: int, reader: UsageReader, *, limit: int, offset: int, search: str
) -> SuggestedMetricsPage | None:
    """One page of the Suggested list of the newest finished scan, or None when no scan has finished."""
    snapshot = (
        done_snapshots_newest_first(team_id)
        .values("id", "window_start", "window_end", "computed_at", "suggested_metrics")
        .first()
    )
    if snapshot is None:
        return None
    rows = visible_suggested_metrics(_ROWS_ADAPTER.validate_python(snapshot["suggested_metrics"] or []), reader)
    matching = [row for row in rows if _matches(row, search)] if search else rows
    page = matching[offset : offset + limit]
    charts = shown_charts([ShownCharts(charts=row.charts, other_charts=row.other_charts) for row in page], reader)
    return SuggestedMetricsPage(
        window_start=snapshot["window_start"],
        window_end=snapshot["window_end"],
        computed_at=snapshot["computed_at"],
        count=len(matching),
        results=[
            dataclasses.replace(row, charts=shown.charts, other_charts=shown.other_charts)
            for row, shown in zip(page, charts, strict=True)
        ],
        failure_reason=None
        if snapshot["suggested_metrics"] is not None
        else _uncovered_failure(team_id, snapshot["id"]),
    )


def _uncovered_failure(team_id: int, snapshot_id: UUID) -> str | None:
    # The scan writes the list in the same transaction as the uncovered section, so only a scan without a list can
    # have a failed uncovered step. Reading the failure from the large payload is left to that case.
    failed_sections = (
        UsageSnapshot.objects.for_team(team_id)
        .filter(id=snapshot_id)
        .values_list(KeyTransform("failed_sections", "payload"), flat=True)
        .first()
    )
    failures = _FAILURES_ADAPTER.validate_python(failed_sections or [])
    return next((failure.reason for failure in failures if failure.section == UsageSection.UNCOVERED), None)
