import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'

import { teamLogic } from 'scenes/teamLogic'

import { initKeaTests } from '~/test/init'

import { SendFromCodeAgentPrompt } from './SendFromCodeAgentPrompt'
import { SendFromCodeSnippet } from './SendFromCodeSnippet'

// The localStorage key lib/utils/oauthClient reads its OAuth session from.
const OAUTH_SESSION_KEY = 'ph_oauth_session'

describe('SendFromCodeSnippet', () => {
    afterEach(() => {
        cleanup()
        window.localStorage.removeItem(OAUTH_SESSION_KEY)
        Reflect.deleteProperty(navigator, 'clipboard')
    })

    it.each([
        ['to the remote US region in OAuth mode', 'https://us.posthog.com', 'https://us.i.posthog.com'],
        ['to the remote EU region in OAuth mode', 'https://eu.posthog.com', 'https://eu.i.posthog.com'],
        ['to this app without an OAuth session', null, 'http://localhost'],
    ])('sends %s', async (_case, backendHost, sdkHost) => {
        if (backendHost) {
            window.localStorage.setItem(
                OAUTH_SESSION_KEY,
                JSON.stringify({
                    backendHost,
                    clientId: 'client',
                    accessToken: 'oauth-token',
                    refreshToken: 'refresh',
                    expiresAt: 9999999999999,
                })
            )
        }
        initKeaTests()
        teamLogic.mount()
        teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
        const { container } = render(
            <Provider>
                <SendFromCodeSnippet from={null} surface="transactional" />
            </Provider>
        )
        const snippet = container.querySelector('[data-attr=send-from-code-snippet]')!

        expect(snippet).toHaveTextContent(`host: "${sdkHost}"`)

        fireEvent.click(screen.getByText('cURL'))

        expect(snippet).toHaveTextContent(`curl -X POST ${backendHost ?? 'http://localhost'}/api/projects/`)

        const link = new URL((screen.getByText('project secret API key').closest('a') as HTMLAnchorElement).href)
        // In OAuth mode the shared Link renders no project prefix; the copied prompt below names the project in every mode.
        expect(link.pathname).toBe(
            backendHost
                ? '/settings/project-secret-api-keys'
                : `/project/${MOCK_DEFAULT_TEAM.id}/settings/project-secret-api-keys`
        )
        expect(link.search).toBe('?preset=transactional_email')

        let copied = ''
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: { writeText: async (text: string) => void (copied = text) },
        })
        render(
            <Provider>
                <SendFromCodeAgentPrompt from={null} surface="transactional" />
            </Provider>
        )
        fireEvent.click(screen.getByText('Copy prompt for your agent'))
        await waitFor(() => expect(copied).toMatch(/create one at \S+ and/))
        const prompt = new URL(copied.match(/create one at (\S+) and/)![1])
        expect(prompt.origin).toBe(backendHost ?? 'http://localhost')
        expect(prompt.pathname).toBe(`/project/${MOCK_DEFAULT_TEAM.id}/settings/project-secret-api-keys`)
        expect(prompt.search).toBe('?preset=transactional_email')
    })
})
