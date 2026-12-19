"""The workflows and activities slack_app runs on the tasks queue."""

from typing import TYPE_CHECKING

from products.slack_app.backend.temporal import SLACK_APP_ACTIVITIES
from products.slack_app.backend.temporal.posthog_code_slack_mention_command import (
    PostHogCodeSlackMentionCommandWorkflow,
)
from products.slack_app.backend.temporal.posthog_slack_inbox_onboarding import PostHogSlackInboxOnboardingWorkflow
from products.slack_app.backend.temporal.slack_app_fork import SlackAppForkThreadWorkflow
from products.slack_app.backend.temporal.slack_app_mention import SlackAppMentionWorkflow
from products.slack_app.backend.temporal.slack_app_mention_processing import SlackAppMentionProcessingWorkflow
from products.slack_app.backend.temporal.slack_app_onboarding import SlackAppOnboardingWorkflow
from products.slack_app.backend.temporal.slack_app_unfurl_charts import SlackAppUnfurlChartsWorkflow
from products.slack_app.backend.temporal.slack_app_work_focus import (
    SlackAppDailyFocusAgentWorkflow,
    SlackAppDailyFocusSweepWorkflow,
    SlackAppWorkFocusAgentWorkflow,
    SlackAppWorkFocusWorkflow,
)

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [
    SlackAppMentionProcessingWorkflow,
    SlackAppMentionWorkflow,
    PostHogCodeSlackMentionCommandWorkflow,
    SlackAppForkThreadWorkflow,
    PostHogSlackInboxOnboardingWorkflow,
    SlackAppUnfurlChartsWorkflow,
    SlackAppOnboardingWorkflow,
    SlackAppWorkFocusWorkflow,
    SlackAppDailyFocusSweepWorkflow,
    SlackAppDailyFocusAgentWorkflow,
    SlackAppWorkFocusAgentWorkflow,
]

ACTIVITIES: list[ActivityDefinition] = [*SLACK_APP_ACTIVITIES]
