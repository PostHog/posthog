import supertest from 'supertest'

import { setupCommonRoutes, setupExpressApp } from '~/common/api/router'
import { PluginServerMode } from '~/common/config'
import { IngestionGeneralServer } from '~/servers/ingestion-general-server'
import { TEST_KAFKA_TOPICS, ensureKafkaTopics } from '~/tests/helpers/kafka'
import { HealthCheckResultError, HealthCheckResultOk } from '~/types'

describe('readiness check', () => {
    it('fails _ready but not _health when only the readiness check fails', async () => {
        const app = setupCommonRoutes(setupExpressApp(), [
            {
                id: 'draining',
                healthcheck: () => new HealthCheckResultOk(),
                readinessCheck: () => new HealthCheckResultError('draining', {}),
            },
        ])
        const listening = app.listen(0, () => {})
        try {
            expect((await supertest(app).get('/_health').send()).status).toEqual(200)
            expect((await supertest(app).get('/_ready').send()).status).toEqual(503)
        } finally {
            listening.close()
        }
    })
})

describe('router', () => {
    jest.retryTimes(3, { logErrorsBeforeRetry: true }) // Flakey due to reliance on kafka/clickhouse
    let server: IngestionGeneralServer

    beforeAll(async () => {
        jest.spyOn(process, 'exit').mockImplementation()

        // A consumer that fails startup on a missing topic leaves the express routes unregistered (404).
        await ensureKafkaTopics(TEST_KAFKA_TOPICS)

        server = new IngestionGeneralServer({
            PLUGIN_SERVER_MODE: PluginServerMode.ingestion_v2,
            INGESTION_PIPELINE: 'ai',
            // The gRPC connection is lazy, so startup needs no live router.
            PERSONHOG_ENABLED: true,
            PERSONHOG_ADDR: 'localhost:50052',
        })
        await server.start()

        server.lifecycle.httpServer = server.lifecycle.expressApp.listen(0, () => {})
    })

    afterAll(async () => {
        await server.stop()
    })

    // these should simply pass under normal conditions
    describe('health and readiness checks', () => {
        it('responds to _health', async () => {
            const res = await supertest(server.lifecycle.expressApp).get(`/_health`).send()

            expect(res.status).toEqual(200)
            expect(res.body).toMatchInlineSnapshot(`
                {
                  "checks": {
                    "ai": "ok",
                    "server-commands": "ok",
                  },
                  "status": "ok",
                }
            `)
        })

        test('responds to _ready', async () => {
            const res = await supertest(server.lifecycle.expressApp).get(`/_ready`).send()

            expect(res.status).toEqual(200)
            expect(res.body).toMatchInlineSnapshot(`
                {
                  "checks": {
                    "ai": "ok",
                    "server-commands": "ok",
                  },
                  "status": "ok",
                }
            `)
        })
    })
})
