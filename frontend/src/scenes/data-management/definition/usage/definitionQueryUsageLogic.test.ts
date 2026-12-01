import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { definitionQueryUsageLogic } from './definitionQueryUsageLogic'

const QUERY_USAGE = { total: 12, previous_total: 8, daily: [{ date: '2026-03-31', count: 12 }], tracked_since: null }

function retrieveResponse({ request }: { request: Request }): [number, Record<string, unknown>] {
    const withUsage = new URL(request.url).searchParams.get('include') === 'query_usage'
    return [200, { id: '1', name: 'signed_up', query_usage: withUsage ? QUERY_USAGE : null }]
}

describe('definitionQueryUsageLogic', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team/event_definitions/:id': retrieveResponse,
                '/api/projects/:team/property_definitions/:id': retrieveResponse,
            },
        })
        initKeaTests()
    })

    test.each(['event', 'property'] as const)('asks the %s retrieve for query usage', async (definitionType) => {
        const logic = definitionQueryUsageLogic({ definitionType, id: '1' })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadQueryUsageSuccess']).toMatchValues({
            queryUsage: QUERY_USAGE,
            queryUsageFailed: false,
        })
    })
})
