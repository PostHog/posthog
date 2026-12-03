import {
    PENDING_OAUTH_CONNECTION_FIXTURE,
    setPendingOAuthConnectionCookie,
} from 'scenes/authentication/shared/pendingOAuthConnection.mock'

import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider } from 'kea'
import { router } from 'kea-router'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { ConfirmOrganization } from './ConfirmOrganization'
import { confirmOrganizationLogic } from './confirmOrganizationLogic'

describe('ConfirmOrganization', () => {
    beforeEach(() => {
        useMocks({
            get: {
                // The page only renders for a logged-out person
                '/api/users/@me/': () => [401, { detail: 'Not authenticated' }],
            },
        })
        window.POSTHOG_APP_CONTEXT = { current_user: null } as any
        initKeaTests()
        // The social signup redirect fills in everything except the organization name
        router.actions.push('/organization/confirm-creation', { email: 'spike@spike.com', first_name: 'Spike' })
        render(
            <Provider>
                <ConfirmOrganization />
            </Provider>
        )
    })

    afterEach(() => {
        cleanup()
    })

    it.each(['Your name', 'Organization name'])(
        'starts the example in the empty %s field with "e.g.", so it cannot pass for a filled-in value',
        async (label) => {
            const input = screen.getByLabelText(label)
            await userEvent.clear(input)

            expect(input).toHaveAttribute('placeholder', expect.stringMatching(/^e\.g\. \S/))
        }
    )

    it('points a failed submit at the organization name input', async () => {
        await userEvent.click(screen.getByText('Create organization'))

        expect(screen.getByLabelText('Organization name')).toHaveFocus()
        expect(screen.getByText(/You can use your own name/)).toBeInTheDocument()
    })

    it('prompts for a role while the dropdown has nothing selected', () => {
        // The form defaults the role to an empty string, which LemonSelect would otherwise render
        // as a blank button
        expect(screen.getByText('Select your role')).toBeInTheDocument()
    })

    it('points a submit with no role at the role dropdown', async () => {
        await userEvent.type(screen.getByLabelText('Organization name'), 'Spikes Inc')
        await userEvent.click(screen.getByText('Create organization'))

        const roleSelect = screen.getByText('Select your role').closest('button')
        expect(roleSelect).toHaveFocus()
        expect(roleSelect).toHaveClass('LemonButton--status-danger')
        expect(screen.getByText('Please select your role to continue')).toBeInTheDocument()
    })

    it('offers a fresh login with the same provider, keeping the next page, when the request timed out', async () => {
        useMocks({ post: { '/api/social_signup/': () => [504] } })
        router.actions.push('/organization/confirm-creation', {
            email: 'spike@spike.com',
            first_name: 'Spike',
            backend: 'google-oauth2',
            next: '/oauth/authorize?client_id=example',
        })
        confirmOrganizationLogic.actions.setConfirmOrganizationValues({
            organization_name: 'Spikes Inc',
            role_at_organization: 'engineering',
        })

        await userEvent.click(screen.getByText('Create organization'))

        expect(await screen.findByText(/There was a problem creating your organization/)).toBeInTheDocument()
        const href = screen.getByText('Continue with Google').closest('a')?.getAttribute('href') ?? ''
        expect(href).toContain('/login/google-oauth2/')
        expect(new URLSearchParams(href.split('?')[1]).get('next')).toEqual('/oauth/authorize?client_id=example')
    })

    it('leaves out only the organization name in the short step', () => {
        cleanup()
        setPendingOAuthConnectionCookie(PENDING_OAUTH_CONNECTION_FIXTURE)
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.OAUTH_SIGNUP_SHORT_ORG_STEP]: 'test' })
        render(
            <Provider>
                <ConfirmOrganization />
            </Provider>
        )
        setPendingOAuthConnectionCookie(null)

        expect(screen.queryByLabelText('Organization name')).not.toBeInTheDocument()
        expect(screen.getByText("We'll name your organization after you. You can rename it later.")).toBeInTheDocument()
        expect(screen.getByText('Select your role')).toBeInTheDocument()
    })
})
