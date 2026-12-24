import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { preflightLogic } from 'lib/logic/preflightLogic'

import preflightJson from '~/mocks/fixtures/_preflight.json'
import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { PasswordReset } from './PasswordReset'

describe('PasswordReset', () => {
    afterEach(() => {
        cleanup()
    })

    it('posts the typed email to the reset endpoint', async () => {
        const reset = recordRequests([200, {}])
        useMocks({
            get: { '/_preflight': { ...preflightJson, email_service_available: true } },
            post: { '/api/reset/': reset.handler },
        })
        initKeaTests()
        preflightLogic.mount()
        await expectLogic(preflightLogic).toDispatchActions(['loadPreflightSuccess'])

        const { container } = render(
            <Provider>
                <PasswordReset />
            </Provider>
        )
        fireEvent.change(container.querySelector('input[data-attr="reset-email"]')!, {
            target: { value: 'reset@example.com' },
        })
        fireEvent.click(container.querySelector('[data-attr="password-reset"]')!)

        await waitFor(() =>
            expect(reset.requests).toEqual([
                { method: 'POST', path: '/api/reset/', body: { email: 'reset@example.com' } },
            ])
        )
    })
})
