import { z } from 'zod'

import type { FeatureFlagValues } from '@posthog/mcp/src/cli/library-types'

import { parseJsonOrUndefined } from '@/core/json'
import type { Runtime } from '@/core/runtime'

import type { AccessKey } from './access-key'
import { INGESTION_HOSTS } from './host'
import { cloudIdentity, isCloudHost, openLoginCache } from './identity'

const FLAGS_FILE = 'hog-feature-flags.json'
const FLAGS_URL = new URL('/flags/?v=2', INGESTION_HOSTS.us)
// A warm request answers in well under this, and a cold one from far from the US still fits, so a
// slow or unreachable PostHog costs a command at most this long, at most once per FLAGS_CACHE_MS.
const FLAGS_TIMEOUT_MS = 1000
// How long a user waits to see a tool PostHog turned on for them, or stops seeing one turned off.
const FLAGS_CACHE_MS = 60 * 60 * 1000
// After a failed evaluation, so an outage doesn't cost every command the timeout.
const RETRY_MS = 10 * 60 * 1000
// Logins that ended stop being checked, so their entries are dropped once they are this old.
const FORGET_MS = 30 * 24 * 60 * 60 * 1000

const FlagValue = z.union([z.boolean(), z.string()])

const EntrySchema = z.object({
    checkedAt: z.number(),
    nextCheckAt: z.number(),
    // The keys the flags hold answers for. A key PostHog doesn't know has no value, and stays hidden.
    keys: z.array(z.string()),
    flags: z.record(z.string(), FlagValue),
})

type Flags = z.output<typeof EntrySchema>['flags']

const FlagsResponse = z.object({
    flags: z.record(
        z.string(),
        z.object({ enabled: z.boolean(), variant: z.string().nullable().optional().catch(undefined) })
    ),
})

interface FlagGated {
    featureFlagKeys(): string[]
}

// Builds a library, such as the API tools, with the user's PostHog feature flags, which decide
// which gated tools and skills it shows. The flags are PostHog's own, evaluated as the MCP server
// evaluates them: for the user's distinct ID, with their organization and project as groups. Each
// login's project keeps them for FLAGS_CACHE_MS. When they are due, hog asks again for at most
// FLAGS_TIMEOUT_MS and otherwise keeps the flags it has, so gated items it never had flags for stay hidden.
export async function withFeatureFlags<T extends FlagGated>(
    runtime: Runtime,
    loggedInKey: () => Promise<AccessKey | undefined>,
    build: (flags: FeatureFlagValues) => Promise<T>
): Promise<T> {
    const token = runtime.telemetryToken
    const key = token ? await loggedInKey() : undefined
    if (!key || !token || !isCloudHost(key.host) || !key.identifiesPerson) {
        return build({})
    }
    const cache = await openLoginCache(runtime, FLAGS_FILE, EntrySchema, key)
    const entry = cache?.entry
    const library = await build(entry?.flags ?? {})

    const known = new Set(entry?.keys)
    const wanted = library.featureFlagKeys()
    const now = runtime.now()
    if (!cache || (entry && now < entry.nextCheckAt && wanted.every((flag) => known.has(flag)))) {
        return library
    }

    const keys = [...new Set([...known, ...wanted])].sort()
    const flags = await evaluate(runtime, key, token, keys)
    await cache.save(
        {
            checkedAt: now,
            nextCheckAt: now + (flags ? FLAGS_CACHE_MS : RETRY_MS),
            keys,
            flags: flags ?? entry?.flags ?? {},
        },
        FORGET_MS
    )
    return flags ? build(flags) : library
}

async function evaluate(runtime: Runtime, key: AccessKey, token: string, keys: string[]): Promise<Flags | undefined> {
    const deadline = new AbortController()
    const timeout = runtime.sleep(FLAGS_TIMEOUT_MS, deadline.signal).then(() => undefined)
    try {
        return await Promise.race([request(runtime, key, token, keys, deadline.signal), timeout])
    } finally {
        // Ends the request that lost the race and the timer, so neither keeps hog running.
        deadline.abort()
    }
}

async function request(
    runtime: Runtime,
    key: AccessKey,
    token: string,
    keys: string[],
    signal: AbortSignal
): Promise<Flags | undefined> {
    try {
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
        return Object.fromEntries(
            Object.entries(answer.flags).map(([flag, { enabled, variant }]) => [
                flag,
                enabled ? (variant ?? true) : false,
            ])
        )
    } catch {
        return undefined
    }
}
