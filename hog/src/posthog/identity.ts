import { createHash } from 'node:crypto'
import { z } from 'zod'

import { parseJsonOrUndefined } from '@/core/json'
import type { Runtime } from '@/core/runtime'
import type { Schema } from '@/core/schema'

import type { AccessKey } from './access-key'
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

interface LoginCache<T> {
    entry: T | undefined
    // Entries older than `maxAgeMs` are dropped, so logins that ended don't pile up.
    save(entry: T, maxAgeMs: number): Promise<void>
}

// A file in ~/.posthog that keeps one entry for each login's project, such as its identity or its
// feature flags. Undefined without a home folder. hog writes the file itself, so a file it can't read
// is broken and hog starts a new one, and a file it can't write is asked about again on the next run.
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
    return {
        entry: entries[id],
        save: async (entry, maxAgeMs) => {
            const kept = Object.entries(entries).filter(([, old]) => entry.checkedAt - old.checkedAt < maxAgeMs)
            try {
                await runtime.writePrivateFile(path, JSON.stringify({ ...Object.fromEntries(kept), [id]: entry }))
            } catch {
                // Unwritable home.
            }
        },
    }
}

// A field hog can't read, such as a null organization, reads as missing, so the caller loses only
// that field.
const Text = z.string().min(1).optional().catch(undefined)
const IdentityUser = z.object({ distinct_id: Text, organization: z.object({ id: Text }).optional().catch(undefined) })
const IdentityProject = z.object({ organization: Text, uuid: Text })

// Looks the user up once per key and keeps the answer for 30 days, or a day when PostHog had
// none, so most runs send no extra request. A key without the scopes stays anonymous. `signal` ends
// the lookup early, and an ended lookup isn't saved.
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
    const identity = await lookup(runtime, key, signal)
    if (signal?.aborted) {
        return undefined
    }
    await cache?.save({ ...identity, checkedAt: now }, 30 * DAY_MS)
    return identity
}

async function lookup(runtime: Runtime, key: AccessKey, signal: AbortSignal | undefined): Promise<Identity> {
    const get = async <T>(path: string, schema: Schema<T>): Promise<T | undefined> => {
        try {
            const response = await runtime.fetch(new URL(path, key.host), {
                headers: { Authorization: `Bearer ${key.token}` },
                signal: signal
                    ? AbortSignal.any([signal, AbortSignal.timeout(LOOKUP_TIMEOUT_MS)])
                    : AbortSignal.timeout(LOOKUP_TIMEOUT_MS),
            })
            return response.ok ? parseJsonOrUndefined(await response.text(), schema) : undefined
        } catch {
            return undefined
        }
    }
    const [user, project] = await Promise.all([
        get('/api/users/@me/', IdentityUser),
        get(`/api/projects/${key.projectId}/`, IdentityProject),
    ])
    return {
        distinctId: user?.distinct_id,
        organization: project?.organization ?? user?.organization?.id,
        project: project?.uuid,
    }
}
