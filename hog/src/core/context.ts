import type { ApiToolLibrary, SkillsLibrary } from '@posthog/mcp/src/cli/library-types'

import { PostHogApi } from '@/posthog/api'
import { resolveCatalog, type ResolvedCatalog } from '@/posthog/api-catalog'
import {
    findCredentials,
    loginQuery,
    posthogPath,
    renewCredentials,
    resolveCredentials,
    workloadExchangeHost,
    type CredentialOptions,
    type Credentials,
} from '@/posthog/credentials'
import { FeatureFlags, type FlagsLogin } from '@/posthog/feature-flags'
import { cloudRegion, REGIONS, type Host } from '@/posthog/host'
import { parseProjectId } from '@/posthog/ids'
import { KeySession } from '@/posthog/key-session'
import { chooseLogin, type LoginQuery } from '@/posthog/login/choose'
import { canStepUp } from '@/posthog/scope-challenge'
import { fallbackHost, readSettings } from '@/posthog/settings'

import { type Mode, personAtTerminal } from './agent'
import type { CommandTree } from './command'
import { loadConfig, type LoadedConfig } from './config'
import { tlsVerificationOff, type GlobalOptions } from './globals'
import type { Prompts } from './prompts'
import type { Runtime } from './runtime'
import { SKILL_COMMANDS } from './skill-commands'
import { Telemetry } from './telemetry'

// Settings that fail the command once it needs credentials, such as an invalid HOG_PROJECT_ID, count as missing here.
function orUndefined<T>(read: () => T): T | undefined {
    try {
        return read()
    } catch {
        return undefined
    }
}

// What a command's `run` gets besides its own arguments and options. It has no output on
// purpose: `run` returns data, and the command's `human` and `agent` views print it.
const TOOL_CALL_EVENT = '$mcp_tool_call'
const WORKSPACE_PROPERTIES = ['organization_id', 'project_id', 'project_uuid', 'project_name']

function withoutWorkspace(properties: Record<string, unknown>): Record<string, unknown> {
    return Object.fromEntries(Object.entries(properties).filter(([key]) => !WORKSPACE_PROPERTIES.includes(key)))
}

export class Context {
    private api?: PostHogApi
    private credentialsRequest?: Promise<Credentials>
    private foundRequest?: Promise<Credentials>
    private renewal?: Promise<Credentials>
    private keySession?: Promise<KeySession>
    private loaded?: Promise<LoadedConfig | undefined>
    private tools?: Promise<ApiToolLibrary>
    private skillsLibrary?: Promise<SkillsLibrary>
    private readonly featureFlags: FeatureFlags
    private stepUpRunning?: Promise<boolean>
    private readonly closers: (() => Promise<void>)[] = []

    constructor(
        readonly runtime: Runtime,
        readonly globals: GlobalOptions,
        readonly mode: Mode,
        readonly tree: CommandTree,
        loaded?: Promise<LoadedConfig | undefined>,
        readonly telemetry: Telemetry = new Telemetry(runtime, mode, false)
    ) {
        this.loaded = loaded
        this.featureFlags = new FeatureFlags(runtime, () => this.flagsLogin())
    }

    // Undefined unless a person is at the terminal, so a command asks questions only when someone can
    // answer them.
    get prompts(): Prompts | undefined {
        return personAtTerminal(this.mode, this.runtime) ? this.runtime.prompts : undefined
    }

    // The PostHog API client. Credentials resolve on first use, so commands that never call
    // the API work without them.
    async posthog(): Promise<PostHogApi> {
        this.api ??= new PostHogApi(await this.session(), this.runtime.fetch, (scopes) => this.stepUp(scopes))
        return this.api
    }

    // For what a command opens and has to close whether it fails or not, such as a child process.
    onClose(close: () => Promise<void>): void {
        this.closers.push(close)
    }

    async close(): Promise<void> {
        await Promise.all(this.closers.splice(0).map((close) => close()))
    }

    // Called once a command knows what it will write, so a step-up comes before the first write.
    async ensureScopes(scopes: readonly string[], action?: string): Promise<void> {
        if (!canStepUp(await this.credentials().catch(() => undefined))) {
            return
        }
        const { ensureScopes } = await import('@/posthog/login/step-up')
        await ensureScopes(this, scopes, action)
    }

    // Requests sent at once step up one at a time, and a failed step-up, such as a cancel, fails the rest.
    stepUp(scopes: readonly string[]): Promise<boolean> {
        const run = (this.stepUpRunning ?? Promise.resolve(false)).then(async () => {
            const { promptStepUp } = await import('@/posthog/login/step-up')
            return promptStepUp(this, scopes)
        })
        this.stepUpRunning = run
        return run
    }

    // Forgets posthog.json and the credentials, after the command wrote either one, so the next call
    // reads them again. The telemetry for this run then belongs to the new login.
    reload(): void {
        this.loaded = undefined
        this.credentialsRequest = undefined
        this.foundRequest = undefined
        this.renewal = undefined
        this.keySession = undefined
        this.api = undefined
    }

    // The nearest posthog.json, or undefined when there is none. Throws `invalid_config` when it
    // doesn't match the schema.
    config(): Promise<LoadedConfig | undefined> {
        this.loaded ??= loadConfig(this.runtime)
        return this.loaded
    }

    apiTools({ refresh = false }: { refresh?: boolean } = {}): Promise<ApiToolLibrary> {
        if (refresh || !this.tools) {
            this.tools = this.loadApiTools(refresh)
        }
        return this.tools
    }

    catalog: ResolvedCatalog | undefined

    private async loadApiTools(refresh: boolean): Promise<ApiToolLibrary> {
        const host = (await this.apiHost()) ?? REGIONS.us
        const resolved = await resolveCatalog(this.runtime, {
            host,
            refresh,
            insecureTls: tlsVerificationOff(this.runtime.env, this.globals),
        })
        this.catalog = resolved
        // NOTE: `$mcp_tool_call` doesn't really fit, because hog calls the PostHog API directly and runs
        // no MCP session. It stays for consistency: posthog-cli sends it for the same calls, and per-tool
        // MCP analytics count those, so hog keeps that data flowing as people move from posthog-cli.
        // Other library events, such as an experiment's health, carry data from PostHog's answers, so
        // only the tool call goes out. A self-hosted PostHog's organization and project mean nothing
        // in PostHog Cloud, so they stay out, as they do from hog's own events.
        const selfHosted = cloudRegion(host) === undefined
        const library = await this.runtime.loadApiTools({
            ...(resolved.catalog ? { catalog: resolved.catalog } : {}),
            featureFlags: (keys) => this.featureFlags.values(keys),
            onEvent: (event, properties) => {
                if (event === TOOL_CALL_EVENT) {
                    this.telemetry.capture(event, selfHosted ? withoutWorkspace(properties) : properties)
                }
            },
        })
        this.telemetry.waitBeforeSending(() => library.flush())

        if (this.globals.debug) {
            const status = library.catalog()
            const source =
                status.source === 'downloaded'
                    ? `${status.tools} tools from the ${resolved.origin === 'network' ? 'downloaded' : 'saved'} catalog`
                    : `the tools built into hog, because ${status.rejected ?? resolved.reason}`
            this.runtime.writeStderr(`[debug] api catalog: ${source}\n`)
            if (resolved.retryAfter !== null) {
                const when = new Date(resolved.retryAfter).toISOString()
                this.runtime.writeStderr(
                    resolved.downloadSkipped
                        ? `[debug] api catalog: skipped the download until ${when}, because the last one failed\n`
                        : `[debug] api catalog: the download failed, so hog tries again after ${when}\n`
                )
            }
            for (const dropped of status.dropped) {
                const action = dropped.builtIn ? 'kept the built-in' : 'left out'
                this.runtime.writeStderr(`[debug] api catalog: ${action} ${dropped.name}, because ${dropped.reason}\n`)
            }
        }
        return library
    }

    // The host API calls go to, picked the way `resolveCredentials` picks it but without reading the
    // keychain, since browsing tools needs no login. The catalog sets each call's method and path, so it
    // must come from the PostHog that gets the calls.
    private async apiHost(): Promise<Host | undefined> {
        const requested = await this.requestedCredentials?.catch(() => undefined)
        if (requested) {
            return requested.key.host
        }
        const options = await this.credentialOptions().catch(() => undefined)
        if (options === undefined) {
            return this.globals.host
        }
        // A key in the environment or --dotenv-file carries its own host, and reading it needs no keychain.
        const fromEnv = await resolveCredentials(this.runtime, { ...options, envOnly: true }).catch(() => undefined)
        if (fromEnv) {
            return fromEnv.key.host
        }
        const workloadHost = orUndefined(() => workloadExchangeHost(this.runtime, options))
        if (workloadHost) {
            return workloadHost
        }
        const settings = await readSettings(this.runtime).catch(() => undefined)
        // A login is for one path on its origin, and calls go there even when posthog.json names
        // another path on the same origin.
        const loginHost =
            settings && orUndefined(() => chooseLogin(settings, loginQuery(this.runtime, options)).record?.host)
        if (loginHost) {
            return loginHost
        }
        // posthog.json comes with the repository, so on its own it only picks a Cloud region.
        return options.host ?? cloudRegion(options.configHost) ?? (settings && fallbackHost(settings))
    }

    // The PostHog agent skills, saved in ~/.posthog/skills for when a download fails. Without a home
    // folder, the skills still download and nothing is saved.
    skills(): Promise<SkillsLibrary> {
        this.skillsLibrary ??= this.runtime.loadSkills({
            cacheDir: posthogPath(this.runtime, 'skills'),
            commands: SKILL_COMMANDS,
            // The downloads go to GitHub, not PostHog, so --rate-limit doesn't count them.
            fetch: (url, init) => this.runtime.fetch(url, { ...init, skipRateLimit: true }),
            featureFlags: (keys) => this.featureFlags.values(keys),
        })
        return this.skillsLibrary
    }

    // Flags are asked for as the user, so a user who opted out of telemetry gets none. A CI job's key
    // acts for no person, so a job skips its token exchange here, as `apiHost` does.
    private async flagsLogin(): Promise<FlagsLogin | undefined> {
        if (!this.telemetry.isEnabled) {
            return undefined
        }
        if (!this.credentialsRequest) {
            const options = await this.credentialOptions().catch(() => undefined)
            if (options === undefined) {
                return undefined
            }
            if (orUndefined(() => workloadExchangeHost(this.runtime, options))) {
                const fromEnv = await findCredentials(this.runtime, { ...options, envOnly: true }).catch(
                    () => undefined
                )
                return fromEnv && { found: fromEnv, renewed: async () => fromEnv }
            }
        }
        const found = await this.found().catch(() => undefined)
        return found && { found, renewed: () => this.renewed() }
    }

    private found(): Promise<Credentials> {
        this.foundRequest ??= this.credentialOptions().then((options) => findCredentials(this.runtime, options))
        return this.foundRequest
    }

    // One renewal per command. The flags start it without making it the command's credentials, so
    // telemetry doesn't wait on a renewal the command itself never asked for.
    private renewed(): Promise<Credentials> {
        this.renewal ??= this.found().then((found) => renewCredentials(this.runtime, found))
        return this.renewal
    }

    private async credentialOptions(): Promise<CredentialOptions> {
        const loaded = await this.config()
        const projectId = loaded?.config.projectId

        return {
            ...this.globals,
            configPath: loaded?.path,
            configHost: loaded?.config.host,
            configProjectId: projectId === undefined ? undefined : parseProjectId(projectId),
        }
    }

    // Throws `not_authenticated` when there are none.
    credentials(): Promise<Credentials> {
        this.credentialsRequest ??= this.renewed()
        return this.credentialsRequest
    }

    async loginQuery(): Promise<LoginQuery> {
        return loginQuery(this.runtime, await this.credentialOptions())
    }

    // The key every client of this command sends, so they share its renewals.
    session(): Promise<KeySession> {
        this.keySession ??= this.credentials().then(
            (credentials) => new KeySession(this.runtime, credentials.key, credentials.storage)
        )
        return this.keySession
    }

    // The credentials the command already asked for, so telemetry doesn't read the keychain a second time.
    get requestedCredentials(): Promise<Credentials> | undefined {
        return this.credentialsRequest
    }
}
