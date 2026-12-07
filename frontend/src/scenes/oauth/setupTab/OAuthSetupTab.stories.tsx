import { MOCK_TEAM_ID } from 'lib/api.mock'

import { Decorator, Meta, StoryObj } from '@storybook/react'
import { useEffect, useRef } from 'react'

import { App } from 'scenes/App'
import { AuthSceneBackdrop } from 'scenes/authentication/shared/authScene/AuthSceneBackdrop'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import preflightJson from '~/mocks/fixtures/_preflight.json'

import { OAuthSetupTab } from './OAuthSetupTab'

const SETUP_PROJECT = { id: MOCK_TEAM_ID, name: 'Default project', organizationName: 'MockHog' }

// Every story shares one server-injected app context, so the keys this story writes go back when it unmounts.
const withSetupTabContext: Decorator = function SetupTabContextDecorator(Story): JSX.Element {
    const appContext = (window as any).POSTHOG_APP_CONTEXT
    const original = useRef<Record<string, unknown>>()
    if (!original.current) {
        original.current = {
            oauth_setup_tab_application: appContext.oauth_setup_tab_application,
            oauth_setup_tab_project: appContext.oauth_setup_tab_project,
        }
        appContext.oauth_setup_tab_application = { name: 'Claude', client_id: 'example-client', logo_uri: null }
        appContext.oauth_setup_tab_project = {
            id: SETUP_PROJECT.id,
            name: SETUP_PROJECT.name,
            organization_name: SETUP_PROJECT.organizationName,
        }
    }
    useEffect(
        () => () => {
            Object.assign(appContext, original.current)
        },
        [appContext]
    )
    return <Story />
}

const meta: Meta = {
    title: 'Scenes-App/OAuth/Setup tab',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2023-02-01',
        // The pull request option appears only once preflight loads, so the snapshot waits for the loaded page.
        testOptions: { waitForSelector: '[data-attr="oauth-setup-tab-option-github"]' },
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
}
