import { HogFlow } from '~/cdp/schema/hogflow'
import { defaultConfig } from '~/common/config/config'

import { registerAsyncFunction } from '../async-function-registry'
import { PosthogJwtAudience } from '../utils/jwt-utils'
import { ScopedServiceJwt } from '../utils/scoped-service-jwt'
import { workflowStepDispatchKeyFromInvocation } from '../utils/workflow-step-dispatch-key'
import { callInternalApi } from './internal-api-call'

registerAsyncFunction('postHogCallMcpTool', {
    execute: async (args, context, result) => {
        const flow = (context.invocation as { hogFlow?: HogFlow }).hogFlow
        const key = workflowStepDispatchKeyFromInvocation(context.invocation)
        if (!flow || !key) {
            throw new Error('An MCP tool call requires a workflow step.')
        }
        const [server, tool, parameters] = args
        await callInternalApi(context, result, {
            jwt: new ScopedServiceJwt(PosthogJwtAudience.WORKFLOW_MCP_TOOL, defaultConfig.WORKFLOW_MCP_TOOL_JWT_SECRET),
            path: `/api/projects/${context.invocation.teamId}/workflow_mcp_calls/`,
            method: 'POST',
            entityClaims: { hog_flow_id: flow.id },
            body: JSON.stringify({ key, server, tool, arguments: parameters ?? {} }),
            timeoutMs: 90000,
            retryOnTimeout: false,
        })
    },
    mock: () => ({ status: 200, body: { result_id: 'mock', tool_result: { content: [] } } }),
})
