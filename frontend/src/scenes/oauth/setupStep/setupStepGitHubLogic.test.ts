import { MOCK_DEFAULT_USER } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { timeSensitiveAuthenticationLogic } from 'lib/components/TimeSensitiveAuthentication/timeSensitiveAuthenticationLogic'
import { dayjs } from 'lib/dayjs'
import { userLogic } from 'scenes/userLogic'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { SetupProject } from '../consentSetupProject'
import {
    type SetupStepGitHubLogicProps,
    type SetupStepGitHubSurface,
    setupStepGitHubLogic,
} from './setupStepGitHubLogic'

const GRANTED_PROJECT: SetupProject = { id: 4321, name: 'Granted project', organizationName: 'Other org' }

const logicProps = (
    surface: SetupStepGitHubSurface = 'oauth_setup_step',
    setupProject: SetupProject | null = GRANTED_PROJECT
): SetupStepGitHubLogicProps => ({
    surface,
    setupProject,
    oauthClientEventProperties: { oauth_client_name: 'Example Agent', oauth_client_id: 'example-client' },
})

const GITHUB_INTEGRATION = {
    id: 42,
    kind: 'github',
    display_name: 'example',
    config: { installation_id: '12345', account: { name: 'example', type: 'Organization' } },
    created_at: '2026-01-01T00:00:00Z',
    errors: '',
}

const STARTED_RUN = { run_id: '0189c5a2-0000-0000-0000-000000000001', status: 'created', url: '/project/1/wizard/runs' }

const EXISTING_INSTALLATION = {
    installation_id: '777',
    account_name: 'example',
    account_type: 'Organization',
    source_team_id: null,
    source_team_name: null,
}

const GITHUB_SIGN_IN_URL = 'https://github.com/login/oauth/authorize?state=synthetic'

const capturedProperties = (event: string): unknown[] =>
    jest
        .mocked(posthog.capture)
        .mock.calls.filter(([name]) => name === event)
        .map(([, properties]) => properties)

describe('setupStepGitHubLogic', () => {
    let logic: ReturnType<typeof setupStepGitHubLogic.build>
    let integrations: (typeof GITHUB_INTEGRATION)[]
    let integrationProjectIds: string[]
    let installResponse: [number, Record<string, unknown>]
    let installRequests: { projectId: string; body: Record<string, unknown> }[]
    let availableInstallations: Record<string, unknown>[]
    let availableInstallationsStatus: number
    let availableInstallationLookups: number
    let startRequests: Record<string, unknown>[]
    let linkResponse: [number, Record<string, unknown>]
    let linkRequests: { projectId: string; body: Record<string, unknown> }[]

    beforeEach(() => {
        integrations = []
        integrationProjectIds = []
        installResponse = [201, STARTED_RUN]
        installRequests = []
        availableInstallations = []
        availableInstallationsStatus = 200
        availableInstallationLookups = 0
        startRequests = []
        linkResponse = [200, GITHUB_INTEGRATION]
        linkRequests = []
        useMocks({
            get: {
                '/api/projects/:team_id/integrations/': ({ params }) => {
                    integrationProjectIds.push(String(params.team_id))
                    return [200, { results: integrations, next: null }]
                },
                '/api/projects/:team_id/integrations/github/available_installations/': () => {
                    availableInstallationLookups += 1
                    return [
                        availableInstallationsStatus,
                        {
                            installations: availableInstallations,
                            personal_github_connected: true,
                            personal_discovery_status: 'ok',
                            personal_github_login: 'synthetic-user',
                            discovery_id: '22222222-2222-4222-8222-222222222222',
                            discovered_at: new Date().toISOString(),
                        },
                    ]
                },
            },
            post: {
                '/api/users/@me/integrations/github/start/': async ({ request }) => {
                    startRequests.push((await request.json()) as Record<string, unknown>)
                    return [200, { install_url: GITHUB_SIGN_IN_URL, connect_flow: 'oauth_discover' }]
                },
                '/api/projects/:team_id/integrations/github/link_existing/': async ({ params, request }) => {
                    linkRequests.push({
                        projectId: String(params.team_id),
                        body: (await request.json()) as Record<string, unknown>,
                    })
                    if (linkResponse[0] === 200) {
                        integrations = [GITHUB_INTEGRATION]
                    }
                    return linkResponse
                },
                '/api/projects/:team_id/wizard/installs/': async ({ params, request }) => {
                    installRequests.push({
                        projectId: String(params.team_id),
                        body: (await request.json()) as Record<string, unknown>,
                    })
                    return installResponse
                },
            },
        })
        initKeaTests()
        userLogic.mount()
        userLogic.actions.loadUserSuccess(MOCK_DEFAULT_USER)
    })

    afterEach(() => {
        logic.unmount()
        jest.useRealTimers()
        resumeKeaLoadersErrors()
    })

    async function mountLogic(surface?: SetupStepGitHubSurface): Promise<void> {
        logic = setupStepGitHubLogic(logicProps(surface))
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadGitHubIntegrationsSuccess'])
    }

    it('stops polling once GitHub is connected in the other tab, and reports the connection once', async () => {
        jest.useFakeTimers()
        await mountLogic()
        expect(logic.values.panelState).toBe('connect')

        logic.actions.gitHubConnectOpened()
        integrations = [GITHUB_INTEGRATION]
        jest.advanceTimersByTime(30_000)
        await expectLogic(logic)
            .toDispatchActions(['loadGitHubIntegrationsSuccess', 'gitHubConnected'])
            .toMatchValues({ panelState: 'pick_repository', waitingForGitHub: false })

        expectLogic(logic, () => {
            jest.advanceTimersByTime(90_000)
        }).toNotHaveDispatchedActions(['loadGitHubIntegrations'])

        await expectLogic(logic, () => logic.actions.loadGitHubIntegrations()).toDispatchActions([
            'loadGitHubIntegrationsSuccess',
        ])
        expect(capturedProperties('oauth_setup_step_github_connected')).toHaveLength(1)
    })

    it.each<{ surface: SetupStepGitHubSurface; githubConnectedEvent: string; pullRequestStartedEvent: string }>([
        {
            surface: 'oauth_setup_step',
            githubConnectedEvent: 'oauth_setup_step_github_connected',
            pullRequestStartedEvent: 'oauth_setup_step_pull_request_started',
        },
        {
            surface: 'oauth_setup_tab',
            githubConnectedEvent: 'oauth_setup_tab_github_connected',
            pullRequestStartedEvent: 'oauth_setup_tab_pull_request_started',
        },
    ])(
        'connects GitHub and starts the setup agent in the given project, reported as $surface',
        async ({ surface, githubConnectedEvent, pullRequestStartedEvent }) => {
            await mountLogic(surface)
            expect(logic.values.connectGitHubUrl).toBe(
                `/integrations/connect/github/?connect_from=oauth_setup_step&project_id=${GRANTED_PROJECT.id}`
            )

            logic.actions.gitHubConnectOpened()
            integrations = [GITHUB_INTEGRATION]
            await expectLogic(logic, () => logic.actions.loadGitHubIntegrations()).toDispatchActions([
                'loadGitHubIntegrationsSuccess',
                'gitHubConnected',
            ])
            logic.actions.setRepository('example/sample-project')
            await expectLogic(logic, () => logic.actions.startPullRequest())
                .toDispatchActions(['startPullRequestSuccess'])
                .toMatchValues({ panelState: 'started' })

            expect(integrationProjectIds).toEqual([String(GRANTED_PROJECT.id), String(GRANTED_PROJECT.id)])
            expect(installRequests).toEqual([
                {
                    projectId: String(GRANTED_PROJECT.id),
                    body: { repository: 'example/sample-project', idempotency_key: expect.any(String) },
                },
            ])
            expect(capturedProperties('integration_connect_clicked')).toEqual([expect.objectContaining({ surface })])
            expect(capturedProperties('wizard run create requested')).toEqual([
                expect.objectContaining({ project_id: String(GRANTED_PROJECT.id), location: surface }),
            ])
            expect(capturedProperties(githubConnectedEvent)).toHaveLength(1)
            expect(capturedProperties(pullRequestStartedEvent)).toHaveLength(1)
        }
    )

    it('looks up existing installations only once GitHub is chosen, then links one to the granted project', async () => {
        availableInstallations = [EXISTING_INSTALLATION]
        await mountLogic()
        expect(availableInstallationLookups).toBe(0)

        await expectLogic(logic, () => logic.actions.gitHubPanelOpened()).toDispatchActions([
            'setGitHubAvailableInstallations',
        ])
        expect(availableInstallationLookups).toBe(1)
        expect(logic.values.gitHubInstallationsToLink.map((installation) => installation.installation_id)).toEqual([
            '777',
        ])

        await expectLogic(logic, () => logic.actions.linkGitHubInstallation('777'))
            .toDispatchActions(['linkGitHubInstallationSuccess', 'gitHubConnected', 'loadGitHubIntegrationsSuccess'])
            .toMatchValues({ panelState: 'pick_repository' })

        expect(linkRequests).toEqual([
            {
                projectId: String(GRANTED_PROJECT.id),
                body: { installation_id: '777', discovery_id: '22222222-2222-4222-8222-222222222222' },
            },
        ])
        expect(capturedProperties('oauth_setup_step_github_connected')).toHaveLength(1)
    })

    it('stays ready to connect another way when linking an existing installation is refused', async () => {
        silenceKeaLoadersErrors()
        availableInstallations = [EXISTING_INSTALLATION]
        linkResponse = [400, { type: 'validation_error', code: 'github_adoption_admin_required', detail: 'Refused' }]
        await mountLogic()
        await expectLogic(logic, () => logic.actions.gitHubPanelOpened()).toDispatchActions([
            'setGitHubAvailableInstallations',
        ])

        await expectLogic(logic, () => logic.actions.linkGitHubInstallation('777'))
            .toDispatchActions(['linkGitHubInstallationFailure'])
            .toMatchValues({ panelState: 'connect', waitingForGitHub: false })
        expect(capturedProperties('oauth_setup_step_github_connected')).toHaveLength(0)
    })

    it('looks for installations again from Check again, and keeps what it found when a lookup fails', async () => {
        availableInstallationsStatus = 500
        await mountLogic()
        await expectLogic(logic, () => logic.actions.gitHubPanelOpened()).toDispatchActions([
            'setGitHubAvailableInstallations',
        ])
        expect(logic.values.gitHubInstallationsToLink).toEqual([])

        availableInstallationsStatus = 200
        availableInstallations = [EXISTING_INSTALLATION]
        await expectLogic(logic, () => logic.actions.refreshGitHub()).toDispatchActions([
            'setGitHubAvailableInstallations',
        ])
        expect(logic.values.gitHubInstallationsToLink.map((installation) => installation.installation_id)).toEqual([
            '777',
        ])

        availableInstallationsStatus = 500
        await expectLogic(logic, () => logic.actions.refreshGitHub()).toDispatchActions([
            'setGitHubAvailableInstallations',
        ])
        expect(logic.values.gitHubInstallationsToLink.map((installation) => installation.installation_id)).toEqual([
            '777',
        ])
    })

    it('opens GitHub sign-in for the granted project in a tab it opens during the click', async () => {
        const gitHubTab = { opener: window as Window | null, location: { href: '' }, close: jest.fn() }
        const open = jest.spyOn(window, 'open').mockReturnValue(gitHubTab as unknown as Window)
        await mountLogic()

        await expectLogic(logic, () => logic.actions.findGitHubInstallation())
            .toDispatchActions(['gitHubFindOpened'])
            .toMatchValues({ waitingForGitHub: true, findingGitHubInstallation: false })

        expect(startRequests).toEqual([
            {
                team_id: GRANTED_PROJECT.id,
                discover: true,
                next: `/account-connected/github-integration?provider=github&project_id=${GRANTED_PROJECT.id}&connect_from=oauth_setup_step`,
            },
        ])
        expect(gitHubTab.location.href).toBe(GITHUB_SIGN_IN_URL)
        expect(gitHubTab.opener).toBeNull()
        open.mockRestore()
    })

    it('asks the person to sign in again before opening GitHub when their sign-in is about to expire', async () => {
        const open = jest.spyOn(window, 'open')
        timeSensitiveAuthenticationLogic.mount()
        userLogic.actions.loadUserSuccess({
            ...MOCK_DEFAULT_USER,
            sensitive_session_expires_at: dayjs().add(1, 'minute').toISOString(),
        })
        await mountLogic()

        await expectLogic(logic, () => logic.actions.findGitHubInstallation()).toDispatchActions([
            'findGitHubInstallationFailure',
        ])

        expect(timeSensitiveAuthenticationLogic.values.showAuthenticationModal).toBe(true)
        expect(open).not.toHaveBeenCalled()
        expect(startRequests).toEqual([])
        open.mockRestore()
        timeSensitiveAuthenticationLogic.unmount()
    })

    it('loads the GitHub connection when the setup project arrives after the logic mounted', async () => {
        logic = setupStepGitHubLogic(logicProps('oauth_setup_step', null))
        logic.mount()

        await expectLogic(logic, () => {
            setupStepGitHubLogic(logicProps('oauth_setup_step', GRANTED_PROJECT))
        })
            .toDispatchActions(['loadGitHubIntegrationsSuccess'])
            .toMatchValues({ panelState: 'connect' })
        expect(integrationProjectIds).toEqual([String(GRANTED_PROJECT.id)])
    })

    it('shows why a start failed, and a retry sends the same idempotency key', async () => {
        silenceKeaLoadersErrors()
        integrations = [GITHUB_INTEGRATION]
        installResponse = [
            400,
            { type: 'validation_error', code: 'invalid_input', detail: 'The repository is archived.' },
        ]
        await mountLogic()
        logic.actions.setRepository('example/sample-project')

        await expectLogic(logic, () => logic.actions.startPullRequest())
            .toDispatchActions(['startPullRequestFailure'])
            .toMatchValues({ panelState: 'pick_repository', pullRequestError: 'The repository is archived.' })
        expect(capturedProperties('wizard run create failed')).toEqual([
            expect.objectContaining({ location: 'oauth_setup_step', error_code: 'invalid_input' }),
        ])

        installResponse = [201, STARTED_RUN]
        await expectLogic(logic, () => logic.actions.startPullRequest()).toDispatchActions(['startPullRequestSuccess'])
        expect(installRequests).toHaveLength(2)
        expect(installRequests[1].body.idempotency_key).toBe(installRequests[0].body.idempotency_key)
    })

    it('shows a run that failed to start as a failure, and a retry starts a new run', async () => {
        integrations = [GITHUB_INTEGRATION]
        installResponse = [201, { ...STARTED_RUN, status: 'failed' }]
        await mountLogic()
        logic.actions.setRepository('example/sample-project')

        await expectLogic(logic, () => logic.actions.startPullRequest())
            .toDispatchActions(['startPullRequestSuccess'])
            .toMatchValues({ panelState: 'failed' })
        expect(capturedProperties('oauth_setup_step_pull_request_started')).toEqual([])
        expect(capturedProperties('wizard run create failed')).toEqual([expect.objectContaining({ status: 'failed' })])

        installResponse = [201, STARTED_RUN]
        await expectLogic(logic, () => logic.actions.retryPullRequest())
            .toDispatchActions(['startPullRequestSuccess'])
            .toMatchValues({ panelState: 'started' })
        expect(installRequests).toHaveLength(2)
        expect(installRequests[1].body.idempotency_key).not.toBe(installRequests[0].body.idempotency_key)
    })
})
