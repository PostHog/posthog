// Runtime-agnostic OAuth/region constants shared between the Cloudflare Workers
// and Hono entry points. No imports from `cloudflare:workers` or Node-only modules
// so this file is safe to import from either runtime.

import { env } from '@/lib/env'
import type { CloudRegion } from '@/tools/types'

import packageJson from '../../package.json'

// posthog/auth.py mirrors the "posthog/mcp-server" prefix as MCP_USER_AGENT_MARKER.
// PostHog matches it to apply the org-level MCP read-only policy. If the prefix
// changes, the policy stops matching MCP traffic. Change both sides together.
export const USER_AGENT = `posthog/mcp-server; version: ${packageJson.version}`

export interface GetUserAgentOptions {
    clientUserAgent?: string | undefined
    /** `x-posthog-mcp-consumer` — self-identifier of the wrapping app (e.g. `posthog-code`, `slack`). */
    mcpConsumer?: string | undefined
    /** MCP `clientInfo.name` — the wrapped client (e.g. `claude-code`). */
    mcpClientName?: string | undefined
}

export function getUserAgent(opts: GetUserAgentOptions = {}): string {
    const { clientUserAgent, mcpConsumer, mcpClientName } = opts
    const parts: string[] = []

    // When the caller self-identifies as a wrapping consumer app, emit
    // `<consumer>/<wrapped-client>` as the leading UA token so downstream
    // services can attribute traffic without parsing custom headers.
    if (mcpConsumer) {
        const wrappedClient = (mcpClientName || 'unknown').replace(/\s+/g, '-')
        parts.push(`${mcpConsumer}/${wrappedClient}`)
    }

    parts.push(USER_AGENT)

    if (clientUserAgent) {
        const match = clientUserAgent.match(/posthog\/([\w.-]+)/)
        if (match) {
            parts[parts.length - 1] = `${USER_AGENT}; for ${match[0]}`
        }
    }

    return parts.join(' ')
}

// The PostHog app on OpenAI's platform (ChatGPT connector and Codex plugin), same id in US
// and EU. It's the URL of the app's metadata document, so it only changes if we re-register
// the app. Django reads it off the token at introspection, so a client can't spoof it.
// Codex CLI installs register their own ids under `chatgpt.com/oauth/codex/`.
export const CHATGPT_APP_OAUTH_CLIENT_ID = 'https://chatgpt.com/oauth/kxnWncnkxM6t/client.json'

export function isChatGptAppConnection(oauthClientId: string | undefined): boolean {
    return oauthClientId === CHATGPT_APP_OAUTH_CLIENT_ID
}

const CHATGPT_OAUTH_CLIENT_ID = /^https:\/\/chatgpt\.com\/oauth\/(?:codex\/)?[^/]+\/client\.json$/

// A private ChatGPT plugin, or a server added in the ChatGPT desktop app's settings, signs in with its own OAuth
// client. The desktop app registers that client under `codex/`, and its ID can change at each sign-in. Development
// accepts every such client so that a local server can be tested. Production accepts only the published app.
export function isChatGptConnection(oauthClientId: string | undefined): boolean {
    if (isChatGptAppConnection(oauthClientId)) {
        return true
    }
    return env.NODE_ENV === 'development' && oauthClientId !== undefined && CHATGPT_OAUTH_CLIENT_ID.test(oauthClientId)
}

export const POSTHOG_US_BASE_URL = 'https://us.posthog.com'
export const POSTHOG_EU_BASE_URL = 'https://eu.posthog.com'

export const toCloudRegion = (value: string | undefined | null): CloudRegion => {
    const normalized = value?.toLowerCase()
    if (normalized === 'eu') {
        return 'eu'
    }
    return 'us'
}

export const getBaseUrlForRegion = (region: CloudRegion): string => {
    return region === 'eu' ? POSTHOG_EU_BASE_URL : POSTHOG_US_BASE_URL
}

export const MCP_DOCS_URL = 'https://posthog.com/docs/model-context-protocol'

export const OAUTH_PROXY_URL = 'https://oauth.posthog.com'

export const getCustomApiBaseUrl = (): string | undefined => env.POSTHOG_API_BASE_URL

/**
 * Public-facing base URL for rendered links. Set when `POSTHOG_API_BASE_URL` points
 * at a non-clickable hostname (e.g. cluster-internal Hono routing). Falls back to
 * `POSTHOG_API_BASE_URL` when unset.
 */
export const getPublicBaseUrl = (): string | undefined => env.POSTHOG_PUBLIC_URL || env.POSTHOG_API_BASE_URL

const CLOUD_HOSTS = new Set(['us.posthog.com', 'eu.posthog.com'])

export const isCloudApi = (): boolean => {
    const url = getCustomApiBaseUrl()
    if (!url) {
        return true
    }
    try {
        const hostname = new URL(url).hostname
        return CLOUD_HOSTS.has(hostname) || hostname.endsWith('.svc.cluster.local')
    } catch {
        return false
    }
}

export const isLocalApi = (): boolean => !!getCustomApiBaseUrl()?.includes('localhost')

const isCloudHost = (url: string): boolean => {
    try {
        return CLOUD_HOSTS.has(new URL(url).hostname)
    } catch {
        return false
    }
}

export const resolveAuthorizationServerUrl = (): string => {
    // Every k8s deployment shares a cluster-internal `POSTHOG_API_BASE_URL` that a browser
    // cannot reach, so it cannot double as the authorization server. Cloud sends clients to
    // the region proxy, which only knows US and EU. Non-cloud environments (dev) authorize
    // against their own public instance instead, named by `POSTHOG_PUBLIC_URL`.
    const publicUrl = env.POSTHOG_PUBLIC_URL
    if (publicUrl && !isCloudHost(publicUrl)) {
        return publicUrl
    }
    if (isCloudApi()) {
        return OAUTH_PROXY_URL
    }
    return getCustomApiBaseUrl()!
}

// Generated from the `posthog/scopes/` package — keep in sync with `hogli build:openapi`.
export { OAUTH_SCOPES_HIDDEN, OAUTH_SCOPES_SUPPORTED, type OAuthScope } from './oauth-scopes.generated'
