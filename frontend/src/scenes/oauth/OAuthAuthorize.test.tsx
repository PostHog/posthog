import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'
import type { AppContext, OAuthSetupTabPlacement } from '~/types'

import { OAuthAuthorize } from './OAuthAuthorize'
import { oauthAuthorizeLogic } from './oauthAuthorizeLogic'
import { LazyOAuthSetupTab } from './setupTab/LazyOAuthSetupTab'

const SETUP_OPTIONS_TITLE = 'Example app is connected'

describe('OAuthAuthorize once access is granted', () => {
    beforeEach(async () => {
        // Loaded first, so the setup options render at once. Their loading fallback is the screen the other rows expect.
        await LazyOAuthSetupTab.preload()
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
        oauthAuthorizeLogic.unmount()
        delete (window as any).POSTHOG_APP_CONTEXT
    })

    it.each([
        { placement: 'same_tab', moment: 'while redirecting', complete: false, shows: SETUP_OPTIONS_TITLE },
        {
            placement: 'same_tab',
            moment: 'once a custom scheme opened the app',
            complete: true,
            shows: SETUP_OPTIONS_TITLE,
        },
        { placement: 'new_tab', moment: 'while redirecting', complete: false, shows: 'Redirecting to Example app…' },
        {
            placement: undefined,
            moment: 'once a custom scheme opened the app',
            complete: true,
            shows: 'Authorization successful',
        },
        {
            placement: 'same_tab',
            moment: 'while redirecting with an error in place of a code',
            redirectTo: 'https://oauth-proxy.example.com/oauth/callback/?error=server_error',
            complete: false,
            shows: 'Redirecting to Example app…',
        },
    ] as {
        placement?: OAuthSetupTabPlacement
        moment: string
        redirectTo?: string
        complete: boolean
        shows: string
    }[])(
        'with the placement set to $placement, $moment, shows "$shows"',
        async ({ placement, redirectTo = 'exampleapp://oauth/callback?code=example-code', complete, shows }) => {
            window.POSTHOG_APP_CONTEXT = {
                ...window.POSTHOG_APP_CONTEXT,
                oauth_connect_setup_tab: placement,
                oauth_application: {
                    name: 'Example app',
                    client_id: 'example-client',
                    is_verified: true,
                    logo_uri: null,
                    required_scopes: [],
                },
            } as AppContext
            oauthAuthorizeLogic.mount()
            await expectLogic(oauthAuthorizeLogic, () =>
                oauthAuthorizeLogic.actions.loadOAuthApplication()
            ).toFinishAllListeners()
            oauthAuthorizeLogic.actions.setRedirecting(redirectTo)
            if (complete) {
                oauthAuthorizeLogic.actions.setAuthorizationComplete(true)
            }

            render(
                <Provider>
                    <OAuthAuthorize />
                </Provider>
            )

            expect(screen.getByText(shows)).toBeInTheDocument()
        }
    )
})
