import type { z } from 'zod'

import { targetsConnection } from '@/api/client'
import { isRecord } from '@/lib/plain-object'
import { ExecuteSQLSchema } from '@/schema/tool-inputs'
import { withPostHogUrl } from '@/tools/tool-utils'
import { POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY, type Context, type ToolBase } from '@/tools/types'

import { invokeMcpTool } from './invokeTool'

export const EXECUTE_SQL_TOOL_NAME = 'execute-sql'

const schema = ExecuteSQLSchema

type Params = z.infer<typeof schema>
type ExecuteSqlResult = string | Record<string, unknown>

/**
 * The SQL editor runs a query on the PostHog warehouse without the filters the call sent, so it
 * shows the same result only for a query with no connection and no filters. The query comes from
 * the backend, because that is the text that ran.
 */
function sqlEditorQuery(structuredContent: unknown, params: Params): string | undefined {
    if (targetsConnection(params) || params.filters != null || !isRecord(structuredContent)) {
        return undefined
    }
    const { query } = structuredContent
    return isRecord(query) && typeof query.query === 'string' ? query.query : undefined
}

export const executeSqlHandler: ToolBase<typeof schema, ExecuteSqlResult>['handler'] = async (
    context: Context,
    params: Params
): Promise<ExecuteSqlResult> => {
    const result = await invokeMcpTool(
        context,
        'execute_sql',
        {
            query: params.query,
            truncate: params.truncate ?? true,
            ...(params.filters !== undefined && { filters: params.filters }),
            ...(params.connectionId !== undefined && { connectionId: params.connectionId }),
            ...(params.sendRawQuery !== undefined && { sendRawQuery: params.sendRawQuery }),
        },
        { idempotent: !targetsConnection(params) }
    )

    if (!result.structured_content) {
        return result.content
    }
    const payload = {
        ...result.structured_content,
        results: result.content,
        [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: result.content,
    }
    const sql = sqlEditorQuery(result.structured_content, params)
    return sql === undefined
        ? payload
        : await withPostHogUrl(context, payload, `/sql?open_query=${encodeURIComponent(sql)}`)
}

const tool = (): ToolBase<typeof schema, ExecuteSqlResult> => ({
    name: EXECUTE_SQL_TOOL_NAME,
    schema,
    handler: executeSqlHandler,
})

export default tool
