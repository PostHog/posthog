import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { RecordedRequest, recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { PasswordResetComplete } from './PasswordResetComplete'
import { passwordResetLogic } from './passwordResetLogic'

describe('PasswordResetComplete', () => {
    let resetRequests: RecordedRequest[]

    beforeEach(() => {
        const reset = recordRequests([200, { success: true, email: 'user@example.com' }])
        resetRequests = reset.requests
        useMocks({
            get: { '/api/reset/:uuid/': () => [200, {}] },
            post: { '/api/reset/:uuid/': reset.handler },
        })
        initKeaTests()
        router.actions.push('/reset/valid_user/valid_token')
    })

    afterEach(() => {
        cleanup()
    })

    async function submitPasswords(password: string, passwordConfirm: string): Promise<void> {
        const { container } = render(
            <Provider>
                <PasswordResetComplete />
            </Provider>
        )
        await expectLogic(passwordResetLogic).toDispatchActions(['validateResetTokenSuccess'])

        fireEvent.change(container.querySelector('input[data-attr="password"]')!, {
            target: { value: password },
        })
        fireEvent.change(container.querySelector('input[data-attr="password-confirm"]')!, {
            target: { value: passwordConfirm },
        })
        fireEvent.click(screen.getByText('Change my password'))
    }

    it('sends the new password with the token from the link', async () => {
        await submitPasswords('hedgE-hog-123%', 'hedgE-hog-123%')

        await waitFor(() =>
            expect(resetRequests).toEqual([
                {
                    method: 'POST',
                    path: '/api/reset/valid_user/',
                    body: { password: 'hedgE-hog-123%', token: 'valid_token' },
                },
            ])
        )
    })

    it('shows the mismatch error and does not send the reset when the passwords differ', async () => {
        await submitPasswords('hedgE-hog-123%', '1234567A')

        await expectLogic(passwordResetLogic).toDispatchActions(['submitPasswordResetFailure'])
        expect(await screen.findByText('Passwords do not match')).toBeInTheDocument()
        expect(resetRequests).toEqual([])
    })
})
