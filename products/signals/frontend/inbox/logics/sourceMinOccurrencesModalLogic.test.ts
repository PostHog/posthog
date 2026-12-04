import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { SignalSourceConfig, SignalSourceProduct, SignalSourceType } from '../types'
import { sourceMinOccurrencesModalLogic } from './sourceMinOccurrencesModalLogic'

const sourceConfig: SignalSourceConfig = {
    id: 'config-1',
    source_product: SignalSourceProduct.Sentry,
    source_type: SignalSourceType.Issue,
    enabled: true,
    config: { steering: 'keep me', min_event_count: 10 },
    created_at: '2026-08-01T00:00:00Z',
    updated_at: '2026-08-01T00:00:00Z',
    status: null,
}

describe('sourceMinOccurrencesModalLogic', () => {
    let logic: ReturnType<typeof sourceMinOccurrencesModalLogic.build>
    let patchBodies: Record<string, any>[]
    let onClose: jest.Mock

    beforeEach(() => {
        patchBodies = []
        useMocks({
            get: {
                '/api/projects/:team_id/signals/source_configs/': () => [
                    200,
                    { results: [sourceConfig], count: 1, next: null, previous: null },
                ],
            },
            patch: {
                '/api/projects/:team_id/signals/source_configs/:id/': async ({ request }) => {
                    const body = (await request.json()) as Record<string, any>
                    patchBodies.push(body)
                    return [200, { ...sourceConfig, config: { ...sourceConfig.config, ...body.config_set } }]
                },
            },
        })
        initKeaTests()
        onClose = jest.fn()
        logic = sourceMinOccurrencesModalLogic({ sourceConfig, onClose })
        logic.mount()
    })

    afterEach(() => {
        logic?.unmount()
    })

    it('removes a cleared minimum and sets a new one, leaving other keys alone', async () => {
        expect(logic.values.sourceMinOccurrences).toEqual({ minEventCount: 10, minUserCount: null })

        logic.actions.setSourceMinOccurrencesValues({ minEventCount: null, minUserCount: 3 })
        await expectLogic(logic, () => {
            logic.actions.submitSourceMinOccurrences()
        }).toDispatchActions(['submitSourceMinOccurrencesSuccess'])

        expect(patchBodies).toEqual([{ config_set: { min_user_count: 3 }, config_remove: ['min_event_count'] }])
        expect(onClose).toHaveBeenCalled()
    })

    it.each([0, 2.5, 1_000_001])('does not save %s', async (value) => {
        logic.actions.setSourceMinOccurrencesValues({ minEventCount: value })
        await expectLogic(logic, () => {
            logic.actions.submitSourceMinOccurrences()
        }).toDispatchActions(['submitSourceMinOccurrencesFailure'])

        expect(patchBodies).toEqual([])
    })
})
