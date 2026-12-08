import { MOCK_TEAM_ID } from 'lib/api.mock'

import { Decorator, Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'
import userEvent from '@testing-library/user-event'

import { App } from 'scenes/App'
import { AuthSceneBackdrop } from 'scenes/authentication/shared/authScene/AuthSceneBackdrop'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import preflightJson from '~/mocks/fixtures/_preflight.json'

import { useAppContextOverride } from '../useAppContextOverride'
import { OAuthSetupTab } from './OAuthSetupTab'

const SETUP_PROJECT = { id: MOCK_TEAM_ID, name: 'Default project', organizationName: 'MockHog' }

const withSetupTabContext: Decorator = function SetupTabContextDecorator(Story): JSX.Element {
    useAppContextOverride(['oauth_setup_tab_application', 'oauth_setup_tab_project'], (appContext) => {
        appContext.oauth_setup_tab_application = { name: 'Claude', client_id: 'example-client' }
        appContext.oauth_setup_tab_project = {
            id: SETUP_PROJECT.id,
            name: SETUP_PROJECT.name,
            organization_name: SETUP_PROJECT.organizationName,
        }
    })
    return <Story />
}

// The app gives its shell the viewport height, so the backdrop fills the page. The runner gives the shell an auto
// height unless this class is set, and the backdrop then stops under the card.
const pinShellToViewport = (): (() => void) => {
    document.body.classList.add('storybook-viewport-layout')
    return () => document.body.classList.remove('storybook-viewport-layout')
}

const meta: Meta = {
    title: 'Scenes-App/OAuth/Setup tab',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2023-02-01',
        testOptions: { waitForSelector: '[data-attr="oauth-setup-tab-option-hog_setup"]' },
    },
    decorators: [
        mswDecorator({
            get: {
                '/_preflight': { ...preflightJson, cloud: true, realm: 'cloud', wizard_cloud_run_available: true },
                '/api/projects/:team_id/integrations/github/available_installations/': {
                    installations: [],
                    personal_github_connected: false,
                    personal_discovery_status: 'not_connected',
                },
            },
            post: {
                '/api/projects/:id/file_system/home_folder/': { id: 'home', path: 'Users/Example', type: 'folder' },
            },
        }),
    ],
}

export default meta

type Story = StoryObj<{}>

export const NewTab: Story = {
    decorators: [withSetupTabContext],
    beforeEach: pinShellToViewport,
    render: () => <App />,
    parameters: { pageUrl: `${urls.oauthSetupTab()}?client_id=example-client&project_id=${SETUP_PROJECT.id}` },
}

export const SameTab: Story = {
    render: () => (
        <AuthSceneBackdrop className="flex flex-col min-h-screen py-4 px-4 sm:px-6">
            <div className="flex flex-col min-h-0 w-full max-w-2xl mx-auto">
                <OAuthSetupTab
                    placement="same_tab"
                    appName="Claude"
                    setupProject={SETUP_PROJECT}
                    oauthClientEventProperties={{ oauth_client_name: 'Claude', oauth_client_id: 'example-client' }}
                    redirectUrl="exampleapp://oauth/callback?code=test-auth-code"
                />
            </div>
        </AuthSceneBackdrop>
    ),
    // The pull request option appears only once preflight loads, so the snapshot waits for it.
    parameters: { testOptions: { waitForSelector: '[data-attr="oauth-setup-tab-option-github"]' } },
    play: async ({ canvasElement }) => {
        const otherWays = await waitFor(() => {
            const button = canvasElement.querySelector<HTMLElement>('[data-attr="oauth-setup-tab-other-ways"]')
            if (!button) {
                throw new Error('Other ways to install is not rendered yet')
            }
            return button
        })
        await userEvent.click(otherWays)
        otherWays.blur()
    },
}
