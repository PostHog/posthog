/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 27 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

export const ListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

export const createBodyNameMax = 64

export const createBodyMemberNoticeOneMessageMax = 1000

export const createBodyMemberNoticeOneActionOneLabelMax = 40

export const createBodyMemberNoticeOneActionOneUrlMax = 2000

export const createBodyIpRestrictionsItemMax = 64

export const createBodyIpRestrictionsMax = 100

export const CreateBody = () => zod.object({
    name: zod.string().max(createBodyNameMax).describe('Name of the organization.'),
    logo_media_id: zod.string().nullish(),
    enforce_2fa: zod.boolean().nullish(),
    enforce_verified_domains: zod
        .boolean()
        .nullish()
        .describe(
            'When True, logins, signups, and invites for this organization are restricted to email addresses on its verified domains.'
        ),
    enforce_exclusive_membership: zod
        .boolean()
        .optional()
        .describe(
            "When True and the organization has member governance, its members can't belong to any other organization."
        ),
    members_can_invite: zod.boolean().nullish(),
    members_can_create_projects: zod
        .boolean()
        .nullish()
        .describe(
            'When True, organization members (below admin) are allowed to create new projects. Admins and owners can always create projects.'
        ),
    members_can_use_personal_api_keys: zod.boolean().optional(),
    members_can_see_org_members: zod
        .boolean()
        .optional()
        .describe(
            'When False, members (below admin) only see themselves in the members list and only project members in access control.'
        ),
    allow_publicly_shared_resources: zod.boolean().optional(),
    read_only_mcp_access: zod
        .boolean()
        .nullish()
        .describe(
            "When True, requests through the PostHog MCP server can read but not change this organization's data."
        ),
    member_notice: zod
        .union([
            zod.object({
                message: zod
                    .string()
                    .max(createBodyMemberNoticeOneMessageMax)
                    .describe(
                        'HTML shown in the banner. Supports formatting tags and links (<b>, <strong>, <i>, <em>, <u>, <s>, <code>, <br>, <p>, <span>, <ul>, <ol>, <li>, <a href>). Other tags, styles and scripts are removed.'
                    ),
                action: zod
                    .union([
                        zod.object({
                            label: zod
                                .string()
                                .max(createBodyMemberNoticeOneActionOneLabelMax)
                                .describe('Text on the button shown next to the notice.'),
                            url: zod
                                .url()
                                .max(createBodyMemberNoticeOneActionOneUrlMax)
                                .describe('Link the button opens in a new tab. Must use http or https.'),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe('Optional link button shown on the right of the banner.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Notice shown in a banner to every member of the organization. Set to null to remove it.'),
    is_ai_data_processing_approved: zod.boolean().nullish(),
    is_ai_training_opted_in: zod
        .boolean()
        .nullish()
        .describe('When True, this organization allows its data to be used to train PostHog AI models.'),
    default_anonymize_ips: zod
        .boolean()
        .optional()
        .describe("Default setting for 'Discard client IP data' for new projects in this organization."),
    default_role_id: zod
        .string()
        .nullish()
        .describe('ID of the role to automatically assign to new members joining the organization'),
    ip_restrictions: zod
        .array(zod.string().max(createBodyIpRestrictionsItemMax))
        .max(createBodyIpRestrictionsMax)
        .optional()
        .describe('IP addresses and CIDR blocks allowed to access this organization. Empty means every IP is allowed.'),
    ip_restrictions_enabled: zod
        .boolean()
        .optional()
        .describe('When False, the IP allowlist is kept but not enforced.'),
})

export const RetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this organization.'),
})

export const PartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this organization.'),
})

export const partialUpdateBodyNameMax = 64

export const partialUpdateBodyMemberNoticeOneMessageMax = 1000

export const partialUpdateBodyMemberNoticeOneActionOneLabelMax = 40

export const partialUpdateBodyMemberNoticeOneActionOneUrlMax = 2000

export const partialUpdateBodyIpRestrictionsItemMax = 64

export const partialUpdateBodyIpRestrictionsMax = 100

export const PartialUpdateBody = () => zod.object({
    name: zod.string().max(partialUpdateBodyNameMax).optional().describe('Name of the organization.'),
    logo_media_id: zod.string().nullish(),
    enforce_2fa: zod.boolean().nullish(),
    enforce_verified_domains: zod
        .boolean()
        .nullish()
        .describe(
            'When True, logins, signups, and invites for this organization are restricted to email addresses on its verified domains.'
        ),
    enforce_exclusive_membership: zod
        .boolean()
        .optional()
        .describe(
            "When True and the organization has member governance, its members can't belong to any other organization."
        ),
    members_can_invite: zod.boolean().nullish(),
    members_can_create_projects: zod
        .boolean()
        .nullish()
        .describe(
            'When True, organization members (below admin) are allowed to create new projects. Admins and owners can always create projects.'
        ),
    members_can_use_personal_api_keys: zod.boolean().optional(),
    members_can_see_org_members: zod
        .boolean()
        .optional()
        .describe(
            'When False, members (below admin) only see themselves in the members list and only project members in access control.'
        ),
    allow_publicly_shared_resources: zod.boolean().optional(),
    read_only_mcp_access: zod
        .boolean()
        .nullish()
        .describe(
            "When True, requests through the PostHog MCP server can read but not change this organization's data."
        ),
    member_notice: zod
        .union([
            zod.object({
                message: zod
                    .string()
                    .max(partialUpdateBodyMemberNoticeOneMessageMax)
                    .describe(
                        'HTML shown in the banner. Supports formatting tags and links (<b>, <strong>, <i>, <em>, <u>, <s>, <code>, <br>, <p>, <span>, <ul>, <ol>, <li>, <a href>). Other tags, styles and scripts are removed.'
                    ),
                action: zod
                    .union([
                        zod.object({
                            label: zod
                                .string()
                                .max(partialUpdateBodyMemberNoticeOneActionOneLabelMax)
                                .describe('Text on the button shown next to the notice.'),
                            url: zod
                                .url()
                                .max(partialUpdateBodyMemberNoticeOneActionOneUrlMax)
                                .describe('Link the button opens in a new tab. Must use http or https.'),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe('Optional link button shown on the right of the banner.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Notice shown in a banner to every member of the organization. Set to null to remove it.'),
    is_ai_data_processing_approved: zod.boolean().nullish(),
    is_ai_training_opted_in: zod
        .boolean()
        .nullish()
        .describe('When True, this organization allows its data to be used to train PostHog AI models.'),
    default_anonymize_ips: zod
        .boolean()
        .optional()
        .describe("Default setting for 'Discard client IP data' for new projects in this organization."),
    default_role_id: zod
        .string()
        .nullish()
        .describe('ID of the role to automatically assign to new members joining the organization'),
    ip_restrictions: zod
        .array(zod.string().max(partialUpdateBodyIpRestrictionsItemMax))
        .max(partialUpdateBodyIpRestrictionsMax)
        .optional()
        .describe('IP addresses and CIDR blocks allowed to access this organization. Empty means every IP is allowed.'),
    ip_restrictions_enabled: zod
        .boolean()
        .optional()
        .describe('When False, the IP allowlist is kept but not enforced.'),
})

export const MembersListParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

export const MembersListQueryParams = () => zod.object({
    email_domain: zod
        .string()
        .optional()
        .describe('Only return members whose email address is on this domain (case-insensitive).'),
    levels: zod
        .string()
        .optional()
        .describe('Comma-separated membership levels to return, e.g. `1,8`. Levels are 1 member, 8 admin, 15 owner.'),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    order: zod.string().optional().describe('Sort order. Defaults to `-joined_at`.'),
    outside_verified_domains: zod
        .boolean()
        .optional()
        .describe(
            "When `true`, only return members whose email domain is not one of the organization's verified domains — the members who would lose access under verified-domain enforcement."
        ),
    search: zod
        .string()
        .optional()
        .describe(
            "Match against member `first_name`, `last_name`, and `email`. Returns exact (case-insensitive substring) matches only; if no exact match exists, returns similar (fuzzy trigram — typos, prefix-as-you-type) matches instead. Each result's `search_match_type` is `exact` or `similar`. Capped at 200 characters."
        ),
})

export const MembersGithubLoginRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
    user__uuid: zod.string(),
})

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const RolesListParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

export const RolesListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const RolesRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this role.'),
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const RolesRoleMembershipsListParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
    role_id: zod.string(),
})

export const RolesRoleMembershipsListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

export const AdvancedActivityLogsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const advancedActivityLogsListQueryActivitiesDefault = []
export const advancedActivityLogsListQueryClientsDefault = []
export const advancedActivityLogsListQueryFollowDefault = false
export const advancedActivityLogsListQueryIncludeValuesDefault = false
export const advancedActivityLogsListQueryIpAddressesDefault = []
export const advancedActivityLogsListQueryItemIdsDefault = []
export const advancedActivityLogsListQueryOrderingDefault = `-created_at`

export const advancedActivityLogsListQueryPageSizeDefault = 100
export const advancedActivityLogsListQueryPageSizeMax = 1000

export const advancedActivityLogsListQueryScopesDefault = []
export const advancedActivityLogsListQueryTeamIdsDefault = []
export const advancedActivityLogsListQueryUsersDefault = []

export const AdvancedActivityLogsListQueryParams = () => zod.object({
    activities: zod
        .array(zod.string())
        .default(advancedActivityLogsListQueryActivitiesDefault)
        .describe('Filter by activity types (e.g. \"created\", \"updated\", \"deleted\").'),
    clients: zod
        .array(zod.string())
        .default(advancedActivityLogsListQueryClientsDefault)
        .describe(
            "Filter by API clients that generated the activity (the x-posthog-client header, or 'scout:<skill_name>' for a scout run)."
        ),
    cursor: zod.string().optional().describe('The pagination cursor value.'),
    detail_filters: zod
        .string()
        .optional()
        .describe(
            'JSON-encoded map of `detail` field paths to {operation, value} filters. Allowed operations: exact, contains, in.'
        ),
    end_date: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe(
            'Upper bound on `created_at` (inclusive), as an ISO 8601 timestamp with a UTC offset, such as `2026-01-15T11:30:00Z`.'
        ),
    follow: zod
        .boolean()
        .default(advancedActivityLogsListQueryFollowDefault)
        .describe(
            'Keep the next link valid after the last entry, so the same cursor can be re-polled as new entries arrive. Only applies with oldest-first ordering. When following, stop on an empty results list rather than on a null next link.'
        ),
    hogql_filter: zod.string().optional().describe('Reserved for future HogQL-based filtering.'),
    include_values: zod
        .boolean()
        .default(advancedActivityLogsListQueryIncludeValuesDefault)
        .describe(
            'Include the previous and new values of changed fields. Only applies when schema is ocsf. Values can contain the content of the changed object, which makes responses larger and sends that content to your security tool.'
        ),
    ip_addresses: zod
        .array(zod.string())
        .default(advancedActivityLogsListQueryIpAddressesDefault)
        .describe(
            'Filter by client IP addresses. Accepts exact IPv4\/IPv6 values or wildcard patterns using `\*` (e.g. `203.0.113.\*`). Multiple entries are OR-combined.'
        ),
    is_system: zod.boolean().nullish().describe('When set, filters rows authored by the system (no user).'),
    item_ids: zod
        .array(zod.string())
        .default(advancedActivityLogsListQueryItemIdsDefault)
        .describe('Filter by the `item_id` of the affected resource(s).'),
    ordering: zod
        .string()
        .min(1)
        .default(advancedActivityLogsListQueryOrderingDefault)
        .describe(
            'Sort by when the entry was created. Defaults to newest first. Use created_at for oldest first when polling for new entries, so a saved cursor picks up where the last request stopped.\n\n\* `-created_at` - -created_at\n\* `created_at` - created_at'
        ),
    page: zod
        .number()
        .min(1)
        .optional()
        .describe(
            'Page number for pagination. When provided, uses page-based pagination ordered by most recent first.'
        ),
    page_size: zod
        .number()
        .min(1)
        .max(advancedActivityLogsListQueryPageSizeMax)
        .default(advancedActivityLogsListQueryPageSizeDefault)
        .describe('Number of results per page (default: 100, max: 1000).'),
    schema: zod
        .enum(['ocsf'])
        .optional()
        .describe(
            'Response format. Set to ocsf to return Open Cybersecurity Schema Framework events for ingestion into a security tool. Omit for the default PostHog format.\n\n\* `ocsf` - ocsf'
        ),
    scopes: zod
        .array(zod.string())
        .default(advancedActivityLogsListQueryScopesDefault)
        .describe('Filter by activity scopes (e.g. \"FeatureFlag\", \"Insight\").'),
    search_text: zod.string().optional().describe('Free-text search across the `detail` JSON column.'),
    start_date: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe(
            'Lower bound on `created_at` (inclusive), as an ISO 8601 timestamp with a UTC offset, such as `2026-01-15T10:30:00Z`.'
        ),
    team_ids: zod
        .array(zod.number())
        .default(advancedActivityLogsListQueryTeamIdsDefault)
        .describe(
            'Filter by project (team) IDs. Only honored on the organization-scoped endpoint; ignored on the project-scoped endpoint.'
        ),
    users: zod
        .array(zod.string())
        .default(advancedActivityLogsListQueryUsersDefault)
        .describe('Filter by users who performed the activity (user UUIDs).'),
    was_impersonated: zod
        .boolean()
        .nullish()
        .describe('When set, filters rows where the actor was impersonating another user.'),
})

export const AdvancedActivityLogsAvailableFiltersRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const ApprovalPoliciesListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const ApprovalPoliciesListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

export const ApprovalPoliciesRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this approval policy.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const ChangeRequestsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const ChangeRequestsListQueryParams = () => zod.object({
    action_key: zod.string().optional(),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    requester: zod.number().optional(),
    resource_id: zod.string().optional(),
    resource_type: zod.string().optional(),
    state: zod.array(zod.string()).optional().describe('Multiple values may be separated by commas.'),
})

export const ChangeRequestsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this change request.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Approve a change request.
 * If quorum is reached, automatically applies the change immediately.
 */
export const ChangeRequestsApproveCreateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this change request.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const ChangeRequestsApproveCreateBody = () => zod.object({
    reason: zod.string().optional().describe('Optional note recorded with the approval vote explaining the decision.'),
})

/**
 * Reject a change request.
 */
export const ChangeRequestsRejectCreateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this change request.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const ChangeRequestsRejectCreateBody = () => zod.object({
    reason: zod
        .string()
        .describe(
            'Reason for rejecting the change request. Required — recorded with the rejection vote and shown to the requester.'
        ),
})

export const CommentsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const CommentsListQueryParams = () => zod.object({
    completed: zod
        .enum(['any', 'open', 'completed'])
        .optional()
        .describe(
            "When kind=task, restrict to open (incomplete) or completed tasks. Ignored when kind is not 'task'. Defaults to 'any' (no filter).\n\n\* `any` - any\n\* `open` - open\n\* `completed` - completed"
        ),
    created_by: zod.number().optional().describe('Filter by the numeric ID of the user who wrote the comment.'),
    cursor: zod.string().optional().describe('The pagination cursor value.'),
    item_id: zod.string().min(1).optional().describe('Filter by the ID of the resource being commented on.'),
    kind: zod
        .enum(['any', 'comment', 'task'])
        .optional()
        .describe(
            "Filter by comment kind. 'task' returns only items intentionally created as actionable. 'comment' excludes tasks. Defaults to 'any' (no filter).\n\n\* `any` - any\n\* `comment` - comment\n\* `task` - task"
        ),
    scope: zod
        .string()
        .min(1)
        .optional()
        .describe(
            'Filter by resource type (e.g. Dashboard, FeatureFlag, Insight, Replay). Support-ticket scopes (Ticket, conversations_ticket) additionally require ticket API scope access.'
        ),
    search: zod.string().min(1).optional().describe('Full-text search within comment content.'),
    source_comment: zod.string().min(1).optional().describe('Filter replies to a specific parent comment.'),
    task_id: zod
        .string()
        .optional()
        .describe('Owning task for task, task_artifact, task_preview, task_browser, and canvas comment scopes.'),
})

/**
 * Create a comment.
 *
 * Support messages are deduplicated: an identical message from the same author on the same
 * ticket within a short window returns the original comment with a 200 instead of creating a
 * second one, and a 409 while a concurrent request is still creating it.
 */
export const CommentsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const commentsCreateBodyScopeMax = 79

export const commentsCreateBodyIsTaskDefault = false
export const commentsCreateBodyItemIdMax = 72

export const CommentsCreateBody = () => zod.object({
    scope: zod.string().max(commentsCreateBodyScopeMax).optional(),
    item_context: zod
        .unknown()
        .optional()
        .describe('Metadata for the comment target, anchor, thread state, and owning task.'),
    deleted: zod.boolean().nullish(),
    mentions: zod.array(zod.number()).optional(),
    slug: zod.string().optional(),
    is_task: zod
        .boolean()
        .default(commentsCreateBodyIsTaskDefault)
        .describe(
            'Whether this comment is an actionable task that can be marked complete. Tasks render with a checkbox in the UI and can be filtered as a separate kind. Cannot be set on replies (source_comment) or emoji reactions. Immutable after creation.'
        ),
    content: zod.string().nullish(),
    rich_content: zod.unknown().optional(),
    item_id: zod.string().max(commentsCreateBodyItemIdMax).nullish(),
    source_comment: zod.string().nullish(),
})

export const CommentsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this comment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Mirror this discussion thread to a Slack channel. Posts the comment (and its existing replies) as a new Slack thread; later replies on either side sync across. A discussion mirrors to exactly one Slack thread: re-calling with the same channel returns the existing mirror; a different channel is a 400 naming the existing one. 409 while a concurrent send is in flight. 404 when the feature is not enabled for the team. Only the person who started a ticket discussion can send it (403), and it cannot go to a channel shared with another Slack workspace (400). 429 when the Slack integration has made too many channel lookups in the last minute.
 */
export const CommentsSendToSlackCreateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this comment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const commentsSendToSlackCreateBodyChannelIdMax = 255

export const CommentsSendToSlackCreateBody = () => zod.object({
    integration_id: zod.number().describe("ID of the Slack integration (kind='slack') whose bot posts the thread."),
    channel_id: zod
        .string()
        .max(commentsSendToSlackCreateBodyChannelIdMax)
        .describe(
            "Slack channel ID to create the mirrored thread in. The bot must be a member of the channel. The channel's display name is resolved server-side."
        ),
})

export const CommentsThreadRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this comment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Undo link_slack_thread on a discussion's opening comment: stop syncing the Slack thread and remove the discussion it created, opening comment and replies. The thread stays in Slack and can be linked again. 400 for a discussion that wasn't linked from an existing thread. 403 for anyone but the person who linked it or an organization admin. 404 when the feature is not enabled for the team.
 */
export const CommentsUnlinkSlackThreadCreateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this comment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const CommentsCountRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Start a discussion from a Slack thread that already exists. The thread's first message becomes the discussion's opening comment, and its replies are imported shortly after. From then on, replies on either side sync across, as for a discussion sent with send_to_slack. A Slack thread can back only one discussion, so linking a thread that already syncs is a 400. 404 when the feature is not enabled for the team.
 */
export const CommentsLinkSlackThreadCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const commentsLinkSlackThreadCreateBodyScopeMax = 79

export const commentsLinkSlackThreadCreateBodyItemIdMax = 72

export const commentsLinkSlackThreadCreateBodyUrlMax = 2048

export const commentsLinkSlackThreadCreateBodyUrlRegExp = new RegExp(
    '^\\s\*https:\/\/([A-Za-z0-9-]+\\.)\*slack\\.com\/archives\/[A-Z0-9]+\/p\\d{16}\/?([?#]\\S\*)?\\s\*$'
)

export const CommentsLinkSlackThreadCreateBody = () => zod.object({
    scope: zod
        .string()
        .max(commentsLinkSlackThreadCreateBodyScopeMax)
        .describe('Resource type the discussion is attached to (e.g. Ticket).'),
    item_id: zod
        .string()
        .max(commentsLinkSlackThreadCreateBodyItemIdMax)
        .describe('ID of the resource the discussion is attached to.'),
    integration_id: zod
        .number()
        .describe("ID of the Slack integration (kind='slack') whose bot reads and replies in the thread."),
    url: zod
        .string()
        .max(commentsLinkSlackThreadCreateBodyUrlMax)
        .regex(commentsLinkSlackThreadCreateBodyUrlRegExp)
        .describe(
            "Slack message link (Copy link in Slack) to the thread's first message or any reply in it. The bot must be a member of the channel."
        ),
})

/**
 * Get the authenticated user's pinned sidebar tabs, configured homepage and Today dashboard for the current team. Pass `@me` as the UUID.
 */
export const UserHomeSettingsRetrieveParams = () => zod.object({
    uuid: zod.string(),
})

/**
 * Update the authenticated user's pinned sidebar tabs, homepage and/or Today dashboard for the current team. Pass `@me` as the UUID. Send `tabs` to replace the pinned tab list, `homepage` to set the home destination (any PostHog URL — dashboard, insight, search results, scene), and `primary_dashboard` to choose the user's own Today dashboard. Any field may be omitted to leave it unchanged; sending `homepage: null` or `{}` clears the homepage.
 */
export const UserHomeSettingsPartialUpdateParams = () => zod.object({
    uuid: zod.string(),
})

export const UserHomeSettingsPartialUpdateBody = () => zod.object({
    tabs: zod
        .array(
            zod.object({
                id: zod
                    .string()
                    .optional()
                    .describe('Stable identifier for the tab. Generated client-side; safe to omit on create.'),
                pathname: zod
                    .string()
                    .optional()
                    .describe(
                        'URL pathname the tab points at — for example `\/project\/123\/dashboard\/45` or `\/project\/123\/insights`. Combined with `search` and `hash` to reconstruct the destination.'
                    ),
                search: zod
                    .string()
                    .optional()
                    .describe(
                        'Query string portion of the URL, including the leading `?`. Empty string when there is no query.'
                    ),
                hash: zod
                    .string()
                    .optional()
                    .describe(
                        'Fragment portion of the URL, including the leading `#`. Empty string when there is no fragment.'
                    ),
                title: zod
                    .string()
                    .optional()
                    .describe(
                        'Default tab title derived from the destination scene. Used when `customTitle` is not set.'
                    ),
                customTitle: zod
                    .string()
                    .nullish()
                    .describe('Optional user-provided title that overrides `title` in the navigation UI.'),
                iconType: zod
                    .string()
                    .optional()
                    .describe(
                        'Icon key shown next to the tab in the sidebar — for example `dashboard`, `insight`, `blank`.'
                    ),
                sceneId: zod
                    .string()
                    .nullish()
                    .describe(
                        'Scene identifier resolved from the pathname when known — used by the frontend for icon\/title hints.'
                    ),
                sceneKey: zod
                    .string()
                    .nullish()
                    .describe(
                        'Scene key (logic key) for the destination, paired with `sceneParams` for deeper routing context.'
                    ),
                sceneParams: zod
                    .unknown()
                    .optional()
                    .describe(
                        'Free-form scene parameters captured at pin time, used by the frontend to rehydrate the destination.'
                    ),
                pinned: zod
                    .boolean()
                    .optional()
                    .describe('Whether this entry is pinned. Always coerced to true on save — pass true or omit.'),
            })
        )
        .optional()
        .describe(
            'Ordered list of pinned navigation tabs shown in the sidebar for the authenticated user within the current team. Send the full list to replace the existing pins; omit to leave them unchanged.'
        ),
    homepage: zod
        .union([
            zod.object({
                id: zod
                    .string()
                    .optional()
                    .describe('Stable identifier for the tab. Generated client-side; safe to omit on create.'),
                pathname: zod
                    .string()
                    .optional()
                    .describe(
                        'URL pathname the tab points at — for example `\/project\/123\/dashboard\/45` or `\/project\/123\/insights`. Combined with `search` and `hash` to reconstruct the destination.'
                    ),
                search: zod
                    .string()
                    .optional()
                    .describe(
                        'Query string portion of the URL, including the leading `?`. Empty string when there is no query.'
                    ),
                hash: zod
                    .string()
                    .optional()
                    .describe(
                        'Fragment portion of the URL, including the leading `#`. Empty string when there is no fragment.'
                    ),
                title: zod
                    .string()
                    .optional()
                    .describe(
                        'Default tab title derived from the destination scene. Used when `customTitle` is not set.'
                    ),
                customTitle: zod
                    .string()
                    .nullish()
                    .describe('Optional user-provided title that overrides `title` in the navigation UI.'),
                iconType: zod
                    .string()
                    .optional()
                    .describe(
                        'Icon key shown next to the tab in the sidebar — for example `dashboard`, `insight`, `blank`.'
                    ),
                sceneId: zod
                    .string()
                    .nullish()
                    .describe(
                        'Scene identifier resolved from the pathname when known — used by the frontend for icon\/title hints.'
                    ),
                sceneKey: zod
                    .string()
                    .nullish()
                    .describe(
                        'Scene key (logic key) for the destination, paired with `sceneParams` for deeper routing context.'
                    ),
                sceneParams: zod
                    .unknown()
                    .optional()
                    .describe(
                        'Free-form scene parameters captured at pin time, used by the frontend to rehydrate the destination.'
                    ),
                pinned: zod
                    .boolean()
                    .optional()
                    .describe('Whether this entry is pinned. Always coerced to true on save — pass true or omit.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe(
            "Tab descriptor for the user's chosen home page — the destination opened when they click the PostHog logo or hit `\/`. Set to a tab descriptor to pick a homepage, send `null` or `{}` to clear it and fall back to the project default."
        ),
    primary_dashboard: zod
        .number()
        .nullish()
        .describe(
            "ID of the dashboard on the user's Today page in the current project. Setting it, or sending `null` for no dashboard, applies to this user only and replaces the project's `primary_dashboard` for them. The dashboard must belong to the current project and be visible to the user."
        ),
})
