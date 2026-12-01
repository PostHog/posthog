import { DateTime } from 'luxon'

import { CyclotronInvocationQueueParametersFetchSchema } from '~/cdp/schema/cyclotron'
import { HogFlow } from '~/cdp/schema/hogflow'
import { defaultConfig } from '~/common/config/config'

import { registerAsyncFunction } from '../async-function-registry'
import { PosthogJwtAudience } from '../utils/jwt-utils'
import { ScopedServiceJwt } from '../utils/scoped-service-jwt'
import { workflowStepDispatchKeyFromInvocation } from '../utils/workflow-step-dispatch-key'
import { buildWorkflowTaskOutputFields } from '../utils/workflow-task-output-fields'

const TOKEN_TTL_SECONDS = 30 * 60

let tasksJwt: ScopedServiceJwt | undefined
const getTasksJwt = (): ScopedServiceJwt =>
    (tasksJwt ??= new ScopedServiceJwt(PosthogJwtAudience.TASKS_CREATE, defaultConfig.TASKS_CREATE_JWT_SECRET))

registerAsyncFunction('postHogCreateTask', {
    execute: (args, context, result) => {
        const [payload] = args as [Record<string, any> | undefined]

        if (!payload?.prompt || typeof payload.prompt !== 'string') {
            throw new Error("postHogCreateTask call missing 'prompt' property")
        }

        const hogFlow = (context.invocation as { hogFlow?: HogFlow }).hogFlow
        const idempotencyKey = workflowStepDispatchKeyFromInvocation(context.invocation)
        if (!hogFlow?.id || !idempotencyKey) {
            throw new Error('postHogCreateTask only runs inside a workflow')
        }

        const jwt = getTasksJwt()
        if (!jwt.enabled) {
            throw new Error('Task creation is not configured in this environment (TASKS_CREATE_JWT_SECRET unset)')
        }
        const token = jwt.mint({ team_id: context.invocation.teamId, hog_flow_id: hogFlow.id }, TOKEN_TTL_SECONDS)

        const action = hogFlow.actions?.find((candidate) => candidate.id === context.invocation.state.actionId)
        const outputRequest = buildWorkflowTaskOutputFields(action?.output_variable, hogFlow.variables)

        result.invocation.queueParameters = CyclotronInvocationQueueParametersFetchSchema.parse({
            type: 'fetch',
            url: `${context.siteUrl}/api/projects/${context.invocation.teamId}/workflow_tasks/`,
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                Authorization: `Bearer ${token}`,
            },
            body: JSON.stringify({
                ...payload,
                idempotency_key: idempotencyKey,
                ...outputRequest,
            }),
        })
    },

    mock: (args, logs) => {
        logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message:
                `Async function 'postHogCreateTask' was mocked. No task was created, and the real ` +
                `creation checks (environment configuration, owner eligibility, rate caps) did not run. Arguments:`,
        })
        logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: `postHogCreateTask(${JSON.stringify(args[0], null, 2)})`,
        })

        return {
            status: 201,
            body: { id: 'mock-task-id', run_id: 'mock-task-run-id' },
        }
    },
})
