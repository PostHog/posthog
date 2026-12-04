import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { cohortEditLogic } from 'scenes/cohorts/cohortEditLogic'
import { BehavioralFilterKey } from 'scenes/cohorts/CohortFilters/types'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AnyCohortCriteriaType, BehavioralEventType } from '~/types'

import type { CohortRealtimeCriteriaResponseApi } from '../generated/api.schemas'
import { cohortCriteriaRealtimeLogic } from './cohortCriteriaRealtimeLogic'

const PAGEVIEW: AnyCohortCriteriaType = {
    type: BehavioralFilterKey.Behavioral,
    value: BehavioralEventType.PerformEvent,
    key: '$pageview',
    event_type: TaxonomicFilterGroupType.Events,
}
const ANSWER: CohortRealtimeCriteriaResponseApi = {
    criteria: [{ path: [0, 0], realtime: false, reason: 'action_criteria' }],
}

describe('cohortCriteriaRealtimeLogic', () => {
    let checkedFilters: unknown[]

    function mountLogic(access: 'serving' | 'off'): ReturnType<typeof cohortCriteriaRealtimeLogic.build> {
        teamLogic.actions.loadCurrentTeamSuccess({
            ...MOCK_DEFAULT_TEAM,
            realtime_cohorts: { access, cohorts_used: null, max_cohorts: null },
        })
        cohortEditLogic({ id: 'new' }).mount()
        const logic = cohortCriteriaRealtimeLogic({ id: 'new' })
        logic.mount()
        return logic
    }

    beforeEach(() => {
        checkedFilters = []
        useMocks({
            post: {
                '/api/projects/:team_id/cohorts/realtime_criteria/': async ({ request }) => {
                    checkedFilters.push(((await request.json()) as { filters: unknown }).filters)
                    return [200, ANSWER]
                },
            },
        })
        initKeaTests()
    })

    it('marks each row with the answer for the criteria as they stand', async () => {
        const logic = mountLogic('serving')

        cohortEditLogic({ id: 'new' }).actions.setCriteria(PAGEVIEW, 0, 0)
        await expectLogic(logic).toDispatchActions(['checkCriteriaSuccess'])

        expect(logic.values.criterionRealtimeByPath).toEqual({ '0.0': ANSWER.criteria[0] })
        expect(checkedFilters.at(-1)).toMatchObject({
            properties: { type: 'OR', values: [{ type: 'OR', values: [PAGEVIEW] }] },
        })
    })

    it('hides an answer once the criteria change, until the new answer arrives', async () => {
        const logic = mountLogic('serving')
        await expectLogic(logic).toDispatchActions(['checkCriteriaSuccess'])

        cohortEditLogic({ id: 'new' }).actions.setCriteria(PAGEVIEW, 0, 0)

        expect(logic.values.criterionRealtimeByPath).toEqual({})
        await expectLogic(logic).toDispatchActions(['checkCriteriaSuccess'])
        expect(logic.values.criterionRealtimeByPath).toEqual({ '0.0': ANSWER.criteria[0] })
    })

    it('asks nothing for a project without real-time cohorts', async () => {
        const logic = mountLogic('off')

        cohortEditLogic({ id: 'new' }).actions.setCriteria(PAGEVIEW, 0, 0)
        await expectLogic(logic).toNotHaveDispatchedActions(['checkCriteria'])

        expect(checkedFilters).toEqual([])
        expect(logic.values.criterionRealtimeByPath).toEqual({})
    })
})
