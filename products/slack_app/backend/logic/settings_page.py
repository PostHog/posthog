"""The Slack app settings page in PostHog: personal reactions, workspace settings and channel settings.

Who may change what:
- Personal settings: the person, for the Slack user they linked in this workspace.
- Workspace settings: the person who last connected Slack, a Slack admin or owner they linked, or a project admin.
- Channel settings: anyone who can open the project. The question mode overrides each person's own choice, so only
  people who are a project admin, or who connected Slack, in every project of the organization in this workspace can
  change it. On a channel with a mode that answers, the same people change the task instructions, because the
  classifier reads them to decide which messages to pick up.
"""

import re
from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import Q

from posthog.models import User
from posthog.models.user_integration import UserIntegration

from products.slack_app.backend.analytics import SettingScope, capture_setting_changed
from products.slack_app.backend.facade.enums import SlackChannelQuestionMode, SlackReplyDefault
from products.slack_app.backend.facade.types import (
    UNSET,
    ProjectOption,
    SlackAppSettings,
    SlackChannelSettings,
    SlackPersonalSettings,
    SlackPersonalSettingsChange,
    SlackReactionChoice,
    SlackRepositoryOptions,
    SlackSettingsInvalid,
    SlackWorkspaceDefaultsChange,
    SlackWorkspaceSettings,
    WorkspaceSettingsError,
)
from products.slack_app.backend.feature_flags import is_slack_app_byos_enabled, is_slack_app_emojis_settings_enabled
from products.slack_app.backend.logic.feature_tips.state import parse_state, set_tips_enabled
from products.slack_app.backend.logic.workspace_setup import is_installer_or_project_admin, is_linked_slack_admin
from products.slack_app.backend.models import (
    ChannelWelcomeMode,
    ChatGPTAppsMode,
    SlackChannel,
    SlackChannelSettings as SlackChannelSettingsRow,
    SlackSettings as SlackSettingsRow,
    ThreadJoinMode,
    UntaggedFollowupMode,
)
from products.slack_app.backend.services.integration_references import read_integration_id, store_integration_id
from products.slack_app.backend.services.integration_resolver import accessible_candidates
from products.slack_app.backend.services.reaction_settings import (
    ReactionSettings,
    is_emoji_name,
    normalize_emoji_name,
    parse_reactions,
    resolve_reactions,
    save_reactions,
    with_every_kind,
)
from products.slack_app.backend.services.slack_settings import (
    mode_from_stored,
    resolve_external_channels_enabled,
    set_auto_model_choice,
    set_channel_welcome_mode,
    set_chatgpt_apps_mode,
    set_external_channels_enabled,
    set_personal_default_integration,
    set_thread_join_mode,
    set_untagged_followup_mode,
    set_untagged_question_mode,
    set_workspace_default_integration,
)
from products.slack_app.backend.services.slack_user_oauth import linked_slack_user_id
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration, workspace_integrations

# Slack channel IDs: C for public, G for private and older shared channels.
SLACK_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{2,30}$")
REPOSITORY = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
# Every Slack message reads the channel rows, and the settings page lists them all on one page.
MAX_CHANNEL_SETTINGS = 200


def _workspace_id(integration: WorkspaceIntegration) -> str:
    return integration.integration_id or ""


def clean_reactions(reactions: ReactionSettings) -> ReactionSettings:
    """Normalize emoji names. Raises ``SlackSettingsInvalid`` for a name Slack would refuse."""
    cleaned: ReactionSettings = {}
    for kind, choice in reactions.items():
        emoji = normalize_emoji_name(choice.emoji) if choice.emoji is not None else None
        if emoji is not None and not is_emoji_name(emoji):
            raise SlackSettingsInvalid(f"{choice.emoji} is not a Slack emoji name.")
        cleaned[kind] = SlackReactionChoice(emoji=emoji, enabled=choice.enabled)
    return cleaned


def _can_change_workspace_row(integration: WorkspaceIntegration, user: User) -> bool:
    """The workspace settings live on one row for the Slack workspace, which several organizations can connect to.

    So the person needs the install's own permission in each of those organizations. Otherwise an admin of one
    organization could undo a restriction another organization chose. A Slack admin or owner counts only in the
    organizations where they can open a project, because Slack gives them no rights in PostHog.
    """
    candidates = workspace_integrations(_workspace_id(integration))
    if is_installer_or_project_admin(integration, user) and _allowed_in_every_organization(candidates, user):
        return True
    if not is_linked_slack_admin(integration, user):
        return False
    return _allowed_in_every_organization(candidates, user, open_projects=accessible_candidates(candidates, user=user))


def _allowed_in_every_organization(
    candidates: list[WorkspaceIntegration], user: User, *, open_projects: Iterable[WorkspaceIntegration] = ()
) -> bool:
    open_ids = {candidate.id for candidate in open_projects}
    allowed_by_organization: dict[UUID, bool] = {}
    for candidate in candidates:
        organization_id = candidate.team.organization_id
        if not allowed_by_organization.get(organization_id):
            allowed_by_organization[organization_id] = candidate.id in open_ids or is_installer_or_project_admin(
                candidate, user
            )
    return all(allowed_by_organization.values())


def _project_options(integration: WorkspaceIntegration, user: User) -> list[WorkspaceIntegration]:
    """Projects connected to this Slack workspace that the person can open."""
    return accessible_candidates(workspace_integrations(_workspace_id(integration)), user=user)


# The columns the settings page shows, read from the workspace row and the person's row in one query.
_SETTINGS_COLUMNS = (
    "slack_user_id",
    "reactions",
    "default_integration_id",
    "untagged_followup_mode",
    "untagged_question_mode",
    "thread_join_mode",
    "auto_model_choice",
    "feature_tips",
    "channel_welcome_mode",
    "chatgpt_apps_mode",
)


def _settings_rows(slack_workspace_id: str, slack_user_id: str | None) -> dict[str | None, dict[str, Any]]:
    """The stored workspace row and personal row, keyed by Slack user ID. The workspace row has the key None."""
    rows = Q(slack_user_id__isnull=True)
    if slack_user_id:
        rows |= Q(slack_user_id=slack_user_id)
    return {
        row["slack_user_id"]: row
        for row in SlackSettingsRow.objects.filter(rows, slack_workspace_id=slack_workspace_id).values(
            *_SETTINGS_COLUMNS
        )
    }


def _personal_settings(
    integration: WorkspaceIntegration,
    user: User,
    slack_user_id: str | None,
    workspace_reactions: ReactionSettings,
    personal_row: dict[str, Any],
    workspace_row: dict[str, Any],
    reactions_apply: bool,
) -> SlackPersonalSettings:
    """Resolves each value the way the Slack resolvers in `slack_settings` do, from rows read once."""
    personal_reactions = parse_reactions(personal_row.get("reactions"))

    def stored_reply_mode(setting: SlackReplyDefault) -> str | None:
        # A person who never picked gets the workspace default, as `_resolve_personal_mode` does.
        own = personal_row.get(setting.value)
        return own if own is not None else workspace_row.get(setting.value)

    def untagged_mode(setting: SlackReplyDefault) -> UntaggedFollowupMode:
        if not slack_user_id:
            return UntaggedFollowupMode.NEVER
        return mode_from_stored(
            stored_reply_mode(setting),
            UntaggedFollowupMode,
            unset=UntaggedFollowupMode.ASK,
            unknown=UntaggedFollowupMode.NEVER,
        )

    thread_join_mode = (
        mode_from_stored(
            stored_reply_mode(SlackReplyDefault.THREAD_JOIN_MODE),
            ThreadJoinMode,
            unset=ThreadJoinMode.ALLOW,
            unknown=ThreadJoinMode.NEVER,
        )
        if slack_user_id
        else ThreadJoinMode.ALLOW
    )
    return SlackPersonalSettings(
        slack_user_id=slack_user_id,
        reactions=with_every_kind(personal_reactions),
        effective_reactions=(
            resolve_reactions(workspace_reactions, personal_reactions) if reactions_apply else resolve_reactions({}, {})
        ),
        default_integration_id=personal_row.get("default_integration_id"),
        project_options=tuple(
            ProjectOption(
                integration_id=option.id,
                project_name=option.team.name,
                organization_name=option.team.organization.name,
            )
            for option in _project_options(integration, user)
        ),
        untagged_followup_mode=untagged_mode(SlackReplyDefault.UNTAGGED_FOLLOWUP_MODE).value,
        untagged_question_mode=untagged_mode(SlackReplyDefault.UNTAGGED_QUESTION_MODE).value,
        thread_join_mode=thread_join_mode.value,
        inherited_settings=tuple(setting for setting in SlackReplyDefault if personal_row.get(setting.value) is None),
        auto_model_choice=bool(personal_row.get("auto_model_choice")),
        feature_tips_enabled=parse_state(personal_row.get("feature_tips")).opted_out_at is None,
        chatgpt_apps_mode=(
            mode_from_stored(
                personal_row.get("chatgpt_apps_mode"),
                ChatGPTAppsMode,
                unset=ChatGPTAppsMode.OFF,
                unknown=ChatGPTAppsMode.OFF,
            ).value
            if slack_user_id and _chatgpt_plan_runs_slack_tasks(integration, user)
            else None
        ),
    )


def _chatgpt_plan_runs_slack_tasks(integration: WorkspaceIntegration, user: User) -> bool:
    from products.tasks.backend.facade import api as tasks_facade  # noqa: PLC0415 — keeps tasks off this import path

    return tasks_facade.can_bill_plan_unattended(user, "codex") and is_slack_app_byos_enabled(
        integration, user.distinct_id
    )


def get_settings(integration: WorkspaceIntegration, user: User) -> SlackAppSettings:
    slack_workspace_id = _workspace_id(integration)
    slack_user_id = linked_slack_user_id(user=user, slack_team_id=slack_workspace_id)
    rows = _settings_rows(slack_workspace_id, slack_user_id)
    workspace_row = rows.get(None, {})
    workspace_reactions = parse_reactions(workspace_row.get("reactions"))
    personal_row = rows.get(slack_user_id, {}) if slack_user_id else {}
    reactions_apply = is_slack_app_emojis_settings_enabled(integration)
    return SlackAppSettings(
        integration_id=integration.id,
        reactions_configurable=reactions_apply,
        slack_workspace_name=((integration.config or {}).get("team") or {}).get("name"),
        can_edit_workspace=_can_change_workspace_row(integration, user),
        workspace=SlackWorkspaceSettings(
            reactions=with_every_kind(workspace_reactions),
            external_channels_enabled=resolve_external_channels_enabled(slack_workspace_id),
            default_integration_id=workspace_row.get("default_integration_id"),
            channel_welcome_mode=mode_from_stored(
                workspace_row.get("channel_welcome_mode"),
                ChannelWelcomeMode,
                unset=ChannelWelcomeMode.CHANNEL,
                unknown=ChannelWelcomeMode.OFF,
            ).value,
            untagged_followup_mode=workspace_row.get("untagged_followup_mode"),
            untagged_question_mode=workspace_row.get("untagged_question_mode"),
            thread_join_mode=workspace_row.get("thread_join_mode"),
            effective_reactions=resolve_reactions(workspace_reactions if reactions_apply else {}, {}),
        ),
        personal=_personal_settings(
            integration, user, slack_user_id, workspace_reactions, personal_row, workspace_row, reactions_apply
        ),
    )


def update_workspace_settings(
    integration: WorkspaceIntegration,
    user: User,
    *,
    reactions: ReactionSettings | None,
    external_channels_enabled: bool | None,
    defaults: SlackWorkspaceDefaultsChange | None = None,
) -> None:
    if not _can_change_workspace_row(integration, user):
        raise WorkspaceSettingsError(
            "Only the person who last connected Slack, a Slack admin or owner, or a project admin can change these "
            "settings. When several PostHog organizations use this Slack workspace, you need that access in each "
            "of them."
        )
    slack_workspace_id = _workspace_id(integration)
    if reactions is not None:
        save_reactions(slack_workspace_id, None, clean_reactions(reactions))
        _capture_change(integration, user, scope="workspace", setting="reactions", reactions=reactions)
    if external_channels_enabled is not None:
        set_external_channels_enabled(slack_workspace_id, external_channels_enabled)
        _capture_change(
            integration, user, scope="workspace", setting="external_channels", enabled=external_channels_enabled
        )
    if defaults is not None:
        _update_workspace_defaults(integration, user, defaults)


def _update_workspace_defaults(
    integration: WorkspaceIntegration, user: User, defaults: SlackWorkspaceDefaultsChange
) -> None:
    slack_workspace_id = _workspace_id(integration)
    if defaults.default_integration_id is not UNSET and defaults.default_integration_id is not None:
        if all(option.id != defaults.default_integration_id for option in _project_options(integration, user)):
            raise SlackSettingsInvalid("This project is not connected to this Slack workspace, or you can't open it.")

    if defaults.default_integration_id is not UNSET:
        set_workspace_default_integration(slack_workspace_id, defaults.default_integration_id)
        _capture_change(
            integration,
            user,
            scope="workspace",
            setting="default_project",
            has_default=defaults.default_integration_id is not None,
        )
    if defaults.channel_welcome_mode is not UNSET:
        set_channel_welcome_mode(
            slack_workspace_id,
            ChannelWelcomeMode(defaults.channel_welcome_mode)
            if defaults.channel_welcome_mode is not None
            else ChannelWelcomeMode.CHANNEL,
        )
        _capture_change(
            integration, user, scope="workspace", setting="channel_welcome", value=defaults.channel_welcome_mode
        )
    if defaults.untagged_followup_mode is not UNSET:
        set_untagged_followup_mode(slack_workspace_id, None, _untagged_mode_or_none(defaults.untagged_followup_mode))
        _capture_change(
            integration, user, scope="workspace", setting="untagged_replies", value=defaults.untagged_followup_mode
        )
    if defaults.untagged_question_mode is not UNSET:
        set_untagged_question_mode(slack_workspace_id, None, _untagged_mode_or_none(defaults.untagged_question_mode))
        _capture_change(
            integration, user, scope="workspace", setting="untagged_questions", value=defaults.untagged_question_mode
        )
    if defaults.thread_join_mode is not UNSET:
        set_thread_join_mode(
            slack_workspace_id,
            None,
            ThreadJoinMode(defaults.thread_join_mode) if defaults.thread_join_mode is not None else None,
        )
        _capture_change(integration, user, scope="workspace", setting="thread_join", value=defaults.thread_join_mode)


def _untagged_mode_or_none(value: str | None) -> UntaggedFollowupMode | None:
    return UntaggedFollowupMode(value) if value is not None else None


def update_personal_settings(
    integration: WorkspaceIntegration, user: User, change: SlackPersonalSettingsChange
) -> None:
    slack_workspace_id = _workspace_id(integration)
    slack_user_id = linked_slack_user_id(user=user, slack_team_id=slack_workspace_id)
    if slack_user_id is None:
        raise WorkspaceSettingsError("Link your Slack account in this workspace to change your own settings.")
    if change.default_integration_id is not UNSET and change.default_integration_id is not None:
        if all(option.id != change.default_integration_id for option in _project_options(integration, user)):
            raise SlackSettingsInvalid("This project is not connected to this Slack workspace, or you can't open it.")

    if change.reactions is not UNSET:
        save_reactions(slack_workspace_id, slack_user_id, clean_reactions(change.reactions))
        _capture_change(integration, user, scope="personal", setting="reactions", reactions=change.reactions)
    if change.default_integration_id is not UNSET:
        set_personal_default_integration(slack_workspace_id, slack_user_id, change.default_integration_id)
        _capture_change(
            integration,
            user,
            scope="personal",
            setting="default_project",
            uses_workspace_default=change.default_integration_id is None,
        )
    if change.untagged_followup_mode is not UNSET:
        set_untagged_followup_mode(
            slack_workspace_id, slack_user_id, _untagged_mode_or_none(change.untagged_followup_mode)
        )
        _capture_change(
            integration, user, scope="personal", setting="untagged_replies", value=change.untagged_followup_mode
        )
    if change.untagged_question_mode is not UNSET:
        set_untagged_question_mode(
            slack_workspace_id, slack_user_id, _untagged_mode_or_none(change.untagged_question_mode)
        )
        _capture_change(
            integration, user, scope="personal", setting="untagged_questions", value=change.untagged_question_mode
        )
    if change.thread_join_mode is not UNSET:
        set_thread_join_mode(
            slack_workspace_id,
            slack_user_id,
            ThreadJoinMode(change.thread_join_mode) if change.thread_join_mode is not None else None,
        )
        _capture_change(integration, user, scope="personal", setting="thread_join", value=change.thread_join_mode)
    if change.auto_model_choice is not UNSET:
        set_auto_model_choice(slack_workspace_id, slack_user_id, change.auto_model_choice)
        _capture_change(
            integration, user, scope="personal", setting="auto_model_choice", enabled=change.auto_model_choice
        )
    if change.feature_tips_enabled is not UNSET:
        set_tips_enabled(slack_workspace_id, slack_user_id, change.feature_tips_enabled)
        _capture_change(
            integration, user, scope="personal", setting="feature_tips", enabled=change.feature_tips_enabled
        )
    if change.chatgpt_apps_mode is not UNSET:
        set_chatgpt_apps_mode(slack_workspace_id, slack_user_id, ChatGPTAppsMode(change.chatgpt_apps_mode))
        _capture_change(integration, user, scope="personal", setting="chatgpt_apps", value=change.chatgpt_apps_mode)


def _organization_id(integration: WorkspaceIntegration) -> UUID:
    return integration.team.organization_id


def _approvals(slack_workspace_id: str, slack_channel_ids: list[str]) -> dict[str, SlackChannel]:
    # Approval is workspace-scoped, so it can come from a member of another organization in the workspace.
    rows = SlackChannel.objects.filter(
        slack_workspace_id=slack_workspace_id, slack_channel_id__in=slack_channel_ids, approved_at__isnull=False
    ).select_related("approved_by")
    return {row.slack_channel_id: row for row in rows}


def _approver_name(approval: SlackChannel | None) -> str | None:
    return approval.approved_by.first_name or None if approval and approval.approved_by else None


def _channel_settings(row: SlackChannelSettingsRow, approval: SlackChannel | None) -> SlackChannelSettings:
    return SlackChannelSettings(
        slack_channel_id=row.slack_channel_id,
        default_integration_id=read_integration_id(row.default_integration_id),
        default_repository=row.default_repository,
        untagged_question_mode=row.untagged_question_mode,
        task_instructions=row.task_instructions,
        updated_by_name=row.updated_by.first_name or None if row.updated_by else None,
        updated_at=row.updated_at,
        approved_at=approval.approved_at if approval else None,
        approved_by_name=_approver_name(approval),
    )


def list_repository_options(integration: WorkspaceIntegration, user: User) -> SlackRepositoryOptions:
    from products.slack_app.backend.api import (  # noqa: PLC0415 — api.py imports the services this module uses
        _get_full_repo_names,
    )

    return SlackRepositoryOptions(
        repositories=tuple(sorted(_get_full_repo_names(integration, user_id=user.id), key=str.lower)),
        github_connected=UserIntegration.objects.filter(
            user=user, kind=UserIntegration.IntegrationKind.GITHUB
        ).exists(),
    )


def list_channel_settings(integration: WorkspaceIntegration) -> tuple[SlackChannelSettings, ...]:
    """The channel settings of the install's organization. Other organizations in the workspace keep their own."""
    slack_workspace_id = _workspace_id(integration)
    rows = list(
        SlackChannelSettingsRow.objects.filter(
            slack_workspace_id=slack_workspace_id, organization_id=_organization_id(integration)
        )
        .select_related("updated_by")
        .order_by("slack_channel_id")
    )
    approvals = _approvals(slack_workspace_id, [row.slack_channel_id for row in rows])
    return tuple(_channel_settings(row, approvals.get(row.slack_channel_id)) for row in rows)


# Modes that answer untagged messages. With one of these, the channel replaces each author's own choice.
_ANSWERING_MODES = frozenset({UntaggedFollowupMode.AUTO.value, UntaggedFollowupMode.ASK.value})


def _can_change_question_mode(integration: WorkspaceIntegration, user: User) -> bool:
    """The channel row covers every project of the organization in this workspace, so the person needs the right in
    each of them, as ``_can_change_workspace_row`` does across organizations."""
    organization_id = _organization_id(integration)
    return all(
        is_installer_or_project_admin(candidate, user)
        for candidate in workspace_integrations(_workspace_id(integration))
        if candidate.team.organization_id == organization_id
    )


def _check_protected_channel_changes(
    integration: WorkspaceIntegration,
    user: User,
    *,
    stored: Mapping[str, object],
    task_instructions: str | None,
    untagged_question_mode: str | None,
    from_agent_task: bool,
) -> None:
    instructions_changed = task_instructions != stored["task_instructions"]
    mode_changed = untagged_question_mode != stored["untagged_question_mode"]
    # Every later task in the channel follows the instructions, so a task must not change them: text that a task
    # read would otherwise become a standing instruction for other people's tasks.
    if from_agent_task and instructions_changed:
        raise SlackSettingsInvalid("Change the task instructions in PostHog. A task can't change them.")
    # The same rule as the instructions: text that a task read must not turn on answers to everyone's messages.
    if from_agent_task and mode_changed:
        raise SlackSettingsInvalid(
            "Change how PostHog answers questions in PostHog. A task cannot change this setting."
        )
    answering = untagged_question_mode in _ANSWERING_MODES or stored["untagged_question_mode"] in _ANSWERING_MODES
    if (mode_changed or (instructions_changed and answering)) and not _can_change_question_mode(integration, user):
        raise WorkspaceSettingsError(
            "Only a project admin or the person who connected Slack can change how PostHog answers questions "
            "in a channel. In a channel that answers questions, only they can change the task instructions."
        )


def _save_channel_row(user: User, lookup: dict[str, Any], settings: dict[str, str | None]) -> SlackChannelSettings:
    """Write the settings, or remove the row when every setting is clear."""
    slack_workspace_id, slack_channel_id = lookup["slack_workspace_id"], lookup["slack_channel_id"]
    approval = _approvals(slack_workspace_id, [slack_channel_id]).get(slack_channel_id)
    if all(value is None for value in settings.values()):
        SlackChannelSettingsRow.objects.filter(**lookup).delete()
        return SlackChannelSettings(
            slack_channel_id=slack_channel_id,
            default_integration_id=None,
            default_repository=None,
            untagged_question_mode=None,
            task_instructions=None,
            updated_by_name=None,
            updated_at=None,
            approved_at=approval.approved_at if approval else None,
            approved_by_name=_approver_name(approval),
        )
    if (
        not SlackChannelSettingsRow.objects.filter(**lookup).exists()
        and SlackChannelSettingsRow.objects.filter(
            slack_workspace_id=slack_workspace_id, organization_id=lookup["organization_id"]
        ).count()
        >= MAX_CHANNEL_SETTINGS
    ):
        raise SlackSettingsInvalid(
            f"Up to {MAX_CHANNEL_SETTINGS} channels can have their own settings. Remove one to add another."
        )
    row, _ = SlackChannelSettingsRow.objects.update_or_create(**lookup, defaults={**settings, "updated_by": user})
    return _channel_settings(row, approval)


def update_channel_settings(
    integration: WorkspaceIntegration,
    user: User,
    *,
    slack_channel_id: str,
    default_integration_id: int | None,
    default_repository: str | None,
    untagged_question_mode: SlackChannelQuestionMode | None,
    task_instructions: str | None,
    from_agent_task: bool = False,
) -> SlackChannelSettings:
    """Replace the organization's settings for one channel. Clearing every setting removes the row."""
    if not SLACK_CHANNEL_ID.match(slack_channel_id):
        raise SlackSettingsInvalid(f"{slack_channel_id} is not a Slack channel ID.")
    slack_workspace_id = _workspace_id(integration)
    organization_id = _organization_id(integration)
    if default_integration_id is not None:
        if all(
            option.id != default_integration_id or option.team.organization_id != organization_id
            for option in _project_options(integration, user)
        ):
            raise SlackSettingsInvalid(
                "Pick a project of this organization that is connected to this Slack workspace and that you can open."
            )
    repository = default_repository.strip() if default_repository else None
    if repository is not None and not REPOSITORY.match(repository):
        raise SlackSettingsInvalid("Enter the repository as owner/name.")
    instructions = task_instructions or None
    settings: dict[str, str | None] = {
        "default_integration_id": store_integration_id(default_integration_id),
        "default_repository": repository,
        "untagged_question_mode": untagged_question_mode.value if untagged_question_mode else None,
        "task_instructions": instructions,
    }

    lookup: dict[str, Any] = {
        "slack_workspace_id": slack_workspace_id,
        "slack_channel_id": slack_channel_id,
        "organization_id": organization_id,
    }
    # The lock holds the checked values until the write, so a member's save cannot undo an admin's change made
    # between the check and the write.
    with transaction.atomic():
        stored = (
            SlackChannelSettingsRow.objects.select_for_update()
            .filter(**lookup)
            .values("task_instructions", "untagged_question_mode")
            .first()
        )
        _check_protected_channel_changes(
            integration,
            user,
            stored=stored or {"task_instructions": None, "untagged_question_mode": None},
            task_instructions=instructions,
            untagged_question_mode=settings["untagged_question_mode"],
            from_agent_task=from_agent_task,
        )
        result = _save_channel_row(user, lookup, settings)
    _capture_change(
        integration,
        user,
        scope="channel",
        setting="channel",
        has_default_project=default_integration_id is not None,
        has_default_repository=repository is not None,
        untagged_question_mode=untagged_question_mode.value if untagged_question_mode else None,
        has_task_instructions=instructions is not None,
    )
    return result


def _capture_change(
    integration: WorkspaceIntegration,
    user: User,
    *,
    scope: SettingScope,
    setting: str,
    reactions: ReactionSettings | None = None,
    **props: Any,
) -> None:
    if reactions is not None:
        props["changed_reactions"] = sorted(kind.value for kind in reactions)
    capture_setting_changed(integration, posthog_user=user, scope=scope, setting=setting, source="web", **props)
