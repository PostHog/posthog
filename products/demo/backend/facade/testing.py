"""Dev seeding for the demo product, which only local dev setup runs."""

from posthog.models.team import Team

from products.demo.backend.logic.legacy import (
    ORGANIZATION_NAME as ORGANIZATION_NAME,
    TEAM_NAME as TEAM_NAME,
    create_demo_data as _create_demo_data,
)


def create_demo_data(team: Team, dashboards: bool = True) -> None:
    _create_demo_data(team, dashboards=dashboards)
