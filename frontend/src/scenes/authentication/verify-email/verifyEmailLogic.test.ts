import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { verifyEmailLogic } from './verifyEmailLogic'

jest.mock('posthog-js')

describe('verifyEmailLogic', () => {
    let logic: ReturnType<typeof verifyEmailLogic.build>

    beforeEach(() => {
        initKeaTests()
        logic = verifyEmailLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it.each([['stripe_deep_link'], ['partner_deep_link'], ['vercel_sso']])(
        'reads the reason the login redirect sent: %s',
        async (reason) => {
            router.actions.push('/verify_email/abc-123', { reason })

            await expectLogic(logic).toMatchValues({
                view: 'pending',
                uuid: 'abc-123',
                reason,
                verificationEmailSent: true,
            })
        }
    )

    it('reports the verify email step once the deep link opens', async () => {
        router.actions.push('/verify_email/abc-123')

        await waitFor(() =>
            expect(posthog.capture).toHaveBeenCalledWith(
                'auth step viewed',
                expect.objectContaining({ step: 'verify_email', entry: null })
            )
        )
    })

    it.each([['unknown_partner'], ['']])('ignores a reason it does not know: %s', async (reason) => {
        router.actions.push('/verify_email/abc-123', { reason })

        await expectLogic(logic).toMatchValues({ reason: null })
    })

    it('flags a verification email the login could not send', async () => {
        router.actions.push('/verify_email/abc-123', { reason: 'stripe_deep_link', email_sent: 'false' })

        await expectLogic(logic).toMatchValues({ verificationEmailSent: false })
    })

    it('sends an already verified user from an old link to login, keeping next', async () => {
        useMocks({
            post: {
                '/api/users/request_email_verification/': () => [
                    400,
                    { type: 'validation_error', code: 'already_verified', detail: 'Email is already verified.' },
                ],
            },
        })
        router.actions.push('/verify_email/abc-123/old-token', { next: '/insights' })

        await expectLogic(logic, () => logic.actions.requestVerificationCode('abc-123')).toDispatchActions([
            'requestVerificationCodeSuccess',
        ])

        expect(router.values.location.pathname).toEqual(urls.login())
        expect(router.values.searchParams).toEqual({ next: '/insights' })
    })

    it.each([
        ['a same-origin next', '/oauth/authorize?client_id=x', '?next=%2Foauth%2Fauthorize%3Fclient_id%3Dx'],
        ['a next on another host', 'https://evil.example.com/x', ''],
    ])('links back to login and signup with %s', async (_name, next, expectedSearch) => {
        router.actions.push('/verify_email/abc-123', { next })

        await expectLogic(logic).toMatchValues({
            loginUrl: `${urls.login()}${expectedSearch}`,
            signupUrl: `${urls.signup()}${expectedSearch}`,
        })
    })

    it('shows why a resend failed when the email provider refuses the address', async () => {
        jest.spyOn(lemonToast, 'error')
        const detail = "We can't send email to this address, so we can't send you a verification code."
        useMocks({
            post: {
                '/api/users/request_email_verification/': () => [
                    400,
                    { type: 'validation_error', code: 'email_verification_code_undeliverable', detail },
                ],
            },
        })

        await expectLogic(logic, () => logic.actions.requestVerificationCode('abc-123')).toDispatchActions([
            'requestVerificationCodeSuccess',
        ])

        expect(lemonToast.error).toHaveBeenCalledWith(detail)
    })
})
