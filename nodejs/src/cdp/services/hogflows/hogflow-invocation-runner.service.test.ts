import { mockProducerObserver } from '~/tests/helpers/mocks/producer.mock'

import { DateTime } from 'luxon'
import { randomUUID } from 'node:crypto'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { FakeSes, startFakeSes } from '~/cdp/_tests/fake-ses'
import { insertHogFunctionTemplate, insertIntegration } from '~/cdp/_tests/fixtures'
import { insertHogFlow } from '~/cdp/_tests/fixtures-hogflows'
import { createCdpCoreServices } from '~/cdp/cdp-services'
import { EmailAttachmentMetadata } from '~/cdp/schema/cyclotron'
import { HogFlow } from '~/cdp/schema/hogflow'
import { createHogFlowInvocation } from '~/cdp/services/hogflows/hogflow-executor.service'
import { HogFlowInvocationRunner } from '~/cdp/services/hogflows/hogflow-invocation-runner.service'
import { TRANSACTIONAL_EMAIL_EVENT } from '~/cdp/services/hogflows/hogflow-sensitivity'
import { EMAIL_QUEUE_PRIORITY } from '~/cdp/services/messaging/email-priority'
import { EmailSendFence } from '~/cdp/services/messaging/email.service'
import { CyclotronJobInvocationHogFlow, CyclotronPerson, HogFunctionInvocationGlobals } from '~/cdp/types'
import { convertToHogFunctionFilterGlobal } from '~/cdp/utils/hog-function-filtering'
import { KAFKA_APP_METRICS_2, KAFKA_EMAIL_STATUS } from '~/common/config/kafka-topics'
import { FakeUsageIngestion } from '~/common/usage-ingestion/_tests/fake-usage-ingestion'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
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
    let submittedUsageRecordIds: string[]
    let recipient: string
    let integration: { id: number }
    let template: { template_id: string }
    let hogFlow: HogFlow
    let runner: HogFlowInvocationRunner
    let services: ReturnType<typeof createCdpCoreServices>

    beforeAll(async () => {
        hub = await createHub()
    })

    afterAll(async () => {
        await closeHub(hub)
    })

    beforeEach(async () => {
        recipient = `${randomUUID()}@example.com`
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
        submittedUsageRecordIds = []
        usageIngestion = new FakeUsageIngestion({
            beforeRespond: (recordIds) => {
                submittedUsageRecordIds.push(...recordIds)
                return Promise.resolve()
            },
        })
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
                                inputs: {
                                    email: {
                                        templating: 'liquid',
                                        value: {
                                            to: { email: '{{ event.properties.to }}', name: 'Recipient' },
                                            from: { integrationId: integration.id, email: 'sender@posthog-test.com' },
                                            subject: 'Your login code',
                                            text: 'Code',
                                            html: '<p>Code</p>',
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
            baseDeps,
            'hogflow-invocation-runner-test'
        )
        runner = services.hogFlowInvocationRunner
    })

    afterEach(async () => {
        await services?.cdpUsageReporter.shutdown()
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
        const triggerGlobals: HogFunctionInvocationGlobals = {
            event,
            person,
            project: {
                id: team.id,
                name: team.name,
                url: `${hub.SITE_URL}/project/${team.id}`,
            },
            variables: {},
        }
        const filterGlobals = convertToHogFunctionFilterGlobal({
            event,
            person,
            groups: {},
            variables: {},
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

    function flowMetricCount(name: string): number {
        return producedRows(KAFKA_APP_METRICS_2)
            .filter((row) => row.team_id === team.id && row.app_source === 'hog_flow' && row.metric_name === name)
            .reduce((sum, row) => sum + row.count, 0)
    }

    it('runs a claimed transactional invocation through the SES fence and records status and deduplicated usage', async () => {
        const invocation = buildInvocation(hogFlow)
        const fencedMessageIds: string[] = []
        const emailSendFence: EmailSendFence = async ({ messageId, send }) => {
            fencedMessageIds.push(messageId)
            return await send()
        }

        const result = await runner.executeInvocation(invocation, emailSendFence)
        await services.invocationResultsService.queueInvocationResultsAndFlush([result])
        await services.cdpUsageReporter.shutdown()

        expect(result.finished).toBe(true)
        expect(result.error).toBeUndefined()
        expect(fencedMessageIds).toEqual([invocation.id])
        expect(ses.sent).toHaveLength(1)
        expect(ses.sent[0].to[0]).toContain(recipient)
        expect(flowMetricCount('triggered')).toBe(1)
        expect(flowMetricCount('email_sent')).toBe(1)
        expect(producedRows(KAFKA_EMAIL_STATUS).filter((row) => row.message_id === invocation.id)).toEqual([
            expect.objectContaining({
                team_id: team.id,
                message_id: invocation.id,
                status: 'sent',
                provider_message_id: ses.sent[0].messageId,
            }),
        ])
        expect(usageIngestion.accepted).toEqual([
            expect.objectContaining({
                teamId: team.id,
                usageKey: 'workflow_emails_sent',
                quantity: 1,
            }),
        ])

        const replay = await runner.executeInvocation(
            buildInvocation(hogFlow, { overrides: { id: invocation.id } }),
            emailSendFence
        )
        expect(replay.finished).toBe(true)
        expect(replay.error).toBeUndefined()
        expect(ses.sent).toHaveLength(2)
        await services.cdpUsageReporter.shutdown()
        expect(submittedUsageRecordIds).toHaveLength(2)
        expect(submittedUsageRecordIds[0]).toBe(submittedUsageRecordIds[1])
        expect(usageIngestion.accepted).toHaveLength(1)
    })

    it.each([
        {
            name: 'throws during post-send settlement',
            fence: (async ({ send }) => {
                await send()
                throw new Error('delivery state write failed')
            }) as EmailSendFence,
        },
        {
            name: 'returns not_sent after SES accepted',
            fence: (async ({ send }) => {
                await send()
                return {
                    kind: 'not_sent' as const,
                    reason: 'throttled' as const,
                    errorName: 'ThrottlingException' as const,
                    message: 'settlement write failed',
                }
            }) as EmailSendFence,
        },
        {
            name: 'returns not_sent while SES is still in flight and calls send twice',
            fence: (({ send }) => {
                void send()
                void send()
                return Promise.resolve({
                    kind: 'not_sent' as const,
                    reason: 'throttled' as const,
                    errorName: 'ThrottlingException' as const,
                    message: 'lease expired mid-send',
                })
            }) as EmailSendFence,
        },
    ])('preserves an accepted SES send and usage when the fence $name', async ({ fence }) => {
        const invocation = buildInvocation(hogFlow)

        const result = await runner.executeInvocation(invocation, fence)
        await services.invocationResultsService.queueInvocationResultsAndFlush([result])
        await services.cdpUsageReporter.shutdown()

        expect(result.finished).toBe(true)
        expect(result.error).toBeUndefined()
        expect(result.invocation.queueScheduledAt).toBeUndefined()
        expect(ses.sent).toHaveLength(1)
        expect(producedRows(KAFKA_EMAIL_STATUS).filter((row) => row.message_id === invocation.id)).toEqual([
            expect.objectContaining({
                message_id: invocation.id,
                status: 'sent',
                provider_message_id: ses.sent[0].messageId,
            }),
        ])
        expect(usageIngestion.accepted).toEqual([
            expect.objectContaining({ teamId: team.id, usageKey: 'workflow_emails_sent', quantity: 1 }),
        ])
    })

    it('preserves an ambiguous SES outcome instead of letting a fence reschedule a duplicate send', async () => {
        ses.failOnce('accept-then-drop-connection')
        const invocation = buildInvocation(hogFlow)
        let observedKind: string | undefined

        const result = await runner.executeInvocation(invocation, async ({ send }) => {
            observedKind = (await send()).kind
            return {
                kind: 'not_sent',
                reason: 'throttled',
                errorName: 'ThrottlingException',
                message: 'conflicting fence outcome',
            }
        })

        await services.invocationResultsService.queueInvocationResultsAndFlush([result])

        expect(observedKind).toBe('unknown')
        expect(ses.sent).toHaveLength(1)
        expect(result.finished).toBe(true)
        expect(result.invocation.queueScheduledAt).toBeUndefined()
        expect(producedRows(KAFKA_EMAIL_STATUS).filter((row) => row.message_id === invocation.id)).toEqual([
            expect.objectContaining({ status: 'failed' }),
        ])
    })

    it('refused by fence skips SES, records failed status, and bills nothing', async () => {
        const invocation = buildInvocation(hogFlow)

        const result = await runner.executeInvocation(invocation, () =>
            Promise.resolve({ kind: 'refused', errorName: 'FenceRefused', message: 'send refused by fence' })
        )
        await services.invocationResultsService.queueInvocationResultsAndFlush([result])
        await services.cdpUsageReporter.shutdown()

        expect(ses.sent).toHaveLength(0)
        expect(result.finished).toBe(true)
        expect(result.invocation.queueScheduledAt).toBeUndefined()
        expect(usageIngestion.accepted).toEqual([])
        expect(producedRows(KAFKA_EMAIL_STATUS).filter((row) => row.message_id === invocation.id)).toEqual([
            expect.objectContaining({ status: 'failed' }),
        ])
    })

    it('throttled by fence reschedules without billing and counts triggered once across retry', async () => {
        const invocation = buildInvocation(hogFlow)

        const throttled = await runner.executeInvocation(invocation, () =>
            Promise.resolve({
                kind: 'not_sent',
                reason: 'throttled',
                errorName: 'ThrottlingException',
                message: 'throttled by fence',
            })
        )
        await services.invocationResultsService.queueInvocationResultsAndFlush([throttled])
        await services.cdpUsageReporter.shutdown()

        expect(ses.sent).toHaveLength(0)
        expect(throttled.finished).toBe(false)
        expect(throttled.invocation.queueScheduledAt).toBeDefined()
        expect(usageIngestion.accepted).toEqual([])
        expect(producedRows(KAFKA_EMAIL_STATUS).filter((row) => row.message_id === invocation.id)).toEqual([])

        const resumed = await runner.executeInvocation(throttled.invocation, ({ send }) => send())
        await services.invocationResultsService.queueInvocationResultsAndFlush([resumed])
        await services.cdpUsageReporter.shutdown()

        expect(resumed.finished).toBe(true)
        expect(ses.sent).toHaveLength(1)
        expect(flowMetricCount('triggered')).toBe(1)
        expect(flowMetricCount('email_sent')).toBe(1)
        expect(usageIngestion.accepted).toEqual([
            expect.objectContaining({ teamId: team.id, usageKey: 'workflow_emails_sent', quantity: 1 }),
        ])
    })

    it('closes the send callback after the fence settles so a late call cannot send to SES', async () => {
        const invocation = buildInvocation(hogFlow)
        let savedSend: (() => Promise<unknown>) | undefined

        const throttled = await runner.executeInvocation(invocation, ({ send }) => {
            savedSend = send
            return Promise.resolve({
                kind: 'not_sent',
                reason: 'throttled',
                errorName: 'ThrottlingException',
                message: 'throttled by fence',
            })
        })

        expect(throttled.finished).toBe(false)
        expect(savedSend).toBeDefined()
        const lateOutcome = await savedSend!()
        expect(lateOutcome).toMatchObject({ kind: 'refused', errorName: 'FenceClosed' })
        expect(ses.sent).toHaveLength(0)
    })

    it('fails an invocation with unreadable sealed state without calling SES or billing', async () => {
        const invocation = buildInvocation(hogFlow, {
            overrides: { stateUnreadable: true },
        })

        const result = await runner.executeInvocation(invocation, ({ send }) => send())
        await services.invocationResultsService.queueInvocationResultsAndFlush([result])
        await services.cdpUsageReporter.shutdown()

        expect(result.finished).toBe(true)
        expect(result.error).toBe('The run state could not be decrypted')
        expect(ses.sent).toHaveLength(0)
        expect(flowMetricCount('triggered')).toBe(1)
        expect(usageIngestion.accepted).toEqual([])
    })

    it.each([
        {
            name: 'cancel-requested invocation',
            build: () => buildInvocation(hogFlow, { overrides: { cancelRequestedAt: DateTime.utc() } }),
        },
        {
            name: 'archived workflow invocation',
            build: () => buildInvocation({ ...hogFlow, status: 'archived' }),
        },
    ])('cancels a $name without sending or billing while still counting triggered', async ({ build }) => {
        const invocation = build()

        const result = await runner.executeInvocation(invocation, ({ send }) => send())
        await services.invocationResultsService.queueInvocationResultsAndFlush([result])
        await services.cdpUsageReporter.shutdown()

        expect(result.finished).toBe(true)
        expect(result.canceled).toBe(true)
        expect(ses.sent).toHaveLength(0)
        expect(flowMetricCount('triggered')).toBe(1)
        expect(usageIngestion.accepted).toEqual([])
    })

    it.each(['fresh send', 'email-queue continuation'] as const)(
        'rejects an email with attachments on a %s that bypassed the email worker admission path',
        async (shape) => {
            const attachment: EmailAttachmentMetadata = {
                filename: 'test.pdf',
                contentType: 'application/pdf',
                sizeBytes: 128,
                sha256: 'a'.repeat(64),
            }
            let invocation = buildInvocation(hogFlow, { queue: shape === 'fresh send' ? 'email' : 'hogflow' })
            invocation.state.send = { tracking: { captureEngagement: false }, attachments: [attachment] }
            if (shape === 'email-queue continuation') {
                const routed = await services.hogFlowExecutor.execute(invocation)
                expect(routed.finished).toBe(false)
                expect(routed.invocation.queue).toBe('email')
                invocation = routed.invocation
            }

            await expect(runner.executeInvocation(invocation, ({ send }) => send())).rejects.toThrow(
                'Emails with attachments must run through the email worker admission path'
            )
            expect(ses.sent).toHaveLength(0)
        }
    )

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
            expect(held.metrics).toContainEqual(expect.objectContaining({ metric_name: 'message_frequency_cap_held' }))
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
