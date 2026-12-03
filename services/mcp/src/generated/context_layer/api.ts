/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 10 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * The channel's page path. When the channel has no page yet, responds with the canonical path to create it at and `exists: false`.
 * @summary Resolve a channel's wiki page
 */
export const ContextLayerAgentChannelPagesRetrieveParams = () => zod.object({
    channel_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Stage a page deletion in this dream's draft
 */
export const ContextLayerAgentDreamDeletionsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const contextLayerAgentDreamDeletionsCreateBodyPathMax = 512

export const contextLayerAgentDreamDeletionsCreateBodyBaseHeadMax = 64

export const ContextLayerAgentDreamDeletionsCreateBody = () => zod.object({
    path: zod
        .string()
        .max(contextLayerAgentDreamDeletionsCreateBodyPathMax)
        .describe('Repo-relative Markdown path of the page to delete.'),
    base_head: zod
        .string()
        .max(contextLayerAgentDreamDeletionsCreateBodyBaseHeadMax)
        .describe('The head_sha returned when reading the page you are deleting.'),
})

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Read a wiki page
 */
export const ContextLayerAgentDreamPagesRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const contextLayerAgentDreamPagesRetrieveQueryHeadShaMax = 64

export const contextLayerAgentDreamPagesRetrieveQueryLimitMax = 12000

export const contextLayerAgentDreamPagesRetrieveQueryOffsetDefault = 0
export const contextLayerAgentDreamPagesRetrieveQueryOffsetMin = 0

export const ContextLayerAgentDreamPagesRetrieveQueryParams = () => zod.object({
    head_sha: zod
        .string()
        .min(1)
        .max(contextLayerAgentDreamPagesRetrieveQueryHeadShaMax)
        .optional()
        .describe('Head from the first chunk. Required for continuation. A changed head returns 409.'),
    limit: zod
        .number()
        .min(1)
        .max(contextLayerAgentDreamPagesRetrieveQueryLimitMax)
        .optional()
        .describe('Maximum characters to read. Omit for the full page.'),
    offset: zod
        .number()
        .min(contextLayerAgentDreamPagesRetrieveQueryOffsetMin)
        .default(contextLayerAgentDreamPagesRetrieveQueryOffsetDefault)
        .describe('Character offset from next_offset.'),
    path: zod.string().min(1).describe('Repo-relative Markdown path of the page to read.'),
})

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Stage a page in this dream's draft
 */
export const ContextLayerAgentDreamPagesUpdateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const contextLayerAgentDreamPagesUpdateBodyPathMax = 512

export const contextLayerAgentDreamPagesUpdateBodyContentMax = 1000000

export const contextLayerAgentDreamPagesUpdateBodyBaseHeadMax = 64

export const ContextLayerAgentDreamPagesUpdateBody = () => zod
    .object({
        path: zod
            .string()
            .max(contextLayerAgentDreamPagesUpdateBodyPathMax)
            .describe(
                "Repo-relative Markdown path inside the wiki's structure, for example `projects\/12\/spaces\/general.md`."
            ),
        content: zod
            .string()
            .max(contextLayerAgentDreamPagesUpdateBodyContentMax)
            .describe('The complete Markdown content for the page.'),
        base_head: zod
            .string()
            .max(contextLayerAgentDreamPagesUpdateBodyBaseHeadMax)
            .describe('The head_sha returned when reading the page, or from the page list for a new page.'),
    })
    .describe('Request body for creating or replacing one wiki page.')

/**
 * Land every staged page as tonight's dream merge commit. Nothing lands when any check fails.
 * @summary Publish this dream's draft
 */
export const ContextLayerAgentDreamPublishCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const contextLayerAgentDreamPublishCreateBodySummaryMax = 10000

export const ContextLayerAgentDreamPublishCreateBody = () => zod.object({
    summary: zod
        .string()
        .max(contextLayerAgentDreamPublishCreateBodySummaryMax)
        .describe('The run summary: what changed and why, each deletion with its reason, and any wiki-miss lines.'),
})

/**
 * Structure errors (category `lint`), which block publishing, and health findings for the current head with this dream's draft applied.
 * @summary Check the wiki with this dream's draft
 */
export const ContextLayerAgentDreamReportRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Every page path at the current head, with pages this dream staged added and staged deletions removed.
 * @summary List wiki pages with this dream's draft
 */
export const ContextLayerAgentDreamTreeRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const contextLayerAgentDreamTreeRetrieveQuerySearchMax = 200

export const ContextLayerAgentDreamTreeRetrieveQueryParams = () => zod.object({
    search: zod
        .string()
        .min(1)
        .max(contextLayerAgentDreamTreeRetrieveQuerySearchMax)
        .optional()
        .describe('Only list pages whose path or content contains this text, ignoring case.'),
})

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Read a wiki page
 */
export const ContextLayerAgentPagesRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const contextLayerAgentPagesRetrieveQueryHeadShaMax = 64

export const contextLayerAgentPagesRetrieveQueryLimitMax = 12000

export const contextLayerAgentPagesRetrieveQueryOffsetDefault = 0
export const contextLayerAgentPagesRetrieveQueryOffsetMin = 0

export const ContextLayerAgentPagesRetrieveQueryParams = () => zod.object({
    head_sha: zod
        .string()
        .min(1)
        .max(contextLayerAgentPagesRetrieveQueryHeadShaMax)
        .optional()
        .describe('Head from the first chunk. Required for continuation. A changed head returns 409.'),
    limit: zod
        .number()
        .min(1)
        .max(contextLayerAgentPagesRetrieveQueryLimitMax)
        .optional()
        .describe('Maximum characters to read. Omit for the full page.'),
    offset: zod
        .number()
        .min(contextLayerAgentPagesRetrieveQueryOffsetMin)
        .default(contextLayerAgentPagesRetrieveQueryOffsetDefault)
        .describe('Character offset from next_offset.'),
    path: zod.string().min(1).describe('Repo-relative Markdown path of the page to read.'),
})

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Create or replace a wiki page
 */
export const ContextLayerAgentPagesUpdateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const contextLayerAgentPagesUpdateBodyPathMax = 512

export const contextLayerAgentPagesUpdateBodyContentMax = 1000000

export const ContextLayerAgentPagesUpdateBody = () => zod
    .object({
        path: zod
            .string()
            .max(contextLayerAgentPagesUpdateBodyPathMax)
            .describe(
                "Repo-relative Markdown path inside the wiki's structure, for example `projects\/12\/spaces\/general.md`."
            ),
        content: zod
            .string()
            .max(contextLayerAgentPagesUpdateBodyContentMax)
            .describe('The complete Markdown content for the page.'),
        base_head: zod
            .string()
            .nullish()
            .describe(
                'Optimistic-concurrency guard: the head sha the edit is based on. A moved head is rejected with 409 and the current head; omit to write unguarded.'
            ),
    })
    .describe('Request body for creating or replacing one wiki page.')

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Propose a shared wiki edit for human review
 */
export const ContextLayerAgentProposalsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const contextLayerAgentProposalsCreateBodyPathMax = 512

export const contextLayerAgentProposalsCreateBodyContentMax = 1000000

export const contextLayerAgentProposalsCreateBodyBaseHeadMax = 64

export const ContextLayerAgentProposalsCreateBody = () => zod
    .object({
        path: zod
            .string()
            .max(contextLayerAgentProposalsCreateBodyPathMax)
            .describe(
                "Repo-relative Markdown path inside the wiki's structure, for example `projects\/12\/spaces\/general.md`."
            ),
        content: zod
            .string()
            .max(contextLayerAgentProposalsCreateBodyContentMax)
            .describe('The complete Markdown content for the page.'),
        base_head: zod
            .string()
            .max(contextLayerAgentProposalsCreateBodyBaseHeadMax)
            .describe('The head_sha returned when reading the page. Required to bind the proposed edit.'),
    })
    .describe('Request body for creating or replacing one wiki page.')
