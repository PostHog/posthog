from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Optional

from posthog.schema import DatabaseSchemaManagedViewTableKind

from posthog.hogql.timings import HogQLTimings

from posthog.exceptions_capture import capture_exception
from posthog.models.team.team import Team

from products.revenue_analytics.backend.views import KIND_TO_CLASS, RevenueAnalyticsBaseView
from products.revenue_analytics.backend.views.core import BuiltQuery, SourceHandle
from products.revenue_analytics.backend.views.schemas import SCHEMAS
from products.revenue_analytics.backend.views.sources.helpers import events_expr_for_team
from products.revenue_analytics.backend.views.sources.registry import BUILDERS
from products.warehouse_sources.backend.facade.api import list_revenue_sources
from products.warehouse_sources.backend.facade.contracts import RevenueSource
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

SUPPORTED_SOURCES: list[ExternalDataSourceType] = [ExternalDataSourceType.STRIPE]


def list_supported_revenue_sources(team_id: int) -> list[RevenueSource]:
    """The team's live sources of a type revenue analytics builds views for."""
    return list_revenue_sources(team_id, source_types=SUPPORTED_SOURCES)


def _iter_source_handles(
    team: Team, timings: HogQLTimings, sources: Sequence[RevenueSource] | None = None
) -> Iterable[SourceHandle]:
    with timings.measure("for_events", emit_span=True):
        events = team.revenue_analytics_config.events
        if events:
            # Prepared here, once per team: resolving filter property types queries Postgres, and
            # handles must carry everything the builders need so deferred building does no I/O.
            try:
                events_filter_expr = events_expr_for_team(team)
            except Exception as e:
                # A test-account filter that cannot resolve, for example one naming a deleted
                # cohort, must cost only the events views. Skip them so the external sources
                # below still yield their handles.
                capture_exception(e, {"team_id": team.pk, "handle_type": "events"})
            else:
                for event in events:
                    yield SourceHandle(type="events", team=team, event=event, events_filter_expr=events_filter_expr)

    with timings.measure("for_schema_sources", emit_span=True):
        if sources is None:
            sources = list_supported_revenue_sources(team.pk)
        for source in sources:
            if source.enabled and source.source_type in SUPPORTED_SOURCES:
                with timings.measure(f"source.{source.id}"):
                    yield SourceHandle(
                        type=source.source_type.lower(),  # type: ignore[arg-type]
                        team=team,
                        source=source,
                    )


def _query_to_view(
    query: BuiltQuery, view_kind: DatabaseSchemaManagedViewTableKind, handle: SourceHandle
) -> RevenueAnalyticsBaseView:
    schema = SCHEMAS[view_kind]
    view_cls = KIND_TO_CLASS[view_kind]

    if handle.source is not None:
        id = query.key  # Stable key (i.e. table.id)
        name = f"{query.prefix}.{schema.source_suffix}"
    else:
        id = name = f"{query.prefix}.{schema.events_suffix}"

    return view_cls(
        id=id,
        name=name,
        prefix=query.prefix,
        query=query.query.to_hogql(),
        fields=schema.fields,
        source_id=str(handle.source.id) if handle.source else None,
        event_name=handle.event.eventName if handle.event else None,
    )


def list_revenue_source_handles(
    team: Team, timings: Optional[HogQLTimings] = None, sources: Sequence[RevenueSource] | None = None
) -> list[SourceHandle]:
    """The I/O half of view building: one handle per configured revenue event and enabled source.

    Callers that defer view construction fetch these up front and run
    `build_revenue_views_for_handles` later, off the fetch path. Callers that already hold the
    sources from `list_revenue_sources` pass them as `sources` to skip that query.
    """
    if timings is None:
        timings = HogQLTimings()
    return list(_iter_source_handles(team, timings, sources))


def build_all_revenue_analytics_views(
    team: Team, timings: Optional[HogQLTimings] = None, sources: Sequence[RevenueSource] | None = None
) -> list[RevenueAnalyticsBaseView]:
    """Build all revenue-analytics views for a team.

    Walks event and external sources, runs registered builders per view kind, and
    returns concrete `RevenueAnalytics*View` instances with schema-driven fields
    and names (events omit source_id; warehouse sets it).
    """
    if timings is None:
        timings = HogQLTimings()

    return build_revenue_views_for_handles(list(_iter_source_handles(team, timings, sources)), timings)


def build_revenue_views_for_handles(
    handles: list[SourceHandle], timings: Optional[HogQLTimings] = None
) -> list[RevenueAnalyticsBaseView]:
    """The pure half of view building: run the registered builders for already-fetched handles.

    Does no I/O beyond what each handle carries, so it can run lazily at table-resolution time.
    """
    if timings is None:
        timings = HogQLTimings()

    views: list[RevenueAnalyticsBaseView] = []
    for handle in handles:
        identifier = handle.event.eventName if handle.event else handle.source.id if handle.source else None
        with timings.measure(f"builder.{handle.type}.{identifier}"):
            per_kind = BUILDERS.get(handle.type, {})
            if not per_kind:
                continue
            for kind, builder in per_kind.items():
                with timings.measure(f"builder.{handle.type}.{identifier}.{kind}"):
                    try:
                        built_query = builder(handle)
                        with timings.measure(f"materialize.{handle.type}.{identifier}.{kind}"):
                            view = _query_to_view(built_query, kind, handle)
                            views.append(view)
                    except Exception as e:
                        capture_exception(e, {"handle_type": handle.type, "identifier": identifier, "kind": kind})

    return views
