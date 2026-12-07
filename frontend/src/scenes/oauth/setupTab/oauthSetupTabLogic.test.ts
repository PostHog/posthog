import { MOCK_TEAM_ID } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'

import { oauthSetupTabLogic } from './oauthSetupTabLogic'

describe('oauthSetupTabLogic', () => {
    let capture: jest.SpyInstance

    beforeEach(() => {
        initKeaTests()
        router.actions.push(urls.oauthSetupTab())
        capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
    })

    afterEach(() => {
        jest.restoreAllMocks()
        delete (window as any).closed
    })

    it.each([
        { browser: 'closes the tab', tabCloses: true, endsOn: urls.oauthSetupTab() },
        { browser: 'keeps the tab open', tabCloses: false, endsOn: urls.project(MOCK_TEAM_ID) },
    ])('after Done, when the browser $browser, the page ends on $endsOn', async ({ tabCloses, endsOn }) => {
        const close = jest.spyOn(window, 'close').mockImplementation(() => {
            Object.defineProperty(window, 'closed', { value: tabCloses, configurable: true })
        })
        const logic = oauthSetupTabLogic({
            placement: 'new_tab',
            appName: 'Example app',
            setupProject: null,
            oauthClientEventProperties: { oauth_client_name: 'Example app', oauth_client_id: 'example-client' },
        })
        logic.mount()

        await expectLogic(logic, () => logic.actions.finish()).toFinishAllListeners()

        expect(close).toHaveBeenCalledTimes(1)
        expect(router.values.location.pathname).toBe(endsOn)
        expect(capture).toHaveBeenCalledWith(
            'oauth_setup_tab_done',
            expect.objectContaining({ oauth_client_id: 'example-client', placement: 'new_tab' }),
            { transport: 'sendBeacon' }
        )
    })
})
