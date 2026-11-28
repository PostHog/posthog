/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Change the project's auto-approval settings. Only the fields sent change. Needs the manager level, because Broadcast decides who gets asked to review.
 */
export const codeReviewApprovalsProjectSettingsPartialUpdateBodyBroadcastSlackChannelIdMax = 64

export const codeReviewApprovalsProjectSettingsPartialUpdateBodyBroadcastSlackChannelNameMax = 255

export const CodeReviewApprovalsProjectSettingsPartialUpdateBody = /* @__PURE__ */ zod.object({
    broadcast_enabled: zod
        .boolean()
        .optional()
        .describe(
            'Whether every repository of the project may send pull requests to broadcast_slack_channel_id for people to review, through `stamp --allow-broadcast`, review requests with allow_broadcast set to true, and pull request links posted in the channel. A repository with broadcast_enabled set to false stays out, and one set to true uses its own channel. Turning it on needs a channel. Defaults to false.'
        ),
    broadcast_slack_channel_id: zod
        .string()
        .max(codeReviewApprovalsProjectSettingsPartialUpdateBodyBroadcastSlackChannelIdMax)
        .optional()
        .describe(
            "Slack channel ID, such as 'C0123456789', where auto-approval posts pull requests of the project's repositories that need a person to review. It uses the project's Slack integration, which must be able to post in the channel. Blank when no channel is set."
        ),
    broadcast_slack_channel_name: zod
        .string()
        .max(codeReviewApprovalsProjectSettingsPartialUpdateBodyBroadcastSlackChannelNameMax)
        .optional()
        .describe(
            "Display name of the Slack channel in broadcast_slack_channel_id, without the '#'. Letters, digits, '-' and '_' only, up to 80 characters, like a Slack channel name. Shown in replies only, so a stale name does not change where requests go."
        ),
})

/**
 * Per-repository auto-approval settings: enable or disable review, GitHub App installation, policy overrides.
 */
export const codeReviewApprovalsRepositoriesCreateBodyRoutingForkLabelsMaxOne = 50

export const codeReviewApprovalsRepositoriesCreateBodyBroadcastSlackChannelIdMax = 64

export const codeReviewApprovalsRepositoriesCreateBodyBroadcastSlackChannelNameMax = 255

export const CodeReviewApprovalsRepositoriesCreateBody = /* @__PURE__ */ zod
    .object({
        provider: zod
            .string()
            .optional()
            .describe(
                "SCM provider this config talks to. Defaults to 'github'. Set on create only, an update ignores it."
            ),
        repository: zod
            .string()
            .describe("Repository full name, e.g. 'PostHog\/posthog'. Set on create only, an update ignores it."),
        enabled: zod
            .boolean()
            .optional()
            .describe('Whether auto-approval actively reviews pull requests for this repo.'),
        digest_enabled: zod
            .boolean()
            .optional()
            .describe('Whether merged PRs on this repo are captured for the daily Slack digest.'),
        review_mode: zod
            .enum(['all', 'label'])
            .describe('\* `all` - All pull requests\n\* `label` - Labeled pull requests')
            .optional()
            .describe(
                "When reviews run: 'label' reviews only pull requests carrying the trigger label (the default), mirroring the Action's opt-in flow; 'all' reviews every pull request.\n\n\* `all` - All pull requests\n\* `label` - Labeled pull requests"
            ),
        trigger_label: zod
            .string()
            .optional()
            .describe("Pull request label that triggers a review when review_mode is 'label'. Defaults to 'stamphog'."),
        routing_mode: zod
            .enum(['off', 'always', 'fallback'])
            .describe('\* `off` - Off\n\* `always` - Always\n\* `fallback` - When auto-approval does not approve')
            .optional()
            .describe(
                "When auto-approval requests reviews from the code owners in the repository's owners.yaml: 'off' (the default) never; 'always' when a pull request opens ready for review or is marked ready; 'fallback' only when auto-approval does not approve, where an approval requests only the owners of sensitive and new paths.\n\n\* `off` - Off\n\* `always` - Always\n\* `fallback` - When auto-approval does not approve"
            ),
        routing_fork_labels: zod
            .record(zod.string(), zod.string().max(codeReviewApprovalsRepositoriesCreateBodyRoutingForkLabelsMaxOne))
            .optional()
            .describe(
                "On fork pull requests, routing adds the mapped label instead of requesting a review from the team, so an outside author cannot notify it. Keys are owners.yaml team slugs such as 'team-devex', values are GitHub label names. A team with no entry gets a review request as usual. Sending the field replaces the whole map, and an empty object removes every label."
            ),
        review_on_clean_external_review: zod
            .boolean()
            .optional()
            .describe(
                "Whether a clean PostHog Review run on a pull request that opened or was marked ready starts a silent auto-approval review of that head, whatever review_mode says. A silent review posts only an approval: any other verdict is stored and nothing is written to the pull request. Only for review_mode 'label' in a repository where PostHog Review runs automatic reviews: 'all' refuses it, and setting review_mode to 'all' turns it off. With routing_mode 'fallback', a head waits for that silent review before routing. Defaults to false."
            ),
        broadcast_enabled: zod
            .boolean()
            .nullish()
            .describe(
                "Whether this repository's pull requests may go to a Slack channel for people to review, through `stamp --allow-broadcast`, review requests with allow_broadcast set to true, and pull request links posted in the channel. Null, the default, follows the project settings. True uses this repository's own broadcast_slack_channel_id instead and needs one. False keeps the repository out even when the project turns Broadcast on."
            ),
        broadcast_slack_channel_id: zod
            .string()
            .max(codeReviewApprovalsRepositoriesCreateBodyBroadcastSlackChannelIdMax)
            .optional()
            .describe(
                "Slack channel ID, such as 'C0123456789', where auto-approval posts pull requests that need a person to review. Used only while broadcast_enabled is true. It uses the project's Slack integration, which must be able to post in the channel. Blank when no channel is set."
            ),
        broadcast_slack_channel_name: zod
            .string()
            .max(codeReviewApprovalsRepositoriesCreateBodyBroadcastSlackChannelNameMax)
            .optional()
            .describe(
                "Display name of the Slack channel in broadcast_slack_channel_id, without the '#'. Letters, digits, '-' and '_' only, up to 80 characters, like a Slack channel name. Shown in replies only, so a stale name does not change where requests go."
            ),
    })
    .describe(
        "Input shape for creating\/updating a repo config.\n\nSeparate from the read serializer because the contract is an output shape: it carries a\nrequired id, which a create request has no way to supply. Same split as visual_review's\ninput serializers.\n\ninstallation_id is deliberately absent: it may only ever be set by the verified\nsync_installation flow, which proves the caller owns the installation before binding it. A\nclient-supplied value on this path is ignored, so a manually created config carries no\ninstallation and simply won't resolve webhooks until synced."
    )

/**
 * Per-repository auto-approval settings: enable or disable review, GitHub App installation, policy overrides.
 */
export const codeReviewApprovalsRepositoriesUpdateBodyRoutingForkLabelsMaxOne = 50

export const codeReviewApprovalsRepositoriesUpdateBodyBroadcastSlackChannelIdMax = 64

export const codeReviewApprovalsRepositoriesUpdateBodyBroadcastSlackChannelNameMax = 255

export const CodeReviewApprovalsRepositoriesUpdateBody = /* @__PURE__ */ zod
    .object({
        provider: zod
            .string()
            .optional()
            .describe(
                "SCM provider this config talks to. Defaults to 'github'. Set on create only, an update ignores it."
            ),
        repository: zod
            .string()
            .describe("Repository full name, e.g. 'PostHog\/posthog'. Set on create only, an update ignores it."),
        enabled: zod
            .boolean()
            .optional()
            .describe('Whether auto-approval actively reviews pull requests for this repo.'),
        digest_enabled: zod
            .boolean()
            .optional()
            .describe('Whether merged PRs on this repo are captured for the daily Slack digest.'),
        review_mode: zod
            .enum(['all', 'label'])
            .describe('\* `all` - All pull requests\n\* `label` - Labeled pull requests')
            .optional()
            .describe(
                "When reviews run: 'label' reviews only pull requests carrying the trigger label (the default), mirroring the Action's opt-in flow; 'all' reviews every pull request.\n\n\* `all` - All pull requests\n\* `label` - Labeled pull requests"
            ),
        trigger_label: zod
            .string()
            .optional()
            .describe("Pull request label that triggers a review when review_mode is 'label'. Defaults to 'stamphog'."),
        routing_mode: zod
            .enum(['off', 'always', 'fallback'])
            .describe('\* `off` - Off\n\* `always` - Always\n\* `fallback` - When auto-approval does not approve')
            .optional()
            .describe(
                "When auto-approval requests reviews from the code owners in the repository's owners.yaml: 'off' (the default) never; 'always' when a pull request opens ready for review or is marked ready; 'fallback' only when auto-approval does not approve, where an approval requests only the owners of sensitive and new paths.\n\n\* `off` - Off\n\* `always` - Always\n\* `fallback` - When auto-approval does not approve"
            ),
        routing_fork_labels: zod
            .record(zod.string(), zod.string().max(codeReviewApprovalsRepositoriesUpdateBodyRoutingForkLabelsMaxOne))
            .optional()
            .describe(
                "On fork pull requests, routing adds the mapped label instead of requesting a review from the team, so an outside author cannot notify it. Keys are owners.yaml team slugs such as 'team-devex', values are GitHub label names. A team with no entry gets a review request as usual. Sending the field replaces the whole map, and an empty object removes every label."
            ),
        review_on_clean_external_review: zod
            .boolean()
            .optional()
            .describe(
                "Whether a clean PostHog Review run on a pull request that opened or was marked ready starts a silent auto-approval review of that head, whatever review_mode says. A silent review posts only an approval: any other verdict is stored and nothing is written to the pull request. Only for review_mode 'label' in a repository where PostHog Review runs automatic reviews: 'all' refuses it, and setting review_mode to 'all' turns it off. With routing_mode 'fallback', a head waits for that silent review before routing. Defaults to false."
            ),
        broadcast_enabled: zod
            .boolean()
            .nullish()
            .describe(
                "Whether this repository's pull requests may go to a Slack channel for people to review, through `stamp --allow-broadcast`, review requests with allow_broadcast set to true, and pull request links posted in the channel. Null, the default, follows the project settings. True uses this repository's own broadcast_slack_channel_id instead and needs one. False keeps the repository out even when the project turns Broadcast on."
            ),
        broadcast_slack_channel_id: zod
            .string()
            .max(codeReviewApprovalsRepositoriesUpdateBodyBroadcastSlackChannelIdMax)
            .optional()
            .describe(
                "Slack channel ID, such as 'C0123456789', where auto-approval posts pull requests that need a person to review. Used only while broadcast_enabled is true. It uses the project's Slack integration, which must be able to post in the channel. Blank when no channel is set."
            ),
        broadcast_slack_channel_name: zod
            .string()
            .max(codeReviewApprovalsRepositoriesUpdateBodyBroadcastSlackChannelNameMax)
            .optional()
            .describe(
                "Display name of the Slack channel in broadcast_slack_channel_id, without the '#'. Letters, digits, '-' and '_' only, up to 80 characters, like a Slack channel name. Shown in replies only, so a stale name does not change where requests go."
            ),
    })
    .describe(
        "Input shape for creating\/updating a repo config.\n\nSeparate from the read serializer because the contract is an output shape: it carries a\nrequired id, which a create request has no way to supply. Same split as visual_review's\ninput serializers.\n\ninstallation_id is deliberately absent: it may only ever be set by the verified\nsync_installation flow, which proves the caller owns the installation before binding it. A\nclient-supplied value on this path is ignored, so a manually created config carries no\ninstallation and simply won't resolve webhooks until synced."
    )

/**
 * Per-repository auto-approval settings: enable or disable review, GitHub App installation, policy overrides.
 */
export const codeReviewApprovalsRepositoriesPartialUpdateBodyRoutingForkLabelsMaxOne = 50

export const codeReviewApprovalsRepositoriesPartialUpdateBodyBroadcastSlackChannelIdMax = 64

export const codeReviewApprovalsRepositoriesPartialUpdateBodyBroadcastSlackChannelNameMax = 255

export const CodeReviewApprovalsRepositoriesPartialUpdateBody = /* @__PURE__ */ zod
    .object({
        provider: zod
            .string()
            .optional()
            .describe(
                "SCM provider this config talks to. Defaults to 'github'. Set on create only, an update ignores it."
            ),
        repository: zod
            .string()
            .optional()
            .describe("Repository full name, e.g. 'PostHog\/posthog'. Set on create only, an update ignores it."),
        enabled: zod
            .boolean()
            .optional()
            .describe('Whether auto-approval actively reviews pull requests for this repo.'),
        digest_enabled: zod
            .boolean()
            .optional()
            .describe('Whether merged PRs on this repo are captured for the daily Slack digest.'),
        review_mode: zod
            .enum(['all', 'label'])
            .describe('\* `all` - All pull requests\n\* `label` - Labeled pull requests')
            .optional()
            .describe(
                "When reviews run: 'label' reviews only pull requests carrying the trigger label (the default), mirroring the Action's opt-in flow; 'all' reviews every pull request.\n\n\* `all` - All pull requests\n\* `label` - Labeled pull requests"
            ),
        trigger_label: zod
            .string()
            .optional()
            .describe("Pull request label that triggers a review when review_mode is 'label'. Defaults to 'stamphog'."),
        routing_mode: zod
            .enum(['off', 'always', 'fallback'])
            .describe('\* `off` - Off\n\* `always` - Always\n\* `fallback` - When auto-approval does not approve')
            .optional()
            .describe(
                "When auto-approval requests reviews from the code owners in the repository's owners.yaml: 'off' (the default) never; 'always' when a pull request opens ready for review or is marked ready; 'fallback' only when auto-approval does not approve, where an approval requests only the owners of sensitive and new paths.\n\n\* `off` - Off\n\* `always` - Always\n\* `fallback` - When auto-approval does not approve"
            ),
        routing_fork_labels: zod
            .record(
                zod.string(),
                zod.string().max(codeReviewApprovalsRepositoriesPartialUpdateBodyRoutingForkLabelsMaxOne)
            )
            .optional()
            .describe(
                "On fork pull requests, routing adds the mapped label instead of requesting a review from the team, so an outside author cannot notify it. Keys are owners.yaml team slugs such as 'team-devex', values are GitHub label names. A team with no entry gets a review request as usual. Sending the field replaces the whole map, and an empty object removes every label."
            ),
        review_on_clean_external_review: zod
            .boolean()
            .optional()
            .describe(
                "Whether a clean PostHog Review run on a pull request that opened or was marked ready starts a silent auto-approval review of that head, whatever review_mode says. A silent review posts only an approval: any other verdict is stored and nothing is written to the pull request. Only for review_mode 'label' in a repository where PostHog Review runs automatic reviews: 'all' refuses it, and setting review_mode to 'all' turns it off. With routing_mode 'fallback', a head waits for that silent review before routing. Defaults to false."
            ),
        broadcast_enabled: zod
            .boolean()
            .nullish()
            .describe(
                "Whether this repository's pull requests may go to a Slack channel for people to review, through `stamp --allow-broadcast`, review requests with allow_broadcast set to true, and pull request links posted in the channel. Null, the default, follows the project settings. True uses this repository's own broadcast_slack_channel_id instead and needs one. False keeps the repository out even when the project turns Broadcast on."
            ),
        broadcast_slack_channel_id: zod
            .string()
            .max(codeReviewApprovalsRepositoriesPartialUpdateBodyBroadcastSlackChannelIdMax)
            .optional()
            .describe(
                "Slack channel ID, such as 'C0123456789', where auto-approval posts pull requests that need a person to review. Used only while broadcast_enabled is true. It uses the project's Slack integration, which must be able to post in the channel. Blank when no channel is set."
            ),
        broadcast_slack_channel_name: zod
            .string()
            .max(codeReviewApprovalsRepositoriesPartialUpdateBodyBroadcastSlackChannelNameMax)
            .optional()
            .describe(
                "Display name of the Slack channel in broadcast_slack_channel_id, without the '#'. Letters, digits, '-' and '_' only, up to 80 characters, like a Slack channel name. Shown in replies only, so a stale name does not change where requests go."
            ),
    })
    .describe(
        "Input shape for creating\/updating a repo config.\n\nSeparate from the read serializer because the contract is an output shape: it carries a\nrequired id, which a create request has no way to supply. Same split as visual_review's\ninput serializers.\n\ninstallation_id is deliberately absent: it may only ever be set by the verified\nsync_installation flow, which proves the caller owns the installation before binding it. A\nclient-supplied value on this path is ignored, so a manually created config carries no\ninstallation and simply won't resolve webhooks until synced."
    )

/**
 * Turn reviews on for a repository from the project's connected GitHub installations. Creates the repo config, or turns an existing one back on. Needs the editor level on code review auto-approval.
 */
export const CodeReviewApprovalsRepositoriesAddRepositoryCreateBody = /* @__PURE__ */ zod
    .object({
        repository: zod
            .string()
            .describe(
                "Repository full name, e.g. 'PostHog\/posthog'. It must be in one of the project's connected GitHub installations, as available_repositories lists them. A repository the project already has is turned back on."
            ),
    })
    .describe('Request body for turning reviews on for a repository from a connected installation.')

/**
 * Per-repository auto-approval settings: enable or disable review, GitHub App installation, policy overrides.
 */
export const codeReviewApprovalsRepositoriesSyncInstallationCreateBodyInstallationIdDefault = ``

export const CodeReviewApprovalsRepositoriesSyncInstallationCreateBody = /* @__PURE__ */ zod
    .object({
        installation_id: zod
            .string()
            .default(codeReviewApprovalsRepositoriesSyncInstallationCreateBodyInstallationIdDefault)
            .describe(
                "GitHub App installation ID from the fresh-install Setup URL redirect. Optional: absent or blank means discover the caller's installations from the OAuth code instead (authorize-first flow). The id is not trusted on its own — ownership is always proven via the code."
            ),
        code: zod
            .string()
            .describe(
                "GitHub user-to-server OAuth code from the post-install redirect (present when the App has 'Request user authorization during installation' enabled). Exchanged server-side to prove the caller owns the installation before its repos are bound."
            ),
        state: zod
            .string()
            .describe(
                "Signed state token minted by install_info and round-tripped through GitHub's install redirect. Binds the callback to the team and user that started the flow, so a stolen installation_id + code can't be replayed against another team's session."
            ),
    })
    .describe(
        "Request body for binding a GitHub App installation to the current team.\n\nAlways requires the user-to-server OAuth ``code`` (the ownership proof) and the ``state`` token.\n``installation_id`` is optional: when present (the fresh-install redirect) exactly that installation\nis verified and synced; when absent or blank (the authorize-first redirect) the caller's accessible\ninstallations are discovered server-side from the code, so the client never has to supply a\nforgeable id."
    )

/**
 * History of auto-approval review runs, filterable by repository, PR number, and status, plus manual review requests.
 */

export const codeReviewApprovalsRunsCreateBodyAllowBroadcastDefault = false
export const codeReviewApprovalsRunsCreateBodyNoteDefault = ``
export const codeReviewApprovalsRunsCreateBodyNoteMax = 200

export const CodeReviewApprovalsRunsCreateBody = /* @__PURE__ */ zod
    .object({
        repository: zod
            .string()
            .describe(
                "Full name of the GitHub repository, e.g. 'PostHog\/posthog'. It must be connected and enabled for auto-approval."
            ),
        pr_number: zod.number().min(1).describe('Pull request number on GitHub.'),
        allow_broadcast: zod
            .boolean()
            .default(codeReviewApprovalsRunsCreateBodyAllowBroadcastDefault)
            .describe(
                "Also ask people to review. Auto-approval reviews first. When it does not approve, it posts the pull request to the repository's Slack channel for people to review. When it approves, nothing is posted. The repository must have broadcasting turned on. Asking again returns the request that is already active. Only set it when the user asks for people to review."
            ),
        note: zod
            .string()
            .max(codeReviewApprovalsRunsCreateBodyNoteMax)
            .default(codeReviewApprovalsRunsCreateBodyNoteDefault)
            .describe(
                'A short note for the people who review, shown in Slack only and never on GitHub. Needs allow_broadcast set to true. A request that is already active keeps its note.'
            ),
    })
    .describe('Request body for asking auto-approval to review one pull request.')
