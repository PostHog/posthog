import { createHash } from 'node:crypto'
import { z } from 'zod'

import { parseJsonOrUndefined } from '@/core/json'
import type { Runtime } from '@/core/runtime'
import type { Schema } from '@/core/schema'

import { PersonalAPIKey, type AccessKey } from './access-key'
import { posthogFile } from './credentials'

const IDENTITY_FILE = 'hog-telemetry-identity.json'
const LOOKUP_TIMEOUT_MS = 2000
const DAY_MS = 24 * 60 * 60 * 1000

// The PostHog Cloud user behind a key, and the organization and project of its project, as PostHog's
// own analytics and feature flags know them.
export interface Identity {
    distinctId?: string
    organization?: string
    project?: string
}

const CachedIdentitySchema = z.object({
    checkedAt: z.number(),
    distinctId: z.string().optional(),
    organization: z.string().optional(),
    project: z.string().optional(),
})

// Only PostHog Cloud users exist in PostHog's own project.
export function isCloudHost(host: string): boolean {
    const { hostname } = new URL(host)
    return hostname === 'posthog.com' || hostname.endsWith('.posthog.com')
}

export interface LoginCache<T> {
    entry: T | undefined
    save(entry: T, maxAgeMs: number): Promise<void>
}

// One entry per login's project in a ~/.posthog file. hog writes the file itself, so a file it can't
// read is broken and hog starts a new one. `save` replaces `entry` and drops entries older than `maxAgeMs`.
export async function openLoginCache<T extends { checkedAt: number }>(
    runtime: Runtime,
    file: string,
    schema: z.ZodType<T>,
    key: AccessKey
): Promise<LoginCache<T> | undefined> {
    let path: string
    try {
        path = posthogFile(runtime, file)
    } catch {
        return undefined
    }
    let entries: Record<string, T> = {}
    try {
        entries = parseJsonOrUndefined(await runtime.readFile(path), z.record(z.string(), schema)) ?? {}
    } catch {
        // No cache yet.
    }
    const id = createHash('sha256').update(`${key.host}\n${key.projectId}\n${key.loginKey}`).digest('hex')
    const cache: LoginCache<T> = {
        entry: entries[id],
        save: async (entry, maxAgeMs) => {
            cache.entry = entry
            const kept = Object.entries(entries).filter(([, old]) => entry.checkedAt - old.checkedAt < maxAgeMs)
            try {
                await runtime.writePrivateFile(path, JSON.stringify({ ...Object.fromEntries(kept), [id]: entry }))
            } catch {
                // Unwritable home.
            }
        },
    }
    return cache
}

// A field hog can't read, such as a null organization, reads as missing, so the caller loses only
// that field.
const Text = z.string().min(1).optional().catch(undefined)
const IdentityUser = z.object({ distinct_id: Text, organization: z.object({ id: Text }).optional().catch(undefined) })
const IdentityProject = z.object({ organization: Text, uuid: Text })
const IdentityKeyOwner = z.object({ user_distinct_id: Text, current_organization_id: Text })

// Looks the user up once per key and keeps the answer for 30 days, or a day when PostHog had
// none, so most runs send no extra request. A key that can't read its user stays anonymous. An
// ended or failed lookup isn't saved.
export async function cloudIdentity(
    runtime: Runtime,
    key: AccessKey,
    signal?: AbortSignal
): Promise<Identity | undefined> {
    if (!isCloudHost(key.host) || !key.identifiesPerson) {
        return undefined
    }
    const cache = await openLoginCache(runtime, IDENTITY_FILE, CachedIdentitySchema, key)
    const cached = cache?.entry
    const now = runtime.now()
    if (cached && now - cached.checkedAt < (cached.distinctId ? 30 : 1) * DAY_MS) {
        return cached
    }
    const { identity, answered } = await lookup(runtime, key, signal)
    if (signal?.aborted) {
        return undefined
    }
    if (answered) {
        await cache?.save({ ...identity, checkedAt: now }, 30 * DAY_MS)
    }
    return identity
}

async function lookup(
    runtime: Runtime,
    key: AccessKey,
    signal: AbortSignal | undefined
): Promise<{ identity: Identity; answered: boolean }> {
    let answered = true
    const get = async <T>(path: string, schema: Schema<T>): Promise<T | undefined> => {
        try {
            const response = await runtime.fetch(new URL(path, key.host), {
                headers: { Authorization: `Bearer ${key.token}` },
                signal: signal
                    ? AbortSignal.any([signal, AbortSignal.timeout(LOOKUP_TIMEOUT_MS)])
                    : AbortSignal.timeout(LOOKUP_TIMEOUT_MS),
            })
            // A refused scope is a lasting answer. An expired token, a rate limit or a server error isn't.
            if (response.status === 401 || response.status === 429 || response.status >= 500) {
                answered = false
            }
            return response.ok ? parseJsonOrUndefined(await response.text(), schema) : undefined
        } catch {
            answered = false
            return undefined
        }
    }
    const [user, project] = await Promise.all([
        get('/api/users/@me/', IdentityUser),
        get(`/api/projects/${key.projectId}/`, IdentityProject),
    ])
    // A personal API key without user:read can still name its owner, as the MCP server reads it.
    const owner =
        user?.distinct_id || !(key instanceof PersonalAPIKey)
            ? undefined
            : await get('/api/personal_api_keys/@current/', IdentityKeyOwner)
    return {
        identity: {
            distinctId: user?.distinct_id ?? owner?.user_distinct_id,
            organization: project?.organization ?? user?.organization?.id ?? owner?.current_organization_id,
            project: project?.uuid,
        },
        answered,
    }
}
