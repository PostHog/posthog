import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'

import { randomUUID } from 'node:crypto'
import supertest from 'supertest'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { HOG_EXAMPLES, HOG_FILTERS_EXAMPLES } from '~/cdp/_tests/examples'
import { insertHogFlow } from '~/cdp/_tests/fixtures-hogflows'
import { CdpApi } from '~/cdp/cdp-api'
import { CdpConsumerBaseDeps } from '~/cdp/consumers/cdp-base.consumer'
import { HogFunctionInvocationGlobals } from '~/cdp/types'
import { setupExpressApp } from '~/common/api/router'
import { FakeUsageIngestion } from '~/common/usage-ingestion/_tests/fake-usage-ingestion'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { createTestTeamFixture, insertRow } from '~/tests/helpers/sql'
import { Hub, Team } from '~/types'

jest.setTimeout(30_000)

describe('CdpApi.stop()', () => {
    let hub: Hub
    let cdpDeps: CdpConsumerBaseDeps
    let team: Team

    const globals: Partial<HogFunctionInvocationGlobals> = {
        groups: {},
        person: {
            id: '123',
            name: 'Jane Doe',
            url: 'https://example.com/person/123',
            properties: {
                email: 'example@posthog.com',
            },
        },
        event: {
            uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
            event: '$pageview',
            elements_chain: '',
            distinct_id: '123',
            timestamp: '2021-09-28T14:00:00Z',
            url: 'https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z',
            properties: {
                $lib_version: '1.0.0',
            },
        },
    }

    beforeAll(async () => {
        hub = await createHub({
            SITE_URL: 'http://localhost:8000',
            CDP_FREQUENCY_CAP_VALKEY_HOST: '',
        })
        cdpDeps = createCdpConsumerDeps(hub)
    })

    afterAll(async () => {
        await closeHub(hub)
    })

    beforeEach(async () => {
        team = (await createTestTeamFixture(hub.postgres)).team
    })

    const insertBillableWorkflow = async (): Promise<string> => {
        const templateId = `template-cdp-api-stop-usage-${randomUUID()}`
        const now = new Date().toISOString()
        await insertRow(hub.postgres, 'posthog_hogfunctiontemplate', {
            id: randomUUID(),
            template_id: templateId,
            sha: 'sha',
            name: 'CDP API Stop Usage',
            description: 'Test template',
            code: HOG_EXAMPLES.simple_return_object.hog,
            code_language: 'hog',
            status: 'stable',
            free: true,
            category: [],
            icon_url: null,
            filters: null,
            masking: null,
            mappings: null,
            bytecode: HOG_EXAMPLES.simple_return_object.bytecode,
            inputs_schema: '[]',
            type: 'destination',
            created_at: now,
            updated_at: now,
        })

        const hogFlow = await insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus('active')
                .withExitCondition('exit_only_at_end')
                .withWorkflow({
                    actions: {
                        trigger: {
                            type: 'trigger',
                            config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                        },
                        fn_1: {
                            type: 'function',
                            config: {
                                template_id: templateId,
                                inputs: {},
                            },
                        },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [
                        { from: 'trigger', to: 'fn_1', type: 'continue' },
                        { from: 'fn_1', to: 'exit', type: 'continue' },
                    ],
                })
                .build()
        )
        return hogFlow.id
    }

    const holdFlushTimer = (): { restore: () => void } => {
        const realSetTimeout = globalThis.setTimeout
        const realClearTimeout = globalThis.clearTimeout
        const held = new Set<NodeJS.Timeout>()
        const setSpy = jest.spyOn(globalThis, 'setTimeout').mockImplementation(((
            callback: (...args: any[]) => void,
            delay?: number,
            ...args: any[]
        ) => {
            if (typeof delay === 'number' && delay >= 5_000) {
                const token = { unref: () => token, ref: () => token } as unknown as NodeJS.Timeout
                held.add(token)
                return token
            }
            return realSetTimeout(callback, delay, ...args)
        }) as typeof setTimeout)
        const clearSpy = jest.spyOn(globalThis, 'clearTimeout').mockImplementation(((timer?: NodeJS.Timeout) => {
            if (timer && held.has(timer)) {
                held.delete(timer)
                return
            }
            return realClearTimeout(timer)
        }) as typeof clearTimeout)
        return {
            restore: () => {
                setSpy.mockRestore()
                clearSpy.mockRestore()
            },
        }
    }

    it('drains queued billable usage before resolving', async () => {
        const hogFlowId = await insertBillableWorkflow()
        let requestsSeen = 0
        const usageIngestion = new FakeUsageIngestion({
            beforeRespond: () => {
                requestsSeen += 1
                return Promise.resolve()
            },
        })
        await usageIngestion.start()
        const api = new CdpApi(
            {
                ...hub,
                USAGE_INGESTION_ADDR: usageIngestion.addr,
                USAGE_INGESTION_TLS: false,
                USAGE_INGESTION_REPORT_TEAMS: String(team.id),
            },
            cdpDeps,
            { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() }
        )
        const app = setupExpressApp()
        app.use('/', api.router())
        const server = app.listen(0, () => {})
        const heldTimer = holdFlushTimer()

        try {
            const res = await supertest(app).post(`/api/projects/${team.id}/hog_flows/${hogFlowId}/invocations`).send({
                globals,
                configuration: {},
                current_action_id: 'fn_1',
                mock_async_functions: false,
            })

            expect(res.status).toBe(200)
            expect(res.body.status).toBe('success')
            expect(requestsSeen).toBe(0)
            expect(usageIngestion.accepted).toEqual([])

            heldTimer.restore()
            await api.stop()

            expect(requestsSeen).toBe(1)
            expect(usageIngestion.accepted).toEqual([
                expect.objectContaining({
                    teamId: team.id,
                    usageKey: 'workflow_billable_invocations',
                    quantity: 1,
                }),
            ])
        } finally {
            heldTimer.restore()
            server.close()
            await usageIngestion.stop()
        }
    })

    it('still drains queued billable usage when a sibling teardown step rejects', async () => {
        const hogFlowId = await insertBillableWorkflow()
        const events: string[] = []
        const usageFlushStarted = Promise.withResolvers<void>()
        const releaseUsageAck = Promise.withResolvers<void>()
        const usageIngestion = new FakeUsageIngestion({
            beforeRespond: async () => {
                usageFlushStarted.resolve()
                await releaseUsageAck.promise
                events.push('usage_acked')
            },
        })
        await usageIngestion.start()
        const failingHogQueue = createMockJobQueue()
        failingHogQueue.stopProducer.mockImplementationOnce(() => {
            events.push('sibling_rejected')
            return Promise.reject(new Error('producer stop failed'))
        })

        const api = new CdpApi(
            {
                ...hub,
                USAGE_INGESTION_ADDR: usageIngestion.addr,
                USAGE_INGESTION_TLS: false,
                USAGE_INGESTION_REPORT_TEAMS: String(team.id),
            },
            cdpDeps,
            { hogQueue: failingHogQueue, hogflowQueue: createMockJobQueue() }
        )
        const app = setupExpressApp()
        app.use('/', api.router())
        const server = app.listen(0, () => {})
        const heldTimer = holdFlushTimer()

        try {
            const res = await supertest(app).post(`/api/projects/${team.id}/hog_flows/${hogFlowId}/invocations`).send({
                globals,
                configuration: {},
                current_action_id: 'fn_1',
                mock_async_functions: false,
            })

            expect(res.status).toBe(200)
            expect(res.body.status).toBe('success')
            expect(usageIngestion.accepted).toEqual([])

            heldTimer.restore()
            const stopOutcome = api.stop().then(
                () => ({ status: 'resolved' as const }),
                (error: unknown) => ({ status: 'rejected' as const, error })
            )

            const first = await Promise.race([
                usageFlushStarted.promise.then(() => 'flush_started' as const),
                stopOutcome.then((outcome) => ({ earlyStop: outcome })),
            ])
            expect(first).toBe('flush_started')
            expect(events).toEqual(['sibling_rejected'])

            releaseUsageAck.resolve()
            const settled = await stopOutcome
            expect(settled).toEqual({
                status: 'rejected',
                error: expect.objectContaining({ message: 'producer stop failed' }),
            })

            expect(events).toEqual(['sibling_rejected', 'usage_acked'])
            expect(usageIngestion.accepted).toEqual([
                expect.objectContaining({
                    teamId: team.id,
                    usageKey: 'workflow_billable_invocations',
                    quantity: 1,
                }),
            ])
        } finally {
            releaseUsageAck.resolve()
            heldTimer.restore()
            server.close()
            await usageIngestion.stop()
        }
    })
})
