import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider } from 'kea'
import { router } from 'kea-router'

import { preflightLogic } from 'lib/logic/preflightLogic'

import preflightJson from '~/mocks/fixtures/_preflight.json'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { Auth } from './Auth'

describe('Auth', () => {
    let signupRequestBody: Record<string, any> | null
    let accountExists: boolean

    beforeEach(() => {
        signupRequestBody = null
        accountExists = false
        useMocks({
            get: {
                // An instance that cannot create organizations sends unknown emails to the login step
                '/_preflight': () => [200, { ...preflightJson, can_create_org: true }],
                // The form only renders for a logged-out user
                '/api/users/@me/': () => [401, { detail: 'Not authenticated' }],
            },
            post: {
                '/api/login/precheck': () => [200, { account_exists: accountExists, saml_available: false }],
                '/api/signup/precheck': () => [200, { email_exists: false, pending_invite: null }],
                // 400 rather than 201 so the submit handler never assigns `location.href`,
                // which jsdom does not implement. The request body is captured before the response.
                '/api/signup/': async (info) => {
                    signupRequestBody = (await info.request.clone().json()) as Record<string, any>
                    return [400, { type: 'validation_error', code: 'error', detail: 'Mocked failure', attr: null }]
                },
            },
        })
        // initKeaTests bootstraps a logged-in user unless current_user is pre-set; the
        // form only renders logged-out
        window.POSTHOG_APP_CONTEXT = { current_user: null } as any
        initKeaTests()
        router.actions.push('/signup')
        render(
            <Provider>
                <Auth />
            </Provider>
        )
    })

    afterEach(() => {
        cleanup()
        window.history.pushState({}, '', '/')
    })

    async function submitEmail(email: string): Promise<void> {
        if (email) {
            await userEvent.type(screen.getByTestId('signup-email'), email)
        }
        await userEvent.click(screen.getByTestId('signup-start'))
    }

    async function submitPassword(password: string): Promise<void> {
        await userEvent.type(await screen.findByTestId('password'), password)
        await userEvent.click(screen.getByTestId('signup-auth-continue'))
    }

    async function fillOnboardingAndSubmit({
        name,
        organizationName,
    }: {
        name: string
        organizationName?: string
    }): Promise<void> {
        await userEvent.type(await screen.findByTestId('signup-name'), name)
        if (organizationName) {
            await userEvent.type(screen.getByTestId('signup-organization-name'), organizationName)
        }
        await userEvent.click(screen.getByTestId('signup-role-at-organization'))
        await userEvent.click(await screen.findByText('Engineering'))
        await userEvent.click(screen.getByTestId('signup-submit'))
    }

    it('submitting without an email shows the error and stays on the email step', async () => {
        await submitEmail('')

        expect(await screen.findByText('Please enter your email to continue')).toBeVisible()
        expect(screen.getByTestId('signup-email')).toBeInTheDocument()
    })

    it('sends an email that already has an account to the password step instead of signup', async () => {
        accountExists = true
        await submitEmail('test@example.com')

        expect(await screen.findByTestId('password-login')).toBeInTheDocument()
        expect(screen.queryByTestId('signup-auth-continue')).not.toBeInTheDocument()

        // A different email with no account leaves the login step and resumes the signup
        accountExists = false
        await userEvent.clear(screen.getByTestId('signup-email'))
        await submitEmail('new@example.com')

        expect(await screen.findByTestId('signup-auth-continue')).toBeInTheDocument()
        expect(screen.queryByTestId('password-login')).not.toBeInTheDocument()
    })

    it('a too-short password blocks the auth panel; a valid one advances to onboarding', async () => {
        await submitEmail('test@example.com')

        await submitPassword('123')
        expect(await screen.findByTestId('signup-auth-continue')).toHaveAttribute('aria-disabled', 'true')
        expect(screen.queryByTestId('signup-name')).not.toBeInTheDocument()

        await userEvent.clear(screen.getByTestId('password'))
        await submitPassword('Str0ng-Test-Pass!')
        expect(await screen.findByTestId('signup-name')).toBeInTheDocument()
    })

    // A new email at /login moves on to signup without changing the URL, so the link cannot key on the URL alone
    it.each([
        { emailHasAccount: true, linkShown: true },
        { emailHasAccount: false, linkShown: false },
    ])(
        'at /login the contact support link stays only when the email has an account ($emailHasAccount)',
        async ({ emailHasAccount, linkShown }) => {
            await waitFor(() => expect(preflightLogic.values.preflight).not.toBeNull())
            preflightLogic.actions.loadPreflightSuccess({ ...preflightLogic.values.preflight!, cloud: true })
            router.actions.push('/login')
            expect(await screen.findByTestId('login-help-contact-support')).toBeVisible()

            accountExists = emailHasAccount
            await userEvent.type(screen.getByTestId('login-email'), 'test@example.com')
            await userEvent.click(screen.getByTestId('login-email-continue'))

            await screen.findByTestId(emailHasAccount ? 'password-login' : 'signup-auth-continue')
            expect(!!screen.queryByTestId('login-help-contact-support')).toBe(linkShown)
        }
    )

    // The steps are the only place the signup forms get wired to the logics, so this walkthrough
    // guards that wiring. The payload shaping itself is covered in signupLogic.test.ts.
    it('walks a new email through every signup step and posts what was typed into them', async () => {
        // The logic reads `next` off the browser location, which the in-memory test router does not set
        window.history.pushState({}, '', '/signup?next=/custom_path')
        await submitEmail('Test@Example.com')

        await screen.findByTestId('signup-auth-continue')
        expect(screen.queryByText('Please enter your password to continue')).not.toBeInTheDocument()

        await submitPassword('Str0ng-Test-Pass!')
        await fillOnboardingAndSubmit({ name: 'Alice Bob', organizationName: 'Hogflix SpinOff' })

        await waitFor(() => {
            expect(signupRequestBody).not.toBeNull()
        })
        expect(signupRequestBody?.email).toBe('Test@Example.com')
        expect(signupRequestBody?.password).toBe('Str0ng-Test-Pass!')
        expect(signupRequestBody?.first_name).toBe('Alice')
        expect(signupRequestBody?.last_name).toBe('Bob')
        expect(signupRequestBody?.organization_name).toBe('Hogflix SpinOff')
        expect(signupRequestBody?.next_url).toBe('/custom_path')
    })
})
