"""Publish-time access gate for public sharing.

Shared links execute without warehouse access control (the publish act is the access
decision - see SharedLinkUser), so the gate moves to the moment of publishing: the member
enabling a share must be able to run every query it exposes. Otherwise sharing would be an
escalation channel - save a query over a restricted table, publish, read it through the
public link.
"""

import copy
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Protocol

from django.db.models import Q

from pydantic import ValidationError as PydanticValidationError
from rest_framework import serializers

from posthog.schema import DashboardFilter

from posthog.hogql.escape_sql import backquote_escape_chars_map

from posthog.api.property_filter_access_gate import table_blocking_property_filters
from posthog.api.query_access_check import denied_query_resources, with_current_variable_ids
from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.hogql_queries.apply_dashboard_filters import (
    apply_dashboard_filters_to_dict,
    apply_dashboard_variables_to_dict,
    dashboard_filter_from_dict,
    resolve_effective_dashboard_filters,
)
from posthog.models import Team, User
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.schema_migrations.upgrade import upgrade

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.notebooks.backend.facade.content import extract_inline_query_nodes, extract_referenced_insight_short_ids
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.api import insight_variables_for_team, map_stale_to_latest
from products.product_analytics.backend.facade.contracts import InsightVariableDefinition
from products.product_analytics.backend.facade.models import Insight
from products.subscriptions.backend.facade.api import (
    dashboard_has_active_full_subscription,
    dashboard_ids_with_subscriptions,
    insight_has_active_subscription,
)


class GatedDashboard(Protocol):
    """The dashboard fields the gate reads. A `DashboardSummary` has them, and so does a dashboard row."""

    @property
    def id(self) -> int: ...

    @property
    def team_id(self) -> int: ...

    @property
    def variables(self) -> dict[str, Any] | None: ...

    @property
    def filters(self) -> dict[str, Any]: ...


def dashboard_shared_or_subscribed(dashboard: GatedDashboard) -> str | None:
    """How the dashboard's tiles reach readers who never pass a table-access check: through its
    public link, or through a subscription that delivers the whole dashboard. None when neither
    applies, so a tile write needs no access check."""
    if is_publicly_shared(dashboard):
        return "publicly shared"
    if dashboard_has_active_full_subscription(dashboard.id):
        return "delivered by a subscription"
    return None


def dashboard_shared_or_delivered(dashboard: GatedDashboard) -> str | None:
    """Like `dashboard_shared_or_subscribed`, but a subscription that delivers only some tiles, or is paused,
    counts too. Its delivery applies the dashboard's variables to each tile it renders."""
    if is_publicly_shared(dashboard):
        return "publicly shared"
    if dashboard_ids_with_subscriptions([dashboard.id]):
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
    # A shared or subscribed dashboard renders the insight with its own filters, the tile's overrides and its
    # saved variable values. A deleted tile counts too, because a single tile undelete does not check a
    # subscription that selects only some insights.
    exposing_tiles = [
        tile
        for tile in insight.dashboard_tiles.model.objects_including_soft_deleted.filter(
            insight_id=insight.id, dashboard__deleted=False
        ).select_related("dashboard")
        if (tile.dashboard.variables or tile.dashboard.filters or tile.filters_overrides)
        and dashboard_shared_or_delivered(tile.dashboard)
    ]
    queries = [query]
    for tile in exposing_tiles:
        for render in dashboard_tile_renders(
            insight.team,
            [DashboardTileQuery(query=query, filters_overrides=tile.filters_overrides)],
            filters=tile.dashboard.filters,
            variables=tile.dashboard.variables,
        ):
            if render not in queries:
                queries.append(render)
    denied_resources = denied_query_resources(user, insight.team, queries)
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
    filters_overrides: Any = None,
) -> None:
    """Raise if binding an insight with this query to the dashboard would expose, through the
    dashboard's public link or a subscription that delivers it in full, a query the editor can't
    run themselves. No-op when the dashboard reaches no such reader, the org lacks the access
    control entitlement, or the editor is an org admin.

    Pass `filters_overrides` when the placed tile keeps overrides, as a restored, moved or copied tile does."""
    if not isinstance(query, dict):
        return
    check_dashboard_renders(
        "add this insight",
        user,
        dashboard,
        lambda: [DashboardTileQuery(query=query, filters_overrides=filters_overrides)],
        filters=dashboard.filters,
        variables=dashboard.variables,
        exposure_of=dashboard_shared_or_subscribed,
        user_access_control=user_access_control,
    )


def check_can_save_dashboard_variables(
    user: User, dashboard: GatedDashboard, variables: Any, user_access_control: UserAccessControl | None = None
) -> None:
    """Raise if the dashboard's tiles, rendered with these variable values, read what the editor can't, while the
    dashboard is shared or delivered by any subscription. Deleted tiles count too, because a single tile undelete
    brings them back with these values and does not check a subscription that delivers only some tiles. No-op when
    the org lacks the access control entitlement or the editor is an org admin."""
    check_dashboard_renders(
        "save these variables",
        user,
        dashboard,
        lambda: live_and_deleted_tile_queries(dashboard.id),
        filters=dashboard.filters,
        variables=variables,
        exposure_of=dashboard_shared_or_delivered,
        user_access_control=user_access_control,
    )


def check_can_save_dashboard_filters(
    user: User,
    dashboard: GatedDashboard,
    filters: Any,
    tile_filters_overrides: dict[int, Any],
    variables: Any,
    user_access_control: UserAccessControl | None = None,
    *,
    only_overridden_tiles: bool = False,
) -> None:
    """Raise if the dashboard's tiles, rendered with these filters, tile overrides and variable values, read what the
    editor can't, while the dashboard is shared or delivered by any subscription. A filter can name a variable, so
    the filters are only checked together with the variable values that the render binds. Deleted tiles count too,
    because a restore brings them back with these filters. Pass `only_overridden_tiles` when the filters and
    variables are the stored ones, so only the tiles in `tile_filters_overrides` render differently. No-op when the
    org lacks the access control entitlement or the editor is an org admin."""

    def tiles() -> list[DashboardTileQuery]:
        return [
            replace(tile, filters_overrides=tile_filters_overrides.get(tile.tile_id, tile.filters_overrides))
            for tile in live_and_deleted_tile_queries(dashboard.id)
            if not only_overridden_tiles or tile.tile_id in tile_filters_overrides
        ]

    check_dashboard_renders(
        "save these filters",
        user,
        dashboard,
        tiles,
        filters=filters,
        variables=variables,
        exposure_of=dashboard_shared_or_delivered,
        user_access_control=user_access_control,
    )


def check_dashboard_renders(
    action: str,
    user: User,
    dashboard: GatedDashboard,
    tiles: Callable[[], list["DashboardTileQuery"]],
    *,
    filters: Any,
    variables: Any,
    exposure_of: Callable[[GatedDashboard], str | None],
    user_access_control: UserAccessControl | None = None,
) -> None:
    """Raise when the tiles, rendered with these filters and variable values, read what the editor can't, while
    `exposure_of` names how the dashboard reaches readers. `action` completes the message "Can't <action>". No-op
    when the org lacks the access control entitlement or the editor is an org admin."""
    team = _dashboard_team(dashboard)
    if not team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
        return
    uac = user_access_control or UserAccessControl(user=user, team=team)
    # org admins have full access, so skip the gate for a faster write
    if uac.is_organization_admin:
        return
    exposure = exposure_of(dashboard)
    if exposure is None:
        return
    renders = dashboard_tile_renders(team, tiles(), filters=filters, variables=variables)
    if denied_resources := denied_query_resources(user, team, renders):
        denied_names = ", ".join(f"`{name}`" for name in denied_resources)
        raise serializers.ValidationError(
            f"Can't {action}: you don't have access to {denied_names}, and this dashboard is {exposure}."
        )


@frozen
class DashboardTileQuery:
    query: dict[str, Any]
    filters_overrides: Any = None
    tile_id: int | None = None
    insight_id: int | None = None


def dashboard_tile_queries(dashboard_id: int, *, deleted_tiles: bool = False) -> list[DashboardTileQuery]:
    """The insight query and filter overrides of each tile on the dashboard. `deleted_tiles` selects the tiles that
    a dashboard restore brings back, including their soft-deleted insights."""
    fields = ("dashboard_tiles__id", "query", "dashboard_tiles__filters_overrides", "id")
    if deleted_tiles:
        rows = Insight.objects_including_soft_deleted.filter(
            dashboard_tiles__dashboard_id=dashboard_id, dashboard_tiles__deleted=True
        ).values_list(*fields)
    else:
        rows = Insight.objects.filter(
            Q(dashboard_tiles__deleted__isnull=True) | Q(dashboard_tiles__deleted=False),
            dashboard_tiles__dashboard_id=dashboard_id,
            deleted=False,
        ).values_list(*fields)
    return [
        DashboardTileQuery(query=query, filters_overrides=overrides, tile_id=tile_id, insight_id=insight_id)
        for tile_id, query, overrides, insight_id in rows
        if isinstance(query, dict)
    ]


def live_and_deleted_tile_queries(dashboard_id: int) -> list[DashboardTileQuery]:
    return dashboard_tile_queries(dashboard_id) + dashboard_tile_queries(dashboard_id, deleted_tiles=True)


def dashboard_tile_renders(
    team: Team, tiles: list[DashboardTileQuery], *, filters: Any, variables: Any
) -> list[dict[str, Any]]:
    """Each tile's query as a shared or delivered dashboard renders it, and each tile's own query. A render maps the
    insight's variables to the team's current variable ids, then merges the dashboard filters with the tile's
    overrides, then applies the dashboard's variable values. A dashboard's sharing token also serves each insight
    through the insight API without the dashboard's filters or variables, so the tile's own query is exposed too."""
    if not tiles:
        return []
    team_variables = insight_variables_for_team(team.pk)
    overrides = map_stale_to_latest(variables, team_variables) if isinstance(variables, dict) and variables else {}
    queries: list[dict[str, Any]] = []
    for tile in tiles:
        render = _dashboard_tile_render(
            tile, filters if isinstance(filters, dict) else {}, overrides, team, team_variables
        )
        queries += [query for query in (tile.query, render) if query not in queries]
    return queries


def _dashboard_tile_render(
    tile: DashboardTileQuery,
    filters: dict[str, Any],
    variable_overrides: dict[str, Any],
    team: Team,
    team_variables: list[InsightVariableDefinition],
) -> dict[str, Any]:
    query = with_current_variable_ids(upgrade(copy.deepcopy(tile.query)), team_variables)
    tile_overrides = tile.filters_overrides if isinstance(tile.filters_overrides, dict) else None
    try:
        effective = resolve_effective_dashboard_filters(query, filters, tile_overrides)
        if effective.filters:
            query = apply_dashboard_filters_to_dict(effective.query, effective.filters, team)
    except (PydanticValidationError, ValueError, TypeError):
        # A render that can't apply the filters fails, so it shows no more than the query without them.
        pass
    return apply_dashboard_variables_to_dict(query, variable_overrides, team)


def denied_resources_in_share(user: User, team: Team, config: SharingConfiguration) -> list[str]:
    """
    Tables and runner-level resources that stop the publisher from running the shared
    artifact's queries. Each query is compiled (resolved, not executed) as the publisher,
    the same resolution the read path uses. Non-access compile errors don't gate.
    Empty list = safe to publish.
    """
    if config.dashboard is not None:
        queries = dashboard_tile_renders(
            team,
            dashboard_tile_queries(config.dashboard.id),
            filters=config.dashboard.filters,
            variables=config.dashboard.variables,
        )
    else:
        queries = _queries_exposed_by(config)
    denied_resources = denied_query_resources(user, team, queries)
    # A dashboard's own filters and tile overrides run inside every tile, and they could have
    # been saved before the dashboard was shared, when the save-time check did not apply.
    if config.dashboard is not None:
        leaves = dashboard_filter_leaves(config.dashboard.filters, team.test_account_filters)
        for overrides in config.dashboard.tiles.values_list("filters_overrides", flat=True):
            leaves += dashboard_filter_leaves(overrides, team.test_account_filters)
        if (
            table := table_blocking_property_filters(user, team, leaves, check_cohorts=True)
        ) and table not in denied_resources:
            denied_resources = sorted([*denied_resources, table])
    return denied_resources


def _property_leaves(properties: Any) -> list[dict[str, Any]]:
    """Every leaf filter in a list or a property group, at any depth and under any group type."""
    if isinstance(properties, dict) and isinstance(properties.get("values"), list):
        return _property_leaves(properties["values"])
    if isinstance(properties, dict):
        return [properties] if isinstance(properties.get("type"), str) else []
    if isinstance(properties, list):
        return [leaf for item in properties for leaf in _property_leaves(item)]
    return []


def _filters_test_accounts(value: Any) -> bool:
    """Whether execution reads `filterTestAccounts` as on. `DashboardFilter` coerces values such as "true" and 1."""
    try:
        return DashboardFilter.model_validate({"filterTestAccounts": value}).filterTestAccounts is True
    except PydanticValidationError:
        return False


def dashboard_filter_leaves(filters: Any, test_account_filters: Any = None) -> list[dict[str, Any]]:
    """The property filters of a dashboard filter set, plus its breakdowns as HogQL or cohort filters, in
    the shape `table_blocking_property_filters` checks. When the set turns on `filterTestAccounts`, the
    team's `test_account_filters` are leaves too. A leaf without a string type is skipped,
    since the check cannot classify it."""
    if not isinstance(filters, dict):
        return []
    try:
        # The render parses the filters with `DashboardFilter`, which coerces a cohort id such as 123.0 to 123.
        filters = dashboard_filter_from_dict(filters).model_dump(mode="json", exclude_none=True)
    except (PydanticValidationError, ValueError, TypeError):
        pass
    leaves = _property_leaves(filters.get("properties"))
    if _filters_test_accounts(filters.get("filterTestAccounts")):
        leaves += _property_leaves(test_account_filters)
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
            if breakdown_type == "cohort":
                # A cohort breakdown reads the members of each cohort it names. "all" names no cohort.
                if isinstance(key, int | str) and not isinstance(key, bool) and str(key).isdigit():
                    leaves.append({"type": "cohort", "key": "id", "value": int(key)})
            elif isinstance(breakdown_type, str) and isinstance(key, str):
                if expr := _breakdown_as_hogql(breakdown_type, key):
                    leaves.append({"type": "hogql", "key": expr})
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
    queries: list[dict[str, Any]] = []
    insight_ids = config.get_connected_insight_ids()
    if insight_ids:
        queries.extend(
            q
            for q in Insight.objects.filter(team_id=config.team_id, id__in=insight_ids).values_list("query", flat=True)
            if isinstance(q, dict)
        )
    if config.notebook:
        queries.extend(query for _node_id, query in extract_inline_query_nodes(config.notebook.content))
    return queries


def is_publicly_shared(artifact: GatedDashboard | Notebook | Insight) -> bool:
    """Whether an active share exposes the artifact. Dashboards and notebooks are covered by
    their own share; an insight also transitively - by a shared dashboard's tile or a shared
    notebook embedding it."""
    if isinstance(artifact, Insight):
        team_shares = SharingConfiguration.objects.filter(
            SharingConfiguration.tokens_active_q(), team_id=artifact.team_id
        )
        # Each exposure route is a separate indexed EXISTS scoped to the team. Written as one
        # unscoped OR over the tile join, Postgres left-joins every active share across all teams
        # to every tile before it can apply the predicate.
        if team_shares.filter(insight=artifact).exists():
            return True
        # Both tile conditions stay in one filter() call so they match the same joined row.
        if team_shares.filter(
            Q(dashboard__tiles__deleted__isnull=True) | Q(dashboard__tiles__deleted=False),
            dashboard__tiles__insight=artifact,
        ).exists():
            return True
        # Notebooks reference insights inside their content JSON, so the few active notebook
        # shares per team are scanned rather than joined.
        return any(
            artifact.short_id in extract_referenced_insight_short_ids(content)
            for content in team_shares.filter(notebook__isnull=False).values_list("notebook__content", flat=True)
        )
    shared_artifact = {"notebook": artifact} if isinstance(artifact, Notebook) else {"dashboard_id": artifact.id}
    return SharingConfiguration.objects.filter(
        SharingConfiguration.tokens_active_q(), team_id=artifact.team_id, **shared_artifact
    ).exists()


def denied_resources_in_notebook_edit(user: User, notebook: Any, new_content: dict[str, Any] | None) -> list[str]:
    """Only queries the edit adds or changes are checked,
    so untouched content (and anything mid-typing that doesn't resolve) never gates."""
    old_content = notebook.content or {}
    old_inline = dict(extract_inline_query_nodes(old_content))
    changed_queries = [
        query for node_id, query in extract_inline_query_nodes(new_content or {}) if old_inline.get(node_id) != query
    ]

    added_short_ids = set(extract_referenced_insight_short_ids(new_content or {})) - set(
        extract_referenced_insight_short_ids(old_content)
    )
    if added_short_ids:
        changed_queries.extend(
            q
            for q in Insight.objects.filter(
                team_id=notebook.team_id, short_id__in=added_short_ids, deleted=False
            ).values_list("query", flat=True)
            if isinstance(q, dict)
        )
    return denied_query_resources(user, notebook.team, changed_queries)
