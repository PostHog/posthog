import type {
    SlackAppPersonalSettingsApi,
    SlackAppSettingsApi,
    SlackAppWorkspaceSettingsApi,
} from '../generated/api.schemas'

export const SLACK_INTEGRATIONS = {
    results: [{ id: 7, kind: 'slack', display_name: 'Hedgebox', config: {}, created_at: '2023-01-01T00:00:00Z' }],
}

const NO_CHOICE = { emoji: null, enabled: null }
export const NO_REACTION_CHOICES = { working: NO_CHOICE, done: NO_CHOICE, error: NO_CHOICE, polite: NO_CHOICE }

// PostHog's own reactions, which apply until the workspace or the person picks others.
export const DEFAULT_REACTIONS = {
    working: { emoji: 'eyes', enabled: true },
    done: { emoji: 'white_check_mark', enabled: false },
    error: { emoji: 'x', enabled: true },
    polite: { emoji: 'orange_heart', enabled: true },
}

export const PROJECT_OPTIONS = [
    { integration_id: 7, project_name: 'Hedgebox web', organization_name: 'Hedgebox' },
    { integration_id: 8, project_name: 'Hedgebox mobile', organization_name: 'Hedgebox' },
]

export const WORKSPACE_SETTINGS: SlackAppWorkspaceSettingsApi = {
    reactions: NO_REACTION_CHOICES,
    effective_reactions: DEFAULT_REACTIONS,
    external_channels_enabled: false,
    default_integration_id: null,
    channel_welcome_mode: 'channel',
    untagged_followup_mode: null,
    untagged_question_mode: null,
    thread_join_mode: null,
}

export const PERSONAL_SETTINGS: SlackAppPersonalSettingsApi = {
    slack_user_id: 'U123',
    reactions: NO_REACTION_CHOICES,
    effective_reactions: DEFAULT_REACTIONS,
    default_integration_id: null,
    project_options: PROJECT_OPTIONS,
    untagged_followup_mode: 'ask',
    untagged_question_mode: 'ask',
    thread_join_mode: 'allow',
    inherited_settings: ['untagged_followup_mode', 'untagged_question_mode', 'thread_join_mode'],
    auto_model_choice: false,
    feature_tips_enabled: true,
    chatgpt_apps_mode: null,
}

/** The settings response for one Slack install, with the fields a story cares about changed. */
export function slackAppSettingsResponse({
    workspace,
    personal,
    ...rest
}: Partial<Omit<SlackAppSettingsApi, 'workspace' | 'personal'>> & {
    workspace?: Partial<SlackAppWorkspaceSettingsApi>
    personal?: Partial<SlackAppPersonalSettingsApi>
} = {}): SlackAppSettingsApi {
    return {
        integration_id: 7,
        slack_workspace_name: 'Hedgebox',
        can_edit_workspace: true,
        reactions_configurable: false,
        ...rest,
        workspace: { ...WORKSPACE_SETTINGS, ...workspace },
        personal: { ...PERSONAL_SETTINGS, ...personal },
    }
}
