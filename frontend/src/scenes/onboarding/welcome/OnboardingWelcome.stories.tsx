import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { Meta, StoryObj } from '@storybook/react'
import { useActions } from 'kea'
import { router } from 'kea-router'

import { useDelayedOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { App } from 'scenes/App'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import type { ConnectedAppApi } from '~/generated/core/api.schemas'
import { mswDecorator } from '~/mocks/browser'
import preflightJson from '~/mocks/fixtures/_preflight.json'
import { ProductKey } from '~/queries/schema/schema-general'
import type { TeamType } from '~/types'

const CLAUDE: ConnectedAppApi = {
    id: 'claude',
    name: 'Claude',
    logo_uri: null,
    scopes: ['*'],
    authorized_at: '2023-05-23T00:05:00Z',
    is_verified: true,
    is_first_party: false,
    requires_access_confirmation: false,
    is_self_registered: true,
}

const meta: Meta = {
    title: 'Scenes-Other/Onboarding/Welcome',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2023-05-25',
        // Setup screens show a "listening for data" spinner and an animated preview by design.
        testOptions: { waitForLoadersToDisappear: false },
    },
    decorators: [
        mswDecorator({
            get: {
                '/_preflight': { ...preflightJson, cloud: true, realm: 'cloud' },
                '/stats': {},
                '/events': {},
                '/api/projects/:team_id/insights/': { count: 0, results: [] },
                '/api/projects/:team_id/event_definitions/': { count: 0, results: [] },
                '/api/environments/:team_id/session_recordings': {
                    results: [{ id: 'example-recording' }],
                    has_next: false,
                },
            },
            post: {
                '/api/projects/:team_id/file_system/home_folder/': {
                    id: 'home',
                    path: 'Users/Example',
                    type: 'folder',
                },
            },
            patch: {
                '/api/environments/:team_id/add_product_intent/': {},
            },
        }),
    ],
}
export default meta

type Story = StoryObj<{}>

function welcomeStory(
    productKey: ProductKey | undefined,
    waitForSelector: string,
    {
        team = {},
        connectedApps = [CLAUDE],
        snapshot = true,
    }: { team?: Partial<TeamType>; connectedApps?: ConnectedAppApi[]; snapshot?: boolean } = {}
): Story {
    const currentTeam = { ...MOCK_DEFAULT_TEAM, created_at: '2023-05-23T00:00:00Z', ...team }
    return {
        render: () => {
            const { loadCurrentTeamSuccess } = useActions(teamLogic)
            useDelayedOnMountEffect(() => {
                loadCurrentTeamSuccess(currentTeam)
                router.actions.push(urls.onboardingWelcome(), productKey ? { product: productKey } : undefined)
            })
            return <App />
        },
        parameters: {
            testOptions: snapshot ? { waitForSelector } : { waitForSelector, snapshotBrowsers: [] },
            msw: {
                mocks: {
                    get: {
                        '/api/oauth/connected-apps/': connectedApps,
                        // The page reloads the team until the first event arrives, so the reload must agree.
                        '/api/projects/:team_id/': currentTeam,
                    },
                },
            },
        },
    }
}

export const Default: Story = welcomeStory(undefined, '[data-attr="onboarding-welcome-setup"]', {
    team: { ingested_event: false },
})

export const FirstEventArrived: Story = welcomeStory(undefined, '[data-attr="onboarding-welcome-install-done"]', {
    team: { ingested_event: true },
})

/** PostHog's own apps, such as the Wizard, aren't named, so the page leaves out the app's questions. */
export const WithoutConnectedApp: Story = welcomeStory(undefined, '[data-attr="onboarding-welcome-setup"]', {
    team: { ingested_event: false },
    connectedApps: [{ ...CLAUDE, id: 'wizard', name: 'PostHog Wizard', is_first_party: true }],
    snapshot: false,
})

/** No saved insights yet, so product analytics shows its own setup screen under the Wizard callout. */
export const ProductNeedsSetup: Story = welcomeStory(ProductKey.PRODUCT_ANALYTICS, '[data-attr="product-empty-state"]')

/** Recordings exist, so session replay reads as set up, with what to try first and a link in. */
export const ProductInstalled: Story = welcomeStory(
    ProductKey.SESSION_REPLAY,
    '[data-attr="onboarding-welcome-product-ready"]'
)
