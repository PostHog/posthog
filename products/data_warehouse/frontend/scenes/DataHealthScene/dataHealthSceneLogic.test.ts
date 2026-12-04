import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { dataHealthSceneLogic } from './dataHealthSceneLogic'

const HEALTH_ISSUES = {
    count: 2,
    results: [
        {
            id: 'view-1',
            name: 'endpoint_backed_view',
            type: 'materialized_view',
            status: 'failed',
            error: 'boom',
            failed_at: null,
            url: null,
        },
        {
            id: 'view-2',
            name: 'orders_daily',
            type: 'materialized_view',
            status: 'failed',
            error: 'boom',
            failed_at: null,
            url: null,
        },
    ],
}

const ENDPOINTS = {
    count: 1,
    results: [
        {
            id: 'e1',
            name: 'revenue',
            is_active: true,
            current_version: 1,
            materialization: {
                name: 'revenue',
                enabled: true,
                ready: false,
                can_materialize: true,
                status: 'Failed',
                error: 'boom',
                saved_query_id: 'view-1',
            },
        },
    ],
}

describe('dataHealthSceneLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    it('holds the views count until endpoints answer, then counts an endpoint-backed view under endpoints only', async () => {
        let releaseEndpoints = (): void => {}
        const endpointsResponse = new Promise<void>((resolve) => {
            releaseEndpoints = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/data_warehouse/data_health_issues/': HEALTH_ISSUES,
                '/api/projects/:project_id/endpoints/': async () => {
                    await endpointsResponse
                    return [200, ENDPOINTS]
                },
            },
        })
        const logic = dataHealthSceneLogic()
        logic.mount()

        await expectLogic(logic, () => {}).toDispatchActions(['loadHealthIssuesSuccess'])
        const viewsBefore = logic.values.signals.find((signal) => signal.key === 'views')
        expect(viewsBefore?.rows).toBeNull()

        releaseEndpoints()
        await expectLogic(logic).toDispatchActions(['loadEndpointsSuccess'])
        const rowsBySignal = Object.fromEntries(
            logic.values.signals.map((signal) => [signal.key, signal.rows?.map((row) => row.name)])
        )
        expect(rowsBySignal).toMatchObject({ views: ['orders_daily'], endpoints: ['revenue'] })
    })
})
