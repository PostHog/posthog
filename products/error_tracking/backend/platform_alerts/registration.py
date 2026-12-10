"""Plugs error tracking alerts into the alerts platform, which imports no source. Called from `ready()`."""

from products.alerts_platform.backend.facade.contracts import (
    AnnouncedTransition,
    MessageImage,
    MessageLink,
    SlackMemberLookup,
    SlackMessageContent,
    SourceConfigSpec,
    SourceKind,
)
from products.alerts_platform.backend.facade.delivery import register_source_describer, register_source_slack_renderer
from products.alerts_platform.backend.facade.source_configs import register_source_config
from products.error_tracking.backend.platform_alerts.wording import describe_transition


def load_alert_config() -> SourceConfigSpec:
    from products.error_tracking.backend.platform_alerts.source_config import (  # noqa: PLC0415 - keeps pydantic models off the startup path
        ERROR_TRACKING_ALERT_CONFIG,
    )

    return ERROR_TRACKING_ALERT_CONFIG


def render_slack_message(
    *,
    team_id: int,
    transition: AnnouncedTransition,
    alert_name: str,
    alert_url: str,
    project: MessageLink | None,
    image: MessageImage | None,
    lookup_slack_member: SlackMemberLookup | None = None,
) -> SlackMessageContent | None:
    from products.error_tracking.backend.platform_alerts.slack import (  # noqa: PLC0415 - Slack block helpers import models, so keep them off the ready() path
        render_error_tracking_slack_message,
    )

    return render_error_tracking_slack_message(
        team_id=team_id,
        transition=transition,
        alert_name=alert_name,
        alert_url=alert_url,
        project=project,
        image=image,
        lookup_slack_member=lookup_slack_member,
    )


def register() -> None:
    # Native delivery only, so no legacy event emitter and no legacy webhook body.
    register_source_describer(SourceKind.ERROR_TRACKING, describe_transition)
    register_source_slack_renderer(SourceKind.ERROR_TRACKING, render_slack_message)
    register_source_config(SourceKind.ERROR_TRACKING, load_alert_config)
