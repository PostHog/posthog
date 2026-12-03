/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 2 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Search the public channels, and the private channels the person allowed, of the person this run is for. Direct messages are never searched. Each page has at most 20 messages.
 * @summary Search Slack as the person this run is for
 */
export const SlackUserSearchParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const slackUserSearchQueryAfterMin = 0

export const slackUserSearchQueryCursorMax = 500

export const slackUserSearchQueryQueryMax = 500

export const SlackUserSearchQueryParams = () => zod.object({
    after: zod
        .number()
        .min(slackUserSearchQueryAfterMin)
        .optional()
        .describe('Unix timestamp in seconds. Only messages posted after this time are returned.'),
    cursor: zod
        .string()
        .min(1)
        .max(slackUserSearchQueryCursorMax)
        .optional()
        .describe('The next_cursor value of the previous page. Leave it out for the first page.'),
    query: zod
        .string()
        .min(1)
        .max(slackUserSearchQueryQueryMax)
        .describe(
            'What to search for in Slack. A `<@U…>` mention finds messages that mention that person. Words find messages about them, by meaning and by keyword.'
        ),
})

/**
 * Read a whole thread with its reactions, as the person this run is for can see it. Returns 403 when the person's Slack account link does not allow channel history.
 * @summary Read a Slack thread as the person this run is for
 */
export const SlackUserThreadParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const slackUserThreadQueryChannelIdMax = 40

export const slackUserThreadQueryChannelIdRegExp = new RegExp('^[CG][A-Z0-9]+$')
export const slackUserThreadQueryTsMax = 32

export const slackUserThreadQueryTsRegExp = new RegExp('^\\d+\\.\\d+$')

export const SlackUserThreadQueryParams = () => zod.object({
    channel_id: zod
        .string()
        .min(1)
        .max(slackUserThreadQueryChannelIdMax)
        .regex(slackUserThreadQueryChannelIdRegExp)
        .describe('Slack ID of the channel, as a search result gives it.'),
    ts: zod
        .string()
        .min(1)
        .max(slackUserThreadQueryTsMax)
        .regex(slackUserThreadQueryTsRegExp)
        .describe('Slack timestamp of any message in the thread, as a search result gives it.'),
})
