import {
    PENDING_OAUTH_CONNECTION_FIXTURE,
    setPendingOAuthConnectionCookie,
} from 'scenes/authentication/shared/pendingOAuthConnection.mock'

import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { initKeaTests } from '~/test/init'

import { confirmOrganizationLogic } from './confirmOrganizationLogic'

// featureFlagLogic reports each flag once per page, so a test in this file would hide the exposure from the next one
describe('confirmOrganizationLogic experiment exposure', () => {
    afterEach(() => {
        setPendingOAuthConnectionCookie(null)
    })

    it('counts as exposed only a person with a pending OAuth connection', () => {
        const exposures = (): unknown[] =>
            jest.mocked(posthog.capture).mock.calls.filter(([event]) => event === '$feature_flag_called')
        initKeaTests()
        featureFlagLogic.mount()
        jest.mocked(posthog.capture).mockClear()
        const logic = confirmOrganizationLogic()

        setPendingOAuthConnectionCookie(PENDING_OAUTH_CONNECTION_FIXTURE)
        logic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.OAUTH_SIGNUP_SHORT_ORG_STEP]: 'test' })
        expect(exposures()).toEqual([])
        logic.unmount()

        setPendingOAuthConnectionCookie(null)
        logic.mount()
        expect(exposures()).toEqual([])
        logic.unmount()

        setPendingOAuthConnectionCookie(PENDING_OAUTH_CONNECTION_FIXTURE)
        logic.mount()
        expect(exposures()).toEqual([
            [
                '$feature_flag_called',
                { $feature_flag: FEATURE_FLAGS.OAUTH_SIGNUP_SHORT_ORG_STEP, $feature_flag_response: 'test' },
            ],
        ])
    })
})
