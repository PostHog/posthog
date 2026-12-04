import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'
import { mockProducer } from '~/tests/helpers/mocks/producer.mock'

import { randomUUID } from 'node:crypto'
import http from 'node:http'
import supertest from 'supertest'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { HOG_EXAMPLES, HOG_FILTERS_EXAMPLES } from '~/cdp/_tests/examples'
import { insertHogFlow } from '~/cdp/_tests/fixtures-hogflows'
import { CdpApi } from '~/cdp/cdp-api'
import { CdpConsumerBaseDeps } from '~/cdp/consumers/cdp-base.consumer'
import { HogFunctionInvocationGlobals } from '~/cdp/types'
import { PosthogJwtAudience } from '~/cdp/utils/jwt-utils'
import { ScopedServiceJwt } from '~/cdp/utils/scoped-service-jwt'
import { setupCommonRoutes, setupExpressApp } from '~/common/api/router'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { FakeUsageIngestion } from '~/common/usage-ingestion/_tests/fake-usage-ingestion'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { parseJSON } from '~/common/utils/json-parse'
import { ServerLifecycle } from '~/servers/base-server'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { getFreePort } from '~/tests/helpers/service-process'
import { createTestTeamFixture, insertRow } from '~/tests/helpers/sql'
import { Hub, Team } from '~/types'

jest.mock('node:dns/promises', () => ({
    Resolver: jest.fn().mockImplementation(() => ({
        resolveMx: jest.fn().mockResolvedValue([{ exchange: 'mx.example.com', priority: 10 }]),
    })),
}))

jest.setTimeout(30_000)

describe('CdpApi', () => {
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

    const insertTransactionalWorkflow = async (status: 'active' | 'draft' = 'active'): Promise<string> => {
        const hogFlow = await insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus(status)
                .withExitCondition('exit_only_at_end')
                .withWorkflow({
                    actions: {
                        trigger: { type: 'trigger', config: { type: 'api' } },
                        email: {
                            type: 'function_email',
                            config: {
                                template_id: 'template-email',
                                inputs: {},
                                message_category_type: 'transactional',
                            },
                        },
                    },
                    edges: [{ from: 'trigger', to: 'email', type: 'continue' }],
                })
                .build()
        )
        return hogFlow.id
    }

    const transactionalToken = (teamId: number, hogFlowId: string, extraClaims?: Record<string, string>): string => {
        const jwt = new ScopedServiceJwt(
            PosthogJwtAudience.WORKFLOWS_SEND_TRANSACTIONAL_EMAIL,
            hub.WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET
        )
        return jwt.mint({ team_id: teamId, hog_flow_id: hogFlowId, ...extraClaims })
    }

    describe('stop()', () => {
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
                const res = await supertest(app)
                    .post(`/api/projects/${team.id}/hog_flows/${hogFlowId}/invocations`)
                    .send({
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
                const res = await supertest(app)
                    .post(`/api/projects/${team.id}/hog_flows/${hogFlowId}/invocations`)
                    .send({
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

    describe('transactional mode', () => {
        it('mounts only the two single-send transactional routes and leaves unrelated cdp-api routes 404', async () => {
            const api = new CdpApi(
                hub,
                cdpDeps,
                { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() },
                null,
                { mode: 'transactional' }
            )
            const app = setupCommonRoutes(setupExpressApp(), [api.service])
            app.use('/', api.router())
            const server = app.listen(0, () => {})

            try {
                const health = await supertest(app).get('/_health')
                expect(health.status).toBe(200)
                expect(health.body).toEqual({ status: 'ok', checks: { 'cdp-api-transactional': 'ok' } })

                const ready = await supertest(app).get('/_ready')
                expect(ready.status).toBe(200)
                expect(ready.body).toEqual({ status: 'ok', checks: { 'cdp-api-transactional': 'ok' } })

                expect(
                    (
                        await supertest(app)
                            .post(`/api/projects/${team.id}/hog_flows/flow-1/transactional_email`)
                            .send({})
                    ).status
                ).toBe(401)
                expect(
                    (
                        await supertest(app)
                            .post(`/api/projects/${team.id}/hog_flows/flow-1/transactional_email/send`)
                            .send({})
                    ).status
                ).toBe(401)

                const unmountedPaths: [string, string][] = [
                    ['post', `/api/projects/${team.id}/hog_flows/flow-1/transactional_email/batch`],
                    ['post', `/api/projects/${team.id}/hog_flows/flow-1/transactional_email/send/batch`],
                    ['post', `/api/projects/${team.id}/transactional_email/attachments/uploads`],
                    ['post', `/api/projects/${team.id}/transactional_emails/msg-1/cancel`],
                    ['post', `/api/projects/${team.id}/transactional_emails/msg-1/reschedule`],
                    ['post', `/api/projects/${team.id}/hog_flows/flow-1/invocations`],
                    ['post', `/public/webhooks/hook-1`],
                    ['get', `/api/hog_function_templates`],
                ]
                for (const [method, path] of unmountedPaths) {
                    const response = await (supertest(app) as any)[method](path).send({})
                    expect([path, response.status]).toEqual([path, 404])
                }
            } finally {
                server.close()
                await api.stop()
            }
        })

        it('drains admitted sends before closing HTTP and flushes pending EmailStatusService produces during ServerLifecycle.stop()', async () => {
            const activeFlowId = await insertTransactionalWorkflow('active')
            const draftFlowId = await insertTransactionalWorkflow('draft')
            const intakeProduceStarted = Promise.withResolvers<void>()
            const releaseIntakeProduce = Promise.withResolvers<void>()
            const statusProduceStarted = Promise.withResolvers<void>()
            const releaseStatusProduce = Promise.withResolvers<void>()

            const ackedIntakeTopics: string[] = []
            const ackedStatusRows: Array<{ team_id: number; status: string; reason: string; recipient: string }> = []
            const boundaryProducer = Object.create(mockProducer, {
                produce: {
                    value: jest.fn(async (msg: { topic: string; value?: Buffer }) => {
                        if (msg.topic === hub.EMAIL_STATUS_TOPIC) {
                            statusProduceStarted.resolve()
                            await releaseStatusProduce.promise
                            const rows = (msg.value?.toString() ?? '')
                                .split('\n')
                                .filter(Boolean)
                                .map((line) => parseJSON(line))
                            ackedStatusRows.push(...rows)
                        } else if (msg.topic === hub.CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC) {
                            intakeProduceStarted.resolve()
                            await releaseIntakeProduce.promise
                            ackedIntakeTopics.push(msg.topic)
                        }
                    }),
                },
            }) as KafkaProducerWrapper

            const exitSpy = jest.spyOn(process, 'exit').mockImplementation((() => undefined) as never)
            const lifecycle = new ServerLifecycle({ ...hub, HTTP_SERVER_DRAIN_TIMEOUT_MS: 0 })
            const api = new CdpApi(
                { ...hub, EMAIL_STATUS_ENABLED: true },
                createCdpConsumerDeps(hub, boundaryProducer),
                { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() },
                null,
                { mode: 'transactional', isStopping: () => lifecycle.stopping }
            )
            lifecycle.services.push(api.service)
            lifecycle.expressApp.use('/', api.router())
            setupCommonRoutes(lifecycle.expressApp, lifecycle.services)
            const port = await getFreePort()
            const server = lifecycle.expressApp.listen(port, () => {})
            lifecycle.httpServer = server
            const baseUrl = `http://127.0.0.1:${port}`
            let stopPromise: Promise<void> | undefined

            try {
                expect((await supertest(baseUrl).get('/_ready')).status).toBe(200)
                expect((await supertest(baseUrl).get('/_health')).status).toBe(200)

                const draftRes = await supertest(baseUrl)
                    .post(`/api/projects/${team.id}/hog_flows/${draftFlowId}/transactional_email`)
                    .set('Authorization', `Bearer ${transactionalToken(team.id, draftFlowId)}`)
                    .send({ to: 'paused@example.com', distinct_id: 'user-0', variables: {} })
                expect(draftRes.status).toBe(400)
                await statusProduceStarted.promise

                const activeToken = transactionalToken(team.id, activeFlowId)
                const keepAliveAgent = new http.Agent({ keepAlive: true })
                const inFlightSocketClosed = Promise.withResolvers<void>()
                const inFlightResponsePromise = new Promise<{
                    status: number
                    headers: http.IncomingHttpHeaders
                    body: { status?: string }
                }>((resolve, reject) => {
                    const payload = JSON.stringify({
                        to: 'recipient@example.com',
                        distinct_id: 'user-1',
                        variables: {},
                    })
                    const req = http.request(
                        {
                            hostname: '127.0.0.1',
                            port,
                            path: `/api/projects/${team.id}/hog_flows/${activeFlowId}/transactional_email`,
                            method: 'POST',
                            agent: keepAliveAgent,
                            headers: {
                                Authorization: `Bearer ${activeToken}`,
                                'Content-Type': 'application/json',
                                'Content-Length': Buffer.byteLength(payload),
                                Connection: 'keep-alive',
                            },
                        },
                        (res) => {
                            const chunks: Buffer[] = []
                            res.socket.once('close', () => inFlightSocketClosed.resolve())
                            res.on('data', (chunk) => chunks.push(Buffer.from(chunk)))
                            res.on('end', () => {
                                resolve({
                                    status: res.statusCode ?? 0,
                                    headers: res.headers,
                                    body: parseJSON(Buffer.concat(chunks).toString('utf8')) as { status?: string },
                                })
                            })
                        }
                    )
                    req.on('error', reject)
                    req.end(payload)
                })

                try {
                    await intakeProduceStarted.promise

                    let stopResolved = false
                    stopPromise = lifecycle
                        .stop(() => ({
                            kafkaProducers: [],
                            redisPools: [],
                        }))
                        .then(() => {
                            stopResolved = true
                        })

                    expect((await supertest(baseUrl).get('/_ready')).status).toBe(503)
                    expect((await supertest(baseUrl).get('/_health')).status).toBe(200)
                    for (const path of [
                        `/api/projects/${team.id}/hog_flows/${activeFlowId}/transactional_email`,
                        `/api/projects/${team.id}/hog_flows/${activeFlowId}/transactional_email/send`,
                    ]) {
                        const rejectedDuringDrain = await supertest(baseUrl)
                            .post(path)
                            .set('Authorization', `Bearer ${activeToken}`)
                            .send({ to: 'second@example.com', distinct_id: 'user-2', variables: {} })
                        expect(rejectedDuringDrain.status).toBe(503)
                        expect(rejectedDuringDrain.headers['retry-after']).toBe('1')
                        expect(rejectedDuringDrain.headers['connection']).toBe('close')
                        expect(rejectedDuringDrain.body).toEqual({ error: 'delivery_unavailable' })
                    }

                    expect(stopResolved).toBe(false)

                    releaseIntakeProduce.resolve()
                    const inFlightResponse = await inFlightResponsePromise
                    expect(inFlightResponse.status).toBe(202)
                    expect(inFlightResponse.headers['connection']).toBe('close')
                    expect(inFlightResponse.body.status).toBe('queued')
                    await inFlightSocketClosed.promise
                    expect(ackedIntakeTopics).toEqual([hub.CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC])

                    await Promise.resolve()
                    await Promise.resolve()
                    expect(stopResolved).toBe(false)

                    releaseStatusProduce.resolve()
                    await stopPromise
                    expect(stopResolved).toBe(true)
                    expect(ackedStatusRows).toEqual(
                        expect.arrayContaining([
                            expect.objectContaining({
                                team_id: team.id,
                                status: 'failed',
                                reason: 'transactional_email_paused',
                                recipient: 'paused@example.com',
                            }),
                        ])
                    )
                } finally {
                    keepAliveAgent.destroy()
                }
            } finally {
                releaseIntakeProduce.resolve()
                releaseStatusProduce.resolve()
                await stopPromise?.catch(() => undefined)
                exitSpy.mockRestore()
                server.close()
            }
        })

        it('spends one shared shutdown deadline across onDrain() and EmailStatusService.stop() during ServerLifecycle.stop()', async () => {
            const activeFlowId = await insertTransactionalWorkflow('active')
            const draftFlowId = await insertTransactionalWorkflow('draft')
            const intakeProduceStarted = Promise.withResolvers<void>()
            const releaseIntakeProduce = Promise.withResolvers<void>()
            const statusProduceStarted = Promise.withResolvers<void>()
            const releaseStatusProduce = Promise.withResolvers<void>()
            const boundaryProducer = Object.create(mockProducer, {
                produce: {
                    value: jest.fn(async (msg: { topic: string }) => {
                        if (msg.topic === hub.EMAIL_STATUS_TOPIC) {
                            statusProduceStarted.resolve()
                            await releaseStatusProduce.promise
                        } else if (msg.topic === hub.CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC) {
                            intakeProduceStarted.resolve()
                            await releaseIntakeProduce.promise
                        }
                    }),
                },
            }) as KafkaProducerWrapper

            const exitSpy = jest.spyOn(process, 'exit').mockImplementation((() => undefined) as never)
            const lifecycle = new ServerLifecycle({ ...hub, HTTP_SERVER_DRAIN_TIMEOUT_MS: 0 })
            const api = new CdpApi(
                { ...hub, EMAIL_STATUS_ENABLED: true, CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS: 1_000 },
                createCdpConsumerDeps(hub, boundaryProducer),
                { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() },
                null,
                { mode: 'transactional', isStopping: () => lifecycle.stopping }
            )
            lifecycle.services.push(api.service)
            lifecycle.expressApp.use('/', api.router())
            setupCommonRoutes(lifecycle.expressApp, lifecycle.services)
            const port = await getFreePort()
            const server = lifecycle.expressApp.listen(port, () => {})
            lifecycle.httpServer = server
            const baseUrl = `http://127.0.0.1:${port}`
            let inFlightRequest: Promise<unknown> | undefined
            let stopPromise: Promise<void> | undefined

            try {
                const draftRes = await supertest(baseUrl)
                    .post(`/api/projects/${team.id}/hog_flows/${draftFlowId}/transactional_email`)
                    .set('Authorization', `Bearer ${transactionalToken(team.id, draftFlowId)}`)
                    .send({ to: 'paused@example.com', distinct_id: 'user-0', variables: {} })
                expect(draftRes.status).toBe(400)
                await statusProduceStarted.promise

                let stalledOutcome: 'response' | 'error' | null = null
                inFlightRequest = supertest(baseUrl)
                    .post(`/api/projects/${team.id}/hog_flows/${activeFlowId}/transactional_email`)
                    .set('Authorization', `Bearer ${transactionalToken(team.id, activeFlowId)}`)
                    .send({ to: 'stalled@example.com', distinct_id: 'user-1', variables: {} })
                    .then(
                        () => {
                            stalledOutcome = 'response'
                        },
                        () => {
                            stalledOutcome = 'error'
                        }
                    )

                await intakeProduceStarted.promise

                let stopResolved = false
                jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate'] })
                try {
                    stopPromise = lifecycle
                        .stop(() => ({
                            kafkaProducers: [],
                            redisPools: [],
                        }))
                        .then(() => {
                            stopResolved = true
                        })

                    await jest.advanceTimersByTimeAsync(999)
                    expect(stopResolved).toBe(false)

                    await jest.advanceTimersByTimeAsync(1)
                } finally {
                    jest.useRealTimers()
                }
                const outcome = await Promise.race([
                    stopPromise.then(() => 'stopped'),
                    new Promise((resolve) => setTimeout(() => resolve('timed_out'), 500)),
                ])
                expect(outcome).toBe('stopped')
                expect(stopResolved).toBe(true)
                await inFlightRequest
                expect(stalledOutcome).toBe('error')
            } finally {
                releaseIntakeProduce.resolve()
                releaseStatusProduce.resolve()
                await stopPromise?.catch(() => undefined)
                exitSpy.mockRestore()
                server.close()
                await inFlightRequest
            }
        })
    })
})
