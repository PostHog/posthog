import { MOCK_DEFAULT_USER } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import { HttpResponse } from 'msw'
import posthog from 'posthog-js'

import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { ErrorCodes, inviteSignupLogic } from './inviteSignupLogic'

const INVITE_ID = '1234'

describe('inviteSignupLogic', () => {
    let logic: ReturnType<typeof inviteSignupLogic.build>
    let captureExceptionSpy: jest.SpyInstance
    let captureSpy: jest.SpyInstance

    beforeEach(async () => {
        captureExceptionSpy = jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as any)
        captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
        useMocks({
            get: {
                [`/api/signup/${INVITE_ID}/`]: () => [
                    200,
                    { id: INVITE_ID, target_email: 'jane@example.com', organization_name: 'Example' },
                ],
            },
        })
        initKeaTests()
        logic = inviteSignupLogic()
        logic.mount()
        await expectLogic(logic, () => {
            logic.actions.prevalidateInvite(INVITE_ID)
        }).toDispatchActions(['prevalidateInviteSuccess'])
    })

    it('shows the name error on touch, before any submit', () => {
        expect(logic.values.signupErrors).toEqual({})

        logic.actions.touchSignupField('first_name')
        expect(logic.values.signupErrors).toEqual({ first_name: 'Please enter your name' })

        logic.actions.setSignupValue('first_name', 'Jane')
        expect(logic.values.signupErrors).toEqual({})
    })

    it('submits without a role, and sends the next attempt after the API rejects one', async () => {
        const signupRequest = jest.fn(() => [400, { code: 'invalid_input', detail: 'Something went wrong.' }])
        useMocks({ post: { [`/api/signup/${INVITE_ID}/`]: signupRequest } })
        logic.actions.setSignupValues({ first_name: 'Jane', password: 'a-long-and-unusual-passphrase-42' })

        await expectLogic(logic, () => {
            logic.actions.submitSignup()
        }).toFinishAllListeners()
        expect(logic.values.signupManualErrors).toEqual({
            generic: { code: 'invalid_input', detail: 'Something went wrong.' },
        })
        expect(captureExceptionSpy).not.toHaveBeenCalled()
        expect(captureSpy).toHaveBeenCalledWith('invite signup rejected', {
            status: 400,
            error_code: 'invalid_input',
            error_attr: null,
            error_detail: 'Something went wrong.',
        })

        // Nothing touches `generic`, so without preSubmit clearing it every retry would fail validation
        await expectLogic(logic, () => {
            logic.actions.submitSignup()
        }).toFinishAllListeners()
        expect(signupRequest).toHaveBeenCalledTimes(2)
    })

    it('shows a connection message when the signup request gets no response', async () => {
        useMocks({
            post: {
                [`/api/signup/${INVITE_ID}/`]: () => HttpResponse.error(),
                '/api/signup/precheck': () => [200, { email_exists: false, pending_invite: null }],
            },
        })
        logic.actions.setSignupValues({ first_name: 'Jane', password: 'a-long-and-unusual-passphrase-42' })

        await expectLogic(logic, () => {
            logic.actions.submitSignup()
        }).toFinishAllListeners()

        expect(logic.values.signupManualErrors).toEqual({
            generic: {
                code: 'network_error',
                detail: "We couldn't reach PostHog. Check your connection and try again. Your details are still filled in.",
            },
        })
        expect(captureExceptionSpy).toHaveBeenCalledTimes(1)
        expect(captureSpy).not.toHaveBeenCalledWith('invite signup rejected', expect.anything())
    })

    // An accepted invite is deleted, so reopening its link returns the same 400 as an unknown invite
    it.each([
        { code: 'invalid_input', signedIn: true, expectedError: null },
        { code: 'invalid_input', signedIn: false, expectedError: ErrorCodes.InvalidInvite },
        { code: 'exclusive_membership', signedIn: true, expectedError: ErrorCodes.ExclusiveMembership },
    ])('handles a $code refusal when signed in is $signedIn', async ({ code, signedIn, expectedError }) => {
        useMocks({
            get: {
                '/api/signup/used-invite/': () => [400, { code, detail: 'The invite was refused.' }],
            },
        })
        userLogic.actions.loadUserSuccess(signedIn ? MOCK_DEFAULT_USER : null)
        router.actions.push('/signup/used-invite')

        await expectLogic(logic).toDispatchActions(['prevalidateInviteSuccess'])
        expect(logic.values.error?.code ?? null).toEqual(expectedError)
        expect(router.values.location.pathname.startsWith('/signup')).toBe(expectedError !== null)
    })
})
