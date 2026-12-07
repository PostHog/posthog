import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { TwoFactorSettings } from 'scenes/settings/user/TwoFactorSettings'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { twoFactorLogic } from './twoFactorLogic'
import { TwoFactorSetup } from './TwoFactorSetup'
import { TwoFactorSetupModal } from './TwoFactorSetupModal'

describe('TwoFactorSetup', () => {
    beforeEach(() => {
        useMocks({
            get: { '/api/users/@me/two_factor_start_setup/': () => [200, { success: true, secret: 'SECRET' }] },
        })
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    async function renderSetup(): Promise<HTMLInputElement> {
        twoFactorLogic.mount()
        await expectLogic(twoFactorLogic, () => {
            twoFactorLogic.actions.openTwoFactorSetupModal()
        }).toDispatchActions(['loadStartSetupSuccess'])
        const { container } = render(
            <Provider>
                <TwoFactorSetup onSuccess={jest.fn()} />
            </Provider>
        )
        return container.querySelector<HTMLInputElement>('input[data-attr="token"]')!
    }

    // A password manager can fill the field without a React change event, so the store only catches
    // up when the field commits: blur on a mouse submit, or Enter through the form's implicit submit.
    const commitTriggers: [string, (input: HTMLInputElement) => void][] = [
        ['blur', (input) => fireEvent.blur(input)],
        ['pressing Enter', (input) => fireEvent.keyDown(input, { key: 'Enter' })],
    ]

    it.each(commitTriggers)('syncs a password-manager autofill into the form on %s', async (_label, commit) => {
        const input = await renderSetup()

        // Set the DOM value directly to mimic the autofill, then commit without a change event.
        input.value = '123 456'
        commit(input)

        await expectLogic(twoFactorLogic).toMatchValues({ token: { token: '123456' } })
    })

    it('strips non-digits as the user types', async () => {
        const input = await renderSetup()

        fireEvent.change(input, { target: { value: '12 34 56' } })

        await expectLogic(twoFactorLogic).toMatchValues({ token: { token: '123456' } })
    })

    it('opens setup from user settings, shows the secret and validates the typed code', async () => {
        const validate = recordRequests([200, { success: true }])
        useMocks({
            get: {
                '/api/users/@me/two_factor_status/': {
                    is_enabled: false,
                    backup_codes_remaining: 0,
                    method: null,
                    has_passkeys: false,
                    has_totp: false,
                    passkeys_enabled_for_2fa: false,
                },
            },
            post: { '/api/users/@me/two_factor_validate/': validate.handler },
        })
        render(
            <Provider>
                <TwoFactorSettings />
                <TwoFactorSetupModal />
            </Provider>
        )

        fireEvent.click(await screen.findByText('Setup'))
        expect(await screen.findByText('Set up two-factor authentication')).toBeInTheDocument()
        expect(screen.getByText('SECRET')).toBeInTheDocument()

        fireEvent.change(document.querySelector('input[data-attr="token"]')!, { target: { value: '123456' } })
        fireEvent.click(document.querySelector('[data-attr="2fa-setup"]')!)

        await waitFor(() =>
            expect(validate.requests).toEqual([
                { method: 'POST', path: '/api/users/@me/two_factor_validate/', body: { token: '123456' } },
            ])
        )
    })
})
