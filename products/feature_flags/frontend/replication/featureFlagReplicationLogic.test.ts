import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { NEW_FLAG, featureFlagLogic } from 'scenes/feature-flags/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { FeatureFlagType } from '~/types'

import { TAKE_OVER_REQUIRED_CODE, featureFlagReplicationLogic } from './featureFlagReplicationLogic'

const FLAG_ID = 7
const PRODUCTION_ID = MOCK_DEFAULT_TEAM.id + 1
const FLAG = { ...NEW_FLAG, id: FLAG_ID, key: 'checkout', replication: [] } as unknown as FeatureFlagType

describe('featureFlagReplicationLogic', () => {
    let patches: Record<string, any>[]

    beforeEach(() => {
        patches = []
        useMocks({
            get: {
                '/api/projects/:team_id/feature_flags/:id/': () => [200, FLAG],
                '/api/projects/:team_id/feature_flag_replication_links/': () => [200, []],
                '/api/projects/:team_id/feature_flags/:id/replication_preview/': () => [
                    200,
                    {
                        project_id: PRODUCTION_ID,
                        existing_flag: { id: 99, name: '', active: true, filters: { groups: [] } },
                        replicated: { name: '', filters: { groups: [] } },
                        blockers: [],
                    },
                ],
            },
            patch: {
                '/api/projects/:team_id/feature_flags/:id/': async ({ request }) => {
                    const body = (await request.json()) as Record<string, any>
                    patches.push(body)
                    if (!body.take_over_existing_flags) {
                        return [400, { type: 'validation_error', code: TAKE_OVER_REQUIRED_CODE, detail: 'exists' }]
                    }
                    return [200, FLAG]
                },
            },
        })
        initKeaTests()
    })

    it('asks to confirm the take over of an existing flag, then sends the confirmation', async () => {
        const flagLogic = featureFlagLogic({ id: FLAG_ID })
        flagLogic.mount()
        await expectLogic(flagLogic).toDispatchActions(['loadFeatureFlagSuccess'])
        const logic = featureFlagReplicationLogic({ id: FLAG_ID })
        logic.mount()

        await expectLogic(logic, () => logic.actions.saveTargets([PRODUCTION_ID])).toDispatchActions([
            'saveTargetsSuccess',
        ])
        expect(logic.values.pendingTakeOver?.previews.map((preview) => preview.project_id)).toEqual([PRODUCTION_ID])

        await expectLogic(logic, () => logic.actions.saveTargets([PRODUCTION_ID], true))
            .toDispatchActions(['saveTargetsSuccess'])
            .toMatchValues({ pendingTakeOver: null })
        expect(patches).toEqual([
            { replicate_to: [PRODUCTION_ID], take_over_existing_flags: false },
            { replicate_to: [PRODUCTION_ID], take_over_existing_flags: true },
        ])
    })
})
