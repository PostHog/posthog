import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'

import { urls } from 'scenes/urls'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { Login2FA } from './Login2FA'

describe('Login2FA', () => {
    afterEach(() => {
        cleanup()
    })

    it('posts the typed authenticator code to the login token endpoint', async () => {
        const login = recordRequests([200, { success: true }])
        useMocks({
            get: { '/api/login/2fa/passkey/methods/': { has_totp: true, has_passkeys: false } },
            post: { '/api/login/token': login.handler },
        })
        initKeaTests()
        router.actions.push(urls.login2FA())

        const { container } = render(
            <Provider>
                <Login2FA />
            </Provider>
        )
        fireEvent.change(container.querySelector('input[data-attr="token"]')!, { target: { value: '654321' } })
        fireEvent.click(container.querySelector('[data-attr="2fa-login"]')!)

        await waitFor(() =>
            expect(login.requests).toEqual([{ method: 'POST', path: '/api/login/token/', body: { token: '654321' } }])
        )
    })
})
