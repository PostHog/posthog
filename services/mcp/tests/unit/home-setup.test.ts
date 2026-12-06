import { type CallToolResult, ErrorCode, McpError } from '@modelcontextprotocol/sdk/types.js'
import { describe, expect, it } from 'vitest'

import type { Schemas } from '@/api/generated'
import { handleToolError, PostHogApiError } from '@/lib/errors'
import type { HomeData, HomeGitHub, HomeResult } from '@/ui-apps/apps/home-data'
import {
    type ChatProjectCheck,
    checkChatProject,
    type GitHubConnection,
    loadRepositories,
    parseInstallStatus,
    preselectedRepository,
    readGitHubConnection,
    searchRepositories,
    type SetupAgentStart,
    setupAgentOutcome,
    setupAgentPollStep,
    setupAgentStarter,
    startSetupAgent,
} from '@/ui-apps/components/home/setup/github-path'
import { hostLinkOpener } from '@/ui-apps/components/home/setup/open-link'
import { type PostHogToolCaller, postHogToolCaller, toolJson } from '@/ui-apps/components/home/setup/posthog-tools'
import { sendsPromptHere, setupPaths } from '@/ui-apps/components/home/setup/setup-paths'

type Answer = CallToolResult | Error
type Call = [toolName: string, input: Record<string, unknown>, access: string]

const CONNECT_URL = 'https://posthog.example.com/integrations/github/connect'
const NOT_CONNECTED: HomeGitHub = { state: 'not_connected', connect_url: CONNECT_URL }
const PULL_REQUEST_URL = 'https://github.com/example-org/web-app/pull/7'
const WEB_APP = 'example-org/web-app'
const STARTED: Schemas.WizardInstallStart = {
    run_id: 'run-1',
    status: 'created',
    url: 'https://posthog.example.com/project/7/wizard',
}
const START_CALL: Call = ['wizard-install-start', { repository: WEB_APP, idempotency_key: 'key-1' }, 'write']
const MOBILE_APP = { id: 8, name: 'Mobile app' }
const HOME: HomeData = {
    state: 'ready',
    project_id: 7,
    project_name: 'Web app',
    has_events: false,
    issued_at: '2026-12-04T09:00:00Z',
    conversation_id: 'conversation-1',
    _posthogUrl: 'https://posthog.example.com/project/7',
    analytics_groups: {},
    other_project: null,
    setup: null,
    insights: [],
    insights_failed: false,
}

function json(value: unknown): CallToolResult {
    return { content: [{ type: 'text', text: JSON.stringify(value) }] }
}

function errorResult(text: string): CallToolResult {
    return { content: [{ type: 'text', text }], isError: true }
}

function integrations(results: Pick<Schemas.IntegrationConfig, 'id' | 'kind'>[]): CallToolResult {
    return json({ count: results.length, results })
}

function repositories(found: (Partial<Schemas.GitHubRepo> & { full_name: string })[], hasMore = false): CallToolResult {
    const page: Schemas.GitHubReposResponse = {
        next: null,
        previous: null,
        repositories: found.map((repository, index) => ({
            id: index + 1,
            name: repository.full_name.replace(/^.*\//, ''),
            ...repository,
        })),
        has_more: hasMore,
        next_offset: hasMore ? found.length : null,
        total: hasMore ? found.length + 1 : found.length,
    }
    return json(page)
}

function installStatus(
    fields: Partial<Schemas.WizardInstallStatus> & Pick<Schemas.WizardInstallStatus, 'status'>
): Schemas.WizardInstallStatus {
    return {
        stage: null,
        error_code: null,
        error_message: null,
        pull_request_url: null,
        tasks: [],
        next_step: 'Check on the setup run again in a minute.',
        ...fields,
    }
}

function homeResult(home: HomeResult): CallToolResult {
    return { content: [], structuredContent: { ...home } }
}

function fakeCaller(answers: Record<string, Answer | ((input: Record<string, unknown>) => Answer)>): {
    caller: PostHogToolCaller
    calls: Call[]
} {
    const calls: Call[] = []
    const caller: PostHogToolCaller = async (toolName, input, access) => {
        calls.push([toolName, input, access])
        const answer = answers[toolName]
        const resolved = typeof answer === 'function' ? answer(input) : answer
        if (resolved === undefined || resolved instanceof Error) {
            throw resolved ?? new Error(`No answer for ${toolName}`)
        }
        return resolved
    }
    return { caller, calls }
}

function hostRouting(refusals: {
    server?: readonly string[]
    host?: readonly string[]
    timeout?: readonly string[]
    internal?: readonly string[]
}): {
    app: Parameters<typeof postHogToolCaller>[0]
    routes: string[]
    args: unknown[]
} {
    const routes: string[] = []
    const args: unknown[] = []
    const app = {
        callServerTool: async ({ name, arguments: input }: { name: string; arguments?: Record<string, unknown> }) => {
            routes.push(name)
            args.push(input)
            if (refusals.timeout?.includes(name)) {
                throw new McpError(ErrorCode.RequestTimeout, 'Request timed out')
            }
            if (refusals.internal?.includes(name)) {
                throw new McpError(ErrorCode.InternalError, 'Request failed')
            }
            if (refusals.host?.includes(name)) {
                throw new McpError(ErrorCode.InvalidParams, `Unknown tool: ${name}`)
            }
            if (refusals.server?.includes(name)) {
                return errorResult(`Tool ${name} not found`)
            }
            return json({ run_id: 'run-1' })
        },
    }
    return { app, routes, args }
}

describe('home setup paths', () => {
    it.each([
        {
            shellAccess: 'yes',
            github: 'not_connected',
            expected: ['coding_agent', 'github', 'site_builder', 'data_source', 'by_hand'],
            sendsHere: true,
        },
        {
            shellAccess: 'maybe',
            github: 'connected',
            expected: ['github', 'site_builder', 'coding_agent', 'data_source', 'by_hand'],
            sendsHere: true,
        },
        {
            shellAccess: 'no',
            github: 'connected',
            expected: ['github', 'site_builder', 'coding_agent', 'data_source', 'by_hand'],
            sendsHere: false,
        },
        {
            shellAccess: 'no',
            github: 'unavailable',
            expected: ['site_builder', 'coding_agent', 'data_source', 'by_hand'],
            sendsHere: false,
        },
    ] as const)(
        'lays out the paths for shell access $shellAccess with GitHub $github',
        ({ shellAccess, github, expected, sendsHere }) => {
            const state: HomeGitHub = github === 'not_connected' ? NOT_CONNECTED : { state: github }
            expect(setupPaths({ shell_access: shellAccess, github: state })).toEqual(expected)
            expect(sendsPromptHere(shellAccess)).toBe(sendsHere)
        }
    )
})

describe('home setup links', () => {
    it.each([
        { answer: 'an opened link', openLink: async () => ({}), expected: true },
        { answer: 'a refused link', openLink: async () => ({ isError: true }), expected: false },
        {
            answer: 'a failed request',
            openLink: async () => {
                throw new McpError(ErrorCode.InternalError, 'Request failed')
            },
            expected: false,
        },
    ])('reports opened $expected after $answer', async ({ openLink, expected }) => {
        const open = hostLinkOpener({ openLink }, () => undefined)
        expect(await open('https://posthog.example.com/settings/environment-integrations')).toBe(expected)
    })
})

describe('home setup repositories', () => {
    it.each<{ answer: string; result: Answer; expected: GitHubConnection }>([
        {
            answer: 'a GitHub connection',
            result: integrations([
                { id: 5, kind: 'slack' },
                { id: 11, kind: 'github' },
            ]),
            expected: 'connected',
        },
        {
            answer: 'only other integrations',
            result: integrations([{ id: 5, kind: 'slack' }]),
            expected: 'not_connected',
        },
        {
            answer: 'a failed list',
            result: errorResult('Error: [integrations-list]: Request failed'),
            expected: 'failed',
        },
        {
            answer: 'a timeout',
            result: new McpError(ErrorCode.RequestTimeout, 'Request timed out'),
            expected: 'failed',
        },
    ])('reads the GitHub connection as $expected from $answer', async ({ result, expected }) => {
        expect(await readGitHubConnection(fakeCaller({ 'integrations-list': result }).caller)).toBe(expected)
    })

    it('lists repositories from every GitHub connection that answers, most recently pushed first', async () => {
        const { caller, calls } = fakeCaller({
            'integrations-list': integrations([
                { id: 11, kind: 'github' },
                { id: 12, kind: 'github' },
                { id: 13, kind: 'github' },
            ]),
            'integrations-github-repos-retrieve': (input) => {
                if (input.id === 11) {
                    return repositories([
                        { full_name: 'example-org/marketing-site', pushed_at: '2026-11-02T09:00:00Z', can_push: true },
                        { full_name: 'example-org/old-dashboard', pushed_at: '2026-11-30T09:00:00Z', archived: true },
                        { full_name: 'example-org/docs', pushed_at: '2026-10-01T09:00:00Z', can_push: false },
                    ])
                }
                if (input.id === 12) {
                    return repositories(
                        [{ full_name: 'example-labs/web-app', pushed_at: '2026-11-28T09:00:00Z', can_push: true }],
                        true
                    )
                }
                return new McpError(ErrorCode.InternalError, 'Tool call failed')
            },
        })

        expect(await loadRepositories(caller)).toEqual({
            state: 'ready',
            integrationIds: [11, 12, 13],
            page: {
                repositories: [
                    { fullName: 'example-labs/web-app', pushedAt: '2026-11-28T09:00:00Z', canPush: true },
                    { fullName: 'example-org/marketing-site', pushedAt: '2026-11-02T09:00:00Z', canPush: true },
                    { fullName: 'example-org/docs', pushedAt: '2026-10-01T09:00:00Z', canPush: false },
                ],
                hasMore: true,
            },
        })
        expect(calls).toEqual([
            ['integrations-list', { kind: 'github' }, 'read'],
            ['integrations-github-repos-retrieve', { id: 11, limit: 500, compact: false }, 'read'],
            ['integrations-github-repos-retrieve', { id: 12, limit: 500, compact: false }, 'read'],
            ['integrations-github-repos-retrieve', { id: 13, limit: 500, compact: false }, 'read'],
        ])
    })

    it.each<{ outcome: string; answers: Record<string, Answer>; reason: string }>([
        {
            outcome: 'the integration list failing',
            answers: { 'integrations-list': errorResult('Error: [integrations-list]: Request failed') },
            reason: 'error',
        },
        {
            outcome: 'a project without a GitHub connection',
            answers: { 'integrations-list': integrations([{ id: 5, kind: 'slack' }]) },
            reason: 'no_connection',
        },
        {
            outcome: 'every connection failing to list repositories',
            answers: {
                'integrations-list': integrations([{ id: 11, kind: 'github' }]),
                'integrations-github-repos-retrieve': new McpError(ErrorCode.RequestTimeout, 'Request timed out'),
            },
            reason: 'error',
        },
        {
            outcome: 'a connection that sees only archived repositories',
            answers: {
                'integrations-list': integrations([{ id: 11, kind: 'github' }]),
                'integrations-github-repos-retrieve': repositories([
                    { full_name: 'example-org/legacy', archived: true },
                ]),
            },
            reason: 'no_repositories',
        },
        {
            outcome: 'a host that cannot call tools',
            answers: { 'integrations-list': new McpError(ErrorCode.MethodNotFound, 'Method not found') },
            reason: 'unsupported',
        },
    ])('reports $reason after $outcome', async ({ answers, reason }) => {
        expect(await loadRepositories(fakeCaller(answers).caller)).toEqual({ state: 'failed', reason })
    })

    it('sends the search to each connection', async () => {
        const { caller, calls } = fakeCaller({ 'integrations-github-repos-retrieve': repositories([]) })
        await searchRepositories(caller, [11, 12], 'web')
        expect(calls).toEqual([
            ['integrations-github-repos-retrieve', { id: 11, limit: 500, compact: false, search: 'web' }, 'read'],
            ['integrations-github-repos-retrieve', { id: 12, limit: 500, compact: false, search: 'web' }, 'read'],
        ])
    })

    it.each([
        { listed: 'only a writable repository', canPush: [true], expected: 'example-org/repository-0' },
        { listed: 'only a repository the app cannot write to', canPush: [false], expected: null },
        { listed: 'several repositories', canPush: [true, true], expected: null },
    ])('preselects $expected when the list has $listed', ({ canPush, expected }) => {
        const page = {
            repositories: canPush.map((writable, index) => ({
                fullName: `example-org/repository-${index}`,
                pushedAt: null,
                canPush: writable,
            })),
            hasMore: false,
        }
        expect(preselectedRepository(page)).toBe(expected)
    })
})

describe('home setup agent', () => {
    it.each<{ answer: string; project: ChatProjectCheck; result: Answer; expected: SetupAgentStart }>([
        {
            answer: 'a started run',
            project: { state: 'same' },
            result: json(STARTED),
            expected: { state: 'started', runId: 'run-1', url: STARTED.url },
        },
        {
            answer: "the API's reason for refusing",
            project: { state: 'same' },
            result: handleToolError(
                new PostHogApiError({
                    status: 400,
                    statusText: 'Bad Request',
                    body: JSON.stringify({
                        detail: 'Give the GitHub app access to <example-org/web-app> & try again.',
                    }),
                    url: 'https://posthog.example.com/api/projects/7/wizard/installs/',
                    method: 'POST',
                }),
                'wizard-install-start',
                undefined,
                undefined,
                true
            ),
            expected: { state: 'failed', detail: 'Give the GitHub app access to <example-org/web-app> & try again.' },
        },
        {
            answer: 'a timeout',
            project: { state: 'same' },
            result: new McpError(ErrorCode.RequestTimeout, 'Request timed out'),
            expected: { state: 'failed', detail: null },
        },
        {
            answer: 'a host that cannot call tools',
            project: { state: 'same' },
            result: new McpError(ErrorCode.MethodNotFound, 'Method not found'),
            expected: { state: 'unsupported' },
        },
        {
            answer: 'a chat on another project',
            project: { state: 'other', project: MOBILE_APP },
            result: json(STARTED),
            expected: { state: 'other_project', chatProject: MOBILE_APP },
        },
        {
            answer: "a chat whose project couldn't be read",
            project: { state: 'unknown' },
            result: json(STARTED),
            expected: { state: 'project_unconfirmed' },
        },
    ])('reads $answer when starting the setup agent', async ({ project, result, expected }) => {
        const { caller, calls } = fakeCaller({ 'wizard-install-start': result })
        expect(await startSetupAgent(caller, async () => project, WEB_APP, 'key-1')).toEqual(expected)
        expect(calls).toEqual(project.state === 'same' ? [START_CALL] : [])
    })

    it('keeps the idempotency key for a retry and replaces it after a start or for another repository', async () => {
        const timeout = new McpError(ErrorCode.RequestTimeout, 'Request timed out')
        const answers: Answer[] = [timeout, json(STARTED), timeout, json(STARTED)]
        const { caller, calls } = fakeCaller({
            'wizard-install-start': () => answers.shift() ?? new Error('No answer left'),
        })
        let keys = 0
        const start = setupAgentStarter(
            caller,
            async () => ({ state: 'same' }),
            () => `key-${(keys += 1)}`
        )
        for (const repository of [WEB_APP, WEB_APP, WEB_APP, 'example-org/docs']) {
            await start(repository)
        }
        expect(calls.map(([, input]) => [input.repository, input.idempotency_key])).toEqual([
            [WEB_APP, 'key-1'],
            [WEB_APP, 'key-1'],
            [WEB_APP, 'key-2'],
            ['example-org/docs', 'key-3'],
        ])
    })

    it.each<{ answer: string; result: Answer; expected: ChatProjectCheck }>([
        { answer: 'the same project', result: homeResult(HOME), expected: { state: 'same' } },
        {
            answer: 'the same project in an organization with another active project',
            result: homeResult({ ...HOME, other_project: MOBILE_APP }),
            expected: { state: 'same' },
        },
        {
            answer: 'another project',
            result: homeResult({ ...HOME, project_id: MOBILE_APP.id, project_name: MOBILE_APP.name }),
            expected: { state: 'other', project: MOBILE_APP },
        },
        { answer: 'an unavailable home', result: homeResult({ state: 'unavailable' }), expected: { state: 'unknown' } },
        {
            answer: 'a timeout',
            result: new McpError(ErrorCode.RequestTimeout, 'Request timed out'),
            expected: { state: 'unknown' },
        },
    ])('reads the chat project as $expected.state from $answer', async ({ result, expected }) => {
        const calls: unknown[] = []
        const app: Parameters<typeof checkChatProject>[0] = {
            callServerTool: async (call) => {
                calls.push(call)
                if (result instanceof Error) {
                    throw result
                }
                return result
            },
        }
        expect(await checkChatProject(app, 7, 'conversation-1')).toEqual(expected)
        expect(calls).toEqual([{ name: 'home', arguments: { conversation_id: 'conversation-1' } }])
    })

    it.each([
        { status: 'created', pull_request_url: null, expected: 'running' },
        { status: 'running', pull_request_url: null, expected: 'running' },
        { status: 'running', pull_request_url: PULL_REQUEST_URL, expected: 'pull_request' },
        { status: 'completed', pull_request_url: PULL_REQUEST_URL, expected: 'pull_request' },
        { status: 'completed', pull_request_url: null, expected: 'no_changes' },
        { status: 'failed', pull_request_url: null, expected: 'failed' },
        { status: 'cancelled', pull_request_url: null, expected: 'cancelled' },
    ] as const)('reads a $status run with pull request $pull_request_url as $expected', ({ expected, ...run }) => {
        const status = parseInstallStatus(installStatus({ ...run, stage: 'executing_wizard' }))
        expect(status && setupAgentOutcome(status)).toBe(expected)
    })

    it.each([
        {
            answer: 'a running run after two failed polls',
            input: { json: installStatus({ status: 'running', stage: 'executing_wizard' }) },
            failures: 2,
            expected: { state: 'polling', failures: 0 },
        },
        {
            answer: 'a finished run',
            input: { json: installStatus({ status: 'completed', pull_request_url: PULL_REQUEST_URL }) },
            failures: 0,
            expected: { state: 'finished' },
        },
        {
            answer: 'an error result',
            input: { json: undefined },
            failures: 0,
            expected: { state: 'polling', failures: 1 },
        },
        {
            answer: 'a third failure in a row',
            input: { error: new McpError(ErrorCode.RequestTimeout, 'Request timed out') },
            failures: 2,
            expected: { state: 'stopped', reason: 'errors' },
        },
        {
            answer: 'a host that cannot call tools',
            input: { error: new McpError(ErrorCode.MethodNotFound, 'Method not found') },
            failures: 0,
            expected: { state: 'stopped', reason: 'unsupported' },
        },
    ])('polls on after $answer: $expected.state', ({ input, failures, expected }) => {
        expect(setupAgentPollStep(input, failures)).toMatchObject(expected)
    })
})

describe('home setup tool calls', () => {
    it.each([
        {
            connection: 'a connection that refuses exec-write',
            access: 'write',
            refusals: { server: ['exec-write'] },
            expected: ['exec-write', 'exec', 'exec'],
        },
        {
            connection: 'a host that refuses the unlisted exec-write',
            access: 'write',
            refusals: { host: ['exec-write'] },
            expected: ['exec-write', 'exec', 'exec'],
        },
        {
            connection: 'a host that refuses the unlisted exec-read',
            access: 'read',
            refusals: { host: ['exec-read'] },
            expected: ['exec-read', 'exec', 'exec'],
        },
        { connection: 'a split connection', access: 'write', refusals: {}, expected: ['exec-write', 'exec-write'] },
    ] as const)('routes two $access calls on $connection', async ({ access, refusals, expected }) => {
        const { app, routes, args } = hostRouting(refusals)
        const caller = postHogToolCaller(app, 'conversation-1')
        await caller('wizard-install-status', { run_id: 'run-1' }, access)
        await caller('wizard-install-status', { run_id: 'run-1' }, access)
        expect(routes).toEqual(expected)
        expect(args.at(-1)).toEqual({
            command: 'call --json wizard-install-status {"run_id":"run-1"}',
            conversation_id: 'conversation-1',
        })
    })

    it.each([
        { failure: 'a timeout', refusals: { timeout: ['exec-write'] }, code: ErrorCode.RequestTimeout },
        { failure: 'an internal error', refusals: { internal: ['exec-write'] }, code: ErrorCode.InternalError },
    ] as const)('never sends a write to another dispatcher after $failure', async ({ refusals, code }) => {
        const { app, routes } = hostRouting(refusals)
        await expect(
            postHogToolCaller(app, null)('wizard-install-start', { repository: WEB_APP }, 'write')
        ).rejects.toMatchObject({ code })
        expect(routes).toEqual(['exec-write'])
    })

    it('reads the JSON when a guidance notice follows it', () => {
        expect(
            toolJson({
                content: [
                    { type: 'text', text: '{"run_id":"run-1"}' },
                    { type: 'text', text: 'Tip: wizard-install-status reports progress for this run.' },
                ],
            })
        ).toEqual({ run_id: 'run-1' })
    })
})
