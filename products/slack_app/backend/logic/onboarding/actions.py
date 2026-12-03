import json

from products.slack_app.backend.logic.onboarding.step import OnboardingContext, OnboardingStepKey
from products.slack_app.backend.services.slack_user_oauth import build_invite_url

# pinned: Slack action ids on cards that people already have in their DMs
MODEL_ACTION_ID = "slack_onboarding:model"
AUTO_MODEL_ACTION_ID = "slack_onboarding:auto_model"
# Each reply mode button needs its own id inside one actions block, so the mode is a suffix.
REPLIES_ACTION_ID = "slack_onboarding:replies"
SKIP_ACTION_ID = "slack_onboarding:skip"
CONTINUE_ACTION_ID = "slack_onboarding:continue"
AI_CONSENT_ACTION_ID = "slack_onboarding:ai_consent"
INBOX_JOIN_ACTION_ID = "slack_onboarding:inbox_join"
# The mode is a suffix for the same reason as the reply modes.
CHANNEL_WELCOME_ACTION_ID = "slack_onboarding:channel_welcome"
SOURCES_ACTION_ID = "slack_onboarding:sources"
SOURCES_BLOCK_PREFIX = "slack_onboarding_sources"
# A button on the work focus DM. The api module handles it, because it starts a task.
WORK_FOCUS_TASK_ACTION_ID = "slack_onboarding:work_focus_task"
# The Start button under the request that "Do it" opens. The task only runs once the person saw the request.
WORK_FOCUS_START_ACTION_ID = "slack_onboarding:work_focus_start"
# The Link account button opens the browser. Slack still sends the click, so the click is counted.
LINK_ACCOUNT_ACTION_ID = "slack_onboarding:link_account"
INVITE_REQUEST_ACTION_ID = "slack_onboarding:invite_request"
LINK_AGAIN_ACTION_ID = "slack_onboarding:link_again"
ONBOARDING_ACTION_PREFIX = "slack_onboarding:"


def is_onboarding_action(action_id: object) -> bool:
    return isinstance(action_id, str) and action_id.startswith(ONBOARDING_ACTION_PREFIX)


def action_value(ctx: OnboardingContext, **fields: str) -> str:
    # The integration id lets the interactivity webhook route the click to the region that owns the install.
    return json.dumps({"integration_id": ctx.integration.id, **fields}, separators=(",", ":"))


def button(ctx: OnboardingContext, label: str, action_id: str, *, primary: bool = False, **fields: str) -> dict:
    element = {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action_id,
        "value": action_value(ctx, **fields),
    }
    if primary:
        element["style"] = "primary"
    return element


def skip_button(ctx: OnboardingContext, step: OnboardingStepKey) -> dict:
    return button(ctx, "Skip", SKIP_ACTION_ID, step=step)


def link_url(ctx: OnboardingContext) -> str:
    return build_invite_url(
        slack_user_id=ctx.slack_user_id,
        slack_team_id=ctx.integration.integration_id,
        posthog_team_id=ctx.integration.team_id,
        channel=None,
        thread_ts=None,
    )


def link_button(ctx: OnboardingContext, label: str, *, source: str, primary: bool = False) -> dict:
    element = button(ctx, label, LINK_ACCOUNT_ACTION_ID, primary=primary, source=source)
    element["url"] = link_url(ctx)
    return element
