"""App Home tab + edit modal renderers for the PostHog Slack app.

The Home tab is the user-facing control panel for the integration. For this
first iteration it carries one card — the AI preferences picker that feeds
Slack-triggered task runs — but the layout leaves room for additional cards
(notifications, account linking, activity feed) as they come online. Each card
follows the same pattern: a one-line "effective" summary, an admin-aware edit
control, and an optional explainer of where the effective value came from.

All Block Kit payloads (views, modals) are built as plain dicts here so they
can be unit-tested without any Slack client. The event/interactivity handlers
in `products/slack_app/backend/api.py` are the ones that actually call
`views.publish` / `views.open` / `views.update`.
"""

from __future__ import annotations

import concurrent.futures
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import Any, Literal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import HttpResponse, JsonResponse

import structlog

from posthog.models.integration import SLACK_INTEGRATION_KINDS, SlackIntegration
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User
from posthog.models.user_integration import UserIntegration, revoke_slack_user_token
from posthog.slack.formatting import escape_slack_mrkdwn
from posthog.templatetags.posthog_assets import absolute_asset_url
from posthog.user_permissions import UserPermissions

from products.slack_app.backend.analytics import capture_setting_changed, capture_slack_event
from products.slack_app.backend.feature_flags import (
    is_slack_app_byos_enabled,
    is_slack_app_daily_focus_debug_rerun_enabled,
    is_slack_app_oauth_enabled,
    is_slack_app_web_settings_enabled,
)
from products.slack_app.backend.logic.daily_focus import (
    DailyFocusAccess,
    cached_zone,
    can_run_daily_focus,
    daily_focus_access,
    parse_clock,
    resolve_daily_focus,
    set_daily_focus_time,
    turn_off_daily_focus,
    turn_on_daily_focus,
    turn_on_daily_focus_by_default,
)
from products.slack_app.backend.logic.feature_tips.features import SlackFeature
from products.slack_app.backend.logic.feature_tips.state import get_state, record_feature_used, set_tips_enabled
from products.slack_app.backend.logic.interview_recruitment import INVITE_MESSAGE, book_button, invite_section
from products.slack_app.backend.models import ChannelWelcomeMode, SlackSettings, ThreadJoinMode, UntaggedFollowupMode
from products.slack_app.backend.services.integration_resolver import load_integrations, resolve_from_candidates
from products.slack_app.backend.services.model_catalogue import (
    COST_BASELINE_MODEL,
    REASONING_EFFORT_DISPLAY_NAMES,
    RUNTIME_ADAPTER_DISPLAY_NAMES,
    ModelChoice,
    available_model_choices,
    group_by_runtime,
    label_for,
    offered_model_choices,
    runtime_adapter_for,
)
from products.slack_app.backend.services.run_preferences import SLACK_DEFAULT_MODEL
from products.slack_app.backend.services.slack_app_home_stats import (
    DEFAULT_STATS_WINDOW_DAYS,
    OUTCOME_CANCELLED,
    OUTCOME_DONE,
    OUTCOME_FAILED,
    OUTCOME_RUNNING,
    STATS_MAX_TASKS,
    STATS_WINDOW_OPTIONS,
    StatsState,
    build_stats_state,
    coerce_window_days,
)
from products.slack_app.backend.services.slack_settings import (
    AIPreferences,
    resolve_auto_model_choice,
    resolve_channel_welcome_mode,
    resolve_thread_join_mode,
    resolve_untagged_followup_mode,
    resolve_untagged_question_mode,
    set_auto_model_choice,
    set_channel_welcome_mode,
    set_thread_join_mode,
    set_untagged_followup_mode,
    set_untagged_question_mode,
)
from products.slack_app.backend.services.slack_user_info import (
    find_member_by_cached_slack_email,
    is_slack_workspace_admin,
)
from products.slack_app.backend.services.slack_user_oauth import (
    build_invite_url,
    find_linked_posthog_user,
    linked_user_token,
)
from products.slack_app.backend.services.workspace_integrations import (
    WorkspaceIntegration,
    get_team_workspace_integration,
    workspace_integrations,
)
from products.tasks.backend.facade.model_catalogue import display_name_for_model

logger = structlog.get_logger(__name__)

# Block / action / callback identifiers. Centralised so the interactivity
# handler in api.py and the renderers here cannot drift apart.
HOME_CALLBACK_ID = "slack_app_home"

ACTION_EDIT_PERSONAL = "slack_app_home:edit_personal"
ACTION_RESET_PERSONAL = "slack_app_home:reset_personal"
ACTION_UNLINK_ACCOUNT = "slack_app_home:unlink_account"
ACTION_SET_PROJECT_PERSONAL = "slack_app_home:set_project_personal"
ACTION_SET_PROJECT_WORKSPACE = "slack_app_home:set_project_workspace"
ACTION_RESET_PROJECT_PERSONAL = "slack_app_home:reset_project_personal"
ACTION_TASKS_FILTER_REPO = "slack_app_home:tasks_filter_repo"
ACTION_TASKS_FILTER_STATUS = "slack_app_home:tasks_filter_status"
ACTION_TASKS_REFRESH = "slack_app_home:tasks_refresh"
# Slack requires every action_id to be unique within a view, so Prev/Next
# can't share one id — they both carry the target page as `value`.
ACTION_TASKS_PAGE_PREV = "slack_app_home:tasks_page_prev"
ACTION_TASKS_PAGE_NEXT = "slack_app_home:tasks_page_next"
ACTION_STATS_WINDOW = "slack_app_home:stats_window"
ACTION_SET_THREAD_JOIN_MODE = "slack_app_home:set_thread_join_mode"
ACTION_STATS_REFRESH = "slack_app_home:stats_refresh"
ACTION_SET_UNTAGGED_FOLLOWUP_MODE = "slack_app_home:set_untagged_followup_mode"
ACTION_SET_UNTAGGED_QUESTION_MODE = "slack_app_home:set_untagged_question_mode"
ACTION_SET_CHANNEL_WELCOME_MODE = "slack_app_home:set_channel_welcome_mode"
ACTION_SET_AUTO_MODEL_CHOICE = "slack_app_home:set_auto_model_choice"
ACTION_SET_FEATURE_TIPS = "slack_app_home:set_feature_tips"
ACTION_SET_DAILY_FOCUS = "slack_app_home:set_daily_focus"
ACTION_SET_DAILY_FOCUS_TIME = "slack_app_home:set_daily_focus_time"
ACTION_RERUN_DAILY_FOCUS = "slack_app_home:rerun_daily_focus"
# URL buttons: Slack opens the link itself and posts a block_actions payload we
# only ack — the ids exist so the clicks still reach the usage-analytics capture.
ACTION_GITHUB_SETTINGS = "slack_app_home:github_settings"
ACTION_CONNECT_ACCOUNT = "slack_app_home:connect_account"

# Every control the Home tab renders, in one place. The interactivity endpoint reads
# this to claim region ownership and to dispatch, so a control that isn't listed here
# renders as a button that silently does nothing. Adding an action id above without
# adding it here is the failure this set exists to prevent.
HOME_ACTION_IDS: frozenset[str] = frozenset(
    {
        ACTION_EDIT_PERSONAL,
        ACTION_RESET_PERSONAL,
        ACTION_UNLINK_ACCOUNT,
        ACTION_SET_PROJECT_PERSONAL,
        ACTION_SET_PROJECT_WORKSPACE,
        ACTION_RESET_PROJECT_PERSONAL,
        ACTION_TASKS_FILTER_REPO,
        ACTION_TASKS_FILTER_STATUS,
        ACTION_TASKS_REFRESH,
        ACTION_TASKS_PAGE_PREV,
        ACTION_TASKS_PAGE_NEXT,
        ACTION_SET_THREAD_JOIN_MODE,
        ACTION_STATS_WINDOW,
        ACTION_STATS_REFRESH,
        ACTION_SET_UNTAGGED_FOLLOWUP_MODE,
        ACTION_SET_UNTAGGED_QUESTION_MODE,
        ACTION_SET_CHANNEL_WELCOME_MODE,
        ACTION_SET_AUTO_MODEL_CHOICE,
        ACTION_SET_FEATURE_TIPS,
        ACTION_SET_DAILY_FOCUS,
        ACTION_SET_DAILY_FOCUS_TIME,
        ACTION_RERUN_DAILY_FOCUS,
        ACTION_GITHUB_SETTINGS,
        ACTION_CONNECT_ACCOUNT,
    }
)

# Single block_id for the whole controls row. Block Kit only persists
# state in `view.state.values` under blocks that carry a `block_id`, so
# both the repo and the status dropdowns live under the same key here and
# the handler can read them back on each pick.
BLOCK_TASKS_CONTROLS = "block_tasks_controls"
BLOCK_STATS_CONTROLS = "block_stats_controls"

# Sentinel value the "All …" options carry — Slack rejects empty `value`
# strings, so the resolver treats this as "no filter".
TASKS_FILTER_ALL = "all"

# Status keys the filter picker exposes — superset of `TaskRun.Status` values
# we surface on the card. Kept here so the renderer and resolver stay in sync.
TASKS_STATUS_OPTIONS: tuple[tuple[str, str], ...] = (
    (TASKS_FILTER_ALL, "All statuses"),
    ("in_progress", "In progress"),
    ("completed", "Done"),
    ("failed", "Failed"),
    ("cancelled", "Canceled"),
    ("queued", "Queued"),
    ("not_started", "Not started"),
)

EDIT_MODAL_PERSONAL_CALLBACK_ID = "slack_app_ai_prefs:personal"

MODAL_ACTION_RUNTIME_ADAPTER = "ai_prefs:runtime_adapter"
MODAL_ACTION_MODEL = "ai_prefs:model"
MODAL_ACTION_REASONING_EFFORT = "ai_prefs:reasoning_effort"

MODAL_BLOCK_RUNTIME_ADAPTER = "block_runtime_adapter"
# Prefixes, not literal block ids: Slack carries a block's state across `views.update`
# whenever the `block_id` is unchanged, which is how a model picked under the previous
# runtime used to survive a runtime switch and get submitted. Suffixing each dependent
# block with what it depends on makes the re-rendered block a new one to Slack, so the
# stale pick is dropped instead of hiding behind the fresh options. See `_scoped_block_id`.
MODAL_BLOCK_MODEL = "block_model"
MODAL_BLOCK_REASONING_EFFORT = "block_reasoning_effort"


@dataclass(frozen=True)
class PickerEffort:
    value: str
    label: str


@dataclass(frozen=True)
class PickerModel:
    value: str
    label: str
    supported_efforts: tuple[PickerEffort, ...]
    cost_description: str | None = None


@dataclass(frozen=True)
class PickerAdapter:
    value: str
    label: str
    models: tuple[PickerModel, ...]


def _describe_cost(cost_multiplier: str | None) -> str | None:
    """Slack has no tooltip to hide the baseline in, so the comparison names it outright."""
    if not cost_multiplier:
        return None
    return f"Cost per token vs {display_name_for_model(COST_BASELINE_MODEL)}: {cost_multiplier}"


def _picker_model(choice: ModelChoice) -> PickerModel:
    """One model dressed in the effort labels the modal's linked dropdowns render."""
    return PickerModel(
        value=choice.model,
        label=choice.label,
        supported_efforts=tuple(
            PickerEffort(value=e, label=label_for(e, REASONING_EFFORT_DISPLAY_NAMES)) for e in choice.supported_efforts
        ),
        cost_description=_describe_cost(choice.cost_multiplier),
    )


def _may_offer(model: str, viewer: User | None) -> bool:
    from products.tasks.backend.facade.run_config import (  # noqa: PLC0415 — keep tasks deps off the slack_app import path
        get_model_access_error,
    )

    return get_model_access_error(model, distinct_id=viewer.distinct_id if viewer else None) is None


def _offered_to(viewer: User | None) -> tuple[ModelChoice, ...]:
    return tuple(choice for choice in offered_model_choices() if _may_offer(choice.model, viewer))


def get_picker_choices(viewer: User | None = None) -> tuple[PickerAdapter, ...]:
    """The runtime → model tree the modal offers the viewer, retired models left out.

    Models the viewer's account can't use are left out too. Adapters with no models are omitted entirely.
    """
    return tuple(
        PickerAdapter(
            value=group.runtime_adapter,
            label=group.label,
            models=tuple(_picker_model(choice) for choice in group.choices),
        )
        for group in group_by_runtime(_offered_to(viewer))
    )


def _models_for(runtime_adapter: str, keep: str | None = None, viewer: User | None = None) -> tuple[PickerModel, ...]:
    """The models the modal's model dropdown offers for one runtime.

    ``keep`` names a model to list even where the catalog retired it, so someone whose
    stored preference is on one still sees it selected, and saving the modal does not
    quietly move them off it. A model the viewer's account can't use is never kept.
    """
    models = next((adapter.models for adapter in get_picker_choices(viewer) if adapter.value == runtime_adapter), ())
    if not keep or any(model.value == keep for model in models) or not _may_offer(keep, viewer):
        return models
    retained = next(
        (
            choice
            for choice in available_model_choices()
            if choice.runtime_adapter == runtime_adapter and choice.model == keep
        ),
        None,
    )
    return (*models, _picker_model(retained)) if retained else models


@dataclass(frozen=True)
class ProjectChoice:
    """One PostHog project the user can route their @PostHog mentions to."""

    team_id: int
    label: str


@dataclass(frozen=True)
class ProjectState:
    """Inputs the renderer needs to draw the project-routing card.

    ``candidates`` is the accessible subset the user can pick from; the
    workspace default is resolved against the full workspace integration
    list so it surfaces even when the user can't access that project.
    """

    candidates: tuple[ProjectChoice, ...] = ()
    personal_team_id: int | None = None
    workspace_team_id: int | None = None
    workspace_team_label: str | None = None

    @property
    def has_anything_to_show(self) -> bool:
        return bool(self.candidates) or self.workspace_team_label is not None


@dataclass(frozen=True)
class TaskItem:
    """One row on the Tasks card."""

    title: str
    # The desktop link is `None` for a viewer without PostHog Desktop access, matching
    # the reply footer. The web link is always present: the task page enforces access
    # itself, so at worst it asks the viewer to sign in. Stated at every construction
    # rather than defaulted, so a row can't lose its links by omission and render as
    # plain text.
    posthog_url: str | None
    desktop_url: str | None
    status: str | None  # TaskRun.Status value or None when there's no run yet
    repository: str | None
    pr_url: str | None
    thread_url: str | None
    updated_at_label: str
    error_message: str | None = None  # surfaced on row 2 in place of the normal meta line


@dataclass(frozen=True)
class TasksState:
    """Inputs the renderer needs to draw the Tasks card.

    ``items`` is already paginated to a single page. ``available_repos``
    is computed against the unfiltered set so picking a repo doesn't make
    the others disappear from the dropdown.
    """

    items: tuple[TaskItem, ...] = ()
    available_repos: tuple[str, ...] = ()
    selected_repo: str | None = None
    selected_status: str | None = None
    has_any_tasks: bool = False
    page: int = 0
    total_pages: int = 0
    total_filtered: int = 0
    refreshed_at_epoch: int = 0  # Unix seconds; 0 hides the "Last refreshed" line

    @property
    def has_prev(self) -> bool:
        return self.page > 0

    @property
    def has_next(self) -> bool:
        return self.page + 1 < self.total_pages


@dataclass(frozen=True)
class HomeViewState:
    """The Home tab's control settings, as they stood when the user clicked.

    Slack holds no server-side state for a published Home tab; each `block_actions`
    payload instead carries the whole view's inputs. Reading them into one object means
    an action on any card republishes the others exactly as they were, instead of
    resetting them to their defaults.
    """

    selected_repo: str | None = None
    selected_status: str | None = None
    tasks_page: int = 0
    stats_window_days: int = DEFAULT_STATS_WINDOW_DAYS
    stats_force_refresh: bool = False

    @classmethod
    def from_payload(cls, payload: dict) -> HomeViewState:
        # Block Kit only persists state under blocks carrying a `block_id`, so each
        # card's controls row shares one key. Absent blocks (a card the viewer doesn't
        # get) simply fall back to defaults.
        values = (payload.get("view") or {}).get("state", {}).get("values", {}) or {}
        return cls(
            selected_repo=_selected_value(values, BLOCK_TASKS_CONTROLS, ACTION_TASKS_FILTER_REPO),
            selected_status=_selected_value(values, BLOCK_TASKS_CONTROLS, ACTION_TASKS_FILTER_STATUS),
            stats_window_days=coerce_window_days(_selected_value(values, BLOCK_STATS_CONTROLS, ACTION_STATS_WINDOW)),
        )


@dataclass(frozen=True)
class AccountState:
    """Inputs the renderer needs to draw the optional account-link card.

    Carries no business logic — the handler computes whether the flag is on
    and whether the Slack user is currently linked, and hands the result
    here so the renderer stays a pure function.
    """

    enabled: bool = False
    linked_email: str | None = None
    link_url: str | None = None
    # Set when the link cannot read the person's messages and a new link would ask Slack for that.
    relink_url: str | None = None


@dataclass(frozen=True)
class GitHubAccount:
    """One personal GitHub App installation the user has connected."""

    installation_id: str
    login: str | None = None
    account_name: str | None = None

    @property
    def label(self) -> str:
        """`login` is the GitHub user who authorized; `account_name` is the org
        or user the App is installed on. Show both when they differ."""
        if self.login and self.account_name and self.login != self.account_name:
            return f"`{self.login}` on *{self.account_name}*"
        return f"`{self.login or self.account_name or self.installation_id}`"


@dataclass(frozen=True)
class GitHubState:
    """Inputs the renderer needs to draw the GitHub half of the accounts card.

    ``user_resolved`` is False when we couldn't tell which PostHog user is
    behind this Slack identity — the card then asks them to link PostHog first
    instead of claiming they have no GitHub connection.

    ``credentials_usable`` carries the same judgment the task flow gates on,
    so a row whose tokens have gone stale reads as needing a reconnect rather
    than as a working connection.
    """

    user_resolved: bool = False
    accounts: tuple[GitHubAccount, ...] = ()
    credentials_usable: bool = False
    settings_url: str | None = None


@dataclass(frozen=True)
class OwnPlanState:
    """Whether the Codex tasks this viewer starts from Slack bill to their ChatGPT plan."""

    connected: bool
    settings_url: str


@dataclass(frozen=True)
class RunDefaultsState:
    """The central PostHog default a Slack run resolves to; only a model named in
    the mention sits above it, and Slack's hardcoded floor below. The card reads
    it so what it names is what a mention would actually launch on."""

    model: str | None = None
    reasoning_effort: str | None = None
    runtime_adapter: str | None = None
    #: Which level supplied it — "user", "team", or "none".
    source: str = "none"
    settings_url: str | None = None

    @property
    def applies(self) -> bool:
        return bool(self.model)

    @property
    def source_label(self) -> str:
        return "Your PostHog default" if self.source == "user" else "The project default"


def render_home_view(
    *,
    is_admin: bool,
    run_defaults: RunDefaultsState | None = None,
    account_state: AccountState | None = None,
    github_state: GitHubState | None = None,
    project_state: ProjectState | None = None,
    tasks_state: TasksState | None = None,
    stats_state: StatsState | None = None,
    untagged_followup_mode: UntaggedFollowupMode | None = None,
    untagged_question_mode: UntaggedFollowupMode | None = None,
    channel_welcome_mode: ChannelWelcomeMode | None = None,
    auto_model_choice: bool | None = None,
    own_plan: OwnPlanState | None = None,
    thread_join_mode: ThreadJoinMode | None = None,
    feature_tips_enabled: bool | None = None,
    daily_focus: DailyFocusHomeState | None = None,
    has_project_access: bool = True,
    account_settings_url: str | None = None,
    interview_invite: dict | None = None,
    web_settings_url: str | None = None,
) -> dict:
    """Render the Block Kit payload for `views.publish` on the App Home tab."""

    run_defaults = run_defaults or RunDefaultsState()
    blocks = _header_blocks()
    if not has_project_access:
        blocks.append({"type": "divider"})
        blocks.extend(_no_project_access_blocks(account_settings_url))
        return {"type": "home", "callback_id": HOME_CALLBACK_ID, "blocks": blocks}

    blocks.append(_home_heading("Project and model", "folder-cog"))
    if project_state and project_state.has_anything_to_show:
        blocks.extend(_project_section_blocks(project_state, is_admin=is_admin))
    blocks.extend(_active_model_blocks(run_defaults))
    blocks.extend(_personal_section_blocks(run_defaults))
    if auto_model_choice is not None:
        blocks.extend(_auto_model_choice_blocks(auto_model_choice))

    reply_blocks: list[dict] = []
    if untagged_followup_mode is not None:
        reply_blocks.extend(_untagged_followups_section_blocks(untagged_followup_mode))
    if untagged_question_mode is not None:
        reply_blocks.extend(_untagged_questions_section_blocks(untagged_question_mode))
    if thread_join_mode is not None:
        reply_blocks.extend(_multiplayer_section_blocks(thread_join_mode))
    if feature_tips_enabled is not None:
        reply_blocks.extend(_feature_tips_section_blocks(feature_tips_enabled))
    if reply_blocks:
        blocks.extend([{"type": "divider"}, _home_heading("Reply settings", "messages-square"), *reply_blocks])

    if daily_focus is not None:
        blocks.extend([{"type": "divider"}, *_daily_focus_section_blocks(daily_focus)])

    accounts = _linked_accounts_section_blocks(account_state, github_state, own_plan)
    if accounts:
        blocks.extend([{"type": "divider"}, *accounts])

    if web_settings_url:
        blocks.extend([{"type": "divider"}, _web_settings_block(web_settings_url)])

    if is_admin:
        blocks.extend(_workspace_blocks(project_state, channel_welcome_mode, stats_state))

    if tasks_state is not None:
        blocks.extend([{"type": "divider"}, *_tasks_section_blocks(tasks_state)])
    if interview_invite is not None:
        blocks.extend([{"type": "divider"}, _home_heading("Talk to the team", "coffee")])
        invite_block = dict(interview_invite)
        invite_button = invite_block.pop("accessory", None)
        blocks.append(invite_block)
        if invite_button:
            invite_button = {key: value for key, value in invite_button.items() if key != "style"}
            blocks.append({"type": "actions", "elements": [invite_button]})

    excess = max(0, len(blocks) - 100)
    for index in range(len(blocks) - 1, -1, -1):
        if excess and blocks[index]["type"] == "divider":
            blocks.pop(index)
            excess -= 1
    return {"type": "home", "callback_id": HOME_CALLBACK_ID, "blocks": blocks}


def _workspace_blocks(
    project_state: ProjectState | None,
    channel_welcome_mode: ChannelWelcomeMode | None,
    stats_state: StatsState | None,
) -> list[dict]:
    settings_blocks: list[dict] = []
    if project_state and project_state.has_anything_to_show:
        settings_blocks.extend(_project_section_blocks(project_state, is_admin=True, workspace_only=True))
    if channel_welcome_mode is not None:
        settings_blocks.extend(_channel_welcome_section_blocks(channel_welcome_mode))
    blocks: list[dict] = []
    if settings_blocks:
        blocks.extend(
            [
                {"type": "divider"},
                _home_heading("Workspace settings", "shield-check"),
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": "Only workspace admins can change these settings."}],
                },
                *settings_blocks,
            ]
        )
    if stats_state is not None:
        blocks.extend([{"type": "divider"}, *_stats_section_blocks(stats_state)])
    return blocks


def _web_settings_block(url: str) -> dict:
    return {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": "*More settings in PostHog*\nSettings for each channel, emoji reactions and more.",
        },
        "accessory": {"type": "button", "url": url, "text": {"type": "plain_text", "text": "Open settings"}},
    }


def _web_settings_url(integration: WorkspaceIntegration) -> str | None:
    site_url = (settings.SITE_URL or "").rstrip("/")
    if not site_url or not is_slack_app_web_settings_enabled(integration):
        return None
    return f"{site_url}/project/{integration.team.id}/settings/environment-slack-app"


def _home_image(name: str, alt_text: str) -> dict:
    return {"type": "image", "image_url": absolute_asset_url(f"slack_app/home/v1/{name}.png"), "alt_text": alt_text}


def _home_heading(title: str, icon: str) -> dict:
    return {"type": "context", "elements": [_home_image(icon, title), {"type": "mrkdwn", "text": f"*{title}*"}]}


def _section_title(title: str, subtitle: str | None = None) -> dict:
    text = f"*{title}*"
    if subtitle:
        text += f"\n{subtitle}"
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _refreshed_at_blocks(epoch: int) -> list[dict]:
    """ "Last refreshed" line, rendered in the viewer's own timezone by Slack.

    Empty when the card has never been resolved, so callers can `extend` unconditionally.
    """
    if not epoch:
        return []
    return [
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"_Last refreshed <!date^{epoch}^{{date_short_pretty}} at {{time}}|just now>_",
                }
            ],
        }
    ]


def _static_select(
    *,
    action_id: str,
    placeholder: str,
    pairs: Iterable[tuple[str, str]],
    selected: str | None = None,
) -> dict[str, Any]:
    """A `static_select` built from `(value, label)` pairs.

    `selected` is honoured only when it matches one of the pairs, so a stale value from a
    cached view can't produce an `initial_option` Slack rejects.
    """
    options = [{"text": {"type": "plain_text", "text": label, "emoji": True}, "value": value} for value, label in pairs]
    element: dict[str, Any] = {
        "type": "static_select",
        "action_id": action_id,
        "placeholder": {"type": "plain_text", "text": placeholder},
        "options": options,
    }
    initial = next((o for o in options if o["value"] == selected), None)
    if initial:
        element["initial_option"] = initial
    return element


def _header_blocks() -> list[dict]:
    return [
        {"type": "header", "text": {"type": "plain_text", "text": "PostHog in Slack"}},
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": "Manage your projects, replies, and connected accounts."}],
        },
    ]


def _no_project_access_blocks(account_settings_url: str | None = None) -> list[dict]:
    """Shown when the viewer can't reach any PostHog project connected to this workspace.

    Covers three causes that look identical from Slack: no project is connected yet, one
    is but the viewer isn't a member of its organization, or they are a member under an
    address that doesn't match their Slack profile. Only the third has a different next
    step, so it gets its own line rather than its own screen.

    The signed account-link URL is deliberately absent. Landing here means nobody could
    be identified, which is also what a Slack Connect guest from another company looks
    like, so the remedy points at PostHog's own settings behind a login instead.
    """
    site_url = (settings.SITE_URL or "").rstrip("/")
    blocks: list[dict] = [
        _section_title(
            "No project to show yet",
            "This Slack workspace isn't connected to a PostHog project you can see, "
            "so there's nothing to set up here and @PostHog mentions won't run.",
        ),
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ("Connect a project in PostHog, or ask an admin to add you to one that's already connected."),
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "If you already belong to one, check that your PostHog account uses the same email "
                    "address as your Slack profile. When the two differ, link them from Personal "
                    "integrations in PostHog and this tab will find you."
                ),
            },
        },
    ]
    elements: list[dict] = []
    if site_url:
        elements.append(
            {
                "type": "button",
                "url": f"{site_url}/settings/project-integrations",
                "text": {"type": "plain_text", "text": "Connect PostHog to Slack", "emoji": True},
                "style": "primary",
            }
        )
    if account_settings_url:
        elements.append(
            {
                "type": "button",
                "url": account_settings_url,
                "text": {"type": "plain_text", "text": "Personal integrations", "emoji": True},
            }
        )
    if elements:
        blocks.append({"type": "actions", "elements": elements})
    return blocks


def _active_model_blocks(run_defaults: RunDefaultsState) -> list[dict]:
    """Headline that shows which model handles this viewer's mentions, and why.

    Two rungs, in resolution order: the central PostHog default (personal or
    project), else Slack's own floor.
    """
    if run_defaults.model:
        parts = [display_name_for_model(run_defaults.model)]
        if run_defaults.reasoning_effort:
            parts.append(f"{label_for(run_defaults.reasoning_effort, REASONING_EFFORT_DISPLAY_NAMES)} reasoning")
        parts.append(label_for(run_defaults.runtime_adapter, RUNTIME_ADAPTER_DISPLAY_NAMES))
        headline = " · ".join(parts)
        source_label = run_defaults.source_label
    else:
        headline = display_name_for_model(SLACK_DEFAULT_MODEL)
        source_label = "System default"

    blocks: list[dict] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*AI model*\n{headline}"},
        },
    ]
    source_text = source_label
    if run_defaults.settings_url:
        source_text += (
            f" · <{run_defaults.settings_url}|Task agent defaults> also apply to PostHog Desktop and the task composer."
        )
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": source_text}]})
    return blocks


def _project_section_blocks(state: ProjectState, *, is_admin: bool, workspace_only: bool = False) -> list[dict]:
    """Render the project-routing card.

    Personal dropdown for the calling user; workspace dropdown for admins.
    Each `static_select` dispatches its own action_id so a single change
    triggers a single block_actions roundtrip and an immediate republish.
    """
    options = [
        {"text": {"type": "plain_text", "text": c.label, "emoji": True}, "value": str(c.team_id)}
        for c in state.candidates
    ]

    blocks: list[dict] = []

    if options and not workspace_only:
        personal_select: dict[str, Any] = {
            "type": "static_select",
            "action_id": ACTION_SET_PROJECT_PERSONAL,
            "placeholder": {"type": "plain_text", "text": "Inherit workspace default"},
            "options": options,
        }
        personal_actions: list[dict[str, Any]] = [personal_select]
        if state.personal_team_id is not None and any(c.team_id == state.personal_team_id for c in state.candidates):
            personal_select["initial_option"] = next(o for o in options if o["value"] == str(state.personal_team_id))
            personal_actions.append(
                {
                    "type": "button",
                    "action_id": ACTION_RESET_PROJECT_PERSONAL,
                    "text": {"type": "plain_text", "text": "Use workspace default", "emoji": True},
                }
            )
        selected_label = next((c.label for c in state.candidates if c.team_id == state.personal_team_id), None)
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Your project*\n{escape_slack_mrkdwn(selected_label)}"
                    if selected_label
                    else "*Your project*\nUses the workspace default.",
                },
            }
        )
        blocks.append({"type": "actions", "elements": personal_actions})

    if workspace_only and options:
        workspace_select: dict[str, Any] = {
            "type": "static_select",
            "action_id": ACTION_SET_PROJECT_WORKSPACE,
            "placeholder": {"type": "plain_text", "text": "No workspace default"},
            "options": options,
        }
        if state.workspace_team_id is not None and any(c.team_id == state.workspace_team_id for c in state.candidates):
            workspace_select["initial_option"] = next(o for o in options if o["value"] == str(state.workspace_team_id))
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Default project*\n{escape_slack_mrkdwn(state.workspace_team_label or 'Not set')}\n"
                    "Used when a person has not selected a project.",
                },
            }
        )
        blocks.append({"type": "actions", "elements": [workspace_select]})
        # Footnote when the default points at a project the admin can't access:
        # the picker can't surface it via `initial_option` since it isn't in `options`.
        if state.workspace_team_label and not any(c.team_id == state.workspace_team_id for c in state.candidates):
            blocks.append(
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": f"Currently set to _{escape_slack_mrkdwn(state.workspace_team_label)}_ (no access)",
                        }
                    ],
                }
            )
    elif state.workspace_team_label and (workspace_only or not is_admin):
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": f"Workspace default: {escape_slack_mrkdwn(state.workspace_team_label)}"}
                ],
            }
        )

    return blocks


def _linked_accounts_section_blocks(
    account_state: AccountState | None,
    github_state: GitHubState | None,
    own_plan: OwnPlanState | None = None,
) -> list[dict]:
    rows: list[dict] = []
    if account_state and account_state.enabled:
        rows.extend(
            _account_row(
                _posthog_account_text(account_state),
                _posthog_account_buttons(account_state),
                connected=bool(account_state.linked_email),
            )
        )
    if github_state is not None:
        rows.extend(
            _account_row(
                _github_account_text(github_state),
                [button] if (button := _github_account_button(github_state)) else [],
                connected=github_state.credentials_usable and bool(github_state.accounts),
            )
        )
    if own_plan is not None:
        rows.extend(_own_plan_blocks(own_plan))
    return [_home_heading("Linked accounts", "user-round"), *rows] if rows else []


def _account_row(text: str, buttons: list[dict], *, connected: bool) -> list[dict]:
    title, _, detail = text.partition("\n")
    elements = [_home_image("todo_done", "Connected")] if connected else []
    elements.append({"type": "mrkdwn", "text": detail})
    blocks: list[dict] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": title}},
        {"type": "context", "elements": elements},
    ]
    if buttons:
        blocks.append({"type": "actions", "elements": buttons})
    return blocks


def _posthog_account_text(account_state: AccountState) -> str:
    if account_state.linked_email:
        text = f"*PostHog*\nConnected as {escape_slack_mrkdwn(account_state.linked_email)}"
        if account_state.relink_url:
            text += ". This link is missing permissions added since you connected. Link again to get them."
        return text
    return "*PostHog*\nNot connected. Link your Slack identity so @PostHog knows it's you without matching on email."


def _posthog_account_buttons(account_state: AccountState) -> list[dict]:
    if account_state.linked_email:
        buttons = [_relink_button(account_state.relink_url)] if account_state.relink_url else []
        return [
            *buttons,
            {
                "type": "button",
                "action_id": ACTION_UNLINK_ACCOUNT,
                "text": {"type": "plain_text", "text": "Disconnect", "emoji": True},
                "confirm": {
                    "title": {"type": "plain_text", "text": "Disconnect your PostHog account?"},
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            "@PostHog will fall back to matching your Slack email against PostHog users until you link "
                            "again. PostHog tasks also lose the Slack access that came with the link."
                        ),
                    },
                    "confirm": {"type": "plain_text", "text": "Disconnect"},
                    "deny": {"type": "plain_text", "text": "Cancel"},
                },
            },
        ]
    if not account_state.link_url:
        return []
    return [
        {
            "type": "button",
            "action_id": ACTION_CONNECT_ACCOUNT,
            "url": account_state.link_url,
            "text": {"type": "plain_text", "text": "Connect to PostHog", "emoji": True},
            "style": "primary",
        }
    ]


def _relink_button(url: str) -> dict:
    return {
        "type": "button",
        "action_id": ACTION_CONNECT_ACCOUNT,
        "url": url,
        "text": {"type": "plain_text", "text": "Link again"},
        "style": "primary",
    }


def _github_account_text(github_state: GitHubState) -> str:
    if not github_state.user_resolved:
        return "*GitHub*\nLink your PostHog account first, so we know whose GitHub to look up."
    if not github_state.accounts:
        return "*GitHub*\nNot connected. Connect it so @PostHog opens pull requests as you."
    status = "Connected as" if github_state.credentials_usable else "Access expired:"
    listed = "\n".join(f"{status} {account.label}" for account in github_state.accounts)
    if github_state.credentials_usable:
        return f"*GitHub*\n{listed}"
    return f"*GitHub*\n{listed}\nYour access has expired. Reconnect it, or @PostHog can't open pull requests as you."


def _github_account_button(github_state: GitHubState) -> dict | None:
    if not github_state.user_resolved or not github_state.settings_url:
        return None
    if not github_state.accounts:
        label, style = "Connect GitHub", "primary"
    elif not github_state.credentials_usable:
        label, style = "Reconnect GitHub", "primary"
    else:
        label, style = "Manage GitHub", ""
    button: dict[str, Any] = {
        "type": "button",
        "action_id": ACTION_GITHUB_SETTINGS,
        "value": label.lower().replace(" ", "_"),
        "url": github_state.settings_url,
        "text": {"type": "plain_text", "text": label, "emoji": True},
    }
    if style:
        button["style"] = style
    return button


def _personal_section_blocks(run_defaults: RunDefaultsState) -> list[dict]:
    """Personal default sub-card. Always editable by the user themselves.

    Edits land on the viewer's central per-(user, project) tasks config, so
    whether they have a personal default is read off `run_defaults.source`.
    """

    has_preference = run_defaults.source == "user"
    actions: list[dict] = [
        {
            "type": "button",
            "action_id": ACTION_EDIT_PERSONAL,
            "text": {"type": "plain_text", "text": "Edit model"},
        }
    ]
    if has_preference:
        actions.append(
            {
                "type": "button",
                "action_id": ACTION_RESET_PERSONAL,
                "text": {"type": "plain_text", "text": "Use project default", "emoji": True},
                "confirm": {
                    "title": {"type": "plain_text", "text": "Clear your personal default?"},
                    "text": {
                        "type": "mrkdwn",
                        "text": "This clears your task agent default, which the composer and PostHog "
                        "Desktop use too. You'll inherit the project default until you set a new one.",
                    },
                    "confirm": {"type": "plain_text", "text": "Reset"},
                    "deny": {"type": "plain_text", "text": "Cancel"},
                },
            }
        )

    return [{"type": "actions", "elements": actions}]


AUTO_MODEL_CHOICE_VALUE = "on"
FEATURE_TIPS_VALUE = "on"
DAILY_FOCUS_VALUE = "on"


def _auto_model_choice_blocks(enabled: bool) -> list[dict]:
    option = {
        "text": {"type": "mrkdwn", "text": "*Choose the model automatically for new tasks*"},
        "description": {
            "type": "mrkdwn",
            "text": "A model in your message overrides this. Existing tasks keep their model.",
        },
        "value": AUTO_MODEL_CHOICE_VALUE,
    }
    checkbox: dict[str, Any] = {
        "type": "checkboxes",
        "action_id": ACTION_SET_AUTO_MODEL_CHOICE,
        "options": [option],
    }
    if enabled:
        checkbox["initial_options"] = [option]
    return [{"type": "actions", "elements": [checkbox]}]


def _feature_tips_section_blocks(enabled: bool) -> list[dict]:
    option = {
        "text": {"type": "mrkdwn", "text": "*Show tips about PostHog features*"},
        "description": {"type": "mrkdwn", "text": "Only you see these tips. At most one a day, under an answer."},
        "value": FEATURE_TIPS_VALUE,
    }
    checkbox: dict[str, Any] = {"type": "checkboxes", "action_id": ACTION_SET_FEATURE_TIPS, "options": [option]}
    if enabled:
        checkbox["initial_options"] = [option]
    return [{"type": "actions", "elements": [checkbox]}]


def _daily_focus_section_blocks(state: DailyFocusHomeState) -> list[dict]:
    if state.relink_url:
        return [
            _home_heading("Daily work focus", "calendar-clock"),
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "Your linked account can't read your messages. Link again to turn on the daily work focus.",
                },
            },
            {"type": "actions", "elements": [_relink_button(state.relink_url)]},
        ]
    option = {
        "text": {"type": "mrkdwn", "text": "*Send me a daily work focus*"},
        "description": {"type": "mrkdwn", "text": "Every workday at the time you pick."},
        "value": DAILY_FOCUS_VALUE,
    }
    checkbox: dict[str, Any] = {"type": "checkboxes", "action_id": ACTION_SET_DAILY_FOCUS, "options": [option]}
    if state.enabled:
        checkbox["initial_options"] = [option]
    timepicker = {
        "type": "timepicker",
        "action_id": ACTION_SET_DAILY_FOCUS_TIME,
        "initial_time": state.at.strftime("%H:%M"),
        "placeholder": {"type": "plain_text", "text": "Pick a time"},
    }
    controls: list[dict[str, Any]] = [checkbox, timepicker]
    if state.can_rerun:
        controls.append(
            {"type": "button", "text": {"type": "plain_text", "text": "Run now"}, "action_id": ACTION_RERUN_DAILY_FOCUS}
        )
    where = f"your Slack timezone ({state.zone})" if state.zone else "your Slack timezone"
    return [
        _home_heading("Daily work focus", "calendar-clock"),
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "I read your Slack messages since the last workday and DM you where I can help. "
                "On a quiet day you get no DM.",
            },
        },
        {"type": "actions", "elements": controls},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": f"Times are in {where}."}]},
    ]


def _own_plan_blocks(state: OwnPlanState) -> list[dict]:
    blocks = [_section_title("ChatGPT plan")]
    if state.connected:
        blocks.append(
            {
                "type": "context",
                "elements": [_home_image("todo_done", "Connected"), {"type": "mrkdwn", "text": "Connected"}],
            }
        )
        text = "Your Codex tasks use your ChatGPT plan, also when other people join your thread."
    else:
        text = f"<{state.settings_url}|Connect your ChatGPT plan> in PostHog to use it for Codex tasks you start here."
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": text}]})
    return blocks


UNTAGGED_FOLLOWUP_MODE_LABELS: dict[str, str] = {
    UntaggedFollowupMode.AUTO: "Pick them up automatically",
    UntaggedFollowupMode.ASK: "Ask them first",
    UntaggedFollowupMode.NEVER: "Leave them alone",
}

UNTAGGED_QUESTION_MODE_LABELS: dict[str, str] = {
    UntaggedFollowupMode.AUTO: "Answer automatically",
    UntaggedFollowupMode.ASK: "Ask me first",
    UntaggedFollowupMode.NEVER: "Never answer",
}


def _untagged_mode_section_blocks(
    mode: UntaggedFollowupMode,
    *,
    action_id: str,
    labels: dict[str, str],
    title: str,
    subtitle: str,
    note: str,
) -> list[dict]:
    """One picker for what PostHog does with a kind of message nobody tagged it in.

    Both pickers ask until the viewer picks, so nothing reaches the agent or the
    channel on a default.
    """
    options = [
        {"text": {"type": "plain_text", "text": label, "emoji": True}, "value": value}
        for value, label in labels.items()
    ]
    select: dict[str, Any] = {
        "type": "static_select",
        "action_id": action_id,
        "options": options,
        "initial_option": next(o for o in options if o["value"] == mode.value),
    }
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{title}*\n{subtitle} {note}"},
        },
        {"type": "actions", "elements": [select]},
    ]


def _untagged_followups_section_blocks(mode: UntaggedFollowupMode) -> list[dict]:
    return _untagged_mode_section_blocks(
        mode,
        action_id=ACTION_SET_UNTAGGED_FOLLOWUP_MODE,
        labels=UNTAGGED_FOLLOWUP_MODE_LABELS,
        title="Thread follow-ups",
        subtitle="Replies without @PostHog in threads you start.",
        note="Includes your replies.",
    )


def _untagged_questions_section_blocks(mode: UntaggedFollowupMode) -> list[dict]:
    return _untagged_mode_section_blocks(
        mode,
        action_id=ACTION_SET_UNTAGGED_QUESTION_MODE,
        labels=UNTAGGED_QUESTION_MODE_LABELS,
        title="Questions in channels",
        subtitle="Your channel questions without @PostHog, when your data can answer.",
        note="Does not change thread follow-ups.",
    )


def _multiplayer_section_blocks(mode: ThreadJoinMode | None) -> list[dict]:
    if mode is None:
        return []
    labels: dict[str, str] = {
        ThreadJoinMode.ASK_PER_PERSON: "Ask for each person",
        ThreadJoinMode.ASK_PER_THREAD: "Ask once per thread",
    }
    return [
        _section_title("Who can join your threads", "When other people mention @PostHog in a thread you started."),
        {
            "type": "actions",
            "elements": [
                _static_select(
                    action_id=ACTION_SET_THREAD_JOIN_MODE,
                    placeholder="Choose who can join",
                    pairs=((value, labels.get(value, label)) for value, label in ThreadJoinMode.choices),
                    selected=mode.value,
                )
            ],
        },
    ]


CHANNEL_WELCOME_MODE_LABELS: dict[str, str] = {
    ChannelWelcomeMode.CHANNEL: "Post it in the channel",
    ChannelWelcomeMode.INVITER: "Only the inviter",
    ChannelWelcomeMode.OFF: "Don't send it",
}


def _channel_welcome_section_blocks(mode: ChannelWelcomeMode) -> list[dict]:
    """Admin picker for where the welcome goes when someone adds the app to a channel."""
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*Channel welcome*\nWhere PostHog sends a welcome when added to a channel.",
            },
        },
        {
            "type": "actions",
            "elements": [
                _static_select(
                    action_id=ACTION_SET_CHANNEL_WELCOME_MODE,
                    placeholder="Post it in the channel",
                    pairs=CHANNEL_WELCOME_MODE_LABELS.items(),
                    selected=mode.value,
                )
            ],
        },
    ]


_TASK_STATUS_LABELS: dict[str, str] = dict(TASKS_STATUS_OPTIONS)
_TASK_STATUS_IMAGES: dict[str, str] = {
    "in_progress": "todo_doing",
    "completed": "todo_done",
    "failed": "todo_cancel",
    "cancelled": "todo_cancel",
    "queued": "todo",
    "not_started": "todo",
}


def _tasks_section_blocks(state: TasksState) -> list[dict]:
    """Render the Tasks card.

    Header carries the filters + Refresh, each task renders as its own
    section block (linked title + muted meta line), and a Prev/Next strip
    paginates across pages.
    """
    blocks: list[dict] = [_home_heading("Tasks", "list-checks")]

    if state.has_any_tasks:
        blocks.append(_tasks_controls_block(state))
        blocks.extend(_refreshed_at_blocks(state.refreshed_at_epoch))

    if not state.items:
        empty_text = (
            "No tasks match the current filters."
            if state.has_any_tasks
            else "Mention @PostHog in any channel to start a task."
        )
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"_{empty_text}_"}})
        return blocks

    for index, item in enumerate(state.items):
        if index > 0:
            blocks.append({"type": "divider"})
        blocks.extend(_task_item_block(item))

    if state.total_pages > 1:
        blocks.extend(_tasks_pagination_blocks(state))

    return blocks


def _task_item_block(item: TaskItem) -> list[dict]:
    blocks: list[dict] = [_section_title(escape_slack_mrkdwn(item.title))]
    status_label = _TASK_STATUS_LABELS.get(item.status or "", "")
    status_parts = [status_label] if status_label else []
    if item.updated_at_label:
        status_parts.append(f"Updated {item.updated_at_label}")
    if status_parts:
        elements = (
            [_home_image(_TASK_STATUS_IMAGES[item.status], status_label)] if item.status in _TASK_STATUS_IMAGES else []
        )
        elements.append({"type": "mrkdwn", "text": " · ".join(status_parts)})
        blocks.append({"type": "context", "elements": elements})
    if error_message := " ".join((item.error_message or "").split()):
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "plain_text", "text": error_message[:2000], "emoji": False}],
            }
        )
    links: list[dict] = []
    if item.repository:
        links.append({"type": "mrkdwn", "text": escape_slack_mrkdwn(item.repository)})
    for url, label in ((item.thread_url, "Thread"), (item.posthog_url, "Open task"), (item.pr_url, "View PR")):
        if url:
            links.append({"type": "mrkdwn", "text": f"<{url}|{label}>"})
    if links:
        blocks.append({"type": "context", "elements": links})
    return blocks


def _tasks_pagination_blocks(state: TasksState) -> list[dict]:
    info = {
        "type": "context",
        "elements": [
            {
                "type": "mrkdwn",
                "text": f"Page *{state.page + 1}* of *{state.total_pages}* · {state.total_filtered} tasks",
            }
        ],
    }
    elements: list[dict[str, Any]] = []
    if state.has_prev:
        elements.append(
            {
                "type": "button",
                "action_id": ACTION_TASKS_PAGE_PREV,
                "value": str(state.page - 1),
                "text": {"type": "plain_text", "text": "← Previous", "emoji": True},
            }
        )
    if state.has_next:
        elements.append(
            {
                "type": "button",
                "action_id": ACTION_TASKS_PAGE_NEXT,
                "value": str(state.page + 1),
                "text": {"type": "plain_text", "text": "Next →", "emoji": True},
            }
        )
    if not elements:
        return [info]
    return [info, {"type": "actions", "elements": elements}]


def _tasks_controls_block(state: TasksState) -> dict:
    elements: list[dict[str, Any]] = []

    if state.available_repos:
        repo_options = [
            {"text": {"type": "plain_text", "text": "All repos", "emoji": True}, "value": TASKS_FILTER_ALL},
            *(
                {"text": {"type": "plain_text", "text": repo, "emoji": True}, "value": repo}
                for repo in state.available_repos
            ),
        ]
        repo_select: dict[str, Any] = {
            "type": "static_select",
            "action_id": ACTION_TASKS_FILTER_REPO,
            "placeholder": {"type": "plain_text", "text": "All repos"},
            "options": repo_options,
        }
        if state.selected_repo and any(o["value"] == state.selected_repo for o in repo_options):
            repo_select["initial_option"] = next(o for o in repo_options if o["value"] == state.selected_repo)
        elements.append(repo_select)

    status_options = [
        {"text": {"type": "plain_text", "text": label, "emoji": True}, "value": value}
        for value, label in TASKS_STATUS_OPTIONS
    ]
    status_select: dict[str, Any] = {
        "type": "static_select",
        "action_id": ACTION_TASKS_FILTER_STATUS,
        "placeholder": {"type": "plain_text", "text": "All statuses"},
        "options": status_options,
    }
    if state.selected_status and any(o["value"] == state.selected_status for o in status_options):
        status_select["initial_option"] = next(o for o in status_options if o["value"] == state.selected_status)
    elements.append(status_select)

    elements.append(
        {
            "type": "button",
            "action_id": ACTION_TASKS_REFRESH,
            "value": str(state.page),
            "text": {"type": "plain_text", "text": "Refresh", "emoji": True},
        }
    )

    return {"type": "actions", "block_id": BLOCK_TASKS_CONTROLS, "elements": elements}


_STATS_MAX_BREAKDOWN_ROWS = 6


def _stats_table(headers: Sequence[str], rows: Sequence[Sequence[str]], *, center: bool = False) -> dict:
    return {
        "type": "table",
        "column_settings": [
            {"is_wrapped": True, "align": "center" if center else ("left" if index == 0 else "right")}
            for index in range(len(headers))
        ],
        "rows": [[{"type": "raw_text", "text": value} for value in row] for row in [headers, *rows]],
    }


def _stats_section_blocks(state: StatsState) -> list[dict]:
    blocks: list[dict] = [
        _home_heading("Workspace activity", "chart-no-axes-combined"),
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": "Visible to workspace admins. Activity for the selected period."}],
        },
        _stats_controls_block(state),
    ]
    if not state.has_data:
        blocks.append(_section_title("No activity yet", "Nobody has started a task from Slack in this window."))
        return blocks
    blocks.append(_stats_headline_block(state))
    for title, block in (
        ("Tasks by status", _stats_outcomes_block(state)),
        ("Pull requests by week" if state.window_days > 20 else "Pull requests by day", _stats_trend_block(state)),
    ):
        if block:
            blocks.extend([_section_title(title), block])
    blocks.extend(_stats_breakdowns_blocks(state))
    blocks.extend(_stats_footnote_blocks(state))
    return blocks


def _stats_controls_block(state: StatsState) -> dict:
    return {
        "type": "actions",
        "block_id": BLOCK_STATS_CONTROLS,
        "elements": [
            _static_select(
                action_id=ACTION_STATS_WINDOW,
                placeholder="Pick a window",
                pairs=((str(days), label) for days, label in STATS_WINDOW_OPTIONS),
                selected=str(state.window_days),
            ),
            {
                "type": "button",
                "action_id": ACTION_STATS_REFRESH,
                "value": str(state.window_days),
                "text": {"type": "plain_text", "text": "Refresh", "emoji": True},
            },
        ],
    }


def _stats_headline_block(state: StatsState) -> dict:
    merge_rate = "Not available" if state.merge_rate_percent is None else f"{state.merge_rate_percent}%"
    return {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                f"*{state.tasks_merged} PRs merged* from *{state.tasks_with_pr} opened* · {merge_rate} merge rate\n"
                f"{state.tasks_started} tasks · {state.active_people} people · {_format_duration(state.median_cycle_seconds)} median run"
            ),
        },
    }


def _format_duration(seconds: int | None) -> str:
    """Compact wall-clock label — `45s`, `12m`, `2h 5m`, `3d`."""
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    return f"{hours // 24}d"


def _stats_outcomes_block(state: StatsState) -> dict | None:
    if not state.outcomes:
        return None
    counts = {outcome.label: str(outcome.value) for outcome in state.outcomes}
    order = (OUTCOME_DONE, OUTCOME_RUNNING, OUTCOME_FAILED, OUTCOME_CANCELLED)
    return _stats_table(
        ["Done", "In progress", "Failed", "Canceled"], [[counts.get(label, "0") for label in order]], center=True
    )


def _stats_trend_block(state: StatsState) -> dict | None:
    if not state.trend or not state.tasks_with_pr:
        return None
    period = "Week" if state.window_days > 20 else "Day"
    return _stats_table(
        [period, "PRs opened", "PRs merged"],
        [[bucket.label, str(bucket.opened), str(bucket.merged)] for bucket in state.trend],
    )


def _stats_breakdowns_blocks(state: StatsState) -> list[dict]:
    blocks: list[dict] = []
    if state.models:
        head = (
            state.models
            if len(state.models) <= _STATS_MAX_BREAKDOWN_ROWS
            else state.models[: _STATS_MAX_BREAKDOWN_ROWS - 1]
        )
        tail = state.models[len(head) :]
        rows = [(display_name_for_model(usage.model)[:250], usage.value) for usage in head if usage.value > 0]
        if other := sum(usage.value for usage in tail):
            rows.append(("Other", other))
        if rows:
            text = "\n".join(
                f"{escape_slack_mrkdwn(label)} · {value} {'task' if value == 1 else 'tasks'}" for label, value in rows
            )
            blocks.append(_section_title("Models", text))
    if state.people:
        blocks.extend(
            [
                _section_title("Task activity by person"),
                _stats_table(
                    ["Person", "Tasks", "PRs merged"],
                    [
                        [person.name[:250], str(person.tasks), str(person.merged)]
                        for person in state.people[:_STATS_MAX_BREAKDOWN_ROWS]
                    ],
                ),
            ]
        )
    return blocks


def _stats_footnote_blocks(state: StatsState) -> list[dict]:
    blocks: list[dict] = []
    if state.truncated:
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"_Counting the {STATS_MAX_TASKS} most recent tasks — "
                            "older activity in this window is excluded._"
                        ),
                    }
                ],
            }
        )
    blocks.extend(_refreshed_at_blocks(state.refreshed_at_epoch))
    return blocks


# ---------------------------------------------------------------------------
# Edit modal
# ---------------------------------------------------------------------------


def render_edit_modal(
    *,
    current: AIPreferences,
    supported_efforts: list[str] | None = None,
    viewer: User | None = None,
) -> dict:
    """Build the Block Kit modal payload for editing your personal preferences.

    `supported_efforts` lets the caller pre-compute which efforts are valid for
    the currently selected model (using
    `products.tasks.backend.temporal.process_task.utils.get_supported_reasoning_efforts`).
    When `None`, the effort block is omitted entirely; the modal re-renders via
    `block_actions` on runtime_adapter / model change to fill it in.
    """

    adapters = get_picker_choices(viewer)
    runtime_options = [
        {
            "text": {"type": "plain_text", "text": adapter.label, "emoji": True},
            "value": adapter.value,
        }
        for adapter in adapters
    ]
    runtime_element: dict[str, Any] = {
        "type": "static_select",
        "action_id": MODAL_ACTION_RUNTIME_ADAPTER,
        "placeholder": {"type": "plain_text", "text": "Pick a runtime"},
        "options": runtime_options,
    }
    if current.runtime_adapter and any(adapter.value == current.runtime_adapter for adapter in adapters):
        runtime_element["initial_option"] = next(o for o in runtime_options if o["value"] == current.runtime_adapter)
    runtime_block: dict[str, Any] = {
        "type": "input",
        "block_id": MODAL_BLOCK_RUNTIME_ADAPTER,
        "label": {"type": "plain_text", "text": "Runtime"},
        "dispatch_action": True,
        "element": runtime_element,
    }

    model_block: dict[str, Any] | None = None
    if current.runtime_adapter:
        model_options = [
            {
                "text": {"type": "plain_text", "text": model.label, "emoji": True},
                "value": model.value,
                **(
                    {"description": {"type": "plain_text", "text": model.cost_description}}
                    if model.cost_description
                    else {}
                ),
            }
            for model in _models_for(current.runtime_adapter, keep=current.model, viewer=viewer)
        ]
        if model_options:
            model_element: dict[str, Any] = {
                "type": "static_select",
                "action_id": MODAL_ACTION_MODEL,
                "placeholder": {"type": "plain_text", "text": "Pick a model"},
                "options": model_options,
            }
            if current.model and any(o["value"] == current.model for o in model_options):
                model_element["initial_option"] = next(o for o in model_options if o["value"] == current.model)
            model_block = {
                "type": "input",
                "block_id": _scoped_block_id(MODAL_BLOCK_MODEL, current.runtime_adapter),
                "label": {"type": "plain_text", "text": "Model"},
                "dispatch_action": True,
                "element": model_element,
            }

    effort_block: dict[str, Any] | None = None
    if supported_efforts:
        effort_options = [
            {
                "text": {"type": "plain_text", "text": label_for(v, REASONING_EFFORT_DISPLAY_NAMES), "emoji": True},
                "value": v,
            }
            for v in supported_efforts
        ]
        effort_element: dict[str, Any] = {
            "type": "static_select",
            "action_id": MODAL_ACTION_REASONING_EFFORT,
            "placeholder": {"type": "plain_text", "text": "Pick an effort (optional)"},
            "options": effort_options,
        }
        if current.reasoning_effort and current.reasoning_effort in supported_efforts:
            effort_element["initial_option"] = next(o for o in effort_options if o["value"] == current.reasoning_effort)
        effort_block = {
            "type": "input",
            "block_id": _scoped_block_id(MODAL_BLOCK_REASONING_EFFORT, current.model),
            "label": {"type": "plain_text", "text": "Reasoning effort"},
            "optional": True,
            "element": effort_element,
        }

    blocks = [
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "Pick the runtime and model that should handle PostHog Slack requests for you.",
                }
            ],
        },
        runtime_block,
    ]
    if model_block:
        blocks.append(model_block)
    if effort_block:
        blocks.append(effort_block)

    return {
        "type": "modal",
        "callback_id": EDIT_MODAL_PERSONAL_CALLBACK_ID,
        # Slack caps modal titles at 24 characters; longer ones get rejected
        # with `invalid_arguments` on `views.open`.
        "title": {"type": "plain_text", "text": "Personal AI preferences", "emoji": True},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def _scoped_block_id(prefix: str, depends_on: str | None) -> str:
    """Block id for an input whose options are derived from another input's value."""
    return f"{prefix}:{depends_on}" if depends_on else prefix


def parse_modal_submission(view: dict) -> tuple[str | None, str | None, str | None]:
    """Pull `(runtime_adapter, model, reasoning_effort)` out of a Slack view_submission payload.

    Returns `(None, None, None)` for any block the user didn't fill in. The
    central config write validates the triple.
    """

    state = view.get("state", {}).get("values", {})

    runtime_adapter = _selected_value(state, MODAL_BLOCK_RUNTIME_ADAPTER, MODAL_ACTION_RUNTIME_ADAPTER)
    model = _selected_value(state, MODAL_BLOCK_MODEL, MODAL_ACTION_MODEL)
    reasoning_effort = _selected_value(state, MODAL_BLOCK_REASONING_EFFORT, MODAL_ACTION_REASONING_EFFORT)
    return runtime_adapter, model, reasoning_effort


def _selected_value(state: dict, block_prefix: str, action_id: str) -> str | None:
    """Read a select's value out of view state, matching the scoped block id it was rendered under."""
    for block_id, actions in state.items():
        if block_id != block_prefix and not block_id.startswith(f"{block_prefix}:"):
            continue
        selected = (actions.get(action_id) or {}).get("selected_option")
        if isinstance(selected, dict):
            return selected.get("value")
    return None


# ---------------------------------------------------------------------------
# Event + interactivity handlers
# ---------------------------------------------------------------------------
#
# Public entry points are re-exported from `api.py` under matching `_handle_*`
# names so the dispatchers there can call them with minimal extra wiring.
#
# Concurrency model: each Slack interactivity request is short-lived (<3s SLA),
# so all writes use plain Django ORM calls inside the request thread. The
# resolver is read at task-creation time inside the Temporal workflow, not
# here.


def handle_app_home_opened(event: dict, slack_team_id: str, *, integration: WorkspaceIntegration) -> None:
    """Publish the Home tab for the user who just opened it.

    The caller resolves the integration through the shared region gate, so this
    region owns the workspace by the time we get here.
    """

    slack_user_id = event.get("user")
    if not slack_user_id:
        return

    turn_on_daily_focus_by_default(integration, slack_user_id, source="home_default")
    slack = SlackIntegration(integration)
    render = _build_home_view(slack, integration, slack_user_id)
    try:
        slack.client.views_publish(user_id=slack_user_id, view=render.view)
    except Exception:
        logger.exception(
            "slack_app_home_publish_failed",
            slack_user_id=slack_user_id,
            slack_team_id=slack_team_id,
        )
    else:
        logger.info(
            "slack_app_home_published",
            slack_user_id=slack_user_id,
            slack_team_id=slack_team_id,
        )
        record_feature_used(slack_team_id, slack_user_id, SlackFeature.APP_HOME_TASKS)
        capture_slack_event(
            integration,
            "slack app home opened",
            slack_user_id=slack_user_id,
            posthog_user=_analytics_home_user(integration, slack_user_id),
            account_linked=bool(render.account_state.linked_email),
            has_project_access=render.has_project_access,
        )


def handle_ai_preferences_block_action(payload: dict, action: dict) -> HttpResponse:
    """Dispatch a `block_actions` payload originating from the Home tab or modal."""

    action_id = action.get("action_id")
    slack_team_id = (payload.get("team") or {}).get("id", "")
    slack_user_id = (payload.get("user") or {}).get("id", "")
    trigger_id = payload.get("trigger_id")

    integration = _resolve_interaction_integration(slack_team_id, slack_user_id)
    if integration is None:
        return HttpResponse(status=200)

    capture_slack_event(
        integration,
        "slack app home action clicked",
        slack_user_id=slack_user_id,
        posthog_user=_analytics_home_user(integration, slack_user_id),
        action=action_id,
        # Which option the control carried: the follow-up mode, the picked project id,
        # the stats window, the tasks page, or the GitHub button's connect/manage state.
        value=(action.get("selected_option") or {}).get("value") or action.get("value"),
    )

    # The Home tab keeps no server-side view state — every payload carries the whole
    # view's inputs instead. Read them all back once so any action republishes with the
    # controls the user had dialled in, rather than resetting its neighbours' cards.
    view_state = HomeViewState.from_payload(payload)

    def republish(state: HomeViewState = view_state) -> None:
        _republish_home(integration, slack_user_id, view_state=state)

    if action_id == ACTION_EDIT_PERSONAL and trigger_id:
        _open_edit_modal(integration, slack_user_id, trigger_id=trigger_id)
        return HttpResponse(status=200)

    if action_id == ACTION_RESET_PERSONAL:
        _reset_personal_preferences(integration, slack_user_id)
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_PROJECT_PERSONAL:
        _apply_project_pick(integration, actor_slack_user_id=slack_user_id, action=action, scope="personal")
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_RESET_PROJECT_PERSONAL:
        _clear_project_personal(integration, slack_user_id)
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_PROJECT_WORKSPACE:
        slack = SlackIntegration(integration)
        if not _is_admin(slack, integration, slack_user_id):
            _post_ephemeral_admin_only(slack, payload)
            return HttpResponse(status=200)
        _apply_project_pick(integration, actor_slack_user_id=slack_user_id, action=action, scope="workspace")
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_THREAD_JOIN_MODE:
        picked = (action.get("selected_option") or {}).get("value")
        # An unrecognised value is ignored rather than stored.
        if picked in ThreadJoinMode.values and _resolve_home_user(integration, slack_user_id) is not None:
            set_thread_join_mode(integration.integration_id, slack_user_id, ThreadJoinMode(picked))
            capture_slack_event(integration, "slack app thread join mode set", slack_user_id=slack_user_id, mode=picked)
            capture_setting_changed(
                integration,
                slack_user_id=slack_user_id,
                scope="personal",
                setting="thread_join",
                source="home",
                value=picked,
            )
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_UNTAGGED_FOLLOWUP_MODE:
        if (mode := _picked_untagged_mode(action)) is not None:
            set_untagged_followup_mode(integration.integration_id, slack_user_id, mode)
            capture_setting_changed(
                integration,
                slack_user_id=slack_user_id,
                scope="personal",
                setting="untagged_replies",
                source="home",
                value=mode.value,
            )
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_UNTAGGED_QUESTION_MODE:
        if (mode := _picked_untagged_mode(action)) is not None:
            set_untagged_question_mode(integration.integration_id, slack_user_id, mode)
            capture_setting_changed(
                integration,
                slack_user_id=slack_user_id,
                scope="personal",
                setting="untagged_questions",
                source="home",
                value=mode.value,
            )
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_AUTO_MODEL_CHOICE:
        # The router runs as a PostHog user, so a viewer with no linked user cannot turn it on.
        if _auto_model_choice_offered(integration, slack_user_id):
            enabled = any(
                option.get("value") == AUTO_MODEL_CHOICE_VALUE for option in action.get("selected_options") or []
            )
            set_auto_model_choice(integration.integration_id, slack_user_id, enabled)
            capture_slack_event(
                integration, "slack app auto model choice toggled", slack_user_id=slack_user_id, enabled=enabled
            )
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_FEATURE_TIPS:
        enabled = any(option.get("value") == FEATURE_TIPS_VALUE for option in action.get("selected_options") or [])
        set_tips_enabled(integration.integration_id, slack_user_id, enabled)
        capture_slack_event(
            integration,
            "slack app feature tips turned on" if enabled else "slack app feature tips turned off",
            slack_user_id=slack_user_id,
            source="home",
        )
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_DAILY_FOCUS:
        if can_run_daily_focus(integration, slack_user_id):
            if any(option.get("value") == DAILY_FOCUS_VALUE for option in action.get("selected_options") or []):
                turn_on_daily_focus(integration, slack_user_id, source="home")
            else:
                turn_off_daily_focus(integration, slack_user_id, source="home")
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_DAILY_FOCUS_TIME:
        picked = parse_clock(action.get("selected_time"))
        if picked is not None and can_run_daily_focus(integration, slack_user_id):
            set_daily_focus_time(integration, slack_user_id, picked)
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_RERUN_DAILY_FOCUS:
        _rerun_daily_focus(integration, slack_user_id)
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_SET_CHANNEL_WELCOME_MODE:
        slack = SlackIntegration(integration)
        if not _is_admin(slack, integration, slack_user_id):
            _post_ephemeral_admin_only(slack, payload)
            return HttpResponse(status=200)
        picked = (action.get("selected_option") or {}).get("value")
        if picked in ChannelWelcomeMode.values:
            set_channel_welcome_mode(integration.integration_id, ChannelWelcomeMode(picked))
            capture_setting_changed(
                integration,
                slack_user_id=slack_user_id,
                scope="workspace",
                setting="channel_welcome",
                source="home",
                value=picked,
            )
        republish()
        return HttpResponse(status=200)

    if action_id == ACTION_UNLINK_ACCOUNT:
        # Only act when the OAuth-link feature is available for this install —
        # otherwise the button shouldn't have been rendered, and a stale
        # cached view shouldn't be allowed to drive deletes.
        if is_slack_app_oauth_enabled(integration):
            _unlink_user_account(integration, slack_user_id)
        republish()
        return HttpResponse(status=200)

    if action_id in (
        ACTION_TASKS_FILTER_REPO,
        ACTION_TASKS_FILTER_STATUS,
        ACTION_TASKS_REFRESH,
        ACTION_TASKS_PAGE_PREV,
        ACTION_TASKS_PAGE_NEXT,
    ):
        # Filter changes snap back to page 0; Refresh / Prev / Next carry the
        # target page as the button value so the Home tab stays stateless.
        if action_id in (ACTION_TASKS_REFRESH, ACTION_TASKS_PAGE_PREV, ACTION_TASKS_PAGE_NEXT):
            try:
                page = max(0, int(action.get("value") or "0"))
            except (TypeError, ValueError):
                page = 0
        else:
            page = 0
        republish(replace(view_state, tasks_page=page))
        return HttpResponse(status=200)

    if action_id in (ACTION_STATS_WINDOW, ACTION_STATS_REFRESH):
        # The window pick already rode in on the view state; only Refresh additionally
        # needs to bypass the aggregate cache.
        republish(replace(view_state, stats_force_refresh=action_id == ACTION_STATS_REFRESH))
        return HttpResponse(status=200)

    if action_id in (MODAL_ACTION_RUNTIME_ADAPTER, MODAL_ACTION_MODEL):
        # Modal re-render: a runtime / model change updates which downstream
        # blocks (model list, effort options) are valid. Push an updated view.
        return _update_modal_after_input_change(payload, integration)

    return HttpResponse(status=200)


def handle_app_home_view_submission(payload: dict) -> HttpResponse | JsonResponse:
    """Handle the Save click on the personal edit modal."""

    view = payload.get("view", {})
    if view.get("callback_id") != EDIT_MODAL_PERSONAL_CALLBACK_ID:
        return HttpResponse(status=200)

    slack_team_id = (payload.get("team") or {}).get("id", "")
    slack_user_id = (payload.get("user") or {}).get("id", "")

    integration = _resolve_interaction_integration(slack_team_id, slack_user_id)
    if integration is None:
        return _modal_error_response("This Slack workspace is no longer connected to PostHog.")

    runtime_adapter, model, reasoning_effort = parse_modal_submission(view)

    # Triple validation happens inside the central write — the tasks config's
    # `validate_ai_run_preferences` runs the same pair/effort rules.
    try:
        _apply_personal_preferences(
            integration,
            slack_user_id,
            runtime_adapter=runtime_adapter,
            model=model,
            reasoning_effort=reasoning_effort,
        )
    except ValidationError as exc:
        return _modal_error_response(_first_validation_message(exc))

    capture_slack_event(
        integration,
        "slack app ai preferences saved",
        slack_user_id=slack_user_id,
        posthog_user=_analytics_home_user(integration, slack_user_id),
        runtime_adapter=runtime_adapter,
        model=model,
        reasoning_effort=reasoning_effort,
    )

    _republish_home(integration, slack_user_id)
    return JsonResponse({"response_action": "clear"})


# ---------------------------------------------------------------------------
# Handler internals
# ---------------------------------------------------------------------------


def _resolve_interaction_integration(slack_team_id: str, slack_user_id: str) -> WorkspaceIntegration | None:
    """The integration the viewer's Home tab is rendered against.

    Same resolver the publish path runs, so a click is answered for the project the viewer
    was looking at. Any row of the workspace would do for fetching a bot token, but the
    rollout flag is scoped to an organization and the task list to a team, so answering
    against an arbitrary one makes the tab disagree with itself.
    """
    if not slack_team_id:
        return None
    result = load_integrations(
        slack_team_id=slack_team_id,
        kinds=list(SLACK_INTEGRATION_KINDS),
        slack_user_id=slack_user_id,
    )
    return result.resolved_or_first()


def _stored_personal_preferences(integration: WorkspaceIntegration, slack_user_id: str) -> AIPreferences:
    """The viewer's stored central preference, for prefilling the edit modal.

    Deliberately the stored per-user value rather than the resolved default: the
    modal edits their personal preference, so a project default must not appear
    preselected as if they had chosen it. Empty for a viewer with no resolvable
    target — the modal still opens, and the save then reports what is missing.
    """
    from products.tasks.backend.facade import (  # noqa: PLC0415 — keep tasks deps off the slack_app import path
        ai_run_defaults,
    )

    try:
        user, target = _personal_preference_target(integration, slack_user_id)
    except ValidationError:
        return AIPreferences()
    stored = ai_run_defaults.get_user_ai_run_preferences(target.team_id, user.id)
    return AIPreferences(
        runtime_adapter=stored.get("runtime_adapter"),
        model=stored.get("model"),
        reasoning_effort=stored.get("reasoning_effort"),
    )


def _is_admin(slack: SlackIntegration, integration: WorkspaceIntegration, slack_user_id: str) -> bool:
    try:
        return is_slack_workspace_admin(slack, integration, slack_user_id)
    except Exception:
        logger.exception(
            "slack_app_home_is_admin_check_failed",
            slack_user_id=slack_user_id,
            integration_id=integration.id,
        )
        return False


def _open_edit_modal(integration: WorkspaceIntegration, slack_user_id: str, *, trigger_id: str) -> None:
    current = _stored_personal_preferences(integration, slack_user_id)
    supported = _supported_efforts(current.runtime_adapter, current.model)
    viewer = _resolve_home_user(integration, slack_user_id)
    slack = SlackIntegration(integration)

    # No models available (gateway down / misconfigured) — opening a modal
    # with an empty dropdown crashes Slack's validation. Show an info modal
    # instead so the user gets a clear message and doesn't see a silent
    # no-op click.
    if not get_picker_choices(viewer):
        view = _render_unavailable_modal()
    else:
        view = render_edit_modal(current=current, supported_efforts=supported, viewer=viewer)

    try:
        slack.client.views_open(trigger_id=trigger_id, view=view)
    except Exception:
        logger.exception("slack_app_home_open_modal_failed", slack_user_id=slack_user_id)


def _render_unavailable_modal() -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "AI preferences", "emoji": True},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "Couldn't load the model list right now. Try again in a minute — if it keeps failing, ping the team.",
                },
            }
        ],
    }


def _update_modal_after_input_change(payload: dict, integration: WorkspaceIntegration) -> HttpResponse:
    """Re-render the modal in response to a runtime_adapter or model change.

    Reads the in-flight state from `payload["view"]`, drops whatever the change
    invalidated, derives the efforts the surviving model supports, and pushes the
    updated view via `views.update`. Nothing is persisted here — the user still has
    to Save to commit.
    """

    view = payload.get("view", {})
    if view.get("callback_id") != EDIT_MODAL_PERSONAL_CALLBACK_ID:
        return HttpResponse(status=200)

    current = _drop_invalidated_selections(*parse_modal_submission(view))
    supported = _supported_efforts(current.runtime_adapter, current.model)

    viewer = _resolve_home_user(integration, (payload.get("user") or {}).get("id", ""))
    updated_view = render_edit_modal(current=current, supported_efforts=supported, viewer=viewer)

    slack = SlackIntegration(integration)
    try:
        slack.client.views_update(view_id=view.get("id"), hash=view.get("hash"), view=updated_view)
    except Exception:
        logger.exception("slack_app_home_modal_update_failed")
    return HttpResponse(status=200)


def _drop_invalidated_selections(
    runtime_adapter: str | None,
    model: str | None,
    reasoning_effort: str | None,
) -> AIPreferences:
    """Keep only the parts of an in-flight selection the current runtime still allows.

    Switching runtime orphans the model picked under the old one, and that orphans the
    effort. The scoped block ids stop Slack handing those back on the next interaction;
    this stops the view we render from the same payload showing them in the meantime.
    """
    if model and runtime_adapter_for(model) != runtime_adapter:
        model = None
    if reasoning_effort and reasoning_effort not in (_supported_efforts(runtime_adapter, model) or ()):
        reasoning_effort = None
    return AIPreferences(runtime_adapter=runtime_adapter, model=model, reasoning_effort=reasoning_effort)


def _supported_efforts(runtime_adapter: str | None, model: str | None) -> list[str] | None:
    if not runtime_adapter or not model:
        return None
    from products.tasks.backend.facade.run_config import get_supported_reasoning_efforts

    return [e.value for e in get_supported_reasoning_efforts(runtime_adapter, model)] or None


def _routed_project_integration(
    integration: WorkspaceIntegration, slack_user_id: str, *, accessible: Sequence[WorkspaceIntegration] | None = None
) -> WorkspaceIntegration | None:
    """The integration of the project this viewer's mentions currently route to,
    restricted to projects the viewer can access. None when they can reach none.
    Pass `accessible` when the caller already resolved it, to skip the repeat
    permissions build."""
    if accessible is None:
        accessible = _accessible_integrations(integration, slack_user_id)
    try:
        return resolve_from_candidates(
            accessible,
            slack_team_id=integration.integration_id,
            slack_user_id=slack_user_id,
        ).resolved_or_first()
    except Exception:
        logger.exception("slack_app_home_routed_project_resolution_failed", slack_user_id=slack_user_id)
        return None


def _personal_preference_target(
    integration: WorkspaceIntegration, slack_user_id: str
) -> tuple[User, WorkspaceIntegration]:
    """The PostHog user behind this viewer and the project whose central config
    they edit — the one their mentions route to, restricted to this user's own
    access via `resolve_from_candidates(user=...)`.

    Fail-closed on purpose: the result picks the tenant for a team-scoped
    write, so an unmapped viewer, an unauthorized workspace, or an ambiguous
    route each raise a `ValidationError` naming the next step instead of
    falling back to an arbitrary project.
    """
    user = _resolve_home_user(integration, slack_user_id)
    if user is None:
        raise ValidationError(
            "Link your PostHog account first. You can do that from the Linked accounts card on the Home tab."
        )
    result = resolve_from_candidates(
        _workspace_integrations(integration.integration_id),
        slack_team_id=integration.integration_id,
        slack_user_id=slack_user_id,
        user=user,
    )
    target = result.integration
    if target is None and len(result.candidates) == 1:
        target = result.candidates[0]
    if target is None:
        raise ValidationError(
            "Pick a default project first. You can do that from the Project routing card on the Home tab."
        )
    return user, target


def _apply_personal_preferences(
    integration: WorkspaceIntegration,
    slack_user_id: str,
    *,
    runtime_adapter: str | None,
    model: str | None,
    reasoning_effort: str | None,
) -> None:
    """Persist the modal's triple as the viewer's central tasks preference.

    The central per-(user, project) config — the same store the web composer,
    PostHog Desktop, and the MCP config tools edit — is the only place a model
    preference lives.

    Raises `ValidationError` when the viewer has no authorized target project
    (see `_personal_preference_target`) or picks a model their account is not
    entitled to — storing it would only produce runs the resolver skips.
    """
    from products.tasks.backend.facade import (  # noqa: PLC0415 — keep tasks deps off the slack_app import path
        ai_run_defaults,
    )
    from products.tasks.backend.facade.run_config import (  # noqa: PLC0415 — keep tasks deps off the slack_app import path
        get_model_access_error,
    )

    user, target = _personal_preference_target(integration, slack_user_id)

    access_error = get_model_access_error(model, distinct_id=user.distinct_id)
    if access_error is not None:
        raise ValidationError(access_error)

    ai_run_defaults.update_user_ai_run_preferences(
        target.team_id,
        user.id,
        runtime_adapter=runtime_adapter,
        model=model,
        reasoning_effort=reasoning_effort,
    )


def set_personal_model(integration: WorkspaceIntegration, slack_user_id: str, model: str) -> None:
    """Raises ``ValidationError`` with a message for the person, like the Home tab editor."""
    _apply_personal_preferences(
        integration,
        slack_user_id,
        runtime_adapter=runtime_adapter_for(model),
        model=model,
        reasoning_effort=None,
    )


def offered_personal_models(integration: WorkspaceIntegration, slack_user_id: str) -> tuple[ModelChoice, ...]:
    return _offered_to(_resolve_home_user(integration, slack_user_id))


def has_personal_model(integration: WorkspaceIntegration, slack_user_id: str) -> bool:
    return _stored_personal_preferences(integration, slack_user_id) != AIPreferences()


def _reset_personal_preferences(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    """Clear the viewer's central per-(user, project) preference, which resets
    them to the project default. The reset button only renders for viewers with
    such a preference, so an unmapped viewer is a no-op here."""
    from products.tasks.backend.facade import (  # noqa: PLC0415 — keep tasks deps off the slack_app import path
        ai_run_defaults,
    )

    try:
        user, target = _personal_preference_target(integration, slack_user_id)
    except ValidationError:
        # Nothing central to clear for this viewer.
        return
    ai_run_defaults.update_user_ai_run_preferences(
        target.team_id,
        user.id,
        runtime_adapter=None,
        model=None,
        reasoning_effort=None,
    )


def _picked_untagged_mode(action: dict) -> UntaggedFollowupMode | None:
    """The mode a picker click carries. An unrecognised value is ignored rather than stored."""

    picked = (action.get("selected_option") or {}).get("value")
    return UntaggedFollowupMode(picked) if picked in UntaggedFollowupMode.values else None


def _clear_project_personal(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    """Clear the personal routing override; drop the row once it holds nothing else."""

    row = SlackSettings.objects.filter(
        slack_workspace_id=integration.integration_id,
        slack_user_id=slack_user_id,
    ).first()
    if row is None:
        return
    if (
        not row.untagged_followup_mode
        and not row.untagged_question_mode
        and not row.auto_model_choice
        and not row.thread_join_mode
    ):
        row.delete()
        return
    row.default_integration = None
    row.save(update_fields=["default_integration", "updated_at"])


@dataclass(frozen=True)
class _HomeRender:
    """One viewer's rendered Home tab, plus the card states the callers log
    and report analytics on."""

    view: dict
    tasks_state: TasksState
    account_state: AccountState
    has_project_access: bool


def _build_home_view(
    slack: SlackIntegration,
    integration: WorkspaceIntegration,
    slack_user_id: str,
    *,
    view_state: HomeViewState | None = None,
) -> _HomeRender:
    """Resolve every card's state for this viewer and render the Home tab payload.

    Shared by the first publish and every interaction republish. `view_state`
    carries the controls a click resolved to; its defaults match the resolvers'
    own, so the first publish can omit it.
    """
    view_state = view_state or HomeViewState()
    is_admin = _is_admin(slack, integration, slack_user_id)
    accessible = _accessible_integrations(integration, slack_user_id)
    account_state = _resolve_account_state(integration, slack_user_id)
    github_state = _resolve_github_state(integration, slack_user_id)
    project_state = _resolve_project_state(integration, slack_user_id, accessible=accessible)
    tasks_state = _resolve_tasks_state(
        integration,
        slack_user_id,
        accessible=accessible,
        selected_repo=view_state.selected_repo,
        selected_status=view_state.selected_status,
        page=view_state.tasks_page,
    )
    home_user = _resolve_home_user(integration, slack_user_id)
    own_plan = _resolve_own_plan_state(integration, slack_user_id, home_user, accessible=accessible)
    stats_state = _resolve_stats_state(
        integration,
        accessible=accessible,
        is_admin=is_admin,
        window_days=view_state.stats_window_days,
        force_refresh=view_state.stats_force_refresh,
    )
    view = render_home_view(
        is_admin=is_admin,
        run_defaults=_resolve_run_defaults_state(integration, slack_user_id, accessible=accessible),
        account_state=account_state,
        github_state=github_state,
        project_state=project_state,
        tasks_state=tasks_state,
        stats_state=stats_state,
        untagged_followup_mode=resolve_untagged_followup_mode(integration, slack_user_id),
        untagged_question_mode=resolve_untagged_question_mode(integration.integration_id, slack_user_id),
        channel_welcome_mode=resolve_channel_welcome_mode(integration.integration_id) if is_admin else None,
        auto_model_choice=(
            resolve_auto_model_choice(integration.integration_id, slack_user_id) if home_user is not None else None
        ),
        own_plan=own_plan,
        thread_join_mode=(resolve_thread_join_mode(integration, slack_user_id) if home_user is not None else None),
        feature_tips_enabled=get_state(integration.integration_id, slack_user_id).opted_out_at is None,
        daily_focus=(
            _resolve_daily_focus_state(integration, slack_user_id, home_user.distinct_id)
            if home_user is not None
            else None
        ),
        has_project_access=bool(accessible),
        # The same settings page the GitHub card deep-links to.
        account_settings_url=github_state.settings_url,
        interview_invite=invite_section(INVITE_MESSAGE, book_button(integration.id, "home")),
        web_settings_url=_web_settings_url(integration),
    )
    return _HomeRender(
        view=view,
        tasks_state=tasks_state,
        account_state=account_state,
        has_project_access=bool(accessible),
    )


def _republish_home(
    integration: WorkspaceIntegration,
    slack_user_id: str,
    *,
    view_state: HomeViewState | None = None,
) -> None:
    view_state = view_state or HomeViewState()
    slack = SlackIntegration(integration)
    render = _build_home_view(slack, integration, slack_user_id, view_state=view_state)
    try:
        slack.client.views_publish(user_id=slack_user_id, view=render.view)
    except Exception:
        logger.exception("slack_app_home_republish_failed")
        return
    # Carries the controls the click resolved to, so a report of "the filter does
    # nothing" can be told apart from a click that never reached us at all.
    logger.info(
        "slack_app_home_republished",
        slack_user_id=slack_user_id,
        slack_team_id=integration.integration_id,
        slack_app_home_tasks_page=render.tasks_state.page,
        slack_app_home_tasks_total_pages=render.tasks_state.total_pages,
        slack_app_home_tasks_shown=len(render.tasks_state.items),
        slack_app_home_selected_repo=view_state.selected_repo,
        slack_app_home_selected_status=view_state.selected_status,
        slack_app_home_stats_window_days=view_state.stats_window_days,
    )


_TASKS_PAGE_SIZE = 10
_TASKS_MAX_TOTAL = 100
# Tasks fall off the Home tab once their Slack thread has been quiet for two
# weeks. Keeps the list tight and avoids dragging in stale work that the user
# already moved past in the PostHog UI.
_TASKS_RECENT_WINDOW = timedelta(days=14)


def _resolve_tasks_state(
    integration: WorkspaceIntegration,
    slack_user_id: str,
    *,
    accessible: Sequence[WorkspaceIntegration],
    selected_repo: str | None = None,
    selected_status: str | None = None,
    page: int = 0,
) -> TasksState:
    """List tasks the calling Slack user started via @PostHog mentions.

    Scoped to teams the user can access in the workspace. The `Task` ORM
    query lives here rather than behind a new facade method because the
    slack-specific authorization model (mentioning_slack_user_id +
    accessible-team scoping) does not generalise.
    """

    from django.utils import timezone as django_timezone

    from products.slack_app.backend.models import SlackThreadTaskMapping
    from products.slack_app.backend.services.slack_messages import viewer_has_code_access
    from products.tasks.backend.facade import api as tasks_facade

    slack_team_id = integration.integration_id
    # `-updated_at` advances on each thread reply, so "latest activity"
    # surfaces first. We don't expose a sort control today.
    recent_cutoff = django_timezone.now() - _TASKS_RECENT_WINDOW
    mappings = list(
        SlackThreadTaskMapping.objects.filter(
            slack_workspace_id=slack_team_id,
            mentioning_slack_user_id=slack_user_id,
            updated_at__gte=recent_cutoff,
        )
        .order_by("-updated_at")
        .values("task_id", "team_id", "channel", "thread_ts", "updated_at")[:_TASKS_MAX_TOTAL]
    )
    if not mappings:
        return TasksState()

    accessible_team_ids = {c.team_id for c in accessible}
    if not accessible_team_ids:
        return TasksState()

    task_ids_ordered = [m["task_id"] for m in mappings]
    tasks = tasks_facade.get_tasks_by_ids(task_ids_ordered, accessible_team_ids)
    if not tasks:
        return TasksState()

    runs_by_task = tasks_facade.get_latest_run_by_task([t.id for t in tasks])
    pr_urls_by_task = tasks_facade.get_latest_pr_url_by_task([t.id for t in tasks])
    tasks_by_id = {str(t.id): t for t in tasks}
    mapping_by_task = {str(m["task_id"]): m for m in mappings}

    site_url = (settings.SITE_URL or "").rstrip("/")
    # Only the desktop link answers to the viewer, the same check the reply footer's
    # desktop link uses. It goes through the `/code/task` web bridge, which opens the app
    # when installed and offers a download when not. The web link is always shown — the
    # task page enforces access itself.
    can_open_desktop_links = viewer_has_code_access(integration, slack_user_id)
    now = django_timezone.now()
    all_items: list[TaskItem] = []
    repos_seen: list[str] = []
    seen_repo_set: set[str] = set()
    for task_id in task_ids_ordered:
        t = tasks_by_id.get(str(task_id))
        if t is None:
            continue
        run = runs_by_task.get(str(t.id))
        mapping: Mapping[str, Any] = mapping_by_task.get(str(t.id), {})
        posthog_url = f"{site_url}/project/{t.team_id}/tasks/{t.id}"
        desktop_url = f"{site_url}/code/task/{t.id}" if can_open_desktop_links else None
        all_items.append(
            TaskItem(
                title=t.title,
                posthog_url=posthog_url,
                desktop_url=desktop_url,
                status=run.status if run else None,
                repository=t.repository,
                pr_url=pr_urls_by_task.get(str(t.id)),
                thread_url=_slack_thread_permalink(mapping.get("channel", ""), mapping.get("thread_ts", "")),
                updated_at_label=_format_relative(mapping.get("updated_at"), now=now),
                error_message=run.error_message if run else None,
            )
        )
        if t.repository and t.repository not in seen_repo_set:
            repos_seen.append(t.repository)
            seen_repo_set.add(t.repository)

    # `selected_*` is None when the user has never picked, and `TASKS_FILTER_ALL`
    # when they explicitly reset back to "All …". Either is a no-op filter.
    effective_repo = selected_repo if selected_repo and selected_repo != TASKS_FILTER_ALL else None
    effective_status = selected_status if selected_status and selected_status != TASKS_FILTER_ALL else None
    filtered = [
        item
        for item in all_items
        if (effective_repo is None or item.repository == effective_repo)
        and (effective_status is None or item.status == effective_status)
    ]

    total_filtered = len(filtered)
    total_pages = max(1, (total_filtered + _TASKS_PAGE_SIZE - 1) // _TASKS_PAGE_SIZE) if total_filtered else 0
    safe_page = max(0, min(page, total_pages - 1)) if total_pages else 0
    start = safe_page * _TASKS_PAGE_SIZE
    end = start + _TASKS_PAGE_SIZE
    page_items = filtered[start:end]

    return TasksState(
        items=tuple(page_items),
        available_repos=tuple(repos_seen),
        selected_repo=selected_repo,
        selected_status=selected_status,
        has_any_tasks=True,
        page=safe_page,
        total_pages=total_pages,
        total_filtered=total_filtered,
        refreshed_at_epoch=int(now.timestamp()),
    )


def _slack_thread_permalink(channel: str, thread_ts: str) -> str | None:
    """Build the Slack web URL for a thread root.

    Format is the canonical `https://slack.com/archives/{channel}/p{ts_no_dot}`
    Slack rewrites server-side to land the viewer in the right workspace.
    """
    if not channel or not thread_ts:
        return None
    return f"https://slack.com/archives/{channel}/p{thread_ts.replace('.', '')}"


def _format_relative(when: datetime | None, *, now: datetime) -> str:
    """Render a `datetime` as a compact relative label (`5m ago`, `Jun 20`).

    `when` is None-tolerant so a missing mapping field never crashes the
    Home tab; the column just shows an em-dash via the table's empty fallback.
    """
    if when is None:
        return ""
    delta = now - when
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    if seconds < 7 * 86400:
        return f"{seconds // 86400}d ago"
    return when.strftime("%b %d")


def _resolve_run_defaults_state(
    integration: WorkspaceIntegration, slack_user_id: str, *, accessible: Sequence[WorkspaceIntegration]
) -> RunDefaultsState:
    """The PostHog default this person's Slack runs fall back to, plus where to change it.

    Resolves the viewer through the same cascade the run path uses (`_resolve_home_user`),
    so an unlinked but email-matched identity reflects its own personal default rather than
    dropping to the project rung, matching the model a mention of theirs would actually run.

    Routed and access-filtered like a run, too: the card reads the default for the
    project this person's mentions would actually launch in — their saved project
    default, else the workspace's, else the oldest install, all within `accessible`.
    Reading `integration.team_id` directly both exposed a project the viewer may not
    reach and described a default their runs would not use.
    """
    from products.tasks.backend.facade import (  # noqa: PLC0415 — keep tasks deps off the slack_app import path
        ai_run_defaults,
    )

    target = _routed_project_integration(integration, slack_user_id, accessible=accessible)
    if target is None:
        # No reachable project: nothing to describe and no settings page to offer.
        return RunDefaultsState()

    site_url = (settings.SITE_URL or "").rstrip("/")
    settings_url = f"{site_url}/project/{target.team_id}/settings/environment-task-agents" if site_url else None

    try:
        home_user = _resolve_home_user(integration, slack_user_id)
        resolved = ai_run_defaults.resolve_ai_run_defaults(target.team_id, home_user.id if home_user else None)
    except Exception:
        # The card is informational; a lookup failure must not cost the whole Home tab.
        logger.exception("slack_app_home_run_defaults_resolution_failed", slack_user_id=slack_user_id)
        return RunDefaultsState(settings_url=settings_url)

    if resolved.runtime != ai_run_defaults.ACP:
        return RunDefaultsState(settings_url=settings_url)

    return RunDefaultsState(
        model=resolved.model,
        reasoning_effort=resolved.reasoning_effort,
        runtime_adapter=resolved.runtime_adapter,
        source=resolved.source,
        settings_url=settings_url,
    )


def _resolve_own_plan_state(
    integration: WorkspaceIntegration,
    slack_user_id: str,
    home_user: User | None,
    *,
    accessible: Sequence[WorkspaceIntegration],
) -> OwnPlanState | None:
    """The ChatGPT plan card for this viewer, or `None` when the card is not offered."""
    from products.slack_app.backend.services.slack_messages import ai_subscriptions_url  # noqa: PLC0415
    from products.tasks.backend.facade import api as tasks_facade  # noqa: PLC0415

    if home_user is None:
        return None
    try:
        target = _routed_project_integration(integration, slack_user_id, accessible=accessible)
        if target is None or not is_slack_app_byos_enabled(target, home_user.distinct_id):
            return None
        return OwnPlanState(
            connected=tasks_facade.can_bill_plan_unattended(home_user, "codex"),
            settings_url=ai_subscriptions_url(target.team_id),
        )
    except Exception:
        # The card is optional; a lookup failure must not cost the whole Home tab.
        logger.exception("slack_app_home_own_plan_resolution_failed", slack_user_id=slack_user_id)
        return None


def _auto_model_choice_offered(integration: WorkspaceIntegration, slack_user_id: str) -> bool:
    return _resolve_home_user(integration, slack_user_id) is not None


def linked_posthog_user(integration: WorkspaceIntegration, slack_user_id: str) -> User | None:
    """The PostHog user this Slack user linked, the check behind "Connected as" on the Home tab."""
    slack_team_id = integration.integration_id
    return find_linked_posthog_user(
        slack_user_id=slack_user_id,
        slack_team_id=slack_team_id,
        candidate_org_ids=_workspace_org_ids(slack_team_id),
    )


def _resolve_account_state(integration: WorkspaceIntegration, slack_user_id: str) -> AccountState:
    slack_team_id = integration.integration_id
    if not is_slack_app_oauth_enabled(integration):
        return AccountState(enabled=False)

    linked_user = linked_posthog_user(integration, slack_user_id)
    if linked_user is not None:
        token = linked_user_token(slack_user_id=slack_user_id, slack_team_id=slack_team_id)
        needs_relink = token is not None and "search:read.public" not in token.scopes
        relink_url = _invite_url(integration, slack_user_id) if needs_relink else None
        return AccountState(enabled=True, linked_email=linked_user.email, relink_url=relink_url)
    return AccountState(enabled=True, linked_email=None, link_url=_invite_url(integration, slack_user_id))


def _invite_url(integration: WorkspaceIntegration, slack_user_id: str) -> str | None:
    slack_team_id = integration.integration_id
    try:
        return build_invite_url(
            slack_user_id=slack_user_id,
            slack_team_id=slack_team_id,
            posthog_team_id=integration.team_id,
            channel=None,
            thread_ts=None,
        )
    except Exception:
        logger.exception(
            "slack_app_home_build_invite_url_failed",
            slack_user_id=slack_user_id,
            slack_team_id=slack_team_id,
        )
        return None


@dataclass(frozen=True)
class DailyFocusHomeState:
    enabled: bool
    at: time
    # Empty until the person's Slack profile is cached with a timezone.
    zone: str
    # Set when the controls are replaced by a prompt to link again, because the link cannot read messages.
    relink_url: str | None = None
    can_rerun: bool = False


def _resolve_daily_focus_state(
    integration: WorkspaceIntegration, slack_user_id: str, distinct_id: str | None = None
) -> DailyFocusHomeState | None:
    """None when the daily work focus cannot run for the person. Reads the cached timezone, so the Home render makes
    no Slack call."""
    access = daily_focus_access(integration, slack_user_id)
    if access is DailyFocusAccess.NONE:
        return None
    daily = resolve_daily_focus(integration.integration_id, slack_user_id)
    if access is DailyFocusAccess.RELINK:
        return DailyFocusHomeState(
            enabled=False, at=daily.at, zone="", relink_url=_invite_url(integration, slack_user_id)
        )
    zone = cached_zone(integration.id, slack_user_id)
    return DailyFocusHomeState(
        enabled=bool(daily.enabled),
        at=daily.at,
        zone=zone.key if zone else "",
        can_rerun=bool(daily.enabled) and is_slack_app_daily_focus_debug_rerun_enabled(integration, distinct_id),
    )


def _rerun_daily_focus(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    # A stale view can still carry the button, so the flag is checked again on the click.
    home_user = _resolve_home_user(integration, slack_user_id)
    if home_user is None or not is_slack_app_daily_focus_debug_rerun_enabled(integration, home_user.distinct_id):
        return
    # Deferred, because the onboarding modules import this one.
    from products.slack_app.backend.logic.onboarding.work_focus import rerun_daily_focus  # noqa: PLC0415

    outcome = rerun_daily_focus(integration, slack_user_id)
    logger.info("slack_app_daily_focus_rerun", slack_user_id=slack_user_id, outcome=outcome)


def _resolve_home_user(integration: WorkspaceIntegration, slack_user_id: str) -> User | None:
    """Identify the PostHog user behind this Slack identity.

    Mirrors the event-path cascade in `resolve_posthog_user_from_event`: the
    OAuth link wins, otherwise we match the cached Slack profile email against
    members of the organizations connected to this workspace. Deactivated
    users count as no match on both paths, so an offboarded account can't be
    reached through a Slack identity that still maps to it. Reading the
    profile cache instead of calling `users.info` keeps the Home render free
    of a Slack API roundtrip.
    """
    slack_team_id = integration.integration_id
    candidate_org_ids = _workspace_org_ids(slack_team_id)
    if not candidate_org_ids:
        return None

    if is_slack_app_oauth_enabled(integration):
        linked_user = find_linked_posthog_user(
            slack_user_id=slack_user_id,
            slack_team_id=slack_team_id,
            candidate_org_ids=candidate_org_ids,
        )
        if linked_user is not None:
            return linked_user

    return find_member_by_cached_slack_email(
        slack_team_id=slack_team_id, slack_user_id=slack_user_id, candidate_org_ids=candidate_org_ids
    )


def _analytics_home_user(integration: WorkspaceIntegration, slack_user_id: str) -> User | None:
    # Attribution is best-effort, so a failed lookup must not cost the reader the publish or the click.
    try:
        return _resolve_home_user(integration, slack_user_id)
    except Exception:
        logger.warning("slack_app_home_analytics_user_unresolved", exc_info=True)
        return None


def _resolve_github_state(integration: WorkspaceIntegration, slack_user_id: str) -> GitHubState:
    """List the personal GitHub installations of the user opening the Home tab.

    Usability comes from the tasks facade, the same judgment
    `should_block_task_for_missing_user_github` gates on, so the card and the
    task flow never disagree about whether a connection works.

    Connecting GitHub needs an authenticated PostHog session, so the button
    deep-links to Personal integrations settings — the same target the
    in-thread "Connect GitHub" prompt uses.
    """
    from products.slack_app.backend.services.slack_messages import personal_integrations_url
    from products.tasks.backend.facade import api as tasks_facade

    settings_url = personal_integrations_url(integration.team_id)
    try:
        user = _resolve_home_user(integration, slack_user_id)
        if user is None:
            return GitHubState(user_resolved=False, settings_url=settings_url)
        rows = UserIntegration.objects.filter(
            user=user,
            kind=UserIntegration.IntegrationKind.GITHUB,
        ).order_by("created_at")
        accounts = tuple(_github_account_from_row(row) for row in rows)
        credentials_usable = bool(accounts) and tasks_facade.user_has_usable_personal_github(user.id)
    except Exception:
        logger.exception(
            "slack_app_home_resolve_github_state_failed",
            slack_user_id=slack_user_id,
            integration_id=integration.id,
        )
        return GitHubState(user_resolved=False, settings_url=settings_url)
    return GitHubState(
        user_resolved=True,
        accounts=accounts,
        credentials_usable=credentials_usable,
        settings_url=settings_url,
    )


def _github_account_from_row(row: UserIntegration) -> GitHubAccount:
    config = row.config or {}
    github_user = config.get("github_user")
    account = config.get("account")
    return GitHubAccount(
        installation_id=row.integration_id,
        login=github_user.get("login") if isinstance(github_user, dict) else None,
        account_name=account.get("name") if isinstance(account, dict) else None,
    )


def _workspace_integrations(slack_team_id: str) -> list[WorkspaceIntegration]:
    """Every PostHog project this Slack workspace is connected to."""
    return workspace_integrations(slack_team_id)


def _accessible_integrations(integration: WorkspaceIntegration, slack_user_id: str) -> list[WorkspaceIntegration]:
    """The workspace's projects this Slack user can actually reach in PostHog.

    Resolved once per publish and handed to every card: it costs a `UserPermissions`
    build plus three queries, and all three cards want the same answer. It is also the
    authorization boundary for the whole tab, so it should have exactly one definition.
    """
    # Deliberately not health-filtered, unlike the mention path. There, dropping an
    # install with a dead token lets resolution fall through to the next candidate; here
    # it would blank the whole tab whenever `auth.test` is unreachable, since every card
    # hangs off this list.
    return _filter_accessible_integrations(
        integration, slack_user_id, _workspace_integrations(integration.integration_id)
    )


def _resolve_stats_state(
    integration: WorkspaceIntegration,
    *,
    accessible: Sequence[WorkspaceIntegration],
    is_admin: bool,
    window_days: int = DEFAULT_STATS_WINDOW_DAYS,
    force_refresh: bool = False,
) -> StatsState | None:
    """Workspace activity aggregates, or None when the card shouldn't render at all.

    Admin-only: every other card on the tab renders for any viewer.

    Scoped to the projects this admin can already reach: being a Slack workspace admin
    says nothing about PostHog org membership, so the card must never widen what its
    viewer could otherwise see.
    """
    if not is_admin:
        return None

    accessible_team_ids = {c.team_id for c in accessible}
    if not accessible_team_ids:
        return None

    try:
        return build_stats_state(
            slack_workspace_id=integration.integration_id,
            accessible_team_ids=accessible_team_ids,
            window_days=window_days,
            force_refresh=force_refresh,
        )
    except Exception:
        # The card is supplementary — a failed aggregate shouldn't cost the user their
        # settings and task list too.
        logger.exception("slack_app_home_stats_resolve_failed", integration_id=integration.id)
        return None


def _candidate_team_id(integration_id: int, candidates: Sequence[WorkspaceIntegration]) -> int | None:
    return next((c.team_id for c in candidates if c.id == integration_id), None)


def _resolve_project_state(
    integration: WorkspaceIntegration, slack_user_id: str, *, accessible: Sequence[WorkspaceIntegration]
) -> ProjectState:
    candidates = _workspace_integrations(integration.integration_id)
    if not candidates:
        return ProjectState()

    user_row = SlackSettings.objects.filter(
        slack_workspace_id=integration.integration_id,
        slack_user_id=slack_user_id,
    ).first()
    workspace_row = SlackSettings.objects.filter(
        slack_workspace_id=integration.integration_id,
        slack_user_id__isnull=True,
    ).first()

    def project_label(c: WorkspaceIntegration) -> str:
        return f"{c.team.organization.name} · {c.team.name}"

    # Look up the workspace default's label against the full candidate list,
    # not `accessible`, so a default pointing at an inaccessible project still
    # surfaces in the UI.
    workspace_team_id = (
        _candidate_team_id(workspace_row.default_integration_id, candidates)
        if workspace_row and workspace_row.default_integration_id
        else None
    )
    workspace_team_label: str | None = None
    if workspace_team_id is not None:
        workspace_team_label = next((project_label(c) for c in candidates if c.team_id == workspace_team_id), None)

    return ProjectState(
        candidates=tuple(ProjectChoice(team_id=c.team_id, label=project_label(c)) for c in accessible),
        personal_team_id=(
            _candidate_team_id(user_row.default_integration_id, candidates)
            if user_row and user_row.default_integration_id
            else None
        ),
        workspace_team_id=workspace_team_id,
        workspace_team_label=workspace_team_label,
    )


def _filter_accessible_integrations(
    integration: WorkspaceIntegration, slack_user_id: str, candidates: Sequence[WorkspaceIntegration]
) -> list[WorkspaceIntegration]:
    """The candidates this Slack identity can reach.

    `views.publish` answers whoever opens the tab, including a Slack Connect guest with no
    PostHog account, so a viewer this cannot resolve must reach no project at all.

    `_apply_project_pick` gates on this too, so an unidentified viewer also cannot save a
    default for any team in the workspace.
    """
    user = _resolve_home_user(integration, slack_user_id)
    if user is None:
        return []
    permissions = UserPermissions(user=user)
    return [c for c in candidates if permissions.team(c.team).effective_membership_level is not None]


def _apply_project_pick(
    integration: WorkspaceIntegration,
    *,
    actor_slack_user_id: str,
    action: dict,
    scope: Literal["personal", "workspace"],
) -> None:
    """Point a default at the picked project, for the clicker or for the whole workspace.

    `scope` chooses whose default moves; the clicker is who both scopes are
    authorized against.
    """
    selected = (action.get("selected_option") or {}).get("value")
    if not selected:
        return
    try:
        team_id = int(selected)
    except (TypeError, ValueError):
        return
    target = get_team_workspace_integration(team_id, integration.integration_id)
    if target is None:
        return
    # The renderer hides options the clicker can't reach, but a hand-crafted
    # block_actions — or one replayed from a view Slack published before access was
    # removed — can still carry any team id in the workspace.
    if not _filter_accessible_integrations(integration, actor_slack_user_id, [target]):
        return
    SlackSettings.objects.update_or_create(
        slack_workspace_id=integration.integration_id,
        slack_user_id=actor_slack_user_id if scope == "personal" else None,
        defaults={"default_integration_id": target.id},
    )
    logger.info(
        "slack_app_home_project_default_set",
        slack_workspace_id=integration.integration_id,
        slack_user_id=actor_slack_user_id,
        scope=scope,
        team_id=team_id,
    )


# One Slack identity can hold several PostHog links in a multi-organization workspace. Bounded, so a slow Slack
# cannot pile up threads across clicks.
_REVOKE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="slack-unlink-revoke")
REVOKE_BUDGET_SECONDS = 2.0


def _unlink_user_account(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    # Scope across every org connected to this Slack workspace, not just the
    # one for the integration the click happened to land on — for multi-org
    # workspaces, the linked row may live in any of them.
    slack_team_id = integration.integration_id
    candidate_user_ids = set(
        OrganizationMembership.objects.filter(
            organization_id__in=_workspace_org_ids(slack_team_id),
        ).values_list("user_id", flat=True)
    )
    if not candidate_user_ids:
        return
    links = list(
        UserIntegration.objects.filter(
            kind=UserIntegration.IntegrationKind.SLACK,
            integration_id=slack_user_id,
            config__slack_team_id=slack_team_id,
            user_id__in=candidate_user_ids,
        )
    )
    if not links:
        return
    # Slack allows three seconds for the click, so the revokes run together under one budget. A revoke that Slack
    # does not answer in time finishes in its thread; the rows go either way.
    pending = [_REVOKE_EXECUTOR.submit(revoke_slack_user_token, link) for link in links]
    UserIntegration.objects.filter(id__in=[link.id for link in links]).delete()
    concurrent.futures.wait(pending, timeout=REVOKE_BUDGET_SECONDS)


def _workspace_org_ids(slack_team_id: str) -> set:
    return {row.team.organization_id for row in workspace_integrations(slack_team_id)}


def _modal_error_response(message: str) -> JsonResponse:
    """Slack-format response: keep the modal open and surface an error.

    Slack expects `response_action=errors` with a `block_id`-keyed errors map.
    We attach the error to the runtime block so it's visible without scrolling.
    """

    return JsonResponse(
        {
            "response_action": "errors",
            "errors": {MODAL_BLOCK_RUNTIME_ADAPTER: message[:200]},
        }
    )


def _first_validation_message(exc: Exception) -> str:
    messages = getattr(exc, "messages", None)
    if messages:
        return messages[0]
    return "Settings could not be saved."


def _post_ephemeral_admin_only(slack: SlackIntegration, payload: dict) -> None:
    """Tell a non-admin that workspace edits are gated.

    The Home tab Edit button is already rendered admin-only, so reaching this
    path means the user came in via a stale view or a hand-crafted payload.
    App Home block_actions payloads carry no `channel`/`container.channel_id`
    (the Home tab isn't channel-bound), so fall back to a direct message to
    the user — `chat_postMessage(channel=<user id>)` opens the IM if it does
    not already exist.
    """
    slack_user_id = (payload.get("user") or {}).get("id", "")
    if not slack_user_id:
        return
    text = "Only Slack workspace admins can change PostHog workspace settings."
    channel = (payload.get("channel") or {}).get("id") or (payload.get("container") or {}).get("channel_id")
    try:
        if channel:
            slack.client.chat_postEphemeral(channel=channel, user=slack_user_id, text=text)
        else:
            slack.client.chat_postMessage(channel=slack_user_id, text=text)
    except Exception:
        logger.warning("slack_app_home_admin_only_notice_failed")
