import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { RecordedRequest, recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { ExporterLogin } from './ExporterLogin'

describe('ExporterLogin', () => {
    afterEach(() => {
        cleanup()
        window.history.replaceState({}, '', '/')
    })

    it('posts the typed password to the share URL and shows the error for a wrong one', async () => {
        const unlockRequest = recordRequests(({ body }: RecordedRequest) =>
            (body as { password: string }).password === 'right-password'
                ? [200, {}]
                : [401, { error: 'Incorrect password' }]
        )
        useMocks({ post: { '/shared/:token': unlockRequest.handler } })
        initKeaTests()
        window.history.replaceState({}, '', '/shared/share-token')
        const { container } = render(<ExporterLogin />)
        const passwordInput = container.querySelector('input[data-attr="password"]')!
        const unlock = container.querySelector('[data-attr="password-login"]')!

        fireEvent.change(passwordInput, { target: { value: 'wrong-password' } })
        fireEvent.click(unlock)
        expect(await screen.findByText('Incorrect password')).toBeInTheDocument()

        fireEvent.change(passwordInput, { target: { value: 'right-password' } })
        fireEvent.click(unlock)

        await waitFor(() =>
            expect(unlockRequest.requests).toEqual([
                { method: 'POST', path: '/shared/share-token', body: { password: 'wrong-password' } },
                { method: 'POST', path: '/shared/share-token', body: { password: 'right-password' } },
            ])
        )
    })
})
