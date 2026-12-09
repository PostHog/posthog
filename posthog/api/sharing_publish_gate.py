"""Publish-time access gate for public sharing.

Shared links execute without warehouse access control (the publish act is the access
decision - see SharedLinkUser), so the gate moves to the moment of publishing: the member
enabling a share must be able to run every query it exposes. Otherwise sharing would be an
escalation channel - save a query over a restricted table, publish, read it through the
public link.
"""

from collections.abc import Iterable
from typing import Any, Protocol

from django.db.models import Q

from rest_framework import serializers

from posthog.hogql.escape_sql import backquote_escape_chars_map

from posthog.api.property_filter_access_gate import table_blocking_property_filters
from posthog.api.query_access_check import dashboard_tile_queries, denied_query_resources
from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.sharing_configuration import SharingConfiguration

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.notebooks.backend.facade.content import extract_inline_query_nodes, extract_referenced_insight_short_ids
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade import api as product_analytics
from products.product_analytics.backend.facade.models import Insight
from products.subscriptions.backend.facade.api import (
    dashboard_has_active_full_subscription,
    insight_has_active_subscription,
)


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
    uac = user_access_control or UserAccessControl(user=user, team=insight.team)
    # org admins have full access, so skip the gate for a faster save
    if uac.is_organization_admin:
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
    tile_overrides: Any = None,
) -> None:
    """Raise if binding an insight with this query to the dashboard would expose, through the
    dashboard's public link or a subscription that delivers it in full, a query the editor can't
    run themselves. No-op when the dashboard reaches no such reader, the org lacks the access
    control entitlement, or the editor is an org admin. `tile_overrides` are the overrides a
    restored tile brings back with it, checked as well."""
    if not isinstance(query, dict) and not tile_overrides:
        return
    team = _dashboard_team(dashboard)
    if not team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
        return
    uac = user_access_control or UserAccessControl(user=user, team=team)
    # org admins have full access, so skip the gate for a faster write
    if uac.is_organization_admin:
        return
    exposure = dashboard_shared_or_subscribed(dashboard)
    if exposure is None:
        return
    tile_queries = (
        dashboard_tile_queries(team, query, dashboard.filters, tile_overrides, dashboard.variables)
        if isinstance(query, dict)
        else []
    )
    denied_resources = denied_query_resources_where_run(user, team, dashboard, tile_queries)
    if table := table_blocking_property_filters(user, team, dashboard_filter_leaves(tile_overrides)):
        denied_resources = sorted({*denied_resources, table})
    if denied_resources:
        denied_names = ", ".join(f"`{name}`" for name in denied_resources)
        raise serializers.ValidationError(
            f"Can't add this insight: you don't have access to {denied_names}, and this dashboard is {exposure}."
        )


def denied_resources_in_share(user: User, team: Team, config: SharingConfiguration) -> list[str]:
    """
    Tables and runner-level resources that stop the publisher from running the shared
    artifact's queries. Each query is compiled (resolved, not executed) as the publisher,
    the same resolution the read path uses. Non-access compile errors don't gate.
    Empty list = safe to publish.
    """
    if config.dashboard is not None:
        return denied_resources_in_dashboard(user, team, config.dashboard)
    return denied_query_resources(user, team, _queries_exposed_by(config))


def denied_resources_in_dashboard(user: User, team: Team, dashboard: Any) -> list[str]:
    """Tables the user can't read among what the dashboard's live tiles run. Each tile's query is
    compiled with the dashboard's filters and variables and the tile's overrides applied, as it
    renders. The filters could have been saved before the dashboard was shared, when the save-time
    check did not apply."""
    tiles = list(dashboard.tiles.exclude(insight__deleted=True).values_list("insight__query", "filters_overrides"))
    queries = [
        tile_query
        for query, overrides in tiles
        if isinstance(query, dict)
        for tile_query in dashboard_tile_queries(team, query, dashboard.filters, overrides, dashboard.variables)
    ]
    denied_resources = denied_query_resources_where_run(user, team, dashboard, queries)
    leaves = dashboard_filter_leaves(dashboard.filters)
    for _query, overrides in tiles:
        leaves += dashboard_filter_leaves(overrides)
    if (table := table_blocking_property_filters(user, team, leaves)) and table not in denied_resources:
        denied_resources = sorted([*denied_resources, table])
    return denied_resources


def insights_user_cannot_view(user: User, team: Team, insight_ids: Iterable[int | None]) -> list[str]:
    """The short ids of the insights the user can't view, sorted. Short ids, not names, because the user
    may not read the name of an insight they can't view."""
    hidden = product_analytics.insight_short_ids_hidden_from_user(
        project_id=team.project_id,
        user_id=user.pk,
        insight_ids={insight_id for insight_id in insight_ids if insight_id},
    )
    return sorted(hidden.values())


def insights_hidden_in_share(user: User, team: Team, config: SharingConfiguration) -> list[str]:
    """The short ids of the insights a shared dashboard or notebook shows that the publisher can't view.
    A shared insight needs no check here, because sharing it already requires access to it."""
    if config.dashboard is None and config.notebook is None:
        return []
    return insights_user_cannot_view(user, team, _insight_ids_shown_by(config))


def _insight_ids_shown_by(config: SharingConfiguration) -> list[int]:
    """The insights the share's link shows. Unlike `get_connected_insight_ids`, this includes a
    deleted dashboard or notebook and deleted insights, because restoring either puts them back on
    the link without another check."""
    if config.dashboard is not None:
        tile_insight_ids = config.dashboard.tiles.values_list("insight_id", flat=True)
        return [insight_id for insight_id in tile_insight_ids if insight_id is not None]
    if config.notebook is not None:
        short_ids = extract_referenced_insight_short_ids(config.notebook.content)
        return list(
            product_analytics.insight_ids_by_short_ids_including_deleted(team_id=config.team_id, short_ids=short_ids)
        )
    return config.get_connected_insight_ids()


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


def _queries_exposed_by(config: SharingConfiguration) -> list[dict[str, Any]]:
    # A dashboard tile can show an insight of a sibling environment, and the share runs its query too.
    saved_queries = product_analytics.insight_queries_including_deleted(
        project_id=config.team.project_id, insight_ids=_insight_ids_shown_by(config)
    )
    queries: list[dict[str, Any]] = [query for query in saved_queries.values() if isinstance(query, dict)]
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
            for team_id, content in team_shares.filter(notebook__isnull=False).values_list(
                "team_id", "notebook__content"
            )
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


def denied_resources_in_notebook_edit(user: User, notebook: Any, new_content: dict[str, Any] | None) -> list[str]:
    """The tables the edit's queries read and the embedded insights it adds that the editor can't
    view. Only queries the edit adds or changes are checked, so untouched content (and anything
    mid-typing that doesn't resolve) never gates."""
    old_content = notebook.content or {}
    old_inline = dict(extract_inline_query_nodes(old_content))
    changed_queries = [
        query for node_id, query in extract_inline_query_nodes(new_content or {}) if old_inline.get(node_id) != query
    ]

    added_short_ids = set(extract_referenced_insight_short_ids(new_content or {})) - set(
        extract_referenced_insight_short_ids(old_content)
    )
    # Deleted insights too, because restoring one puts it back on the link without another check.
    added_ids = product_analytics.insight_ids_by_short_ids_including_deleted(
        team_id=notebook.team_id, short_ids=added_short_ids
    )
    # The share link serves every insight the notebook embeds, so an embed the editor can't view
    # blocks the save the same way a table they can't read does. Its query is left out of the
    # table check, so that the error never names a table only that insight reads.
    hidden = product_analytics.insight_short_ids_hidden_from_user(
        project_id=notebook.team.project_id, user_id=user.pk, insight_ids=added_ids
    )
    added_queries = product_analytics.insight_queries_including_deleted(
        project_id=notebook.team.project_id, insight_ids=added_ids - hidden.keys()
    )
    changed_queries.extend(query for query in added_queries.values() if isinstance(query, dict))
    hidden_insights = [f"insight {short_id}" for short_id in sorted(hidden.values())]
    return [*denied_query_resources_where_run(user, notebook.team, notebook, changed_queries), *hidden_insights]
