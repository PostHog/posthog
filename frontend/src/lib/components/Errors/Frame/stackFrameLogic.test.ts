import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { stackFrameLogic } from './stackFrameLogic'

describe('stackFrameLogic', () => {
    let requestedBatches: string[][]

    beforeEach(() => {
        requestedBatches = []
        useMocks({
            post: {
                '/api/projects/:team_id/error_tracking/stack_frames/batch_get/': async ({ request }) => {
                    const { raw_ids } = (await request.json()) as { raw_ids: string[] }
                    requestedBatches.push(raw_ids)
                    return [200, { results: raw_ids.map((raw_id: string) => ({ raw_id })) }]
                },
            },
        })
        initKeaTests()
    })

    it('loads more distinct frames than one request accepts', async () => {
        const rawIds = Array.from({ length: 2500 }, (_, i) => `hash-${i}/0`)
        const logic = stackFrameLogic()
        logic.mount()

        await expectLogic(logic, () => {
            logic.actions.loadFromRawIds([...rawIds, ...rawIds])
        }).toDispatchActions(['loadFromRawIdsSuccess'])

        expect(requestedBatches.map((batch) => batch.length).sort()).toEqual([1000, 1000, 500])
        expect(Object.keys(logic.values.stackFrameRecords)).toHaveLength(2500)
    })
})
