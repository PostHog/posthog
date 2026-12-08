from typing import Any

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.http import HttpRequest

from rest_framework.request import Request
from rest_framework.test import force_authenticate

from posthog.models.team import Team

from products.knowledge_writer.backend.adapters.docs_feedback import (
    SCOUT_BODY,
    SCOUT_NAME,
    SCOUT_SOURCE_ID,
    SCOUT_SOURCE_PRODUCT,
    SCOUT_TAG,
    findings_schema,
)
from products.knowledge_writer.backend.settings import writer_settings
from products.signals.backend.facade import api as signals_facade
from products.signals.backend.facade.source_scouts import refresh_source_scout

WEEK_IN_MINUTES = 10_080

PRECHECK_QUERY = """
SELECT count() > 0
FROM events
WHERE timestamp >= {since} AND timestamp <= {now}
  AND (
    (event = 'docs_page_feedback' AND properties.wasHelpful = false AND length(toString(properties.feedback)) > 0)
    OR (event = 'mcp feedback submitted' AND properties.feedback_type = 'docs')
  )
"""


class Command(BaseCommand):
    help = "Create the Knowledge Writer docs feedback scout, or apply its current config to the existing one."

    def handle(self, *args: Any, **options: Any) -> None:
        writer = writer_settings()
        if writer is None:
            raise CommandError("Knowledge Writer is not configured: set the KNOWLEDGE_WRITER_* settings first.")
        team = Team.objects.get(id=writer.team_id)
        user = get_user_model().objects.get(id=writer.user_id)
        http_request = HttpRequest()
        force_authenticate(http_request, user=user)
        request = Request(http_request)
        refresh_source_scout(team.id, SCOUT_NAME)
        created = signals_facade.create_scout_for_source(
            team=team,
            user=user,
            name=SCOUT_NAME,
            display_name="Knowledge Writer docs feedback",
            description="Judges reader feedback about docs pages for Knowledge Writer.",
            body=SCOUT_BODY,
            files=[],
            config_options=scout_config_options(),
            request=request,
            serializer_context={"project_id": team.project_id, "team": team, "request": request},
            source_product=SCOUT_SOURCE_PRODUCT,
            source_id=SCOUT_SOURCE_ID,
        )
        refresh_source_scout(team.id, SCOUT_NAME)
        verb = "Created" if created.created else "Updated"
        self.stdout.write(f"{verb} scout {created.config.skill_name} on team {team.id}.")


def scout_config_options() -> dict[str, Any]:
    return {
        "structured_output_schema": findings_schema(),
        "tags": [SCOUT_TAG],
        "emit": True,
        "enabled": False,
        "lifecycle_locked": True,
        "allowed_mcp_tools": ["execute-sql"],
        "output_destinations": {"inbox": False},
        "repositories": ["PostHog/posthog.com", "PostHog/posthog"],
        "run_interval_minutes": WEEK_IN_MINUTES,
        "precheck_query": PRECHECK_QUERY.strip(),
    }
