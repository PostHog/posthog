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

# Words that a space name for each seeded area contains. Hedgebox is a file storage product, so its
# most active surface is files, and the larger organization's requester works on plans and billing.
FILES_AREA_KEYWORDS = ("file", "upload", "download", "shar", "storage")
BILLING_AREA_KEYWORDS = ("bill", "plan", "upgrad", "revenue", "payment", "pricing", "subscription", "monetiz")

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


def _result(team: Team, situation: Situation, keywords: tuple[str, ...], **extra: JsonValue) -> dict[str, JsonValue]:
    return {
        "situation": situation,
        "area_keywords": list(keywords),
        "organization_name": team.organization.name,
        "project_name": team.name,
        "member_count": team.organization.members.count(),
        **extra,
    }


def seed_very_small_team(context: CustomPromptSandboxContext) -> dict[str, JsonValue]:
    seeded = _seed(context, members=0, paying=False)
    return _result(seeded.team, "very_small_team", FILES_AREA_KEYWORDS)


def seed_small_team_with_budget(context: CustomPromptSandboxContext) -> dict[str, JsonValue]:
    seeded = _seed(context, members=5, paying=True)
    return _result(seeded.team, "small_team_with_budget", FILES_AREA_KEYWORDS)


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
    return _result(
        seeded.team,
        "larger_organization",
        BILLING_AREA_KEYWORDS,
        requester_insights=[insight.short_id for insight in created],
    )
