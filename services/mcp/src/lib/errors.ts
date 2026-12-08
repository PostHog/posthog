import type { CallToolResult } from '@modelcontextprotocol/sdk/types.js'

import type { Schemas } from '@/api/generated'
import { getPostHogClient } from '@/lib/posthog'
import { getToolRecoveryHint } from '@/lib/tool-error-hints'
import { withInformationalResponse } from '@/tools/tool-utils'
import { POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY } from '@/tools/types'

export enum ErrorCode {
    INVALID_API_KEY = 'INVALID_API_KEY',
    INACTIVE_OAUTH_TOKEN = 'INACTIVE_OAUTH_TOKEN',
}

export class MCPToolError extends Error {
    public readonly tool: string
    public readonly originalError: unknown
    public readonly timestamp: Date

    constructor(message: string, tool: string, originalError?: unknown) {
        super(message)
        this.name = 'MCPToolError'
        this.tool = tool
        this.originalError = originalError
        this.timestamp = new Date()
    }
}

export class MCPToolResultError extends Error {
    constructor(
        message: string,
        public readonly errorType: NonNullable<Schemas.MCPToolResponse['error_type']>,
        public readonly errorCode?: string
    ) {
        super(message)
        this.name = 'MCPToolResultError'
    }
}

/**
 * Thrown by `StateManager.getProjectId()` when no project can be resolved for
 * the current session — neither pinned via header, cached from a prior init,
 * nor derivable from the API key's scopes (e.g. an org-scoped key whose org
 * has no listable projects). Carries a multi-line message that walks the
 * agent through the available recovery tools, plus structured fields so
 * detection and formatting can be programmatic.
 */
export class MissingProjectContextError extends Error {
    public readonly organizationId: string | undefined

    constructor(options: { organizationId?: string | undefined } = {}) {
        super(formatMissingProjectContextMessage(options.organizationId))
        this.name = 'MissingProjectContextError'
        this.organizationId = options.organizationId
    }
}

function formatMissingProjectContextMessage(organizationId: string | undefined): string {
    const orgScopeLine = organizationId
        ? '\n\n' +
          `The session is currently scoped to organization \`${organizationId}\` but no project has been picked.`
        : ''

    return (
        'No PostHog project is selected for this MCP session, and a default could not be derived from your API key.' +
        orgScopeLine +
        '\n\n' +
        'To pick one (in order of preference):\n' +
        '1. Call `projects-get` to list projects you can access, then `switch-project` with the chosen project id.\n' +
        '2. If you already know the project id, call `switch-project { projectId: <id> }` directly.\n' +
        '3. (For MCP client maintainers) Pin a project at session start by sending the `x-posthog-project-id` header on the initialize request.' +
        '\n\n' +
        'If `projects-get` returns nothing, call `organizations-get` followed by `switch-organization` to pick a different org first — then retry `projects-get`.'
    )
}

/**
 * Thrown by `StateManager.getOrgID()` when no organization can be resolved for
 * the current session — neither pinned via header, cached from a prior init,
 * nor derivable from the API key's scopes or the active project. Throwing
 * (rather than returning `undefined`) prevents callers from interpolating
 * literal `"undefined"` into URLs like `/api/organizations/undefined/...`.
 */
export class MissingOrganizationContextError extends Error {
    constructor() {
        super(formatMissingOrganizationContextMessage())
        this.name = 'MissingOrganizationContextError'
    }
}

function formatMissingOrganizationContextMessage(): string {
    return (
        'No PostHog organization is selected for this MCP session, and a default could not be derived from your API key.' +
        '\n\n' +
        'To pick one (in order of preference):\n' +
        '1. Call `organizations-get` to list organizations you can access, then `switch-organization` with the chosen organization id.\n' +
        '2. (For MCP client maintainers) Pin an organization at session start by sending the `x-posthog-organization-id` header on the initialize request.'
    )
}

/**
 * Thrown by `switch-project` and `switch-organization` when the request pins the
 * context and carries no MCP session id. Nothing records the switch across
 * requests, so the next request applies the pin again. Failing here tells the
 * agent the truth instead of a success that the next call silently reverts.
 */
export class PinnedContextSwitchError extends Error {
    constructor(pinned: { organizationId?: string | undefined; projectId?: string | undefined }) {
        super(formatPinnedContextSwitchMessage(pinned))
        this.name = 'PinnedContextSwitchError'
    }
}

function formatPinnedContextSwitchMessage(pinned: {
    organizationId?: string | undefined
    projectId?: string | undefined
}): string {
    const target = pinned.projectId ? `project \`${pinned.projectId}\`` : `organization \`${pinned.organizationId}\``
    return (
        `This connection pins ${target} on every request and sends no MCP session id, so a switch cannot persist. ` +
        'The next tool call would run against the pinned context again, so the switch was not applied.' +
        '\n\n' +
        `Keep working in the pinned ${pinned.projectId ? 'project' : 'organization'}, or ask the user to change the pin in the MCP client configuration ` +
        '(the `project_id` / `organization_id` URL parameters or the `x-posthog-project-id` / `x-posthog-organization-id` headers).'
    )
}

/**
 * Returned for `switch-project` and `switch-organization` when the request carries no
 * MCP session, `conversation_id` or client conversation id. No later request could
 * find the saved selection, so the server does not apply the switch.
 */
export class ContextSwitchWithoutHandleError extends Error {
    constructor() {
        super(
            'Switch not applied. Retry with the returned `conversation_id` and include it on subsequent calls. If your client cannot retain it, pin the project or organization in the connection URL.'
        )
        this.name = 'ContextSwitchWithoutHandleError'
    }
}

export const SESSION_RESET_REQUIRED_REASON = 'session_reset_required'

/**
 * Thrown before any tool runs when an MCP session saved its project and
 * organization selection under the store key that held only the session id.
 * The server does not trust those values, because any credential can send the
 * same session id, and it does not silently start over from the pin or the
 * shared token selection either. A new session starts with a clean selection.
 */
export class McpSessionResetRequiredError extends Error {
    constructor() {
        super(
            'This MCP session started before a PostHog MCP server update, and the server cannot restore its project and organization selection. ' +
                'No tool ran. Reconnect the PostHog MCP server to start a new session, then try again.'
        )
        this.name = 'McpSessionResetRequiredError'
    }
}

export interface PostHogValidationErrorOptions {
    /** Only code-controlled remediation belongs here; upstream details stay in `detail`. */
    message?: string
    detail: string
    attr: string | undefined
    code: string | undefined
    extra: Record<string, unknown> | undefined
    url: string
    method: string
}

/**
 * Thrown when the PostHog API rejects a request with a `validation_error`
 * body. Carries the structured `extra` payload (if any) so tool handlers can
 * surface information that doesn't fit in a single `detail` line — for
 * example, the HogQL metadata response attached to a failed /query/ call.
 */
export class PostHogValidationError extends Error {
    public readonly detail: string
    public readonly attr: string | undefined
    public readonly code: string | undefined
    public readonly extra: Record<string, unknown> | undefined
    public readonly url: string
    public readonly method: string

    constructor(options: PostHogValidationErrorOptions) {
        super(options.message ?? 'PostHog API validation error. Check the request parameters and try again.')
        this.name = 'PostHogValidationError'
        this.detail = options.detail
        this.attr = options.attr
        this.code = options.code
        this.extra = options.extra
        this.url = options.url
        this.method = options.method
    }
}

/**
 * Thrown when MCP-side schema validation rejects a tool call's input before
 * any handler runs (the exec `call` path). The message is pre-formatted by
 * `formatInputValidationError` and already names the offending field(s), so
 * `handleToolError` returns it verbatim — capturing it as an exception would
 * mint a per-tool error tracking issue for every agent slip-up, the same
 * noise problem the 4xx short-circuit exists to prevent.
 */
export class ToolInputValidationError extends Error {
    /** Value-free descriptors of the rejection for telemetry. */
    public readonly fields: string[]

    constructor(message: string, detail?: { fields?: string[] }) {
        super(message)
        this.name = 'ToolInputValidationError'
        this.fields = detail?.fields ?? []
    }
}

export class ExperimentNotStartedError extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'ExperimentNotStartedError'
    }
}

export type ExecCommandErrorReason =
    | 'unknown_command'
    | 'tool_as_command'
    | 'batched_command'
    | 'unknown_tool'
    | 'deprecated_tool'
    | 'gated_tool'
    | 'missing_scope'
    | 'tool_not_granted'
    | 'invalid_json'
    | 'usage'
    | 'invalid_regex'
    | 'unknown_learn_topic'
    | 'needs_confirmation'
    | 'needs_write_tool'

/**
 * Thrown by the `exec` dispatcher when it rejects a command before any inner
 * tool runs. Typed so these classify as agent mistakes rather than falling
 * through to the `internal` bucket ops alerts on.
 *
 * `message` goes back to the agent verbatim so it can self-correct, but is
 * never captured into analytics — it can echo the caller's tool name or a JSON
 * parser fragment. `$mcp_error_message` is derived from the `reason` enum.
 */
export class ExecCommandError extends Error {
    public readonly reason: ExecCommandErrorReason

    constructor(message: string, reason: ExecCommandErrorReason) {
        super(message)
        this.name = 'ExecCommandError'
        this.reason = reason
    }
}

export interface PostHogApiErrorOptions {
    status: number
    statusText: string
    body: string
    url: string
    method: string
    message?: string
    retryAfterSeconds?: number | null
}

/**
 * Thrown when the PostHog API rejects a request with a non-success status that
 * isn't already handled by a more specific subclass (PostHogPermissionError,
 * PostHogValidationError). Carries the status code so callers can distinguish
 * recoverable agent-input errors (4xx) from genuine service failures (5xx).
 *
 * Background: an LLM agent passing a placeholder UUID to an MCP tool produced
 * a 404, and `handleToolError` captured it as a PostHog exception fingerprinted
 * by tool name — creating a brand-new error tracking issue per tool every time
 * an agent fumbled a parameter. Keying off `status` here lets `handleToolError`
 * short-circuit 4xx without losing visibility into real 5xx failures.
 */
export class PostHogApiError extends Error {
    public readonly status: number
    public readonly statusText: string
    public readonly body: string
    public readonly url: string
    public readonly method: string
    public readonly retryAfterSeconds: number | null

    constructor(options: PostHogApiErrorOptions) {
        super(options.message ?? buildDefaultApiErrorMessage(options))
        this.name = 'PostHogApiError'
        this.status = options.status
        this.statusText = options.statusText
        this.body = options.body
        this.url = options.url
        this.method = options.method
        this.retryAfterSeconds = options.retryAfterSeconds ?? null
    }
}

/** Diagnostic targets omit credentials and query values; never fall back to the raw URL. */
export function formatSafeRequestTarget(url: string): string {
    try {
        const parsed = new URL(url, 'https://diagnostic.invalid')
        return parsed.protocol === 'http:' || parsed.protocol === 'https:'
            ? parsed.pathname
            : '[invalid request target]'
    } catch {
        return '[invalid request target]'
    }
}

function buildDefaultApiErrorMessage(options: PostHogApiErrorOptions): string {
    return `Request failed:\nPath: ${options.method} ${formatSafeRequestTarget(options.url)}\nStatus Code: ${options.status}`
}

export interface PostHogRateLimitErrorOptions {
    body: string
    url: string
    method: string
    retryAfterSeconds: number | null
}

/**
 * Thrown when an HTTP 429 reaches the caller, including after the JSON client's
 * bounded retries. Preserves the server's Retry-After hint for the next attempt.
 */
export class PostHogRateLimitError extends PostHogApiError {
    constructor(options: PostHogRateLimitErrorOptions) {
        const retryHint = options.retryAfterSeconds !== null ? ` Retry after ${options.retryAfterSeconds} seconds.` : ''
        super({
            status: 429,
            statusText: 'Too Many Requests',
            body: options.body,
            url: options.url,
            method: options.method,
            retryAfterSeconds: options.retryAfterSeconds,
            message: `PostHog API rate limit exceeded (429) on ${options.method} ${formatSafeRequestTarget(options.url)}.${retryHint}`,
        })
        this.name = 'PostHogRateLimitError'
    }
}

export interface PostHogRefusalErrorOptions {
    code: string
    body: string
    url: string
    method: string
}

/** A 429 whose `code` names a limit that a retry does not clear. See `getApiRefusalCode`. */
export class PostHogRefusalError extends PostHogApiError {
    public readonly code: string

    constructor(options: PostHogRefusalErrorOptions) {
        super({
            status: 429,
            statusText: 'Too Many Requests',
            body: options.body,
            url: options.url,
            method: options.method,
            message: `PostHog refused ${options.method} ${formatSafeRequestTarget(options.url)} (429, code: ${options.code}). This is a limit on the account or project, not an API rate limit, so sending the same request again does not help. The reason below says what to change.`,
        })
        this.name = 'PostHogRefusalError'
        this.code = options.code
    }
}

// The scout run gates in `products/signals/backend/scout_harness/run_gates.py` whose limit a short wait does not clear.
// A 429 code that is not listed here stays a rate limit, because other endpoints send a code with a limit that
// refills, for example `agent_run_rate_limited` and `workflow_cooldown`, and a retry is correct for those.
const REFUSAL_CODES = new Set(['scout_spend_limit_reached', 'daily_run_budget', 'daily_report_limit', 'quota_limited'])

/** A refusal sends no Retry-After, because waiting does not clear a spent budget. A 429 with one stays a rate limit. */
export function getApiRefusalCode(status: number, body: string, retryAfterSeconds: number | null): string | undefined {
    if (status !== 429 || retryAfterSeconds !== null) {
        return undefined
    }
    const { code } = parseApiErrorIdentifiers(body)
    return code && REFUSAL_CODES.has(code) ? code : undefined
}

/** True for an error raised by a request deadline, as opposed to a cancellation or a network fault. */
export function isTimeoutError(error: unknown): boolean {
    return error instanceof Error && error.name === 'TimeoutError'
}

export interface PostHogTransportErrorOptions {
    url: string
    method: string
    attempts: number
    /**
     * Whether another attempt is safe. True only for a method that applies
     * nothing upstream. A failed write can still have reached the handler, so
     * a repeat of one could apply the same work twice.
     */
    retryable: boolean
    cause: unknown
}

/**
 * Thrown when a request to the PostHog API produced no usable response: the
 * connection failed, dropped, or the body read was cut short. On a retryable
 * method the client already repeated the call, so this error means the retry
 * budget is spent.
 */
export class PostHogTransportError extends Error {
    public readonly retryable: boolean
    public readonly url: string
    public readonly method: string
    public readonly attempts: number
    /** True when the request hit the client's deadline instead of failing to connect. */
    public readonly timedOut: boolean
    /**
     * Names and codes from the cause chain, such as `TypeError > Error(ECONNREFUSED)`, for our
     * logs and error tracking. It is not in `message`, and it never holds the cause's own text.
     */
    public readonly failure: string

    constructor(options: PostHogTransportErrorOptions) {
        const advice = options.retryable
            ? 'The request applies nothing upstream, so it is safe to retry.'
            : 'The request may have been applied upstream, so check the state before you send it again.'
        super(
            `Could not reach the PostHog API on ${options.method} ${formatSafeRequestTarget(options.url)} after ${options.attempts} attempt${options.attempts === 1 ? '' : 's'}. ${advice}`
        )
        this.name = 'PostHogTransportError'
        this.retryable = options.retryable
        this.url = options.url
        this.method = options.method
        this.attempts = options.attempts
        // A forwarded request nests the local transport error, so look through the cause chain.
        this.timedOut = hasTimeoutCause(options.cause)
        this.failure = describeTransportCause(options.cause)
    }
}

const SAFE_ERROR_LABEL = /^[A-Za-z][\w.-]{0,63}$/

/** Summarizes a transport cause by error names and codes only. Messages can hold headers or URL secrets. */
export function describeTransportCause(cause: unknown): string {
    const parts: string[] = []
    let current: unknown = cause
    const seen = new Set<unknown>()
    while (current && !seen.has(current) && parts.length < 5) {
        seen.add(current)
        if (!(current instanceof Error)) {
            parts.push(typeof current)
            break
        }
        // The client wraps each attempt's failure, and that error keeps no `cause` to walk.
        if (current instanceof PostHogTransportError) {
            parts.push(current.failure)
            break
        }
        const name = SAFE_ERROR_LABEL.test(current.name) ? current.name : 'Error'
        const code = (current as Error & { code?: unknown }).code
        parts.push(typeof code === 'string' && SAFE_ERROR_LABEL.test(code) ? `${name}(${code})` : name)
        current = (current as Error & { cause?: unknown }).cause
    }
    return parts.join(' > ') || 'unknown'
}

export function findTransportError(error: unknown): PostHogTransportError | undefined {
    let current: unknown = error
    const seen = new Set<unknown>()
    while (current && !seen.has(current)) {
        if (current instanceof PostHogTransportError) {
            return current
        }
        seen.add(current)
        current = current instanceof Error ? (current as Error & { cause?: unknown }).cause : undefined
    }
    return undefined
}

/**
 * Parses a Retry-After header into whole seconds. Returns null for missing
 * headers, HTTP-date values, and invalid delay values.
 */
export function parseRetryAfterSeconds(header: string | null): number | null {
    if (!header || !/^\d+$/.test(header.trim())) {
        return null
    }
    const seconds = Number(header)
    return Number.isSafeInteger(seconds) ? seconds : null
}

export interface PostHogPermissionErrorOptions {
    detail: string
    missingScope?: string | undefined
    missingScopes?: string[] | undefined
    challengeScopes?: string[] | undefined
    url: string
    method: string
    remediation?: string | undefined
    reason?: string | undefined
}

/**
 * Thrown when the PostHog API rejects a request with HTTP 403 `permission_denied`.
 * Preserves the missing scope (when present) so the MCP layer can surface an
 * actionable remediation message instead of a generic failure.
 */
export class PostHogPermissionError extends Error {
    public readonly detail: string
    /** The first of `missingScopes`. */
    public readonly missingScope: string | undefined
    public readonly missingScopes: string[] | undefined
    /** From the API's `insufficient_scope` challenge, which it sends only for a step-up token. */
    public readonly challengeScopes: string[] | undefined
    public readonly url: string
    public readonly method: string
    public readonly remediation: string | undefined
    public readonly reason: string | undefined

    constructor(options: PostHogPermissionErrorOptions) {
        const missingScopes = options.missingScopes ?? (options.missingScope ? [options.missingScope] : undefined)
        const missingScope = missingScopes?.[0]
        const message = missingScope ? `Missing PostHog API scope: '${missingScope}'` : 'PostHog API permission denied'
        super(message)
        this.name = 'PostHogPermissionError'
        this.detail = options.detail
        this.missingScope = missingScope
        this.missingScopes = missingScopes
        this.challengeScopes = options.challengeScopes
        this.url = options.url
        this.method = options.method
        this.remediation = options.remediation
        this.reason = options.reason
    }

    get requiredScopes(): string[] | undefined {
        if (this.challengeScopes?.length) {
            return this.challengeScopes
        }
        return this.missingScopes
    }
}

/**
 * Creates an Error that wraps another error as its `cause`.
 * The tsconfig targets ES2021, which doesn't expose the ErrorOptions overload,
 * so set `cause` manually after construction. At runtime (Node 18+ / CF Workers)
 * the property still participates in cause-walking helpers like
 * `findPostHogPermissionError`.
 */
export function wrapError(message: string, cause: unknown): Error {
    const err = new Error(message) as Error & { cause?: unknown }
    err.cause = cause
    return err
}

const PERSONAL_API_KEY_DOCS_URL = 'https://posthog.com/docs/api#how-to-authenticate-with-the-posthog-api'

// Keyed by the reasons `BillingRoleDenied` in ee/api/billing.py sends. Another call does not change a role, so the
// agent stops. A billing denial with no reason, such as a project filter, stays generic because a retry can succeed.
// Only the `/api/billing/` routes send these reasons, and they read the organization of the user's current project in
// the PostHog app, not the organization the MCP has selected. So the stop names only the tools on those routes.
const BILLING_ROLE_DENIAL_STOP_INSTRUCTIONS = new Map<string, string>([
    [
        'billing_usage_spend_access_required',
        'Do not call billing-usage-get, billing-spend-get, or billing-overview-get again.',
    ],
    ['billing_access_required', 'Do not call billing-overview-get again.'],
])

export function formatPermissionErrorMessage(error: PostHogPermissionError): string {
    const callTarget =
        error.method && error.url ? `${error.method} ${formatSafeRequestTarget(error.url)}` : 'this MCP request'
    if (error.remediation) {
        return [error.message, '', error.remediation].join('\n')
    }
    if (error.missingScopes?.length) {
        const scopes = error.missingScopes.map((scope) => `'${scope}'`).join(', ')
        const noun = error.missingScopes.length === 1 ? 'scope' : 'scopes'
        return [
            `Missing PostHog API ${noun}: ${scopes}`,
            '',
            `The API key or OAuth token the MCP uses is missing the ${scopes} ${noun}, which ${error.missingScopes.length === 1 ? 'is' : 'are'} required to call ${callTarget}.`,
            '',
            `To fix: add the ${scopes} ${noun} to that credential. For a Personal API key, edit it in PostHog (User settings → Personal API keys). For an OAuth connection, reconnect the MCP and approve the ${noun}.`,
            '',
            'If the user wants every MCP tool to work with a Personal API key, the "MCP Server" scope preset adds every scope the MCP uses. It also gives the key write access to each of them, which is a much bigger change.',
            '',
            `See: ${PERSONAL_API_KEY_DOCS_URL}`,
        ].join('\n')
    }

    // The backend sends this reason when a token restricted to some projects calls an organization endpoint.
    if (
        error.reason === 'organization_access_required' ||
        // A self-hosted PostHog from before the reason sends only this detail, so the text match stays
        // for those servers. Delete it when the MCP stops supporting them.
        // nosemgrep: mcp-reads-api-error-fields-not-text
        error.detail.includes('API keys with scoped projects are only supported on project-based endpoints')
    ) {
        return [
            'PostHog API permission denied',
            '',
            `The request to ${callTarget} was rejected with HTTP 403. This is an organization endpoint, and your API key or OAuth token is limited to specific projects. More project access does not fix this.`,
            '',
            'To fix: use a Personal API key or OAuth token with organization access. In PostHog, open User settings → Personal API keys and set the key access to "All access" or "Organizations" (with this organization), not "Projects".',
            '',
            `See: ${PERSONAL_API_KEY_DOCS_URL}`,
        ].join('\n')
    }

    const billingStopInstruction = error.reason ? BILLING_ROLE_DENIAL_STOP_INSTRUCTIONS.get(error.reason) : undefined
    if (billingStopInstruction) {
        return [
            'PostHog API permission denied',
            '',
            `The request to ${callTarget} was rejected with HTTP 403. The user's role does not give this billing access in the organization of their current project in the PostHog app. Another call, another API key or OAuth token for the same user, or more scopes do not fix this.`,
            '',
            `${billingStopInstruction} These tools read that organization, not the one the MCP has selected, so switch-organization does not change the result. Call them again only if the user says that their access changed or that they changed their current project in the PostHog app.`,
            '',
            'Tell the user that someone with billing access in the organization of their current project, such as an owner, can run this request or change their role.',
        ].join('\n')
    }

    return [
        'PostHog API permission denied',
        '',
        `The request to ${callTarget} was rejected with HTTP 403. Verify that your API key, OAuth token, and user account have access to this project.`,
    ].join('\n')
}

// Literal message shape produced by `new PostHogPermissionError({...})`. We
// reconstruct from this when the error has crossed a boundary that strips
// `cause` and the custom subclass prototype — see the fallback in
// `findPostHogPermissionError` for the full reasoning.
const MISSING_SCOPE_MESSAGE_PATTERN = /Missing PostHog API scope: ['"]([^'"]+)['"]/

/**
 * Walk `Error.cause` chains to find a wrapped PostHogPermissionError.
 * Tool-level wrappers (e.g. `throw new Error("Failed to X: ...", { cause })`)
 * hide the underlying permission error, so callers must unwrap before acting.
 *
 * Fallback for the Cloudflare Durable Object RPC boundary: errors thrown
 * inside the DO arrive in the worker as plain Errors — `cause`, the
 * PostHogPermissionError prototype, and any custom own-properties have all
 * been stripped by the cross-isolate serializer, leaving just `name`,
 * `message`, and `stack`. Without this fallback, a permission error from
 * `_fetchUser` (or any other init-time API call) gets mapped to an opaque
 * 500 in `onCatchErrorHandler` and OAuth-aware MCP clients never see the
 * 403 + `WWW-Authenticate: insufficient_scope` they need to re-consent.
 *
 * The literal `Missing PostHog API scope: 'X'` shape produced by the
 * `PostHogPermissionError` constructor is the one piece of information that
 * does survive — we re-synthesize a typed error from it. `url`/`method`
 * are not recoverable from the message alone; `formatPermissionErrorMessage`
 * handles the empty case.
 */
export function findPostHogPermissionError(error: unknown): PostHogPermissionError | undefined {
    let current: unknown = error
    const seen = new Set<unknown>()
    while (current && !seen.has(current)) {
        if (current instanceof PostHogPermissionError) {
            return current
        }
        seen.add(current)
        current = current instanceof Error ? (current as Error & { cause?: unknown }).cause : undefined
    }

    if (error instanceof Error && typeof error.message === 'string') {
        const match = MISSING_SCOPE_MESSAGE_PATTERN.exec(error.message)
        if (match) {
            const missingScope = match[1]!
            return new PostHogPermissionError({
                detail: `API key missing required scope '${missingScope}'`,
                missingScope,
                url: '',
                method: '',
            })
        }
    }

    return undefined
}

/**
 * Walks `Error.cause` chains to find a wrapped PostHogApiError or
 * PostHogValidationError. Tool-level wrappers (e.g. `throw new Error("Failed
 * to X: ...", { cause })`) hide the underlying typed error, so callers must
 * unwrap before classifying the failure.
 */
export function findRecoverableApiError(error: unknown): PostHogApiError | PostHogValidationError | undefined {
    let current: unknown = error
    const seen = new Set<unknown>()
    while (current && !seen.has(current)) {
        if (current instanceof PostHogApiError || current instanceof PostHogValidationError) {
            return current
        }
        seen.add(current)
        current = current instanceof Error ? (current as Error & { cause?: unknown }).cause : undefined
    }
    return undefined
}

/**
 * PostHog's own reason for refusing a request: the DRF `detail` or a top-level `message`, with the field
 * for a validation error, and never a raw body. The reason can repeat values from the request, so error messages
 * leave it out. The hosted server returns it to the agent that sent the request. The CLI prints it
 * only outside CI, because CI logs are often public.
 */
export function serverDetailOf(error: unknown): string | undefined {
    let current: unknown = error
    const seen = new Set<unknown>()
    while (current && !seen.has(current)) {
        if (current instanceof PostHogValidationError) {
            return current.attr ? `${current.detail} (field: ${current.attr})` : current.detail
        }
        if (current instanceof PostHogPermissionError) {
            return current.detail
        }
        if (current instanceof PostHogApiError) {
            return drfDetail(current.body)
        }
        seen.add(current)
        current = current instanceof Error ? (current as Error & { cause?: unknown }).cause : undefined
    }
    return undefined
}

// Analytics-safe shapes: a snake_case code and a DRF field path. Anything else in the body is
// free text that can hold caller input, so it never reaches analytics.
const API_ERROR_CODE_PATTERN = /^[a-z][a-z0-9_]{0,63}$/
const API_ERROR_ATTR_PATTERN = /^[A-Za-z][A-Za-z0-9_]{0,127}$/

export interface ApiErrorIdentifiers {
    code?: string
    attr?: string
}

/**
 * The machine-readable `code` and field `attr` of an API error body, for analytics. Reads a top-level
 * object or the first item of a list, and keeps a value only when it looks like an identifier.
 * `detail`, `message` and every other field are never read.
 */
export function parseApiErrorIdentifiers(body: string): ApiErrorIdentifiers {
    let parsed: unknown
    try {
        parsed = JSON.parse(body)
    } catch {
        return {}
    }
    const source = Array.isArray(parsed) ? parsed[0] : parsed
    if (source === null || typeof source !== 'object') {
        return {}
    }
    const { code, attr } = source as { code?: unknown; attr?: unknown }
    return {
        ...(typeof code === 'string' && API_ERROR_CODE_PATTERN.test(code) ? { code } : {}),
        ...(typeof attr === 'string' && API_ERROR_ATTR_PATTERN.test(attr) ? { attr } : {}),
    }
}

export function getApiLimitErrorType(error: PostHogApiError): 'rate_limited' | 'memory_limit' | undefined {
    if (error.status === 429 && getApiRefusalCode(error.status, error.body, error.retryAfterSeconds) === undefined) {
        return 'rate_limited'
    }
    if (error.status === 503) {
        const { code } = parseApiErrorIdentifiers(error.body)
        if (code === 'clickhouse_at_capacity' || code === 'query_ran_concurrently' || code === 'query_capacity') {
            return 'rate_limited'
        }
    }
    if (error.status === 513 && parseApiErrorIdentifiers(error.body).code === 'clickhouse_memory_limit_exceeded') {
        return 'memory_limit'
    }
    return undefined
}

export function isExpectedApiError(error: unknown): boolean {
    const apiError = findRecoverableApiError(error)
    if (apiError instanceof PostHogApiError) {
        return (
            (apiError.status >= 400 && apiError.status < 500) ||
            getApiLimitErrorType(apiError) !== undefined ||
            isClickHouseQueryTimeout(apiError)
        )
    }
    return apiError instanceof PostHogValidationError || findPostHogPermissionError(error) !== undefined
}

function isClickHouseQueryTimeout(error: PostHogApiError): boolean {
    return error.status === 504 && parseApiErrorIdentifiers(error.body).code === 'query_timeout'
}

/**
 * The reason from a DRF `detail`, else from a top-level `message` (some endpoints answer
 * `{"message", "code"}`). A `code` that looks like an identifier is appended. No other field is read.
 */
function drfDetail(body: string): string | undefined {
    let parsed: unknown
    try {
        parsed = JSON.parse(body)
    } catch {
        return undefined
    }
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return undefined
    }
    const { detail, message, code } = parsed as { detail?: unknown; message?: unknown; code?: unknown }
    if (typeof detail === 'string' && detail) {
        return detail
    }
    if (typeof message === 'string' && message) {
        return typeof code === 'string' && API_ERROR_CODE_PATTERN.test(code) ? `${message} (code: ${code})` : message
    }
    return undefined
}

// The reason can quote text that someone other than the caller wrote, such as notebook content, so
// it reaches the agent fenced as data and never as instructions.
export function withServerDetail(message: string, error: unknown): string {
    const detail = serverDetailOf(error)
    if (!detail) {
        return message
    }
    const fenced = withInformationalResponse(
        { detail },
        'posthog-error-detail',
        "It holds PostHog's reason for refusing the request."
    )
    return `${message}\n\n${fenced[POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]}`
}

/** True when the error or any error in its `cause` chain came from a request deadline. Tools that
 *  rethrow through `wrapError` keep the timeout in `cause`. */
export function hasTimeoutCause(error: unknown): boolean {
    let current: unknown = error
    const seen = new Set<unknown>()
    while (current && !seen.has(current)) {
        if (isTimeoutError(current) || (current instanceof PostHogTransportError && current.timedOut)) {
            return true
        }
        seen.add(current)
        current = current instanceof Error ? (current as Error & { cause?: unknown }).cause : undefined
    }
    return false
}

/**
 * Handles tool errors and returns a structured error message.
 * Any errors that originate from the tool SHOULD be reported inside the result
 * object, with `isError` set to true, _not_ as an MCP protocol-level error
 * response. Otherwise, the LLM would not be able to see that an error occurred
 * and self-correct.
 *
 * @param error - The error object.
 * @param tool - Tool that caused the error.
 * @param distinctId - User's distinct ID for tracking.
 * @param sessionId - Session UUID for tracking.
 *
 * @returns A structured error message.
 */
export function handleToolError(
    error: any,
    tool?: string,
    distinctId?: string,
    sessionUuid?: string,
    suppressAnalytics = false
): CallToolResult {
    const toolName = tool || 'unknown'

    // Recoverable: expected agent or user state, not a bug — no project picked,
    // input the schema rejected, a mistyped exec command. Each of these classes
    // pre-formats a message the agent can self-correct from, so return it verbatim
    // and skip exception capture, which would mint an issue per slip-up.
    if (
        error instanceof MissingProjectContextError ||
        error instanceof MissingOrganizationContextError ||
        error instanceof PinnedContextSwitchError ||
        error instanceof ToolInputValidationError ||
        error instanceof ExecCommandError ||
        (error instanceof MCPToolResultError &&
            ['validation', 'permission', 'memory_limit', 'rate_limited'].includes(error.errorType))
    ) {
        return {
            content: [
                {
                    type: 'text',
                    text: `Error: [${toolName}]: ${error.message}`,
                },
            ],
            isError: true,
        }
    }

    const apiError = findRecoverableApiError(error)
    if (apiError && isExpectedApiError(apiError)) {
        // A transient limit clears by rerunning the same request, so it skips the endpoint's narrow-the-query hint.
        const retryHint =
            apiError instanceof PostHogApiError
                ? getToolRecoveryHint(
                      getApiLimitErrorType(apiError) === 'rate_limited'
                          ? { status: apiError.status, retryAfterSeconds: apiError.retryAfterSeconds }
                          : apiError
                  )
                : undefined
        const message = retryHint ? `${apiError.message}\n\n${retryHint}` : apiError.message
        return {
            content: [{ type: 'text', text: `Error: [${toolName}]: ${withServerDetail(message, apiError)}` }],
            isError: true,
        }
    }
    const permissionError = findPostHogPermissionError(error)
    if (permissionError) {
        return {
            content: [
                {
                    type: 'text',
                    text: `Error: [${toolName}]: ${withServerDetail(formatPermissionErrorMessage(permissionError), permissionError)}`,
                },
            ],
            isError: true,
        }
    }

    const mcpError =
        error instanceof MCPToolError
            ? error
            : new MCPToolError(error instanceof Error ? error.message : String(error), toolName, error)

    const properties: Record<string, any> = {
        team: 'growth',
        tool: mcpError.tool,
        is_mcp_tool_error: error instanceof MCPToolError,
        suppress_analytics: suppressAnalytics,
        $exception_fingerprint: mcpError.tool,
        transport_failure: findTransportError(error)?.failure,
    }

    if (sessionUuid) {
        properties.$session_id = sessionUuid
    }

    try {
        getPostHogClient().captureException(mcpError, { distinctId, properties })
    } catch {
        // Never let observability break the request.
    }

    // A 5xx returns an opaque server body the agent can't act on. When the
    // failed endpoint has a known recovery path (e.g. a logs query that scanned
    // too much data), append a short "here's how to recover" footer so the agent
    // narrows and retries instead of re-issuing the same failing call.
    const recoveryHint = apiError instanceof PostHogApiError ? getToolRecoveryHint(apiError) : undefined

    return {
        content: [
            {
                type: 'text',
                text: `Error: [${mcpError.tool}]: ${mcpError.message}${recoveryHint ? `\n\n${recoveryHint}` : ''}`,
            },
        ],
        isError: true,
    }
}
