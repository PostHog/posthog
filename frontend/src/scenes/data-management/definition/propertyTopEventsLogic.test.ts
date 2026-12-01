import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { propertyTopEventsLogic } from './propertyTopEventsLogic'

describe('propertyTopEventsLogic', () => {
    let requests: URLSearchParams[]

    beforeEach(() => {
        requests = []
        useMocks({
            get: {
                '/api/projects/:team/event_definitions': ({ request }) => {
                    requests.push(new URL(request.url).searchParams)
                    return [200, { count: 25, next: null, previous: null, results: [] }]
                },
            },
        })
        initKeaTests()
    })

    it('asks for the events sent with the property, most recently seen first, a page at a time', async () => {
        const logic = propertyTopEventsLogic({ propertyName: 'plan' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadTopEventsSuccess'])

        await expectLogic(logic, () => logic.actions.setPage(2)).toDispatchActions(['loadTopEventsSuccess'])

        expect(
            requests.map((params) => [params.get('with_property'), params.get('ordering'), params.get('offset')])
        ).toEqual([
            ['plan', '-last_seen_at', '0'],
            ['plan', '-last_seen_at', '10'],
        ])
    })

    it('reports a failed load until a retry succeeds', async () => {
        let fail = true
        useMocks({
            get: {
                '/api/projects/:team/event_definitions': () =>
                    fail ? [500, { detail: 'boom' }] : [200, { count: 0, next: null, previous: null, results: [] }],
            },
        })
        const logic = propertyTopEventsLogic({ propertyName: 'plan' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadTopEventsFailure']).toMatchValues({ topEventsFailed: true })

        fail = false
        await expectLogic(logic, () => logic.actions.loadTopEvents())
            .toDispatchActions(['loadTopEventsSuccess'])
            .toMatchValues({ topEventsFailed: false })
    })
})
