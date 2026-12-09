import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'
import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { Server } from 'http'
import { randomUUID } from 'node:crypto'
import supertest from 'supertest'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { HOG_EXAMPLES, HOG_FILTERS_EXAMPLES, HOG_INPUTS_EXAMPLES } from '~/cdp/_tests/examples'
import { insertHogFunction } from '~/cdp/_tests/fixtures'
import { insertHogFlow } from '~/cdp/_tests/fixtures-hogflows'
import { CdpApi } from '~/cdp/cdp-api'
import { CdpConsumerBaseDeps } from '~/cdp/consumers/cdp-base.consumer'
import { DEACTIVATED_RUN_CANCELED } from '~/cdp/services/organization-admission'
import { template as incomingWebhookTemplate } from '~/cdp/templates/_sources/webhook/incoming_webhook.template'
import { compileHog } from '~/cdp/templates/compiler'
import { compileInputs } from '~/cdp/templates/test/test-helpers'
import { HogFunctionInvocationGlobals } from '~/cdp/types'
import { setupExpressApp } from '~/common/api/router'
import { FakeUsageIngestion } from '~/common/usage-ingestion/_tests/fake-usage-ingestion'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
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
            let stopSettled = false
            const stopPromise = api.stop().finally(() => {
                stopSettled = true
            })

            await usageFlushStarted.promise
            expect(events).toEqual(['sibling_rejected'])
            expect(stopSettled).toBe(false)

            releaseUsageAck.resolve()
            await expect(stopPromise).rejects.toThrow('producer stop failed')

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

describe('CdpApi in enforce mode', () => {
    let hub: Hub
    let team: Team
    let api: CdpApi
    let server: Server
    const app = setupExpressApp()

    const globals: Partial<HogFunctionInvocationGlobals> = {
        groups: {},
        person: { id: '123', name: 'Jane Doe', url: 'https://example.com/person/123', properties: {} },
        event: {
            uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
            event: '$pageview',
            elements_chain: '',
            distinct_id: '123',
            timestamp: '2021-09-28T14:00:00Z',
            url: 'https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z',
            properties: {},
        },
    }

    beforeAll(async () => {
        hub = await createHub({ SITE_URL: 'http://localhost:8000', CDP_FREQUENCY_CAP_VALKEY_HOST: '' })
        api = new CdpApi({ ...hub, CDP_DEACTIVATED_ORGANIZATIONS_MODE: 'enforce' }, createCdpConsumerDeps(hub), {
            hogQueue: createMockJobQueue(),
            hogflowQueue: createMockJobQueue(),
        })
        app.use('/', api.router())
        server = app.listen(0, () => {})
        team = (await createTestTeamFixture(hub.postgres)).team
        await deactivate(team.organization_id)
        await api.start()
    })

    const deactivate = async (organizationId: string): Promise<void> => {
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            'UPDATE posthog_organization SET is_active = false WHERE id = $1',
            [organizationId],
            'deactivateOrganization'
        )
        await api['organizationAdmission'].refreshSnapshot()
    }

    afterAll(async () => {
        await api.stop()
        server.close()
        await closeHub(hub)
    })

    beforeEach(() => {
        mockFetch.mockClear()
    })

    it.each(['template-webhook', 'native-webhook', 'segment-actions-amplitude'])(
        'cancels the test run of a %s destination',
        async (template_id) => {
            const hogFunction = await insertHogFunction(hub.postgres, team.id, {
                ...HOG_EXAMPLES.simple_fetch,
                ...HOG_INPUTS_EXAMPLES.simple_fetch,
                ...HOG_FILTERS_EXAMPLES.no_filters,
                template_id,
            })
            api['hogFunctionManager']['onHogFunctionsReloaded'](team.id, [hogFunction.id])
            const buildInputs = jest.spyOn(api['hogInputsService'], 'buildInputs')

            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_functions/${hogFunction.id}/invocations`)
                .send({ globals, mock_async_functions: false })

            expect([res.status, res.body.status]).toEqual([200, 'skipped'])
            expect(res.body.logs.map((log: any) => log.message)).toEqual([DEACTIVATED_RUN_CANCELED])
            expect(buildInputs).not.toHaveBeenCalled()
            expect(mockFetch).not.toHaveBeenCalled()
        }
    )

    it('skips the step test of a workflow before reading its inputs', async () => {
        const sensitiveValues = jest.spyOn(api['hogFlowExecutor'], 'getSensitiveValues')

        const res = await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
            .send({
                globals,
                mock_async_functions: false,
                current_action_id: 'delay_node',
                configuration: {
                    name: 'Workflow',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        { id: 'delay_node', name: 'Delay', type: 'delay', config: { delay_duration: '1h' } },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                    edges: [
                        { from: 'trigger_node', to: 'delay_node', type: 'continue' },
                        { from: 'delay_node', to: 'exit_node', type: 'continue' },
                    ],
                },
            })

        expect(res.status).toBe(200)
        expect([res.body.status, res.body.nextActionId]).toEqual(['skipped', null])
        expect(res.body.logs.map((log: any) => log.message)).toEqual([DEACTIVATED_RUN_CANCELED])
        expect(sensitiveValues).not.toHaveBeenCalled()
    })

    it('skips the test run of a destination whose organization is deactivated during the run', async () => {
        const { organizationId, team: activeTeam } = await createTestTeamFixture(hub.postgres)
        const hogFunction = await insertHogFunction(hub.postgres, activeTeam.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
        })
        const respond = mockFetch.getMockImplementation()!
        mockFetch.mockImplementationOnce(async (...args) => {
            await deactivate(organizationId)
            return respond(...args)
        })

        const res = await supertest(app)
            .post(`/api/projects/${activeTeam.id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, mock_async_functions: false })

        expect([res.status, res.body.status]).toEqual([200, 'skipped'])
        expect(mockFetch).toHaveBeenCalledTimes(1)
    })

    it('cancels a source webhook as soon as the API learns its organization is deactivated', async () => {
        const { organizationId, team: activeTeam } = await createTestTeamFixture(hub.postgres)
        const hogFunction = await insertHogFunction(hub.postgres, activeTeam.id, {
            type: 'source_webhook',
            hog: incomingWebhookTemplate.code,
            bytecode: await compileHog(incomingWebhookTemplate.code),
            inputs: await compileInputs(incomingWebhookTemplate, {}),
        })
        await deactivate(organizationId)

        const res = await supertest(app)
            .post(`/public/webhooks/${hogFunction.id}`)
            .send({ event: 'my-event', distinct_id: 'test-distinct-id' })

        expect([res.status, res.body]).toEqual([200, { status: 'skipped' }])
    })
})
