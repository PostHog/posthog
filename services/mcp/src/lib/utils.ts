import crypto from 'node:crypto'

import { env } from '@/lib/env'

const HASH_SALT = crypto.createHash('sha256').update('posthog_mcp_salt').digest()
const MAX_REMEMBERED_HASHES = 100_000
const rememberedHashes = new Map<string, string>()

// Evicts in insertion order, so a hit does not keep an entry alive.
export function rememberBounded<V>(cache: Map<string, V>, maxEntries: number, key: string, compute: () => V): V {
    const remembered = cache.get(key)
    if (remembered !== undefined) {
        return remembered
    }
    const computed = compute()
    if (cache.size >= maxEntries) {
        cache.delete(cache.keys().next().value!)
    }
    cache.set(key, computed)
    return computed
}

// PBKDF2 blocks the event loop, so each pod remembers it per token. Redis keys user state by the output.
export function hash(data: string): string {
    return rememberBounded(
        rememberedHashes,
        MAX_REMEMBERED_HASHES,
        crypto.createHash('sha256').update(data).digest('hex'),
        () => crypto.pbkdf2Sync(data, HASH_SALT, 100000, 32, 'sha256').toString('hex')
    )
}

// Extract the API token from a request. Prefers the `Authorization: Bearer
// <token>` header. In dev/test only, falls back to a `?token=` query param for
// clients that can only customize the URL, not request headers (e.g. MCP UI
// apps in an iframe). The fallback uses a positive allowlist so it fails closed
// when NODE_ENV is unset (e.g. on Cloudflare Workers) — keeping tokens out of
// URLs (logs, referrers, history) in production.
export function extractBearerToken(request: Request): string | undefined {
    const headerToken = request.headers.get('Authorization')?.split(' ')[1]
    if (headerToken) {
        return headerToken
    }
    if (env.NODE_ENV === 'development' || env.NODE_ENV === 'test') {
        return new URL(request.url).searchParams.get('token') || undefined
    }
    return undefined
}

// Redact an API token for logs: keep only the last 4 chars, mask the rest.
// Tokens of 4 chars or fewer (or empty) are fully masked so nothing useful leaks.
export function redactToken(token: string): string {
    if (token.length <= 4) {
        return '****'
    }
    return `****${token.slice(-4)}`
}

export function formatPrompt(template: string, vars: Record<string, string>): string {
    // Use a function replacement so `$` sequences (`$&`, `$$`, `` $` ``, `$'`) inside a
    // value are NOT interpreted as replacement-pattern escapes. Otherwise values containing
    // e.g. `` `$` `` (common in PostHog docs that mention `$pageview`) would splice the
    // template prefix/suffix into the output and look like a double injection.
    return Object.entries(vars)
        .reduce((result, [key, value]) => result.replaceAll(`{${key}}`, () => value ?? ''), template)
        .trim()
}

const MAX_HEADER_VALUE_LENGTH = 1000

export function sanitizeHeaderValue(value?: string): string | undefined {
    if (!value) {
        return undefined
    }
    // Strip control characters and any codepoint outside the Latin-1 range
    // (0x00–0xFF), then trim and truncate. HTTP header values are ByteStrings,
    // so a character > 0xFF — e.g. an emoji or non-Latin script in a
    // client-supplied name or user-agent — makes the outbound `fetch` throw
    // `TypeError: Cannot convert argument to a ByteString ...`. Left unstripped
    // that surfaces during init as `Failed to get user: ...` and is counted as
    // a server-side `mcp_init_total{status="error"}`, spuriously tripping the
    // MCPServerHighInitErrorRate alert on what is really bad client input.
    const sanitised = value
        .replace(/[\x00-\x1f\x7f]|[^\x00-\xff]/g, '')
        .trim()
        .slice(0, MAX_HEADER_VALUE_LENGTH)
    return sanitised || undefined
}

// Sanitize a batch of optional header values, dropping the ones that are absent or that
// sanitize away to nothing, so the result can be spread straight into a headers object.
export function sanitizeHeaders(headers: Record<string, string | undefined>): Record<string, string> {
    const sanitised: Record<string, string> = {}
    for (const [name, value] of Object.entries(headers)) {
        const safeValue = sanitizeHeaderValue(value)
        if (safeValue) {
            sanitised[name] = safeValue
        }
    }
    return sanitised
}

export type McpMode = 'tools' | 'cli'

// Caller-supplied selection between the tool-based MCP (each PostHog tool registered
// individually) and the CLI-based MCP (a single `posthog` CLI-like tool that wraps
// all tools). Anything other than `tools` or `cli` returns undefined and lets
// `resolveMode` pick: cli by default, tools for allow-listed clients (Cursor).
export function parseMcpMode(raw: string | null | undefined): McpMode | undefined {
    const value = raw?.trim().toLowerCase()
    return value === 'tools' ? 'tools' : value === 'cli' ? 'cli' : undefined
}

export function getSearchParamsFromRecord(
    params: Record<string, string | number | boolean | undefined>
): URLSearchParams {
    const searchParams = new URLSearchParams()

    for (const [key, value] of Object.entries(params)) {
        if (value !== undefined) {
            searchParams.append(key, String(value))
        }
    }

    return searchParams
}
