"""Field handling that the project and team serializers share when they create a team."""

from typing import Any

from rest_framework.request import Request

from posthog.geoip import get_geoip_properties
from posthog.models.organization import Organization
from posthog.utils import get_ip_address, get_week_start_for_country_code

from . import session_recording_settings


def prepare_new_team_fields(validated_data: dict[str, Any], *, organization: Organization, request: Request) -> None:
    """Check and complete the fields of a team that is about to be created, in place."""
    session_recording_settings.verify_session_recording_retention_entitlement(organization, validated_data)

    if "week_start_day" not in validated_data:
        country_code = get_geoip_properties(get_ip_address(request)).get("$geoip_country_code", None)
        if country_code:
            week_start_day_for_user_ip_location = get_week_start_for_country_code(country_code)
            # get_week_start_for_country_code() also returns 6 for countries where the week starts on Saturday,
            # but ClickHouse doesn't support Saturday as the first day of the week, so we fall back to Sunday
            validated_data["week_start_day"] = 1 if week_start_day_for_user_ip_location == 1 else 0

    if "session_recording_masking_config" in validated_data:
        validated_data["session_recording_masking_config"] = (
            session_recording_settings.merge_session_recording_masking_config(
                validated_data["session_recording_masking_config"], None
            )
        )
