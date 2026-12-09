"""Publish-time access gate for public sharing.

Shared links execute without warehouse access control (the publish act is the access
decision - see SharedLinkUser), so the gate moves to the moment of publishing: the member
enabling a share must be able to run every query it exposes and view every insight it shows.
Otherwise sharing would be an escalation channel - publish a restricted table or insight, then
read it through the public link.
"""

from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Protocol
from uuid import UUID

from django.db.models import Q

from rest_framework import serializers

from posthog.hogql.escape_sql import backquote_escape_chars_map

from posthog.api.property_filter_access_gate import table_blocking_property_filters
from posthog.api.query_access_check import dashboard_tile_queries, denied_query_resources
from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.sharing_configuration import SharingConfiguration

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.notebooks.backend.facade.content import extract_inline_query_nodes, extract_referenced_insight_short_ids
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.api import insights_in_project, live_insights_in_team_by_short_ids
from products.product_analytics.backend.facade.models import Insight
from products.subscriptions.backend.facade.api import (
    dashboard_has_active_full_subscription,
    insight_has_active_subscription,
)


class GatedInsight(Protocol):
    """The insight fields the gate reads. An `Insight` has them, and so does an `InsightAccessRow`."""

    @property
    def id(self) -> int: ...

    @property
    def team_id(self) -> int: ...

    @property
    def created_by_id(self) -> int | None: ...

    @property
    def query(self) -> Any: ...


class GatedDashboard(Protocol):
    """The dashboard fields the gate reads. A `DashboardSummary` has them, and so does a dashboard row."""

    @property
    def id(self) -> int: ...

    @property
    def team_id(self) -> int: ...

    @property
    def filters(self) -> Any: ...

    @property
    def variables(self) -> Any: ...


def dashboard_shared_or_subscribed(dashboard: GatedDashboard) -> str | None:
    """How the dashboard's tiles reach readers who never pass a table-access check: through its
    public link, or through a subscription that delivers the whole dashboard. None when neither
    applies, so a tile write needs no access check."""
    if is_publicly_shared(dashboard):
        return "publicly shared"
    if dashboard_has_active_full_subscription(dashboard.id):
        return "delivered by a subscription"
    return None


def insight_shared_or_subscribed(insight: Insight) -> str | None:
    """How the insight reaches readers who never pass a table-access check: through a public
    link (its own, or a shared dashboard or notebook that shows it), or through a subscription
    that delivers it. None when neither applies, so a query edit needs no access check."""
    if is_publicly_shared(insight):
        return "publicly shared"
    if insight_has_active_subscription(insight.id):
        return "delivered by a subscription"
    return None


def insight_query_access_error(
    user: User,
    insight: Insight,
    query: Any,
    user_access_control: UserAccessControl | None = None,
) -> str | None:
    """The validation message that stops saving this query on the insight, when the insight is
    shared or subscribed and the editor can't run the query themselves. None when the save may
    go ahead: nothing exposes the insight, the org lacks the access control entitlement, or the
    editor is an org admin."""
    if not isinstance(query, dict):
        return None
    if not insight.team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
        return None
    with _checks_reusing(user_access_control):
        # org admins have full access, so skip the gate for a faster save
        if _is_organization_admin(user, insight.team.organization_id):
            return None
    exposure = insight_shared_or_subscribed(insight)
    if exposure is None:
        return None
    # A shared dashboard's filters run inside this query, and the new query can make a stored filter
    # read a table it could not reach before, such as by defining the alias the filter names.
    queries = [query]
    for tile in insight.dashboard_tiles.select_related("dashboard"):
        if dashboard_shared_or_subscribed(tile.dashboard):
            queries += dashboard_tile_queries(
                insight.team, query, tile.dashboard.filters, tile.filters_overrides, tile.dashboard.variables
            )
    denied_resources = denied_query_resources_where_run(user, insight.team, insight, queries)
    if not denied_resources:
        return None
    denied_names = ", ".join(f"`{name}`" for name in denied_resources)
    return f"Can't save this query: you don't have access to {denied_names}, and this insight is {exposure}."


def _dashboard_team(dashboard: GatedDashboard) -> Team:
    """The team that stores the dashboard, with its organization.

    A dashboard row caches both after the first check, so a copy loop that checks the same destination
    once per tile loads them once. A summary carries only the team id, so its team is read by id.
    """
    team = getattr(dashboard, "team", None)
    if isinstance(team, Team):
        return team
    return Team.objects.select_related("organization").get(id=dashboard.team_id)


def check_can_add_insight_to_dashboard(
    user: User,
    dashboard: GatedDashboard,
    query: Any,
    user_access_control: UserAccessControl | None = None,
    *,
    insight: GatedInsight | None = None,
    tile_overrides: Any = None,
) -> None:
    """Raise if binding an insight with this query to the dashboard would expose, through the
    dashboard's public link or a subscription that delivers it in full, a query the editor can't
    run themselves, or an existing `insight` the editor can't view. No-op when the
    dashboard reaches no such reader, the org lacks the access control entitlement, or the editor
    is an org admin. `tile_overrides` are the overrides a restored tile brings back with it,
    checked as well."""
    if not isinstance(query, dict) and insight is None and not tile_overrides:
        return
    team = _dashboard_team(dashboard)
    if not team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
        return
    with _checks_reusing(user_access_control):
        # org admins have full access, so skip the gate for a faster write
        if _is_organization_admin(user, team.organization_id):
            return
        exposure = dashboard_shared_or_subscribed(dashboard)
        if exposure is None:
            return
        insight_denied = insight is not None and bool(insights_denied_to(user, [insight]))
    # The query of an insight the user can't view must not be compiled, because the refusal would name its tables.
    tile_queries = (
        dashboard_tile_queries(team, query, dashboard.filters, tile_overrides, dashboard.variables)
        if isinstance(query, dict) and not insight_denied
        else []
    )
    denied_resources = denied_query_resources_where_run(user, team, dashboard, tile_queries)
    if table := table_blocking_property_filters(user, team, dashboard_filter_leaves(tile_overrides)):
        denied_resources = sorted({*denied_resources, table})
    if denied_resources or insight_denied:
        denied = _describe_denied(denied_resources, "this insight" if insight_denied else None)
        raise serializers.ValidationError(
            f"Can't add this insight: you don't have access to {denied}, and this dashboard is {exposure}. "
            "Ask an admin for access."
        )


def share_access_error(
    user: User, team: Team, config: SharingConfiguration, user_access_control: UserAccessControl | None = None
) -> str | None:
    """The message that stops the user from enabling this share, or None when they may enable it.

    A shared link runs its queries without warehouse access control and shows every insight it
    holds to anyone with the link, so enabling one is an access decision. The user must be able to
    run every query the share exposes, compiled (resolved, not executed) as the user with the same
    resolution the read path uses, and must be able to view every insight in it. Non-access compile
    errors don't block.
    """
    # Dashboards are project-wide, so a tile can hold an insight from a sibling environment.
    connected_insights = insights_in_project(project_id=team.project_id, insight_ids=config.get_connected_insight_ids())
    with _checks_reusing(user_access_control):
        denied_insights = insights_denied_to(user, connected_insights)
    viewable = _viewable(connected_insights, denied_insights)
    if config.dashboard is not None:
        denied_resources = denied_resources_in_dashboard(
            user, team, config.dashboard, viewable_insight_ids={insight.id for insight in viewable}
        )
    else:
        denied_resources = denied_query_resources(user, team, _queries_exposed_by(config, viewable))
    if not denied_resources and not denied_insights:
        return None
    denied = _describe_denied(denied_resources, _count_insights(len(denied_insights)))
    return (
        f"Can't enable sharing: you don't have access to {denied} that it uses. "
        f"Ask an admin for access, or remove {_pronoun(denied_resources, len(denied_insights))} first."
    )


def insights_denied_to(user: User, insights: Iterable[GatedInsight]) -> list[GatedInsight]:
    """The insights the user can't view, each resolved with its own team's rules."""
    insights = list(insights)
    if not insights:
        return []
    subject = Subject(user_id=user.pk)
    allowed = authorization.check(
        [
            CheckRequest(
                resource=Resource(
                    type=ResourceType.INSIGHT,
                    id=str(insight.id),
                    project_id=insight.team_id,
                    created_by_id=insight.created_by_id,
                ),
                action=Action.VIEW,
                subject=subject,
            )
            for insight in insights
        ]
    )
    return [insight for insight, ok in zip(insights, allowed, strict=True) if not ok]


def _viewable(insights: Iterable[GatedInsight], denied: Iterable[GatedInsight]) -> list[GatedInsight]:
    """The insights the user may view. A refusal compiles only their queries, because compiling a hidden
    insight's query would name the tables it reads."""
    denied_ids = {insight.id for insight in denied}
    return [insight for insight in insights if insight.id not in denied_ids]


def _is_organization_admin(user: User, organization_id: UUID) -> bool:
    return authorization.check(
        resource=Resource.organization(organization_id), action=Action.EDIT, subject=Subject(user_id=user.pk)
    )


@contextmanager
def _checks_reusing(user_access_control: UserAccessControl | None) -> Iterator[None]:
    """Let the checks in the block read the rules the caller already loaded. A caller outside a request
    has no authorization session, so without this block each check would load the rules again."""
    with authorization.authorization_session():
        if user_access_control is not None:
            authorization.reuse_current_rules(user_access_control)
        yield


def _count_insights(count: int) -> str | None:
    """A count, not names, because a member without access to an insight can't see its name anywhere else."""
    if not count:
        return None
    return f"{count} insight{'' if count == 1 else 's'}"


def _pronoun(tables: Sequence[str], insight_count: int) -> str:
    return "it" if len(tables) + insight_count == 1 else "them"


def _describe_denied(tables: Sequence[str], insights: str | None) -> str:
    parts = [insights] if insights else []
    if tables:
        parts.append(", ".join(f"`{name}`" for name in tables))
    return " and ".join(parts)


def denied_resources_in_dashboard(
    user: User, team: Team, dashboard: Any, *, viewable_insight_ids: set[int] | None = None
) -> list[str]:
    """Tables the user can't read among what the dashboard's live tiles run. Each tile's query is
    compiled with the dashboard's filters and variables and the tile's overrides applied, as it
    renders. The filters could have been saved before the dashboard was shared, when the save-time
    check did not apply. When `viewable_insight_ids` is given, only those insights' queries are
    compiled, because compiling a hidden insight's query would name the tables it reads."""
    tiles = list(
        dashboard.tiles.exclude(insight__deleted=True).values_list("insight_id", "insight__query", "filters_overrides")
    )
    queries = [
        tile_query
        for insight_id, query, overrides in tiles
        if isinstance(query, dict) and (viewable_insight_ids is None or insight_id in viewable_insight_ids)
        for tile_query in dashboard_tile_queries(team, query, dashboard.filters, overrides, dashboard.variables)
    ]
    denied_resources = denied_query_resources_where_run(user, team, dashboard, queries)
    leaves = dashboard_filter_leaves(dashboard.filters)
    for _insight_id, _query, overrides in tiles:
        leaves += dashboard_filter_leaves(overrides)
    if (table := table_blocking_property_filters(user, team, leaves)) and table not in denied_resources:
        denied_resources = sorted([*denied_resources, table])
    return denied_resources


def dashboard_filter_leaves(filters: Any) -> list[dict[str, Any]]:
    """The property filters of a dashboard filter set, plus its breakdowns as HogQL filters, in
    the shape `table_blocking_property_filters` checks. A leaf without a string type is skipped,
    since the check cannot classify it."""
    if not isinstance(filters, dict):
        return []
    leaves = _property_leaves(filters.get("properties"))
    breakdown_filter = filters.get("breakdown_filter")
    if not isinstance(breakdown_filter, dict):
        return leaves
    breakdowns = breakdown_filter.get("breakdowns")
    pairs = [
        (breakdown.get("type"), breakdown.get("property"))
        for breakdown in (breakdowns if isinstance(breakdowns, list) else [])
        if isinstance(breakdown, dict)
    ]
    pairs.append((breakdown_filter.get("breakdown_type"), breakdown_filter.get("breakdown")))
    for breakdown_type, value in pairs:
        # A funnel breakdown is a list of values, each read like a single breakdown.
        for key in value if isinstance(value, list) else [value]:
            if isinstance(breakdown_type, str) and isinstance(key, str):
                if expr := _breakdown_as_hogql(breakdown_type, key):
                    leaves.append({"type": "hogql", "key": expr})
    return leaves


def _property_leaves(properties: Any) -> list[dict[str, Any]]:
    # Rendering flattens AND/OR groups, so a leaf nested in one must be checked too.
    if isinstance(properties, dict):
        return _property_leaves(properties.get("values"))
    leaves: list[dict[str, Any]] = []
    for leaf in properties if isinstance(properties, list) else []:
        if not isinstance(leaf, dict):
            continue
        # Old rows can store a group without a type, and rendering still applies its values.
        if leaf.get("type") in ("AND", "OR") or isinstance(leaf.get("values"), list):
            leaves += _property_leaves(leaf.get("values"))
        elif isinstance(leaf.get("type"), str):
            leaves.append(leaf)
    return leaves


def _breakdown_as_hogql(breakdown_type: str, key: str) -> str | None:
    """The expression a breakdown reads, as the trends breakdown builds it, for the breakdown
    types that can reach a warehouse table. None for the types that cannot."""
    if breakdown_type in ("hogql", "event_metadata"):
        return key
    if breakdown_type == "data_warehouse":
        chain = key.split(".")
    elif breakdown_type == "data_warehouse_person_property":
        chain = ["person", *key.split(".")]
    else:
        return None
    # Every part is quoted, so a part that reads as a keyword, such as `null`, stays a field name,
    # and a part the printer would refuse does not raise here.
    return ".".join("`" + "".join(backquote_escape_chars_map.get(c, c) for c in part) + "`" for part in chain)


def _queries_exposed_by(
    config: SharingConfiguration, connected_insights: Iterable[GatedInsight]
) -> list[dict[str, Any]]:
    queries: list[dict[str, Any]] = [insight.query for insight in connected_insights if isinstance(insight.query, dict)]
    if config.notebook:
        queries.extend(query for _node_id, query in extract_inline_query_nodes(config.notebook.content))
    return queries


def is_publicly_shared(artifact: GatedDashboard | Notebook | Insight) -> bool:
    """Whether an active share exposes the artifact. Dashboards and notebooks are covered by
    their own share; an insight also transitively - by a shared dashboard's tile or a shared
    notebook embedding it."""
    return bool(share_team_ids(artifact))


def share_team_ids(artifact: GatedDashboard | Notebook | Insight) -> set[int]:
    """The environments whose active shares expose the artifact. A public link runs its queries in
    the environment it was shared from, whose warehouse access rules can differ from the root team's."""
    if isinstance(artifact, Insight):
        # nosemgrep: environment-model-scoped-by-project -- a share from any environment exposes this project-scoped insight
        team_shares = SharingConfiguration.objects.filter(
            SharingConfiguration.tokens_active_q(), team__project_id=artifact.team.project_id
        )
        # Scoped to the project, because a share made from a child environment carries that environment's id.
        # Each exposure route is a separate indexed query scoped to the team. Written as one
        # unscoped OR over the tile join, Postgres left-joins every active share across all teams
        # to every tile before it can apply the predicate.
        team_ids = set(team_shares.filter(insight=artifact).values_list("team_id", flat=True))
        # Both tile conditions stay in one filter() call so they match the same joined row.
        team_ids |= set(
            team_shares.filter(
                Q(dashboard__tiles__deleted__isnull=True) | Q(dashboard__tiles__deleted=False),
                dashboard__tiles__insight=artifact,
            ).values_list("team_id", flat=True)
        )
        # Notebooks reference insights inside their content JSON, so the few active notebook
        # shares per team are scanned rather than joined.
        team_ids |= {
            team_id
            for team_id, content in team_shares.filter(
                notebook__isnull=False, notebook__team_id=artifact.team_id
            ).values_list("team_id", "notebook__content")
            if artifact.short_id in extract_referenced_insight_short_ids(content)
        }
        return team_ids
    shared_artifact = {"notebook": artifact} if isinstance(artifact, Notebook) else {"dashboard_id": artifact.id}
    # Not scoped by team: a share made from a child environment carries that environment's id,
    # while the dashboard it exposes sits on the root team.
    return set(
        SharingConfiguration.objects.filter(SharingConfiguration.tokens_active_q(), **shared_artifact).values_list(
            "team_id", flat=True
        )
    )


def denied_query_resources_where_run(
    user: User, team: Team, artifact: GatedDashboard | Notebook | Insight, queries: list[dict[str, Any]]
) -> list[str]:
    """`denied_query_resources` in the artifact's own team and in every environment a share runs it from."""
    denied = set(denied_query_resources(user, team, queries))
    for share_team in Team.objects.select_related("organization").filter(id__in=share_team_ids(artifact) - {team.id}):
        denied.update(denied_query_resources(user, share_team, queries))
    return sorted(denied)


def dashboard_restore_access_error(
    user: User,
    dashboard: GatedDashboard,
    tiles: Iterable[tuple[int, Any]],
    user_access_control: UserAccessControl | None = None,
) -> str | None:
    """The message that stops restoring a deleted dashboard, or None when the restore may go ahead.
    `tiles` are the insight id and filter overrides of each tile the restore shows again. A deleted
    dashboard connects no insights, so enabling its share checks none of its tiles, and an insight or
    the dashboard's filters can change while the dashboard is deleted. Each tile's query is compiled
    as it renders, with the dashboard's filters and variables and the tile's overrides applied. The
    exposure is decided once and the queries compile against one schema, so a restore costs one
    check rather than one per tile. No-op when the dashboard reaches no reader that skips access
    checks, the org lacks the access control entitlement, or the user is an org admin."""
    team = _dashboard_team(dashboard)
    if not team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
        return None
    with _checks_reusing(user_access_control):
        if _is_organization_admin(user, team.organization_id):
            return None
        exposure = dashboard_shared_or_subscribed(dashboard)
        if exposure is None:
            return None
        tiles = list(tiles)
        restored = insights_in_project(
            project_id=team.project_id, include_deleted=True, insight_ids={insight_id for insight_id, _ in tiles}
        )
        denied_insights = insights_denied_to(user, restored)
    viewable_queries = {
        insight.id: insight.query for insight in _viewable(restored, denied_insights) if isinstance(insight.query, dict)
    }
    queries = [
        tile_query
        for insight_id, overrides in tiles
        if insight_id in viewable_queries
        for tile_query in dashboard_tile_queries(
            team, viewable_queries[insight_id], dashboard.filters, overrides, dashboard.variables
        )
    ]
    denied_resources = denied_query_resources_where_run(user, team, dashboard, queries)
    leaves = dashboard_filter_leaves(dashboard.filters)
    for _insight_id, overrides in tiles:
        leaves += dashboard_filter_leaves(overrides)
    if (table := table_blocking_property_filters(user, team, leaves)) and table not in denied_resources:
        denied_resources = sorted([*denied_resources, table])
    if not denied_resources and not denied_insights:
        return None
    denied = _describe_denied(denied_resources, _count_insights(len(denied_insights)))
    return f"Can't restore this dashboard: you don't have access to {denied}, and this dashboard is {exposure}."


def notebook_edit_access_error(user: User, notebook: Any, new_content: dict[str, Any] | None) -> str | None:
    """The message that stops saving this edit to a publicly shared notebook, or None when the save
    may go ahead. Only queries and insights the edit adds or changes are checked, so untouched
    content (and anything mid-typing that doesn't resolve) never gates."""
    old_content = notebook.content or {}
    old_inline = dict(extract_inline_query_nodes(old_content))
    changed_queries = [
        query for node_id, query in extract_inline_query_nodes(new_content or {}) if old_inline.get(node_id) != query
    ]
    added_short_ids = set(extract_referenced_insight_short_ids(new_content or {})) - set(
        extract_referenced_insight_short_ids(old_content)
    )
    denied_resources, denied_insight_count = _denied_in_notebook_content(
        user, notebook, changed_queries, added_short_ids
    )
    if not denied_resources and not denied_insight_count:
        return None
    denied = _describe_denied(denied_resources, _count_insights(denied_insight_count))
    return (
        f"Can't save: you don't have access to {denied} that your changes use, and this notebook is publicly "
        f"shared. Ask an admin for access, or remove {_pronoun(denied_resources, denied_insight_count)} first."
    )


def notebook_restore_access_error(user: User, notebook: Any, content: dict[str, Any] | None) -> str | None:
    """The message that stops restoring a deleted, publicly shared notebook, or None when the restore
    may go ahead. A deleted notebook connects no insights, so enabling its share checks none of its
    content. The restore makes the whole content public, so every query and insight in it is checked.
    No-op when the org lacks the access control entitlement, the user is an org admin, or no share
    is active."""
    if not notebook.team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
        return None
    with _checks_reusing(None):
        if _is_organization_admin(user, notebook.team.organization_id):
            return None
    if not is_publicly_shared(notebook):
        return None
    queries = [query for _node_id, query in extract_inline_query_nodes(content or {})]
    short_ids = set(extract_referenced_insight_short_ids(content or {}))
    denied_resources, denied_insight_count = _denied_in_notebook_content(user, notebook, queries, short_ids)
    if not denied_resources and not denied_insight_count:
        return None
    denied = _describe_denied(denied_resources, _count_insights(denied_insight_count))
    return (
        f"Can't restore: you don't have access to {denied} that this notebook uses, and this notebook is "
        "publicly shared. Ask an admin for access, or turn off sharing first."
    )


def _denied_in_notebook_content(
    user: User, notebook: Any, queries: list[dict[str, Any]], insight_short_ids: set[str]
) -> tuple[list[str], int]:
    insights = (
        live_insights_in_team_by_short_ids(team_id=notebook.team_id, short_ids=insight_short_ids)
        if insight_short_ids
        else []
    )
    denied_insights = insights_denied_to(user, insights)
    queries = [
        *queries,
        *(insight.query for insight in _viewable(insights, denied_insights) if isinstance(insight.query, dict)),
    ]
    return denied_query_resources_where_run(user, notebook.team, notebook, queries), len(denied_insights)
