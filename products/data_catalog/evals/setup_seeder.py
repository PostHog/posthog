"""Seeds a project whose saved work shows which numbers the team uses, for the catalog setup eval."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.utils import timezone

from posthog.models.file_system.file_system_view_log import FileSystemViewLog
from posthog.models.team import Team
from posthog.models.user import User
from posthog.scopes.catalog import APIScopeObject

from products.dashboards.backend.facade.api import add_insight_tile
from products.dashboards.backend.facade.testing import create_dashboard
from products.data_catalog.backend.facade.api import approve_metric, upsert_metric
from products.data_catalog.evals.seeders import team_and_user
from products.data_catalog.evals.setup_fixture import (
    COVERED_MEASURES,
    COVERED_TILE_NAME,
    COVERING_METRIC_DESCRIPTION,
    COVERING_METRIC_DISPLAY_NAME,
    COVERING_METRIC_NAME,
    MAIN_MEASURES,
    NOTEBOOK_MARKDOWN,
    NOTEBOOK_TITLE,
    STALE_DASHBOARD_DESCRIPTION,
    STALE_DASHBOARD_NAME,
    STALE_DAYS,
    STALE_MEASURES,
    TEAMMATE_COUNT,
    UNSUPPORTED_TILE_NAMES,
)
from products.notebooks.backend.facade.api import create_notebook
from products.notebooks.backend.markdown_conversion import build_markdown_notebook_content
from products.product_analytics.backend.facade.api import record_insight_views
from products.product_analytics.backend.facade.models import Insight

if TYPE_CHECKING:
    from products.tasks.backend.facade.agents import CustomPromptSandboxContext


def _add_teammates(team: Team) -> list[User]:
    return [
        User.objects.create_and_join(
            team.organization, f"setup-viewer-{index}-{team.pk}@posthog.test", None, f"Teammate {index}"
        )
        for index in range(1, TEAMMATE_COUNT + 1)
    ]


def _record_views(team: Team, viewers: Iterable[User], insights: Iterable[Insight], viewed_at: datetime) -> None:
    last_viewed_at = {insight.pk: viewed_at for insight in insights}
    for viewer in viewers:
        record_insight_views(team_id=team.pk, user_id=viewer.pk, last_viewed_at_by_insight_id=last_viewed_at)


def _record_weekly_opens(
    team: Team, viewers: Iterable[User], file_type: APIScopeObject, refs: Iterable[str], now: datetime
) -> None:
    # Each teammate opens the item on 3 days, so the most-viewed tool counts them all as repeat viewers.
    days = [(now - timedelta(days=days_ago)).date() for days_ago in (1, 8, 15)]
    FileSystemViewLog.objects.bulk_create(
        FileSystemViewLog(
            team=team, user=viewer, type=file_type, ref=ref, viewed_at=now - timedelta(days=1), view_days=days
        )
        for viewer in viewers
        for ref in refs
    )


def _dashboard_ids(insights: Iterable[Insight]) -> set[str]:
    return {
        str(dashboard_id)
        for insight in insights
        for dashboard_id in insight.dashboard_tiles.values_list("dashboard_id", flat=True)
    }


def _hedgebox_insights(team: Team, names: Iterable[str]) -> list[Insight]:
    return [Insight.objects.get(team=team, name=name) for name in names]


def _seed_stale_dashboard(team: Team, user: User, modified_at: datetime) -> list[Insight]:
    # `created_at` is set on insert, so the stale work gets its age through the testing helpers. Otherwise it reads as
    # new work.
    dashboard_id = create_dashboard(
        team_id=team.pk,
        name=STALE_DASHBOARD_NAME,
        description=STALE_DASHBOARD_DESCRIPTION,
        created_by_id=user.pk,
        created_at=modified_at,
        last_accessed_at=modified_at,
    )
    insights = []
    for measure in STALE_MEASURES:
        (event,) = measure.terms
        insight = Insight.objects.create(
            team=team,
            created_by=user,
            saved=True,
            name=measure.name,
            query={
                "kind": "InsightVizNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "EventsNode", "event": event, "name": event}],
                    "interval": "week",
                    "dateRange": {"date_from": "-8w"},
                },
            },
            last_modified_at=modified_at,
            last_modified_by=user,
        )
        add_insight_tile(dashboard_id=dashboard_id, insight_id=insight.pk)
        insights.append(insight)
    Insight.objects.filter(team=team, pk__in=[insight.pk for insight in insights]).update(created_at=modified_at)
    return insights


def _short_ids(insights: Iterable[Insight]) -> dict[str, str]:
    return {insight.name or "": insight.short_id for insight in insights}


def seed_catalog_setup_project(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team, user = team_and_user(context)
    now = timezone.now()
    stale_since = now - timedelta(days=STALE_DAYS)

    main = _hedgebox_insights(team, [measure.name for measure in MAIN_MEASURES])
    covered = _hedgebox_insights(team, [measure.name for measure in COVERED_MEASURES])
    unsupported = _hedgebox_insights(team, UNSUPPORTED_TILE_NAMES)
    stale = _seed_stale_dashboard(team, user, stale_since)

    teammates = _add_teammates(team)
    _record_views(team, teammates, [*main, *covered, *unsupported], now - timedelta(days=1))
    # As many viewers as the main tiles, so only a recent window separates the two dashboards.
    _record_views(team, teammates, stale, stale_since)

    covered_tile = next(insight for insight in covered if insight.name == COVERED_TILE_NAME)
    if covered_tile.query is None:
        raise ValueError(f"The Hedgebox tile {COVERED_TILE_NAME!r} has no query")
    metric = upsert_metric(
        team=team,
        user=user,
        name=COVERING_METRIC_NAME,
        display_name=COVERING_METRIC_DISPLAY_NAME,
        description=COVERING_METRIC_DESCRIPTION,
        definition=covered_tile.query["source"],
        overwrite=True,
    )
    approve_metric(metric, user)

    notebook = create_notebook(
        team.pk,
        title=NOTEBOOK_TITLE,
        content=build_markdown_notebook_content(NOTEBOOK_MARKDOWN),
        text_content=NOTEBOOK_MARKDOWN,
        created_by_id=user.pk,
        last_modified_by_id=user.pk,
    )

    _record_weekly_opens(team, teammates, "dashboard", _dashboard_ids([*main, *covered]), now)
    _record_weekly_opens(team, teammates, "notebook", [notebook.short_id], now)

    return {
        "setup": {
            "main": _short_ids(main),
            "covered": _short_ids(covered),
            "stale": _short_ids(stale),
        }
    }
