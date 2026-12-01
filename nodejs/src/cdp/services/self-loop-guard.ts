import { Counter } from 'prom-client'

import { parseJSON } from '~/common/utils/json-parse'

import { Team } from '../../types'

export const SELF_LOOP_DEPTH_PROPERTY = '$hog_function_self_loop_depth'

export const SELF_LOOP_MAX_DEPTH = 10

const V1_INGEST_PATHS = new Set(['/i/v1/analytics/events', '/i/v1/ai/events'])

const INGEST_PATHS = new Set(['/capture', '/batch', '/e', '/track', '/i/v0/e', ...V1_INGEST_PATHS])

const API_KEY_FIELDS = ['api_key', 'token', '$token'] as const

const isPlainObject = (value: unknown): value is Record<string, unknown> =>
    !!value && typeof value === 'object' && !Array.isArray(value)

export const selfLoopGuardCounter = new Counter({
    name: 'cdp_self_loop_guard_total',
    help: 'Count of fetches the self-loop guard acted on, by mode and action',
    labelNames: ['mode', 'action'],
})

const ingestPath = (urlString: string): string | null => {
    try {
        const url = new URL(urlString)
        const host = url.hostname.toLowerCase()
        const isIngestHost = host === 'posthog.com' || host.endsWith('.posthog.com')
        if (!isIngestHost) {
            return null
        }
        const path = url.pathname.replace(/\/+$/, '') || '/'
        return INGEST_PATHS.has(path) ? path : null
    } catch {
        return null
    }
}

export const isPostHogIngestUrl = (urlString: string): boolean => ingestPath(urlString) !== null

const eventToken = (event: unknown): string | null => {
    if (!event || typeof event !== 'object' || Array.isArray(event)) {
        return null
    }
    const obj = event as Record<string, unknown>
    for (const field of API_KEY_FIELDS) {
        if (typeof obj[field] === 'string') {
            return obj[field] as string
        }
    }
    const properties = obj.properties
    if (properties && typeof properties === 'object' && !Array.isArray(properties)) {
        const token = (properties as Record<string, unknown>).token
        return typeof token === 'string' ? token : null
    }
    return null
}

export const extractRequestApiKey = (body: string | null | undefined, urlString: string): string | null => {
    if (body) {
        try {
            const parsed = parseJSON(body)
            if (Array.isArray(parsed)) {
                const tokens = new Set(
                    parsed
                        .filter((event) => (event as Record<string, unknown> | null)?.event !== '$performance_event')
                        .map(eventToken)
                        .filter((token) => token !== null)
                )
                if (tokens.size === 1) {
                    return [...tokens][0]
                }
            } else {
                const token = eventToken(parsed) ?? (isPlainObject(parsed) ? parsed.api_token : null)
                if (typeof token === 'string') {
                    return token
                }
            }
        } catch {}
    }
    try {
        const params = new URL(urlString).searchParams
        return params.get('api_key') ?? params.get('token')
    } catch {
        return null
    }
}

export const extractBearerToken = (headers: Record<string, string> | null | undefined): string | null => {
    if (!headers) {
        return null
    }
    const name = Object.keys(headers).find((key) => key.toLowerCase() === 'authorization')
    const value = name ? headers[name]?.trim() : undefined
    if (!value || value.length <= 7 || value.slice(0, 7).toLowerCase() !== 'bearer ') {
        return null
    }
    return value.slice(7).trim() || null
}

const ownsToken = (team: Pick<Team, 'api_token'>, token: string): boolean => {
    return token === team.api_token
}

export const isSelfReferentialIngestFetch = (input: {
    url: string
    body: string | null | undefined
    headers?: Record<string, string> | null
    team: Pick<Team, 'api_token'>
}): boolean => {
    const path = ingestPath(input.url)
    if (path === null) {
        return false
    }
    const requestToken = V1_INGEST_PATHS.has(path)
        ? extractBearerToken(input.headers)
        : extractRequestApiKey(input.body, input.url)
    return requestToken !== null && ownsToken(input.team, requestToken)
}

export const canCarrySelfLoopDepth = (urlString: string, body: string | null | undefined): boolean => {
    const path = ingestPath(urlString)
    if (path === null || !V1_INGEST_PATHS.has(path)) {
        return true
    }
    try {
        const parsed = parseJSON(body ?? '')
        return isPlainObject(parsed) && Array.isArray(parsed.batch) && parsed.batch.every(isPlainObject)
    } catch {
        return false
    }
}

export const getSelfLoopDepth = (
    properties: Record<string, unknown> | null | undefined,
    functionId: string
): number => {
    const map = properties?.[SELF_LOOP_DEPTH_PROPERTY]
    if (map && typeof map === 'object' && !Array.isArray(map)) {
        const depth = (map as Record<string, unknown>)[functionId]
        if (typeof depth === 'number' && Number.isFinite(depth)) {
            return Math.max(0, Math.floor(depth))
        }
    }
    return 0
}

export const injectSelfLoopDepth = (
    body: string | null | undefined,
    functionId: string,
    depth: number
): string | null | undefined => {
    if (!body) {
        return body
    }
    let parsed: unknown
    try {
        parsed = parseJSON(body)
    } catch {
        return body
    }
    if (!parsed || typeof parsed !== 'object') {
        return body
    }
    const stamp = (event: Record<string, unknown>): void => {
        const properties = (event.properties && typeof event.properties === 'object' ? event.properties : {}) as Record<
            string,
            unknown
        >
        const existing = properties[SELF_LOOP_DEPTH_PROPERTY]
        const depthMap = (
            existing && typeof existing === 'object' && !Array.isArray(existing) ? existing : {}
        ) as Record<string, unknown>
        depthMap[functionId] = depth
        properties[SELF_LOOP_DEPTH_PROPERTY] = depthMap
        event.properties = properties
    }
    const obj = parsed as Record<string, unknown>
    const entries = Array.isArray(parsed) ? parsed : Array.isArray(obj.batch) ? obj.batch : null
    if (entries) {
        for (const entry of entries) {
            if (entry && typeof entry === 'object' && !Array.isArray(entry)) {
                stamp(entry as Record<string, unknown>)
            }
        }
    } else {
        stamp(obj)
    }
    return JSON.stringify(parsed)
}
