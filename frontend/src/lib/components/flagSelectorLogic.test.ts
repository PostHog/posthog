import { expectLogic } from 'kea-test-utils'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { flagSelectorLogic, parseFlagReference } from './flagSelectorLogic'

jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({
    lemonToast: { error: jest.fn() },
}))

describe('flagSelectorLogic', () => {
    test.each([
        ['labels the button with the stored flag key', 200, 'checkout-redesign'],
        ['leaves the label to the fallbacks when the lookup is denied', 403, ''],
        ['leaves the label to the fallbacks when the flag was hard-deleted', 404, ''],
    ])('%s', async (_name: string, status: number, expectedKey: string) => {
        useMocks({
            get: {
                '/api/projects/:team_id/feature_flags/:id/': () => [status, { id: 7, key: 'checkout-redesign' }],
            },
        })
        initKeaTests()
        const logic = flagSelectorLogic({ id: 7 })
        logic.mount()

        await expectLogic(logic).toFinishAllListeners().toMatchValues({ flagKey: expectedKey })
        expect(lemonToast.error).not.toHaveBeenCalled()

        logic.unmount()
    })

    test.each([
        ['7', 7],
        ['007', 7],
        ['+7', 7],
        ['0000000000000000000007', undefined],
        ['1e2', undefined],
        ['0x10', undefined],
        [' 7', undefined],
        ['', undefined],
        ['beta-banner', undefined],
    ])('reads the stored reference %p as the flag id %p', (reference: string, expected: number | undefined) => {
        expect(parseFlagReference(reference)).toEqual(expected)
    })

    test('reads the flag from the project it is given', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/feature_flags/:id/': (req) =>
                    req.params.team_id === '99' ? [200, { id: 7, key: 'other-project-flag' }] : [404, {}],
            },
        })
        initKeaTests()
        const logic = flagSelectorLogic({ id: 7, projectId: 99 })
        logic.mount()

        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.flagKey).toEqual('other-project-flag')

        logic.unmount()
    })
})
