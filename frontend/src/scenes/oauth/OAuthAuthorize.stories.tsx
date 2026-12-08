import { MOCK_DEFAULT_USER, MOCK_ORGANIZATION_ID, MOCK_TEAM_ID } from 'lib/api.mock'

import { Decorator, Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'
import userEvent from '@testing-library/user-event'
import { useEffect, useRef } from 'react'

import { timeSensitiveAuthenticationLogic } from 'lib/components/TimeSensitiveAuthentication/timeSensitiveAuthenticationLogic'
import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import { mswDecorator, useStorybookMocks } from '~/mocks/browser'
import preflightJson from '~/mocks/fixtures/_preflight.json'

// Every story shares one server-injected app context, so a key a story writes outlives it.
// Snapshot the listed keys synchronously before the story (and its consent logic) mounts, apply
// any override, and put the previous values back on unmount so story order can't leak.
function useAppContextOverride(keys: readonly string[], apply?: (appContext: any) => void): void {
    const appContext = (window as any).POSTHOG_APP_CONTEXT
    const original = useRef<Record<string, unknown>>()
    if (!original.current) {
        original.current = Object.fromEntries(keys.map((key) => [key, appContext[key]]))
        apply?.(appContext)
    }
    useEffect(
        () => () => {
            Object.assign(appContext, original.current)
        },
        [appContext]
    )
}

function withOAuthApplication(overrides: Record<string, unknown>): Decorator {
    return function OAuthApplicationDecorator(Story): JSX.Element {
        useAppContextOverride(['oauth_application'], (appContext) => {
            appContext.oauth_application = { ...appContext.oauth_application, ...overrides }
        })
        return <Story />
    }
}

// Writes the scope resolution the server would have sent for the story's `oauthRequest`, before the scene mounts.
const withScopeResolution: Decorator = function ScopeResolutionDecorator(Story, { parameters }): JSX.Element {
    const { scope, resolvedScopes, alreadyGrantedScopes } = (parameters.oauthRequest ?? {}) as {
        scope?: string
        resolvedScopes?: string[]
        alreadyGrantedScopes?: string[]
    }
    useAppContextOverride(['oauth_scope_resolution'], (appContext) => {
        appContext.oauth_scope_resolution = {
            scopes: resolvedScopes ?? (scope ? scope.split(' ') : []),
            was_defaulted: !scope,
            already_granted_scopes: alreadyGrantedScopes ?? [],
            ...(alreadyGrantedScopes ? { earlier_access: { scoped_teams: [], scoped_organizations: [] } } : {}),
        }
    })
    return <Story />
}

// The app shell has a `100vh` min-height, so when the viewport at capture time is taller than the
// card, the shell grows to the viewport and adds a blank strip below the card. Let the shell hug its
// content so only the card sets the height.
const withContentSceneHeight: Decorator = function ContentSceneHeightDecorator(Story): JSX.Element {
    return (
        <>
            <style>{'.Navigation3000 { min-height: 0 !important; }'}</style>
            <Story />
        </>
    )
}

// `pageUrl` opens the consent page on mount. A push 500 ms later first rendered the default route, and a
// capture could catch a leftover of it as a blank strip below the card.
const authorizeParameters = (scope?: string, resolvedScopes?: string[]): Record<string, unknown> => {
    const params = new URLSearchParams({
        client_id: 'test-client-id',
        redirect_uri: 'https://app.example.com/oauth/callback',
        response_type: 'code',
        state: 'test-state',
        ...(scope ? { scope } : {}),
    })
    return { pageUrl: `${urls.oauthAuthorize()}?${params.toString()}`, oauthRequest: { scope, resolvedScopes } }
}

// One story per rendering of the consent screen, not per scope combination: what a level pick
// grants, and how a required floor clamps it, is asserted in oauthAuthorizeLogic.test.ts, where a
// reader sees the result instead of inferring it from a screenshot.
const meta: Meta = {
    title: 'Scenes-App/OAuth/Authorize',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2023-02-01',
        testOptions: {
            waitForSelector: '.max-w-2xl',
        },
    },
    decorators: [
        withScopeResolution,
        mswDecorator({
            get: {
                '/api/organizations/:organization_id/projects/': {
                    results: [
                        {
                            id: 1,
                            name: 'Default Project',
                            organization: '1',
                        },
                    ],
                },
            },
            post: {
                '/oauth/authorize/': {
                    redirect_to: 'https://example.com/callback?code=test-auth-code&state=test-state',
                },
            },
        }),
    ],
}

export default meta

type Story = StoryObj<{}>

// Both required scopes show a lock, and experiment:read is required without being requested.
export const FewPermissions: Story = {
    decorators: [withOAuthApplication({ required_scopes: ['experiment:read', 'feature_flag:write'] })],
    render: () => <App />,
    parameters: authorizeParameters('openid email feature_flag:read query:read dashboard:write insight:write'),
}

// The narrow width is an OAuth popup window, where group labels truncate.
export const ManyPermissions: Story = {
    decorators: [withContentSceneHeight, withOAuthApplication({ required_scopes: ['feature_flag:read'] })],
    render: () => <App />,
    parameters: {
        ...authorizeParameters(
            'openid profile email organization:read project:read project:write feature_flag:write ' +
                'experiment:write insight:write dashboard:write query:read survey:write ' +
                'event_definition:write error_tracking:read logs:read'
        ),
        testOptions: { viewportWidths: ['narrow', 'wide'] },
    },
}

export const StepUp: Story = {
    decorators: [withOAuthApplication({ required_scopes: [] })],
    render: () => <App />,
    parameters: {
        ...authorizeParameters('openid email insight:read dashboard:write feature_flag:write'),
        oauthRequest: {
            scope: 'openid email insight:read dashboard:write feature_flag:write',
            alreadyGrantedScopes: ['openid', 'email', 'insight:read', 'dashboard:read'],
        },
    },
}

export const FullAccess: Story = {
    decorators: [withOAuthApplication({ required_scopes: [] })],
    render: () => <App />,
    parameters: authorizeParameters('*'),
}

export const IdentityOnly: Story = {
    decorators: [withOAuthApplication({ required_scopes: [] })],
    render: () => <App />,
    parameters: authorizeParameters('openid email profile'),
}

// A client that sends no `scope` at all: the server defaults the request to the app's ceiling, and a
// banner says so.
export const DefaultScopes: Story = {
    decorators: [withContentSceneHeight, withOAuthApplication({ required_scopes: [] })],
    render: () => <App />,
    parameters: authorizeParameters(undefined, ['openid', 'email', 'profile', 'feature_flag:write', 'query:read']),
}

// The logo is a third-party icon this repo already serves, so the snapshot never reaches out to a
// host we do not control.
export const WithApplicationLogo: Story = {
    decorators: [withOAuthApplication({ name: 'Zapier', logo_uri: '/static/services/zapier.png' })],
    render: () => <App />,
    parameters: authorizeParameters(),
}

// Sets the server flag that says one of the user's organizations has access-control rules.
// The story below shows the notice this flag adds under the permission list.
const withAccessControls: Decorator = function AccessControlsDecorator(Story): JSX.Element {
    useAppContextOverride(['oauth_consent_access_controls_apply'], (appContext) => {
        appContext.oauth_consent_access_controls_apply = true
    })
    return <Story />
}

export const AccessControlsApply: Story = {
    decorators: [withAccessControls, withOAuthApplication({ required_scopes: [] })],
    render: () => <App />,
    parameters: authorizeParameters('openid feature_flag:write query:read'),
}

const withEmaIssuerConsent: Decorator = function EmaIssuerConsentDecorator(Story): JSX.Element {
    useAppContextOverride(['oauth_ema_issuer_consent'], (appContext) => {
        appContext.oauth_ema_issuer_consent = {
            scope: 'ema_issuer:manage',
            organizations: [
                { id: '1', name: 'Hedgebox', verified_domains: ['hedgebox.net'], disabled_reason: null },
                {
                    id: '2',
                    name: 'Hedgebox staging',
                    verified_domains: [],
                    disabled_reason: 'Only admins of this organization can set up enterprise-managed auth.',
                },
            ],
        }
    })
    return <Story />
}

export const EnterpriseManagedAuthSetup: Story = {
    decorators: [withContentSceneHeight, withEmaIssuerConsent, withOAuthApplication({ name: 'Claude' })],
    render: () => <App />,
    parameters: authorizeParameters('ema_issuer:manage', ['ema_issuer:manage']),
}

const withAccountSelection: Decorator = function AccountSelectionDecorator(Story): JSX.Element {
    useAppContextOverride(['oauth_account_selection'], (appContext) => {
        appContext.oauth_account_selection = {
            continue_path: '/oauth/authorize/?client_id=test-client-id&response_type=code&state=test-state',
        }
    })
    return <Story />
}

const withParkedAccount: Decorator = function ParkedAccountDecorator(Story): JSX.Element {
    useAppContextOverride(['has_parked_accounts'], (appContext) => {
        appContext.has_parked_accounts = true
    })
    useStorybookMocks({
        get: {
            '/api/login/accounts/': {
                accounts: [
                    {
                        id: 'current',
                        email: 'test@posthog.com',
                        first_name: 'Test',
                        last_name: '',
                        is_current: true,
                        requires_sign_in: false,
                    },
                    {
                        id: 'work',
                        email: 'jane@example.com',
                        first_name: 'Jane',
                        last_name: 'Doe',
                        is_current: false,
                        requires_sign_in: false,
                    },
                ],
                max_accounts: 3,
            },
        },
    })
    return <Story />
}

export const AccountSelection: Story = {
    decorators: [withContentSceneHeight, withAccountSelection, withOAuthApplication({ required_scopes: [] })],
    render: () => <App />,
    parameters: { ...authorizeParameters('openid email'), testOptions: { snapshotBrowsers: [] } },
}

export const AccountSelectionWithSignedInAccounts: Story = {
    decorators: [
        withContentSceneHeight,
        withAccountSelection,
        withParkedAccount,
        withOAuthApplication({ required_scopes: [] }),
    ],
    render: () => <App />,
    parameters: {
        ...authorizeParameters('openid email'),
        featureFlags: [FEATURE_FLAGS.ACCOUNT_SWITCHING],
        testOptions: { snapshotBrowsers: [] },
    },
}

export const NoOrganization: Story = {
    decorators: [
        withOAuthApplication({ required_scopes: [] }),
        mswDecorator({
            get: {
                '/api/users/@me/': () => [
                    200,
                    {
                        uuid: '018e1b6b-0000-0000-0000-000000000002',
                        email: 'test@posthog.com',
                        first_name: 'Test',
                        organization: null,
                        organizations: [],
                        team: null,
                    },
                ],
            },
        }),
    ],
    render: () => <App />,
    parameters: { ...authorizeParameters(), testOptions: { snapshotBrowsers: [] } },
}

// The server sets this flag when a first-party or auto-approved app would get a code from a sign-in that is too old.
const withReauthenticationRequired: Decorator = function ReauthenticationRequiredDecorator(Story): JSX.Element {
    useAppContextOverride(['oauth_reauthentication_required'], (appContext) => {
        appContext.oauth_reauthentication_required = true
    })
    return <Story />
}

const reauthenticationDecorators = [
    withReauthenticationRequired,
    withOAuthApplication({ name: 'PostHog Code', required_scopes: [] }),
    mswDecorator({ post: { '/api/login/precheck': { sso_enforcement: null, saml_available: false } } }),
]

export const ReauthenticationRequired: Story = {
    decorators: reauthenticationDecorators,
    render: () => <App />,
    parameters: {
        ...authorizeParameters(),
        testOptions: { waitForSelector: '.LemonModal', snapshotBrowsers: [] },
    },
}

// After the person closes the sign-in prompt, the page keeps a way to sign in again or to cancel.
export const ReauthenticationDismissed: Story = {
    decorators: reauthenticationDecorators,
    render: () => <App />,
    parameters: {
        ...authorizeParameters(),
        testOptions: { waitForSelector: '[data-attr="oauth-authorize-reauthenticate"]', snapshotBrowsers: [] },
    },
    play: async () => {
        await waitFor(() => {
            if (!timeSensitiveAuthenticationLogic.findMounted()?.values.showAuthenticationModal) {
                throw new Error('Waiting for the sign-in prompt')
            }
        })
        timeSensitiveAuthenticationLogic.findMounted()?.actions.setDismissedReauthentication(true)
    },
}

const withSetupStep: Decorator = function SetupStepDecorator(Story): JSX.Element {
    useAppContextOverride(['oauth_connect_setup_step'], (appContext) => {
        appContext.oauth_connect_setup_step = true
    })
    return <Story />
}

const GITHUB_INTEGRATION = {
    id: 1,
    kind: 'github',
    display_name: 'example',
    config: { account: { name: 'example', type: 'Organization' } },
    created_at: '2023-01-31T00:00:00Z',
}

const EXISTING_GITHUB_INSTALLATION = {
    installation_id: '12345',
    account_name: 'example',
    account_type: 'Organization',
    source_team_id: null,
    source_team_name: null,
}

const setupStepDecorators = (
    integrations: (typeof GITHUB_INTEGRATION)[],
    existingInstallations: (typeof EXISTING_GITHUB_INSTALLATION)[] = []
): Decorator[] => [
    withContentSceneHeight,
    withSetupStep,
    withOAuthApplication({ name: 'Claude', required_scopes: [] }),
    mswDecorator({
        get: {
            '/_preflight': { ...preflightJson, cloud: true, realm: 'cloud', wizard_cloud_run_available: true },
            '/api/organizations/:organization_id/projects/': {
                results: [{ id: MOCK_TEAM_ID, name: 'Default project', organization: MOCK_ORGANIZATION_ID }],
            },
            '/api/projects/:team_id/integrations/': { results: integrations },
            '/api/projects/:team_id/integrations/github/available_installations/': {
                installations: existingInstallations,
                personal_github_connected: existingInstallations.length > 0,
                personal_github_login: existingInstallations.length > 0 ? 'example-user' : null,
                personal_discovery_status: existingInstallations.length > 0 ? 'ok' : 'not_connected',
                discovery_id: '33333333-3333-4333-8333-333333333333',
                discovered_at: '2023-01-31T00:00:00Z',
            },
            '/api/projects/:team_id/integrations/:id/github_repos/': {
                repositories: [
                    {
                        id: 1,
                        name: 'sample-project',
                        full_name: 'example/sample-project',
                        archived: false,
                        private: false,
                        can_push: true,
                    },
                ],
                has_more: false,
            },
        },
        post: {
            '/api/projects/:team_id/file_system/home_folder/': { id: 'home-folder', path: 'Home' },
            '/api/projects/:team_id/wizard/installs/': {
                run_id: '0189c5a2-0000-0000-0000-000000000001',
                status: 'created',
                url: '/project/1/wizard/runs',
            },
        },
    }),
]

async function clickWhenEnabled(canvasElement: HTMLElement, dataAttr: string): Promise<void> {
    const button = await waitFor(() => {
        const element = canvasElement.querySelector<HTMLElement>(`[data-attr="${dataAttr}"]`)
        if (!element || element.getAttribute('aria-disabled') === 'true') {
            throw new Error(`Waiting for ${dataAttr}`)
        }
        return element
    })
    await userEvent.click(button)
}

async function openSetupStep(canvasElement: HTMLElement, option?: string): Promise<void> {
    await clickWhenEnabled(canvasElement, 'oauth-authorize-submit')
    if (option) {
        await clickWhenEnabled(canvasElement, `oauth-setup-step-option-${option}`)
    }
}

// The step belongs to one scene and has no visual contract to protect, so these stories only check that each state renders.
const setupStepParameters = { ...authorizeParameters('openid query:read'), testOptions: { snapshotBrowsers: [] } }

// The consent page arrives with the signed-in user in its app context, so it can list projects on mount. Storybook
// fetches the user instead, and a scene that mounts before the user arrives lists no projects and hides the GitHub option.
function preloadCurrentUser(): () => void {
    const appContext = (window as any).POSTHOG_APP_CONTEXT
    const originalUser = appContext.current_user
    appContext.current_user = MOCK_DEFAULT_USER
    return () => {
        appContext.current_user = originalUser
    }
}

export const SetupStepOptions: Story = {
    decorators: setupStepDecorators([]),
    beforeEach: preloadCurrentUser,
    render: () => <App />,
    parameters: setupStepParameters,
    play: async ({ canvasElement }) => openSetupStep(canvasElement),
}

export const SetupStepCodingAgentPrompt: Story = {
    decorators: setupStepDecorators([]),
    beforeEach: preloadCurrentUser,
    render: () => <App />,
    parameters: setupStepParameters,
    play: async ({ canvasElement }) => openSetupStep(canvasElement, 'hog_setup'),
}

export const SetupStepConnectGitHub: Story = {
    decorators: setupStepDecorators([]),
    beforeEach: preloadCurrentUser,
    render: () => <App />,
    parameters: setupStepParameters,
    play: async ({ canvasElement }) => openSetupStep(canvasElement, 'github'),
}

export const SetupStepUseExistingGitHubInstallation: Story = {
    decorators: setupStepDecorators([], [EXISTING_GITHUB_INSTALLATION]),
    beforeEach: preloadCurrentUser,
    render: () => <App />,
    parameters: setupStepParameters,
    play: async ({ canvasElement }) => {
        await openSetupStep(canvasElement, 'github')
        await waitFor(() => {
            if (!canvasElement.querySelector('[data-attr="oauth-setup-step-use-github-installation"]')) {
                throw new Error('Waiting for the existing installation')
            }
        })
    },
}

export const SetupStepPickRepository: Story = {
    decorators: setupStepDecorators([GITHUB_INTEGRATION]),
    beforeEach: preloadCurrentUser,
    render: () => <App />,
    parameters: setupStepParameters,
    play: async ({ canvasElement }) => openSetupStep(canvasElement, 'github'),
}

export const SetupStepPullRequestStarted: Story = {
    decorators: setupStepDecorators([GITHUB_INTEGRATION]),
    beforeEach: preloadCurrentUser,
    render: () => <App />,
    parameters: setupStepParameters,
    play: async ({ canvasElement }) => {
        await openSetupStep(canvasElement, 'github')
        await clickWhenEnabled(canvasElement, 'oauth-setup-step-open-pull-request')
    },
}

export const SetupStepNoCodebase: Story = {
    decorators: setupStepDecorators([]),
    beforeEach: preloadCurrentUser,
    render: () => <App />,
    parameters: setupStepParameters,
    play: async ({ canvasElement }) => openSetupStep(canvasElement, 'no_codebase'),
}
