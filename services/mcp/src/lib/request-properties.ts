// Shared request-properties extraction. Both runtimes parse the same headers
// and query params into the same shape, so the logic lives here.

import type { ClientConversation } from './client-conversation'
import { resolveEffectiveClientName } from './client-detection'
import { isGatewayToolName } from './gateway-tools'
import { extractBearerToken, hash, parseMcpMode, sanitizeHeaderValue, type McpMode } from './utils'

export type Transport = 'streamable-http' | 'sse'

export type RequestProperties = {
    userHash: string
    apiToken: string
    // Assigned after token introspection; never parsed from a caller header or query parameter.
    suppressAnalytics?: boolean
    sessionId?: string | undefined
    features?: string[] | undefined
    tools?: string[] | undefined
    region?: string | undefined
    organizationId?: string | undefined
    projectId?: string | undefined
    clientUserAgent?: string | undefined
    mcpConsumer?: string | undefined
    mcpClientName?: string | undefined
    mcpClientVersion?: string | undefined
    mcpElicitationUrlSupported?: boolean | undefined
    mcpUiSupported?: boolean | undefined
    mcpProtocolVersion?: string | undefined
    mcpVendorClient?: string | undefined
    readOnly?: boolean | undefined
    splitWrites?: boolean | undefined
    mode?: McpMode | undefined
    viaMcpStore?: boolean | undefined
    transport?: Transport | undefined
    mcpSessionId?: string | undefined
    mcpConversationId?: string | undefined
    // Read from a sessionless `tools/call` request's `_meta`, never from a header or query parameter.
    clientConversation?: ClientConversation | undefined
    viaSseRedirect?: boolean | undefined
    requestStartTime?: number | undefined
    // Sandbox-provisioned task id: forwarded to the PostHog API as `X-PostHog-Task-Id` on every
    // call so writes can be attributed to the agent's task (validated server-side per team).
    taskId?: string | undefined
    // Origin product of the sandboxed task (`X-PostHog-Task-Origin`, e.g. `signals_scout`).
    // The consumer header can't carry this: scouts and Desktop tasks both send `posthog-code`.
    taskOriginProduct?: string | undefined
    // A Tasks run launched with skills disabled still sends `posthog-code`, so the consumer header can't carry this.
    bundledSkills?: boolean | undefined
    // Dev/test-only per-request feature-flag overrides — a JSON object string from
    // `?flag_overrides=` or the `x-posthog-flag-overrides` header. Parsed and gated
    // to NODE_ENV development/test (fail-closed) in `resolveFeatureFlagOverrides`.
    featureFlagOverrides?: string | undefined
    // Caller-supplied tool denylist. Merged with the server's own excludes (switch tools, etc).
    excludeTools?: string[] | undefined
    // Resource groups to advertise in `resources/list`; `none` advertises nothing.
    resources?: string[] | undefined
    clientIp?: string | undefined
    // Names only, never values: they show which identifiers a client sends before we read any.
    requestHeaderNames?: string[] | undefined
}

export type ClientInfo = {
    clientName?: string | undefined
    clientVersion?: string | undefined
    protocolVersion?: string | undefined
    elicitationUrlSupported?: boolean | undefined
    uiSupported?: boolean | undefined
}

function header(request: Request, name: string): string | undefined {
    return request.headers.get(name) || undefined
}

function splitCsv(value: string | null): string[] | undefined {
    if (!value) {
        return undefined
    }
    const parts = value.split(',').filter(Boolean)
    return parts.length > 0 ? parts : undefined
}

const MCP_TOOL_NAME = /^[a-z0-9][a-z0-9_-]{0,63}$/i
const MAX_TOOL_FILTER_NAMES = 32

export function sanitizeToolFilterNames(names: readonly string[] | undefined): string[] | undefined {
    if (!names) {
        return undefined
    }
    const unique: string[] = []
    const seen = new Set<string>()
    for (const part of names) {
        const name = part.trim()
        const gateway = isGatewayToolName(name)
        const token = gateway ? name : name.toLowerCase()
        const validName = gateway ? /^[^\s,]{1,512}$/.test(token) : MCP_TOOL_NAME.test(token)
        if (!validName || seen.has(token)) {
            continue
        }
        seen.add(token)
        unique.push(token)
        if (unique.length >= MAX_TOOL_FILTER_NAMES) {
            break
        }
    }
    return unique.length > 0 ? unique : undefined
}

// Identifier-shaped only, so an email or a `key=value` pasted into a name is dropped.
const OBSERVED_NAME = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$/
const MAX_OBSERVED_NAMES = 64

// Protocol names are short words. A long word, or one mixing letters with digits, is shaped like a
// token or an id a client put in the name, and the name would carry that value into analytics.
// A secret split by `/`, `.` or `-` leaves short words, so the name is also judged with its separators removed.
function hasValueShapedWord(name: string): boolean {
    const words = name.match(/[A-Za-z0-9]+/g) ?? []
    const joined = words.join('')
    return (
        (joined.length >= 16 && /\d/.test(joined)) ||
        words.some((word) => word.length > 32 || (word.length >= 8 && /\d/.test(word)))
    )
}

export function observedNames(names: Iterable<string>): string[] | undefined {
    const valid = [...new Set(names)].filter((name) => OBSERVED_NAME.test(name) && !hasValueShapedWord(name)).sort()
    return valid.length > 0 ? valid.slice(0, MAX_OBSERVED_NAMES) : undefined
}

function parseBooleanParam(value: string | undefined): boolean | undefined {
    if (value === 'true' || value === '1') {
        return true
    }
    if (value === 'false' || value === '0') {
        return false
    }
    return undefined
}

const RESOURCE_GROUP_NAME = /^[a-z0-9][a-z0-9-]{0,63}$/

function parseResourceGroups(value: string | undefined): string[] | undefined {
    const parts = value?.split(',').filter(Boolean)
    if (!parts?.length) {
        return undefined
    }
    // Invalid names stay out of the filter rather than widening it to every resource.
    const names = parts.map((part) => part.trim().toLowerCase().replaceAll('_', '-'))
    const groups = new Set(names.filter((name) => RESOURCE_GROUP_NAME.test(name)))
    return [...groups].slice(0, MAX_TOOL_FILTER_NAMES)
}

function parseExcludeTools(value: string | undefined): string[] | undefined {
    return value ? sanitizeToolFilterNames(value.split(',')) : undefined
}

export function parseRequestProperties(
    request: Request,
    clientInfo: ClientInfo,
    transport?: Transport
): RequestProperties {
    const url = new URL(request.url)
    const params = url.searchParams

    const token = extractBearerToken(request) ?? ''
    const readOnlyRaw = header(request, 'x-posthog-read-only') || params.get('readonly')
    const vendorClient = sanitizeHeaderValue(header(request, 'x-anthropic-client'))
    const viaMcpStore = header(request, 'x-posthog-mcp-store') === 'true'

    return {
        apiToken: token,
        userHash: hash(token),
        sessionId: params.get('sessionId') || undefined,
        organizationId: header(request, 'x-posthog-organization-id') || params.get('organization_id') || undefined,
        projectId: header(request, 'x-posthog-project-id') || params.get('project_id') || undefined,
        features: splitCsv(params.get('features')),
        tools: splitCsv(params.get('tools')),
        region: params.get('region') || undefined,
        readOnly: readOnlyRaw === 'true' || readOnlyRaw === '1' || undefined,
        splitWrites: parseBooleanParam(
            header(request, 'x-posthog-split-writes') || params.get('split_writes') || undefined
        ),
        clientUserAgent: sanitizeHeaderValue(header(request, 'User-Agent')),
        mcpConsumer: sanitizeHeaderValue(
            header(request, 'x-posthog-mcp-consumer') || params.get('consumer') || undefined
        ),
        mcpClientName: resolveEffectiveClientName(clientInfo.clientName, vendorClient),
        mcpClientVersion: clientInfo.clientVersion,
        mcpProtocolVersion: clientInfo.protocolVersion,
        mcpElicitationUrlSupported: clientInfo.elicitationUrlSupported,
        mcpUiSupported: clientInfo.uiSupported,
        mcpVendorClient: vendorClient,
        mode: viaMcpStore ? 'tools' : parseMcpMode(header(request, 'x-posthog-mcp-mode') || params.get('mode')),
        viaMcpStore,
        taskId: sanitizeHeaderValue(header(request, 'x-posthog-task-id')),
        taskOriginProduct: sanitizeHeaderValue(header(request, 'x-posthog-task-origin')),
        bundledSkills: header(request, 'x-posthog-mcp-bundled-skills') === 'true' || undefined,
        excludeTools: parseExcludeTools(
            sanitizeHeaderValue(header(request, 'x-posthog-exclude-tools') || params.get('exclude_tools') || undefined)
        ),
        resources: parseResourceGroups(
            header(request, 'x-posthog-mcp-resources') || params.get('resources') || undefined
        ),
        transport,
        requestStartTime: Date.now(),
        featureFlagOverrides: header(request, 'x-posthog-flag-overrides') || params.get('flag_overrides') || undefined,
        requestHeaderNames: observedNames(request.headers.keys()),
    }
}
