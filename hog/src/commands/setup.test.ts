import { describe, expect, test } from 'bun:test'
import { createHash } from 'node:crypto'
import {
    chmodSync,
    existsSync,
    lstatSync,
    mkdirSync,
    mkdtempSync,
    readFileSync,
    statSync,
    symlinkSync,
    writeFileSync,
} from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import type { CatalogSkill, SkillReadResult, SkillsLibrary, SkillsResult } from '@posthog/mcp/src/cli/library-types'

import { EXIT_CANCELLED, EXIT_FAILURE, EXIT_NEEDS_PERSON, EXIT_SUCCESS, EXIT_USAGE } from '@/core/errors'
import { escapeControls } from '@/core/output'
import { processRuntime } from '@/core/runtime'
import { LOGIN_SCOPES } from '@/posthog/device-auth'
import { AGENTS_FILE, earlyBlock, writeBlock } from '@/setup/agents-md'
import { FIXTURE_CATALOG } from '@/setup/sources/fixture-catalog'
import { STEP_IDS } from '@/setup/state'
import { fakeRuntime, readJson, runHog, type HogRun } from '@/testing'
import { VERSION } from '@/version'

const EU = 'https://eu.posthog.com'
const TELEMETRY = 'https://us.i.posthog.com/batch/'
const START = Date.UTC(2026, 0, 1)
const AGENT = { CLAUDECODE: '1' }
const TOKEN = 'phc_example_project_token'
const TIMEOUT = Object.assign(new Error('The operation timed out.'), { name: 'TimeoutError' })
const TIMED_OUT = "hog couldn't reach https://us.posthog.com (timed out)."
const VERIFY_COUNTS = 7

function mcpJson(url: string): string {
    return JSON.stringify({ mcpServers: { posthog: { type: 'http', url } } })
}

function statePath(folder: string): string {
    return `/home/test/.posthog/setup/${createHash('sha256').update(folder).digest('hex')}.json`
}

function ok<T>(value: T): SkillsResult<T> {
    return { ok: true, value }
}

const CATALOG: CatalogSkill[] = [
    { name: 'querying-posthog-data', kind: 'learning', description: 'Write HogQL' },
    { name: 'tracing-nodejs', kind: 'implementation', description: 'Trace Node.js' },
]

function fakeSkills(catalog: CatalogSkill[] = CATALOG): SkillsLibrary {
    return {
        read: async ({ skill, file, lines }) => {
            const path = file ?? 'SKILL.md'
            return ok<SkillReadResult>({
                text: `${skill} ${path}`,
                reads: [
                    {
                        source: 'posthog',
                        skill: skill.replace('posthog:', ''),
                        path,
                        readKind: lines !== undefined ? 'file_lines' : file === undefined ? 'skill' : 'file',
                    },
                ],
                assets: [],
            })
        },
        search: async () => ok({ skills: [], assets: [] }),
        instrumentSkills: async () =>
            ok({
                skills: [
                    'posthog:instrument-integration',
                    'posthog:instrument-feature-flags',
                    'posthog:instrument-metrics',
                    'posthog:instrument-llm-analytics',
                    'posthog:instrument-data-warehouse',
                ],
                assets: [],
            }),
        catalog: async () =>
            ok({
                skills: catalog,
                assets: [],
                release: { assets: [] },
            }),
        install: async () => {
            throw new Error('hog setup installs no skills')
        },
    }
}

interface World {
    run(
        argv: string[],
        extra?: {
            cwd?: string
            telemetry?: boolean
            person?: string[]
            env?: Record<string, string>
            commandExitCode?: number
            commandError?: Error
        }
    ): Promise<HogRun>
    files: Record<string, string>
    // When PostHog received each event, as epoch milliseconds.
    events: number[]
    queryFailure?: (request: number) => Error | { status: number; body: unknown } | undefined
    intentStatus: number
    enablementStatus: number
    token: string
    login: 'approved' | 'pending' | 'slow_down' | 'rejected'
    catalog: CatalogSkill[]
    // What PostHog serves as its tool catalog, or null for a catalog no host can serve.
    toolCatalog: unknown
    scanStatus: number
    // The site PostHog's connect links point at, the request's host when undefined, or null for a
    // PostHog without connect links, as an older self-hosted one.
    connectLinkOrigin?: string | null
}

// One machine across several hog runs: files and the keychain carry over, and PostHog answers the
// device login, the project, product intents and event counts.
// Picks a product, reads the rules, and sends an event, so the next `setup --reviewed` finishes.
async function reachReview(machine: World, loginOptions: string[] = []): Promise<void> {
    await machine.run(['setup', ...loginOptions, ...ONE_PRODUCT])
    await machine.run(['setup'])
    await machine.run(['skills', 'read', 'instrument-integration'])
    await machine.run(['skills', 'read', 'instrument-integration', '--file', 'references/COMMANDMENTS.md'])
    await machine.run(['setup'])
    machine.events.push(START + 60_000)
}

function world(files: Record<string, string> = {}, cwd = '/work'): World {
    let keychain: Record<string, string> = {}
    let queries = 0
    const state: World = {
        files,
        events: [],
        intentStatus: 201,
        enablementStatus: 200,
        token: TOKEN,
        login: 'approved',
        catalog: CATALOG,
        toolCatalog: FIXTURE_CATALOG,
        scanStatus: 201,
        async run(argv, extra = {}) {
            const respond = (url: string, body: unknown): { status: number; body: unknown } => {
                const origin = new URL(url).origin
                if (url === TELEMETRY) {
                    return { status: 200, body: {} }
                }
                // Only PostHog Cloud serves the catalog here, as an older self-hosted PostHog serves none.
                if (url.endsWith('/api/wizard/tool_catalog/') && !/^https:\/\/(us|eu)\.posthog\.com$/.test(origin)) {
                    return { status: 404, body: { detail: 'Not found.' } }
                }
                if (url.endsWith('/api/wizard/tool_catalog/')) {
                    return state.toolCatalog === null
                        ? { status: 503, body: { detail: 'Unavailable.' } }
                        : { status: 200, body: state.toolCatalog }
                }
                if (url.endsWith('/oauth/device-authorization/')) {
                    return {
                        status: 200,
                        body: {
                            device_code: 'device-secret',
                            user_code: 'BCDF-GHJK',
                            verification_uri: `${origin}/device`,
                            verification_uri_complete: `${origin}/device?code=BCDF-GHJK`,
                            expires_in: 1800,
                            interval: 5,
                        },
                    }
                }
                if (url.endsWith('/oauth/token/') && state.login !== 'approved') {
                    const errors = {
                        pending: 'authorization_pending',
                        slow_down: 'slow_down',
                        rejected: 'access_denied',
                    }
                    return { status: 400, body: { error: errors[state.login] } }
                }
                if (url.endsWith('/oauth/token/')) {
                    return {
                        status: 200,
                        body: {
                            access_token: `pha_${'a'.repeat(43)}`,
                            token_type: 'Bearer',
                            expires_in: 604800,
                            refresh_token: `phr_${'r'.repeat(43)}`,
                            scope: LOGIN_SCOPES.join(' '),
                            scoped_teams: [42],
                            scoped_organizations: [],
                        },
                    }
                }
                const connectLink =
                    /\/api\/projects\/42\/external_data_sources\/connect_link\/\?source_type=(\w+)(&return_to=index)?$/.exec(
                        url
                    )
                if (connectLink && state.connectLinkOrigin !== null) {
                    const page = `${state.connectLinkOrigin ?? origin}/project/42/data-warehouse/connect`
                    return {
                        status: 200,
                        body: {
                            connect_url: `${page}/${connectLink[1]}?utm_source=api${connectLink[2] ?? ''}`,
                            index_url: `${page}?utm_source=api`,
                        },
                    }
                }
                if (url.endsWith('/api/projects/42/wizard/discovery/')) {
                    return { status: state.scanStatus, body: state.scanStatus === 201 ? { created: true } : {} }
                }
                if (url.endsWith('/api/projects/42/product_enablement/')) {
                    return { status: state.enablementStatus, body: { results: { session_replay: 'enabled' } } }
                }
                if (url.endsWith('/api/environments/42/add_product_intent/')) {
                    return { status: state.intentStatus, body: { detail: 'Intent refused.' } }
                }
                if (url.endsWith('/api/environments/42/') || url.endsWith('/api/projects/42/')) {
                    return {
                        status: 200,
                        body: { api_token: state.token, uuid: 'project-uuid', organization: 'org-1' },
                    }
                }
                if (url.endsWith('/api/users/@me/')) {
                    return { status: 200, body: { distinct_id: 'user-1' } }
                }
                if (url.endsWith('/api/environments/42/query')) {
                    const failure = state.queryFailure?.(queries++)
                    if (failure instanceof Error) {
                        throw failure
                    }
                    if (failure) {
                        return failure
                    }
                    const query = (body as { query: { query: string } }).query.query
                    const since = Date.parse(/created_at >= toDateTime\('([^']+)'\)/.exec(query)?.[1] ?? '')
                    return { status: 200, body: { results: [[state.events.filter((at) => at >= since).length]] } }
                }
                return { status: 404, body: { detail: 'Not found.' } }
            }
            const result = await runHog(argv, {
                env: { ...(extra.person ? { NO_COLOR: '1' } : AGENT), ...extra.env },
                stdoutIsTTY: extra.person !== undefined,
                answers: extra.person,
                cwd: extra.cwd ?? cwd,
                files: state.files,
                keychain,
                respond,
                skills: () => fakeSkills(state.catalog),
                telemetryToken: extra.telemetry ? 'phc_telemetry' : undefined,
                commandExitCode: extra.commandExitCode,
                commandError: extra.commandError,
            })
            state.files = result.files
            keychain = result.keychain
            return result
        },
    }
    return state
}

const ANSWERS = ['--reason', 'See where users drop off', '--products', 'session-replay,feature-flags', '--region', 'eu']
const ONE_PRODUCT = ['--reason', 'x', '--products', 'product-analytics']

// What hog sent to each PostHog URL ending in `path`, in order.
function sent(result: HogRun, path: string): unknown[] {
    return result.requests.filter((request) => request.url.endsWith(path)).map((request) => request.body)
}

// A folder someone else set up: its posthog.json and the final PostHog section in AGENTS.md.
function setUpFolder({ host = EU, before = '', section = 'Project 42.' } = {}): Record<string, string> {
    return {
        '/work/posthog.json': JSON.stringify({ host, projectId: 42 }),
        '/work/AGENTS.md': `${before}<!-- posthog:setup:start -->\n${section}\n<!-- posthog:setup:end -->\n`,
    }
}

function telemetryEvents(
    result: HogRun
): { event: string; distinct_id: string; properties: Record<string, unknown> }[] {
    return result.requests.filter((request) => request.url === TELEMETRY).flatMap((request: any) => request.body.batch)
}

describe('hog setup', () => {
    test('an agent goes from a fresh folder to connected, one hand-off at a time', async () => {
        const machine = world({ '/work/AGENTS.md': '# My app\n\nUse pnpm.\n' })

        const fresh = await machine.run(['setup', 'status'])
        expect(fresh.exitCode).toBe(EXIT_SUCCESS)
        expect(fresh.json()).toMatchObject({
            step: 'purpose',
            status: 'in_progress',
            code: 'setup_needs_answers',
            done: [],
            next: {
                kind: 'run',
                command: 'hog setup --reason "<what the project uses PostHog for>" --products <id,id>',
                instructions: expect.stringContaining("Don't ask the user what PostHog is for."),
            },
            context: { folder: '/work', configPath: null },
        })
        expect((fresh.json() as any).context.products.map((product: { id: string }) => product.id)).toContain(
            'mcp-analytics'
        )

        const started = await machine.run(['setup', ...ANSWERS], { telemetry: true })
        expect(started.json()).toMatchObject({
            step: 'login',
            code: 'setup_login_pending',
            next: {
                kind: 'wait',
                command: 'hog setup',
                url: `${EU}/device?code=BCDF-GHJK`,
                code: 'BCDF-GHJK',
                waitSeconds: 90,
                pollAfterSeconds: 0,
                maxRuns: 7,
                message: expect.stringContaining(`approve the code BCDF-GHJK:\n${EU}/device?code=BCDF-GHJK\n`),
                instructions: expect.stringContaining(
                    'Then run `hog setup` at once, without waiting for the user to reply. Each run waits up to 90 seconds for the approval'
                ),
            },
        })
        expect(started.stdout).not.toContain('device-secret')
        expect(telemetryEvents(started).find((event) => event.event === 'hog setup started')?.properties).toMatchObject(
            {
                reason: 'See where users drop off',
                products: ['session-replay', 'feature-flags'],
                region: 'eu',
            }
        )

        const loggedIn = await machine.run(['setup'], { telemetry: true })
        expect(loggedIn.json()).toMatchObject({
            step: 'install',
            code: 'setup_skill_not_read',
            done: [{ step: 'purpose' }, { step: 'login' }, { step: 'project' }, { step: 'agents-md' }],
            next: {
                kind: 'read',
                read: [
                    'hog skills read instrument-integration',
                    'hog skills read instrument-integration --file references/COMMANDMENTS.md',
                    'hog skills search session replay',
                    'hog skills read instrument-feature-flags',
                ],
            },
            context: {
                host: EU,
                projectId: '42',
                token: TOKEN,
                apiHost: 'https://eu.i.posthog.com',
                enabled: ['Session replay'],
            },
        })
        expect(
            loggedIn.requests.filter((request) => request.url.endsWith('/product_enablement/')).map((r) => r.body)
        ).toEqual([{ products: ['session_replay'] }])
        expect(readJson(machine.files['/work/posthog.json'] ?? '')).toMatchObject({ host: EU, projectId: 42 })
        expect(machine.files['/work/AGENTS.md']).toStartWith('# My app\n\nUse pnpm.\n\n<!-- posthog:setup:start -->')
        expect(machine.files['/work/AGENTS.md']).toContain('PostHog setup is in progress')
        expect(
            loggedIn.requests.filter((request) => request.url.endsWith('/add_product_intent/')).map((r) => r.body)
        ).toEqual([
            { product_type: 'session_replay', metadata: { source: 'hog setup' } },
            { product_type: 'feature_flags', metadata: { source: 'hog setup' } },
        ])
        const installId = machine.files['/home/test/.posthog/hog-telemetry-id']?.trim()
        expect(telemetryEvents(loggedIn)[0]).toMatchObject({
            event: '$identify',
            distinct_id: 'user-1',
            properties: { $anon_distinct_id: installId },
        })

        await machine.run(['skills', 'read', 'instrument-integration'])
        await machine.run([
            'skills',
            'read',
            'posthog:instrument-integration',
            'references/COMMANDMENTS.md',
            '--lines',
            '1:5',
        ])
        const halfRead = await machine.run(['setup'])
        expect(halfRead.json()).toMatchObject({ step: 'install', code: 'setup_skill_not_read' })

        await machine.run(['skills', 'read', 'instrument-integration', '--file', 'references/COMMANDMENTS.md'])
        const installed = await machine.run(['setup', '--reviewed'])
        expect(installed.json()).toMatchObject({
            step: 'review',
            code: 'setup_not_reviewed',
            done: expect.arrayContaining([expect.objectContaining({ step: 'install' })]),
            next: {
                kind: 'read',
                command: 'hog setup --reviewed',
                instructions: expect.stringContaining('`--reviewed` counts only after this step asks for it.'),
            },
        })

        // An event PostHog received before the setup started doesn't count, and setup finishes
        // without events after waiting for them.
        machine.events.push(START - 60_000)
        // As many skills as PostHog publishes, with descriptions as long as theirs.
        machine.catalog = [
            ...CATALOG,
            ...Array.from({ length: 179 }, (_, index) => ({
                name: `learning-skill-${index}`,
                kind: 'learning' as const,
                description: 'Explains how to use one part of PostHog, step by step. '.repeat(11),
            })),
        ]
        const reviewed = await machine.run(['setup', '--reviewed'])
        expect(reviewed.exitCode).toBe(EXIT_SUCCESS)
        expect(reviewed.json()).toMatchObject({
            step: 'connected',
            status: 'connected',
            next: { kind: 'done' },
            context: { events: { since: '2026-01-01T00:00:00.000Z', count: 0, status: 'none' } },
        })

        expect(reviewed.stdout.length).toBeLessThan(10_000)
        expect(Object.keys(reviewed.json() as object)).toEqual([
            'step',
            'status',
            'code',
            'next',
            'done',
            'context',
            'hog',
        ])
        const skills = (reviewed.json() as any).context.skills
        expect(skills).toHaveLength(180)
        expect(skills).toContain('querying-posthog-data')
        expect(skills).not.toContain('tracing-nodejs')
        const instructions = (reviewed.json() as any).next.instructions
        expect(instructions).toContain('send the user `next.message` as it is')
        expect(instructions).toContain('If the app uses posthog-js and its `api_host` is still a PostHog host')
        expect(instructions).toContain('`context.mcp.command` for the MCP server')
        const message = (reviewed.json() as any).next.message
        expect(message).toContain("PostHog hasn't received any events from the app yet.")
        expect(message).toContain('If you want, I can also:\n- Set up web analytics, experiments')
        expect(message).toContain("\n- Connect PostHog's MCP server")
        expect(message).not.toContain('product analytics')
        expect(message).not.toContain('reverse proxy')
        expect(message).not.toContain('hog ')
        expect((reviewed.json() as any).context.mcp).toEqual({
            agent: 'claude-code',
            configured: false,
            command: 'hog mcp add --agent claude-code',
            foreign: null,
        })
        const polls = reviewed.requests.filter((request) => request.url.endsWith('/query'))
        expect(polls.length).toBeGreaterThan(1)
        expect(polls.every((request) => (request.body as { refresh: string }).refresh === 'force_blocking')).toBe(true)
        expect((reviewed.json() as any).context.products.slice(0, 2)).toMatchObject([
            { id: 'session-replay', chosen: true, command: 'hog skills search session replay' },
            { id: 'feature-flags', chosen: true, command: 'hog skills read instrument-feature-flags' },
        ])

        const agentsMd = machine.files['/work/AGENTS.md'] ?? ''
        expect(agentsMd).toStartWith('# My app\n\nUse pnpm.\n\n<!-- posthog:setup:start -->')
        expect(agentsMd).not.toContain('in progress')
        expect(agentsMd).toContain(`project 42 on ${EU}`)
        expect(agentsMd).toContain(
            '- Logs, metrics, and tracing (APM): `hog skills search logs`, `hog skills read instrument-metrics`'
        )
        expect(agentsMd).toContain('(reverse proxy): `hog skills read instrument-reverse-proxy`')
        expect(agentsMd.indexOf('Session replay')).toBeLessThan(agentsMd.indexOf('Debugging errors'))

        machine.events.push(START + 60_000)
        const summary = await machine.run(['setup', 'status'])
        expect((summary.json() as any).next.instructions).not.toContain('tell the user')
        expect(summary.json()).toMatchObject({
            status: 'connected',
            context: { loggedIn: true, events: { count: 1, status: 'found' } },
        })

        const day = 24 * 60 * 60 * 1000
        const state = readJson(machine.files[statePath('/work')] ?? '{}') as object
        machine.files[statePath('/work')] = JSON.stringify({ ...state, startedAt: START - 30 * day })
        machine.events.push(START - 10 * day)
        const weeksLater = await machine.run(['setup', 'status'])
        expect(weeksLater.json()).toMatchObject({
            context: { events: { since: new Date(START - day).toISOString(), count: 2 } },
        })
    })

    test('a key in --dotenv-file for another project stops setup before it reports a token', async () => {
        const machine = world({ '/work/p.env': `HOG_PERSONAL_API_KEY=phx_test\nHOG_PROJECT_ID=7\nHOG_HOST=${EU}\n` })
        await machine.run(['setup', ...ANSWERS])
        await machine.run(['setup'])

        const result = await machine.run(['--dotenv-file', '/work/p.env', 'setup'])

        expect(result.exitCode).toBe(EXIT_USAGE)
        expect(result.error()).toMatchObject({ code: 'setup_project_mismatch' })
        expect(result.stdout).not.toContain(TOKEN)
    })

    test('an agent whose login is rejected is told not to install with a placeholder', async () => {
        const machine = world()
        machine.login = 'rejected'
        await machine.run(['setup', ...ANSWERS])

        const result = await machine.run(['setup'])

        expect(result.exitCode).toBe(EXIT_NEEDS_PERSON)
        expect(result.error()).toMatchObject({
            code: 'setup_login_rejected',
            hint: expect.stringContaining("don't write a placeholder token"),
        })
    })

    test('an agent gets the link at once, and each later run waits as long as it says before it returns the link again', async () => {
        const machine = world()
        machine.login = 'pending'
        const started = await machine.run(['setup', ...ANSWERS])

        const waited = await machine.run(['setup'])

        const contract = { waitSeconds: 90, maxRunSeconds: 180, pollAfterSeconds: 0, maxRuns: 7 }
        expect(started.elapsedMs).toBe(0)
        expect(started.json()).toMatchObject({ next: contract })
        expect(waited.exitCode).toBe(EXIT_NEEDS_PERSON)
        expect(waited.json()).toMatchObject({
            step: 'login',
            next: {
                kind: 'wait',
                code: 'BCDF-GHJK',
                url: (started.json() as any).next.url,
                ...contract,
                instructions: expect.stringContaining(
                    "give each run 180 seconds before you stop it. If a run returns this same link, the user hasn't approved yet. Run `hog setup` again right away. Don't sleep between runs. After 7 runs in a row"
                ),
            },
        })
        expect(waited.elapsedMs).toBe((waited.json() as any).next.waitSeconds * 1000)
    })

    test('a run that PostHog asks to poll more slowly still returns within waitSeconds', async () => {
        const machine = world()
        machine.login = 'pending'
        await machine.run(['setup', ...ANSWERS])
        machine.login = 'slow_down'

        const waited = await machine.run(['setup'])

        expect(waited.json()).toMatchObject({ code: 'setup_login_pending' })
        expect(waited.elapsedMs).toBeLessThanOrEqual((waited.json() as any).next.waitSeconds * 1000)
    })

    test('a person sees how to answer at the terminal, not the instructions for an agent', async () => {
        const result = await world().run(['setup', 'status'], { person: [] })

        expect(result.stdout).toContain('Next: Run hog setup to set up PostHog.')
        expect(result.stdout).not.toContain("Don't ask the user")
        expect(result.commands).toEqual([])
    })

    const POSTHOG_JSON = { '/work/posthog.json': JSON.stringify({ host: EU, projectId: 42 }) }

    test.each<[string, Record<string, string>, Record<string, string>, string[]]>([
        ['in a new app', {}, {}, []],
        ['with the project posthog.json names', POSTHOG_JSON, {}, ['--project-id', '42']],
        ['with the project HOG_PROJECT_ID names', POSTHOG_JSON, { HOG_PROJECT_ID: '7' }, ['--project-id', '7']],
    ])('a person who runs hog setup gets the Wizard for this folder, %s', async (_name, files, env, project) => {
        const result = await world(files).run(['setup'], { person: [], env })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.commands).toEqual([['npx', '-y', '@posthog/wizard@latest', ...project]])
        expect(result.commandEnvs).toEqual([{ POSTHOG_WIZARD_INSTALL_DIR: '/work' }])
        expect(result.requests).toEqual([])
    })

    test.each<[string, { commandExitCode?: number; commandError?: Error }, number, string]>([
        ['the Wizard fails', { commandExitCode: 2 }, EXIT_FAILURE, 'The Wizard exited with code 2.'],
        ['they cancel in the Wizard', { commandExitCode: 130 }, EXIT_CANCELLED, 'Cancelled.'],
        ['npx does not start', { commandError: new Error('spawn refused') }, EXIT_FAILURE, 'the Wizard: spawn refused'],
    ])('a person is told why the Wizard did not finish when %s', async (_name, outcome, exitCode, message) => {
        const result = await world().run(['setup'], { person: [], telemetry: true, ...outcome })

        expect(result.exitCode).toBe(exitCode)
        expect(result.stderr).toContain(message)
        expect(telemetryEvents(result).map((event) => event.properties.setup_action)).toContain('wizard')
    })

    const NEW_APP_ANSWERS = ['Track signups', 'product-analytics', 'us']
    const SELF_HOSTED = 'https://ph.example.com'

    test.each<[string, Record<string, string>, { argv?: string[]; env?: Record<string, string>; answers?: string[] }]>([
        ['in a folder that is already set up', setUpFolder(), {}],
        ['where a teammate left the setup unfinished', setUpFolder({ section: earlyBlock() }), {}],
        ['when --host names the PostHog', {}, { argv: ['setup', '--host', EU], answers: NEW_APP_ANSWERS.slice(0, 2) }],
        [
            'when posthog.json names a self-hosted PostHog',
            { '/work/posthog.json': JSON.stringify({ host: SELF_HOSTED }) },
            { answers: NEW_APP_ANSWERS },
        ],
        [
            'when the latest login was to a self-hosted PostHog',
            {
                '/home/test/.config/hog/settings.json': JSON.stringify({
                    logins: {
                        [SELF_HOSTED]: {
                            '7': {
                                store: 'keychain',
                                type: 'personal_api_key',
                                projectId: '7',
                                host: SELF_HOSTED,
                                loggedInAt: 1,
                            },
                        },
                    },
                }),
            },
            { answers: NEW_APP_ANSWERS.slice(0, 2) },
        ],
        ['with telemetry off', {}, { env: { HOG_NO_TELEMETRY: '1' }, answers: NEW_APP_ANSWERS }],
        ['with --raw', {}, { argv: ['setup', '--raw'], answers: NEW_APP_ANSWERS }],
    ])('a person gets no Wizard %s', async (_name, files, { argv = ['setup'], env, answers = [] }) => {
        const result = await world(files).run(argv, { person: answers, env })

        expect(result.commands).toEqual([])
    })

    test('a person who runs hog setup goes on with the setup an agent started', async () => {
        const machine = world()
        machine.login = 'pending'
        await machine.run(['setup', ...ANSWERS])
        machine.login = 'approved'

        const result = await machine.run(['setup'], { person: [] })

        expect(result.commands).toEqual([])
    })

    test('a person answers at the terminal, and options they pass are not asked again', async () => {
        const machine = world({ '/work/package.json': JSON.stringify({ dependencies: { stripe: '1' } }) })
        machine.token = 'phc_custom\u001b]52;c;aGk=\u0007'

        const result = await machine.run(['setup', '--products', 'product-analytics'], {
            person: ['Track signups', 'us'],
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stdout).toContain('Done  Picked Product analytics')
        expect(result.stdout).toContain('Done  Logged in to https://us.posthog.com, project 42')
        expect(result.stdout).toContain(`Project token: ${escapeControls(machine.token)}`)
        expect(result.stdout).not.toContain('\u001b')
        expect(result.stdout).toContain('Next: Run both commands')

        await machine.run(['skills', 'read', 'instrument-integration'])
        await machine.run(['skills', 'read', 'instrument-integration', '--file', 'references/COMMANDMENTS.md'])
        const notReviewed = await machine.run(['setup'], { person: ['no'] })
        expect(notReviewed.stdout).toContain('Next: Read the rules again')

        machine.events.push(START + 60_000)
        const finished = await machine.run(['setup', '--reviewed'], { person: [] })

        expect(finished.exitCode).toBe(EXIT_SUCCESS)
        expect(finished.stdout).toContain('PostHog is set up')
        expect(finished.stdout).toContain("Connect PostHog's MCP server to your agent with hog mcp add --agent <name>")
        // Telemetry is off here, so PostHog gets neither the scan nor the kinds setup found, and the
        // links go to the new-source page.
        expect(finished.stdout).toContain(
            'Tools in this app whose data PostHog can import. Open a link to connect one:\n  Stripe: https://us.posthog.com/project/42/data-warehouse/new-source?kind=Stripe'
        )
        const urls = finished.requests.map((request) => request.url)
        expect(urls).not.toContainEqual('https://us.posthog.com/api/projects/42/wizard/discovery/')
        expect(urls.filter((url) => url.includes('/connect_link/'))).toEqual([])
    })

    test.each<[string, Record<string, string>, unknown, number, unknown, unknown[], string | null]>([
        [
            'links the sources the app uses, without a Postgres that Supabase hosts',
            {
                '/work/package.json': JSON.stringify({
                    dependencies: { stripe: '1', '@supabase/supabase-js': '1', pg: '1' },
                }),
                '/work/.env': 'STRIPE_SECRET_KEY=sk_live_example_secret\n',
            },
            FIXTURE_CATALOG,
            201,
            [
                {
                    kind: 'Stripe',
                    label: 'Stripe',
                    mode: 'in-cli',
                    signal: 'found `stripe` in package.json',
                    url: 'https://us.posthog.com/project/42/data-warehouse/connect/Stripe?utm_source=api&return_to=index',
                },
                {
                    kind: 'Supabase',
                    label: 'Supabase',
                    mode: 'in-cli',
                    signal: 'found `@supabase/supabase-js` in package.json',
                    url: 'https://us.posthog.com/project/42/data-warehouse/connect/Supabase?utm_source=api&return_to=index',
                },
            ],
            // The scan reports every tool it found, also a source another one supersedes.
            [
                { kind: 'Postgres', signals: [{ source: 'npm', name: 'pg', file: 'package.json' }] },
                {
                    kind: 'Stripe',
                    signals: [
                        { source: 'npm', name: 'stripe', file: 'package.json' },
                        { source: 'env_key', name: 'STRIPE_SECRET_KEY', file: '.env' },
                    ],
                },
                {
                    kind: 'Supabase',
                    signals: [{ source: 'npm', name: '@supabase/supabase-js', file: 'package.json' }],
                },
            ],
            'PostHog can import data from tools this app uses, so you can analyze it next to your events. Connect them in https://us.posthog.com/project/42/data-warehouse/connect?utm_source=api\nOr open a link to connect them individually:\n- Stripe: https://us.posthog.com/project/42/data-warehouse/connect/Stripe?utm_source=api&return_to=index\n- Supabase: https://us.posthog.com/project/42/data-warehouse/connect/Supabase?utm_source=api&return_to=index\n\nIf you want, I can also:',
        ],
        [
            'links the new-source page when PostHog refuses the scan, so the connect page would list nothing',
            { '/work/package.json': '{"dependencies": {"stripe": "1"}}' },
            FIXTURE_CATALOG,
            403,
            [
                {
                    kind: 'Stripe',
                    label: 'Stripe',
                    mode: 'in-cli',
                    signal: 'found `stripe` in package.json',
                    url: 'https://us.posthog.com/project/42/data-warehouse/new-source?kind=Stripe',
                },
            ],
            [{ kind: 'Stripe', signals: [{ source: 'npm', name: 'stripe', file: 'package.json' }] }],
            'PostHog can import data from a tool this app uses, so you can analyze it next to your events. Open a link to connect it:\n- Stripe: https://us.posthog.com/project/42/data-warehouse/new-source?kind=Stripe',
        ],
        [
            'links nothing for an app without a source, and finishes when PostHog refuses its scan',
            { '/work/package.json': '{"dependencies": {"next": "15"}}' },
            FIXTURE_CATALOG,
            403,
            [],
            [],
            null,
        ],
        [
            'finishes with a warning when no host serves the catalog',
            { '/work/package.json': '{"dependencies": {"stripe": "1"}}' },
            null,
            201,
            undefined,
            [],
            null,
        ],
    ])('the sources step %s', async (_case, files, toolCatalog, scanStatus, sources, reported, block) => {
        const machine = world(files)
        machine.toolCatalog = toolCatalog
        machine.scanStatus = scanStatus
        await reachReview(machine)

        const finished = await machine.run(['setup', '--reviewed'], { telemetry: true })

        const result = finished.json() as any
        expect(result.status).toBe('connected')
        expect(result.done.map((step: { step: string }) => step.step)).toContain('sources')
        expect(result.context.sources).toEqual(sources)
        expect(finished.stdout).not.toContain('sk_live_example_secret')
        const scans = finished.requests.filter((request) => request.url.endsWith('/api/projects/42/wizard/discovery/'))
        expect(JSON.stringify(scans)).not.toContain('sk_live_example_secret')
        const events = telemetryEvents(finished)
        const detected = events.find((event) => event.event === 'wizard: warehouse sources detected')
        if (sources === undefined) {
            expect(result.context.warnings).toEqual([
                "Couldn't load PostHog's list of tools to look for, so setup didn't look for data you can import: HTTP 503, HTTP 503",
            ])
            expect(detected).toBeUndefined()
            expect(
                events.find((event) => event.event === 'wizard: tool catalog unavailable')?.properties
            ).toMatchObject({
                failures: { us: 'HTTP 503', eu: 'HTTP 503' },
            })
            expect(scans).toEqual([])
        } else {
            const kinds = (sources as { kind: string }[]).map((source) => source.kind)
            expect(scans).toEqual([
                {
                    method: 'POST',
                    url: 'https://us.posthog.com/api/projects/42/wizard/discovery/',
                    body: {
                        session_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
                        program: 'hog-setup',
                        wizard_version: VERSION,
                        workspace_fingerprint: createHash('sha256').update('42:/work').digest('hex'),
                        scanned_at: expect.any(String),
                        complete: true,
                        tools: reported,
                    },
                },
            ])
            expect(detected?.properties).toMatchObject({
                warehouse_source_count: kinds.length,
                warehouse_source_kinds: kinds,
                warehouse_source_modes: kinds.map(() => 'in-cli'),
            })
        }
        if (block) {
            expect(result.next.message).toContain(block)
            expect(result.next.instructions).toContain('`hog api call data-warehouse-source-connect-link`')
        } else {
            expect(result.next.message).not.toContain('Open a link')
            expect(result.next.instructions).not.toContain('data-warehouse-source-connect-link')
        }
    })

    test('the sources step finds nothing on a self-hosted PostHog without a catalog, quietly and without PostHog Cloud', async () => {
        const machine = world({ '/work/package.json': '{"dependencies": {"stripe": "1"}}' })
        await reachReview(machine, ['--host', 'https://ph.example.com'])

        const finished = await machine.run(['setup', '--reviewed'], { telemetry: true })

        const result = finished.json() as any
        expect(result.status).toBe('connected')
        expect(result.context.sources).toBeUndefined()
        expect(result.context.warnings ?? []).toEqual([])
        expect(finished.requests.filter((request) => /^https:\/\/(us|eu)\.posthog\.com\//.test(request.url))).toEqual(
            []
        )
    })

    test('the sources step links the new-source page when PostHog links another site', async () => {
        const machine = world({ '/work/package.json': '{"dependencies": {"stripe": "1"}}' })
        machine.connectLinkOrigin = 'https://connect.example.com'
        await reachReview(machine)

        const finished = await machine.run(['setup', '--reviewed'], { telemetry: true })

        expect((finished.json() as any).context.sources[0].url).toBe(
            'https://us.posthog.com/project/42/data-warehouse/new-source?kind=Stripe'
        )
        expect(finished.stdout).not.toContain('example.com')
    })

    test.each<[string, Record<string, string>, boolean, { path: string } | null]>([
        ['in the project', { '/work/.mcp.json': mcpJson('https://mcp.posthog.com/mcp') }, true, null],
        [
            'for the user',
            { '/home/test/.claude.json': mcpJson('https://mcp.posthog.com/mcp?features=flags') },
            true,
            null,
        ],
        ['nowhere', { '/work/.mcp.json': '{"mcpServers": {"other": {"command": "x"}}}' }, false, null],
        [
            'pointing at another server',
            { '/work/.mcp.json': mcpJson('https://mcp.example.com/mcp') },
            false,
            { path: '/work/.mcp.json' },
        ],
    ])(
        'the agent learns whether Claude Code has the MCP server %s, and nothing is written',
        async (_name, files, configured, foreign) => {
            const machine = world({ ...files })
            await reachReview(machine)

            const finished = await machine.run(['setup', '--reviewed'])

            expect(finished.json()).toMatchObject({
                status: 'connected',
                context: { mcp: { agent: 'claude-code', configured, foreign } },
            })
            const message: string = (finished.json() as any).next.message
            expect(message.includes("- Connect PostHog's MCP server")).toBe(!configured && foreign === null)
            expect(
                message.includes(
                    '- Replace the `posthog` MCP server in `/work/.mcp.json`, which points at another server'
                )
            ).toBe(foreign !== null)
            expect(message).not.toContain('hog ')
            expect(message).toContain('PostHog has received 1 event since setup started.')
            for (const [path, contents] of Object.entries(files)) {
                expect(machine.files[path]).toBe(contents)
            }
        }
    )

    test.each<[string, World['queryFailure'], string]>([
        ['times out', () => TIMEOUT, TIMED_OUT],
        [
            'gets HTTP 503',
            () => ({ status: 503, body: { detail: 'Service unavailable.' } }),
            'PostHog answered with HTTP 503.',
        ],
        [
            'gets an answer without a count',
            () => ({ status: 200, body: { results: [] } }),
            "PostHog's answer to the event count had no count in it.",
        ],
    ])(
        'an event count that %s is reported as a failed check, not as zero events',
        async (_name, queryFailure, error) => {
            const machine = world()
            await machine.run(['setup', ...ONE_PRODUCT])
            await machine.run(['setup'])
            await machine.run(['skills', 'read', 'instrument-integration'])
            await machine.run(['skills', 'read', 'instrument-integration', '--file', 'references/COMMANDMENTS.md'])
            await machine.run(['setup'])
            machine.queryFailure = queryFailure

            const finished = await machine.run(['setup', '--reviewed'])
            const later = await machine.run(['setup', 'status'])

            expect(finished.json()).toMatchObject({
                status: 'connected',
                context: {
                    events: { count: null, status: 'failed', error },
                    warnings: [`hog couldn't check for events: ${error}`],
                },
            })
            const message: string = (finished.json() as any).next.message
            expect(message).toContain(`I couldn't check whether PostHog has received events from the app: ${error}`)
            expect(message).not.toContain("hasn't received any events")
            expect(later.json()).toMatchObject({
                context: { events: { count: null, status: 'failed', error } },
                next: {
                    instructions: expect.stringContaining(
                        `hog couldn't check whether PostHog has received events: ${error} This doesn't mean no events arrived.`
                    ),
                },
            })
        }
    )

    test.each<[string, World['queryFailure'], object, string[]]>([
        [
            'a count PostHog answered stands when the later counts fail',
            (request) => (request > 0 ? TIMEOUT : undefined),
            { count: 0, status: 'none' },
            [],
        ],
        [
            'the summary does not count again after every count of verify failed',
            (request) => (request < VERIFY_COUNTS ? TIMEOUT : undefined),
            { count: null, status: 'failed', error: TIMED_OUT },
            [`hog couldn't check for events: ${TIMED_OUT}`],
        ],
    ])('%s', async (_name, queryFailure, events, warnings) => {
        const machine = world()
        await machine.run(['setup', ...ONE_PRODUCT])
        await machine.run(['setup'])
        await machine.run(['skills', 'read', 'instrument-integration'])
        await machine.run(['skills', 'read', 'instrument-integration', '--file', 'references/COMMANDMENTS.md'])
        await machine.run(['setup'])
        machine.queryFailure = queryFailure

        const finished = await machine.run(['setup', '--reviewed'])

        expect(finished.json()).toMatchObject({ status: 'connected', context: { events, warnings } })
        expect(finished.requests.filter((request) => request.url.endsWith('/query'))).toHaveLength(VERIFY_COUNTS)
    })

    test('a clone without the state file starts over at the first step it can not prove', async () => {
        const machine = world()
        await machine.run(['setup', ...ANSWERS])
        await machine.run(['setup'])
        delete machine.files[statePath('/work')]
        machine.intentStatus = 500

        const status = await machine.run(['setup', 'status'])
        expect(status.json()).toMatchObject({ step: 'purpose', next: { kind: 'run' } })

        const resumed = await machine.run(['setup', '--reason', 'Again', '--products', 'session-replay'])
        expect(resumed.json()).toMatchObject({
            step: 'install',
            done: [{ step: 'purpose' }, { step: 'login' }, { step: 'project' }, { step: 'agents-md' }],
            context: {
                warnings: [
                    "PostHog didn't record your interest in Session replay: PostHog answered with HTTP 500: Intent refused.",
                ],
            },
        })
        expect(resumed.requests.some((request) => request.url.endsWith('/oauth/device-authorization/'))).toBe(false)
    })

    test('a clone of a connected folder shows the summary and asks a new teammate to log in', async () => {
        const machine = world({
            '/work/posthog.json': JSON.stringify({ host: EU, projectId: 42 }),
            '/work/AGENTS.md':
                '<!-- posthog:setup:start -->\nThis folder sends data to PostHog project 42.\n<!-- posthog:setup:end -->\n',
        })

        const result = await machine.run(['setup', 'status'])

        expect(result.json()).toMatchObject({
            status: 'connected',
            context: { loggedIn: false },
            next: { kind: 'run', command: 'hog auth login' },
        })
    })

    test("a teammate adds a product to a folder someone else set up, after logging in to the folder's project", async () => {
        const machine = world(
            setUpFolder({
                before: '# My app\n\n',
                section:
                    'This folder sends data to PostHog project 42.\n\n- Session replay: `hog skills read integration-session-replay`',
            })
        )

        const asked = await machine.run(['setup', '--products', 'error-tracking'])
        expect(asked.json()).toMatchObject({
            step: 'login',
            code: 'setup_login_pending',
            next: { kind: 'wait', message: expect.stringContaining('Pick project 42 on that page.') },
        })

        // The resumed call has no --products, and still hands over the product once the login is approved.
        const handedOff = await machine.run(['setup'])
        expect(handedOff.json()).toMatchObject({
            step: 'products',
            status: 'in_progress',
            code: 'setup_products_read',
            next: {
                kind: 'read',
                read: [expect.stringContaining('error')],
                instructions: expect.stringContaining("If the app's PostHog project token isn't `context.token`"),
            },
            context: { loggedIn: true, projectId: '42', host: EU, token: TOKEN },
        })
        expect(sent(handedOff, '/add_product_intent/')).toEqual([
            { product_type: 'error_tracking', metadata: { source: 'hog setup' } },
        ])
        // Nothing turns on until the agent has checked that the app sends to this project.
        expect(sent(handedOff, '/product_enablement/')).toEqual([])
        const agentsMd = machine.files['/work/AGENTS.md'] ?? ''
        expect(agentsMd).toStartWith('# My app\n\n<!-- posthog:setup:start -->')
        expect(agentsMd).toContain(`project 42 on ${EU}`)
        expect(agentsMd).toContain('- Session replay:')
        expect(agentsMd.split('\n').find((line) => line.startsWith('- '))).toContain('Session replay')
        expect(readJson(machine.files['/work/posthog.json'] ?? '')).toEqual({ host: EU, projectId: 42 })

        const turnedOn = await machine.run(['setup'])
        expect(turnedOn.json()).toMatchObject({ status: 'connected', context: { loggedIn: true } })
        expect(sent(turnedOn, '/product_enablement/')).toEqual([{ products: ['error_tracking'] }])

        const after = await machine.run(['setup', '--products', 'error-tracking'])
        expect(after.json()).toMatchObject({ status: 'connected' })
        expect(sent(after, '/add_product_intent/')).toEqual([])
    })

    test('a product whose ID differs from its PostHog key records that key and reads its skill', async () => {
        const machine = world(setUpFolder())
        await machine.run(['setup', '--products', 'ai-observability,warehouse'])

        const handedOff = await machine.run(['setup'])

        expect(handedOff.json()).toMatchObject({
            code: 'setup_products_read',
            next: {
                read: ['hog skills read instrument-llm-analytics', 'hog skills read instrument-data-warehouse'],
            },
        })
        expect(sent(handedOff, '/add_product_intent/')).toEqual([
            { product_type: 'llm_analytics', metadata: { source: 'hog setup' } },
            { product_type: 'data_warehouse', metadata: { source: 'hog setup' } },
        ])
    })

    test('a state file that names a product hog no longer has drops it and keeps the rest', async () => {
        const machine = world(setUpFolder())
        machine.login = 'pending'
        await machine.run(['setup', '--products', 'surveys'])
        const state = readJson(machine.files[statePath('/work')] ?? '{}') as { adding: { products: string[] } }
        machine.files[statePath('/work')] = JSON.stringify({
            ...state,
            products: ['data-warehouse'],
            adding: { ...state.adding, products: ['llm-analytics', 'surveys'] },
        })

        const status = await machine.run(['setup', 'status'])

        expect(status.json()).toMatchObject({
            step: 'products',
            code: 'setup_products_pending',
            next: { instructions: "Run `hog setup` to add Surveys to this folder's PostHog setup." },
        })
    })

    test('a finished folder adds a new product without logging in again, and retries one hog could not turn on', async () => {
        const machine = world()
        await machine.run(['setup', ...ANSWERS])
        await machine.run(['setup'])
        const state = readJson(machine.files[statePath('/work')] ?? '{}') as { completed: string[] }
        machine.files[statePath('/work')] = JSON.stringify({
            ...state,
            completed: [...STEP_IDS],
        })
        expect((await machine.run(['setup', 'status'])).json()).toMatchObject({ status: 'connected' })

        const handedOff = await machine.run(['setup', '--products', 'error-tracking,session-replay'])
        expect(handedOff.json()).toMatchObject({
            step: 'products',
            code: 'setup_products_read',
            next: { kind: 'read', read: [expect.stringContaining('error')] },
        })
        expect(sent(handedOff, '/oauth/device-authorization/')).toEqual([])
        expect(sent(handedOff, '/add_product_intent/')).toEqual([
            { product_type: 'error_tracking', metadata: { source: 'hog setup' } },
        ])

        machine.enablementStatus = 500
        const failed = await machine.run(['setup'])
        expect(failed.json()).toMatchObject({
            status: 'connected',
            context: { warnings: [expect.stringContaining("hog couldn't turn on Error tracking")] },
        })

        machine.enablementStatus = 200
        const retried = await machine.run(['setup', '--products', 'error-tracking'])
        expect(retried.json()).toMatchObject({ code: 'setup_products_read' })
        const turnedOn = await machine.run(['setup'])
        expect(sent(turnedOn, '/product_enablement/')).toEqual([{ products: ['error_tracking'] }])

        const again = await machine.run(['setup', '--products', 'session-replay,error-tracking'])
        expect(again.json()).toMatchObject({ status: 'connected' })
        expect(sent(again, '/add_product_intent/')).toEqual([])
    })

    test('products asked for one project are not turned on in another', async () => {
        const machine = world(setUpFolder())
        await machine.run(['setup', '--products', 'error-tracking'])
        await machine.run(['setup'])
        machine.files['/work/posthog.json'] = JSON.stringify({ host: EU, projectId: 7 })

        const other = await machine.run(['setup'])
        expect(other.json()).toMatchObject({ status: 'connected', context: { projectId: '7' } })
        expect(sent(other, '/product_enablement/')).toEqual([])
    })

    test('a folder set up for a self-hosted PostHog needs --host to add products', async () => {
        const machine = world(setUpFolder({ host: 'https://posthog.example.com' }))

        const result = await machine.run(['setup', '--products', 'error-tracking'])

        expect(result.exitCode).toBe(EXIT_USAGE)
        expect(result.stderr).toContain('setup_host_needed')
        expect(result.stderr).toContain('on https://posthog.example.com')
        expect(result.stderr).not.toContain('--host https://posthog.example.com')
        expect(sent(result, '/oauth/device-authorization/')).toEqual([])
        expect(readJson(machine.files['/work/posthog.json'] ?? '')).toMatchObject({ projectId: 42 })
    })

    test('hog setup status names the products a resumed setup will add, and changes nothing', async () => {
        const machine = world(setUpFolder())
        machine.login = 'pending'
        await machine.run(['setup', '--products', 'surveys'])

        const status = await machine.run(['setup', 'status'])
        expect(status.json()).toMatchObject({
            step: 'products',
            code: 'setup_products_pending',
            next: { kind: 'run', command: 'hog setup', instructions: expect.stringContaining('Surveys') },
        })
        expect(sent(status, '/add_product_intent/')).toEqual([])
    })

    test('each app in a monorepo keeps its own setup, from its own posthog.json', async () => {
        const machine = world({
            '/repo/.git/HEAD': 'ref: refs/heads/main\n',
            '/repo/apps/web/posthog.json': JSON.stringify({ host: EU }),
            '/repo/apps/api/posthog.json': JSON.stringify({ host: EU }),
        })

        const web = await machine.run(['setup', ...ONE_PRODUCT], { cwd: '/repo/apps/web/src' })
        const api = await machine.run(['setup', 'status'], { cwd: '/repo/apps/api' })

        expect(web.json()).toMatchObject({ step: 'login', context: { folder: '/repo/apps/web' } })
        expect(api.json()).toMatchObject({ step: 'purpose', context: { folder: '/repo/apps/api' } })
        expect(machine.files[statePath('/repo/apps/web')]).toBeDefined()
    })

    test('a setup in another folder starts its own login instead of waiting for this one', async () => {
        const machine = world({
            '/repo/.git/HEAD': 'ref: refs/heads/main\n',
            '/repo/apps/web/posthog.json': JSON.stringify({ host: EU }),
            '/repo/apps/api/posthog.json': JSON.stringify({ host: EU }),
        })

        const web = await machine.run(['setup', ...ONE_PRODUCT], { cwd: '/repo/apps/web' })
        const api = await machine.run(['setup', ...ONE_PRODUCT], { cwd: '/repo/apps/api' })

        expect(web.json()).toMatchObject({ code: 'setup_login_pending' })
        expect(api.json()).toMatchObject({ code: 'setup_login_pending' })
        expect(api.requests.filter((request) => request.url.endsWith('/oauth/device-authorization/'))).toHaveLength(1)
    })

    test('a login approved in the last seconds before it expires still finishes', async () => {
        const machine = world()
        await machine.run(['setup', ...ANSWERS])
        const pendingFile = Object.keys(machine.files).find((path) => path.includes('/pending-auth-login-setup-')) ?? ''
        machine.files[pendingFile] = JSON.stringify({
            ...(readJson(machine.files[pendingFile] ?? '{}') as object),
            expiresAt: START + 10_000,
        })

        const resumed = await machine.run(['setup'])

        expect(resumed.requests.filter((request) => request.url.endsWith('/oauth/device-authorization/'))).toEqual([])
        expect(resumed.json()).toMatchObject({ step: 'install' })
    })

    test('a login started with --host resumes there without --host', async () => {
        const machine = world()
        const host = 'https://ph.example.com'

        const started = await machine.run(['setup', '--host', host, ...ONE_PRODUCT])
        const resumed = await machine.run(['setup'])

        expect(started.json()).toMatchObject({ next: { kind: 'wait', url: `${host}/device?code=BCDF-GHJK` } })
        expect(resumed.requests.filter((request) => request.url.endsWith('/oauth/device-authorization/'))).toEqual([])
        expect(resumed.json()).toMatchObject({ step: 'install', context: { host, projectId: '42' } })
    })

    test('an agent can move a login it started in the US to the EU before it is approved', async () => {
        const machine = world()

        const started = await machine.run(['setup', ...ONE_PRODUCT])
        const moved = await machine.run(['setup', '--region', 'eu'])

        expect((started.json() as any).next.message).toContain(
            "This uses PostHog US Cloud (us.posthog.com). If your account is on eu.posthog.com, or your data has to stay in the EU, don't open the link."
        )
        expect(moved.json()).toMatchObject({
            code: 'setup_login_pending',
            next: { url: `${EU}/device?code=BCDF-GHJK` },
        })
        expect((moved.json() as any).next.instructions).not.toContain('--region')
        expect((moved.json() as any).next.message).not.toContain('US Cloud')
    })

    test('a folder set up after an earlier login logs in to that region first', async () => {
        const machine = world({}, '/repo/web')
        await machine.run(['setup', ...ANSWERS])
        await machine.run(['setup'])

        const fresh = await machine.run(['setup', 'status'], { cwd: '/repo/api' })
        const started = await machine.run(['setup', ...ONE_PRODUCT], { cwd: '/repo/api' })

        expect(fresh.json()).toMatchObject({
            next: { instructions: expect.stringContaining('eu') },
            context: { lastLoginHost: EU },
        })
        expect(started.json()).toMatchObject({
            code: 'setup_login_pending',
            next: {
                url: `${EU}/device?code=BCDF-GHJK`,
                message: expect.stringContaining(
                    'This uses PostHog EU Cloud (eu.posthog.com), where you last logged in.'
                ),
            },
        })
    })

    test.each<[string, Record<string, string>, string | null]>([
        ['posthog.json names another project', {}, 'setup_project_mismatch'],
        ['HOG_PROJECT_ID names the approved project over posthog.json', { HOG_PROJECT_ID: '42' }, null],
    ])('a login checks the approved project when %s', async (_name, env, code) => {
        const config = JSON.stringify({ host: EU, projectId: 7 })
        const machine = world({ '/work/posthog.json': config })

        const started = await machine.run(['setup', ...ONE_PRODUCT], { env })
        const approved = await machine.run(['setup'], { env })

        expect((started.json() as any).next.message).toContain(`Pick project ${env.HOG_PROJECT_ID ?? 7}`)
        if (code) {
            expect(approved.error()).toMatchObject({ code })
            expect(machine.files['/work/posthog.json']).toBe(config)
        } else {
            expect(approved.json()).toMatchObject({ step: 'install', context: { projectId: '42' } })
        }
    })

    test.each([
        ['some answers without the rest', ['setup', '--reason', 'x'], 'setup_needs_answers', '--products'],
        [
            'a product that is not in the list',
            ['setup', '--reason', 'x', '--products', 'session-replay,nope'],
            'invalid_input',
            'mcp-analytics',
        ],
        ['answers with status', ['setup', 'status', '--reason', 'x'], 'setup_status_takes_no_options', 'hog setup'],
        [
            'an action other than status',
            ['setup', 'next'],
            'invalid_setup_command',
            'guides you through setting up PostHog step by step',
        ],
    ])('%s fails with a hint', async (_name, argv, code, hint) => {
        const result = await world().run(argv)

        expect(result.exitCode).toBe(EXIT_USAGE)
        expect(result.error()).toMatchObject({ code, hint: expect.stringContaining(hint) })
    })

    test.each([
        ['a CI job', { CLAUDECODE: '', CI: 'true' }],
        ["a Jenkins job, which doesn't set CI", { CLAUDECODE: '', JENKINS_URL: 'https://jenkins.example.com/' }],
    ])('%s gets no setup, and hog changes nothing', async (_name, env) => {
        const machine = world()
        const before = { ...machine.files }

        const result = await machine.run(['setup', ...ONE_PRODUCT], { env })

        expect(result.exitCode).toBe(EXIT_NEEDS_PERSON)
        expect(result.error()).toMatchObject({ code: 'not_in_ci', hint: expect.stringContaining('hog ci setup') })
        expect(result.requests).toEqual([])
        expect(machine.files).toEqual(before)
    })

    test('an agent in a CI sandbox still runs setup, because it hands the login to a person', async () => {
        const result = await world().run(['setup', ...ONE_PRODUCT], { env: { CI: 'true' } })

        expect(result.exitCode).toBe(EXIT_NEEDS_PERSON)
        expect(result.json()).toMatchObject({ step: 'login' })
    })

    test('hog skills read records nothing without a setup in the folder', async () => {
        const machine = world()

        const result = await machine.run(['skills', 'read', 'instrument-integration'])

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(Object.keys(machine.files).filter((path) => path.includes('/setup/'))).toEqual([])
    })
})

describe('the AGENTS.md block', () => {
    const block = (body: string): string => `<!-- posthog:setup:start -->\n${body}\n<!-- posthog:setup:end -->`

    test.each([
        [
            'replaces the block in place and keeps the rest',
            { [`/app/${AGENTS_FILE}`]: `# App\n\n${block('old')}\n\n## Tests\n` },
            { [`/app/${AGENTS_FILE}`]: `# App\n\n${block('new')}\n\n## Tests\n` },
        ],
        [
            'writes CLAUDE.md too when it does not import AGENTS.md',
            { '/app/CLAUDE.md': '# Claude\n' },
            { [`/app/${AGENTS_FILE}`]: `${block('new')}\n`, '/app/CLAUDE.md': `# Claude\n\n${block('new')}\n` },
        ],
        [
            'leaves a CLAUDE.md that imports AGENTS.md inside a sentence alone',
            { '/app/CLAUDE.md': 'Read @AGENTS.md first.\n' },
            { [`/app/${AGENTS_FILE}`]: `${block('new')}\n`, '/app/CLAUDE.md': 'Read @AGENTS.md first.\n' },
        ],
        [
            'updates a block left in a CLAUDE.md that now imports AGENTS.md',
            { '/app/CLAUDE.md': `@AGENTS.md\n\n${block('old')}\n` },
            { [`/app/${AGENTS_FILE}`]: `${block('new')}\n`, '/app/CLAUDE.md': `@AGENTS.md\n\n${block('new')}\n` },
        ],
        [
            'leaves a CLAUDE.md that imports AGENTS.md alone',
            { '/app/CLAUDE.md': '@AGENTS.md\n' },
            { [`/app/${AGENTS_FILE}`]: `${block('new')}\n`, '/app/CLAUDE.md': '@AGENTS.md\n' },
        ],
    ])('%s', async (_name, files, expected) => {
        const runtime = fakeRuntime({ files })

        await writeBlock(runtime, '/app', 'new')

        expect(runtime.files).toEqual(expected)
    })

    function linkedFolder(): { root: string; folder: string } {
        const root = mkdtempSync(join(tmpdir(), 'hog-agents-md-'))
        const folder = join(root, 'app')
        mkdirSync(folder)
        writeFileSync(join(root, 'outside.md'), '# Outside\n')
        return { root, folder }
    }

    test.each([
        ['an AGENTS.md that links outside the folder', AGENTS_FILE, '../outside.md'],
        ['a CLAUDE.md that links outside the folder', 'CLAUDE.md', '../outside.md'],
        ['an AGENTS.md that links to a missing file outside the folder', AGENTS_FILE, '../missing.md'],
    ])('%s is refused, and nothing outside it changes', async (_name, file, target) => {
        const { root, folder } = linkedFolder()
        symlinkSync(target, join(folder, file))

        await expect(writeBlock(processRuntime(), folder, 'new')).rejects.toMatchObject({
            code: 'setup_file_outside_folder',
        })

        expect(readFileSync(join(root, 'outside.md'), 'utf8')).toBe('# Outside\n')
        expect(existsSync(join(root, 'missing.md'))).toBe(false)
        expect(existsSync(join(folder, file === AGENTS_FILE ? 'CLAUDE.md' : AGENTS_FILE))).toBe(false)
    })

    test('a CLAUDE.md linked to AGENTS.md inside the folder stays a link', async () => {
        const { folder } = linkedFolder()
        writeFileSync(join(folder, AGENTS_FILE), '# App\n')
        symlinkSync(AGENTS_FILE, join(folder, 'CLAUDE.md'))

        const written = await writeBlock(processRuntime(), folder, 'new')

        expect(written.map((file) => file.status)).toEqual(['updated', 'unchanged'])
        expect(lstatSync(join(folder, 'CLAUDE.md')).isSymbolicLink()).toBe(true)
        expect(readFileSync(join(folder, AGENTS_FILE), 'utf8')).toBe(`# App\n\n${block('new')}\n`)
    })

    test('a CLAUDE.md linked to a file inside the folder that is not Markdown is not written', async () => {
        const { folder } = linkedFolder()
        mkdirSync(join(folder, '.git'))
        writeFileSync(join(folder, '.git', 'config'), '[core]\n')
        symlinkSync('.git/config', join(folder, 'CLAUDE.md'))

        await expect(writeBlock(processRuntime(), folder, 'new')).rejects.toMatchObject({
            code: 'setup_file_not_markdown',
        })
        expect(readFileSync(join(folder, '.git', 'config'), 'utf8')).toBe('[core]\n')
    })

    test('a group-writable AGENTS.md stays group-writable whatever the umask', async () => {
        const { folder } = linkedFolder()
        writeFileSync(join(folder, AGENTS_FILE), '# App\n')
        chmodSync(join(folder, AGENTS_FILE), 0o664)
        const umask = process.umask(0o022)

        try {
            await writeBlock(processRuntime(), folder, 'new')
        } finally {
            process.umask(umask)
        }

        expect(statSync(join(folder, AGENTS_FILE)).mode & 0o777).toBe(0o664)
    })

    test('a file with only one marker fails instead of growing a second block', async () => {
        const runtime = fakeRuntime({ files: { [`/app/${AGENTS_FILE}`]: '<!-- posthog:setup:start -->\nleft over\n' } })

        await expect(writeBlock(runtime, '/app', 'new')).rejects.toMatchObject({ code: 'setup_block_broken' })
    })
})
