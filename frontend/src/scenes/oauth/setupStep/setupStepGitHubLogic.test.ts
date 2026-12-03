import { MOCK_DEFAULT_USER, MOCK_ORGANIZATION_ID, MOCK_TEAM_ID } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { userLogic } from 'scenes/userLogic'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { TeamBasicType } from '~/types'

import { oauthAuthorizeLogic } from '../oauthAuthorizeLogic'
import { oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'
import { setupStepGitHubLogic } from './setupStepGitHubLogic'

const OTHER_ORGANIZATION = { ...MOCK_DEFAULT_USER.organizations[0], id: 'other-organization', name: 'Other org' }
const GRANTED_PROJECT = { id: 4321, name: 'Granted project', organization: OTHER_ORGANIZATION.id }
const PROJECTS = [
    { id: MOCK_TEAM_ID, name: 'Current project', organization: MOCK_ORGANIZATION_ID },
    GRANTED_PROJECT,
] as TeamBasicType[]

const GITHUB_INTEGRATION = {
    id: 42,
    kind: 'github',
    display_name: 'example',
    config: { installation_id: '12345', account: { name: 'example', type: 'Organization' } },
    created_at: '2026-01-01T00:00:00Z',
    errors: '',
}

const STARTED_RUN = { run_id: '0189c5a2-0000-0000-0000-000000000001', status: 'created', url: '/project/1/wizard/runs' }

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
    let availableInstallationLookups: number
    let linkResponse: [number, Record<string, unknown>]
    let linkRequests: { projectId: string; body: Record<string, unknown> }[]

    beforeEach(() => {
        integrations = []
        integrationProjectIds = []
        installResponse = [201, STARTED_RUN]
        installRequests = []
        availableInstallations = []
        availableInstallationLookups = 0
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
                        200,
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
        oauthAuthorizeLogic.mount()
        userLogic.actions.loadUserSuccess({
            ...MOCK_DEFAULT_USER,
            organizations: [...MOCK_DEFAULT_USER.organizations, OTHER_ORGANIZATION],
        })
        oauthAuthorizeLogic.actions.loadAllTeamsSuccess(PROJECTS)
        oauthAuthorizeLogic.actions.setOauthAuthorizationValues({
            access_type: 'teams',
            scoped_teams: [GRANTED_PROJECT.id],
            scoped_organizations: [],
        })
    })

    afterEach(() => {
        logic.unmount()
        jest.useRealTimers()
        resumeKeaLoadersErrors()
    })

    async function mountLogic(): Promise<void> {
        logic = setupStepGitHubLogic()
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

    it('connects GitHub and starts the setup agent in the granted project, not the current one', async () => {
        await mountLogic()
        expect(logic.values.connectGitHubUrl).toBe(
            `/integrations/connect/github/?connect_from=oauth_setup_step&project_id=${GRANTED_PROJECT.id}`
        )
        expect(logic.values.findGitHubInstallationUrl).toBe(
            `/integrations/connect/github/?connect_from=oauth_setup_step&project_id=${GRANTED_PROJECT.id}&discover=1`
        )

        integrations = [GITHUB_INTEGRATION]
        await expectLogic(logic, () => logic.actions.loadGitHubIntegrations()).toDispatchActions([
            'loadGitHubIntegrationsSuccess',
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
        expect(capturedProperties('wizard run create requested')).toEqual([
            expect.objectContaining({ project_id: String(GRANTED_PROJECT.id), location: 'oauth_setup_step' }),
        ])
        expect(capturedProperties('oauth_setup_step_pull_request_started')).toHaveLength(1)
    })

    it('looks up existing installations only once GitHub is chosen, then links one to the granted project', async () => {
        availableInstallations = [
            {
                installation_id: '777',
                account_name: 'example',
                account_type: 'Organization',
                source_team_id: null,
                source_team_name: null,
            },
        ]
        await mountLogic()
        expect(availableInstallationLookups).toBe(0)

        await expectLogic(logic, () => oauthConnectSetupStepLogic.actions.selectOption('github')).toDispatchActions([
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
        availableInstallations = [
            {
                installation_id: '777',
                account_name: 'example',
                account_type: 'Organization',
                source_team_id: null,
                source_team_name: null,
            },
        ]
        linkResponse = [400, { type: 'validation_error', code: 'github_adoption_admin_required', detail: 'Refused' }]
        await mountLogic()
        await expectLogic(logic, () => oauthConnectSetupStepLogic.actions.selectOption('github')).toDispatchActions([
            'setGitHubAvailableInstallations',
        ])

        await expectLogic(logic, () => logic.actions.linkGitHubInstallation('777'))
            .toDispatchActions(['linkGitHubInstallationFailure'])
            .toMatchValues({ panelState: 'connect', waitingForGitHub: false })
        expect(capturedProperties('oauth_setup_step_github_connected')).toHaveLength(0)
    })

    it('loads the GitHub connection when the project list arrives after the step opened', async () => {
        oauthAuthorizeLogic.actions.loadAllTeamsSuccess([])
        logic = setupStepGitHubLogic()
        logic.mount()

        await expectLogic(logic, () => oauthAuthorizeLogic.actions.loadAllTeamsSuccess(PROJECTS))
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
