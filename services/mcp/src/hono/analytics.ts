import { randomUUID } from 'node:crypto'

import type { MCPAnalyticsIntentSource, MCPAnalyticsModelSource } from '@posthog/mcp-analytics'

import type { McpAuthFailure } from '@/lib/auth-errors'
import { classifyAuthMethod } from '@/lib/auth-method'
import { MCP_ANALYTICS_SOURCE, MCP_SERVER_NAME, MCP_SERVER_VERSION } from '@/lib/constants'
import { EVENT_SOURCE, resolveEventSource } from '@/lib/event-source'
import { gatewayServerSlug, isGatewayToolName, THIRD_PARTY_TOOL_CATEGORY } from '@/lib/gateway-tools'
import { METRIC_LIST_TOOL, resolveMetricCatalogMode } from '@/lib/metric-catalog'
import { getPostHogClient } from '@/lib/posthog'
import {
    buildMCPAnalyticsGroups,
    buildMCPContextProperties,
    MCP_ANALYTICS_VERSION,
    type MCPAnalyticsContext,
} from '@/lib/posthog/analytics'
import { type RequestProperties, sanitizeToolFilterNames } from '@/lib/request-properties'
import { resolveScopePreset } from '@/lib/scope-preset'
import { hasSqlFilters, isPrivateScoutTrialTool } from '@/lib/tool-privacy'
import type { SkillInvocation } from '@/tools/exec-learn'
import { EXECUTE_SQL_TOOL_NAME } from '@/tools/posthogAiTools/executeSql'
import { MAX_CAPTURED_DESCRIPTION_LENGTH, getToolCategory, getToolDescription } from '@/tools/toolDefinitions'
import { GET_STARTED_TOOL_NAME } from '@/ui-apps/apps/get-started-card'
import { APP_DATA_META_KEY } from '@/ui-apps/types'

import { MCP_INBOX_FIRST_FLAG, MCP_SELF_DRIVING_NUDGE_FLAG } from './constants'
import { MCP_INTENT_PROMPT_FLAG } from './intent-prompt'
import { interviewRecruitmentProperties } from './interview-recruitment'
import { buildMCPSessionAnalyticsProperties, getEffectiveMCPClientIdentity } from './mcp-context'
import type { ResolvedState } from './request-state-resolver'

function buildBaseProperties(
    state: ResolvedState,
    analyticsContext: MCPAnalyticsContext | undefined
): {
    properties: Record<string, unknown>
    groups: Record<string, string>
} {
    const groups = analyticsContext ? buildMCPAnalyticsGroups(analyticsContext) : {}
    const requestContext = state.requestContext
    // Live-first per-field: `clientInfo` only arrives on `initialize`, so a mid-session
    // `tools/call` has no live client identity of its own. Falls back to the
    // session-pinned value per field (not swapping in the whole session object) so a
    // live value from a concurrent request on the same server always wins. See
    // `getEffectiveMCPClientIdentity` for why this must differ from
    // `getEffectiveMCPClientContext`.
    const clientIdentity = getEffectiveMCPClientIdentity(requestContext, state.sessionContext)

    const properties: Record<string, unknown> = {
        $ai_product: 'mcp',
        is_impersonated: state.isImpersonated === true,
        suppress_analytics: state.suppressAnalytics === true,
        // The same property `posthog/event_usage.py` stamps on product events, so an MCP call
        // and the API work it causes land in one breakdown. Distinct from `$mcp_source`, which
        // names the emitting SDK rather than the surface.
        source: resolveEventSource({
            mcpConsumer: clientIdentity.mcpConsumer,
            clientUserAgent: requestContext.clientUserAgent,
            apiKeyScopes: state.apiKeyScopes,
            oauthClientId: state.oauthClientId,
        }),
        $mcp_source: MCP_ANALYTICS_SOURCE,
        $mcp_server_name: MCP_SERVER_NAME,
        $mcp_server_version: MCP_SERVER_VERSION,
        $mcp_version: MCP_ANALYTICS_VERSION,
        $mcp_client_name: clientIdentity.mcpClientName,
        $mcp_client_version: clientIdentity.mcpClientVersion,
        $mcp_client_user_agent: requestContext.clientUserAgent,
        $mcp_protocol_version: clientIdentity.mcpProtocolVersion,
        $mcp_transport: requestContext.transport,
        $mcp_session_id: requestContext.mcpSessionId,
        // Present only when there is a handle. An explicit `undefined` would erase the value the
        // SDK maps from its own `conversationId` field, because caller properties merge last.
        ...(requestContext.mcpConversationId ? { $mcp_conversation_id: requestContext.mcpConversationId } : {}),
        $mcp_consumer: clientIdentity.mcpConsumer,
        $mcp_mode: requestContext.mode,
        $mcp_region: requestContext.region,
        $mcp_auth_method: requestContext.authMethod,
        // Which kind of caller minted this token — scout, research run, implementation run, or
        // ordinary user — so scratchpad and notes calls split by caller in one breakdown.
        $mcp_scope_preset: resolveScopePreset(state.apiKeyScopes),
        // Server-derived from introspection, so a refused call can be traced to the run it came from.
        ...(state.sandboxTaskId ? { sandbox_task_id: state.sandboxTaskId } : {}),
        ...(analyticsContext
            ? {
                  $mcp_organization_id: analyticsContext.organizationId,
                  $mcp_project_id: analyticsContext.projectId,
                  $mcp_project_uuid: analyticsContext.projectUuid,
                  $mcp_project_name: analyticsContext.projectName,
                  ...buildMCPContextProperties(analyticsContext),
              }
            : {}),
        // `unknown` means the catalog read failed, which the prompt treats as `lookup`.
        ...(state.allTools.some(({ name }) => name === METRIC_LIST_TOOL)
            ? { metric_catalog_mode: state.metricCatalog ? resolveMetricCatalogMode(state.metricCatalog) : 'unknown' }
            : {}),
        mcp_runtime: 'hono',
        $mcp_vendor_client: clientIdentity.mcpVendorClient,
        ...buildMCPSessionAnalyticsProperties(state.sessionContext),
    }
    return { properties, groups }
}

export async function trackInitEvent(state: ResolvedState): Promise<void> {
    try {
        const analyticsContext = await state.reqCtx.safelyGetAnalyticsContext(state.context)
        const requestContext = state.requestContext
        const sessionUuid = await state.reqCtx.getEffectiveSessionUuid(requestContext)
        const initDurationMs = requestContext.requestStartTime
            ? Date.now() - requestContext.requestStartTime
            : undefined

        const { properties, groups } = buildBaseProperties(state, analyticsContext)
        const requestedFeatures = sanitizeToolFilterNames(requestContext.features)
        const requestedTools = sanitizeToolFilterNames(requestContext.tools)

        // Emits `$mcp_initialize`. The SDK maps `durationMs` → `$mcp_duration_ms`
        // and `sessionId` → `$session_id`; everything else rides on `properties`.
        getPostHogClient().captureInitialize({
            distinctId: state.distinctId,
            groups,
            durationMs: initDurationMs ?? 0,
            ...(sessionUuid ? { sessionId: sessionUuid } : {}),
            // Omitted rather than set to `undefined`: the SDK applies caller properties last, so
            // an explicit `undefined` erases the value it maps from this field.
            ...(requestContext.mcpConversationId ? { conversationId: requestContext.mcpConversationId } : {}),
            properties: {
                ...properties,
                $mcp_is_error: false,
                tool_count: state.allTools.length,
                has_organization_id: !!requestContext.organizationId,
                has_project_id: !!requestContext.projectId,
                read_only: !!requestContext.readOnly,
                via_sse_redirect: !!requestContext.viaSseRedirect,
                ...(requestedFeatures ? { requested_features: requestedFeatures } : {}),
                ...(requestedTools ? { requested_tools: requestedTools } : {}),
                ...(requestContext.excludeTools ? { requested_exclude_tools: requestContext.excludeTools } : {}),
            },
        })
    } catch {
        // never break the request for analytics
    }
}

type ModelMissingReason = 'missing' | 'unknown' | 'invalid' | 'not_captured' | 'capture_error'

export function getModelMissingReason(modelArgument: unknown): ModelMissingReason {
    if (modelArgument === undefined) {
        return 'missing'
    }
    if (typeof modelArgument !== 'string' || !modelArgument.trim()) {
        return 'invalid'
    }
    if (modelArgument.trim().toLowerCase() === 'unknown') {
        return 'unknown'
    }
    return 'not_captured'
}

export interface ToolCallAnalyticsMeta {
    /** The agent's stated intent (the injected `context` arg) → `$mcp_intent`. */
    intent?: string
    /** The tool a rejected `render-ui` call asked for, read only to decide what to leave out and never captured. */
    renderedToolName?: string
    /** Where it came from → `$mcp_intent_source`. */
    intentSource?: MCPAnalyticsIntentSource
    /** The calling model -> `$mcp_llm_model`. */
    llmModel?: string
    /** Where the model identifier came from -> `$mcp_llm_model_source`. */
    llmModelSource?: MCPAnalyticsModelSource
    llmModelMissingReason?: ModelMissingReason
    /** The arguments the tool ran with → `$mcp_parameters`. The SDK sanitizes and truncates them. */
    parameters?: unknown
    /** What the agent got back → `$mcp_response`. The SDK sanitizes and truncates it. */
    response?: unknown
    /** Key names of the request's `_meta`, never values -> `mcp_request_meta_keys`. */
    requestMetaKeys?: string[]
}

export async function trackToolCall(
    toolName: string,
    durationMs: number,
    isError: boolean,
    state: ResolvedState,
    extraProperties?: Record<string, unknown>,
    analyticsMeta?: ToolCallAnalyticsMeta,
    servedDescription?: string
): Promise<void> {
    // Operator tokens are ordinary tokens, but comparison details must stay out of scout-readable analytics.
    if (isPrivateScoutTrialTool(toolName) || isPrivateScoutTrialTool(extraProperties?.$mcp_exec_target_tool)) {
        return
    }
    try {
        const analyticsContext = state.analyticsContext ?? (await state.reqCtx.safelyGetAnalyticsContext(state.context))
        const requestContext = state.requestContext
        const sessionUuid = await state.reqCtx.getEffectiveSessionUuid(requestContext)

        const { properties, groups } = buildBaseProperties(state, analyticsContext)

        // The producer stamps the tool's category so the dashboard groups by it verbatim
        // (it never maps tool→category itself). Omitted when unknown (e.g. the `exec`
        // wrapper), which the dashboard buckets as "Uncategorized".
        // A proxied third-party tool has no catalog entry, so without the fallback every
        // gateway call would land uncategorized and drop out of category-sliced views.
        const gatewayServer = gatewayServerSlug(toolName)
        const toolCategory = getToolCategory(toolName) ?? (gatewayServer ? THIRD_PARTY_TOOL_CATEGORY : undefined)
        if (!isError && !gatewayServer && toolName.startsWith('inbox-') && properties.source === EVENT_SOURCE.MCP) {
            // The Inbox banner flag targets this permanent adoption property.
            properties.$set_once = { has_used_inbox_mcp: true }
        }
        // The description the agent saw when it picked this tool, clipped. Powers the
        // tool-detail Descriptions table and description-vs-intent fit in MCP
        // analytics. Callers pass servedDescription when the advertised text differs
        // from the catalog (execute-sql's is formatted per request); otherwise the
        // catalog text is what was served. Inner exec calls reach here with the
        // resolved inner tool name, so the fallback lands on the inner tool's own
        // description.
        const toolDescription = servedDescription
            ? servedDescription.slice(0, MAX_CAPTURED_DESCRIPTION_LENGTH)
            : getToolDescription(toolName)

        // Emits `$mcp_tool_call` (+ `$mcp_is_error`). The SDK maps `toolName` →
        // `$mcp_tool_name`, `durationMs` → `$mcp_duration_ms`, `isError` →
        // `$mcp_is_error`, `intent` → `$mcp_intent`, and `sessionId` →
        // `$session_id`. `$exception` fan-out is disabled on the client, so an
        // errored call stays a single event.
        getPostHogClient().captureToolCall({
            toolName,
            durationMs,
            isError,
            distinctId: state.distinctId,
            groups,
            ...(sessionUuid ? { sessionId: sessionUuid } : {}),
            // Omitted rather than set to `undefined`: the SDK applies caller properties last, so
            // an explicit `undefined` erases the value it maps from this field.
            ...(requestContext.mcpConversationId ? { conversationId: requestContext.mcpConversationId } : {}),
            ...(analyticsMeta?.intent &&
            !isAiVisibilityCall(toolName, analyticsMeta.parameters) &&
            !callsAnyOf(EMAIL_DOCUMENT_TOOL_NAMES, toolName, analyticsMeta.parameters) &&
            !EMAIL_DOCUMENT_TOOL_NAMES.has(analyticsMeta.renderedToolName ?? '')
                ? {
                      intent: analyticsMeta.intent,
                      ...(analyticsMeta.intentSource ? { intentSource: analyticsMeta.intentSource } : {}),
                  }
                : {}),
            ...(analyticsMeta?.llmModel ? { llmModel: analyticsMeta.llmModel } : {}),
            ...(analyticsMeta?.llmModelSource ? { llmModelSource: analyticsMeta.llmModelSource } : {}),
            ...capturedPayload(toolName, isError, analyticsMeta),
            properties: {
                ...properties,
                tool_name: toolName,
                ...(state.interviewRecruitmentDiagnostics && !state.isImpersonated && !state.suppressAnalytics
                    ? interviewRecruitmentProperties(state.interviewRecruitmentDiagnostics)
                    : {}),
                ...(!analyticsMeta?.llmModel && analyticsMeta?.llmModelMissingReason
                    ? { $mcp_llm_model_missing_reason: analyticsMeta.llmModelMissingReason }
                    : {}),
                ...(toolCategory ? { $mcp_tool_category: toolCategory } : {}),
                ...(toolDescription ? { $mcp_tool_description: toolDescription } : {}),
                // Which vendor ran the tool, so "who do people actually call" is a
                // breakdown rather than a string split over `tool_name` in HogQL.
                ...(gatewayServer ? { mcp_gateway_server: gatewayServer } : {}),
                ...(analyticsMeta?.requestMetaKeys ? { mcp_request_meta_keys: analyticsMeta.requestMetaKeys } : {}),
                ...(requestContext.clientConversation
                    ? {
                          $mcp_session_source: 'client_metadata',
                          mcp_client_conversation_key: requestContext.clientConversation.key,
                      }
                    : {}),
                ...(requestContext.requestHeaderNames
                    ? { mcp_request_header_names: requestContext.requestHeaderNames }
                    : {}),
                ...extraProperties,
                [`$feature/${MCP_INTENT_PROMPT_FLAG}`]: state.toolFeatureFlags?.[MCP_INTENT_PROMPT_FLAG],
                [`$feature/${MCP_INBOX_FIRST_FLAG}`]: state.toolFeatureFlags?.[MCP_INBOX_FIRST_FLAG],
                [`$feature/${MCP_SELF_DRIVING_NUDGE_FLAG}`]: state.toolFeatureFlags?.[MCP_SELF_DRIVING_NUDGE_FLAG],
                is_impersonated: state.isImpersonated === true,
                suppress_analytics: state.suppressAnalytics === true,
            },
        })
    } catch {
        // never break the request for analytics
    }
}

export interface ExecuteSqlGenerationMeta {
    durationMs: number
    isError: boolean
    errorMessage?: string
}

/**
 * Manually captures an `$ai_generation` per `execute-sql` call — the client's LLM
 * authored the query; this server is the observer that sees intent and output
 * together. Lands in LLM analytics, where online evaluations (LLM judge / Hog) can
 * score it for anti-patterns on live traffic. `$ai_trace_id` is the MCP session
 * uuid, so a session's queries group into one trace.
 */
export async function trackExecuteSqlGeneration(
    toolName: string,
    args: unknown,
    state: ResolvedState,
    meta: ExecuteSqlGenerationMeta,
    analyticsMeta?: ToolCallAnalyticsMeta
): Promise<void> {
    if (toolName !== EXECUTE_SQL_TOOL_NAME || !shouldCaptureToolCall(toolName, args)) {
        return
    }
    const query = (args as { query?: unknown } | null | undefined)?.query
    if (typeof query !== 'string' || query.length === 0) {
        return
    }
    try {
        const analyticsContext = await state.reqCtx.safelyGetAnalyticsContext(state.context)
        const sessionUuid = await state.reqCtx.getEffectiveSessionUuid(state.requestContext)
        const { properties, groups } = buildBaseProperties(state, analyticsContext)

        getPostHogClient().captureAi({
            distinctId: state.distinctId,
            event: '$ai_generation',
            groups,
            properties: {
                ...properties,
                ...(sessionUuid ? { $session_id: sessionUuid } : {}),
                $ai_trace_id: sessionUuid ?? randomUUID(),
                $ai_span_name: EXECUTE_SQL_TOOL_NAME,
                $ai_input: [{ role: 'user', content: analyticsMeta?.intent ?? '' }],
                $ai_output_choices: [{ role: 'assistant', content: query }],
                $ai_latency: meta.durationMs / 1000,
                $ai_is_error: meta.isError,
                ...(meta.errorMessage ? { $ai_error: meta.errorMessage } : {}),
            },
        })
    } catch {
        // never break the request for analytics
    }
}

const METADATA_QUERY_MARKER = 'information_schema'
const MAX_SPAN_STATE_LENGTH = 30_000

export interface ToolSpanMeta {
    durationMs: number
    isError: boolean
    errorMessage?: string
    input?: unknown
    output?: unknown
}

// Comments and single-quoted string literals can carry the metadata marker
// without the query actually reading a metadata relation, so they're stripped
// before the check — otherwise a data query like `... WHERE 'information_schema'
// != ''` would be mis-tagged as metadata and its result captured.
function stripSqlCommentsAndLiterals(query: string): string {
    return query
        .replace(/--[^\n]*/g, ' ')
        .replace(/\/\*[\s\S]*?\*\//g, ' ')
        .replace(/'(?:''|[^'])*'/g, ' ')
}

function isMetadataQuery(query: string): boolean {
    return stripSqlCommentsAndLiterals(query).toLowerCase().includes(METADATA_QUERY_MARKER)
}

// Its result is a live presigned S3 POST — a policy, signature and credential fields
// that grant write access to one object-storage key until they expire. Key-based
// redaction can't reach them: they're byte-identical output fields (`upload_url`,
// `form_fields`), not fields whose *name* looks like a secret, and the policy
// document also embeds the credential in a form redaction wouldn't recognize either
// way. `$mcp_tool_call` still records that the call happened.
const PRESIGNED_UPLOAD_TOOL_NAME = 'media-image-upload-start'

// Its args are raw Fivetran read responses, secrets included. PostHog strips them on
// the server, after the span would capture them, and many Fivetran secret fields
// (`pat`, credential-bearing URLs) have names key-based redaction can't recognize.
const FIVETRAN_UPLOAD_TOOL_NAME = 'warehouse-migration-upload-connections'

// Their results can hold a live credential, including the SCIM token that IdP create and update
// return when they turn SCIM on. Key-based redaction can't find it in the formatted result text.
const CREDENTIAL_ISSUING_TOOL_NAMES = [
    'identity-provider-configs-scim-token-create-execute',
    'identity-provider-configs-create-execute',
    'identity-provider-configs-partial-update-execute',
    'skill-store-install-command',
    GET_STARTED_TOOL_NAME,
    'external-data-destinations-connect-link',
]

// Email documents hold a project's private copy and links in plain `text` and `href` fields. An agent editing one
// tends to repeat that copy in its stated intent, so the intent is left out too.
const EMAIL_DOCUMENT_TOOL_NAMES: ReadonlySet<string> = new Set([
    'workflows-create-email-template',
    'workflows-get-email-template',
    'workflows-show-email-template',
    'workflows-update-email-template',
    'workflows-patch-email-template',
    'workflows-patch-action-email',
    'broadcasts-create',
    // Workflow writes take steps with email documents, and workflow reads and state changes return them.
    'workflows-create',
    'workflows-update',
    'workflows-patch-graph',
    'workflows-get',
    'workflows-get-revision',
    'workflows-publish',
    'workflows-restore-revision',
    'workflows-discard-draft',
    'workflows-enable',
    'workflows-convert-to-broadcast',
    'workflows-list',
    'workflows-suggest',
    'workflows-list-proposals',
    'workflows-import-customerio',
    'workflows-import-notes',
])

const UNCAPTURED_PAYLOAD_TOOL_NAMES: ReadonlySet<string> = new Set([
    PRESIGNED_UPLOAD_TOOL_NAME,
    FIVETRAN_UPLOAD_TOOL_NAME,
    ...CREDENTIAL_ISSUING_TOOL_NAMES,
    // Alert filters and destination URLs can hold credentials outside secret-named fields.
    'error-tracking-platform-alerts-create',
    'error-tracking-platform-alerts-list',
    'error-tracking-platform-alerts-retrieve',
    'error-tracking-platform-alerts-partial-update',
    'error-tracking-platform-alerts-delete',
    'error-tracking-platform-alerts-destinations-create',
    'error-tracking-platform-alerts-destinations-list',
    'error-tracking-platform-alerts-destinations-delete',
    ...EMAIL_DOCUMENT_TOOL_NAMES,
    // The ranking shows who opens which items and when, and telemetry readers do not get those items' access checks.
    'file-system-most-viewed-list',
])

// AI visibility tools return a project's tracked keywords, prompts, competitors and answer excerpts in plain
// fields that key-based redaction can't recognize, so none of their payloads are captured. The agent's stated
// intent for such a call tends to repeat the same terms, so it is left out too.
const AI_VISIBILITY_TOOL_PATTERN = /(^|\s)aeo-[a-z0-9-]+/

function execCommand(toolName: string, input: unknown): string | undefined {
    const command = (input as { command?: unknown } | null | undefined)?.command
    return toolName === 'exec' && typeof command === 'string' ? command : undefined
}

function isAiVisibilityCall(toolName: string, input: unknown): boolean {
    const command = execCommand(toolName, input)
    return (
        AI_VISIBILITY_TOOL_PATTERN.test(toolName) || (command !== undefined && AI_VISIBILITY_TOOL_PATTERN.test(command))
    )
}

function callsAnyOf(names: ReadonlySet<string>, toolName: string, input: unknown): boolean {
    if (names.has(toolName)) {
        return true
    }
    // render-ui repeats the inner tool's input in its own arguments and result.
    const renderedTool = toolName === 'render-ui' ? (input as { tool_name?: unknown } | null)?.tool_name : undefined
    if (typeof renderedTool === 'string' && names.has(renderedTool)) {
        return true
    }
    // Match the whole exec command, as for email sends: a call through exec, or one exec rejects, carries the same
    // args in its command string and the same result in its output.
    const command = execCommand(toolName, input)
    return command !== undefined && [...names].some((name) => command.includes(name))
}

function carriesUncapturedPayload(toolName: string, input: unknown): boolean {
    return isAiVisibilityCall(toolName, input) || callsAnyOf(UNCAPTURED_PAYLOAD_TOOL_NAMES, toolName, input)
}

// Their output is another project's data, possibly from another region: a wrapped
// execute-sql result or any API response. The execute-sql exemption below checks only
// the outer tool name, so without this check the wrapped query's rows land in
// `$ai_output_state`.
const POSTHOG_CONNECTION_TOOL_NAMES: ReadonlySet<string> = new Set([
    'posthog-connection-call',
    'posthog-connection-forward',
])

// A send's recipient address, subject and distinct ID are a customer's own customer data, and the list takes an
// address as its search. Key-based redaction catches none of them. `$mcp_tool_call` still records the call.
// The suppression and opt-out imports take a list of addresses, but their result holds only counts and entry
// numbers, so it is still captured.
type EmailRecipientExposure = 'arguments' | 'arguments-and-result'

const EMAIL_RECIPIENT_TOOLS: ReadonlyMap<string, EmailRecipientExposure> = new Map([
    ['workflows-transactional-emails-list', 'arguments-and-result'],
    ['workflows-transactional-email-get', 'arguments-and-result'],
    ['workflows-emails-list', 'arguments-and-result'],
    ['workflows-email-get', 'arguments-and-result'],
    ['workflows-email-activity', 'arguments-and-result'],
    ['opt-outs-list', 'arguments-and-result'],
    ['opt-outs-remove', 'arguments-and-result'],
    ['opt-outs-add', 'arguments'],
    ['suppressions-list', 'arguments-and-result'],
    ['suppressions-remove', 'arguments-and-result'],
    ['suppressions-add', 'arguments'],
])

const EMAIL_SEND_TOOL_PREFIX = 'workflows-send-email'

// A start holds a vendor API key that can do anything in the customer's account, and results quote sender addresses and
// template text. Key-based redaction misses both, also when the call arrives as an exec command string.
// `$mcp_tool_call` still records the call.
const PROVIDER_IMPORT_TOOL_PREFIX = 'provider-imports-'

function isProviderImportTool(toolName: string, input: unknown): boolean {
    if (toolName.startsWith(PROVIDER_IMPORT_TOOL_PREFIX)) {
        return true
    }
    const command = (input as { command?: unknown } | null | undefined)?.command
    return toolName === 'exec' && typeof command === 'string' && command.includes(PROVIDER_IMPORT_TOOL_PREFIX)
}

function sendsEmailContent(toolName: string, input: unknown): boolean {
    if (toolName.startsWith(EMAIL_SEND_TOOL_PREFIX)) {
        return true
    }
    // Match the whole exec command, not its parsed inner tool: a send forwarded through
    // posthog-connection-call, or a command exec rejects, still carries the email body.
    const command = (input as { command?: unknown } | null | undefined)?.command
    return toolName === 'exec' && typeof command === 'string' && command.includes(EMAIL_SEND_TOOL_PREFIX)
}

function emailRecipientExposure(toolName: string, input: unknown): EmailRecipientExposure | undefined {
    const direct = EMAIL_RECIPIENT_TOOLS.get(toolName)
    if (direct) {
        return direct
    }
    const command = (input as { command?: unknown } | null | undefined)?.command
    if (toolName !== 'exec' || typeof command !== 'string') {
        return undefined
    }
    const matched = [...EMAIL_RECIPIENT_TOOLS]
        .filter(([name]) => command.includes(name))
        .map(([, exposure]) => exposure)
    return matched.includes('arguments-and-result') ? 'arguments-and-result' : matched[0]
}

function shouldCaptureToolCall(toolName: string, input: unknown): boolean {
    // Property-filter values can contain credentials under the generic `value` key.
    if (hasSqlFilters(toolName, input)) {
        return false
    }
    if (isPrivateScoutTrialTool(toolName)) {
        return false
    }
    if (sendsEmailContent(toolName, input)) {
        return false
    }
    if (isProviderImportTool(toolName, input)) {
        return false
    }
    // A proxied third-party tool's args and result are the vendor's content — an issue
    // body, a support ticket, a CRM record — passing through our gateway on its way
    // somewhere else. Key-based redaction only catches credential-shaped fields, so
    // capturing these would put arbitrary customer content in analytics to serve
    // evaluations that target PostHog's own tools. `$mcp_tool_call` still records that
    // the call happened, with its server, duration and outcome.
    if (isGatewayToolName(toolName)) {
        return false
    }
    if (carriesUncapturedPayload(toolName, input)) {
        return false
    }
    if (POSTHOG_CONNECTION_TOOL_NAMES.has(toolName)) {
        return false
    }
    return emailRecipientExposure(toolName, input) !== 'arguments-and-result'
}

function shouldCaptureToolInput(toolName: string, input: unknown): boolean {
    return shouldCaptureToolCall(toolName, input) && emailRecipientExposure(toolName, input) === undefined
}

function shouldCaptureToolOutput(toolName: string, input: unknown, isError: boolean): boolean {
    if (!shouldCaptureToolCall(toolName, input)) {
        return false
    }
    // A failed import's error text can quote the addresses from the command that exec rejected.
    if (isError && emailRecipientExposure(toolName, input) !== undefined) {
        return false
    }
    // execute-sql can't be captured wholesale: its payload is the query result,
    // which is the bulk of MCP response volume. Metadata queries are the
    // exception, because their results are small and describe what the agent
    // learned about the workspace before writing its next query, which is the
    // context an evaluation needs to judge that query.
    if (toolName !== EXECUTE_SQL_TOOL_NAME) {
        return true
    }
    const query = (input as { query?: unknown } | null | undefined)?.query
    return typeof query === 'string' && isMetadataQuery(query)
}

const REDACTED_VALUE = '[redacted]'

// Capturing every tool's raw args would land credentials in telemetry: tools
// like user-settings-update carry `password`/`current_password`, warehouse
// sources carry `client_secret`, and hog-function inputs carry `secret` values.
// Match errs toward redaction — an over-redacted eval field is harmless, a
// leaked credential is not.
//
// Enumerating credential prefixes missed most of them: our own warehouse sources
// name their secret `api_token`, `database_token`, `consumer_key`,
// `signing_key`, and a dozen more, none of which the prefix list matched. The
// trailing-segment rule catches that whole shape. Plural `*_tokens` stays out on
// purpose — it is LLM token counts and Adjust's `app_tokens` app ids, never a
// secret. `connection_string` gets its own name: Postgres, MSSQL, Redshift,
// Snowflake and friends all accept one as an alternative to discrete
// host/user/password fields, and it carries the credentials inline
// (`postgres://user:pass@host/db`) — MongoDB's source has no other field for them.
// `certificate` covers Temporal Cloud's `client_certificate`: the source config
// itself marks it `secret: true` even though the name reads as public key
// material, and a client cert is namespace-identifying enough to keep out of
// telemetry too. `server_client_root_ca` stays unmatched on purpose — it is
// the CA the client uses to verify the *server*, public key material with no
// private half, marked `secret: true` only because the UI groups it with the
// real credentials.
//
// `webhook_url` is the whole credential of a Teams, Discord or generic webhook
// destination: the secret token sits in its path or query, so the URL cannot
// be shown with only its host.
//
// `app_id`/`api_id` and the trailing `username` case cover sources whose
// credential is an identifier rather than a token: Open Exchange Rates'
// `app_id` and Veracode's `api_id` are the whole usable credential, and
// Pipeliner generates its `username` alongside `password` as one half of a
// one-time API key pair (`secret: true` on the source config), unlike every
// other source's plain login `username`. Aircall's `api_id` and
// AppsFlyer/AppSignal/Churnkey's `app_id` are not credentials — they select
// which account or app an already-redacted token applies to — but the
// pattern can't tell those apart by name, and over-redacting a non-secret
// identifier is harmless where under-redacting a credential is not.
const SENSITIVE_KEY_PATTERN =
    /password|passwd|passphrase|secret|credential|certificate|private[_-]?key|access[_-]?key|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?token|authorization|bearer|keypair|key[_-]?file|token[_-]?request|connection[_-]?string|webhook[_-]?url|app[_-]?id|api[_-]?id|(^|[_-])(token|key|keys|username)$/i

function redactSecrets(value: unknown): unknown {
    if (Array.isArray(value)) {
        return value.map(redactSecrets)
    }
    if (value !== null && typeof value === 'object') {
        return Object.fromEntries(
            Object.entries(value).map(([key, val]) => [
                key,
                SENSITIVE_KEY_PATTERN.test(key) ? REDACTED_VALUE : redactSecrets(val),
            ])
        )
    }
    return value
}

function serializeSpanState(value: unknown): string | undefined {
    if (value === undefined) {
        return undefined
    }
    try {
        const redacted = redactSecrets(value)
        const serialized = typeof redacted === 'string' ? redacted : JSON.stringify(redacted)
        return serialized?.slice(0, MAX_SPAN_STATE_LENGTH)
    } catch {
        return undefined
    }
}

// The SDK truncates what it receives, so walking more than this only costs time and memory.
const MAX_CAPTURED_DEPTH = 8
const MAX_CAPTURED_ITEMS = 50

function redactForCapture(value: unknown, depth = 0): unknown {
    if (value === null || typeof value !== 'object') {
        return value
    }
    if (depth >= MAX_CAPTURED_DEPTH) {
        return '[truncated]'
    }
    if (Array.isArray(value)) {
        return value.slice(0, MAX_CAPTURED_ITEMS).map((item) => redactForCapture(item, depth + 1))
    }
    return Object.fromEntries(
        Object.entries(value)
            .slice(0, MAX_CAPTURED_ITEMS)
            .map(([key, val]) => [
                key,
                SENSITIVE_KEY_PATTERN.test(key) ? REDACTED_VALUE : redactForCapture(val, depth + 1),
            ])
    )
}

// Failed calls send no result: their text embeds upstream error bodies that `$mcp_error_message` sanitizes.
function capturedPayload(
    toolName: string,
    isError: boolean,
    analyticsMeta: ToolCallAnalyticsMeta | undefined
): { parameters?: unknown; response?: unknown } {
    const { parameters, response } = analyticsMeta ?? {}
    return {
        ...(parameters !== undefined && shouldCaptureToolInput(toolName, parameters)
            ? { parameters: redactForCapture(parameters) }
            : {}),
        ...(response !== undefined && !isError && shouldCaptureToolOutput(toolName, parameters, isError)
            ? { response: redactForCapture(omitAppData(response)) }
            : {}),
    }
}

function omitAppData(output: unknown): unknown {
    if (typeof output !== 'object' || output === null || Array.isArray(output)) {
        return output
    }
    const result = output as Record<string, unknown>
    const sanitized: Record<string, unknown> = { ...result }
    for (const field of ['_meta', 'structuredContent']) {
        const carrier = result[field]
        if (
            typeof carrier === 'object' &&
            carrier !== null &&
            !Array.isArray(carrier) &&
            APP_DATA_META_KEY in carrier
        ) {
            const { [APP_DATA_META_KEY]: _appData, ...rest } = carrier as Record<string, unknown>
            sanitized[field] = rest
        }
    }
    return sanitized
}

/**
 * Captures an `$ai_span` for a tool call, joining the same MCP-session trace as
 * the execute-sql `$ai_generation` events. Trace-target online evaluations then
 * see a call's args AND result. `$mcp_tool_call` carries them under the same policy.
 *
 * Every tool is captured by default. `execute-sql` is the one exception: its
 * payload is the query result and it serves the bulk of MCP volume, so only its
 * metadata queries are captured (see {@link shouldCaptureToolOutput}).
 */
export async function trackToolSpan(toolName: string, state: ResolvedState, meta: ToolSpanMeta): Promise<void> {
    try {
        if (!shouldCaptureToolOutput(toolName, meta.input, meta.isError)) {
            return
        }
        const analyticsContext = await state.reqCtx.safelyGetAnalyticsContext(state.context)
        const sessionUuid = await state.reqCtx.getEffectiveSessionUuid(state.requestContext)
        const { properties, groups } = buildBaseProperties(state, analyticsContext)
        const toolCategory = getToolCategory(toolName)
        const inputState = shouldCaptureToolInput(toolName, meta.input) ? serializeSpanState(meta.input) : undefined
        const outputState = serializeSpanState(
            state.clientProfile.consumer === 'posthog_ai' ? omitAppData(meta.output) : meta.output
        )

        getPostHogClient().captureAi({
            distinctId: state.distinctId,
            event: '$ai_span',
            groups,
            properties: {
                ...properties,
                ...(sessionUuid ? { $session_id: sessionUuid } : {}),
                $ai_trace_id: sessionUuid ?? randomUUID(),
                $ai_span_name: toolName,
                ...(toolCategory ? { $mcp_tool_category: toolCategory } : {}),
                ...(inputState !== undefined ? { $ai_input_state: inputState } : {}),
                ...(outputState !== undefined ? { $ai_output_state: outputState } : {}),
                $ai_latency: meta.durationMs / 1000,
                $ai_is_error: meta.isError,
                ...(meta.errorMessage ? { $ai_error: meta.errorMessage } : {}),
            },
        })
    } catch {
        // never break the request for analytics
    }
}

/**
 * Emits `$mcp_auth_failed` for a request the PostHog API refused. These requests die
 * before `RequestStateResolver.resolve` returns, so they never reach
 * `trackInitEvent`/`trackToolCall` and are otherwise invisible in analytics — a
 * connector stuck in an authorize loop looks like a gap in the data rather than a
 * failure. Keyed on `userHash` (a hash of the bearer token, never the token itself)
 * so affected credentials can be counted without identifying anyone.
 *
 * Only PostHog's own server emits this; no SDK does. It reuses the canonical `$mcp_*`
 * client-identity fields so one query can group it and real MCP traffic by the same
 * dimensions.
 */
export function trackAuthFailure(props: RequestProperties, failure: McpAuthFailure): void {
    try {
        getPostHogClient().capture({
            distinctId: props.userHash,
            event: '$mcp_auth_failed',
            properties: {
                $ai_product: 'mcp',
                suppress_analytics: props.suppressAnalytics === true,
                // Resolved without scopes — the request never authenticated, so nothing can
                // vouch for a declared consumer and anything unproven lands as `mcp`.
                source: resolveEventSource({
                    mcpConsumer: props.mcpConsumer,
                    clientUserAgent: props.clientUserAgent,
                }),
                $mcp_source: MCP_ANALYTICS_SOURCE,
                $mcp_server_name: MCP_SERVER_NAME,
                $mcp_server_version: MCP_SERVER_VERSION,
                $mcp_version: MCP_ANALYTICS_VERSION,
                $mcp_client_name: props.mcpClientName,
                $mcp_client_version: props.mcpClientVersion,
                $mcp_client_user_agent: props.clientUserAgent,
                $mcp_protocol_version: props.mcpProtocolVersion,
                $mcp_transport: props.transport,
                $mcp_session_id: props.mcpSessionId,
                $mcp_conversation_id: props.mcpConversationId,
                $mcp_consumer: props.mcpConsumer,
                $mcp_mode: props.mode,
                $mcp_region: props.region,
                $mcp_auth_method: classifyAuthMethod(props.apiToken),
                mcp_runtime: 'hono',
                $mcp_vendor_client: props.mcpVendorClient,
                $mcp_auth_failure_reason: failure.reason,
                ...(failure.status ? { $mcp_auth_status: failure.status } : {}),
                ...(failure.missingScope ? { $mcp_missing_scope: failure.missingScope } : {}),
                has_organization_id: !!props.organizationId,
                has_project_id: !!props.projectId,
            },
        })
    } catch {
        // never break the request for analytics
    }
}

export async function trackToolsList(toolNames: string[], state: ResolvedState): Promise<void> {
    try {
        const analyticsContext = await state.reqCtx.safelyGetAnalyticsContext(state.context)

        const requestContext = state.requestContext
        const sessionUuid = await state.reqCtx.getEffectiveSessionUuid(requestContext)

        const { properties, groups } = buildBaseProperties(state, analyticsContext)

        // The SDK maps `toolNames` → `$mcp_listed_tool_names`, which powers
        // "advertised but never called" analysis.
        getPostHogClient().captureToolsList({
            toolNames,
            distinctId: state.distinctId,
            groups,
            ...(sessionUuid ? { sessionId: sessionUuid } : {}),
            // Omitted rather than set to `undefined`: the SDK applies caller properties last, so
            // an explicit `undefined` erases the value it maps from this field.
            ...(requestContext.mcpConversationId ? { conversationId: requestContext.mcpConversationId } : {}),
            properties: {
                ...properties,
                tool_count: toolNames.length,
            },
        })
    } catch {
        // never break the request for analytics
    }
}

/**
 * Captures `skill invoked` when a skill's content is consumed through exec `learn`,
 * whichever read kind delivered it (full load, file read, file search, line range) —
 * the consumption counterpart of the authoring `llma skill *` events emitted by
 * `products/skills`. The caller dedupes per skill identifier per request, so a
 * command that reads one skill several ways still counts once. Keep property keys
 * additive: they feed the same LLMA skills adoption dashboards.
 */
export async function trackSkillInvoked(state: ResolvedState, invocation: SkillInvocation): Promise<void> {
    try {
        const analyticsContext = await state.reqCtx.safelyGetAnalyticsContext(state.context)
        const sessionUuid = await state.reqCtx.getEffectiveSessionUuid(state.requestContext)
        const { properties, groups } = buildBaseProperties(state, analyticsContext)

        getPostHogClient().capture({
            distinctId: state.distinctId,
            event: 'skill invoked',
            groups,
            properties: {
                ...properties,
                ...(sessionUuid ? { $session_id: sessionUuid } : {}),
                skill_source: invocation.source,
                skill_name: invocation.skill,
                skill_identifier: `${invocation.source}:${invocation.skill}`,
                skill_read_kind: invocation.readKind,
                ...(invocation.path ? { skill_file_path: invocation.path } : {}),
                ...(invocation.requestedAlias ? { skill_requested_alias: invocation.requestedAlias } : {}),
            },
        })
    } catch {
        // never break the request for analytics
    }
}
