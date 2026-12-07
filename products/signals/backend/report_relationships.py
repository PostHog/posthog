"""Every direct link between a report and the others, read from both ends.

`report_link_summary.py` picks the one link an inbox card shows. An agent that scans the inbox needs
every kind of link instead, in both directions, without opening the work log of each report. This
module reads those links for a whole list page in a fixed number of queries. It keeps only the links
whose other report the caller can retrieve, so a deleted report never shows up as a title, an id, or
a count.

A link is read relative to the report it is listed on. `outgoing` is the stored sentence: "this
report `kind` that report". `incoming` is the same row read from its target: "that report `kind` this
report". An incoming `part_of` is a step of this plan, and an incoming `recurrence_of` is a later
report that says this one came back.
"""

from collections.abc import Collection, Sequence
from itertools import zip_longest

from django.db.models import TextChoices

from posthog.dataclasses import frozen

from products.signals.backend.enums import ReportLinkKind
from products.signals.backend.models import SignalReport
from products.signals.backend.typed_report_links import (
    incoming_links_by_report,
    linked_reports,
    outgoing_links_by_report,
)


class RelationshipDirection(TextChoices):
    OUTGOING = "outgoing", "Outgoing"
    INCOMING = "incoming", "Incoming"


@frozen
class RelatedReportRef:
    id: str
    title: str | None
    status: str


@frozen
class ReportRelationship:
    kind: ReportLinkKind
    direction: RelationshipDirection
    report: RelatedReportRef
    reason: str | None
    step_position: int | None


@frozen
class RelationshipCount:
    kind: ReportLinkKind
    direction: RelationshipDirection
    count: int


@frozen
class ReportRelationshipSummary:
    total: int
    counts: tuple[RelationshipCount, ...]
    preview: tuple[ReportRelationship, ...]
    has_more: bool


@frozen
class ReportRelationshipPage:
    total: int
    counts: tuple[RelationshipCount, ...]
    relationships: tuple[ReportRelationship, ...]
    next_offset: int | None


RELATIONSHIP_PREVIEW_LIMIT = 5
RELATIONSHIP_PAGE_DEFAULT_LIMIT = 50
RELATIONSHIP_PAGE_MAX_LIMIT = 200

_PREFERRED_KIND_ORDER = (
    ReportLinkKind.RECURRENCE_OF,
    ReportLinkKind.DUPLICATE_OF,
    ReportLinkKind.PART_OF,
    ReportLinkKind.DEPENDS_ON,
    ReportLinkKind.FOLLOW_UP_OF,
)
# A kind added later sorts after the ones above instead of failing the read.
_KIND_ORDER: tuple[ReportLinkKind, ...] = (
    *_PREFERRED_KIND_ORDER,
    *(kind for kind in ReportLinkKind if kind not in _PREFERRED_KIND_ORDER),
)
_DIRECTION_ORDER = (RelationshipDirection.OUTGOING, RelationshipDirection.INCOMING)
_GROUP_RANK = {
    (kind, direction): rank
    for rank, (kind, direction) in enumerate(
        (kind, direction) for kind in _KIND_ORDER for direction in _DIRECTION_ORDER
    )
}


def relationships_by_report(
    *, team_id: int, report_ids: Collection[str], monitoring_enabled: bool
) -> dict[str, list[ReportRelationship]]:
    """The visible direct links of each report, keyed by report id, in a fixed number of queries.

    Each report's list is grouped by kind in `_KIND_ORDER`, outgoing before incoming, and oldest
    first inside a group. A plan's steps are oldest first too, which is the order `report_plan`
    gives them. Several rows that state the same link count once, and the oldest row's reason wins.
    Two kinds between the same pair of reports stay two links.
    """
    if not report_ids:
        return {}
    outgoing = outgoing_links_by_report(team_id=team_id, report_ids=report_ids)
    incoming = incoming_links_by_report(team_id=team_id, report_ids=report_ids)

    # A step's position counts the live steps of its plan. The plans on this page already have
    # their steps in `incoming`, so only the plans off the page need another read.
    off_page_plan_ids = {
        edge.target_id for edges in outgoing.values() for edge in edges if edge.kind == ReportLinkKind.PART_OF
    } - set(report_ids)
    off_page_steps = (
        incoming_links_by_report(team_id=team_id, report_ids=off_page_plan_ids, kinds=(ReportLinkKind.PART_OF,))
        if off_page_plan_ids
        else {}
    )
    step_ids_by_plan = {
        plan_id: list(dict.fromkeys(edge.source_id for edge in edges if edge.kind == ReportLinkKind.PART_OF))
        for plan_id, edges in (*incoming.items(), *off_page_steps.items())
    }

    other_ids = {
        *(edge.target_id for edges in outgoing.values() for edge in edges),
        *(edge.source_id for edges in incoming.values() for edge in edges),
        *(step_id for step_ids in step_ids_by_plan.values() for step_id in step_ids),
    }
    # The caller can retrieve every report of the team that is not deleted, so that is the
    # visibility check: a link whose other end fails it is dropped before anything is counted.
    visible = linked_reports(team_id=team_id, report_ids=other_ids)
    step_positions = {
        plan_id: {
            step_id: position
            for position, step_id in enumerate((step_id for step_id in step_ids if step_id in visible), start=1)
        }
        for plan_id, step_ids in step_ids_by_plan.items()
    }

    def reference(report_id: str) -> RelatedReportRef:
        report = visible[report_id]
        status = report.status
        if status == SignalReport.Status.MONITORING and not monitoring_enabled:
            status = SignalReport.Status.RESOLVED
        return RelatedReportRef(id=report_id, title=report.title, status=status)

    result: dict[str, list[ReportRelationship]] = {}
    for report_id in report_ids:
        unique: dict[tuple[ReportLinkKind, RelationshipDirection, str], ReportRelationship] = {}
        sides = [
            *((RelationshipDirection.OUTGOING, edge, edge.target_id) for edge in outgoing.get(report_id, [])),
            *((RelationshipDirection.INCOMING, edge, edge.source_id) for edge in incoming.get(report_id, [])),
        ]
        for direction, edge, other_id in sides:
            key = (edge.kind, direction, other_id)
            if other_id not in visible or key in unique:
                continue
            step_position = None
            if edge.kind == ReportLinkKind.PART_OF:
                plan_id, step_id = (
                    (other_id, report_id) if direction == RelationshipDirection.OUTGOING else (report_id, other_id)
                )
                step_position = step_positions.get(plan_id, {}).get(step_id)
            unique[key] = ReportRelationship(
                kind=edge.kind,
                direction=direction,
                report=reference(other_id),
                reason=edge.reason,
                step_position=step_position,
            )
        result[report_id] = sorted(
            unique.values(), key=lambda relationship: _GROUP_RANK[(relationship.kind, relationship.direction)]
        )
    return result


def relationship_counts(relationships: Sequence[ReportRelationship]) -> tuple[RelationshipCount, ...]:
    counts: dict[tuple[ReportLinkKind, RelationshipDirection], int] = {}
    for relationship in relationships:
        group = (relationship.kind, relationship.direction)
        counts[group] = counts.get(group, 0) + 1
    return tuple(
        RelationshipCount(kind=kind, direction=direction, count=count) for (kind, direction), count in counts.items()
    )


def summarize_relationships(
    relationships: Sequence[ReportRelationship], *, limit: int = RELATIONSHIP_PREVIEW_LIMIT
) -> ReportRelationshipSummary:
    """A bounded preview that a large plan cannot fill on its own.

    The preview takes the first link of each kind, then one link from each kind and direction in
    turn until it is full. It keeps the order of the full list, so it is a subset of what retrieve
    returns.
    """
    groups: dict[tuple[ReportLinkKind, RelationshipDirection], list[int]] = {}
    for index, relationship in enumerate(relationships):
        groups.setdefault((relationship.kind, relationship.direction), []).append(index)
    picked: list[int] = []
    for index, relationship in enumerate(relationships):
        if len(picked) < limit and all(relationships[other].kind != relationship.kind for other in picked):
            picked.append(index)
    for turn in zip_longest(*groups.values()):
        for index in turn:
            if len(picked) >= limit:
                break
            if index is not None and index not in picked:
                picked.append(index)
    return ReportRelationshipSummary(
        total=len(relationships),
        counts=relationship_counts(relationships),
        preview=tuple(relationships[index] for index in sorted(picked)),
        has_more=len(relationships) > len(picked),
    )


def relationship_page(
    relationships: Sequence[ReportRelationship], *, offset: int, limit: int
) -> ReportRelationshipPage:
    end = offset + limit
    return ReportRelationshipPage(
        total=len(relationships),
        counts=relationship_counts(relationships),
        relationships=tuple(relationships[offset:end]),
        next_offset=end if end < len(relationships) else None,
    )


def relationship_summaries(
    *, team_id: int, report_ids: Collection[str], monitoring_enabled: bool
) -> dict[str, ReportRelationshipSummary]:
    """The relationship summary of each report on a list page, keyed by report id."""
    return {
        report_id: summarize_relationships(relationships)
        for report_id, relationships in relationships_by_report(
            team_id=team_id, report_ids=report_ids, monitoring_enabled=monitoring_enabled
        ).items()
    }


def report_relationship_page(
    *, team_id: int, report_id: str, monitoring_enabled: bool, offset: int, limit: int
) -> ReportRelationshipPage:
    relationships = relationships_by_report(
        team_id=team_id, report_ids=[report_id], monitoring_enabled=monitoring_enabled
    ).get(report_id, [])
    return relationship_page(relationships, offset=offset, limit=limit)
