// AUTO-GENERATED from products/slack_app/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/slack_app/api'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const SlackUserSearchSchema = () => {
    const SlackUserSearchQueryParams = orvalSchemas.SlackUserSearchQueryParams()
    return SlackUserSearchQueryParams
}

const slackUserSearch = (): ToolBase<ReturnType<typeof SlackUserSearchSchema>, Schemas.SlackUserSearchPage> => ({
    name: 'slack-user-search',
    schema: SlackUserSearchSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof SlackUserSearchSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.SlackUserSearchPage>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/slack/user/search/`,
            query: {
                after: params.after,
                cursor: params.cursor,
                query: params.query,
            },
        })
        return result
    },
})

const SlackUserThreadSchema = () => {
    const SlackUserThreadQueryParams = orvalSchemas.SlackUserThreadQueryParams()
    return SlackUserThreadQueryParams
}

const slackUserThread = (): ToolBase<ReturnType<typeof SlackUserThreadSchema>, Schemas.SlackUserThread> => ({
    name: 'slack-user-thread',
    schema: SlackUserThreadSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof SlackUserThreadSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.SlackUserThread>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/slack/user/thread/`,
            query: {
                channel_id: params.channel_id,
                ts: params.ts,
            },
        })
        return result
    },
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'slack-user-search': slackUserSearch,
    'slack-user-thread': slackUserThread,
}
