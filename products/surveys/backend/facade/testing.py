from typing import Any

from products.surveys.backend.models import Survey


def create_survey_for_test(
    *, team_id: int, name: str, conditions: dict[str, Any] | None = None, archived: bool = False
) -> str:
    """Seed a popover survey row as stored, and return its id."""
    survey = Survey.objects.create(team_id=team_id, name=name, type="popover", conditions=conditions, archived=archived)
    return str(survey.id)
