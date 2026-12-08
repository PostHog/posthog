from rest_framework.exceptions import ValidationError

from posthog.models.team import Team


def is_ai_data_processing_approved(team_id: int) -> bool:
    """Fresh read of the org's AI data-processing consent, fail-closed when the team or org is missing."""
    return bool(
        Team.objects.filter(id=team_id).values_list("organization__is_ai_data_processing_approved", flat=True).first()
    )


# Error code clients key on to point the user at the organization AI setting.
AI_CONSENT_REQUIRED_CODE = "ai_data_processing_not_approved"


def require_ai_consent(team_id: int, action: str) -> None:
    """Refuse a request that would send recording data to a model while the org's AI consent is off."""
    if not is_ai_data_processing_approved(team_id):
        raise ValidationError(
            f"Your organization needs to allow AI analysis before you can {action}.", code=AI_CONSENT_REQUIRED_CODE
        )
