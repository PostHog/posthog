import { z } from 'zod'

import { EXIT_NEEDS_PERSON, HogError } from '@/core/errors'
import type { AccessKey } from '@/posthog/access-key'
import { addToKeyHint, stepUpCommand, workloadScopesHint } from '@/posthog/scope-challenge'

import { contentHash } from './container'
import type { GitInfo } from './git'
import { ApiFailure, errorCode, failureWithStatus, type SymbolSetClient } from './upload'

const Release = z.object({ id: z.string(), hash_id: z.string(), version: z.string(), project: z.string() })

export type Release = z.output<typeof Release>

export interface ReleaseFields {
    name?: string
    version?: string
    build?: string
}

// posthog-cli's `pack_version`: `version+build`, or whichever of the two is set.
export function packVersion(version: string | undefined, build: string | undefined): string | undefined {
    if (version !== undefined && build !== undefined) {
        return `${version}+${build}`
    }
    return version ?? build
}

// The release's identity on the server. Symbolication recomputes it for mobile releases, so it must
// stay exactly SHA-512 of the name followed by the version, with nothing between them.
export function releaseHashId(name: string, version: string): string {
    return contentHash(name, version)
}

export function resolveRelease(fields: ReleaseFields, git: GitInfo | undefined): { name?: string; version?: string } {
    return {
        name: fields.name ?? git?.repo_name,
        version: packVersion(fields.version, fields.build) ?? git?.commit_id,
    }
}

// serde_json turns the git info into a map with sorted keys before it is sent.
function gitMetadata(git: GitInfo): Record<string, string> {
    return Object.fromEntries(
        Object.entries(git)
            .filter(([, value]) => value !== undefined)
            .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    )
}

// Looks the release up without creating it, for a dry run.
export async function findRelease(
    client: SymbolSetClient,
    name: string,
    version: string
): Promise<Release | undefined> {
    const existing = await lookup(client, releaseHashId(name, version))
    return existing && { ...existing, id: existing.id.toLowerCase() }
}

const RELEASE_SCOPE = 'error_tracking:write'

// A CI job's token, a login and a personal API key each get their scopes from a different place.
function scopeHint(credentials: AccessKey): string {
    switch (credentials.status().kind) {
        case 'workload':
            return workloadScopesHint([RELEASE_SCOPE])
        case 'oauth':
            return `Run \`${stepUpCommand([RELEASE_SCOPE], credentials.host)}\` to add the scope to your login, then run the command again.`
        case 'personal_api_key':
            return `${addToKeyHint([RELEASE_SCOPE])} Check that the key can access this project too.`
    }
}

// Every failure keeps its HTTP status for telemetry.
function releaseFailure(
    client: SymbolSetClient,
    code: string,
    context: string,
    step: string,
    cause: unknown
): HogError {
    if (cause instanceof ApiFailure && (cause.status === 401 || cause.status === 403)) {
        return new HogError(
            'access_denied',
            `PostHog answered ${cause.status} to the release ${step}.`,
            cause.status === 403
                ? scopeHint(client.credentials)
                : "PostHog didn't accept the credentials. Run `hog auth status` to see which ones hog uses.",
            EXIT_NEEDS_PERSON,
            { http_status: cause.status },
            cause.serverDetail
        )
    }
    return failureWithStatus(code, context, cause)
}

async function lookup(client: SymbolSetClient, hashId: string): Promise<Release | undefined> {
    try {
        return await client.api('GET', `error_tracking/releases/hash/${hashId}`, Release)
    } catch (error) {
        if (error instanceof ApiFailure && error.status === 404) {
            return undefined
        }
        throw releaseFailure(client, 'release_lookup_failed', "hog couldn't look up the release", 'lookup', error)
    }
}

// Finds the release by its hash id, or creates it. Two builds racing to create the same release is
// fine: the loser looks it up again.
export async function fetchOrCreateRelease(
    client: SymbolSetClient,
    name: string,
    version: string,
    metadata: { git?: GitInfo; dsym_info?: Record<string, string | null> } = {}
): Promise<Release> {
    const hashId = releaseHashId(name, version)
    const existing = await lookup(client, hashId)
    if (existing) {
        return { ...existing, id: existing.id.toLowerCase() }
    }
    const body: Record<string, unknown> = {}
    const meta: Record<string, unknown> = {}
    if (metadata.git) {
        meta.git = gitMetadata(metadata.git)
    }
    if (metadata.dsym_info) {
        meta.dsym_info = metadata.dsym_info
    }
    if (Object.keys(meta).length > 0) {
        body.metadata = meta
    }
    Object.assign(body, { hash_id: hashId, version, project: name })
    try {
        const created = await client.api('POST', 'error_tracking/releases', Release, body)
        return { ...created, id: created.id.toLowerCase() }
    } catch (error) {
        if (error instanceof ApiFailure && errorCode(error.body) === 'release_hash_in_use') {
            const raced = await lookup(client, hashId)
            if (raced) {
                return { ...raced, id: raced.id.toLowerCase() }
            }
        }
        throw releaseFailure(client, 'release_create_failed', "hog couldn't create the release", 'creation', error)
    }
}
