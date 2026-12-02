"""Seed dashboards v2 account view templates: one for the whole project, and one for each role of its organization.

Re-running is safe: a template whose name and role already exist is skipped.

Usage:
    python manage.py seed_account_view_templates --team-id 1
"""

from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from posthog.models import Team

from products.access_control.backend.facade.api import list_organization_roles
from products.customer_analytics.backend.facade import api
from products.customer_analytics.backend.facade.enums import AccountViewEngine

ROLE_TEMPLATE_TITLES = ["Renewal prep", "Onboarding"]


def _markdown_tile(tile_id: str, y: int, title: str, text: str) -> dict[str, Any]:
    return {
        "id": tile_id,
        "place": {"x": 0, "y": y, "w": 24, "h": 8},
        "panel": {"type": "markdown", "title": title, "config": {"text": text}},
    }


def _account_details_tile(y: int) -> dict[str, Any]:
    return {
        "id": "account-details",
        "place": {"x": 0, "y": y, "w": 24, "h": 12},
        "panel": {
            "type": "chart",
            "title": "Account details",
            "config": {
                "query": {
                    "language": "hogql",
                    "query": "SELECT name, external_id, created_at FROM system.accounts "
                    "WHERE external_id = {account_external_id}",
                },
                "viz": {"type": "table"},
            },
        },
    }


def _board(title: str, tabs: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": 2, "title": title, "tabs": tabs}


def _account_health_board() -> dict[str, Any]:
    return _board(
        "Account health",
        [
            {
                "id": "overview",
                "title": "Overview",
                "tiles": [
                    _markdown_tile("health-notes", 0, "Health notes", "Note usage trends and open risks here."),
                    _account_details_tile(8),
                ],
            },
            {
                "id": "next-steps",
                "title": "Next steps",
                "tiles": [_markdown_tile("next-steps-notes", 0, "Next steps", "List agreed follow-ups.")],
            },
        ],
    )


def _role_board(title: str, role_name: str) -> dict[str, Any]:
    return _board(
        title,
        [
            {
                "id": "checklist",
                "title": title,
                "tiles": [
                    _markdown_tile("checklist-notes", 0, "Checklist", f"{title} checklist for {role_name}."),
                    _account_details_tile(8),
                ],
            }
        ],
    )


class Command(BaseCommand):
    help = "Seed dashboards v2 account view templates for a project and each role of its organization."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--team-id", type=int, required=True, help="Team to seed templates into.")

    def handle(self, *args: Any, **options: Any) -> None:
        team = Team.objects.filter(pk=options["team_id"]).first()
        if team is None:
            raise CommandError(f"Team {options['team_id']} does not exist.")

        planned: list[tuple[str, UUID | None, dict[str, Any]]] = [("Account health", None, _account_health_board())]
        for index, role in enumerate(list_organization_roles(organization_id=team.organization_id)):
            title = ROLE_TEMPLATE_TITLES[index % len(ROLE_TEMPLATE_TITLES)]
            planned.append((f"{title} ({role.name})", role.id, _role_board(title, role.name)))

        existing = {
            (template.name, template.role.id if template.role else None)
            for template in api.list_account_view_templates(
                team_id=team.pk, organization_id=team.organization_id, visible_to_user_id=None
            )
        }
        created = 0
        for name, role_id, content in planned:
            if (name, role_id) in existing:
                continue
            api.create_account_view_template(
                team_id=team.pk,
                organization_id=team.organization_id,
                user_id=None,
                name=name,
                description=f"Seeded {name.lower()} layout.",
                engine=AccountViewEngine.DASHBOARDS_V2,
                content=content,
                role_id=role_id,
            )
            created += 1
        self.stdout.write(self.style.SUCCESS(f"Created {created} of {len(planned)} account view template(s)."))
