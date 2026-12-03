from datetime import datetime
from enum import Enum

from posthog.dataclasses import frozen

from products.slack_app.backend.facade.enums import SlackReactionKind, SlackReplyDefault, SlackSetupStepKey

# Slack rate limits conversations.join, and a long list in one request would hold the request open.
MAX_CHANNELS_TO_JOIN = 20
MAX_CHANNEL_TASK_INSTRUCTIONS_LENGTH = 2000


class SlackSetupNotFound(Exception):
    """The project has no Slack app install with this id."""


class WorkspaceSettingsError(Exception):
    """The person cannot change this workspace setting. The message says why."""


class SlackSettingsInvalid(Exception):
    """A setting value that PostHog or Slack would refuse. The message says why."""


class ChannelCatalogBusy(Exception):
    """The workspace cannot list its Slack channels now. The message tells the person what to do."""


@frozen
class ProjectOption:
    integration_id: int
    project_name: str
    organization_name: str


@frozen
class WorkspaceSetup:
    integration_id: int
    slack_workspace_name: str | None
    open_slack_url: str | None
    steps: tuple[SlackSetupStepKey, ...]
    project_options: tuple[ProjectOption, ...]
    can_post_channel_welcome: bool


@frozen
class SlackReactionChoice:
    """One stored reaction. A None field inherits from the next level."""

    emoji: str | None = None
    enabled: bool | None = None


@frozen
class SlackResolvedReaction:
    emoji: str
    enabled: bool


@frozen
class SlackWorkspaceSettings:
    reactions: dict[SlackReactionKind, SlackReactionChoice]
    external_channels_enabled: bool
    # None means no workspace default project: PostHog uses the only project, or asks.
    default_integration_id: int | None
    channel_welcome_mode: str
    # The defaults for people who never picked. None means PostHog's own default.
    untagged_followup_mode: str | None
    untagged_question_mode: str | None
    thread_join_mode: str | None


@frozen
class SlackPersonalSettings:
    # None when the person has not linked a Slack account in this workspace. The other fields then
    # hold the values a new Slack user gets.
    slack_user_id: str | None
    reactions: dict[SlackReactionKind, SlackReactionChoice]
    effective_reactions: dict[SlackReactionKind, SlackResolvedReaction]
    # None means the person uses the workspace default project.
    default_integration_id: int | None
    project_options: tuple[ProjectOption, ...]
    untagged_followup_mode: str
    untagged_question_mode: str
    thread_join_mode: str
    # The reply settings above that the person never picked, so they show the workspace or built-in default.
    inherited_settings: tuple[SlackReplyDefault, ...]
    auto_model_choice: bool
    feature_tips_enabled: bool
    # None when the setting does not apply: the person has no ChatGPT plan that Slack runs can use.
    chatgpt_apps_mode: str | None


class Unset(Enum):
    UNSET = "unset"


UNSET = Unset.UNSET


@frozen
class SlackWorkspaceDefaultsChange:
    """The workspace defaults to change. A field left as ``UNSET`` keeps its stored value, and None clears it."""

    default_integration_id: int | None | Unset = UNSET
    channel_welcome_mode: str | None | Unset = UNSET
    untagged_followup_mode: str | None | Unset = UNSET
    untagged_question_mode: str | None | Unset = UNSET
    thread_join_mode: str | None | Unset = UNSET


@frozen
class SlackPersonalSettingsChange:
    """The personal settings to change. A field left as ``UNSET`` keeps its stored value."""

    reactions: dict[SlackReactionKind, SlackReactionChoice] | Unset = UNSET
    # None clears the personal default, so the workspace default applies.
    default_integration_id: int | None | Unset = UNSET
    # None clears the choice, so the workspace default applies.
    untagged_followup_mode: str | None | Unset = UNSET
    untagged_question_mode: str | None | Unset = UNSET
    thread_join_mode: str | None | Unset = UNSET
    auto_model_choice: bool | Unset = UNSET
    feature_tips_enabled: bool | Unset = UNSET
    chatgpt_apps_mode: str | Unset = UNSET


@frozen
class SlackAppSettings:
    integration_id: int
    slack_workspace_name: str | None
    can_edit_workspace: bool
    workspace: SlackWorkspaceSettings
    personal: SlackPersonalSettings


@frozen
class SlackChannelSettings:
    slack_channel_id: str
    default_integration_id: int | None
    default_repository: str | None
    untagged_question_mode: str | None
    task_instructions: str | None
    updated_by_name: str | None
    updated_at: datetime | None
    approved_at: datetime | None
    approved_by_name: str | None


@frozen
class SlackRepositoryOptions:
    # Repositories as owner/name, from the person's own GitHub installs. Slack routing matches the
    # mentioning person against the same list.
    repositories: tuple[str, ...]
    github_connected: bool


@frozen
class ChannelOption:
    id: str
    name: str
    is_member: bool


@frozen
class ChannelJoinResult:
    channel_id: str
    error: str | None


class DailyFocusSlackDenied(Exception):
    """The token is not from a live daily focus run, or that run's Slack person is not linked to the token's user."""


class DailyFocusSlackBudgetSpent(Exception):
    """The run used all of its Slack calls."""


class DailyFocusSlackScopeMissing(Exception):
    """The account link's user token does not hold the Slack scope that this read needs."""


class DailyFocusSlackUnavailable(Exception):
    def __init__(self, retry_after: int | None = None) -> None:
        super().__init__("Slack did not answer.")
        self.retry_after = retry_after


@frozen
class DailyFocusSlackContextMessage:
    user_id: str | None
    ts: str
    text: str


@frozen
class DailyFocusSlackMessage:
    channel_id: str
    channel_name: str | None
    author_user_id: str | None
    author_is_bot: bool
    ts: str
    text: str
    permalink: str | None
    context_before: tuple[DailyFocusSlackContextMessage, ...]
    context_after: tuple[DailyFocusSlackContextMessage, ...]


@frozen
class DailyFocusSlackSearchPage:
    messages: tuple[DailyFocusSlackMessage, ...]
    next_cursor: str | None


@frozen
class DailyFocusSlackReaction:
    name: str
    user_ids: tuple[str, ...]
    count: int


@frozen
class DailyFocusSlackThreadMessage:
    user_id: str | None
    is_bot: bool
    ts: str
    text: str
    reactions: tuple[DailyFocusSlackReaction, ...]


@frozen
class DailyFocusSlackThread:
    channel_id: str
    messages: tuple[DailyFocusSlackThreadMessage, ...]
    has_more: bool
