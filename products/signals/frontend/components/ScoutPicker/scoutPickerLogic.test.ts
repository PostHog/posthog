import { MOCK_DEFAULT_USER } from '~/lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { expectLogic } from 'kea-test-utils'

import { FIRST_REPORT_SCOUT_NAME, FIRST_SPACE_SCOUT_NAME } from 'lib/constants'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { mockScoutConfigs } from 'products/signals/frontend/inbox/__mocks__/scoutConfigs'

import { scoutPickerLogic } from './scoutPickerLogic'

describe('scoutPickerLogic', () => {
    let logic: ReturnType<typeof scoutPickerLogic.build>

    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        logic?.unmount()
    })

    it.each<[string, boolean]>([
        [FIRST_REPORT_SCOUT_NAME, false],
        [FIRST_REPORT_SCOUT_NAME, true],
        [FIRST_SPACE_SCOUT_NAME, false],
        [FIRST_SPACE_SCOUT_NAME, true],
    ])('hides system scout %s unless staff=%s', async (systemSkillName, isStaff) => {
        userLogic.actions.loadUserSuccess({ ...MOCK_DEFAULT_USER, is_staff: isStaff })
        const regularScout = { ...mockScoutConfigs[0], id: 'scout-regular' }
        const systemScout = { ...mockScoutConfigs[0], id: 'scout-system', skill_name: systemSkillName }
        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => [200, [regularScout, systemScout]],
            },
        })

        logic = scoutPickerLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadScoutConfigsSuccess'])

        expect(logic.values.scoutConfigs.map((config) => config.id)).toEqual(
            isStaff ? ['scout-regular', 'scout-system'] : ['scout-regular']
        )
    })
})
