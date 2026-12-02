import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { skipUnchangedBuildsLogic } from './skipUnchangedBuildsLogic'

const NODE = { id: 'node-1', name: 'orders_daily', type: 'matview', skip_unchanged_builds: false }

describe('skipUnchangedBuildsLogic', () => {
    let logic: ReturnType<typeof skipUnchangedBuildsLogic.build>
    let patchBodies: Record<string, unknown>[]
    let releasePatch: (status: number) => void
    let patchArrived: Promise<void>

    // A plain config builder: a helper that calls a use*-named function trips react-hooks/rules-of-hooks.
    function apiMocks(eligibility: {
        eligible: boolean
        reason: string | null
        warnings: string[]
    }): Parameters<typeof useMocks>[0] {
        patchBodies = []
        let markArrived: () => void
        patchArrived = new Promise((resolve) => {
            markArrived = resolve
        })
        return {
            get: {
                '/api/projects/:team_id/data_modeling_nodes/:id/': () => [200, NODE],
                '/api/projects/:team_id/data_modeling_nodes/:id/skip_unchanged_eligibility/': () => [200, eligibility],
            },
            patch: {
                '/api/projects/:team_id/data_modeling_nodes/:id/': async ({ request }) => {
                    const body = (await request.json()) as Record<string, unknown>
                    patchBodies.push(body)
                    const status = await new Promise<number>((resolve) => {
                        releasePatch = resolve
                        markArrived()
                    })
                    return status === 200
                        ? [200, { ...NODE, ...body }]
                        : [400, { type: 'validation_error', detail: 'Only materialized views can skip runs.' }]
                },
            },
        }
    }

    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        logic?.unmount()
    })

    it.each([
        [
            'says why a model that can never skip still rebuilds',
            { eligible: false, reason: 'reads events, which is not an import or a model', warnings: [] },
            {
                kind: 'ineligible',
                text: 'Every scheduled run rebuilds this model, even with this on. Reason: Reads events, which is not an import or a model.',
            },
        ],
        [
            'shows the warning of a model that can skip',
            { eligible: true, reason: null, warnings: ['This model reads dates from text.'] },
            { kind: 'warning', text: 'This model reads dates from text.' },
        ],
        [
            'shows nothing for a model that can skip with no warning',
            { eligible: true, reason: null, warnings: [] },
            null,
        ],
    ])('%s', async (_name, eligibility, note) => {
        useMocks(apiMocks(eligibility))
        logic = skipUnchangedBuildsLogic({ savedQueryId: 'view-1' })
        logic.mount()

        await expectLogic(logic)
            .toDispatchActions(['loadNodeSuccess', 'loadEligibilitySuccess'])
            .toMatchValues({ isMaterializedView: true, skipsUnchangedBuilds: false, note })
    })

    it('sends one write while a write is in flight', async () => {
        useMocks(apiMocks({ eligible: true, reason: null, warnings: [] }))
        logic = skipUnchangedBuildsLogic({ savedQueryId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadNodeSuccess', 'loadEligibilitySuccess'])

        logic.actions.setSkipUnchangedBuilds(true)
        await patchArrived
        expect(logic.values.saving).toBe(true)
        logic.actions.setSkipUnchangedBuilds(true)
        await expectLogic(logic, () => releasePatch(200))
            .toDispatchActions(['saveFinished'])
            .toMatchValues({ saving: false, skipsUnchangedBuilds: true })

        expect(patchBodies).toEqual([{ skip_unchanged_builds: true }])
    })

    it('keeps the saved value when the write fails', async () => {
        useMocks(apiMocks({ eligible: true, reason: null, warnings: [] }))
        logic = skipUnchangedBuildsLogic({ savedQueryId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadNodeSuccess'])

        logic.actions.setSkipUnchangedBuilds(true)
        await patchArrived
        await expectLogic(logic, () => releasePatch(400))
            .toDispatchActions(['saveFinished'])
            .toMatchValues({ saving: false, skipsUnchangedBuilds: false })
        expect(patchBodies).toEqual([{ skip_unchanged_builds: true }])
    })
})
