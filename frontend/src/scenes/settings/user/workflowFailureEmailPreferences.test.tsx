import '@testing-library/jest-dom'

import { render } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expectLogic } from 'kea-test-utils'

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
        await expectLogic(userLogic, () => userEvent.click(checkbox)).toDispatchActions(['updateUserSuccess'])

        expect(patched).toEqual([{ notification_settings: { messaging_failures_disabled: { '5': true } } }])
    })
})
