import { HogFlow, HogFlowAction } from '~/cdp/schema/hogflow'
import {
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationHogFunction,
    CyclotronJobInvocationResult,
    HogFunctionInvocationGlobals,
    HogFunctionType,
} from '~/cdp/types'

import { HogExecutorAsyncService, HogExecutorExecuteAsyncOptions } from '../hog-executor-async.service'
import { HogFunctionTemplateManagerService } from '../managers/hog-function-template-manager.service'

type FunctionActionType = 'function' | 'function_email' | 'function_sms'
type Action = Extract<HogFlowAction, { type: FunctionActionType }>

const HOGVM_CALL_GLOBAL_OPCODE = 2

// Helper class that can turn a hog flow action into a hog function
export class HogFlowFunctionsService {
    constructor(
        private siteUrl: string,
        private hogFunctionTemplateManager: HogFunctionTemplateManagerService,
        private hogFunctionExecutor: HogExecutorAsyncService
    ) {}

    // Matches the call encoding [CALL_GLOBAL, name, argCount], so a string constant that reads
    // 'sendEmail' does not count as a send.
    async templateSendsEmail(templateId: string): Promise<boolean> {
        const bytecode = (await this.hogFunctionTemplateManager.getHogFunctionTemplate(templateId))?.bytecode
        if (!Array.isArray(bytecode)) {
            return false
        }
        return bytecode.some(
            (op, index) =>
                op === 'sendEmail' &&
                bytecode[index - 1] === HOGVM_CALL_GLOBAL_OPCODE &&
                typeof bytecode[index + 1] === 'number'
        )
    }

    async buildHogFunction(
        hogFlow: HogFlow,
        configuration: Action['config'],
        actionName?: string
    ): Promise<HogFunctionType> {
        const template = await this.hogFunctionTemplateManager.getHogFunctionTemplate(configuration.template_id)

        if (!template) {
            throw new Error(`Template '${configuration.template_id}' not found`)
        }

        const { inputs, mappings, ...config } = configuration

        const hogFunction: HogFunctionType = {
            id: hogFlow.id,
            team_id: hogFlow.team_id,
            name: `${hogFlow.name} - ${template.name}`,
            enabled: true,
            type: template.type,
            deleted: false,
            hog: '<<TEMPLATE>>',
            bytecode: template.bytecode,
            inputs,
            inputs_schema: template.inputs_schema,
            template_id: template.template_id,
            mappings,
            created_at: '',
            updated_at: '',
            // The action's config, plus flow-level send settings the email service needs at the
            // send choke point, where only the synthetic hog function is in scope.
            metadata: {
                ...config,
                hog_flow_name: hogFlow.name,
                hog_flow_action_name: actionName ?? null,
                email_sending_rate_limit: hogFlow.email_sending_rate_limit ?? null,
                email_sending_paused_at: hogFlow.email_sending_paused_at ?? null,
                email_sending_paused_reason: hogFlow.email_sending_paused_reason ?? null,
                email_sending_paused_by: hogFlow.email_sending_paused_by ?? null,
            },
        }

        return hogFunction
    }

    // Collect the decrypted secret input values across a flow's function actions, so a test
    // invocation with mocked async functions can redact them from the fetch args it echoes into logs
    // (otherwise a workflow editor could read a stored credential they were never shown).
    async getSensitiveValues(hogFlow: HogFlow): Promise<string[]> {
        const functionActionTypes: FunctionActionType[] = ['function', 'function_email', 'function_sms']
        const values: string[] = []
        for (const action of hogFlow.actions ?? []) {
            if (!functionActionTypes.includes(action.type as FunctionActionType)) {
                continue
            }
            const config = (action as Action).config
            const template = await this.hogFunctionTemplateManager.getHogFunctionTemplate(config.template_id)
            for (const schema of template?.inputs_schema ?? []) {
                if (!schema.secret) {
                    continue
                }
                const value = config.inputs?.[schema.key]?.value
                if (typeof value === 'string') {
                    values.push(value)
                } else if (value && typeof value === 'object') {
                    // e.g. a headers dict {Authorization: "Bearer <key>"} - mask each string leaf
                    Object.values(value).forEach((leaf) => {
                        if (typeof leaf === 'string') {
                            values.push(leaf)
                        }
                    })
                }
            }
        }
        return values
    }

    async buildHogFunctionInvocation(
        invocation: CyclotronJobInvocationHogFlow,
        hogFunction: HogFunctionType,
        globals: Omit<HogFunctionInvocationGlobals, 'source' | 'project'>,
        signal?: AbortSignal
    ): Promise<CyclotronJobInvocationHogFunction> {
        const teamId = invocation.hogFlow.team_id
        const projectUrl = `${this.siteUrl}/project/${teamId}`

        const globalsWithSource: HogFunctionInvocationGlobals = {
            ...globals,
            // Include workflow-level variables
            variables: invocation.state.variables,
            source: {
                id: invocation.hogFlow.id,
                name: invocation.hogFlow.name || `Hog flow: ${invocation.hogFlow.id}`,
                url: `${projectUrl}/workflows/${invocation.hogFlow.id}/workflow?node=${hogFunction.id}`,
            },
            project: {
                id: hogFunction.team_id,
                name: '',
                url: '',
            },
        }

        const savedState = invocation.state.currentAction?.hogFunctionState
        const functionState = savedState
            ? {
                  ...savedState,
                  renderedWorkflowVersion: savedState.renderedWorkflowVersion ?? invocation.hogFlow.version,
              }
            : {
                  globals: await this.hogFunctionExecutor.hogExecutor.buildInputsWithGlobals(
                      hogFunction,
                      globalsWithSource,
                      undefined,
                      {
                          appSourceId: invocation.parentRunId ?? invocation.hogFlow.id,
                          instanceId: invocation.state.currentAction?.id,
                          workflowId: invocation.hogFlow.id,
                          invocationId: invocation.id,
                          workflowVersion: invocation.hogFlow.version,
                      },
                      signal
                  ),
                  timings: [],
                  attempts: 0,
                  actionId: invocation.state.currentAction?.id,
                  actionStepCount: invocation.state.actionStepCount,
                  customerTaskIdempotencyVersion: invocation.state.customerTaskIdempotencyVersion,
                  rerunAttempts: invocation.state.rerunAttempts,
                  renderedWorkflowVersion: invocation.hogFlow.version,
              }

        const hogFunctionInvocation: CyclotronJobInvocationHogFunction = {
            ...invocation,
            hogFunction,
            state: {
                ...functionState,
                ...(invocation.state.send && { send: invocation.state.send }),
                ...(invocation.state.scheduledAt && { scheduledAt: invocation.state.scheduledAt }),
                ...(invocation.state.acceptedAt && { acceptedAt: invocation.state.acceptedAt }),
            },
        }

        return hogFunctionInvocation
    }

    async execute(
        invocation: CyclotronJobInvocationHogFunction
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> {
        return this.hogFunctionExecutor.execute(invocation)
    }

    async executeWithAsyncFunctions(
        invocation: CyclotronJobInvocationHogFunction,
        hogExecutorOptions?: HogExecutorExecuteAsyncOptions
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> {
        return this.hogFunctionExecutor.executeWithAsyncFunctions(invocation, hogExecutorOptions)
    }
}
