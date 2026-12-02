import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { DateTime, Settings } from 'luxon'
import { register } from 'prom-client'
import supertest from 'supertest'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { insertHogFunctionTemplate, insertIntegration } from '~/cdp/_tests/fixtures'
import { createExampleHogFlowInvocation } from '~/cdp/_tests/fixtures-hogflows'
import { EmailStatusOutput } from '~/cdp/outputs/outputs'
import { HogFlowAction } from '~/cdp/schema/hogflow'
import { template as emailHogTemplate } from '~/cdp/templates/_destinations/email/email.template'
import { createInvocationResult } from '~/cdp/utils/invocation-utils'
import { PosthogJwtAudience } from '~/cdp/utils/jwt-utils'
import { LIQUID_RENDER_LIMIT_MS, LiquidRenderer } from '~/cdp/utils/liquid'
import { ScopedServiceJwt } from '~/cdp/utils/scoped-service-jwt'
import { workflowStepDispatchKeyFromInvocation } from '~/cdp/utils/workflow-step-dispatch-key'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { UsageIngestionClient, UsageRecordInput } from '~/common/usage-ingestion/client'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { UUIDT } from '~/common/utils/utils'
import { FakeSes } from '~/tests/helpers/fake-ses'
import { createTestTeamFixture, uniqueTestId } from '~/tests/helpers/sql'
import { Hub, Team } from '~/types'

import { CyclotronJobInvocationHogFlow, CyclotronJobInvocationResult, DBHogFunctionTemplate } from '../../../types'
import { HogExecutorAsyncService, HogExecutorExecuteAsyncOptions } from '../../hog-executor-async.service'
import { HogExecutorService } from '../../hog-executor.service'
import { HogInputsService } from '../../hog-inputs.service'
import { HogFunctionTemplateManagerService } from '../../managers/hog-function-template-manager.service'
import { RecipientsManagerService } from '../../managers/recipients-manager.service'
import { TeamWorkflowsConfigService } from '../../managers/team-workflows-config.service'
import { EmailStatusService } from '../../messaging/email-status.service'
import { EmailSuppressionService, emailSuppressionConfigFromEnv } from '../../messaging/email-suppression.service'
import { EmailValidationService } from '../../messaging/email-validation.service'
import { EmailService } from '../../messaging/email.service'
import { SesWebhookHandler } from '../../messaging/helpers/ses'
import { EmailTrackingCodeSigner } from '../../messaging/helpers/tracking-code'
import { RecipientPreferencesService } from '../../messaging/recipient-preferences.service'
import { RecipientTokensService } from '../../messaging/recipient-tokens.service'
import { CdpUsageReporterService } from '../../usage/cdp-usage-reporter.service'
import { HogFlowFunctionsService } from '../hogflow-functions.service'
import { TRANSACTIONAL_EMAIL_EVENT } from '../hogflow-sensitivity'
import { findActionByType } from '../hogflow-utils'
import { HogFunctionHandler, RENDER_TIMEOUT_RETRY_DELAYS_SECONDS, messageOptOutsAfterStep } from './hog_function'

jest.mock('node:dns/promises', () => ({
    ...jest.requireActual('node:dns/promises'),
    Resolver: jest.fn().mockImplementation(() => ({
        resolveMx: () => Promise.resolve([{ exchange: 'mx.example.com', priority: 10 }]),
    })),
}))

describe('HogFunctionHandler', () => {
    describe('messageOptOutsAfterStep', () => {
        const optOut = { identifier: 'sam@example.com', categoryId: '$all' }

        it.each([
            ['records an opt-out step', 'template-posthog-opt-out-of-messages', [optOut]],
            ['ignores any other step', 'template-webhook', undefined],
        ])('%s', (_name, templateId, expected) => {
            expect(
                messageOptOutsAfterStep(undefined, templateId, { identifier: ' sam@example.com ', category_id: '$all' })
            ).toEqual(expected)
        })
    })

    let hub: Hub
    let team: Team
    let hogFunctionHandler: HogFunctionHandler
    let mockHogFunctionExecutor: HogExecutorAsyncService
    let mockHogFunctionTemplateManager: HogFunctionTemplateManagerService
    let mockHogFlowFunctionsService: HogFlowFunctionsService
    let mockRecipientPreferencesService: RecipientPreferencesService
    let mockEmailValidationService: EmailValidationService

    let invocation: CyclotronJobInvocationHogFlow
    let action: Extract<HogFlowAction, { type: 'function' }>
    let template: DBHogFunctionTemplate
    let integrationId: number

    beforeEach(async () => {
        hub = await createHub()
        team = (await createTestTeamFixture(hub.postgres)).team

        const recipientTokensService = new RecipientTokensService(hub.ENCRYPTION_SALT_KEYS, hub.SITE_URL)
        const hogInputsService = new HogInputsService(
            hub.integrationManager,
            recipientTokensService,
            hub.encryptedFields
        )
        const emailService = new EmailService(
            {
                sesAccessKeyId: hub.SES_ACCESS_KEY_ID,
                sesSecretAccessKey: hub.SES_SECRET_ACCESS_KEY,
                sesRegion: hub.SES_REGION,
                sesEndpoint: hub.SES_ENDPOINT,
                sesTrackedConfigurationSet: hub.SES_TRACKED_CONFIGURATION_SET,
                sesUntrackedConfigurationSet: hub.SES_UNTRACKED_CONFIGURATION_SET,
            },
            hub.integrationManager,
            new TeamWorkflowsConfigService(hub.postgres, hub.pubSub),
            hub.ENCRYPTION_SALT_KEYS,
            hub.SITE_URL,
            new EmailTrackingCodeSigner(hub.ENCRYPTION_SALT_KEYS, hub.CDP_EMAIL_TRACKING_URL),
            new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv()),
            new RecipientsManagerService(hub.postgres),
            null,
            { report: jest.fn(), reportEmailSent: jest.fn() }
        )
        mockHogFunctionExecutor = new HogExecutorAsyncService(
            new HogExecutorService({ executionTimeoutMs: hub.CDP_WATCHER_HOG_COST_TIMING_UPPER_MS }, hogInputsService),
            {
                googleAdwordsDeveloperToken: hub.CDP_GOOGLE_ADWORDS_DEVELOPER_TOKEN,
                fetchRetries: hub.CDP_FETCH_RETRIES,
                fetchBackoffBaseMs: hub.CDP_FETCH_BACKOFF_BASE_MS,
                fetchBackoffMaxMs: hub.CDP_FETCH_BACKOFF_MAX_MS,
                siteUrl: hub.SITE_URL,
                internalApiBaseUrl: hub.INTERNAL_API_BASE_URL,
            },
            {
                teamManager: hub.teamManager,
                conversationsTicketsJwt: new ScopedServiceJwt(
                    PosthogJwtAudience.CONVERSATIONS_TICKETS,
                    hub.CONVERSATIONS_TICKETS_JWT_SECRET
                ),
                customerAnalyticsAccountsJwt: new ScopedServiceJwt(
                    PosthogJwtAudience.CUSTOMER_ANALYTICS_ACCOUNTS,
                    hub.CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRET
                ),
                hogInputsService,
                emailService,
                recipientTokensService,
                pushNotificationService: undefined as any,
            }
        )
        mockHogFunctionTemplateManager = new HogFunctionTemplateManagerService(hub.postgres)
        mockHogFlowFunctionsService = new HogFlowFunctionsService(
            hub.SITE_URL,
            mockHogFunctionTemplateManager,
            mockHogFunctionExecutor
        )
        mockRecipientPreferencesService = {
            shouldSkipAction: jest.fn().mockResolvedValue(null),
            checkFrequencyCap: jest.fn().mockResolvedValue({ capped: false }),
        } as any
        mockEmailValidationService = {
            getSkipReason: jest.fn().mockResolvedValue(null),
        } as any
        hogFunctionHandler = new HogFunctionHandler(
            mockHogFlowFunctionsService,
            mockRecipientPreferencesService,
            mockEmailValidationService,
            'fetch',
            null
        )

        // Simple hog function that prints the inputs

        template = await insertHogFunctionTemplate(hub.postgres, {
            id: `template-test-hogflow-executor-${team.id}`,
            name: 'Test Template',
            code: `fetch('http://localhost/test', { 'method': 'POST', 'body': inputs })`,
            inputs_schema: [
                {
                    key: 'name',
                    type: 'string',
                    required: true,
                },
                {
                    key: 'oauth',
                    type: 'integration',
                    required: true,
                },
            ],
        })

        integrationId = team.id
        await insertIntegration(hub.postgres, team.id, {
            id: integrationId,
            kind: 'slack',
            config: { team: 'foobar' },
            sensitive_config: {
                access_token: hub.encryptedFields.encrypt('token'),
                not_encrypted: 'not-encrypted',
            },
        })

        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withWorkflow({
                actions: {
                    function: {
                        type: 'function',
                        config: {
                            template_id: template.template_id,
                            inputs: {
                                name: {
                                    value: 'John Doe',
                                },
                                oauth: {
                                    value: integrationId,
                                },
                            },
                            mappings: [
                                {
                                    name: 'input mapping field',
                                },
                            ],
                        },
                    },
                    exit: {
                        type: 'exit',
                        config: {},
                    },
                },
                edges: [
                    {
                        from: 'function',
                        to: 'exit',
                        type: 'continue',
                    },
                ],
            })
            .build()

        action = findActionByType(hogFlow, 'function')!
        invocation = createExampleHogFlowInvocation(hogFlow)

        invocation.state.currentAction = {
            id: action.id,
            startedAtTimestamp: DateTime.utc().toMillis(),
        }
    })

    afterEach(async () => {
        await closeHub(hub)
    })

    it('should execute a hog function with integration inputs and continue', async () => {
        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        expect(mockFetch.mock.calls[0][0]).toBe('http://localhost/test')
        expect(parseJSON(mockFetch.mock.calls[0][1].body)).toEqual({
            name: 'John Doe',
            oauth: {
                $integration_id: integrationId,
                team: 'foobar',
                access_token: 'token',
                not_encrypted: 'not-encrypted',
                access_token_raw: 'token',
            },
        })

        expect(handlerResult.nextAction?.id).toBe('exit')
        expect(invocationResult.logs).toHaveLength(1)
        expect(invocationResult.logs[0].message).toContain('[Action:function] Function completed')
    })

    describe('with groups', () => {
        beforeEach(() => {
            invocation.groups = {
                organization: {
                    id: 'org_key',
                    type: 'organization',
                    index: 0,
                    url: '',
                    properties: { owner_name: 'Chris McNeill' },
                },
            }
        })

        it('should forward groups to the hog function invocation globals', async () => {
            const buildHogFunctionInvocationSpy = jest.spyOn(mockHogFlowFunctionsService, 'buildHogFunctionInvocation')

            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })

            await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

            const passedGlobals = buildHogFunctionInvocationSpy.mock.calls[0][2]
            expect(passedGlobals.groups).toEqual(invocation.groups)
        })

        it('should render a group property referenced in a function input template', async () => {
            // {groups.organization.properties.owner_name} compiled to hog bytecode
            action.config.inputs.name = {
                value: '{groups.organization.properties.owner_name}',
                templating: 'hog',
                bytecode: ['_H', 1, 32, 'owner_name', 32, 'properties', 32, 'organization', 32, 'groups', 1, 4],
            }

            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })

            const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

            expect(handlerResult.error).toBeUndefined()
            expect(mockFetch.mock.calls[0][1].body).toContain('"name":"Chris McNeill"')
        })
    })

    describe('liquid render limits', () => {
        const runStep = async (): Promise<
            [
                Awaited<ReturnType<HogFunctionHandler['execute']>> | undefined,
                unknown,
                CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
            ]
        > => {
            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })
            try {
                return [
                    await hogFunctionHandler.execute({ invocation, action, result: invocationResult }),
                    undefined,
                    invocationResult,
                ]
            } catch (error) {
                return [undefined, error, invocationResult]
            }
        }

        beforeEach(() => {
            action.config.inputs.name = { value: 'Hi {{ person.properties.email }}', templating: 'liquid' }
        })

        afterEach(() => {
            jest.restoreAllMocks()
        })

        it('retries a step that ran out of render time, then fails it once the retries run out', async () => {
            const renderSpy = jest.spyOn(LiquidRenderer, 'renderWithHogFunctionGlobals').mockImplementation(() => {
                throw new Error('template render limit exceeded, line:1, col:1')
            })

            for (const delaySeconds of RENDER_TIMEOUT_RETRY_DELAYS_SECONDS) {
                const before = DateTime.now()
                const [handlerResult, error, invocationResult] = await runStep()
                expect(error).toBeUndefined()
                expect(handlerResult?.scheduledAt?.diff(before, 'seconds').seconds).toBeCloseTo(delaySeconds, 0)
                expect(invocationResult.logs.at(-1)?.message).toContain(`Retrying in ${delaySeconds}s`)
            }

            const [, error] = await runStep()
            expect(String(error)).toContain('template render limit exceeded')
            expect(mockFetch).not.toHaveBeenCalled()

            renderSpy.mockRestore()
            const [handlerResult] = await runStep()
            expect(handlerResult?.nextAction?.id).toBe('exit')
            expect(invocation.state.currentAction?.renderTimeoutAttempts).toBeUndefined()
        })

        it('fails a step over the memory limit without retrying', async () => {
            jest.spyOn(LiquidRenderer, 'renderWithHogFunctionGlobals').mockImplementation(() => {
                throw new Error('memory alloc limit exceeded, line:1, col:1')
            })

            const [, error] = await runStep()

            expect(String(error)).toContain('memory alloc limit exceeded')
            expect(invocation.state.currentAction?.renderTimeoutAttempts).toBeUndefined()
        })

        it('retries a secret input that ran out of render time with a redacted retry log', async () => {
            const secretTemplate = await insertHogFunctionTemplate(hub.postgres, {
                id: `template-test-secret-liquid-timeout-${team.id}`,
                name: 'Secret Liquid Timeout Template',
                code: `fetch('http://localhost/test', { 'method': 'POST', 'body': inputs })`,
                inputs_schema: [{ key: 'token', type: 'string', secret: true, required: true }],
            })
            action.config.template_id = secretTemplate.template_id
            action.config.inputs = {
                token: { value: '{{ hunter2 }}', templating: 'liquid' },
            }
            let now = 1_000
            jest.spyOn(performance, 'now').mockImplementation(() => {
                now += LIQUID_RENDER_LIMIT_MS + 1
                return now
            })

            const [handlerResult, error, invocationResult] = await runStep()

            expect(error).toBeUndefined()
            expect(handlerResult?.scheduledAt).toBeDefined()
            const logs = invocationResult.logs.map((l) => l.message).join('\n')
            expect(logs).toContain(
                'Liquid template in secret input token could not be rendered (template render limit exceeded). Retrying in 10s'
            )
            expect(logs).not.toContain('hunter2')
        })
    })

    describe('missing variable references', () => {
        beforeEach(() => {
            // {variables.coupon} compiled to hog bytecode; the run has no `coupon` variable
            action.config.inputs.name = {
                value: '{variables.coupon}',
                templating: 'hog',
                bytecode: ['_H', 1, 32, 'coupon', 32, 'variables', 1, 2],
            }
            invocation.state.variables = {}
        })

        it('warns in the run log when an input references a variable the run does not have', async () => {
            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })

            const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

            const warnings = invocationResult.logs.filter(
                (l) => l.level === 'warn' && l.message.includes('not set for this run')
            )
            expect(warnings).toHaveLength(1)
            expect(warnings[0].message).toContain('coupon')
            // Rendering is unchanged: the step still executes, with the reference rendered empty
            expect(handlerResult.error).toBeUndefined()
            expect(mockFetch).toHaveBeenCalled()
        })

        it('does not warn again on a continuation that reuses already-rendered state', async () => {
            const firstResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })
            await hogFunctionHandler.execute({ invocation, action, result: firstResult })

            // Simulate a continuation: the rendered function state is carried on the action,
            // exactly as the handler persists it for a paused function
            invocation.state.currentAction!.hogFunctionState = {
                globals: { ...createExampleHogFlowInvocation(invocation.hogFlow).state.event, inputs: {} } as any,
                timings: [],
                attempts: 0,
            } as any

            const continuationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })
            await hogFunctionHandler.execute({ invocation, action, result: continuationResult })

            expect(
                continuationResult.logs.filter((l) => l.level === 'warn' && l.message.includes('not set for this run'))
            ).toHaveLength(0)
        })
    })

    it('renders the workflow name and id from source in function inputs', async () => {
        action.config.inputs.name = { value: '{{ source.name }}|{{ source.id }}', templating: 'liquid' }

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        expect(handlerResult.error).toBeUndefined()
        expect(mockFetch.mock.calls[0][1].body).toContain(`"name":"Hog Flow|${invocation.hogFlow.id}"`)
    })

    it('ties the unsubscribe link in a workflow email to the step, run and version that send it', async () => {
        const emailTemplate = await insertHogFunctionTemplate(hub.postgres, {
            id: `template-test-hogflow-email-${team.id}`,
            name: 'Test Email Template',
            code: `fetch('http://localhost/test', { 'method': 'POST', 'body': inputs })`,
            inputs_schema: [{ key: 'email', type: 'native_email', required: true }],
        })
        action.config.template_id = emailTemplate.template_id
        action.config.inputs = {
            email: {
                templating: 'liquid',
                value: { to: { email: 'person@example.com' }, html: '<a href="{{unsubscribe_url}}">Unsubscribe</a>' },
            },
        }
        invocation.hogFlow.version = 7

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })
        const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        expect(handlerResult.error).toBeUndefined()
        const html: string = parseJSON(mockFetch.mock.calls[0][1].body).email.html
        const token = html.match(/messaging-preferences\/([^/]+)\//)![1]
        const recipientTokensService = new RecipientTokensService(hub.ENCRYPTION_SALT_KEYS, hub.SITE_URL)
        expect(recipientTokensService.validatePreferencesToken(token)).toEqual({
            valid: true,
            team_id: team.id,
            identifier: 'person@example.com',
            app_source_id: invocation.hogFlow.id,
            instance_id: action.id,
            workflow_id: invocation.hogFlow.id,
            invocation_id: invocation.id,
            workflow_version: 7,
        })
    })

    it('should throw an error if template is not found', async () => {
        const action = findActionByType(invocation.hogFlow, 'function')!
        action.config.template_id = 'template_123'

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        await expect(hogFunctionHandler.execute({ invocation, action, result: invocationResult })).rejects.toThrow(
            "Template 'template_123' not found"
        )
    })

    it('should check recipient preferences before execution', async () => {
        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        const callArgs = (mockRecipientPreferencesService.shouldSkipAction as jest.Mock).mock.calls[0]
        expect(callArgs[0]).toBeTruthy()
        expect(callArgs[1]).toBe(action)
    })

    it('should pass proper inputs to buildHogFunctionInvocation', async () => {
        const buildHogFunctionInvocationSpy = jest.spyOn(mockHogFlowFunctionsService, 'buildHogFunctionInvocation')

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        const calledConfig = buildHogFunctionInvocationSpy.mock.calls[0][1]
        expect(calledConfig.inputs).toEqual({
            name: {
                value: 'John Doe',
            },
            oauth: {
                value: integrationId,
            },
        })
        expect(calledConfig.inputs_schema).toEqual([
            {
                key: 'name',
                type: 'string',
                required: true,
            },
            {
                key: 'oauth',
                type: 'integration',
                required: true,
            },
        ])
        expect(calledConfig.template_id).toEqual(template.template_id)
        expect(calledConfig.mappings).toEqual([{ name: 'input mapping field' }])
    })

    it('should skip execution and log an opt-out message when recipient preferences returns opted_out', async () => {
        ;(mockRecipientPreferencesService.shouldSkipAction as jest.Mock).mockResolvedValueOnce('opted_out')

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        const callArgs = (mockRecipientPreferencesService.shouldSkipAction as jest.Mock).mock.calls[0]
        expect(callArgs[0]).toBeTruthy()
        expect(callArgs[1]).toBe(action)
        expect(handlerResult.nextAction?.id).toBe('exit')
        expect(invocationResult.logs).toHaveLength(1)
        expect(invocationResult.logs[0].message).toContain(
            `[Action:function] Recipient has opted out, skipping message delivery.`
        )
        // A broadcast's audience breakdown counts opt-outs from this metric. It is not billable.
        expect(invocationResult.metrics).toEqual([
            expect.objectContaining({ metric_kind: 'email', metric_name: 'email_opted_out', count: 1 }),
        ])
        expect(mockFetch).not.toHaveBeenCalled()
    })

    // Guards the fix that split suppression from opt-out: previously both branches collapsed to a
    // single "opted out" log with no metric, so a customer couldn't tell why a workflow send was
    // skipped or measure suppression volume from the app-metrics view.
    it.each([
        ['a workflow run', undefined],
        ['a broadcast run', 'broadcast-run-id'],
    ])(
        'should skip execution, log a suppression message, and emit email_suppressed when recipient preferences returns suppressed for %s',
        async (_label, parentRunId) => {
            ;(mockRecipientPreferencesService.shouldSkipAction as jest.Mock).mockResolvedValueOnce('suppressed')
            invocation.parentRunId = parentRunId

            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })

            const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

            expect(handlerResult.nextAction?.id).toBe('exit')
            expect(invocationResult.logs).toHaveLength(1)
            expect(invocationResult.logs[0].message).toContain(
                `[Action:function] Skipping send: recipient is on the suppression list.`
            )
            expect(invocationResult.metrics).toEqual([
                {
                    team_id: team.id,
                    app_source_id: parentRunId ?? invocation.functionId,
                    instance_id: action.id,
                    metric_kind: 'email',
                    metric_name: 'email_suppressed',
                    count: 1,
                },
            ])
            expect(mockFetch).not.toHaveBeenCalled()
        }
    )

    // A broadcast run carries a parentRunId, and its run view reads metrics keyed on that ID.
    it.each([
        ['a workflow run', undefined],
        ['a broadcast run', 'broadcast-run-id'],
    ])(
        'should skip the send and emit message_frequency_capped when the recipient reached the frequency cap for %s',
        async (_label, parentRunId) => {
            ;(mockRecipientPreferencesService.checkFrequencyCap as jest.Mock).mockResolvedValueOnce({
                capped: true,
                nextSlotAt: Date.now() + 60 * 60 * 1000,
                hold: null,
            })
            invocation.parentRunId = parentRunId

            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })

            const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

            expect(handlerResult.nextAction?.id).toBe('exit')
            expect(invocationResult.logs[0].message).toContain(
                `[Action:function] Skipping send: recipient reached the frequency cap.`
            )
            expect(invocationResult.metrics).toEqual([
                {
                    team_id: team.id,
                    app_source_id: parentRunId ?? invocation.functionId,
                    instance_id: action.id,
                    metric_kind: 'other',
                    metric_name: 'message_frequency_capped',
                    count: 1,
                },
            ])
            expect(mockFetch).not.toHaveBeenCalled()
        }
    )

    const hour = 60 * 60 * 1000
    const heldLine = { key: 'held-line-key', member: 'held-line-member' }

    it.each([
        [
            'its slot frees after the hold ended',
            1 * hour,
            { capped: true, nextSlotAt: 1_800_000_000_000 + 3 * hour, hold: null },
            1,
        ],
        // A worker backlog can wake the send after the hold ended. It must not claim a slot that freed late.
        ['the send wakes after the hold ended', 3 * hour, { capped: false }, 0],
    ])(
        'should hold a capped send until the next slot, then skip it when %s',
        async (_label, wakeAfter, wakeCheck, checks) => {
            const start = 1_800_000_000_000
            const originalNow = Settings.now
            jest.spyOn(Math, 'random').mockReturnValue(0)
            const checkFrequencyCap = mockRecipientPreferencesService.checkFrequencyCap as jest.Mock
            try {
                Settings.now = () => start
                checkFrequencyCap.mockResolvedValueOnce({
                    capped: true,
                    nextSlotAt: start + hour,
                    hold: { deadlineAt: start + 2 * hour, line: heldLine },
                })
                const held = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                    queue: 'hog',
                    queuePriority: 0,
                })

                const heldResult = await hogFunctionHandler.execute({ invocation, action, result: held })

                expect(heldResult).toEqual({ scheduledAt: DateTime.fromMillis(start + hour) })
                expect(held.invocation.state.currentAction).toMatchObject({
                    frequencyCapHoldDeadlineAt: DateTime.fromMillis(start + 2 * hour).toISO(),
                    frequencyCapHoldLine: heldLine,
                })
                expect(held.logs[0].message).toContain('Holding send until')
                expect(held.metrics).toMatchObject([{ metric_name: 'message_frequency_cap_held', count: 1 }])

                Settings.now = () => start + wakeAfter
                checkFrequencyCap.mockClear()
                checkFrequencyCap.mockResolvedValueOnce(wakeCheck)
                const woken = createInvocationResult<CyclotronJobInvocationHogFlow>(held.invocation, {
                    queue: 'hog',
                    queuePriority: 0,
                })

                const wokenResult = await hogFunctionHandler.execute({
                    invocation: held.invocation,
                    action,
                    result: woken,
                })

                expect(wokenResult.nextAction?.id).toBe('exit')
                expect(woken.logs[0].message).toContain('no slot opened before the hold ended')
                expect(woken.metrics).toMatchObject([
                    { metric_name: 'message_frequency_capped', count: 1 },
                    { metric_name: 'message_frequency_cap_hold_ended', count: 1 },
                ])
                expect(checkFrequencyCap).toHaveBeenCalledTimes(checks)
                expect(mockFetch).not.toHaveBeenCalled()
            } finally {
                Settings.now = originalNow
            }
        }
    )

    it('should not drop a held send that the email queue delays past the hold deadline', async () => {
        ;(mockRecipientPreferencesService.checkFrequencyCap as jest.Mock).mockResolvedValueOnce({ capped: false })
        invocation.state.currentAction!.frequencyCapHoldDeadlineAt = DateTime.now().minus({ hours: 1 }).toISO()!
        invocation.state.currentAction!.hogFunctionState = {
            globals: { ...createExampleHogFlowInvocation(invocation.hogFlow).state.event, inputs: {} } as any,
            timings: [],
            attempts: 0,
        } as any
        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'email',
            queuePriority: 0,
        })

        await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        expect(mockRecipientPreferencesService.checkFrequencyCap).toHaveBeenCalledTimes(1)
        expect(invocationResult.metrics).not.toContainEqual(
            expect.objectContaining({ metric_name: 'message_frequency_capped' })
        )
    })

    it('should skip, not hold, a capped send that resumes on the email queue', async () => {
        // A hold here would drop the pending send that the email queue continuation carries.
        ;(mockRecipientPreferencesService.checkFrequencyCap as jest.Mock).mockImplementationOnce(
            (_invocation, _action, { canHold }: { canHold: boolean }) =>
                Promise.resolve({
                    capped: true,
                    nextSlotAt: Date.now() + hour,
                    hold: canHold ? { deadlineAt: Date.now() + 2 * hour, line: heldLine } : null,
                })
        )
        invocation.state.currentAction!.hogFunctionState = {
            globals: { ...createExampleHogFlowInvocation(invocation.hogFlow).state.event, inputs: {} } as any,
            timings: [],
            attempts: 0,
        } as any
        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'email',
            queuePriority: 0,
        })

        await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        expect(invocationResult.invocation.state.currentAction?.frequencyCapHoldDeadlineAt).toBeUndefined()
        expect(invocationResult.metrics).toMatchObject([{ metric_name: 'message_frequency_capped', count: 1 }])
    })

    it.each([
        ['an email step', 'function_email', null],
        ['a function step whose own template calls sendEmail', 'function', `let res := sendEmail(inputs.email)`],
        [
            'a function step whose own template calls sendEmail through a variable',
            'function',
            `let send := sendEmail\nlet res := send(inputs.email)`,
        ],
    ] as const)(
        'defers %s that follows a sent email on the email queue before it renders or claims a cap slot',
        async (_name, type, templateCode) => {
            const templateId = templateCode
                ? (
                      await insertHogFunctionTemplate(hub.postgres, {
                          id: `template-test-custom-send-email-${team.id}`,
                          name: 'Custom Send Email Template',
                          code: templateCode,
                          inputs_schema: [{ key: 'email', type: 'native_email', integration: 'email', required: true }],
                      })
                  ).template_id
                : action.config.template_id
            const emailStep = {
                ...action,
                type,
                config: { ...action.config, template_id: templateId },
            } as Extract<HogFlowAction, { type: 'function_email' }>
            invocation.queue = 'email'
            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'email',
                queuePriority: 0,
            })

            const handlerResult = await hogFunctionHandler.execute({
                invocation,
                action: emailStep,
                result: invocationResult,
                emailSentEarlierInDequeue: true,
            })

            expect({
                rescheduled: !!handlerResult.scheduledAt,
                nextAction: handlerResult.nextAction,
                priority: invocationResult.invocation.queuePriority,
                savedStep: invocationResult.invocation.state.currentAction?.hogFunctionState,
                sent: invocationResult.emailSendResult,
                metrics: invocationResult.metrics,
                logs: invocationResult.logs,
            }).toEqual({
                rescheduled: true,
                nextAction: undefined,
                priority: 1,
                savedStep: undefined,
                sent: undefined,
                metrics: [],
                logs: [],
            })
        }
    )

    it.each([
        ['a string', `let label := 'sendEmail'`],
        ['a local function', `fun sendEmail(email) {\n  return email\n}\nlet res := sendEmail(inputs.email)`],
    ])(
        'runs a function step inline after a sent email when its template only has %s named sendEmail',
        async (_name, code) => {
            const { template_id } = await insertHogFunctionTemplate(hub.postgres, {
                id: `template-test-names-send-email-${team.id}`,
                name: 'Names Send Email Template',
                code,
                inputs_schema: [{ key: 'email', type: 'native_email', integration: 'email', required: true }],
            })
            const step = {
                ...action,
                type: 'function',
                config: { ...action.config, template_id },
            } as unknown as Extract<HogFlowAction, { type: 'function_email' }>
            invocation.queue = 'email'
            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'email',
                queuePriority: 0,
            })

            const handlerResult = await hogFunctionHandler.execute({
                invocation,
                action: step,
                result: invocationResult,
                emailSentEarlierInDequeue: true,
            })

            expect(invocationResult.invocation.state.currentAction?.routingOnlyReschedule).toBeFalsy()
            expect(handlerResult.nextAction?.id).toBe('exit')
        }
    )

    it.each([
        ['a workflow run', undefined],
        ['a broadcast run', 'broadcast-run-id'],
    ])(
        'should skip the send and emit email_bounce_prevented when validation predicts a hard bounce for %s',
        async (_label, parentRunId) => {
            ;(mockEmailValidationService.getSkipReason as jest.Mock).mockResolvedValueOnce(
                'Skipping send: the domain "dead.invalid" has no reachable mail servers, so this message would hard bounce.'
            )
            invocation.parentRunId = parentRunId

            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })

            const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

            // Flow continues to the next action (a skip, not a failure branch), and nothing was sent.
            expect(handlerResult.nextAction?.id).toBe('exit')
            expect(mockFetch).not.toHaveBeenCalled()
            expect(invocationResult.logs[0].message).toContain('no reachable mail servers')
            expect(invocationResult.emailSendResult).toEqual({
                status: 'skipped',
                reason: 'Skipping send: the domain "dead.invalid" has no reachable mail servers, so this message would hard bounce.',
            })
            expect(invocationResult.metrics).toEqual([
                {
                    team_id: team.id,
                    app_source_id: parentRunId ?? invocation.functionId,
                    instance_id: action.id,
                    metric_kind: 'email',
                    metric_name: 'email_bounce_prevented',
                    count: 1,
                },
            ])
        }
    )

    describe('transactional email status', () => {
        const skipOptedOut = (): void => {
            ;(mockRecipientPreferencesService.shouldSkipAction as jest.Mock).mockResolvedValueOnce('opted_out')
        }
        const skipSuppressed = (): void => {
            ;(mockRecipientPreferencesService.shouldSkipAction as jest.Mock).mockResolvedValueOnce('suppressed')
        }
        const skipUnreachable = (): void => {
            ;(mockEmailValidationService.getSkipReason as jest.Mock).mockResolvedValueOnce(
                'Skipping send: the domain has no reachable mail servers.'
            )
        }
        const skipFrequencyCapped = (): void => {
            ;(mockRecipientPreferencesService.checkFrequencyCap as jest.Mock).mockResolvedValueOnce({
                capped: true,
                nextSlotAt: Date.now() + 60 * 60 * 1000,
                hold: null,
            })
        }

        it.each([
            ['an opt-out', skipOptedOut, TRANSACTIONAL_EMAIL_EVENT, 'function_email', false, 'recipient_opted_out'],
            [
                'a suppression',
                skipSuppressed,
                TRANSACTIONAL_EMAIL_EVENT,
                'function_email',
                false,
                'recipient_suppressed',
            ],
            [
                'a predicted bounce',
                skipUnreachable,
                TRANSACTIONAL_EMAIL_EVENT,
                'function_email',
                false,
                'recipient_unreachable',
            ],
            [
                'the frequency cap',
                skipFrequencyCapped,
                TRANSACTIONAL_EMAIL_EVENT,
                'function_email',
                false,
                'frequency_capped',
            ],
            ['a suppression of a test send', skipSuppressed, TRANSACTIONAL_EMAIL_EVENT, 'function_email', true, null],
            ['a suppression of a workflow email', skipSuppressed, '$pageview', 'function_email', false, null],
            ['a suppression of an SMS step', skipSuppressed, TRANSACTIONAL_EMAIL_EVENT, 'function_sms', false, null],
        ] as const)(
            'records the email status of a send skipped by %s',
            async (_desc, skip, triggerEvent, actionType, isTest, reason) => {
                const produce = jest.fn().mockResolvedValue(undefined)
                const emailStatusService = new EmailStatusService(
                    { produce } as unknown as IngestionOutputs<EmailStatusOutput>,
                    { EMAIL_STATUS_ENABLED: true }
                )
                const handler = new HogFunctionHandler(
                    mockHogFlowFunctionsService,
                    mockRecipientPreferencesService,
                    mockEmailValidationService,
                    'email',
                    emailStatusService
                )
                invocation.id = new UUIDT().toString()
                invocation.state.event.event = triggerEvent
                skip()
                const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                    queue: 'hog',
                    queuePriority: 0,
                })

                await handler.execute({
                    invocation,
                    action: { ...action, type: actionType } as Extract<HogFlowAction, { type: typeof actionType }>,
                    result: invocationResult,
                    hogExecutorOptions: { isTest },
                })
                await emailStatusService.flush()

                const rows = produce.mock.calls.map(([, message]) => parseJSON(message.value.toString()))
                expect(rows).toEqual(
                    reason
                        ? [
                              expect.objectContaining({
                                  team_id: team.id,
                                  message_id: invocation.id,
                                  status: 'failed',
                                  reason,
                              }),
                          ]
                        : []
                )
            }
        )
    })

    const useEmailStep = async (): Promise<void> => {
        const senderId = uniqueTestId()
        await insertIntegration(hub.postgres, team.id, {
            id: senderId,
            kind: 'email',
            config: {
                email: 'sender@posthog.com',
                name: 'Sender',
                domain: 'posthog.com',
                verified: true,
                provider: 'maildev',
            },
        })
        const emailTemplate = await insertHogFunctionTemplate(hub.postgres, {
            id: `template-test-hogflow-send-email-${team.id}`,
            name: 'Test Send Email Template',
            code: `sendEmail(inputs.email)`,
            inputs_schema: [{ key: 'email', type: 'native_email', integration: 'email', required: true }],
        })
        action.config.template_id = emailTemplate.template_id
        action.config.inputs = {
            email: {
                value: {
                    to: { email: 'person@example.com', name: 'Person' },
                    from: { integrationId: senderId },
                    subject: 'Subject',
                    text: 'Text',
                    html: 'HTML',
                },
            },
        }
    }

    const executeStep = async (
        handler: HogFunctionHandler,
        flowInvocation: CyclotronJobInvocationHogFlow,
        hogExecutorOptions?: HogExecutorExecuteAsyncOptions
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>> => {
        let current = flowInvocation
        const metrics: CyclotronJobInvocationResult['metrics'] = []
        for (;;) {
            const result = createInvocationResult<CyclotronJobInvocationHogFlow>(current, {
                queue: current.queue,
                queuePriority: current.queuePriority,
                queueParameters: current.queueParameters,
                queueMetadata: current.queueMetadata,
            })
            const handlerResult = await handler.execute({ invocation: current, action, result, hogExecutorOptions })
            metrics.push(...result.metrics)
            if (!handlerResult.scheduledAt || result.invocation.queue === current.queue) {
                return { ...result, metrics }
            }
            current = result.invocation
        }
    }

    // The billing kind is the whole point of the per-channel handlers: push bills at its own rate
    // (roughly half of email), so a completed invocation must emit exactly one billable_invocation
    // carrying the handler's billing type — never fall back to another channel's kind.
    it.each(
        (
            [
                ['fetch', 'workflow_billable_invocations'],
                ['email', 'workflow_emails_sent'],
                ['push', 'workflow_push_sent'],
                ['sms', 'workflow_sms_sent'],
            ] as const
        ).flatMap(([billingType, usageKey]) =>
            [
                { mode: 'production', isTest: false, mockFunctions: false },
                { mode: 'unmocked test', isTest: true, mockFunctions: false },
                { mode: 'mocked test', isTest: true, mockFunctions: true },
            ].map((options) => ({ billingType, usageKey, ...options }))
        )
    )(
        'emits $billingType metrics and only excludes mocked usage in $mode mode',
        async ({ billingType, usageKey, isTest, mockFunctions }) => {
            const ingested: UsageRecordInput[] = []
            const usageIngestion = {
                ingest: (records: UsageRecordInput[]) => {
                    ingested.push(...records)
                    return Promise.resolve()
                },
            } as unknown as UsageIngestionClient
            const usageReporter = new CdpUsageReporterService(usageIngestion, () => true)
            const handler = new HogFunctionHandler(
                mockHogFlowFunctionsService,
                mockRecipientPreferencesService,
                mockEmailValidationService,
                billingType,
                null,
                usageReporter
            )
            if (billingType === 'email') {
                await useEmailStep()
            }

            const invocationResult = await executeStep(handler, invocation, {
                isTest,
                ...(mockFunctions
                    ? {
                          asyncFunctionsNames: [],
                          functions: { fetch: () => ({ status: 200, body: {} }), sendEmail: () => ({ success: true }) },
                      }
                    : {}),
            })

            await usageReporter.flush()
            const billableMetrics = invocationResult.metrics.filter(
                (metric) => metric.metric_name === 'billable_invocation'
            )

            if (billingType === 'email' && mockFunctions) {
                expect(billableMetrics).toEqual([])
                expect(ingested).toEqual([])
                return
            }
            expect(billableMetrics).toHaveLength(1)

            expect(billableMetrics[0]).toMatchObject({
                team_id: team.id,
                app_source_id: invocation.functionId,
                instance_id: action.id,
                metric_kind: billingType,
                metric_name: 'billable_invocation',
                count: 1,
            })
            const expectedUsageKeys =
                isTest && mockFunctions
                    ? []
                    : billingType === 'push'
                      ? [usageKey, 'workflow_billable_invocations']
                      : [usageKey]
            expect(ingested.map((record) => ({ teamId: record.teamId, usageKey: record.usageKey }))).toEqual(
                expectedUsageKeys.map((key) => ({ teamId: team.id, usageKey: key }))
            )
        }
    )

    // A push with no device token finishes unskipped, so only the send knows nobody was reached.
    it.each([
        ['reached a device', true, true],
        ['found no device token', false, false],
    ] as const)('bills a push step only when the send %s', async (_label, delivered, shouldBill) => {
        const usageReporter: Pick<CdpUsageReporterService, 'reportBillableInvocation'> = {
            reportBillableInvocation: jest.fn(),
        }
        const handler = new HogFunctionHandler(
            mockHogFlowFunctionsService,
            mockRecipientPreferencesService,
            mockEmailValidationService,
            'push',
            null,
            usageReporter
        )

        const executeWithAsyncFunctions =
            mockHogFlowFunctionsService.executeWithAsyncFunctions.bind(mockHogFlowFunctionsService)
        jest.spyOn(mockHogFlowFunctionsService, 'executeWithAsyncFunctions').mockImplementation(
            async (hogFunctionInvocation, options) => {
                const functionResult = await executeWithAsyncFunctions(hogFunctionInvocation, options)
                functionResult.deliveredToRecipient = delivered
                return functionResult
            }
        )

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        await handler.execute({ invocation, action, result: invocationResult })

        expect(invocationResult.metrics.some((metric) => metric.metric_name === 'billable_invocation')).toBe(shouldBill)
        if (shouldBill) {
            const recordId = `flow:${invocation.id}:${invocation.state.actionStepCount}:push`
            expect(usageReporter.reportBillableInvocation).toHaveBeenCalledWith({
                teamId: team.id,
                usageKey: 'workflow_push_sent',
                recordId,
            })
            expect(usageReporter.reportBillableInvocation).toHaveBeenCalledWith({
                teamId: team.id,
                usageKey: 'workflow_billable_invocations',
                recordId,
            })
            expect(usageReporter.reportBillableInvocation).toHaveBeenCalledTimes(2)
        } else {
            expect(usageReporter.reportBillableInvocation).not.toHaveBeenCalled()
        }
    })

    // Live edits reach runs already in flight, so a run that entered on one version can send its
    // message under a newer one. The conversion belongs to the version whose message the person
    // received — the same version `email_sent` is counted under — so a send re-pins the attribution
    // version. A non-message step must leave it alone.
    it.each([
        { billingType: 'email' as const, renderedVersion: 3, expected: 3, billedVersion: 3 },
        { billingType: 'email' as const, renderedVersion: 2, expected: 2, billedVersion: 2 },
        { billingType: 'push' as const, renderedVersion: 2, expected: 3, billedVersion: undefined },
        { billingType: 'fetch' as const, renderedVersion: 2, expected: 1, billedVersion: undefined },
    ])(
        'a completed $billingType step rendered under v$renderedVersion leaves the attribution version at $expected',
        async ({ billingType, renderedVersion, expected, billedVersion }) => {
            const handler = new HogFunctionHandler(
                mockHogFlowFunctionsService,
                mockRecipientPreferencesService,
                mockEmailValidationService,
                billingType,
                null
            )
            if (billingType === 'email') {
                await useEmailStep()
            }
            // The run entered on v1; v3 is what is live now and what this step executes under.
            const republished = {
                ...invocation,
                hogFlow: { ...invocation.hogFlow, version: 3 },
                state: { ...invocation.state, flowVersion: 1 },
            }
            const build = mockHogFlowFunctionsService.buildHogFunctionInvocation.bind(mockHogFlowFunctionsService)
            jest.spyOn(mockHogFlowFunctionsService, 'buildHogFunctionInvocation').mockImplementation(
                async (flowInvocation, hogFunction, globals) => {
                    const built = await build(flowInvocation, hogFunction, globals)
                    return { ...built, state: { ...built.state, renderedWorkflowVersion: renderedVersion } }
                }
            )

            const invocationResult = await executeStep(handler, republished)

            expect(invocationResult.invocation.state.flowVersion).toBe(expected)
            expect(
                invocationResult.metrics.find((metric) => metric.metric_name === 'billable_invocation')
                    ?.app_source_version?.version
            ).toBe(billedVersion)
        }
    )

    it('keeps a paused protected send protected on its retry after protection is turned off', async () => {
        const sentWith: any[] = []
        jest.spyOn(mockHogFlowFunctionsService, 'executeWithAsyncFunctions').mockImplementation(
            (hogFunctionInvocation: any) => {
                sentWith.push(hogFunctionInvocation.hogFunction.metadata)
                return Promise.resolve({
                    finished: false,
                    invocation: hogFunctionInvocation,
                    logs: [],
                    metrics: [],
                    capturedPostHogEvents: [],
                    warehouseWebhookPayloads: [],
                    messageAssets: [],
                    conversionWatchers: [],
                })
            }
        )
        ;(action.config as any).sensitive = true
        const firstResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })
        await hogFunctionHandler.execute({ invocation, action, result: firstResult })
        expect(firstResult.invocation.state.currentAction!.hogFunctionState!.sensitive).toBe(true)
        ;(action.config as any).sensitive = false
        await hogFunctionHandler.execute({
            invocation: firstResult.invocation,
            action,
            result: createInvocationResult<CyclotronJobInvocationHogFlow>(firstResult.invocation, {
                queue: 'hog',
                queuePriority: 0,
            }),
        })

        expect(sentWith.map((metadata) => metadata.sensitive)).toEqual([true, true])
    })

    describe('emails sent through SES', () => {
        const fakeSes = new FakeSes({
            'posthog-messaging': { opens: true, clicks: true },
            'posthog-messaging-untracked': { opens: false, clicks: false },
        })
        const savedCredentials = { id: process.env.AWS_ACCESS_KEY_ID, secret: process.env.AWS_SECRET_ACCESS_KEY }
        let sesEndpoint: string

        beforeAll(async () => {
            process.env.AWS_ACCESS_KEY_ID = 'fake-ses-key'
            process.env.AWS_SECRET_ACCESS_KEY = 'fake-ses-secret'
            sesEndpoint = await fakeSes.start()
        })

        afterAll(async () => {
            await fakeSes.stop()
            for (const [name, value] of [
                ['AWS_ACCESS_KEY_ID', savedCredentials.id],
                ['AWS_SECRET_ACCESS_KEY', savedCredentials.secret],
            ] as const) {
                if (value === undefined) {
                    delete process.env[name]
                } else {
                    process.env[name] = value
                }
            }
        })

        beforeEach(() => {
            fakeSes.deliveries.length = 0
            fakeSes.clickEvents.length = 0
        })

        type EmailConfig = Partial<Extract<HogFlowAction, { type: 'function_email' }>['config']>

        const emailStepThroughSes = async (
            config: EmailConfig,
            send: CyclotronJobInvocationHogFlow['state']['send'],
            html = '<body><a href="https://example.com/reset/tok">Reset</a></body>'
        ) => {
            const emailIntegrationId = uniqueTestId()
            const emailTemplateId = `template-test-email-${team.id}`
            await insertIntegration(hub.postgres, team.id, {
                id: emailIntegrationId,
                kind: 'email',
                config: {
                    email: 'test@posthog.com',
                    name: 'Test User',
                    domain: 'posthog.com',
                    verified: true,
                    provider: 'ses',
                },
            })
            await insertHogFunctionTemplate(hub.postgres, {
                id: emailTemplateId,
                name: emailHogTemplate.name,
                code: emailHogTemplate.code,
                inputs_schema: emailHogTemplate.inputs_schema,
            })

            const recipientTokensService = new RecipientTokensService(hub.ENCRYPTION_SALT_KEYS, hub.SITE_URL)
            const hogInputsService = new HogInputsService(
                hub.integrationManager,
                recipientTokensService,
                hub.encryptedFields
            )
            const emailSuppressionService = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const recipientsManagerService = new RecipientsManagerService(hub.postgres)
            const emailService = new EmailService(
                {
                    sesAccessKeyId: 'fake-ses-key',
                    sesSecretAccessKey: 'fake-ses-secret',
                    sesRegion: 'us-east-1',
                    sesEndpoint,
                    sesTrackedConfigurationSet: 'posthog-messaging',
                    sesUntrackedConfigurationSet: 'posthog-messaging-untracked',
                },
                hub.integrationManager,
                new TeamWorkflowsConfigService(hub.postgres, hub.pubSub),
                hub.ENCRYPTION_SALT_KEYS,
                hub.SITE_URL,
                new EmailTrackingCodeSigner(hub.ENCRYPTION_SALT_KEYS, hub.CDP_EMAIL_TRACKING_URL),
                emailSuppressionService,
                recipientsManagerService,
                null,
                { report: jest.fn(), reportEmailSent: jest.fn() }
            )
            const executor = new HogExecutorAsyncService(
                new HogExecutorService(
                    { executionTimeoutMs: hub.CDP_WATCHER_HOG_COST_TIMING_UPPER_MS },
                    hogInputsService
                ),
                {
                    googleAdwordsDeveloperToken: hub.CDP_GOOGLE_ADWORDS_DEVELOPER_TOKEN,
                    fetchRetries: hub.CDP_FETCH_RETRIES,
                    fetchBackoffBaseMs: hub.CDP_FETCH_BACKOFF_BASE_MS,
                    fetchBackoffMaxMs: hub.CDP_FETCH_BACKOFF_MAX_MS,
                    siteUrl: hub.SITE_URL,
                    internalApiBaseUrl: hub.INTERNAL_API_BASE_URL,
                },
                {
                    teamManager: hub.teamManager,
                    conversationsTicketsJwt: new ScopedServiceJwt(
                        PosthogJwtAudience.CONVERSATIONS_TICKETS,
                        hub.CONVERSATIONS_TICKETS_JWT_SECRET
                    ),
                    customerAnalyticsAccountsJwt: new ScopedServiceJwt(
                        PosthogJwtAudience.CUSTOMER_ANALYTICS_ACCOUNTS,
                        hub.CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRET
                    ),
                    hogInputsService,
                    emailService,
                    recipientTokensService,
                    pushNotificationService: undefined as any,
                }
            )
            const emailHandler = new HogFunctionHandler(
                new HogFlowFunctionsService(hub.SITE_URL, mockHogFunctionTemplateManager, executor),
                new RecipientPreferencesService(recipientsManagerService, emailSuppressionService),
                new EmailValidationService(null),
                'email',
                null
            )
            const emailAction: Extract<HogFlowAction, { type: 'function_email' }> = {
                id: 'email_action',
                name: 'Send reset email',
                description: '',
                type: 'function_email',
                config: {
                    template_id: emailTemplateId as 'template-email',
                    message_category_type: 'transactional',
                    template_uuid: 'template-1',
                    ...config,
                    inputs: {
                        email: {
                            value: {
                                to: { email: 'user@example.com', name: 'User' },
                                from: { integrationId: emailIntegrationId, email: 'test@posthog.com', name: 'App' },
                                replyTo: '',
                                cc: '',
                                bcc: '',
                                subject: 'Reset your password',
                                preheader: '',
                                text: 'Reset',
                                html,
                            },
                            templating: 'liquid',
                        },
                    },
                },
                created_at: 0,
                updated_at: 0,
                filters: null,
            }
            const emailFlow = new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withWorkflow({
                    actions: {
                        email_action: emailAction,
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [{ from: 'email_action', to: 'exit', type: 'continue' }],
                })
                .build()
            const emailInvocation = createExampleHogFlowInvocation(emailFlow)
            emailInvocation.state = {
                ...emailInvocation.state,
                event: emailInvocation.state?.event ?? ({} as any),
                actionStepCount: 0,
                ...(send ? { send } : {}),
                currentAction: { id: emailAction.id, startedAtTimestamp: DateTime.now().toMillis() },
            }

            const runOnQueue = async (
                stepInvocation: CyclotronJobInvocationHogFlow,
                queue: 'hogflow' | 'email'
            ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>> => {
                const result = createInvocationResult<CyclotronJobInvocationHogFlow>(stepInvocation, {
                    queue,
                    queuePriority: 0,
                })
                await emailHandler.execute({ invocation: stepInvocation, action: emailAction, result })
                return result
            }
            const deliver = async (): Promise<void> => {
                const queued = await runOnQueue(emailInvocation, 'hogflow')
                await runOnQueue(queued.invocation, 'email')
            }

            return { emailAction, emailInvocation, runOnQueue, deliver }
        }

        it.each([
            {
                case: 'sensitive template turns click tracking on before the queued send delivers',
                initialConfig: { sensitive: true },
                updatedConfig: { sensitive: true, click_tracking_enabled: true },
                send: undefined,
                simulatePreDeployState: false,
                expectTracked: false,
                expectOpens: true,
            },
            {
                case: 'sensitive template with master tracking off and clicks on turns tracking on before dequeue',
                initialConfig: { sensitive: true, tracking_enabled: false, click_tracking_enabled: true },
                updatedConfig: { sensitive: true, tracking_enabled: true, click_tracking_enabled: true },
                send: undefined,
                simulatePreDeployState: false,
                expectTracked: false,
                expectOpens: false,
            },
            {
                case: 'code send with clicks on parked under master tracking off turns tracking on before dequeue',
                initialConfig: { sensitive: true, tracking_enabled: false },
                updatedConfig: { sensitive: true, tracking_enabled: true },
                send: { tracking: { captureEngagement: true, clicks: true } },
                simulatePreDeployState: false,
                expectTracked: false,
                expectOpens: false,
            },
            {
                case: 'pre-deploy worker parked a sensitive code send on a non-sensitive template that later enables clicks',
                initialConfig: { sensitive: false },
                updatedConfig: { sensitive: false, click_tracking_enabled: true },
                send: { sensitive: true, tracking: { captureEngagement: true } },
                simulatePreDeployState: true,
                expectTracked: false,
                expectOpens: true,
            },
            {
                case: 'opted-in sensitive template becomes non-sensitive while click tracking stays enabled',
                initialConfig: { sensitive: true, click_tracking_enabled: true },
                updatedConfig: { sensitive: false, click_tracking_enabled: true },
                send: undefined,
                simulatePreDeployState: false,
                expectTracked: true,
                expectOpens: true,
            },
            {
                case: 'non-sensitive template with master tracking off turns tracking on before dequeue',
                initialConfig: { sensitive: false, tracking_enabled: false },
                updatedConfig: { sensitive: false, tracking_enabled: true },
                send: undefined,
                simulatePreDeployState: false,
                expectTracked: true,
                expectOpens: true,
            },
        ])(
            'preserves queued click tracking behavior when $case',
            async ({ initialConfig, updatedConfig, send, simulatePreDeployState, expectTracked, expectOpens }) => {
                const { emailAction, emailInvocation, runOnQueue } = await emailStepThroughSes(initialConfig, send)

                const firstResult = await runOnQueue(emailInvocation, 'hogflow')
                expect(firstResult.invocation.queue).toBe('email')
                expect(fakeSes.deliveries).toHaveLength(0)

                if (simulatePreDeployState) {
                    delete firstResult.invocation.state.currentAction!.hogFunctionState!.clickTrackingEnabled
                }
                Object.assign(emailAction.config, updatedConfig)

                await runOnQueue(firstResult.invocation, 'email')

                expect(fakeSes.deliveries).toHaveLength(1)
                const deliveredHtml = fakeSes.deliveries[0].html!
                const deliveredLinks = [...deliveredHtml.matchAll(/<a\b[^>]*\bhref="([^"]*)"/g)].map(([, href]) => href)
                if (expectTracked) {
                    expect(deliveredLinks).toEqual([expect.stringMatching(new RegExp(`^${sesEndpoint}/L0/\\d+$`))])
                } else {
                    expect(deliveredLinks).toEqual(['https://example.com/reset/tok'])
                }
                expect(deliveredHtml.includes(`<img src="${sesEndpoint}/I0/open.gif" />`)).toBe(expectOpens)
            }
        )

        describe('a code send in a message category', () => {
            const newsletterId = '0197a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b'
            const codeSend = (category?: { id: string; type: 'marketing' | 'transactional' }) => ({
                content: { subject: 'News', html: '<p>News</p><a href="{{ unsubscribe_url }}">Unsubscribe</a>' },
                tracking: { captureEngagement: true, opens: false as const },
                ...(category ? { category } : {}),
            })
            const optOut = async (preferences: Record<string, string>): Promise<void> => {
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO posthog_messagerecipientpreference (id, team_id, identifier, preferences, created_at, updated_at, deleted)
                     VALUES ($1, $2, 'user@example.com', $3, NOW(), NOW(), false)`,
                    [new UUIDT().toString(), team.id, JSON.stringify(preferences)],
                    'testOptOutRecipient'
                )
            }
            const unsubscribeLinks = (html: string) =>
                [...html.matchAll(/<a\b[^>]*\bhref="([^"]*)"/g)].map(([, href]) => href)

            it.each<{ case: string; preferences: Record<string, string> }>([
                { case: 'this category', preferences: { [newsletterId]: 'OPTED_OUT' } },
                { case: 'all marketing', preferences: { $all: 'OPTED_OUT' } },
            ])('does not send a marketing email to a recipient who opted out of $case', async ({ preferences }) => {
                await optOut(preferences)
                const { deliver } = await emailStepThroughSes({}, codeSend({ id: newsletterId, type: 'marketing' }))

                await deliver()

                expect(fakeSes.deliveries).toHaveLength(0)
            })

            it('sends a marketing email with its unsubscribe link and List-Unsubscribe headers', async () => {
                const { deliver } = await emailStepThroughSes({}, codeSend({ id: newsletterId, type: 'marketing' }))

                await deliver()

                expect(fakeSes.deliveries).toHaveLength(1)
                const [delivery] = fakeSes.deliveries
                expect(unsubscribeLinks(delivery.html)).toEqual([
                    expect.stringMatching(new RegExp(`^${hub.SITE_URL}/messaging-preferences/[^/]+/$`)),
                ])
                expect(delivery.headers).toEqual(
                    expect.arrayContaining([
                        { name: 'List-Unsubscribe', value: expect.stringMatching(/^<.+one_click_unsubscribe=1>$/) },
                        { name: 'List-Unsubscribe-Post', value: 'List-Unsubscribe=One-Click' },
                    ])
                )
            })

            it.each([
                { case: 'a marketing email only to its recipient', type: 'marketing' as const, copied: false },
                { case: 'a transactional email with its copies', type: 'transactional' as const, copied: true },
            ])('sends $case when its step names copies', async ({ type, copied }) => {
                const { emailAction, deliver } = await emailStepThroughSes({}, codeSend({ id: newsletterId, type }))
                Object.assign(emailAction.config.inputs.email.value, {
                    cc: 'copy@example.com',
                    bcc: 'hidden@example.com',
                })

                await deliver()

                expect(fakeSes.deliveries.map(({ to, cc, bcc }) => ({ to, cc, bcc }))).toEqual([
                    {
                        to: [expect.stringContaining('user@example.com')],
                        cc: copied ? ['copy@example.com'] : [],
                        bcc: copied ? ['hidden@example.com'] : [],
                    },
                ])
            })

            it('does not send a marketing email that its unsubscribe links make too large to send', async () => {
                const { emailInvocation, runOnQueue } = await emailStepThroughSes(
                    {},
                    {
                        ...codeSend({ id: newsletterId, type: 'marketing' }),
                        content: { subject: 'News', html: '{{ unsubscribe_url }}'.repeat(400_000) },
                    }
                )

                const queued = await runOnQueue(emailInvocation, 'hogflow')
                const result = await runOnQueue(queued.invocation, 'email')

                expect(fakeSes.deliveries).toHaveLength(0)
                expect(result.logs.map(({ message }) => message)).toContainEqual(
                    expect.stringContaining('message_too_large')
                )
            })

            it.each([
                { case: 'no category', category: undefined },
                { case: 'a transactional category', category: { id: newsletterId, type: 'transactional' as const } },
            ])('sends with $case as a transactional email, even to an opted-out recipient', async ({ category }) => {
                await optOut({ $all: 'OPTED_OUT' })
                const { deliver } = await emailStepThroughSes({}, codeSend(category))

                await deliver()

                expect(fakeSes.deliveries).toHaveLength(1)
                const [delivery] = fakeSes.deliveries
                expect(unsubscribeLinks(delivery.html)).toEqual(['{{ unsubscribe_url }}'])
                expect(delivery.headers.map(({ name }) => name)).not.toContain('List-Unsubscribe')
            })

            it('records a click on the unsubscribe link without the token that changes the preferences', async () => {
                hub.SITE_URL = 'https://app.example.com'
                const { deliver } = await emailStepThroughSes(
                    {},
                    {
                        ...codeSend({ id: newsletterId, type: 'marketing' }),
                        tracking: { captureEngagement: true, clicks: true },
                    }
                )
                await deliver()
                const trackedLink = new URL(unsubscribeLinks(fakeSes.deliveries[0].html)[0])
                expect(trackedLink.origin).toEqual(new URL(sesEndpoint).origin)
                await supertest(trackedLink.origin)
                    .get(`${trackedLink.pathname}${trackedLink.search}`)
                    .expect(302)
                    .expect('Location', /^https:\/\/app\.example\.com\/messaging-preferences\/[^/]+\/$/)

                const reported = await new SesWebhookHandler(
                    new EmailTrackingCodeSigner(hub.ENCRYPTION_SALT_KEYS, hub.CDP_EMAIL_TRACKING_URL)
                ).handleWebhook({ body: fakeSes.clickEvents, headers: {} })

                expect(
                    (reported.metrics ?? [])
                        .filter(({ metricName }) => metricName === 'email_link_clicked')
                        .map(({ properties }) => properties?.$link_url)
                ).toEqual(['https://app.example.com'])
            })
        })
    })

    it('should not emit a billable_invocation metric if function is not finished', async () => {
        // Mock the executeWithAsyncFunctions to return a non-finished result
        jest.spyOn(mockHogFlowFunctionsService, 'executeWithAsyncFunctions').mockResolvedValueOnce({
            finished: false,
            invocation: invocation as any,
            logs: [],
            metrics: [],
            capturedPostHogEvents: [],
            warehouseWebhookPayloads: [],
            messageAssets: [],
            conversionWatchers: [],
        })

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        const billableMetrics = invocationResult.metrics.filter(
            (metric) => metric.metric_name === 'billable_invocation' && metric.metric_kind === 'fetch'
        )

        expect(billableMetrics).toHaveLength(0)
    })

    it('drops the stale execResult when the function fails so the step stores no result', async () => {
        jest.spyOn(mockHogFlowFunctionsService, 'executeWithAsyncFunctions').mockResolvedValueOnce({
            finished: true,
            error: 'Request failed with status 500',
            execResult: { status: 500, body: 'upstream down' },
            invocation: invocation as any,
            logs: [],
            metrics: [],
            capturedPostHogEvents: [],
            warehouseWebhookPayloads: [],
            messageAssets: [],
            conversionWatchers: [],
        })

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        const handlerResult = await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        expect(handlerResult.error).toBe('Request failed with status 500')
        expect(handlerResult.result).toBeUndefined()
    })

    it('should not emit a billable_invocation metric when recipient opts out', async () => {
        ;(mockRecipientPreferencesService.shouldSkipAction as jest.Mock).mockResolvedValueOnce('opted_out')

        const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queue: 'hog',
            queuePriority: 0,
        })

        await hogFunctionHandler.execute({ invocation, action, result: invocationResult })

        const billableMetrics = invocationResult.metrics.filter(
            (metric) => metric.metric_name === 'billable_invocation'
        )

        // Ensure NO billing metrics are emitted when recipient has opted out
        expect(billableMetrics).toHaveLength(0)

        // Verify the function was still marked as finished with the right log
        expect(invocationResult.logs).toHaveLength(1)
        expect(invocationResult.logs[0].message).toContain('Recipient has opted out')
    })

    describe('non_failure_status_codes propagation', () => {
        it('propagates non_failure_status_codes from action.config.inputs into the synthetic hog function', async () => {
            const templateWithNonFailure = await insertHogFunctionTemplate(hub.postgres, {
                id: `template-test-hogflow-non-failure-status-${team.id}`,
                name: 'Test Template With Non-Failure Codes',
                code: `fetch('http://localhost/test', { 'method': 'POST', 'body': {} })`,
                inputs_schema: [
                    {
                        key: 'non_failure_status_codes',
                        type: 'non_failure_status_codes',
                        required: false,
                    },
                ],
            })

            const hogFlow = new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withWorkflow({
                    actions: {
                        function: {
                            type: 'function',
                            config: {
                                template_id: templateWithNonFailure.template_id,
                                inputs: {
                                    non_failure_status_codes: {
                                        value: ['4xx', 500],
                                    },
                                },
                            },
                        },
                        exit: {
                            type: 'exit',
                            config: {},
                        },
                    },
                    edges: [{ from: 'function', to: 'exit', type: 'continue' }],
                })
                .build()

            const flowAction = findActionByType(hogFlow, 'function')!

            const builtHogFunction = await mockHogFlowFunctionsService.buildHogFunction(hogFlow, flowAction.config)

            expect(builtHogFunction.inputs_schema).toEqual(
                expect.arrayContaining([
                    expect.objectContaining({
                        key: 'non_failure_status_codes',
                        type: 'non_failure_status_codes',
                    }),
                ])
            )
            expect(builtHogFunction.inputs?.non_failure_status_codes).toEqual({
                value: ['4xx', 500],
            })
        })
    })

    describe('awaited templates', () => {
        let TASK_TEMPLATE_ID: string
        let awaitingHandler: HogFunctionHandler
        let dispatchKey: string

        const buildTaskFlow = (inputs: Record<string, { value: unknown }> = {}): void => {
            const hogFlow = new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withWorkflow({
                    actions: {
                        task: { type: 'function', config: { template_id: TASK_TEMPLATE_ID, inputs } },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [{ from: 'task', to: 'exit', type: 'continue' }],
                })
                .build()
            action = findActionByType(hogFlow, 'function')!
            invocation = createExampleHogFlowInvocation(hogFlow)
            invocation.state.actionStepCount = 3
            invocation.state.currentAction = { id: action.id, startedAtTimestamp: DateTime.utc().toMillis() }
            dispatchKey = `${invocation.id}:${action.id}:3`
        }

        const execute = async (handler: HogFunctionHandler = awaitingHandler) => {
            const invocationResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
                queue: 'hog',
                queuePriority: 0,
            })
            const handlerResult = await handler.execute({ invocation, action, result: invocationResult })
            return { handlerResult, invocationResult }
        }

        beforeEach(async () => {
            TASK_TEMPLATE_ID = `template-awaited-step-${team.id}`
            await insertHogFunctionTemplate(hub.postgres, {
                id: TASK_TEMPLATE_ID,
                name: 'Create task',
                code: `if (inputs.skip) { return { 'skipped': true, 'reason': 'over the cap' } } return { 'id': 't1', 'run_id': 'r1', 'await': { 'max_wait': '190m', 'label': 'task' } }`,
                inputs_schema: [{ key: 'skip', type: 'boolean', required: false }],
            })
            awaitingHandler = new HogFunctionHandler(
                mockHogFlowFunctionsService,
                mockRecipientPreferencesService,
                mockEmailValidationService,
                'fetch',
                null,
                undefined,
                { awaitedStepsEnabled: true }
            )
            buildTaskFlow()
        })

        it.each([
            { rerunAttempts: 0, legacyDispatch: false },
            { rerunAttempts: 1, legacyDispatch: false },
            { rerunAttempts: 2, legacyDispatch: false },
            { rerunAttempts: 1, legacyDispatch: true },
        ])('uses the dispatch key when parking: %j', async ({ rerunAttempts, legacyDispatch }) => {
            invocation.state.rerunAttempts = rerunAttempts
            const originalBuild =
                mockHogFlowFunctionsService.buildHogFunctionInvocation.bind(mockHogFlowFunctionsService)
            const buildSpy = jest.spyOn(mockHogFlowFunctionsService, 'buildHogFunctionInvocation')
            if (legacyDispatch) {
                buildSpy.mockImplementationOnce(async (...args) => {
                    const child = await originalBuild(...args)
                    delete child.state.rerunAttempts
                    invocation.state.currentAction!.hogFunctionState = child.state
                    return originalBuild(...args)
                })
            }
            const { invocationResult } = await execute()
            const child = await buildSpy.mock.results[0].value

            expect(child.state.rerunAttempts).toBe(legacyDispatch ? undefined : rerunAttempts)
            expect(workflowStepDispatchKeyFromInvocation(child)).toBe(
                invocationResult.invocation.state.currentAction?.awaitingResume?.key
            )
            expect(invocationResult.invocation.state.currentAction?.awaitingResume?.key).toBe(
                `${dispatchKey}${rerunAttempts && !legacyDispatch ? `.r${rerunAttempts}` : ''}`
            )
        })

        it('parks after the dispatch until the task finishes', async () => {
            const before = DateTime.now()
            const { handlerResult, invocationResult } = await execute()

            expect(handlerResult.nextAction).toBeUndefined()
            expect(handlerResult.scheduledAt!.diff(before).as('minutes')).toBeGreaterThanOrEqual(190)
            expect(handlerResult.result).toEqual({ id: 't1', run_id: 'r1' })
            expect(invocationResult.invocation.state.currentAction?.awaitingResume).toEqual({
                key: dispatchKey,
                deadlineAt: handlerResult.scheduledAt!.toISO(),
                dispatch: { id: 't1', run_id: 'r1' },
                label: 'task',
                parkedAt: expect.any(String),
            })
            expect(invocationResult.metrics.map((m) => m.metric_name)).toContain('billable_invocation')
            expect(invocationResult.logs.map((l) => l.message)).toContainEqual(
                expect.stringContaining('Waiting for the task to finish')
            )
        })

        it('links the AI task in the wait log, whatever the step stores', async () => {
            // Serve the per-team template under the real id, because other test files share the template table.
            const awaitedTemplateId = TASK_TEMPLATE_ID
            const getTemplate =
                mockHogFunctionTemplateManager.getHogFunctionTemplate.bind(mockHogFunctionTemplateManager)
            jest.spyOn(mockHogFunctionTemplateManager, 'getHogFunctionTemplate').mockImplementation((id) =>
                getTemplate(id === 'template-posthog-create-task' ? awaitedTemplateId : id)
            )
            TASK_TEMPLATE_ID = 'template-posthog-create-task'
            buildTaskFlow()

            const { invocationResult } = await execute()

            expect(invocationResult.logs.map((l) => l.message)).toContainEqual(
                expect.stringMatching(/Waiting for the task to finish \(up to .+\) \[Task:t1\|r1\]$/)
            )
        })

        it.each([
            ['the template asks for no wait', { skip: { value: true } }, true],
            ['waiting is turned off', {}, false],
        ])('advances without waiting when %s', async (_, inputs, awaitedStepsEnabled) => {
            buildTaskFlow(inputs)
            const handler = new HogFunctionHandler(
                mockHogFlowFunctionsService,
                mockRecipientPreferencesService,
                mockEmailValidationService,
                'fetch',
                null,
                undefined,
                { awaitedStepsEnabled }
            )

            const { handlerResult, invocationResult } = await execute(handler)

            expect(handlerResult.nextAction?.id).toBe('exit')
            expect(invocationResult.invocation.state.currentAction?.awaitingResume).toBeUndefined()
        })

        it.each([
            ['clamps a wait past the ceiling', { max_wait: '99d', label: 'export' }, 24 * 60, 'Waiting for the export'],
            [
                'continues and logs when it cannot parse the wait',
                { max_wait: '190min' },
                null,
                `Ignored the template's wait request: await.max_wait must be a duration like '190m' or '2h', got "190min"`,
            ],
        ])('%s', async (_, awaitRequest, expectedMinutes, expectedLog) => {
            jest.spyOn(mockHogFlowFunctionsService, 'executeWithAsyncFunctions').mockResolvedValueOnce({
                finished: true,
                execResult: { id: 'x1', await: awaitRequest },
                invocation: invocation as any,
                logs: [],
                metrics: [],
                capturedPostHogEvents: [],
                warehouseWebhookPayloads: [],
                messageAssets: [],
                conversionWatchers: [],
            })
            const before = DateTime.now()

            const { handlerResult, invocationResult } = await execute()

            if (expectedMinutes === null) {
                expect(handlerResult.nextAction?.id).toBe('exit')
                expect(invocationResult.invocation.state.currentAction?.awaitingResume).toBeUndefined()
            } else {
                expect(Math.round(handlerResult.scheduledAt!.diff(before).as('minutes'))).toBe(expectedMinutes)
                expect(handlerResult.result).toEqual({ id: 'x1' })
            }
            expect(invocationResult.logs.map((l) => l.message)).toContainEqual(expect.stringContaining(expectedLog))
        })

        it('sizes an answer the template already has to the variables the run holds, without parking', async () => {
            action.output_variable = { key: 'answer' }
            invocation.state.variables = { ticket_body: 'y'.repeat(4700 - '{"ticket_body":""}'.length) }
            jest.spyOn(mockHogFlowFunctionsService, 'executeWithAsyncFunctions').mockResolvedValueOnce({
                finished: true,
                execResult: {
                    request_id: 'r1',
                    await: {
                        max_wait: '8h',
                        label: 'scan',
                        result: { state: 'succeeded', output: 'x'.repeat(3000), warnings: ['The answer was cut.'] },
                    },
                },
                invocation: invocation as any,
                logs: [],
                metrics: [],
                capturedPostHogEvents: [],
                warehouseWebhookPayloads: [],
                messageAssets: [],
                conversionWatchers: [],
            })

            const { handlerResult, invocationResult } = await execute()

            const stored = handlerResult.result as Record<string, unknown>
            expect(handlerResult.nextAction?.id).toBe('exit')
            expect(invocationResult.invocation.state.currentAction?.awaitingResume).toBeUndefined()
            expect(stored).toMatchObject({ request_id: 'r1', status: 'completed', state: 'succeeded' })
            expect(invocationResult.logs.map((l) => l.message)).toContainEqual(
                expect.stringContaining('The answer was cut.')
            )
            expect(
                Buffer.byteLength(JSON.stringify({ ...invocation.state.variables, answer: stored }))
            ).toBeLessThanOrEqual(5120)
        })

        describe('on resume', () => {
            let executeSpy: jest.SpyInstance
            const deadlineAt = DateTime.now().plus({ hours: 1 }).toISO()!

            const finishedCount = async (outcome: string): Promise<number> => {
                const metric = await register.getSingleMetric('cdp_hogflow_awaited_step_finished')!.get()
                return metric.values.find((v) => v.labels.outcome === outcome)?.value ?? 0
            }

            beforeEach(() => {
                register.resetMetrics()
                executeSpy = jest.spyOn(mockHogFlowFunctionsService, 'executeWithAsyncFunctions')
                invocation.state.currentAction!.awaitingResume = {
                    key: dispatchKey,
                    deadlineAt,
                    dispatch: { id: 't1', run_id: 'r1' },
                    label: 'task',
                    parkedAt: DateTime.now().minus({ minutes: 5 }).toISO()!,
                }
            })

            it.each([true, false])('resumes without dispatch when the flag is %s', async (awaitedStepsEnabled) => {
                delete invocation.state.currentAction!.awaitingResume
                const { invocationResult: parked } = await execute()
                expect(executeSpy).toHaveBeenCalledTimes(1)
                executeSpy.mockClear()
                invocation = parked.invocation
                invocation.state.currentAction!.resumeResult = {
                    key: dispatchKey,
                    status: 'completed',
                    result: { final_message: 'done' },
                }
                const handler = new HogFunctionHandler(
                    mockHogFlowFunctionsService,
                    mockRecipientPreferencesService,
                    mockEmailValidationService,
                    'fetch',
                    null,
                    undefined,
                    { awaitedStepsEnabled }
                )

                const { handlerResult } = await execute(handler)

                expect(executeSpy).not.toHaveBeenCalled()
                expect(handlerResult.nextAction?.id).toBe('exit')
                expect(handlerResult.result).toMatchObject({ status: 'completed', final_message: 'done' })
            })

            it('advances with the dispatch and the run result merged, without re-running the step', async () => {
                invocation.state.currentAction!.resumeResult = {
                    key: dispatchKey,
                    status: 'completed',
                    result: { final_message: 'x'.repeat(5000), pr_urls: ['https://example.com/pr/1'] },
                }

                const { handlerResult, invocationResult } = await execute()

                expect(executeSpy).not.toHaveBeenCalled()
                expect(handlerResult.nextAction?.id).toBe('exit')
                expect(handlerResult.result).toEqual({
                    id: 't1',
                    run_id: 'r1',
                    status: 'completed',
                    final_message: 'x'.repeat(1500),
                    pr_urls: ['https://example.com/pr/1'],
                })
                expect(invocationResult.invocation.state.currentAction?.awaitingResume).toBeUndefined()
                expect(invocationResult.invocation.state.currentAction?.resumeResult).toBeUndefined()
                expect(await finishedCount('completed')).toBe(1)
                const waited = await register.getSingleMetric('cdp_hogflow_awaited_step_wait_seconds')!.get()
                // prom-client types histogram values without metricName, but the runtime sets it.
                const sum = waited.values.find(
                    (v) =>
                        (v as { metricName?: string }).metricName?.endsWith('_sum') && v.labels.outcome === 'completed'
                )
                expect(sum?.value).toBeGreaterThanOrEqual(300)
            })

            it.each([4000, 4700])('fits the resumed result with %s bytes of existing variables', async (usedBytes) => {
                action.output_variable = { key: 'task_result' }
                invocation.state.variables = { ticket_body: 'y'.repeat(usedBytes - '{"ticket_body":""}'.length) }
                invocation.state.currentAction!.resumeResult = {
                    key: dispatchKey,
                    status: 'completed',
                    result: { final_message: 'x'.repeat(5000), pr_urls: ['u'] },
                }

                const { handlerResult } = await execute()

                const stored = handlerResult.result as Record<string, unknown>
                expect(stored.pr_urls).toEqual(['u'])
                expect(
                    Buffer.byteLength(JSON.stringify({ ...invocation.state.variables, task_result: stored }))
                ).toBeLessThanOrEqual(5120)
            })

            it('continues past a completed task whose output is off, and warns in the run log', async () => {
                invocation.state.currentAction!.resumeResult = {
                    key: dispatchKey,
                    status: 'completed',
                    result: { output: { verdict: 'ship' }, warnings: ["'score' is a required property"] },
                }

                const { handlerResult, invocationResult } = await execute()

                expect(handlerResult.nextAction?.id).toBe('exit')
                expect(handlerResult.result).toMatchObject({ output: { verdict: 'ship' } })
                expect(invocationResult.logs).toContainEqual(
                    expect.objectContaining({
                        level: 'warn',
                        message: expect.stringContaining("'score' is a required property"),
                    })
                )
            })

            it('fails the step with the outcome as its result when the task did not complete', async () => {
                invocation.state.currentAction!.resumeResult = {
                    key: dispatchKey,
                    status: 'failed',
                    result: { error_message: 'sandbox crashed' },
                }

                const { handlerResult } = await execute()

                expect(handlerResult.error).toEqual(new Error('The task failed: sandbox crashed'))
                expect(handlerResult.result).toEqual({
                    id: 't1',
                    run_id: 'r1',
                    status: 'failed',
                    error_message: 'sandbox crashed',
                })
                expect(executeSpy).not.toHaveBeenCalled()
                expect(await finishedCount('failed')).toBe(1)
            })

            it('ignores a wake for an earlier visit and keeps waiting', async () => {
                invocation.state.currentAction!.resumeResult = {
                    key: `${invocation.id}:${action.id}:1`,
                    status: 'completed',
                }

                const { handlerResult, invocationResult } = await execute()

                expect(handlerResult.nextAction).toBeUndefined()
                expect(handlerResult.scheduledAt!.toISO()).toBe(deadlineAt)
                expect(invocationResult.invocation.state.currentAction?.resumeResult).toBeUndefined()
                expect(invocationResult.invocation.state.currentAction?.awaitingResume?.key).toBe(dispatchKey)
            })

            it('fails the step when the deadline passes without a wake', async () => {
                invocation.state.currentAction!.awaitingResume!.deadlineAt = DateTime.now()
                    .minus({ minutes: 1 })
                    .toISO()!

                await expect(execute()).rejects.toThrow('Timed out waiting for the task to finish')
                expect(await finishedCount('timed_out')).toBe(1)
            })
        })
    })
})
