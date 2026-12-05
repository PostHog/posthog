/**
 * PostHog analytics for MCP UI Apps.
 *
 * Uses posthog-js-lite for minimal footprint - we only need capture functionality.
 * Events are only captured if POSTHOG_UI_APPS_TOKEN is set at build time.
 */
import { PostHog } from 'posthog-js-lite'

// These are injected at build time by Vite
declare const __POSTHOG_UI_APPS_TOKEN__: string | undefined
declare const __POSTHOG_MCP_APPS_ANALYTICS_BASE_URL__: string | undefined

const POSTHOG_TOKEN = typeof __POSTHOG_UI_APPS_TOKEN__ !== 'undefined' ? __POSTHOG_UI_APPS_TOKEN__ : undefined
const POSTHOG_HOST =
    (typeof __POSTHOG_MCP_APPS_ANALYTICS_BASE_URL__ !== 'undefined' && __POSTHOG_MCP_APPS_ANALYTICS_BASE_URL__) ||
    undefined

// Browsers refuse a keepalive request if the keepalive bodies in flight from the page would then exceed 64 KiB.
// Batches are the only keepalive requests, and the client sends one batch at a time. The client keeps a batch
// after a network error, so a batch over the limit would fail on every retry.
const KEEPALIVE_BODY_LIMIT_BYTES = 64 * 1024
const BATCH_PATH = '/batch/'
const QUEUE_PROPERTY = 'queue'

type FetchOptions = Parameters<PostHog['fetch']>[1]
type PersistedProperty = Parameters<PostHog['getPersistedProperty']>[0]

class UiAppPostHog extends PostHog {
    private queue: unknown

    fetch(url: string, options: FetchOptions): ReturnType<PostHog['fetch']> {
        const keepalive =
            url.endsWith(BATCH_PATH) &&
            typeof options.body === 'string' &&
            new Blob([options.body]).size <= KEEPALIVE_BODY_LIMIT_BYTES
        const requestOptions: FetchOptions & Pick<RequestInit, 'keepalive'> = { ...options, keepalive }
        return super.fetch(url, requestOptions)
    }

    // The client removes a batch from its queue only when the response arrives, and no response arrives after the
    // host removes the iframe. A queue kept in localStorage would be sent again by the next app from the same origin.
    getPersistedProperty<T>(key: PersistedProperty): T | undefined {
        return key === QUEUE_PROPERTY ? (this.queue as T | undefined) : super.getPersistedProperty<T>(key)
    }

    setPersistedProperty<T>(key: PersistedProperty, value: T | null): void {
        if (key === QUEUE_PROPERTY) {
            this.queue = value ?? undefined
            return
        }
        super.setPersistedProperty(key, value)
    }
}

let client: PostHog | null = null
let currentDistinctId: string | null = null

const log = (...args: any[]): void => {
    console.debug('[PostHog Analytics]', ...args)
}

/**
 * Initialize PostHog for UI Apps tracking.
 * Only initializes if POSTHOG_UI_APPS_TOKEN is set.
 */
export function initPostHog(appName: string, appVersion: string): void {
    if (client) {
        return
    }

    if (!POSTHOG_TOKEN) {
        return
    }

    log('Initializing PostHog client', { token: POSTHOG_TOKEN, host: POSTHOG_HOST, appName, appVersion })
    try {
        // posthog-js-lite reads localStorage during construction, which can fail in a sandboxed iframe.
        client = new UiAppPostHog(POSTHOG_TOKEN, {
            host: POSTHOG_HOST,
            // Gzip runs asynchronously. A compressed flush that starts on pagehide calls fetch() only after
            // the host has removed the iframe, so the browser never sends it.
            disableCompression: true,
        })
    } catch (error) {
        log('PostHog client initialization failed', error)
        client = null
        return
    }

    try {
        client.register({
            $mcp_app_name: appName,
            $mcp_app_version: appVersion,
            $mcp_app_instance_id: newId(),
        })
    } catch (error) {
        log('PostHog register failed', error)
    }

    flushWhenPageHides()
}

function flushWhenPageHides(): void {
    if (typeof window === 'undefined' || typeof document === 'undefined') {
        return
    }

    const flush = (): void => {
        client?.flush().catch((error) => log('PostHog flush failed', error))
    }
    window.addEventListener('pagehide', flush)
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') {
            flush()
        }
    })
}

export function newId(): string {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return crypto.randomUUID()
    }
    return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
}

/**
 * Identify the user with their PostHog distinct ID from the MCP server.
 */
export function identifyUser(distinctId: string, toolName?: string, mcpClientName?: string): void {
    if (!client) {
        log('PostHog client not initialized while attempting to identify user', { distinctId, toolName })
        return
    }

    if (mcpClientName) {
        client.register({ $mcp_client_name: mcpClientName })
    }

    if (currentDistinctId === distinctId) {
        log('User already identified', { distinctId })
        return
    }

    log('Identifying user', { distinctId, toolName })
    client.identify(distinctId)
    currentDistinctId = distinctId

    if (toolName) {
        client.register({ $mcp_tool_name: toolName })
    }
}

export function isAnalyticsEnabled(): boolean {
    return client !== null
}

/**
 * Capture a custom event.
 */
export function capture(eventName: string, properties?: { [key: string]: any }): void {
    if (client === null) {
        return
    }

    client.capture(eventName, properties)
}

/**
 * Capture app connection event.
 */
export function captureAppConnected(hostContext?: {
    hasStyles?: boolean | undefined
    hasFonts?: boolean | undefined
    availableDisplayModes?: string[] | undefined
}): void {
    capture('mcp_ui_app_connected', {
        has_host_styles: hostContext?.hasStyles,
        has_host_fonts: hostContext?.hasFonts,
        available_display_modes: hostContext?.availableDisplayModes,
    })
}

/**
 * Capture app connection error.
 */
export function captureAppConnectionError(error: Error): void {
    capture('mcp_ui_app_connection_error', {
        error_message: error.message,
        error_name: error.name,
    })
}

/**
 * Capture tool input received.
 */
export function captureToolInput(params: { toolName?: string | undefined; hasArguments?: boolean | undefined }): void {
    capture('mcp_ui_app_tool_input', {
        tool_name: params.toolName,
        has_arguments: params.hasArguments,
    })
}

/**
 * Capture tool result received.
 */
export function captureToolResult(params: {
    hasStructuredContent?: boolean | undefined
    hasAppData?: boolean | undefined
    contentLength?: number | undefined
    rendered?: boolean | undefined
    isError?: boolean | undefined
}): void {
    capture('mcp_ui_app_tool_result', {
        has_structured_content: params.hasStructuredContent,
        has_app_data: params.hasAppData,
        content_length: params.contentLength,
        rendered: params.rendered,
        is_error: params.isError,
    })
}

/**
 * Capture the app giving up on the host, which is the only signal that a person saw
 * a failed render instead of a chart.
 */
export function captureWaitTimeout(params: { phase: string; timeoutMs: number }): void {
    capture('mcp_ui_app_wait_timeout', {
        phase: params.phase,
        timeout_ms: params.timeoutMs,
    })
}

/**
 * Capture tool cancelled.
 */
export function captureToolCancelled(params: { toolName?: string | undefined; reason?: string | undefined }): void {
    capture('mcp_ui_app_tool_cancelled', {
        tool_name: params.toolName,
        reason: params.reason,
    })
}

/**
 * Capture host context changed.
 */
export function captureHostContextChanged(params: {
    hasStyles?: boolean | undefined
    hasFonts?: boolean | undefined
    theme?: string | undefined
}): void {
    capture('mcp_ui_app_host_context_changed', {
        has_styles: params.hasStyles,
        has_fonts: params.hasFonts,
        theme: params.theme,
    })
}

export function captureInsightViewed(params: {
    queryKind?: string | undefined
    querySourceKind?: string | undefined
    display?: string | undefined
    funnelVizType?: string | undefined
    isSupported: boolean
}): void {
    capture('mcp_ui_app_insight_viewed', {
        query_kind: params.queryKind,
        query_source_kind: params.querySourceKind,
        display: params.display,
        funnel_viz_type: params.funnelVizType,
        is_supported: params.isSupported,
    })
}

export function captureInsightDisplayChanged(params: { from: string; to: string }): void {
    capture('mcp_ui_app_insight_display_changed', {
        from_display: params.from,
        to_display: params.to,
    })
}

/**
 * Capture link opened via host.
 */
export function captureLinkOpened(url: string): void {
    capture('mcp_ui_app_link_opened', { url })
}
