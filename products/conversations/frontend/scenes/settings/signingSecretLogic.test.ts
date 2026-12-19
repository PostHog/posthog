import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { OrganizationMembershipLevel } from 'lib/constants'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, type TeamType } from '~/types'

import { signingSecretLogic } from './signingSecretLogic'

const SIGNING_SECRET = { secret: 'phs_example', updated_at: null, previous_secret_valid_until: null }

function teamWithLevel(level: OrganizationMembershipLevel): TeamType {
    return {
        ...MOCK_DEFAULT_TEAM,
        effective_membership_level: level,
        user_access_level:
            level >= OrganizationMembershipLevel.Admin ? AccessControlLevel.Admin : AccessControlLevel.Member,
    }
}

describe('signingSecretLogic', () => {
    let logic: ReturnType<typeof signingSecretLogic.build>
    let secretRequests: number

    beforeEach(() => {
        secretRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/conversations/signing_secret/': () => {
                    secretRequests += 1
                    return [200, SIGNING_SECRET]
                },
            },
        })
        initKeaTests()
        teamLogic.actions.loadCurrentTeamSuccess(teamWithLevel(OrganizationMembershipLevel.Member))
        logic = signingSecretLogic()
        logic.mount()
    })

    afterEach(() => {
        logic?.unmount()
    })

    it('loads the secret only once the member has project admin access', async () => {
        await expectLogic(logic).toFinishAllListeners()
        expect(secretRequests).toBe(0)
        expect(logic.values.signingSecret).toBeNull()

        teamLogic.actions.loadCurrentTeamSuccess(teamWithLevel(OrganizationMembershipLevel.Admin))

        await expectLogic(logic).toDispatchActions(['loadSigningSecretSuccess'])
        expect(logic.values.signingSecret).toEqual(SIGNING_SECRET)
    })
})
