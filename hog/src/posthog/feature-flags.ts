import { z } from 'zod'

import { parseJsonOrUndefined } from '@/core/json'
import type { Runtime } from '@/core/runtime'

import type { AccessKey } from './access-key'
import type { Credentials } from './credentials'
import { INGESTION_HOSTS } from './host'
import { cloudIdentity, isCloudHost, openLoginCache, type LoginCache } from './identity'

const FLAGS_FILE = 'hog-feature-flags.json'
const FLAGS_URL = new URL('/flags/?v=2', INGESTION_HOSTS.us)
// Long enough for a cold request from far from the US. A slow PostHog costs a command no more.
const FLAGS_TIMEOUT_MS = 1000
// How long a flag change takes to reach the user.
const FLAGS_CACHE_MS = 60 * 60 * 1000
// A login that renews slower keeps renewing for the command, which goes on with the last flags.
const RENEW_TIMEOUT_MS = 3000
const RETRY_MS = 10 * 60 * 1000
const FORGET_MS = 30 * 24 * 60 * 60 * 1000

const FlagValue = z.union([z.boolean(), z.string()])

const EntrySchema = z.object({
    checkedAt: z.number(),
    nextCheckAt: z.number(),
    // The keys the flags hold answers for. A key PostHog doesn't know has no value, and stays hidden.
    keys: z.array(z.string()),
    flags: z.record(z.string(), FlagValue),
})

type Entry = z.output<typeof EntrySchema>
type Flags = Entry['flags']

const FlagsResponse = z.object({
    errorsWhileComputingFlags: z.boolean().optional().catch(undefined),
    flags: z.record(
        z.string(),
        z.object({
            enabled: z.boolean(),
            variant: z.string().nullable().optional().catch(undefined),
            failed: z.boolean().optional().catch(undefined),
        })
    ),
})

// `flags` leaves out the flags PostHog failed to evaluate, whose `enabled` is a fallback, not the user's.
interface Evaluation {
    flags: Flags
    complete: boolean
}

// The login the flags are for. Its stored key names the login for the cache, so cached flags need no renewal.
export interface FlagsLogin {
    found: Credentials
    renewed(): Promise<Credentials>
}

interface State {
    login: FlagsLogin
    token: string
    cache: LoginCache<Entry>
}

// The user's flags in PostHog's own project, evaluated as the MCP server evaluates them. Callers pass
// the keys their downloaded files name, so a key a new download adds is asked for at once.
export class FeatureFlags {
    private state: Promise<State | undefined> | undefined
    // Checks run one at a time, so callers in one command send one request and save one answer.
    private queue: Promise<unknown> = Promise.resolve()

    constructor(
        private readonly runtime: Runtime,
        private readonly loggedIn: () => Promise<FlagsLogin | undefined>
    ) {}

    // On a failure the last answer serves, so gated items it has no value for stay hidden.
    values(keys: string[]): Promise<Flags> {
        if (keys.length === 0) {
            return Promise.resolve({})
        }
        const check = this.queue.then(() => this.check(keys))
        this.queue = check.catch(() => undefined)
        return check
    }

    private async check(keys: string[]): Promise<Flags> {
        const state = await this.load()
        const entry = state?.cache.entry
        const known = new Set(entry?.keys)
        const now = this.runtime.now()
        if (!state || (entry && now < entry.nextCheckAt && keys.every((flag) => known.has(flag)))) {
            return entry?.flags ?? {}
        }
        // One request for every key, so the answer has one age and one retry time.
        const all = [...new Set([...known, ...keys])].sort()
        const key = (await withTimeout(this.runtime, RENEW_TIMEOUT_MS, () => state.login.renewed()))?.key
        const evaluation =
            key &&
            (await withTimeout(this.runtime, FLAGS_TIMEOUT_MS, (signal) =>
                request(this.runtime, key, state.token, all, signal)
            ))
        const next = {
            checkedAt: now,
            nextCheckAt: now + (evaluation?.complete ? FLAGS_CACHE_MS : RETRY_MS),
            keys: all,
            flags: evaluation?.complete ? evaluation.flags : { ...entry?.flags, ...evaluation?.flags },
        }
        await state.cache.save(next, FORGET_MS)
        return next.flags
    }

    private load(): Promise<State | undefined> {
        this.state ??= (async () => {
            const token = this.runtime.telemetryToken
            if (!token) {
                return undefined
            }
            const login = await this.loggedIn()
            const key = login?.found.key
            if (!login || !key || !isCloudHost(key.host) || !key.identifiesPerson) {
                return undefined
            }
            const cache = await openLoginCache(this.runtime, FLAGS_FILE, EntrySchema, key)
            return cache && { login, token, cache }
        })()
        return this.state
    }
}

async function withTimeout<T>(
    runtime: Runtime,
    ms: number,
    run: (signal: AbortSignal) => Promise<T>
): Promise<T | undefined> {
    const deadline = new AbortController()
    const timeout = runtime.sleep(ms, deadline.signal).then(() => undefined)
    try {
        return await Promise.race([run(deadline.signal).catch(() => undefined), timeout])
    } finally {
        // Ends the timer, and a request that takes the signal, so neither keeps hog running.
        deadline.abort()
    }
}

async function request(
    runtime: Runtime,
    key: AccessKey,
    token: string,
    keys: string[],
    signal: AbortSignal
): Promise<Evaluation | undefined> {
    const identity = await cloudIdentity(runtime, key, signal)
    if (!identity?.distinctId) {
        return undefined
    }
    const response = await runtime.fetch(FLAGS_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // What posthog-node sends for the MCP server, so both get the same answer.
        body: JSON.stringify({
            token,
            distinct_id: identity.distinctId,
            groups: { organization: identity.organization, project: identity.project },
            flag_keys_to_evaluate: keys,
            evaluation_runtime: 'server',
            geoip_disable: true,
        }),
        signal,
        skipRateLimit: true,
    })
    const answer = response.ok ? parseJsonOrUndefined(await response.text(), FlagsResponse) : undefined
    if (!answer) {
        return undefined
    }
    const evaluated = Object.entries(answer.flags).filter(([, { failed }]) => !failed)
    return {
        flags: Object.fromEntries(
            evaluated.map(([flag, { enabled, variant }]) => [flag, enabled ? (variant ?? true) : false])
        ),
        complete: !answer.errorsWhileComputingFlags && evaluated.length === Object.keys(answer.flags).length,
    }
}
