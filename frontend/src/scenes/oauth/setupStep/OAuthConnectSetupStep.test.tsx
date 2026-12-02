import { MOCK_ORGANIZATION_ID, MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider } from 'kea'

import { preflightLogic } from 'lib/logic/preflightLogic'
import { userLogic } from 'scenes/userLogic'

import preflightJson from '~/mocks/fixtures/_preflight.json'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { TeamBasicType } from '~/types'

import { oauthAuthorizeLogic } from '../oauthAuthorizeLogic'
import { OAuthConnectSetupStep } from './OAuthConnectSetupStep'

async function clickWhenEnabled(container: HTMLElement, dataAttr: string): Promise<void> {
    const button = await waitFor(() => {
        const element = container.querySelector<HTMLElement>(`[data-attr="${dataAttr}"]`)
        if (!element || element.getAttribute('aria-disabled') === 'true') {
            throw new Error(`Waiting for ${dataAttr}`)
        }
        return element
    })
    await userEvent.click(button)
}

const GRANTED_PROJECT_ID = 4242

describe('OAuthConnectSetupStep', () => {
    let repositoryProjectIds: string[]

    beforeEach(() => {
        repositoryProjectIds = []
        useMocks({
            get: {
                '/_preflight': { ...preflightJson, wizard_cloud_run_available: true },
                '/api/projects/:team_id/integrations/': {
                    results: [
                        {
                            id: 42,
                            kind: 'github',
                            config: { account: { name: 'example', type: 'Organization' } },
                            created_at: '2026-01-01T00:00:00Z',
                            errors: '',
                        },
                    ],
                    next: null,
                },
                '/api/projects/:team_id/integrations/:id/github_repos/': ({ params }) => {
                    repositoryProjectIds.push(String(params.team_id))
                    return [
                        200,
                        {
                            repositories: [{ id: 1, name: 'sample-project', full_name: 'example/sample-project' }],
                            has_more: false,
                        },
                    ]
                },
            },
            post: {
                '/api/projects/:team_id/wizard/installs/': () => [
                    201,
                    {
                        run_id: '0189c5a2-0000-0000-0000-000000000001',
                        status: 'created',
                        url: '/project/1/wizard/runs',
                    },
                ],
            },
        })
        initKeaTests()
        userLogic.mount()
        oauthAuthorizeLogic.mount()
        oauthAuthorizeLogic.actions.loadAllTeamsSuccess([
            { id: MOCK_TEAM_ID, name: 'Current project', organization: MOCK_ORGANIZATION_ID },
        ] as TeamBasicType[])
    })

    afterEach(() => {
        cleanup()
    })

    it('keeps a started run after the person goes back and opens the pull request option again', async () => {
        await waitFor(() => expect(preflightLogic.values.preflight?.wizard_cloud_run_available).toBe(true))
        const { container } = render(
            <Provider>
                <OAuthConnectSetupStep />
            </Provider>
        )

        await clickWhenEnabled(container, 'oauth-setup-step-option-github')
        await clickWhenEnabled(container, 'oauth-setup-step-open-pull-request')
        await screen.findByText(/The setup agent started on example\/sample-project/)

        await clickWhenEnabled(container, 'oauth-setup-step-back')
        await clickWhenEnabled(container, 'oauth-setup-step-option-github')

        expect(await screen.findByText(/The setup agent started on example\/sample-project/)).toBeInTheDocument()
    })

    it('lists repositories from the granted project, not the current one', async () => {
        await waitFor(() => expect(preflightLogic.values.preflight?.wizard_cloud_run_available).toBe(true))
        oauthAuthorizeLogic.actions.loadAllTeamsSuccess([
            { id: MOCK_TEAM_ID, name: 'Current project', organization: MOCK_ORGANIZATION_ID },
            { id: GRANTED_PROJECT_ID, name: 'Granted project', organization: MOCK_ORGANIZATION_ID },
        ] as TeamBasicType[])
        oauthAuthorizeLogic.actions.setOauthAuthorizationValues({
            access_type: 'teams',
            scoped_teams: [GRANTED_PROJECT_ID],
        })
        const { container } = render(
            <Provider>
                <OAuthConnectSetupStep />
            </Provider>
        )

        await clickWhenEnabled(container, 'oauth-setup-step-option-github')

        await waitFor(() => expect(repositoryProjectIds).toEqual([String(GRANTED_PROJECT_ID)]))
    })
})
