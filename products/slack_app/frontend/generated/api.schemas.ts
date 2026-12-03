/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface SlackUserContextMessageApi {
    /**
     * Slack ID of the person who posted the message.
     * @nullable
     */
    user_id: string | null
    /** Slack timestamp of the message. */
    ts: string
    /** Message text, cut at 2,000 characters. */
    text: string
}

export interface SlackUserMessageApi {
    /** Slack ID of the channel the message is in. */
    channel_id: string
    /**
     * Channel name, without the leading #.
     * @nullable
     */
    channel_name: string | null
    /**
     * Slack ID of the person who posted the message.
     * @nullable
     */
    author_user_id: string | null
    /** Whether an app or a bot posted the message. */
    author_is_bot: boolean
    /** Slack timestamp of the message. Give it to slack-user-thread with the channel ID. */
    ts: string
    /** Message text, cut at 2,000 characters. */
    text: string
    /**
     * Slack link to the message.
     * @nullable
     */
    permalink: string | null
    /** Messages just before this one. In a thread, only messages of that thread. Only top results have them. */
    context_before: SlackUserContextMessageApi[]
    /** Messages just after this one. In a thread, only messages of that thread. Only top results have them. */
    context_after: SlackUserContextMessageApi[]
}

export interface SlackUserSearchPageApi {
    /** Matching messages, newest first. */
    messages: SlackUserMessageApi[]
    /**
     * Cursor for the next page, or null when there are no more results.
     * @nullable
     */
    next_cursor: string | null
}

export interface SlackUserReactionApi {
    /** Emoji name of the reaction, without colons. */
    name: string
    /** Slack IDs of people who reacted. Slack can list fewer than count. */
    user_ids: string[]
    /** How many people reacted with this emoji. */
    count: number
}

export interface SlackUserThreadMessageApi {
    /**
     * Slack ID of the person who posted the message.
     * @nullable
     */
    user_id: string | null
    /** Whether an app or a bot posted the message. */
    is_bot: boolean
    /** Slack timestamp of the message. */
    ts: string
    /** Message text, cut at 2,000 characters. */
    text: string
    /** Emoji reactions on the message. */
    reactions: SlackUserReactionApi[]
}

export interface SlackUserThreadApi {
    /** Slack ID of the channel. */
    channel_id: string
    /** The thread's root message and its replies, oldest first. */
    messages: SlackUserThreadMessageApi[]
    /** Whether the thread has more replies than the 100 returned. */
    has_more: boolean
}

export interface SlackAppReactionChoiceApi {
    /**
     * Slack emoji name, such as eyes or a custom emoji of the workspace. Colons are allowed. Null inherits.
     * @maxLength 102
     * @nullable
     */
    emoji?: string | null
    /**
     * Whether PostHog adds this reaction. Null inherits.
     * @nullable
     */
    enabled?: boolean | null
}

export interface SlackAppReactionChoicesApi {
    /** Added to a message when PostHog starts on the request. */
    working?: SlackAppReactionChoiceApi
    /** Added when PostHog replies. The working reaction is removed. */
    done?: SlackAppReactionChoiceApi
    /** Added when the request fails. */
    error?: SlackAppReactionChoiceApi
    /** Added after PostHog replies to a message that says please or thanks. */
    polite?: SlackAppReactionChoiceApi
}

/**
 * * `channel` - Post in the channel
 * * `inviter` - Only the person who added the app
 * * `off` - No greeting
 */
export type SlackChannelWelcomeModeEnumApi =
    (typeof SlackChannelWelcomeModeEnumApi)[keyof typeof SlackChannelWelcomeModeEnumApi]

export const SlackChannelWelcomeModeEnumApi = {
    Channel: 'channel',
    Inviter: 'inviter',
    Off: 'off',
} as const

/**
 * * `auto` - Answer automatically
 * * `ask` - Ask first
 * * `never` - Never answer
 */
export type SlackUntaggedModeEnumApi = (typeof SlackUntaggedModeEnumApi)[keyof typeof SlackUntaggedModeEnumApi]

export const SlackUntaggedModeEnumApi = {
    Auto: 'auto',
    Ask: 'ask',
    Never: 'never',
} as const

/**
 * * `never` - Ignore others
 * * `ask_per_person` - Ask for each person
 * * `ask_per_thread` - Ask once for each thread
 * * `allow` - Allow anyone
 */
export type SlackThreadJoinModeEnumApi = (typeof SlackThreadJoinModeEnumApi)[keyof typeof SlackThreadJoinModeEnumApi]

export const SlackThreadJoinModeEnumApi = {
    Never: 'never',
    AskPerPerson: 'ask_per_person',
    AskPerThread: 'ask_per_thread',
    Allow: 'allow',
} as const

export interface SlackAppWorkspaceSettingsApi {
    /** The workspace's reaction choices. Null fields use PostHog's defaults. */
    reactions: SlackAppReactionChoicesApi
    /** Whether PostHog works in Slack channels shared with other organizations. */
    external_channels_enabled: boolean
    /**
     * ID of the Slack integration of the workspace's default project. Null when there is none: PostHog then uses the only connected project, or asks.
     * @nullable
     */
    default_integration_id: number | null
    /** Where PostHog sends its greeting when someone adds the app to a channel.
     *
     * * `channel` - Post in the channel
     * * `inviter` - Only the person who added the app
     * * `off` - No greeting */
    channel_welcome_mode: SlackChannelWelcomeModeEnumApi
    /** The default for untagged replies in a person's threads, for people who never picked. Null uses PostHog's default, ask first.
     *
     * * `auto` - Answer automatically
     * * `ask` - Ask first
     * * `never` - Never answer */
    untagged_followup_mode: SlackUntaggedModeEnumApi | null
    /** The default for a person's untagged channel questions, for people who never picked. Null uses PostHog's default, ask first.
     *
     * * `auto` - Answer automatically
     * * `ask` - Ask first
     * * `never` - Never answer */
    untagged_question_mode: SlackUntaggedModeEnumApi | null
    /** The default for others tagging PostHog in a person's thread, for people who never picked. Null uses PostHog's default, allow anyone.
     *
     * * `never` - Ignore others
     * * `ask_per_person` - Ask for each person
     * * `ask_per_thread` - Ask once for each thread
     * * `allow` - Allow anyone */
    thread_join_mode: SlackThreadJoinModeEnumApi | null
}

export interface SlackAppResolvedReactionApi {
    /** Slack emoji name that PostHog uses. */
    emoji: string
    /** Whether PostHog adds this reaction. */
    enabled: boolean
}

export interface SlackAppResolvedReactionsApi {
    /** The reaction when PostHog starts on a request. */
    working: SlackAppResolvedReactionApi
    /** The reaction when PostHog replies. */
    done: SlackAppResolvedReactionApi
    /** The reaction when the request fails. */
    error: SlackAppResolvedReactionApi
    /** The reaction to a message that says please or thanks. */
    polite: SlackAppResolvedReactionApi
}

export interface SlackAppProjectOptionApi {
    /** ID of the Slack integration that connects this project. */
    integration_id: number
    /** Name of the PostHog project. */
    project_name: string
    /** Name of the organization that owns the project. */
    organization_name: string
}

/**
 * * `untagged_followup_mode` - Untagged replies in a person's threads
 * * `untagged_question_mode` - Untagged questions in channels
 * * `thread_join_mode` - Others in a person's threads
 */
export type SlackReplyDefaultEnumApi = (typeof SlackReplyDefaultEnumApi)[keyof typeof SlackReplyDefaultEnumApi]

export const SlackReplyDefaultEnumApi = {
    UntaggedFollowupMode: 'untagged_followup_mode',
    UntaggedQuestionMode: 'untagged_question_mode',
    ThreadJoinMode: 'thread_join_mode',
} as const

/**
 * * `off` - Apps off
 * * `until_join` - Apps on until someone else joins
 * * `always` - Apps always on
 */
export type SlackChatGPTAppsModeEnumApi = (typeof SlackChatGPTAppsModeEnumApi)[keyof typeof SlackChatGPTAppsModeEnumApi]

export const SlackChatGPTAppsModeEnumApi = {
    Off: 'off',
    UntilJoin: 'until_join',
    Always: 'always',
} as const

export interface SlackAppPersonalSettingsApi {
    /**
     * The Slack user this person linked in this workspace. Null when they have not linked one.
     * @nullable
     */
    slack_user_id: string | null
    /** This person's reaction choices. Null fields use the workspace choice. */
    reactions: SlackAppReactionChoicesApi
    /** The reactions PostHog adds to this person's messages, after the workspace and default fallbacks. */
    effective_reactions: SlackAppResolvedReactionsApi
    /**
     * ID of the Slack integration of this person's own default project. Null uses the workspace default.
     * @nullable
     */
    default_integration_id: number | null
    /** Projects connected to this Slack workspace that this person can open. */
    project_options: SlackAppProjectOptionApi[]
    /** What PostHog does with untagged replies in threads this person started.
     *
     * * `auto` - Answer automatically
     * * `ask` - Ask first
     * * `never` - Never answer */
    untagged_followup_mode: SlackUntaggedModeEnumApi
    /** What PostHog does with this person's top-level channel questions that do not tag it.
     *
     * * `auto` - Answer automatically
     * * `ask` - Ask first
     * * `never` - Never answer */
    untagged_question_mode: SlackUntaggedModeEnumApi
    /** What PostHog does when someone else tags it in a thread this person started.
     *
     * * `never` - Ignore others
     * * `ask_per_person` - Ask for each person
     * * `ask_per_thread` - Ask once for each thread
     * * `allow` - Allow anyone */
    thread_join_mode: SlackThreadJoinModeEnumApi
    /** The reply settings this person never picked, so their value comes from the workspace default or PostHog's default. */
    inherited_settings: SlackReplyDefaultEnumApi[]
    /** Whether PostHog picks the model for each task this person starts from Slack. */
    auto_model_choice: boolean
    /** Whether PostHog sends this person short tips about Slack app features. */
    feature_tips_enabled: boolean
    /** Whether Slack tasks on this person's ChatGPT plan can use the apps connected to that plan: off, on until someone else joins the thread, or always on. Null when this person has no ChatGPT plan that Slack tasks can use.
     *
     * * `off` - Apps off
     * * `until_join` - Apps on until someone else joins
     * * `always` - Apps always on */
    chatgpt_apps_mode: SlackChatGPTAppsModeEnumApi | null
}

export interface SlackAppSettingsApi {
    /** ID of the Slack integration that these settings are for. */
    integration_id: number
    /**
     * Name of the Slack workspace, as Slack sent it at install time.
     * @nullable
     */
    slack_workspace_name: string | null
    /** Whether this person can change workspace settings: the person who last connected Slack, a Slack admin or owner they linked, or a project admin. */
    can_edit_workspace: boolean
    /** Settings for everyone in the Slack workspace. */
    workspace: SlackAppWorkspaceSettingsApi
    /** Settings for this person's own Slack messages. */
    personal: SlackAppPersonalSettingsApi
}

/**
 * * `auto` - Answers automatically
 * * `ask` - Asks before answering
 * * `never` - Only answers @-mentions
 */
export type SlackChannelQuestionModeEnumApi =
    (typeof SlackChannelQuestionModeEnumApi)[keyof typeof SlackChannelQuestionModeEnumApi]

export const SlackChannelQuestionModeEnumApi = {
    Auto: 'auto',
    Ask: 'ask',
    Never: 'never',
} as const

export interface SlackAppChannelSettingsApi {
    /** Slack channel ID. */
    slack_channel_id: string
    /**
     * ID of the Slack integration of the project that mentions in this channel route to. Null inherits.
     * @nullable
     */
    default_integration_id: number | null
    /**
     * Repository, as owner/name, that tasks started in this channel use. Null inherits.
     * @nullable
     */
    default_repository: string | null
    /** What PostHog does with top-level questions in this channel that do not tag it. Null uses each person's mode. `ask` and `never` make each person's mode stricter. `auto` applies only to people who never picked a mode.
     *
     * * `auto` - Answers automatically
     * * `ask` - Asks before answering
     * * `never` - Only answers @-mentions */
    untagged_question_mode: SlackChannelQuestionModeEnumApi | null
    /**
     * Instructions that the agent gets with every task started in this channel. Null when none are set.
     * @nullable
     */
    task_instructions: string | null
    /**
     * First name of the person who last changed this channel's settings. Null when unknown.
     * @nullable
     */
    updated_by_name: string | null
    /**
     * When this channel's settings last changed.
     * @nullable
     */
    updated_at: string | null
    /**
     * When someone in this channel approved PostHog to answer in it. Only externally shared channels need approval. Null when nobody approved it.
     * @nullable
     */
    approved_at: string | null
    /**
     * First name of the person who approved PostHog in this channel. Null when nobody approved it or the name is unknown.
     * @nullable
     */
    approved_by_name: string | null
}

export interface SlackAppChannelSettingsListApi {
    /** Channels that this install's organization gave at least one setting. */
    channels: SlackAppChannelSettingsApi[]
}

export interface SlackAppChannelSettingsUpdateApi {
    /**
     * ID of the Slack integration of a project connected to this workspace. Null inherits.
     * @nullable
     */
    default_integration_id: number | null
    /**
     * Repository as owner/name. Null inherits.
     * @maxLength 255
     * @nullable
     */
    default_repository: string | null
    /** What PostHog does with top-level questions in this channel that do not tag it. Null uses each person's mode. `ask` and `never` make each person's mode stricter. `auto` applies only to people who never picked a mode.
     *
     * * `auto` - Answers automatically
     * * `ask` - Asks before answering
     * * `never` - Only answers @-mentions */
    untagged_question_mode: SlackChannelQuestionModeEnumApi | null
    /**
     * Instructions that the agent gets with every task started in this channel, such as where the code lives or how to format answers. They do not override the request or each person's own instructions. Null or blank removes them.
     * @maxLength 2000
     * @nullable
     */
    task_instructions?: string | null
}

export interface PatchedSlackAppPersonalSettingsUpdateApi {
    /** Replaces this person's reaction choices. A reaction left out inherits the workspace choice. */
    reactions?: SlackAppReactionChoicesApi
    /**
     * ID of the Slack integration of the project this person's mentions route to. Null uses the workspace default.
     * @nullable
     */
    default_integration_id?: number | null
    /** What PostHog does with untagged replies in threads this person started. Null uses the workspace default.
     *
     * * `auto` - Answer automatically
     * * `ask` - Ask first
     * * `never` - Never answer */
    untagged_followup_mode?: SlackUntaggedModeEnumApi | null
    /** What PostHog does with this person's top-level channel questions that do not tag it. Null uses the workspace default.
     *
     * * `auto` - Answer automatically
     * * `ask` - Ask first
     * * `never` - Never answer */
    untagged_question_mode?: SlackUntaggedModeEnumApi | null
    /** What PostHog does when someone else tags it in a thread this person started. Null uses the workspace default.
     *
     * * `never` - Ignore others
     * * `ask_per_person` - Ask for each person
     * * `ask_per_thread` - Ask once for each thread
     * * `allow` - Allow anyone */
    thread_join_mode?: SlackThreadJoinModeEnumApi | null
    /** Whether PostHog picks the model for each task this person starts from Slack. */
    auto_model_choice?: boolean
    /** Whether PostHog sends this person short tips about Slack app features. */
    feature_tips_enabled?: boolean
    /** Whether Slack tasks on this person's ChatGPT plan can use the apps connected to that plan: off, on until someone else joins the thread, or always on. Applies to tasks started after the change.
     *
     * * `off` - Apps off
     * * `until_join` - Apps on until someone else joins
     * * `always` - Apps always on */
    chatgpt_apps_mode?: SlackChatGPTAppsModeEnumApi
}

export interface SlackAppRepositoryOptionsApi {
    /** Repositories as owner/name from this person's own GitHub installs, sorted by name. */
    repositories: string[]
    /** Whether this person connected a personal GitHub account. False means repositories is empty. */
    github_connected: boolean
}

export interface PatchedSlackAppWorkspaceSettingsUpdateApi {
    /** Replaces the workspace's reaction choices. A reaction left out inherits PostHog's default. */
    reactions?: SlackAppReactionChoicesApi
    /** Whether PostHog works in Slack channels shared with other organizations. */
    external_channels_enabled?: boolean
    /**
     * ID of the Slack integration of the workspace's default project. Null removes the default.
     * @nullable
     */
    default_integration_id?: number | null
    /** Where PostHog sends its greeting when someone adds the app to a channel. Null restores posting in the channel.
     *
     * * `channel` - Post in the channel
     * * `inviter` - Only the person who added the app
     * * `off` - No greeting */
    channel_welcome_mode?: SlackChannelWelcomeModeEnumApi | null
    /** The default for untagged replies in a person's threads. Null uses PostHog's default.
     *
     * * `auto` - Answer automatically
     * * `ask` - Ask first
     * * `never` - Never answer */
    untagged_followup_mode?: SlackUntaggedModeEnumApi | null
    /** The default for a person's untagged channel questions. Null uses PostHog's default.
     *
     * * `auto` - Answer automatically
     * * `ask` - Ask first
     * * `never` - Never answer */
    untagged_question_mode?: SlackUntaggedModeEnumApi | null
    /** The default for others tagging PostHog in a person's thread. Null uses PostHog's default.
     *
     * * `never` - Ignore others
     * * `ask_per_person` - Ask for each person
     * * `ask_per_thread` - Ask once for each thread
     * * `allow` - Allow anyone */
    thread_join_mode?: SlackThreadJoinModeEnumApi | null
}

/**
 * * `ai_consent` - AI data processing
 * * `default_project` - Default project
 * * `channels` - Channels
 */
export type SlackSetupStepKeyEnumApi = (typeof SlackSetupStepKeyEnumApi)[keyof typeof SlackSetupStepKeyEnumApi]

export const SlackSetupStepKeyEnumApi = {
    AiConsent: 'ai_consent',
    DefaultProject: 'default_project',
    Channels: 'channels',
} as const

export interface SlackAppWorkspaceSetupApi {
    /** ID of the Slack integration that this setup is for. */
    integration_id: number
    /**
     * Name of the Slack workspace, as Slack sent it at install time.
     * @nullable
     */
    slack_workspace_name: string | null
    /**
     * Link that opens the PostHog app's direct message in this Slack workspace. Null when the install has no app ID.
     * @nullable
     */
    open_slack_url: string | null
    /** Setup steps that apply to this install and are not done yet, in display order. ai_consent: the organization must allow AI data processing. default_project: the Slack workspace connects to 2 or more projects and has no default. channels: the install can join channels, and the setup started on the Slack page. */
    steps: SlackSetupStepKeyEnumApi[]
    /** Projects connected to this Slack workspace that the person can open. Empty unless default_project is a step. */
    project_options: SlackAppProjectOptionApi[]
    /** Whether a channel join from this setup can post the welcome message in the channel. False when channels is not a step, or when the workspace sends the welcome only to the inviter or turns it off. */
    can_post_channel_welcome: boolean
}

export interface SlackAppChannelOptionApi {
    /** Slack channel ID. */
    id: string
    /** Channel name, without the leading #. */
    name: string
    /** Whether PostHog is already in the channel. */
    is_member: boolean
}

export interface SlackAppChannelOptionsApi {
    /** Public channels that PostHog can join. Shared channels are left out. */
    channels: SlackAppChannelOptionApi[]
}

export interface SlackAppDefaultProjectApi {
    /** ID of the Slack integration of the project that becomes the workspace default. */
    integration_id: number
}

export interface SlackAppJoinChannelsApi {
    /**
     * IDs of the public channels that PostHog joins.
     * @minItems 1
     * @maxItems 20
     */
    channel_ids: string[]
    /** Whether PostHog posts its welcome message in each channel it joins. When false, it joins quietly. */
    post_welcome?: boolean
}

export interface SlackAppChannelJoinResultApi {
    /** Slack channel ID. */
    channel_id: string
    /**
     * Slack's error code when PostHog could not join, or null when it joined.
     * @nullable
     */
    error: string | null
}

export interface SlackAppJoinChannelsResultApi {
    /** The result for each channel, in request order. */
    results: SlackAppChannelJoinResultApi[]
}

export type SlackUserSearchParams = {
    /**
     * Unix timestamp in seconds. Only messages posted after this time are returned.
     * @minimum 0
     */
    after?: number
    /**
     * The next_cursor value of the previous page. Leave it out for the first page.
     * @minLength 1
     * @maxLength 500
     */
    cursor?: string
    /**
     * What to search for in Slack. A `<@U…>` mention finds messages that mention that person. Words find messages about them, by meaning and by keyword.
     * @minLength 1
     * @maxLength 500
     */
    query: string
}

export type SlackUserThreadParams = {
    /**
     * Slack ID of the channel, as a search result gives it.
     * @minLength 1
     * @maxLength 40
     * @pattern ^[CG][A-Z0-9]+$
     */
    channel_id: string
    /**
     * Slack timestamp of any message in the thread, as a search result gives it.
     * @minLength 1
     * @maxLength 32
     * @pattern ^\d+\.\d+$
     */
    ts: string
}

export type SlackAppWorkspaceSetupRetrieveParams = {
    /**
     * Where the Slack install started. slack_page adds the steps for a person who sets up Slack on purpose.
     *
     * * `slack_page` - The Slack page in PostHog
     * * `other` - Another place, such as a channel picker
     * @minLength 1
     */
    entry?: SlackAppWorkspaceSetupRetrieveEntry
}

export type SlackAppWorkspaceSetupRetrieveEntry =
    (typeof SlackAppWorkspaceSetupRetrieveEntry)[keyof typeof SlackAppWorkspaceSetupRetrieveEntry]

export const SlackAppWorkspaceSetupRetrieveEntry = {
    SlackPage: 'slack_page',
    Other: 'other',
} as const
