/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 23 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * List channels the requester can access, sorted by name and ID. Includes public channels, their personal #me channel, and private channels they belong to. Call provision_defaults to create missing default channels. Send limit and offset to get a page with count, next, previous, and results. Without limit, the response is an array of all accessible channels.
 * @summary List channels
 */
export const TaskChannelsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const TaskChannelsListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

/**
 * Create a channel. Public channels use lowercase names with hyphens. If a public channel has that name, return it. The name general returns the project's general space. Private channels always get a new ID, even if another channel has the same name. The requester and users in member_ids with project access become members. New channels are starred for the requester unless star is false. The names "me" and "personal" are reserved.
 * @summary Create a channel
 */
export const TaskChannelsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const taskChannelsCreateBodyNameMax = 128

export const taskChannelsCreateBodyChannelTypeDefault = `public`
export const taskChannelsCreateBodyMemberIdsMax = 100

export const taskChannelsCreateBodyStarDefault = true

export const TaskChannelsCreateBody = () => zod.object({
    name: zod
        .string()
        .max(taskChannelsCreateBodyNameMax)
        .describe('Channel name, shown as #<name>. Uses lowercase letters and hyphens.'),
    channel_type: zod
        .enum(['public', 'private'])
        .describe('\* `public` - public\n\* `private` - private')
        .default(taskChannelsCreateBodyChannelTypeDefault)
        .describe(
            "Use 'public' for access by all project members. Use 'private' for access by channel members only. Defaults to 'public'. This endpoint cannot create personal #me spaces.\n\n\* `public` - public\n\* `private` - private"
        ),
    member_ids: zod
        .array(zod.number())
        .max(taskChannelsCreateBodyMemberIdsMax)
        .optional()
        .describe(
            'User IDs to add to a private channel. The requester is always a member. The endpoint ignores this field for public channels and skips users without project access.'
        ),
    star: zod
        .boolean()
        .default(taskChannelsCreateBodyStarDefault)
        .describe('Star a new channel for the requester. This field does not change stars on an existing channel.'),
})

/**
 * @summary Get a channel
 */
export const TaskChannelsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * The channel's latest CONTEXT.md instructions. A channel with no published instructions reads as a blank version 0 — publish against base_version 0 to create version 1.
 * @summary Get channel instructions
 */
export const TaskChannelsInstructionsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Publish a new version of the channel's CONTEXT.md instructions. Pass base_version (the version you read) so a concurrent edit is rejected with 409 instead of overwritten.
 * @summary Publish channel instructions
 */
export const TaskChannelsInstructionsUpdateParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const taskChannelsInstructionsUpdateBodyContentMax = 100000

export const taskChannelsInstructionsUpdateBodyBaseVersionMin = 0

export const TaskChannelsInstructionsUpdateBody = () => zod
    .object({
        content: zod
            .string()
            .max(taskChannelsInstructionsUpdateBodyContentMax)
            .describe('The complete markdown instructions (CONTEXT.md) for the channel.'),
        base_version: zod
            .number()
            .min(taskChannelsInstructionsUpdateBodyBaseVersionMin)
            .nullish()
            .describe(
                'Optimistic-concurrency guard: the version the edit is based on (0 for a channel with no instructions yet). A stale base is rejected with 409; omit to publish unguarded.'
            ),
    })
    .describe('Request body for publishing a new instructions version.')

/**
 * Get a list of tasks for the current project, with optional filtering by origin product, stage, organization, repository, created_by, and the workflow (hog_flow_id) that created the task. By default, each row includes description. Pass basic=true for a summary row that omits description and includes description_preview, its first 1000 characters. Use the search parameter to match description text server-side.
 * @summary List tasks
 */
export const TasksListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const tasksListQueryAllTeamTasksDefault = false
export const tasksListQueryBasicDefault = false
export const tasksListQueryLimitDefault = 50
export const tasksListQueryLimitMax = 100

export const tasksListQueryOffsetDefault = 0
export const tasksListQueryOffsetMin = 0

export const TasksListQueryParams = () => zod.object({
    all_team_tasks: zod
        .boolean()
        .default(tasksListQueryAllTeamTasksDefault)
        .describe(
            'Local development only. With ph_debug=true, list all project tasks for debugging. Ignored outside local development.'
        ),
    archived: zod
        .enum(['true', 'false', 'all'])
        .optional()
        .describe(
            "Filter by archived state. Defaults to excluding archived tasks. Use 'true' to list only archived tasks, 'false' for the default, or 'all' to include both.\n\n\* `true` - true\n\* `false` - false\n\* `all` - all"
        ),
    basic: zod
        .boolean()
        .default(tasksListQueryBasicDefault)
        .describe(
            'With true, return basic list rows for summary surfaces: each row omits the full description and includes description_preview, its first 1000 characters. Defaults to false, which returns full task rows with description. The search parameter still matches description text server-side.'
        ),
    channel: zod.string().optional().describe("Filter tasks to a channel's feed."),
    ci_status: zod
        .enum(['passing', 'failing', 'pending', 'none'])
        .optional()
        .describe(
            "Filter tasks by the CI check rollup on their most recent run's pull request, as last observed from GitHub. 'none' means the PR has no checks.\n\n\* `passing` - passing\n\* `failing` - failing\n\* `pending` - pending\n\* `none` - none"
        ),
    client_provenance: zod
        .enum(['posthog_desktop', 'posthog_mobile', 'posthog_web'])
        .optional()
        .describe(
            'Filter by the client that created the task\n\n\* `posthog_desktop` - PostHog Desktop\n\* `posthog_mobile` - PostHog Mobile\n\* `posthog_web` - PostHog Web'
        ),
    commented_by: zod
        .number()
        .optional()
        .describe('Filter to tasks carrying a thread comment written by this user ID.'),
    created_by: zod.number().optional().describe('Filter by creator user ID'),
    exclude_origin_product: zod
        .enum([
            'onboarding',
            'account_audit',
            'error_tracking',
            'eval_clusters',
            'user_created',
            'slack',
            'support_queue',
            'session_summaries',
            'posthog_ai',
            'experiments',
            'signal_report',
            'autoresearch',
            'signals_scout',
            'scout_suggestions',
            'support_reply',
            'hogdesk',
            'review_hog',
            'image_builder',
            'loop',
            'mcp_analytics',
            'signals_chat',
            'task_analysis',
            'workflow',
            'space_setup',
            'business_knowledge',
            'metrics_import',
            'knowledge_writer',
            'context_layer',
            'feature_flags',
        ])
        .optional()
        .describe(
            'Exclude tasks with this origin product from the results\n\n\* `onboarding` - Onboarding\n\* `account_audit` - Account audit\n\* `error_tracking` - Error Tracking\n\* `eval_clusters` - Eval Clusters\n\* `user_created` - User Created\n\* `slack` - Slack\n\* `support_queue` - Support Queue\n\* `session_summaries` - Session Summaries\n\* `posthog_ai` - PostHog AI\n\* `experiments` - Experiments\n\* `signal_report` - Signal Report\n\* `autoresearch` - Autoresearch\n\* `signals_scout` - Signals Scout\n\* `scout_suggestions` - Signals Scout Suggestions\n\* `support_reply` - Support Reply\n\* `hogdesk` - HogDesk\n\* `review_hog` - ReviewHog\n\* `image_builder` - Image Builder\n\* `loop` - Loop\n\* `mcp_analytics` - MCP Analytics\n\* `signals_chat` - Signals Chat\n\* `task_analysis` - Task Analysis\n\* `workflow` - Workflow\n\* `space_setup` - Space Setup\n\* `business_knowledge` - Business Knowledge\n\* `metrics_import` - Metrics Import\n\* `knowledge_writer` - Knowledge Writer\n\* `context_layer` - Context Layer\n\* `feature_flags` - Feature Flags'
        ),
    hog_flow_id: zod
        .string()
        .optional()
        .describe("Filter tasks to the runs spawned by this workflow's 'Create AI task' action."),
    internal: zod
        .enum(['true', 'false', 'all'])
        .optional()
        .describe(
            "Filter by the internal flag, which controls whether a task is shown by default, not whether it is accessible. Defaults to excluding internal tasks. Use 'all' to include both internal and user-facing tasks, or 'true' to list only internal tasks. All values are available to any team member; access stays governed by task visibility.\n\n\* `true` - true\n\* `false` - false\n\* `all` - all"
        ),
    limit: zod
        .number()
        .min(1)
        .max(tasksListQueryLimitMax)
        .default(tasksListQueryLimitDefault)
        .describe('Number of results to return per page.'),
    mentions: zod.number().optional().describe('Filter to tasks whose thread mentions this user ID.'),
    offset: zod
        .number()
        .min(tasksListQueryOffsetMin)
        .default(tasksListQueryOffsetDefault)
        .describe('The initial index from which to return the results.'),
    ordering: zod
        .enum(['-created_at', '-last_activity_at'])
        .optional()
        .describe(
            "Sort order. '-last_activity_at' is newest activity first, where activity means a thread message or a run starting, streaming, or finishing. Defaults to '-created_at'.\n\n\* `-created_at` - -created_at\n\* `-last_activity_at` - -last_activity_at"
        ),
    organization: zod.string().min(1).optional().describe('Filter by repository organization'),
    origin_product: zod.string().min(1).optional().describe('Filter by origin product'),
    pinned: zod.boolean().optional().describe('With true, only tasks the requesting user has pinned.'),
    pr_state: zod
        .enum(['open', 'draft', 'merged', 'closed'])
        .optional()
        .describe(
            "Filter tasks by the state of their most recent run's pull request, as last observed from GitHub (webhooks plus the CI follow-up snapshot).\n\n\* `open` - open\n\* `draft` - draft\n\* `merged` - merged\n\* `closed` - closed"
        ),
    repository: zod.string().min(1).optional().describe('Filter by repository name (can include org\/repo format)'),
    search: zod
        .string()
        .optional()
        .describe(
            'Case-insensitive substring search over task title and description. A numeric value also matches the task number. An empty value disables the filter.'
        ),
    sources: zod
        .array(
            zod
                .enum([
                    'autoresearch',
                    'context_layer',
                    'error_tracking',
                    'eval_clusters',
                    'experiments',
                    'feature_flags',
                    'hogdesk',
                    'image_builder',
                    'knowledge_writer',
                    'loop',
                    'mcp_analytics',
                    'onboarding',
                    'posthog_ai',
                    'posthog_desktop',
                    'posthog_mobile',
                    'posthog_web',
                    'review_hog',
                    'scout_suggestions',
                    'session_summaries',
                    'signal_report',
                    'signals_chat',
                    'signals_scout',
                    'slack',
                    'space_setup',
                    'support_queue',
                    'support_reply',
                    'task_analysis',
                    'workflow',
                ])
                .describe(
                    '\* `autoresearch` - autoresearch\n\* `context_layer` - context_layer\n\* `error_tracking` - error_tracking\n\* `eval_clusters` - eval_clusters\n\* `experiments` - experiments\n\* `feature_flags` - feature_flags\n\* `hogdesk` - hogdesk\n\* `image_builder` - image_builder\n\* `knowledge_writer` - knowledge_writer\n\* `loop` - loop\n\* `mcp_analytics` - mcp_analytics\n\* `onboarding` - onboarding\n\* `posthog_ai` - posthog_ai\n\* `posthog_desktop` - posthog_desktop\n\* `posthog_mobile` - posthog_mobile\n\* `posthog_web` - posthog_web\n\* `review_hog` - review_hog\n\* `scout_suggestions` - scout_suggestions\n\* `session_summaries` - session_summaries\n\* `signal_report` - signal_report\n\* `signals_chat` - signals_chat\n\* `signals_scout` - signals_scout\n\* `slack` - slack\n\* `space_setup` - space_setup\n\* `support_queue` - support_queue\n\* `support_reply` - support_reply\n\* `task_analysis` - task_analysis\n\* `workflow` - workflow'
                )
        )
        .optional()
        .describe(
            "Only tasks from any of these sources. Repeat the parameter for each source, or send one comma-joined value or a JSON array. 'posthog_desktop', 'posthog_mobile' and 'posthog_web' match user-created tasks by the client that created them, and a user-created task from no other known client counts as desktop. 'posthog_web' also matches PostHog AI tasks. Any other value matches the task's origin product."
        ),
    stage: zod.string().min(1).optional().describe('Filter by task run stage'),
    status: zod
        .enum(['not_started', 'queued', 'in_progress', 'completed', 'failed', 'cancelled'])
        .optional()
        .describe(
            'Filter tasks by the status of their most recent run.\n\n\* `not_started` - not_started\n\* `queued` - queued\n\* `in_progress` - in_progress\n\* `completed` - completed\n\* `failed` - failed\n\* `cancelled` - cancelled'
        ),
    task_status: zod
        .enum(['queued', 'running', 'idle', 'done'])
        .optional()
        .describe(
            'Filter tasks by their own status: queued, running, idle or done.\n\n\* `queued` - Queued\n\* `running` - Running\n\* `idle` - Idle\n\* `done` - Done'
        ),
})

/**
 * API for managing tasks within a project. Tasks represent units of work to be performed by an agent.
 */
export const TasksCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const TasksCreateHeader = () => zod.object({
    'X-PostHog-Client-Provenance': zod
        .enum(['posthog_desktop', 'posthog_mobile', 'posthog_web'])
        .optional()
        .describe('First-party client creating the task. Accepted only with an interactive PostHog OAuth grant.'),
    'X-PostHog-Warm-Retry': zod
        .string()
        .optional()
        .describe('Retry token from a warm_run_activation_unavailable response; prevents creating a replacement run.'),
})

export const tasksCreateBodyTitleMax = 255

export const tasksCreateBodyRepositoryMax = 255

export const tasksCreateBodyRepositoriesItemMax = 255

export const tasksCreateBodyRepositoriesMax = 10

export const tasksCreateBodySignalReportTaskRelationshipMax = 200

export const tasksCreateBodyBranchMax = 255

export const tasksCreateBodyPendingUserArtifactIdsItemMax = 128

export const tasksCreateBodyStartRunDefault = false
export const tasksCreateBodySignalReportDiscussionQuestionMax = 4000

export const tasksCreateBodyProfileMax = 64

export const tasksCreateBodyOptionsOneRepositoriesItemNameMax = 255

export const tasksCreateBodyOptionsOneRepositoriesItemInitialBranchMax = 255

export const tasksCreateBodyOptionsOneRepositoriesMax = 10

export const tasksCreateBodySourceOneIdMax = 64

export const tasksCreateBodyIdempotencyKeyMax = 64

export const TasksCreateBody = () => zod.object({
    title: zod
        .string()
        .max(tasksCreateBodyTitleMax)
        .optional()
        .describe('Short human-readable title. Auto-generated from `description` when omitted.'),
    title_manually_set: zod
        .boolean()
        .optional()
        .describe('Whether the title was set by a human (vs auto-generated from the description).'),
    description: zod
        .string()
        .optional()
        .describe('Free-form description of the work to be done. Used as the prompt passed to the agent.'),
    origin_product: zod
        .enum([
            'onboarding',
            'account_audit',
            'error_tracking',
            'eval_clusters',
            'user_created',
            'slack',
            'support_queue',
            'session_summaries',
            'posthog_ai',
            'experiments',
            'signal_report',
            'autoresearch',
            'signals_scout',
            'scout_suggestions',
            'support_reply',
            'hogdesk',
            'review_hog',
            'image_builder',
            'loop',
            'mcp_analytics',
            'signals_chat',
            'task_analysis',
            'workflow',
            'space_setup',
            'business_knowledge',
            'metrics_import',
            'knowledge_writer',
            'context_layer',
            'feature_flags',
        ])
        .describe(
            '\* `onboarding` - Onboarding\n\* `account_audit` - Account audit\n\* `error_tracking` - Error Tracking\n\* `eval_clusters` - Eval Clusters\n\* `user_created` - User Created\n\* `slack` - Slack\n\* `support_queue` - Support Queue\n\* `session_summaries` - Session Summaries\n\* `posthog_ai` - PostHog AI\n\* `experiments` - Experiments\n\* `signal_report` - Signal Report\n\* `autoresearch` - Autoresearch\n\* `signals_scout` - Signals Scout\n\* `scout_suggestions` - Signals Scout Suggestions\n\* `support_reply` - Support Reply\n\* `hogdesk` - HogDesk\n\* `review_hog` - ReviewHog\n\* `image_builder` - Image Builder\n\* `loop` - Loop\n\* `mcp_analytics` - MCP Analytics\n\* `signals_chat` - Signals Chat\n\* `task_analysis` - Task Analysis\n\* `workflow` - Workflow\n\* `space_setup` - Space Setup\n\* `business_knowledge` - Business Knowledge\n\* `metrics_import` - Metrics Import\n\* `knowledge_writer` - Knowledge Writer\n\* `context_layer` - Context Layer\n\* `feature_flags` - Feature Flags'
        )
        .optional()
        .describe(
            'PostHog product or surface that created this task (e.g. error_tracking, slack, user_created). Origins reserved for server-created agents cannot be set through this API.\n\n\* `onboarding` - Onboarding\n\* `account_audit` - Account audit\n\* `error_tracking` - Error Tracking\n\* `eval_clusters` - Eval Clusters\n\* `user_created` - User Created\n\* `slack` - Slack\n\* `support_queue` - Support Queue\n\* `session_summaries` - Session Summaries\n\* `posthog_ai` - PostHog AI\n\* `experiments` - Experiments\n\* `signal_report` - Signal Report\n\* `autoresearch` - Autoresearch\n\* `signals_scout` - Signals Scout\n\* `scout_suggestions` - Signals Scout Suggestions\n\* `support_reply` - Support Reply\n\* `hogdesk` - HogDesk\n\* `review_hog` - ReviewHog\n\* `image_builder` - Image Builder\n\* `loop` - Loop\n\* `mcp_analytics` - MCP Analytics\n\* `signals_chat` - Signals Chat\n\* `task_analysis` - Task Analysis\n\* `workflow` - Workflow\n\* `space_setup` - Space Setup\n\* `business_knowledge` - Business Knowledge\n\* `metrics_import` - Metrics Import\n\* `knowledge_writer` - Knowledge Writer\n\* `context_layer` - Context Layer\n\* `feature_flags` - Feature Flags'
        ),
    repository: zod
        .string()
        .max(tasksCreateBodyRepositoryMax)
        .nullish()
        .describe(
            'Target repository. For GitHub, use `organization\/repo` (e.g. `posthog\/posthog-js`). For GitLab, set `repository_integration` and use the full project path, which can include nested groups (e.g. `acme\/platform\/api`).'
        ),
    repositories: zod
        .array(zod.string().max(tasksCreateBodyRepositoriesItemMax))
        .max(tasksCreateBodyRepositoriesMax)
        .optional()
        .describe('GitHub repositories available to this task, each in `organization\/repo` format.'),
    github_integration: zod.number().nullish().describe('GitHub integration for this task.'),
    repository_integration: zod
        .number()
        .nullish()
        .describe(
            'GitLab integration for a task in a GitLab project on gitlab.com. Requires `repository`. Leave `github_integration` and `github_user_integration` empty.'
        ),
    github_user_integration: zod
        .string()
        .nullish()
        .describe('User-scoped GitHub integration to use for user-authored cloud runs.'),
    signal_report: zod.string().nullish().describe('Signal report this task implements, when created from a report.'),
    signal_report_task_relationship: zod
        .string()
        .max(tasksCreateBodySignalReportTaskRelationshipMax)
        .optional()
        .describe(
            "How the created task relates to the signal report (e.g. 'implementation', 'discussion'). Recorded as a signals task_run work-log entry; 'implementation' also opens the auto-start spend gate. Any routing-safe identifier (lowercase letters, numbers, '_', '-') is accepted except labels reserved for server-created tasks ('research', 'repo_selection', 'scout'). Non-implementation labels count toward the report's discussion task limit."
        ),
    json_schema: zod.unknown().optional().describe('JSON schema used to validate the output of the task.'),
    archived: zod.boolean().optional().describe('If true, the task is hidden from default list responses.'),
    ci_prompt: zod.string().nullish().describe('Custom prompt for CI fixes. If blank, a default prompt will be used.'),
    branch: zod
        .string()
        .max(tasksCreateBodyBranchMax)
        .nullish()
        .describe(
            "Base branch for the first run when start_run is true, or for matching a pre-warmed run. Omit to use the repository's default branch. Write-only and not persisted on the task."
        ),
    runtime_adapter: zod
        .union([zod.enum(['claude', 'codex']).describe('\* `claude` - claude\n\* `codex` - codex'), zod.null()])
        .optional()
        .describe(
            "Runtime adapter ('claude' or 'codex') for the first run when start_run is true, or for matching a pre-warmed run. A different adapter prevents warm reuse. Write-only and not persisted on the task.\n\n\* `claude` - claude\n\* `codex` - codex"
        ),
    model: zod
        .string()
        .nullish()
        .describe('LLM model for the first run when start_run is true, or for matching a pre-warmed run. Write-only.'),
    reasoning_effort: zod
        .union([
            zod
                .enum(['low', 'medium', 'high', 'xhigh', 'max', 'ultracode'])
                .describe(
                    '\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            'Reasoning effort for the first run when start_run is true, or for matching a pre-warmed run. Write-only.\n\n\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
        ),
    initial_permission_mode: zod
        .union([
            zod
                .enum(['default', 'acceptEdits', 'plan', 'bypassPermissions', 'auto', 'read-only', 'full-access'])
                .describe(
                    '\* `default` - default\n\* `acceptEdits` - acceptEdits\n\* `plan` - plan\n\* `bypassPermissions` - bypassPermissions\n\* `auto` - auto\n\* `read-only` - read-only\n\* `full-access` - full-access'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            'Agent permission mode for the first run when start_run is true, or for matching a pre-warmed run. Omit to match any warm permission mode. Write-only.\n\n\* `default` - default\n\* `acceptEdits` - acceptEdits\n\* `plan` - plan\n\* `bypassPermissions` - bypassPermissions\n\* `auto` - auto\n\* `read-only` - read-only\n\* `full-access` - full-access'
        ),
    pending_user_message: zod
        .string()
        .nullish()
        .describe(
            'First user message when start_run is true or creation reuses a pre-warmed run. This message can differ from description. Ignored if creation does not start a run. Write-only and not persisted on the task.'
        ),
    pending_user_artifact_ids: zod
        .array(zod.string().max(tasksCreateBodyPendingUserArtifactIdsItemMax))
        .optional()
        .describe(
            "Run artifact ids (already uploaded to the pre-warmed Run) to attach to the forwarded first message when creation reuses that warm Run, e.g. skill bundles or file attachments. If any id is missing from the warm Run's manifest, warm reuse is skipped and the task is created cold. Ignored when no warm Run is matched. Not supported when start_run is true."
        ),
    auto_publish: zod
        .boolean()
        .nullish()
        .describe(
            'When true, the agent pushes its work and opens a draft pull request on completion without an explicit request. Applies when start_run is true or creation reuses a pre-warmed run. Resumed runs keep this setting. Ignored if creation does not start a run. Write-only and not persisted on the task.'
        ),
    channel: zod.string().nullish().describe('Channel this task is owned by (the channel it was kicked off in).'),
    scheduled_at: zod
        .string()
        .nullish()
        .describe(
            'Earliest start time for a one-off cloud run, in ISO 8601 format. Must be in the future and within 30 days. Times without an offset use UTC. Omit or send null to start immediately.'
        ),
    warm_submission_id: zod
        .string()
        .nullish()
        .describe(
            'Identity of this submission when targeting a warm run. Keep it unchanged on retries; a different submission may fall back to a cold task if the warm run was already claimed.'
        ),
    warm_run_id: zod
        .string()
        .nullish()
        .describe(
            'Target an unused warm run owned by this user. All sandbox settings must match except permission mode, which is acknowledged before the first message.'
        ),
    start_run: zod
        .boolean()
        .default(tasksCreateBodyStartRunDefault)
        .describe('Create the first cloud run. It starts immediately unless scheduled_at is set.'),
    signal_report_discussion_question: zod
        .string()
        .max(tasksCreateBodySignalReportDiscussionQuestionMax)
        .optional()
        .describe(
            "Question to forward to the signal report's scout when creating a discussion task. Send an empty string when there is no question. Omit only for older clients that embed the question in the task description. Not persisted on the task."
        ),
    naming_source: zod
        .string()
        .optional()
        .describe(
            'Text the server generates the title from instead of `description`. Lets a client whose `description` is only an attachment summary (e.g. pasted text stored as a file) supply the real content for naming, so `description` (the prompt passed to the agent) stays unchanged. Not persisted.'
        ),
    sandbox_environment_id: zod
        .string()
        .nullish()
        .describe(
            'Sandbox environment for the first run when start_run is true, or for matching a pre-warmed run. Not persisted on the task.'
        ),
    custom_image_id: zod
        .string()
        .nullish()
        .describe(
            'Custom image for the first run when start_run is true, or for matching a pre-warmed run. Not persisted on the task.'
        ),
    runtime: zod
        .enum(['acp', 'pi'])
        .describe('\* `acp` - ACP\n\* `pi` - Pi')
        .optional()
        .describe(
            "Agent protocol and harness used for this task's runs. Defaults to ACP when omitted.\n\n\* `acp` - ACP\n\* `pi` - Pi"
        ),
    profile: zod
        .string()
        .max(tasksCreateBodyProfileMax)
        .optional()
        .describe(
            'Key of a public task profile, which sets the limits for this kind of task. Omit it to create a task from `origin_product` as before.'
        ),
    options: zod
        .object({
            runtime: zod
                .enum(['acp', 'pi'])
                .describe('\* `acp` - ACP\n\* `pi` - Pi')
                .optional()
                .describe(
                    'Agent protocol and harness for the task. It must be one the profile allows.\n\n\* `acp` - ACP\n\* `pi` - Pi'
                ),
            adapter: zod
                .enum(['claude', 'codex'])
                .describe('\* `claude` - claude\n\* `codex` - codex')
                .optional()
                .describe(
                    'Agent harness for the first run. Derived from the model when omitted.\n\n\* `claude` - claude\n\* `codex` - codex'
                ),
            model: zod.string().optional().describe('LLM model for the first run.'),
            reasoning_effort: zod
                .enum(['low', 'medium', 'high', 'xhigh', 'max', 'ultracode'])
                .describe(
                    '\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                )
                .optional()
                .describe(
                    'Reasoning effort for the first run, for models that support it.\n\n\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                ),
            repositories: zod
                .array(
                    zod.object({
                        name: zod
                            .string()
                            .max(tasksCreateBodyOptionsOneRepositoriesItemNameMax)
                            .describe('GitHub repository in `organization\/repo` format.'),
                        initial_branch: zod
                            .string()
                            .max(tasksCreateBodyOptionsOneRepositoriesItemInitialBranchMax)
                            .nullish()
                            .describe("Branch the first run starts from. Omit to use the repository's default branch."),
                    })
                )
                .max(tasksCreateBodyOptionsOneRepositoriesMax)
                .optional()
                .describe(
                    "GitHub repositories available to the task. The first one's initial branch starts the first run."
                ),
            output_schema: zod
                .record(zod.string(), zod.unknown())
                .optional()
                .describe("JSON schema that the agent's final answer must match."),
            permission_mode: zod
                .enum(['default', 'acceptEdits', 'plan', 'bypassPermissions', 'auto', 'read-only', 'full-access'])
                .describe(
                    '\* `default` - default\n\* `acceptEdits` - acceptEdits\n\* `plan` - plan\n\* `bypassPermissions` - bypassPermissions\n\* `auto` - auto\n\* `read-only` - read-only\n\* `full-access` - full-access'
                )
                .optional()
                .describe(
                    "The agent's starting permission mode for the first run.\n\n\* `default` - default\n\* `acceptEdits` - acceptEdits\n\* `plan` - plan\n\* `bypassPermissions` - bypassPermissions\n\* `auto` - auto\n\* `read-only` - read-only\n\* `full-access` - full-access"
                ),
            auto_publish: zod
                .boolean()
                .optional()
                .describe('When true, the agent pushes its work and opens a draft pull request when it finishes.'),
        })
        .optional()
        .describe(
            'Settings for this task, checked against the profile. Only the options the profile makes public are accepted. Requires `profile`. Do not repeat a setting that you also send at the top level. Settings for the first run also require `start_run`: `adapter`, `model`, `reasoning_effort`, `permission_mode`, `auto_publish` and the `initial_branch` of a repository.'
        ),
    source: zod
        .object({
            kind: zod
                .enum(['signal_report', 'hog_flow'])
                .describe('\* `signal_report` - Signal Report\n\* `hog_flow` - Hog Flow')
                .describe(
                    'The kind of row the task starts from. It must be the kind the profile takes.\n\n\* `signal_report` - Signal Report\n\* `hog_flow` - Hog Flow'
                ),
            id: zod
                .string()
                .max(tasksCreateBodySourceOneIdMax)
                .describe('ID of that row. It must belong to the current project.'),
        })
        .optional()
        .describe('The row this task starts from, for profiles that take one. Requires `profile`.'),
    idempotency_key: zod
        .string()
        .max(tasksCreateBodyIdempotencyKeyMax)
        .optional()
        .describe(
            'Makes the request safe to retry. Sending the same key with the same body returns the task that the first request created. The same key with a different body is refused. Requires `profile`.'
        ),
})

/**
 * Retrieve a single task by ID.
 * @summary Get task
 */
export const tasksRetrievePathIdRegExp = new RegExp(
    '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
)

export const TasksRetrieveParams = () => zod.object({
    id: zod.string().regex(tasksRetrievePathIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Create a new task run and kick off the workflow. The response is the refreshed task with the created run under the top-level `run` key: read `run.id` for anything run-scoped, such as the run's stream and command endpoints. The top-level `id` is the task's, and `latest_run` mirrors `run` only as long as nothing newer starts — reading either of those as the created run is deprecated.
 * @summary Run task
 */
export const tasksRunCreatePathIdRegExp = new RegExp(
    '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
)

export const TasksRunCreateParams = () => zod.object({
    id: zod.string().regex(tasksRunCreatePathIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const TasksRunCreateHeader = () => zod.object({
    'X-PostHog-Warm-Retry': zod
        .string()
        .optional()
        .describe('Retry token from a warm_run_activation_unavailable response; prevents creating a replacement run.'),
})

export const tasksRunCreateBodyOneImportedMcpServersItemNameMax = 64

export const tasksRunCreateBodyOneImportedMcpServersItemUrlMax = 2048

export const tasksRunCreateBodyOneImportedMcpServersItemHeadersItemNameMax = 256

export const tasksRunCreateBodyOneImportedMcpServersItemHeadersItemValueMax = 4096

export const tasksRunCreateBodyOneRelayedMcpServersItemNameMax = 64

export const tasksRunCreateBodyOneModeDefault = `background`
export const tasksRunCreateBodyOneBranchMax = 255

export const tasksRunCreateBodyOnePendingUserArtifactIdsItemMax = 128

export const tasksRunCreateBodyTwoImportedMcpServersItemNameMax = 64

export const tasksRunCreateBodyTwoImportedMcpServersItemUrlMax = 2048

export const tasksRunCreateBodyTwoImportedMcpServersItemHeadersItemNameMax = 256

export const tasksRunCreateBodyTwoImportedMcpServersItemHeadersItemValueMax = 4096

export const tasksRunCreateBodyTwoRelayedMcpServersItemNameMax = 64

export const tasksRunCreateBodyTwoModeDefault = `background`
export const tasksRunCreateBodyTwoBranchMax = 255

export const tasksRunCreateBodyTwoPendingUserArtifactIdsItemMax = 128

export const tasksRunCreateBodyThreeModeDefault = `background`
export const tasksRunCreateBodyThreeBranchMax = 255

export const TasksRunCreateBody = () => zod.union([
    zod
        .object({
            imported_mcp_servers: zod
                .array(
                    zod
                        .object({
                            type: zod.enum(['http', 'sse']).describe('\* `http` - http\n\* `sse` - sse'),
                            name: zod.string().max(tasksRunCreateBodyOneImportedMcpServersItemNameMax),
                            url: zod.url().max(tasksRunCreateBodyOneImportedMcpServersItemUrlMax),
                            headers: zod
                                .array(
                                    zod.object({
                                        name: zod
                                            .string()
                                            .max(tasksRunCreateBodyOneImportedMcpServersItemHeadersItemNameMax),
                                        value: zod
                                            .string()
                                            .max(tasksRunCreateBodyOneImportedMcpServersItemHeadersItemValueMax),
                                    })
                                )
                                .optional(),
                        })
                        .describe("One client-imported MCP server, in the agent server's --mcpServers entry shape.")
                )
                .nullish()
                .describe(
                    'Local url-based MCP servers from the creating client (PostHog Desktop) to make available inside the cloud sandbox. Header values are treated as credentials: stored encrypted and never returned by the API.'
                ),
            relayed_mcp_servers: zod
                .array(
                    zod
                        .object({
                            name: zod.string().max(tasksRunCreateBodyOneRelayedMcpServersItemNameMax),
                        })
                        .describe(
                            'One desktop-only MCP server relayed into the run — a name only, never configuration.'
                        )
                )
                .nullish()
                .describe(
                    'Names of desktop-only MCP servers the creating client (PostHog Desktop) relays into the cloud sandbox over the durable event\/command channel. Names only — the server configuration (command, env, URL, headers) never crosses the wire.'
                ),
            rtk_enabled: zod
                .boolean()
                .nullish()
                .describe(
                    'Whether rtk command-output compression is enabled for this run. Omitted or null follows the server-side default (enabled); false opts this run out.'
                ),
            benjamin_enabled: zod
                .boolean()
                .nullish()
                .describe(
                    'Whether the Benjamin-Plus token-efficiency instruction applies to this run. Omitted or null lets the server decide from the feature flag; true or false pins the choice for this run.'
                ),
            claude_model_access: zod
                .union([
                    zod
                        .enum(['posthog-gateway', 'own-subscription'])
                        .describe('\* `posthog-gateway` - posthog-gateway\n\* `own-subscription` - own-subscription'),
                    zod.null(),
                ])
                .optional()
                .describe(
                    "How the Claude runtime pays for model use. 'own-subscription' makes the sandbox request a Claude token from whoever started the run; Desktop relays it interactively and an API key caller relays it unattended. The token is sent in flight and never stored on PostHog servers. Only PostHog Desktop and API keys can select 'own-subscription'; other callers get a 400. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.\n\n\* `posthog-gateway` - posthog-gateway\n\* `own-subscription` - own-subscription"
                ),
            codex_model_access: zod
                .union([
                    zod
                        .enum(['posthog-gateway', 'own-subscription'])
                        .describe('\* `posthog-gateway` - posthog-gateway\n\* `own-subscription` - own-subscription'),
                    zod.null(),
                ])
                .optional()
                .describe(
                    "How the Codex runtime pays for model use. 'own-subscription' makes the sandbox fetch a ChatGPT access token from the PostHog API, refreshed from the ChatGPT account the run owner connected in Desktop settings. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.\n\n\* `posthog-gateway` - posthog-gateway\n\* `own-subscription` - own-subscription"
                ),
            scheduled_at: zod
                .string()
                .nullish()
                .describe(
                    'Earliest start time for a one-off cloud run, in ISO 8601 format. Must be in the future and within 30 days. Times without an offset use UTC. Omit or send null to start immediately.'
                ),
            mode: zod
                .enum(['interactive', 'background'])
                .describe('\* `interactive` - interactive\n\* `background` - background')
                .default(tasksRunCreateBodyOneModeDefault)
                .describe(
                    "Execution mode: 'interactive' for user-connected runs, 'background' for autonomous runs\n\n\* `interactive` - interactive\n\* `background` - background"
                ),
            branch: zod
                .string()
                .max(tasksRunCreateBodyOneBranchMax)
                .nullish()
                .describe('Git branch to checkout in the sandbox'),
            resume_from_run_id: zod
                .string()
                .optional()
                .describe('ID of a previous run to resume from. Must belong to the same task.'),
            pending_user_message: zod
                .string()
                .optional()
                .describe('Initial or follow-up user message to include in the run prompt.'),
            pending_user_artifact_ids: zod
                .array(zod.string().max(tasksRunCreateBodyOnePendingUserArtifactIdsItemMax))
                .optional()
                .describe('Identifiers for staged task artifacts that should be attached to the initial run prompt.'),
            sandbox_environment_id: zod
                .string()
                .optional()
                .describe('Optional sandbox environment to apply for this cloud run.'),
            custom_image_id: zod
                .string()
                .optional()
                .describe(
                    "Optional custom base image for this cloud run's sandbox (Modal VM runtime only); takes precedence over the environment's image."
                ),
            pr_authorship_mode: zod
                .enum(['user', 'bot'])
                .describe('\* `user` - user\n\* `bot` - bot')
                .optional()
                .describe(
                    'Whether pull requests for this run should be authored by the user or the bot.\n\n\* `user` - user\n\* `bot` - bot'
                ),
            auto_publish: zod
                .boolean()
                .nullish()
                .describe(
                    'When true, the cloud run agent pushes its work and opens a draft pull request on completion without waiting for an explicit ask.'
                ),
            run_source: zod
                .enum(['manual', 'signal_report', 'agent'])
                .describe('\* `manual` - manual\n\* `signal_report` - signal_report\n\* `agent` - agent')
                .optional()
                .describe(
                    'High-level source that triggered this run, used to distinguish manual and signal-based cloud runs.\n\n\* `manual` - manual\n\* `signal_report` - signal_report\n\* `agent` - agent'
                ),
            signal_report_id: zod
                .string()
                .optional()
                .describe('Optional signal report identifier when this run was started from Inbox.'),
            runtime_adapter: zod
                .enum(['claude'])
                .describe('\* `claude` - claude')
                .describe(
                    "Agent runtime adapter to launch for this run. Must be 'claude' for Claude runtimes.\n\n\* `claude` - claude"
                ),
            model: zod.string().describe('LLM model identifier to run in the Claude runtime.'),
            reasoning_effort: zod
                .enum(['low', 'medium', 'high', 'xhigh', 'max', 'ultracode'])
                .describe(
                    '\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                )
                .optional()
                .describe(
                    'Reasoning effort to request for models that expose an effort control.\n\n\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                ),
            context_window: zod
                .enum(['200k', '1m'])
                .describe('\* `200k` - 200k\n\* `1m` - 1m')
                .optional()
                .describe(
                    'Context window size for models that support the 1M window.\n\n\* `200k` - 200k\n\* `1m` - 1m'
                ),
            fast_mode: zod.boolean().nullish().describe('Enable fast mode for models that support it.'),
            github_user_token: zod
                .string()
                .optional()
                .describe(
                    'Optional GitHub user token from PostHog Desktop for user-authored cloud pull requests. Prefer linking GitHub from Settings → Linked accounts so the server can manage tokens; this field remains supported for callers that still manage their own tokens.'
                ),
            initial_permission_mode: zod
                .enum(['default', 'acceptEdits', 'plan', 'bypassPermissions', 'auto'])
                .describe(
                    '\* `default` - default\n\* `acceptEdits` - acceptEdits\n\* `plan` - plan\n\* `bypassPermissions` - bypassPermissions\n\* `auto` - auto'
                )
                .optional()
                .describe(
                    'Initial permission mode for Claude runtimes.\n\n\* `default` - default\n\* `acceptEdits` - acceptEdits\n\* `plan` - plan\n\* `bypassPermissions` - bypassPermissions\n\* `auto` - auto'
                ),
        })
        .describe('Request body for creating a new task run'),
    zod
        .object({
            imported_mcp_servers: zod
                .array(
                    zod
                        .object({
                            type: zod.enum(['http', 'sse']).describe('\* `http` - http\n\* `sse` - sse'),
                            name: zod.string().max(tasksRunCreateBodyTwoImportedMcpServersItemNameMax),
                            url: zod.url().max(tasksRunCreateBodyTwoImportedMcpServersItemUrlMax),
                            headers: zod
                                .array(
                                    zod.object({
                                        name: zod
                                            .string()
                                            .max(tasksRunCreateBodyTwoImportedMcpServersItemHeadersItemNameMax),
                                        value: zod
                                            .string()
                                            .max(tasksRunCreateBodyTwoImportedMcpServersItemHeadersItemValueMax),
                                    })
                                )
                                .optional(),
                        })
                        .describe("One client-imported MCP server, in the agent server's --mcpServers entry shape.")
                )
                .nullish()
                .describe(
                    'Local url-based MCP servers from the creating client (PostHog Desktop) to make available inside the cloud sandbox. Header values are treated as credentials: stored encrypted and never returned by the API.'
                ),
            relayed_mcp_servers: zod
                .array(
                    zod
                        .object({
                            name: zod.string().max(tasksRunCreateBodyTwoRelayedMcpServersItemNameMax),
                        })
                        .describe(
                            'One desktop-only MCP server relayed into the run — a name only, never configuration.'
                        )
                )
                .nullish()
                .describe(
                    'Names of desktop-only MCP servers the creating client (PostHog Desktop) relays into the cloud sandbox over the durable event\/command channel. Names only — the server configuration (command, env, URL, headers) never crosses the wire.'
                ),
            rtk_enabled: zod
                .boolean()
                .nullish()
                .describe(
                    'Whether rtk command-output compression is enabled for this run. Omitted or null follows the server-side default (enabled); false opts this run out.'
                ),
            benjamin_enabled: zod
                .boolean()
                .nullish()
                .describe(
                    'Whether the Benjamin-Plus token-efficiency instruction applies to this run. Omitted or null lets the server decide from the feature flag; true or false pins the choice for this run.'
                ),
            claude_model_access: zod
                .union([
                    zod
                        .enum(['posthog-gateway', 'own-subscription'])
                        .describe('\* `posthog-gateway` - posthog-gateway\n\* `own-subscription` - own-subscription'),
                    zod.null(),
                ])
                .optional()
                .describe(
                    "How the Claude runtime pays for model use. 'own-subscription' makes the sandbox request a Claude token from whoever started the run; Desktop relays it interactively and an API key caller relays it unattended. The token is sent in flight and never stored on PostHog servers. Only PostHog Desktop and API keys can select 'own-subscription'; other callers get a 400. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.\n\n\* `posthog-gateway` - posthog-gateway\n\* `own-subscription` - own-subscription"
                ),
            codex_model_access: zod
                .union([
                    zod
                        .enum(['posthog-gateway', 'own-subscription'])
                        .describe('\* `posthog-gateway` - posthog-gateway\n\* `own-subscription` - own-subscription'),
                    zod.null(),
                ])
                .optional()
                .describe(
                    "How the Codex runtime pays for model use. 'own-subscription' makes the sandbox fetch a ChatGPT access token from the PostHog API, refreshed from the ChatGPT account the run owner connected in Desktop settings. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.\n\n\* `posthog-gateway` - posthog-gateway\n\* `own-subscription` - own-subscription"
                ),
            scheduled_at: zod
                .string()
                .nullish()
                .describe(
                    'Earliest start time for a one-off cloud run, in ISO 8601 format. Must be in the future and within 30 days. Times without an offset use UTC. Omit or send null to start immediately.'
                ),
            mode: zod
                .enum(['interactive', 'background'])
                .describe('\* `interactive` - interactive\n\* `background` - background')
                .default(tasksRunCreateBodyTwoModeDefault)
                .describe(
                    "Execution mode: 'interactive' for user-connected runs, 'background' for autonomous runs\n\n\* `interactive` - interactive\n\* `background` - background"
                ),
            branch: zod
                .string()
                .max(tasksRunCreateBodyTwoBranchMax)
                .nullish()
                .describe('Git branch to checkout in the sandbox'),
            resume_from_run_id: zod
                .string()
                .optional()
                .describe('ID of a previous run to resume from. Must belong to the same task.'),
            pending_user_message: zod
                .string()
                .optional()
                .describe('Initial or follow-up user message to include in the run prompt.'),
            pending_user_artifact_ids: zod
                .array(zod.string().max(tasksRunCreateBodyTwoPendingUserArtifactIdsItemMax))
                .optional()
                .describe('Identifiers for staged task artifacts that should be attached to the initial run prompt.'),
            sandbox_environment_id: zod
                .string()
                .optional()
                .describe('Optional sandbox environment to apply for this cloud run.'),
            custom_image_id: zod
                .string()
                .optional()
                .describe(
                    "Optional custom base image for this cloud run's sandbox (Modal VM runtime only); takes precedence over the environment's image."
                ),
            pr_authorship_mode: zod
                .enum(['user', 'bot'])
                .describe('\* `user` - user\n\* `bot` - bot')
                .optional()
                .describe(
                    'Whether pull requests for this run should be authored by the user or the bot.\n\n\* `user` - user\n\* `bot` - bot'
                ),
            auto_publish: zod
                .boolean()
                .nullish()
                .describe(
                    'When true, the cloud run agent pushes its work and opens a draft pull request on completion without waiting for an explicit ask.'
                ),
            run_source: zod
                .enum(['manual', 'signal_report', 'agent'])
                .describe('\* `manual` - manual\n\* `signal_report` - signal_report\n\* `agent` - agent')
                .optional()
                .describe(
                    'High-level source that triggered this run, used to distinguish manual and signal-based cloud runs.\n\n\* `manual` - manual\n\* `signal_report` - signal_report\n\* `agent` - agent'
                ),
            signal_report_id: zod
                .string()
                .optional()
                .describe('Optional signal report identifier when this run was started from Inbox.'),
            runtime_adapter: zod
                .enum(['codex'])
                .describe('\* `codex` - codex')
                .describe(
                    "Agent runtime adapter to launch for this run. Must be 'codex' for Codex runtimes.\n\n\* `codex` - codex"
                ),
            model: zod.string().describe('LLM model identifier to run in the Codex runtime.'),
            reasoning_effort: zod
                .enum(['low', 'medium', 'high', 'xhigh', 'max', 'ultracode'])
                .describe(
                    '\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                )
                .optional()
                .describe(
                    'Reasoning effort to request for models that expose an effort control.\n\n\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                ),
            context_window: zod
                .enum(['200k', '1m'])
                .describe('\* `200k` - 200k\n\* `1m` - 1m')
                .optional()
                .describe(
                    'Context window size for models that support the 1M window.\n\n\* `200k` - 200k\n\* `1m` - 1m'
                ),
            fast_mode: zod.boolean().nullish().describe('Enable fast mode for models that support it.'),
            github_user_token: zod
                .string()
                .optional()
                .describe(
                    'Optional GitHub user token from PostHog Desktop for user-authored cloud pull requests. Prefer linking GitHub from Settings → Linked accounts so the server can manage tokens; this field remains supported for callers that still manage their own tokens.'
                ),
            initial_permission_mode: zod
                .enum(['plan', 'auto', 'read-only', 'full-access'])
                .describe(
                    '\* `plan` - plan\n\* `auto` - auto\n\* `read-only` - read-only\n\* `full-access` - full-access'
                )
                .optional()
                .describe(
                    'Initial permission mode for Codex runtimes.\n\n\* `plan` - plan\n\* `auto` - auto\n\* `read-only` - read-only\n\* `full-access` - full-access'
                ),
        })
        .describe('Request body for creating a new task run'),
    zod.object({
        scheduled_at: zod
            .string()
            .nullish()
            .describe(
                'Earliest start time for a one-off cloud run, in ISO 8601 format. Must be in the future and within 30 days. Times without an offset use UTC. Omit or send null to start immediately.'
            ),
        model: zod.string().optional(),
        reasoning_effort: zod
            .enum(['low', 'medium', 'high', 'xhigh', 'max', 'ultracode'])
            .optional()
            .describe(
                '\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
            ),
        mode: zod
            .enum(['interactive', 'background'])
            .describe('\* `interactive` - interactive\n\* `background` - background')
            .default(tasksRunCreateBodyThreeModeDefault)
            .describe(
                "Execution mode: 'interactive' for user-connected runs, 'background' for autonomous runs\n\n\* `interactive` - interactive\n\* `background` - background"
            ),
        branch: zod
            .string()
            .max(tasksRunCreateBodyThreeBranchMax)
            .nullish()
            .describe('Git branch to checkout in the sandbox'),
        resume_from_run_id: zod
            .string()
            .optional()
            .describe('ID of a previous run to resume from. Must belong to the same task.'),
        pending_user_message: zod
            .string()
            .optional()
            .describe('Initial or follow-up user message to include in the run prompt.'),
        sandbox_environment_id: zod
            .string()
            .optional()
            .describe('Optional sandbox environment to apply for this cloud run.'),
        custom_image_id: zod
            .string()
            .optional()
            .describe(
                "Optional custom base image for this cloud run's sandbox (Modal VM runtime only); takes precedence over the environment's image."
            ),
        pr_authorship_mode: zod
            .enum(['user', 'bot'])
            .describe('\* `user` - user\n\* `bot` - bot')
            .optional()
            .describe(
                'Whether pull requests for this run should be authored by the user or the bot.\n\n\* `user` - user\n\* `bot` - bot'
            ),
        run_source: zod
            .enum(['manual', 'signal_report', 'agent'])
            .describe('\* `manual` - manual\n\* `signal_report` - signal_report\n\* `agent` - agent')
            .optional()
            .describe(
                'High-level source that triggered this run, used to distinguish manual and signal-based cloud runs.\n\n\* `manual` - manual\n\* `signal_report` - signal_report\n\* `agent` - agent'
            ),
        signal_report_id: zod
            .string()
            .optional()
            .describe('Optional signal report identifier when this run was started from Inbox.'),
        github_user_token: zod
            .string()
            .optional()
            .describe(
                'Optional GitHub user token from PostHog Desktop for user-authored cloud pull requests. Prefer linking GitHub from Settings → Linked accounts so the server can manage tokens; this field remains supported for callers that still manage their own tokens.'
            ),
    }),
])

/**
 * Get a list of runs for a specific task.
 * @summary List task runs
 */
export const TasksRunsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    task_id: zod.string(),
})

export const tasksRunsListQueryLimitDefault = 50
export const tasksRunsListQueryLimitMax = 100

export const tasksRunsListQueryOffsetDefault = 0
export const tasksRunsListQueryOffsetMin = 0

export const TasksRunsListQueryParams = () => zod.object({
    limit: zod
        .number()
        .min(1)
        .max(tasksRunsListQueryLimitMax)
        .default(tasksRunsListQueryLimitDefault)
        .describe('Number of results to return per page.'),
    offset: zod
        .number()
        .min(tasksRunsListQueryOffsetMin)
        .default(tasksRunsListQueryOffsetDefault)
        .describe('The initial index from which to return the results.'),
})

/**
 * Retrieve a single run for a specific task.
 * @summary Get task run
 */
export const TasksRunsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    task_id: zod.string(),
})

/**
 * Fetch the logs for a task run as JSONL. If the run resumes from another (state.resume_from_run_id), each ancestor's log is concatenated first (oldest ancestor → ... → this run) so resume consumers see a single continuous history. A resumed Pi run includes the earlier runs of its task session the same way, each preceded by a pi_run_started entry that names its run. For a live presence-gated run, the request marks the stream as watched before it reads the log, so events after the snapshot reach the live stream. A read with limit, after, event_types, exclude_types or output=json does not mark it. Pass tail_bytes to read only the latest turns first, add before to page back through older turns, or add start to read every entry after the ones a client holds. X-Log-Origin names the first run of the chain: indexes from responses with different origins do not match. With tail_bytes, a Pi run returns its full log without the X-Log headers. Without tail_bytes, pass start and limit to read the log in pages of entries, and after, event_types or exclude_types to read only the matching entries. The type of an entry is the sessionUpdate of a session/update notification, or else its notification method. Pass output=json to read a page as a JSON object. Pass view=thread to drop the duplicate tool response copy that a rendered conversation does not use. Pass scope=run to read only this run's own log.
 * @summary Get task run log entries
 */
export const TasksRunsLogEntriesRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    task_id: zod.string(),
})

export const tasksRunsLogEntriesRetrieveQueryBeforeMin = 0

export const tasksRunsLogEntriesRetrieveQueryLimitMax = 5000

export const tasksRunsLogEntriesRetrieveQueryOutputDefault = `jsonl`
export const tasksRunsLogEntriesRetrieveQueryScopeDefault = `chain`
export const tasksRunsLogEntriesRetrieveQueryStartMin = 0

export const tasksRunsLogEntriesRetrieveQueryViewDefault = `full`

export const TasksRunsLogEntriesRetrieveQueryParams = () => zod.object({
    after: zod.iso.datetime({ offset: true }).optional().describe('Only return events after this ISO8601 timestamp'),
    before: zod
        .number()
        .min(tasksRunsLogEntriesRetrieveQueryBeforeMin)
        .optional()
        .describe(
            'With tail_bytes, end the window before this entry index, so a client can page back through older turns: pass the X-Log-Offset of the oldest page it holds.'
        ),
    event_types: zod.string().min(1).optional().describe('Comma-separated list of event types to include'),
    exclude_types: zod.string().min(1).optional().describe('Comma-separated list of event types to exclude'),
    limit: zod
        .number()
        .min(1)
        .max(tasksRunsLogEntriesRetrieveQueryLimitMax)
        .optional()
        .describe(
            'Return at most this many entries from start, which defaults to 0. A page also stops before it passes 16 MiB, so it can hold fewer entries. X-Log-Offset is the index of the first entry, and X-Log-Count is the number of entries, counting only the matching entries when a filter is given. More entries remain while X-Log-Offset plus the number of returned entries is below X-Log-Count. Cannot be combined with tail_bytes or before.'
        ),
    output: zod
        .enum(['jsonl', 'json'])
        .default(tasksRunsLogEntriesRetrieveQueryOutputDefault)
        .describe(
            "'jsonl' returns the entries as JSONL text. 'json' returns a page read as a JSON object with entries, offset and count, for clients that read only JSON. Without limit, a JSON page holds at most 1000 entries. An entry that is not valid JSON comes back as an object with its text in unparseable_line. Cannot be combined with tail_bytes or before.\n\n\* `jsonl` - jsonl\n\* `json` - json"
        ),
    scope: zod
        .enum(['chain', 'run'])
        .default(tasksRunsLogEntriesRetrieveQueryScopeDefault)
        .describe(
            "'chain' returns the run's whole history: the logs of the runs it continues, oldest first, then its own log. 'run' returns only this run's own log. It applies to the full log, every slice and every page.\n\n\* `chain` - chain\n\* `run` - run"
        ),
    start: zod
        .number()
        .min(tasksRunsLogEntriesRetrieveQueryStartMin)
        .optional()
        .describe(
            'Return every entry from this index to the end, with no preamble, so a client that holds the entries before it can catch up after a disconnect: pass the X-Log-Count of its last read. With tail_bytes, when those entries are too large, the response holds the latest turns as tail_bytes alone returns them, and X-Log-Offset is greater than start. With after, event_types or exclude_types, the index counts only the matching entries.'
        ),
    tail_bytes: zod
        .number()
        .min(1)
        .optional()
        .describe(
            'Return only the latest turns of the log: the shortest suffix that starts at a user turn and holds at least this many bytes. The X-Log-Offset and X-Log-Count headers give the index of the first tail entry and the size of the full log. The slice starts with X-Log-Preamble earlier entries that still set run state, such as the run start, usage, mode, commands and open permission requests. X-Log-Turns-Before counts the user turns before the slice, so a client numbers turns the way the full log does.'
        ),
    view: zod
        .enum(['full', 'thread'])
        .default(tasksRunsLogEntriesRetrieveQueryViewDefault)
        .describe(
            "'full' returns every entry as stored. 'thread' drops the duplicate tool response copy in _meta.claudeCode.toolResponse and keeps only its decisionReason and message, for clients that render the conversation. It applies to the full log and to every slice.\n\n\* `full` - full\n\* `thread` - thread"
        ),
})

/**
 * Retrieve your per-project default AI run preferences, plus the resolved defaults a new run will use when no explicit runtime selection is sent (your preference over the project default).
 */
export const TasksMeConfigListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Set your per-project default AI run preferences; they override the project default wholesale. Send all fields as null to clear and inherit the project default.
 */
export const TasksMeConfigCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const TasksMeConfigCreateBody = () => zod
    .object({
        runtime: zod
            .union([zod.enum(['acp', 'pi']).describe('\* `acp` - ACP\n\* `pi` - Pi'), zod.null()])
            .optional()
            .describe(
                "Harness the default runs on: 'acp' for the Claude and Codex adapters, 'pi' for the Pi harness. Defaults to 'acp' when omitted.\n\n\* `acp` - ACP\n\* `pi` - Pi"
            ),
        runtime_adapter: zod
            .union([zod.enum(['claude', 'codex']).describe('\* `claude` - claude\n\* `codex` - codex'), zod.null()])
            .optional()
            .describe(
                "Default agent runtime adapter for new task runs. Use 'claude' for the Claude runtime or 'codex' for the Codex runtime. Must be set together with `model`, and must be null when `runtime` is 'pi'.\n\n\* `claude` - claude\n\* `codex` - codex"
            ),
        model: zod
            .string()
            .nullish()
            .describe(
                'Default LLM model identifier for new task runs. Must be set together with `runtime_adapter` on the ACP harness, and is required on its own for a Pi default.'
            ),
        reasoning_effort: zod
            .union([
                zod
                    .enum(['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultracode'])
                    .describe(
                        '\* `off` - off\n\* `minimal` - minimal\n\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                    ),
                zod.null(),
            ])
            .optional()
            .describe(
                "Default reasoning effort for models that expose an effort control. A Pi default stores a Pi thinking level here, which also allows 'off' and 'minimal'.\n\n\* `off` - off\n\* `minimal` - minimal\n\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode"
            ),
    })
    .describe(
        'The default AI run selection stored at team or user level.\n\nWrite payload for the tasks config endpoints and the `ai_run_preferences` block of\ntheir responses. What a complete selection is depends on the harness: an ACP default\nsets `runtime_adapter` and `model` together, a Pi default sets `model` alone. Send\nevery field as null to clear a stored preference.'
    )

/**
 * Set your personal instructions, which PostHog cloud agents load in Tasks runs you start, after the project instructions. Autonomous runs never get them. Anyone who continues a task you started can see them, so leave out anything private. Send an empty string to clear.
 */
export const TasksMeConfigAgentInstructionsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const tasksMeConfigAgentInstructionsCreateBodyAgentInstructionsMax = 20000

export const TasksMeConfigAgentInstructionsCreateBody = () => zod
    .object({
        agent_instructions: zod
            .string()
            .max(tasksMeConfigAgentInstructionsCreateBodyAgentInstructionsMax)
            .describe(
                'Markdown instructions that PostHog cloud agents read in every eligible Tasks run, the same way a local agent reads AGENTS.md. Send an empty string to clear.'
            ),
    })
    .describe('Markdown instructions that PostHog cloud agents load as their user-level AGENTS.md in Tasks runs.')

/**
 * Retrieve the project-wide default AI run preferences for task runs.
 */
export const TasksConfigListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const TasksConfigListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

/**
 * Set the project-wide default AI run preferences applied to task runs created without an explicit runtime selection. Send all fields as null to clear.
 */
export const TasksConfigCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const TasksConfigCreateBody = () => zod
    .object({
        runtime: zod
            .union([zod.enum(['acp', 'pi']).describe('\* `acp` - ACP\n\* `pi` - Pi'), zod.null()])
            .optional()
            .describe(
                "Harness the default runs on: 'acp' for the Claude and Codex adapters, 'pi' for the Pi harness. Defaults to 'acp' when omitted.\n\n\* `acp` - ACP\n\* `pi` - Pi"
            ),
        runtime_adapter: zod
            .union([zod.enum(['claude', 'codex']).describe('\* `claude` - claude\n\* `codex` - codex'), zod.null()])
            .optional()
            .describe(
                "Default agent runtime adapter for new task runs. Use 'claude' for the Claude runtime or 'codex' for the Codex runtime. Must be set together with `model`, and must be null when `runtime` is 'pi'.\n\n\* `claude` - claude\n\* `codex` - codex"
            ),
        model: zod
            .string()
            .nullish()
            .describe(
                'Default LLM model identifier for new task runs. Must be set together with `runtime_adapter` on the ACP harness, and is required on its own for a Pi default.'
            ),
        reasoning_effort: zod
            .union([
                zod
                    .enum(['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultracode'])
                    .describe(
                        '\* `off` - off\n\* `minimal` - minimal\n\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode'
                    ),
                zod.null(),
            ])
            .optional()
            .describe(
                "Default reasoning effort for models that expose an effort control. A Pi default stores a Pi thinking level here, which also allows 'off' and 'minimal'.\n\n\* `off` - off\n\* `minimal` - minimal\n\* `low` - low\n\* `medium` - medium\n\* `high` - high\n\* `xhigh` - xhigh\n\* `max` - max\n\* `ultracode` - ultracode"
            ),
    })
    .describe(
        'The default AI run selection stored at team or user level.\n\nWrite payload for the tasks config endpoints and the `ai_run_preferences` block of\ntheir responses. What a complete selection is depends on the harness: an ACP default\nsets `runtime_adapter` and `model` together, a Pi default sets `model` alone. Send\nevery field as null to clear a stored preference.'
    )

/**
 * Set the project instructions that PostHog cloud agents load as their user-level AGENTS.md in every eligible Tasks run, including autonomous runs. Send an empty string to clear.
 */
export const TasksConfigAgentInstructionsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const tasksConfigAgentInstructionsCreateBodyAgentInstructionsMax = 20000

export const TasksConfigAgentInstructionsCreateBody = () => zod
    .object({
        agent_instructions: zod
            .string()
            .max(tasksConfigAgentInstructionsCreateBodyAgentInstructionsMax)
            .describe(
                'Markdown instructions that PostHog cloud agents read in every eligible Tasks run, the same way a local agent reads AGENTS.md. Send an empty string to clear.'
            ),
    })
    .describe('Markdown instructions that PostHog cloud agents load as their user-level AGENTS.md in Tasks runs.')

/**
 * Return the models a task run may use, with the reasoning efforts each one supports. Derived from the live LLM gateway catalogue, so a newly released model appears without a client change. An empty list means the gateway is unreachable — clients should fall back to their own default rather than treating it as 'no models exist'. Each model is marked with whether the project's plan allows it.
 * @summary List available models
 */
export const TasksModelsRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const tasksModelsRetrieveQueryIncludeUnofferedDefault = false

export const TasksModelsRetrieveQueryParams = () => zod.object({
    include_unoffered: zod
        .boolean()
        .default(tasksModelsRetrieveQueryIncludeUnofferedDefault)
        .describe(
            "Also list the models a run may still use that no picker offers, such as older versions of a model family. Each row's `offered` field tells the two apart. Defaults to false."
        ),
})

/**
 * Team routing rules that steer agent repo selection (`RepoRoutingRule`).
 *
 * The same rows the Slack `/posthog rules` commands manage; the repo selection agent
 * reads them ordered by priority when picking a repository for a task. Rules whose
 * repository is not connected to the project are ignored at selection time, so a
 * stale rule is inert rather than harmful — which is why writes here don't check the
 * connected-repository list (the UI constrains the picker to connected repos anyway).
 */
export const TasksRepoRoutingRulesListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Team routing rules that steer agent repo selection (`RepoRoutingRule`).
 *
 * The same rows the Slack `/posthog rules` commands manage; the repo selection agent
 * reads them ordered by priority when picking a repository for a task. Rules whose
 * repository is not connected to the project are ignored at selection time, so a
 * stale rule is inert rather than harmful — which is why writes here don't check the
 * connected-repository list (the UI constrains the picker to connected repos anyway).
 */
export const TasksRepoRoutingRulesCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const tasksRepoRoutingRulesCreateBodyRuleTextMax = 300

export const tasksRepoRoutingRulesCreateBodyRepositoryMax = 255

export const TasksRepoRoutingRulesCreateBody = () => zod.object({
    rule_text: zod
        .string()
        .max(tasksRepoRoutingRulesCreateBodyRuleTextMax)
        .describe(
            "Plain-text description of the requests that should route to the repository, e.g. 'anything about the internal dashboard'. At most 300 characters."
        ),
    repository: zod
        .string()
        .max(tasksRepoRoutingRulesCreateBodyRepositoryMax)
        .describe("Target repository as owner\/repo, e.g. 'posthog\/posthog.com'."),
})

/**
 * Team routing rules that steer agent repo selection (`RepoRoutingRule`).
 *
 * The same rows the Slack `/posthog rules` commands manage; the repo selection agent
 * reads them ordered by priority when picking a repository for a task. Rules whose
 * repository is not connected to the project are ignored at selection time, so a
 * stale rule is inert rather than harmful — which is why writes here don't check the
 * connected-repository list (the UI constrains the picker to connected repos anyway).
 */
export const TasksRepoRoutingRulesPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this repo routing rule.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const tasksRepoRoutingRulesPartialUpdateBodyRuleTextMax = 300

export const tasksRepoRoutingRulesPartialUpdateBodyRepositoryMax = 255

export const TasksRepoRoutingRulesPartialUpdateBody = () => zod.object({
    rule_text: zod
        .string()
        .max(tasksRepoRoutingRulesPartialUpdateBodyRuleTextMax)
        .optional()
        .describe(
            "Plain-text description of the requests that should route to the repository, e.g. 'anything about the internal dashboard'. At most 300 characters."
        ),
    repository: zod
        .string()
        .max(tasksRepoRoutingRulesPartialUpdateBodyRepositoryMax)
        .optional()
        .describe("Target repository as owner\/repo, e.g. 'posthog\/posthog.com'."),
})

/**
 * Team routing rules that steer agent repo selection (`RepoRoutingRule`).
 *
 * The same rows the Slack `/posthog rules` commands manage; the repo selection agent
 * reads them ordered by priority when picking a repository for a task. Rules whose
 * repository is not connected to the project are ignored at selection time, so a
 * stale rule is inert rather than harmful — which is why writes here don't check the
 * connected-repository list (the UI constrains the picker to connected repos anyway).
 */
export const TasksRepoRoutingRulesDestroyParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this repo routing rule.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})
