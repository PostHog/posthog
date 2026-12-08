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

// Opcodes of @posthog/hogvm's Operation, a const enum that isolatedModules cannot import
const GET_GLOBAL = 1
const CALL_GLOBAL = 2
const STRING = 32

// Matches a direct call [CALL_GLOBAL, 'sendEmail', argCount] and a read [STRING, 'sendEmail', GET_GLOBAL, n],
// because a call through a variable reads the global first. A string constant or a local function
// named sendEmail compiles to neither.
const referencesGlobalSendEmail = (bytecode: unknown[]): boolean =>
    bytecode.some(
        (token, i) =>
            (Array.isArray(token) && referencesGlobalSendEmail(token)) ||
            (token === 'sendEmail' &&
                (bytecode[i - 1] === CALL_GLOBAL || (bytecode[i - 1] === STRING && bytecode[i + 1] === GET_GLOBAL)))
    )

// Helper class that can turn a hog flow action into a hog function
export class HogFlowFunctionsService {
    constructor(
        private siteUrl: string,
        private hogFunctionTemplateManager: HogFunctionTemplateManagerService,
        private hogFunctionExecutor: HogExecutorAsyncService
    ) {}

    async templateSendsEmail(templateId: string): Promise<boolean> {
        const bytecode = (await this.hogFunctionTemplateManager.getHogFunctionTemplate(templateId))?.bytecode
        return Array.isArray(bytecode) && referencesGlobalSendEmail(bytecode)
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
                  globals: await this.hogFunctionExecutor.hogExecutor
                      .buildInputsWithGlobals(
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
                      )
                      .catch((error) => {
                          // The template's code can put a request variable in its error, and the run's logs and error
                          // are shown to project members, so a transactional push reports only that rendering failed.
                          if (invocation.state.transactionalPush === true) {
                              throw new Error('The push notification could not be rendered')
                          }
                          throw error
                      }),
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
                ...(invocation.state.transactionalPush && { transactionalPush: true }),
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
