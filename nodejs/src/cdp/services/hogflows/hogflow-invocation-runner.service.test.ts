import { mockProducerObserver } from '~/tests/helpers/mocks/producer.mock'

import { DateTime } from 'luxon'
import { randomUUID } from 'node:crypto'
import { gunzipSync } from 'node:zlib'
import { Histogram, register } from 'prom-client'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { FakeSes, startFakeSes } from '~/cdp/_tests/fake-ses'
import { insertHogFunctionTemplate, insertIntegration } from '~/cdp/_tests/fixtures'
import { insertHogFlow } from '~/cdp/_tests/fixtures-hogflows'
import { createCdpCoreServices } from '~/cdp/cdp-services'
import { HogFlow } from '~/cdp/schema/hogflow'
import { createHogFlowInvocation } from '~/cdp/services/hogflows/hogflow-executor.service'
import { HogFlowInvocationRunner } from '~/cdp/services/hogflows/hogflow-invocation-runner.service'
import { TRANSACTIONAL_EMAIL_EVENT } from '~/cdp/services/hogflows/hogflow-sensitivity'
import { EMAIL_QUEUE_PRIORITY } from '~/cdp/services/messaging/email-priority'
import { EmailSendFence } from '~/cdp/services/messaging/email.service'
import { SENSITIVE_VARIABLES_OMITTED } from '~/cdp/services/monitoring/hog-invocation-results.service'
import { CyclotronJobInvocationHogFlow, CyclotronPerson, HogFunctionInvocationGlobals } from '~/cdp/types'
import { convertToHogFunctionFilterGlobal } from '~/cdp/utils/hog-function-filtering'
import {
    KAFKA_APP_METRICS_2,
    KAFKA_EMAIL_STATUS,
    KAFKA_HOG_INVOCATION_RESULTS,
    KAFKA_MESSAGE_ASSETS,
} from '~/common/config/kafka-topics'
import { RedisClient, RedisClientPipeline, RedisV2 } from '~/common/redis/redis-v2'
import { InternalCaptureEvent, InternalCaptureService } from '~/common/services/internal-capture'
import { FakeUsageIngestion } from '~/common/usage-ingestion/_tests/fake-usage-ingestion'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { createRedisFromConfig } from '~/common/utils/db/redis'
import { parseJSON } from '~/common/utils/json-parse'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { createTestTeamFixture } from '~/tests/helpers/sql'
import { Hub, Team } from '~/types'

jest.setTimeout(30_000)

jest.mock('node:dns/promises', () => ({
    Resolver: jest.fn().mockImplementation(() => ({
        resolveMx: () => Promise.resolve([{ exchange: 'mx.example.com', priority: 10 }]),
        resolve4: () => Promise.resolve(['192.0.2.1']),
        resolve6: () => Promise.resolve([]),
    })),
}))

async function queueToSendCount(source: string): Promise<number> {
    const name = 'cdp_email_queue_to_send_ms'
    const samples = (await (register.getSingleMetric(name) as Histogram | undefined)?.get())?.values ?? []
    return samples
        .filter((sample) => sample.metricName === `${name}_count` && sample.labels.source === source)
        .reduce((sum, sample) => sum + sample.value, 0)
}

function producedRows(topic: string): Record<string, any>[] {
    return mockProducerObserver
        .getProducedKafkaMessagesForTopic(topic)
        .flatMap((message) => {
            const raw = typeof message.value === 'string' ? message.value : JSON.stringify(message.value)
            return raw.split('\n').filter(Boolean)
        })
        .map((line) => parseJSON(line))
}

describe('HogFlowInvocationRunner', () => {
    let hub: Hub
    let team: Team
    let ses: FakeSes
    let usageIngestion: FakeUsageIngestion
    let recipient: string
    let integration: { id: number }
    let template: { template_id: string }
    let hogFlow: HogFlow
    let capturedEvents: InternalCaptureEvent[]
    let runner: HogFlowInvocationRunner
    let services: ReturnType<typeof createCdpCoreServices>
    let frequencyCapClient: Awaited<ReturnType<typeof createRedisFromConfig>>
    let frequencyCapValkey: RedisV2

    beforeAll(async () => {
        hub = await createHub()
        frequencyCapClient = await createRedisFromConfig({ url: hub.REDIS_URL, name: 'test-frequency-cap' })
        frequencyCapValkey = {
            useClient: (_options, callback) => callback(frequencyCapClient as RedisClient),
            usePipeline: async (_options, callback) => {
                const pipeline = frequencyCapClient.pipeline()
                callback(pipeline as unknown as RedisClientPipeline)
                return await pipeline.exec()
            },
        }
    })

    afterAll(async () => {
        await frequencyCapClient?.quit()
        await closeHub(hub)
    })

    beforeEach(async () => {
        recipient = `${randomUUID()}@example.com`
        capturedEvents = []
        mockProducerObserver.resetKafkaProducer()

        team = (await createTestTeamFixture(hub.postgres)).team
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `INSERT INTO workflows_teamworkflowsconfig
                (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                 email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier)
             VALUES ($1, true, 'off', '', '', 0)`,
            [team.id],
            'test-seed-workflows-config'
        )
        ses = await startFakeSes({
            [hub.SES_TRACKED_CONFIGURATION_SET]: { tracking: true },
            [hub.SES_UNTRACKED_CONFIGURATION_SET]: { tracking: false },
        })
        usageIngestion = new FakeUsageIngestion()
        await usageIngestion.start()

        integration = await insertIntegration(hub.postgres, team.id, {
            id: team.id,
            kind: 'email',
            config: {
                email: 'sender@posthog-test.com',
                name: 'Sender',
                domain: 'posthog-test.com',
                verified: true,
                provider: 'ses',
            },
        })
        template = await insertHogFunctionTemplate(hub.postgres, {
            id: `template-runner-test-${team.id}`,
            name: 'Transactional email runner test',
            code: 'sendEmail(inputs.email)',
            inputs_schema: [
                {
                    type: 'native_email',
                    key: 'email',
                    label: 'Email message',
                    integration: 'email',
                    required: true,
                    secret: false,
                    description: '',
                    templating: 'liquid',
                },
            ],
        })
        hogFlow = await insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus('active')
                .withWorkflow({
                    actions: {
                        trigger: { type: 'trigger', config: { type: 'api' } },
                        email: {
                            type: 'function_email',
                            config: {
                                template_id: template.template_id,
                                message_category_type: 'transactional',
                                sensitive: true,
                                tracking_enabled: true,
                                click_tracking_enabled: true,
                                utm_tags_enabled: true,
                                inputs: {
                                    email: {
                                        templating: 'liquid',
                                        value: {
                                            to: { email: '{{ event.properties.to }}', name: 'Recipient' },
                                            from: { integrationId: integration.id, email: 'sender@posthog-test.com' },
                                            subject: 'Your login code {{ variables.code }}',
                                            text: 'Code: {{ variables.code }}',
                                            html: '<p>Code: {{ variables.code }}</p><a href="https://example.com/verify">Verify</a>',
                                        },
                                    },
                                },
                            },
                        },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [
                        { from: 'trigger', to: 'email', type: 'continue' },
                        { from: 'email', to: 'exit', type: 'continue' },
                    ],
                } as any)
                .build()
        )

        const baseDeps = createCdpConsumerDeps(hub)
        const internalCaptureService = {
            capture: (event: InternalCaptureEvent) => {
                capturedEvents.push(event)
                return Promise.resolve()
            },
        } as unknown as InternalCaptureService

        services = createCdpCoreServices(
            {
                ...hub,
                SES_REGION: 'us-east-1',
                SES_ENDPOINT: ses.endpoint,
                SES_ACCESS_KEY_ID: 'test-key',
                SES_SECRET_ACCESS_KEY: 'test-secret',
                EMAIL_STATUS_ENABLED: true,
                HOG_INVOCATION_RESULTS_ENABLED: true,
                USAGE_INGESTION_ADDR: usageIngestion.addr,
                USAGE_INGESTION_TLS: false,
                USAGE_INGESTION_REPORT_TEAMS: String(team.id),
            },
            {
                ...baseDeps,
                internalCaptureService,
                frequencyCapValkey,
            },
            'hogflow-invocation-runner-test'
        )
        runner = services.hogFlowInvocationRunner
    })

    afterEach(async () => {
        await runner?.drainUsage()
        await services?.invocationResultsService.stop()
        services?.emailService.sesTransport?.destroy()
        await usageIngestion?.stop()
        await ses?.close()
    })

    function buildInvocation(
        flow: HogFlow,
        {
            to = recipient,
            person,
            queue = 'email',
            overrides = {},
        }: {
            to?: string
            person?: CyclotronPerson
            queue?: CyclotronJobInvocationHogFlow['queue']
            overrides?: Partial<CyclotronJobInvocationHogFlow>
        } = {}
    ): CyclotronJobInvocationHogFlow {
        const queueCreatedAt = DateTime.utc().minus({ seconds: 2 })
        const event: HogFunctionInvocationGlobals['event'] = {
            uuid: randomUUID(),
            event: TRANSACTIONAL_EMAIL_EVENT,
            distinct_id: person?.id ?? 'user-123',
            timestamp: queueCreatedAt.toISO()!,
            url: '',
            properties: { to },
            elements_chain: '',
        }
        const variables = { code: 'secret-otp-9482' }
        const triggerGlobals: HogFunctionInvocationGlobals = {
            event,
            person,
            project: {
                id: team.id,
                name: team.name,
                url: `${hub.SITE_URL}/project/${team.id}`,
            },
            variables,
        }
        const filterGlobals = convertToHogFunctionFilterGlobal({
            event,
            person,
            groups: {},
            variables,
        })
        const invocation = createHogFlowInvocation(triggerGlobals, flow, filterGlobals)
        invocation.person = person
        invocation.queue = queue
        invocation.queuePriority = EMAIL_QUEUE_PRIORITY.fast
        invocation.queueCreatedAt = queueCreatedAt
        invocation.state.triggerMetricPending = true
        invocation.state.acceptedAt = queueCreatedAt.toISO()!
        return { ...invocation, ...overrides }
    }

    it('executes a claimed transactional HogFlow invocation through the SES fence and flushes all side effects and usage', async () => {
        const invocation = buildInvocation(hogFlow)
        const queueToSendBefore = await queueToSendCount('transactional_api')
        const fencedMessageIds: string[] = []

        const emailSendFence: EmailSendFence = async ({ messageId, send }) => {
            fencedMessageIds.push(messageId)
            return await send()
        }

        const result = await runner.executeInvocation(invocation, { emailSendFence })
        await runner.queueInvocationResultsAndFlush([result])
        await runner.drainUsage()

        expect(result.finished).toBe(true)
        expect(result.error).toBeUndefined()

        expect(fencedMessageIds).toEqual([invocation.id])
        expect(ses.sent).toHaveLength(1)
        expect(ses.sent[0].to[0]).toContain(recipient)
        expect(ses.sent[0].subject).toBe('Your login code secret-otp-9482')
        expect(ses.sent[0].html).toContain('Code: secret-otp-9482')
        expect(ses.sent[0].html).toContain('utm_source=posthog')
        expect(ses.sent[0].html).toContain('ses:tags="phl:0"')
        expect(ses.sent[0].configurationSet).toBe(hub.SES_TRACKED_CONFIGURATION_SET)
        expect(ses.sent[0].tags.ph_msg).toBe(invocation.id)

        expect((await queueToSendCount('transactional_api')) - queueToSendBefore).toBe(1)

        const metrics = producedRows(KAFKA_APP_METRICS_2).filter((row) => row.team_id === team.id)
        expect(metrics.map((row) => row.metric_name)).toEqual(
            expect.arrayContaining(['triggered', 'email_sent', 'billable_invocation'])
        )

        const lifecycleRows = producedRows(KAFKA_HOG_INVOCATION_RESULTS).filter(
            (row) => row.invocation_id === invocation.id
        )
        expect(lifecycleRows).toHaveLength(1)
        expect(lifecycleRows[0].status).toBe('succeeded')
        const decodedGlobals = gunzipSync(Buffer.from(lifecycleRows[0].invocation_globals, 'base64')).toString('utf8')
        expect(decodedGlobals).not.toContain('secret-otp-9482')
        expect(decodedGlobals).toContain(SENSITIVE_VARIABLES_OMITTED)

        const statusRows = producedRows(KAFKA_EMAIL_STATUS).filter((row) => row.message_id === invocation.id)
        expect(statusRows).toHaveLength(1)
        expect(statusRows[0]).toMatchObject({
            team_id: team.id,
            message_id: invocation.id,
            status: 'sent',
            provider_message_id: ses.sent[0].messageId,
        })

        const assetRows = producedRows(KAFKA_MESSAGE_ASSETS).filter((row) => row.invocation_id === invocation.id)
        expect(assetRows).toHaveLength(1)

        const sentEvents = capturedEvents.filter((event) => event.event === '$workflows_email_sent')
        expect(sentEvents).toHaveLength(1)
        expect(sentEvents[0].properties).toMatchObject({
            $workflow_id: hogFlow.id,
            $workflow_invocation_id: invocation.id,
            $email_message_id: ses.sent[0].messageId,
            $email_transactional: true,
        })
        expect(sentEvents[0].properties?.$email_subject).toBeUndefined()

        expect(usageIngestion.accepted).toEqual([
            expect.objectContaining({
                teamId: team.id,
                usageKey: 'workflow_emails_sent',
                recordId: `flow:${invocation.id}:0:email`,
                quantity: 1,
            }),
        ])
    })

    it('refused by fence skips SES, records failed status, and bills nothing', async () => {
        const invocation = buildInvocation(hogFlow)
        const queueToSendBefore = await queueToSendCount('transactional_api')

        const result = await runner.executeInvocation(invocation, {
            emailSendFence: () =>
                Promise.resolve({ kind: 'refused', errorName: 'FenceRefused', message: 'send refused by fence' }),
        })
        await runner.queueInvocationResultsAndFlush([result])
        await runner.drainUsage()

        expect(ses.sent).toHaveLength(0)
        expect((await queueToSendCount('transactional_api')) - queueToSendBefore).toBe(0)
        expect(result.finished).toBe(true)
        expect(result.invocation.queueScheduledAt).toBeUndefined()
        expect(usageIngestion.accepted).toEqual([])

        const statusRows = producedRows(KAFKA_EMAIL_STATUS).filter((row) => row.message_id === invocation.id)
        expect(statusRows).toEqual([expect.objectContaining({ status: 'failed' })])
    })

    it('throttled by fence reschedules without billing and counts triggered once across retry', async () => {
        const invocation = buildInvocation(hogFlow)
        const queueToSendBefore = await queueToSendCount('transactional_api')

        const throttled = await runner.executeInvocation(invocation, {
            emailSendFence: () =>
                Promise.resolve({
                    kind: 'not_sent',
                    reason: 'throttled',
                    errorName: 'ThrottlingException',
                    message: 'throttled by fence',
                }),
        })
        await runner.queueInvocationResultsAndFlush([throttled])
        await runner.drainUsage()

        expect(ses.sent).toHaveLength(0)
        expect((await queueToSendCount('transactional_api')) - queueToSendBefore).toBe(0)
        expect(throttled.finished).toBe(false)
        expect(throttled.invocation.queueScheduledAt).toBeDefined()
        expect(usageIngestion.accepted).toEqual([])
        expect(producedRows(KAFKA_EMAIL_STATUS).filter((row) => row.message_id === invocation.id)).toEqual([])

        const persistedState = parseJSON(JSON.stringify(throttled.invocation.state))
        const dequeuedForRetry: CyclotronJobInvocationHogFlow = {
            ...buildInvocation(hogFlow, {
                overrides: {
                    id: throttled.invocation.id,
                    queuePriority: throttled.invocation.queuePriority,
                    queueParameters: throttled.invocation.queueParameters,
                    queueMetadata: throttled.invocation.queueMetadata,
                    queueCreatedAt: throttled.invocation.queueCreatedAt,
                },
            }),
            state: persistedState,
        }
        const resumed = await runner.executeInvocation(dequeuedForRetry, {
            emailSendFence: ({ send }) => send(),
        })
        await runner.queueInvocationResultsAndFlush([resumed])
        await runner.drainUsage()

        expect(resumed.finished).toBe(true)
        expect(ses.sent).toHaveLength(1)

        const flowMetrics = producedRows(KAFKA_APP_METRICS_2).filter(
            (row) => row.team_id === team.id && row.app_source === 'hog_flow'
        )
        const countOf = (name: string) =>
            flowMetrics.filter((row) => row.metric_name === name).reduce((sum, row) => sum + row.count, 0)
        expect(countOf('triggered')).toBe(1)
        expect(countOf('email_sent')).toBe(1)
        expect(usageIngestion.accepted).toEqual([
            expect.objectContaining({
                teamId: team.id,
                usageKey: 'workflow_emails_sent',
                recordId: `flow:${invocation.id}:0:email`,
                quantity: 1,
            }),
        ])
    })

    it('releases a frequency cap hold line when a held run leaves its step so a later send is not blocked', async () => {
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE workflows_teamworkflowsconfig
             SET marketing_frequency_cap_max_messages = 1,
                 marketing_frequency_cap_window_days = 1,
                 marketing_frequency_cap_hold_hours = 48
             WHERE team_id = $1`,
            [team.id],
            'test-enable-frequency-cap'
        )
        const marketingFlow = await insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus('active')
                .withWorkflow({
                    actions: {
                        trigger: { type: 'trigger', config: { type: 'api' } },
                        email: {
                            type: 'function_email',
                            config: {
                                template_id: template.template_id,
                                message_category_type: 'marketing',
                                inputs: {
                                    email: {
                                        templating: 'liquid',
                                        value: {
                                            to: { email: '{{ event.properties.to }}', name: 'Recipient' },
                                            from: { integrationId: integration.id, email: 'sender@posthog-test.com' },
                                            subject: 'Marketing update',
                                            text: 'Update',
                                            html: '<p>Update</p>',
                                        },
                                    },
                                },
                            },
                        },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [
                        { from: 'trigger', to: 'email', type: 'continue' },
                        { from: 'email', to: 'exit', type: 'continue' },
                    ],
                } as any)
                .build()
        )

        const person: CyclotronPerson = {
            id: randomUUID(),
            name: 'Capped Person',
            properties: {},
            url: '',
        }
        const firstRecipient = `${randomUUID()}@example.com`
        const secondRecipient = `${randomUUID()}@example.com`
        let nowMs = Date.now()
        const nowSpy = jest.spyOn(Date, 'now').mockImplementation(() => nowMs)

        try {
            const firstSend = await runner.executeInvocation(
                buildInvocation(marketingFlow, { to: firstRecipient, person, queue: 'email' })
            )
            expect(firstSend.finished).toBe(true)
            expect(ses.sent).toHaveLength(1)

            nowMs += 1_000
            const held = await runner.executeInvocation(
                buildInvocation(marketingFlow, { to: firstRecipient, person, queue: 'hog' })
            )
            expect(held.finished).toBe(false)
            expect(ses.sent).toHaveLength(1)

            await services.emailSuppressionService.recordComplaints(team.id, [firstRecipient])
            services.emailSuppressionService.clear()

            nowMs += 1_000
            const skipped = await runner.executeInvocation(held.invocation)
            expect(skipped.finished).toBe(true)

            nowMs += 25 * 60 * 60 * 1000
            const afterWindow = await runner.executeInvocation(
                buildInvocation(marketingFlow, { to: secondRecipient, person, queue: 'email' })
            )
            expect(afterWindow.finished).toBe(true)
            expect(ses.sent).toHaveLength(2)
            expect(ses.sent[1].to[0]).toContain(secondRecipient)
        } finally {
            nowSpy.mockRestore()
        }
    })
})
