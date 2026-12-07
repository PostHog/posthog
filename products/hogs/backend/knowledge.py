from rest_framework.exceptions import ValidationError

from posthog.models import Team, User

from products.product_analytics.backend.facade.api import viewable_insights
from products.product_analytics.backend.facade.models import Insight

POSTHOG_KINDS = {
    "dashboard": "dashboard",
    "insight": "insight",
    "feature_flag": "flag",
    "experiment": "experiment",
    "cohort": "cohort",
    "survey": "survey",
    "notebook": "notebook",
    "action": "action",
    "event_definition": "event",
}


def resolve_insight(team: Team, owner: User, short_id: str) -> dict[str, str] | None:
    insight_ids = list(
        Insight.objects.filter(team_id=team.pk, short_id=short_id, deleted=False, saved=True).values_list(
            "id", flat=True
        )
    )
    insight = next(iter(viewable_insights(team=team, user=owner, insight_ids=insight_ids)), None)
    return {"short_id": insight.short_id, "name": insight.name or insight.short_id} if insight else None


def require_insight(team: Team, owner: User, short_id: str) -> dict[str, str]:
    insight = resolve_insight(team, owner, short_id)
    if insight is None:
        raise ValidationError("Choose a saved insight in this project.")
    return insight
