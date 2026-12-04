import '@testing-library/jest-dom'

import { render, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { UpdateEmailPreferences } from './UpdateEmailPreferences'

describe('workflow failure email preferences', () => {
    let patched: Record<string, unknown>[]

    beforeEach(() => {
        patched = []
        useMocks({
            patch: {
                '/api/users/@me/': async ({ request }) => {
                    const body = (await request.json()) as Record<string, unknown>
                    patched.push(body)
                    return [200, { ...body, organizations: [] }]
                },
            },
        })
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.MESSAGING_FAILURE_NOTICES]: true })
        userLogic.mount()
        organizationLogic.mount()
        userLogic.actions.loadUserSuccess({
            notification_settings: { messaging_failures_disabled: {} },
            organizations: [],
        } as any)
    })

    it('mutes the project of a recipient who can see only its secondary environment', async () => {
        organizationLogic.actions.loadCurrentOrganizationSuccess({
            id: 'org-1',
            name: 'Org',
            teams: [{ id: 8, project_id: 5, name: 'Shop staging' }],
            projects: [{ id: 5, name: 'Shop' }],
        } as any)
        const { container } = render(<UpdateEmailPreferences />)

        const checkbox = container.querySelector('[data-attr="workflow_failures_5"] input') as HTMLInputElement
        expect(checkbox).toBeChecked()
        await userEvent.click(checkbox)

        await waitFor(() =>
            expect(patched).toEqual([{ notification_settings: { messaging_failures_disabled: { '5': true } } }])
        )
    })

    it.each([
        ['stays available when muting every project stays within the cap', 999, 'false'],
        ['is turned off when muting every project would pass the cap', 1000, 'true'],
    ])('disable for all projects %s', (_, mutedElsewhere, ariaDisabled) => {
        userLogic.actions.loadUserSuccess({
            notification_settings: {
                messaging_failures_disabled: Object.fromEntries(
                    Array.from({ length: mutedElsewhere }, (_, index) => [String(1000 + index), true])
                ),
            },
            organizations: [],
        } as any)
        organizationLogic.actions.loadCurrentOrganizationSuccess({
            id: 'org-1',
            name: 'Org',
            teams: [{ id: 5, project_id: 5, name: 'Shop' }],
            projects: [{ id: 5, name: 'Shop' }],
        } as any)
        const { container } = render(<UpdateEmailPreferences />)

        let card = container.querySelector<HTMLElement>('[data-attr="workflow_failures_5"]')
        while (card && !within(card).queryByText('Disable for all projects')) {
            card = card.parentElement
        }
        expect(within(card!).getByText('Disable for all projects').closest('button')).toHaveAttribute(
            'aria-disabled',
            ariaDisabled
        )
    })
})
