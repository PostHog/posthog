from typing import Any

from products.mcp_store.backend.facade.api import slack_mcp_user_scopes
from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.feature_flags import is_slack_app_daily_focus_enabled, is_slack_app_oauth_enabled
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
from products.slack_app.backend.services.slack_messages import context_block, section_block

# pinned: analytics event name, renaming breaks dashboards
LINK_CLICKED_EVENT = "slack app link account clicked"

LINK_BENEFIT = (
    "Then ask me things like _how many people signed up this week?_ and I answer from your PostHog projects, "
    "with the access you already have there."
)


def _work_focus_text(ctx: OnboardingContext) -> str | None:
    # The link starts the work focus, which reads the person's messages. It rolls out with its own flag, so only
    # its audience is told about it, wherever a Link account button appears.
    user = ctx.posthog_user
    if not is_slack_app_daily_focus_enabled(ctx.integration, user.distinct_id if user else None):
        return None
    return (
        "After you link, I read your recent Slack messages and suggest what I can help with, then do it "
        "again each workday morning. You can turn that off in the Home tab."
    )


def _consent_text(ctx: OnboardingContext) -> str:
    # The click goes through the PostHog login and then the Slack consent screen. This line prepares the
    # person for both, under the button, so the benefit stays the first thing they read.
    user = ctx.posthog_user
    consent = "The button opens PostHog in your browser, then Slack asks you to allow access. "
    if slack_mcp_user_scopes(ctx.integration.team_id, user.id if user else None):
        # The link then asks for exactly the Slack MCP's scopes, so the same token connects the server.
        return consent + "Your PostHog tasks can then search Slack as you, in the conversations you can access."
    return consent + "Slack lets you choose which kinds of conversations I can search."


class LinkAccountStep(OnboardingStep):
    key = OnboardingStepKey.LINK_ACCOUNT
    title = "Link your PostHog account"
    done_text = "PostHog account linked"
    reminder_hint = "Then I can answer questions about your product data, like _how many people signed up this week?_"
    skippable = False
    # The org mismatch DM carries both buttons too, so its clicks come here as well.
    action_ids = frozenset({LINK_ACCOUNT_ACTION_ID, LINK_AGAIN_ACTION_ID, INVITE_REQUEST_ACTION_ID})

    def applies(self, ctx: OnboardingContext) -> bool:
        return is_slack_app_oauth_enabled(ctx.integration)

    def is_done(self, ctx: OnboardingContext) -> bool:
        return ctx.posthog_user is not None

    def render(self, ctx: OnboardingContext) -> list[dict]:
        text = f"*Link your PostHog account*\n{LINK_BENEFIT}"
        if work_focus := _work_focus_text(ctx):
            text += f"\n{work_focus}"
        return [
            section_block(text),
            {"type": "actions", "elements": [link_button(ctx, "Link account", source="setup_card", primary=True)]},
            context_block(_consent_text(ctx)),
        ]

    def reminder_blocks(self, ctx: OnboardingContext) -> list[dict]:
        # The card's button is a day old and far up the thread. The reminder's `source` tells their clicks apart.
        work_focus = _work_focus_text(ctx)
        return [
            *([context_block(work_focus)] if work_focus else []),
            {"type": "actions", "elements": [link_button(ctx, "Link account", source="reminder", primary=True)]},
            context_block(_consent_text(ctx)),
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
