from typing import Any

from products.mcp_store.backend.facade.api import slack_mcp_user_scopes
from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.feature_flags import (
    is_slack_app_daily_work_focus_enabled,
    is_slack_app_link_search_scopes_enabled,
    is_slack_app_oauth_enabled,
    is_slack_app_slack_mcp_enabled,
)
from products.slack_app.backend.logic.onboarding.actions import (
    INVITE_REQUEST_ACTION_ID,
    LINK_ACCOUNT_ACTION_ID,
    LINK_AGAIN_ACTION_ID,
    link_button,
)
from products.slack_app.backend.logic.onboarding.invite_request import link_again_reply, request_invite
from products.slack_app.backend.logic.onboarding.step import (
    OnboardingContext,
    OnboardingStep,
    OnboardingStepKey,
    StepClick,
)
from products.slack_app.backend.services.slack_messages import section_block

# pinned: analytics event name, renaming breaks dashboards
LINK_CLICKED_EVENT = "slack app link account clicked"


class LinkAccountStep(OnboardingStep):
    key = OnboardingStepKey.LINK_ACCOUNT
    title = "Link your PostHog account"
    done_text = "PostHog account linked"
    skippable = False
    # The org mismatch DM carries both buttons too, so its clicks come here as well.
    action_ids = frozenset({LINK_ACCOUNT_ACTION_ID, LINK_AGAIN_ACTION_ID, INVITE_REQUEST_ACTION_ID})

    def applies(self, ctx: OnboardingContext) -> bool:
        return is_slack_app_oauth_enabled(ctx.integration)

    def is_done(self, ctx: OnboardingContext) -> bool:
        return ctx.posthog_user is not None

    def render(self, ctx: OnboardingContext) -> list[dict]:
        user = ctx.posthog_user
        distinct_id = user.distinct_id if user else None
        text = "*Link your PostHog account*\nPostHog answers you in Slack from your projects, with the access you have in PostHog."
        if is_slack_app_link_search_scopes_enabled(ctx.integration, distinct_id):
            # The work focus that reads the messages rolls out with this flag, so only its audience is told about it.
            if is_slack_app_daily_work_focus_enabled(ctx.integration, distinct_id):
                text += (
                    "\nAfter you link, I read your recent Slack messages and suggest what I can help with, then do it "
                    "again each workday morning. You can turn that off in the Home tab. "
                )
            else:
                text += "\n"
            connects_slack_mcp = is_slack_app_slack_mcp_enabled(ctx.integration, distinct_id) and bool(
                slack_mcp_user_scopes(ctx.integration.team_id, user.id if user else None)
            )
            if connects_slack_mcp:
                # The link then asks for exactly the Slack MCP's scopes, so the same token connects the server.
                text += "Your PostHog tasks can then search Slack as you, in the conversations you can access."
            else:
                text += "Slack lets you choose which kinds of conversations I can search."
        return [
            section_block(text),
            {"type": "actions", "elements": [link_button(ctx, "Link account", source="setup_card", primary=True)]},
        ]

    def apply_action(self, ctx: OnboardingContext, action_id: str, value: dict[str, Any]) -> StepClick:
        if action_id == INVITE_REQUEST_ACTION_ID:
            return StepClick(message=request_invite(ctx, value.get("request")), refresh=False)
        capture_slack_event(
            ctx.integration, LINK_CLICKED_EVENT, slack_user_id=ctx.slack_user_id, source=value.get("source")
        )
        if action_id == LINK_AGAIN_ACTION_ID:
            return StepClick(message=link_again_reply(ctx), refresh=False)
        return StepClick(refresh=False)
