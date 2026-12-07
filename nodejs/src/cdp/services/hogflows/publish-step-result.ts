import { HogFlowAction } from '~/cdp/schema/hogflow'
import { CyclotronJobInvocationHogFlow } from '~/cdp/types'
import { PosthogJwtAudience } from '~/cdp/utils/jwt-utils'
import { ScopedServiceJwt } from '~/cdp/utils/scoped-service-jwt'
import { buildWorkflowStepDispatchKey } from '~/cdp/utils/workflow-step-dispatch-key'
import { defaultConfig } from '~/common/config/config'
import { internalFetch } from '~/common/utils/request'

export async function publishStepResult(
    invocation: CyclotronJobInvocationHogFlow,
    action: HogFlowAction,
    value: unknown
): Promise<void> {
    if (
        'template_id' in action.config &&
        ['template-posthog-call-mcp-tool', 'template-posthog-create-task'].includes(String(action.config.template_id))
    ) {
        return
    }
    const jwt = new ScopedServiceJwt(
        PosthogJwtAudience.WORKFLOW_STEP_RESULT,
        defaultConfig.WORKFLOW_STEP_RESULT_JWT_SECRET
    )
    const key = buildWorkflowStepDispatchKey(
        invocation.id,
        action.id,
        invocation.state.actionStepCount,
        invocation.state.rerunAttempts
    )
    const body = JSON.stringify({ key, value: invocation.state.sensitive ? { withheld: true } : (value ?? null) })
    const token = jwt.mint({ team_id: invocation.teamId, hog_flow_id: invocation.hogFlow.id })
    const response = await internalFetch(
        `${defaultConfig.INTERNAL_API_BASE_URL}/api/projects/${invocation.teamId}/workflow_step_results/`,
        {
            method: 'POST',
            headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
            body:
                Buffer.byteLength(body) <= 1024 * 1024
                    ? body
                    : JSON.stringify({ key, value: { omitted: 'Step output exceeded 1 MiB.' } }),
            timeoutMs: 5000,
        }
    )
    await response.text()
    if (response.status !== 204 && response.status !== 404) {
        throw new Error(`Saving the step result returned ${response.status}`)
    }
}
