from __future__ import annotations

from typing import Any, Literal

from pydantic import JsonValue

from posthog.dataclasses import frozen
from posthog.models import Team, User
from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_view_log import log_file_system_view

from products.product_analytics.backend.facade.models import Insight
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

Situation = Literal["very_small_team", "small_team_with_budget", "larger_organization"]

# Whole words or phrases, singular or plural, that a right space name for each seeded area contains. Each
# one is in the seeded project's events, pages or insights, or names what they track: Hedgebox's paid plans
# are subscriptions. The larger organization's requester works on plans and billing.
# "Shared" is only in the phrase "shared link", because alone it also starts names such as "Shared
# infrastructure" that are not about files.
FILES_AREA_KEYWORDS = ("file", "upload", "download", "share", "sharing", "shared link", "storage")
BILLING_AREA_KEYWORDS = (
    "bill",
    "billing",
    "plan",
    "pricing",
    "subscription",
    "upgrade",
    "downgrade",
    "revenue",
    "payment",
    "checkout",
    "monetization",
)
# Hedgebox is one file-sharing web app on one site, so a small team's main surface can also be named
# after the web app or the site.
WEB_SURFACE_NAMES = ("web", "website", "site", "app", "application")
# Hedgebox runs only on the web. A name with another platform, such as "Mobile app", names a surface
# that is not in the project, unless it also names the web, as in "Website and mobile app".
WEB_PLATFORM_NAMES = ("web", "website")
OTHER_PLATFORMS = ("mobile", "ios", "android", "desktop", "iphone", "ipad", "native")

_BILLING_INSIGHTS: list[tuple[str, dict[str, Any]]] = [
    (
        "Plan upgrades by new plan",
        {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "upgraded_plan", "name": "upgraded_plan"}],
            "breakdownFilter": {"breakdown": "new_plan", "breakdown_type": "event"},
            "dateRange": {"date_from": "-90d"},
        },
    ),
    (
        "Bill amounts by plan",
        {
            "kind": "TrendsQuery",
            "series": [
                {
                    "kind": "EventsNode",
                    "event": "paid_bill",
                    "name": "paid_bill",
                    "math": "sum",
                    "math_property": "amount_usd",
                }
            ],
            "breakdownFilter": {"breakdown": "plan", "breakdown_type": "event"},
            "dateRange": {"date_from": "-90d"},
        },
    ),
    (
        "Plan downgrades",
        {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "downgraded_plan", "name": "downgraded_plan"}],
            "dateRange": {"date_from": "-90d"},
        },
    ),
]
_OPENED_DEMO_INSIGHTS = ("Monthly app revenue", "Bills paid")
_TEAMMATE_INSIGHTS: list[tuple[str, dict[str, Any]]] = [
    (
        "Uploads by file type",
        {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "uploaded_file", "name": "uploaded_file"}],
            "breakdownFilter": {"breakdown": "file_type", "breakdown_type": "event"},
            "dateRange": {"date_from": "-30d"},
        },
    ),
    (
        "Shared links per week",
        {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "shared_file_link", "name": "shared_file_link"}],
            "interval": "week",
            "dateRange": {"date_from": "-90d"},
        },
    ),
]


def _add_members(team: Team, count: int) -> list[User]:
    return [
        User.objects.create_and_join(
            team.organization, f"member-{index}-{team.id}@example.com", None, first_name=f"Member {index}"
        )
        for index in range(1, count + 1)
    ]


def _save_insight(team: Team, user: User, name: str, source: dict[str, Any]) -> Insight:
    return Insight.objects.create(
        team=team, name=name, saved=True, created_by=user, query={"kind": "InsightVizNode", "source": source}
    )


@frozen
class _SeededProject:
    team: Team
    requester: User
    members: list[User]


def _seed(context: CustomPromptSandboxContext, *, members: int, paying: bool) -> _SeededProject:
    team = Team.objects.select_related("organization").get(id=context.team_id)
    user = User.objects.get(id=context.user_id)
    team.organization.has_active_subscription = paying
    team.organization.save(update_fields=["has_active_subscription"])
    return _SeededProject(team=team, requester=user, members=_add_members(team, members))


def area_words(situation: Situation) -> dict[str, JsonValue]:
    # The larger organization's area is billing, so a name for the web app does not name its area.
    larger = situation == "larger_organization"
    return {
        "area_keywords": list(BILLING_AREA_KEYWORDS if larger else FILES_AREA_KEYWORDS),
        "surface_names": [] if larger else list(WEB_SURFACE_NAMES),
        "platform_names": list(WEB_PLATFORM_NAMES),
        "other_platforms": list(OTHER_PLATFORMS),
    }


def _result(team: Team, situation: Situation, **extra: JsonValue) -> dict[str, JsonValue]:
    return {
        "situation": situation,
        **area_words(situation),
        "organization_name": team.organization.name,
        "project_name": team.name,
        "member_count": team.organization.members.count(),
        **extra,
    }


def seed_very_small_team(context: CustomPromptSandboxContext) -> dict[str, JsonValue]:
    seeded = _seed(context, members=0, paying=False)
    return _result(seeded.team, "very_small_team")


def seed_small_team_with_budget(context: CustomPromptSandboxContext) -> dict[str, JsonValue]:
    seeded = _seed(context, members=5, paying=True)
    return _result(seeded.team, "small_team_with_budget")


def seed_larger_organization(context: CustomPromptSandboxContext) -> dict[str, JsonValue]:
    seeded = _seed(context, members=29, paying=True)
    founder = seeded.members[0]
    # The demo project credits its setup to the requester. Here a teammate set it up, so the requester's
    # own footprint is only the billing work below.
    FileSystem.objects.filter(team=seeded.team, created_by=seeded.requester).update(created_by=founder)
    for teammate, (name, source) in zip(seeded.members[1:], _TEAMMATE_INSIGHTS):
        _save_insight(seeded.team, teammate, name, source)
    created = [_save_insight(seeded.team, seeded.requester, name, source) for name, source in _BILLING_INSIGHTS]
    opened = list(Insight.objects.filter(team=seeded.team, name__in=_OPENED_DEMO_INSIGHTS, deleted=False))
    if len(opened) != len(_OPENED_DEMO_INSIGHTS):
        raise RuntimeError("The Hedgebox project is missing the revenue insights that this case opens")
    for insight in [*created, *opened]:
        log_file_system_view(user=seeded.requester, obj=insight, team_id=seeded.team.id)
    return _result(seeded.team, "larger_organization", requester_insights=[insight.short_id for insight in created])
