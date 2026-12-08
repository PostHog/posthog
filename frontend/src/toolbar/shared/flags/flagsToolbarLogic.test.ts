import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'
import { flagsToolbarLogic } from '~/toolbar/shared/flags/flagsToolbarLogic'
import { toolbarConfigLogic } from '~/toolbar/shared/toolbarConfigLogic'
import { withStoredSession } from '~/toolbar/shared/toolbarTestSession'
import { CombinedFeatureFlagAndValueType } from '~/types'

// The toolbar logger mirrors intentional error/auth paths to the console (its job on
// customer pages); tests exercise those paths on purpose, so stub the boundary.
jest.mock('~/toolbar/shared/toolbarLogger', () => ({
    toolbarLogger: { debug: jest.fn(), info: jest.fn(), warn: jest.fn(), error: jest.fn() },
}))

const featureFlags = [
    { feature_flag: { key: 'flag 1' } },
    { feature_flag: { key: 'flag 2' } },
    { feature_flag: { key: 'flag 3', name: 'mentions 2' } },
] as CombinedFeatureFlagAndValueType[]

const featureFlagsWithExtraInfo = [
    { currentValue: undefined, hasOverride: false, hasVariants: false, feature_flag: { key: 'flag 1' } },
    { currentValue: undefined, hasOverride: false, hasVariants: false, feature_flag: { key: 'flag 2' } },
    {
        currentValue: undefined,
        hasOverride: false,
        hasVariants: false,
        feature_flag: { key: 'flag 3', name: 'mentions 2' },
    },
]

describe('toolbar featureFlagsLogic', () => {
    let logic: ReturnType<typeof flagsToolbarLogic.build>
    let consoleErrorSpy: jest.SpyInstance
    let consoleWarnSpy: jest.SpyInstance

    beforeEach(() => {
        // The token-expiry test exercises auth failure paths that toolbarLogger
        // reports to the console by design
        consoleErrorSpy = jest.spyOn(console, 'error').mockImplementation()
        consoleWarnSpy = jest.spyOn(console, 'warn').mockImplementation()
        global.fetch = jest.fn(() =>
            Promise.resolve({
                ok: true,
                status: 200,
                json: () => Promise.resolve(featureFlags),
            } as any as Response)
        )
    })

    beforeEach(() => {
        initKeaTests()
        toolbarConfigLogic
            .build(
                withStoredSession({
                    apiURL: 'http://localhost',
                    accessToken: 'test-token',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'test-refresh',
                    clientId: 'test-client',
                })
            )
            .mount()
        logic = flagsToolbarLogic()
        logic.mount()
        logic.actions.getUserFlags()
    })

    afterEach(() => {
        consoleErrorSpy.mockRestore()
        consoleWarnSpy.mockRestore()
    })

    it('has expected defaults', () => {
        expectLogic(logic).toMatchValues({
            userFlags: featureFlags,
            searchTerm: '',
            filteredFlags: featureFlagsWithExtraInfo,
        })
    })

    it('uses posthog client values if present', async () => {
        const flags = {
            'flag 1': false,
            'flag 2': true,
            'flag 3': 'value',
        }
        await expectLogic(logic, () => {
            logic.actions.setFeatureFlagValueFromPostHogClient(Object.keys(flags), flags)
        }).toMatchValues({
            userFlags: featureFlags,
            searchTerm: '',
            filteredFlags: [
                { currentValue: false, hasOverride: false, hasVariants: false, feature_flag: { key: 'flag 1' } },
                { currentValue: true, hasOverride: false, hasVariants: false, feature_flag: { key: 'flag 2' } },
                {
                    currentValue: 'value',
                    hasOverride: false,
                    hasVariants: false,
                    feature_flag: { key: 'flag 3', name: 'mentions 2' },
                },
            ],
        })
    })

    it('can filter the flags', async () => {
        await expectLogic(logic, () => {
            logic.actions.setSearchTerm('2')
        }).toMatchValues({
            filteredFlags: [
                { currentValue: undefined, hasOverride: false, hasVariants: false, feature_flag: { key: 'flag 2' } },
                {
                    currentValue: undefined,
                    feature_flag: {
                        key: 'flag 3',
                        name: 'mentions 2',
                    },
                    hasOverride: false,
                    hasVariants: false,
                },
            ],
        })
    })

    it('expires the token if request failed', async () => {
        global.fetch = jest.fn((url: RequestInfo | URL) => {
            if (typeof url === 'string' && url.includes('toolbar_oauth_refresh')) {
                return Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve({}) } as any as Response)
            }
            return Promise.resolve({
                ok: false,
                status: 401,
                json: () => Promise.resolve(featureFlags),
            } as any as Response)
        })
        await expectLogic(logic, () => {
            logic.actions.getUserFlags()
        }).toDispatchActions([toolbarConfigLogic.actionTypes.tokenExpired])
    })
})
