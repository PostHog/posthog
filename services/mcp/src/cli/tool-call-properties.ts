import { MCPToolResultError, PostHogRefusalError, PostHogValidationError, findRecoverableApiError } from '@/lib/errors'
import { AnalyticsEvent, sanitizeErrorToken } from '@/lib/posthog/analytics'
import { isPrivateScoutTrialTool } from '@/lib/tool-privacy'
import type { ExecInnerCallProperties } from '@/tools/exec'
import { getToolCategory, getToolDescription } from '@/tools/toolDefinitions'
import type { Context } from '@/tools/types'

/**
 * `$mcp_tool_call` properties for the CLI. Value-free by design: raw error
 * messages and inputs can carry caller-supplied content and API response
 * bodies, which must never reach usage analytics. Unlike the hosted server,
 * the CLI never sends an error message, even a sanitized one. It sends only a
 * bounded classification and the backend's machine-readable error code, so
 * failures stay diagnosable. Category and clipped description come from the
 * tool catalog (never the caller), matching the hosted server's stamps so
 * per-tool analytics see one schema.
 */
export function buildToolCallProperties(
    toolName: string,
    properties: ExecInnerCallProperties
): Record<string, unknown> {
    const category = getToolCategory(toolName)
    const description = getToolDescription(toolName)
    const code = errorCode(properties.error)
    return {
        tool_name: toolName,
        $mcp_tool_name: toolName,
        $mcp_duration_ms: properties.duration_ms,
        $mcp_is_error: !properties.success,
        output_format: properties.output_format,
        ...(category ? { $mcp_tool_category: category } : {}),
        ...(description ? { $mcp_tool_description: description } : {}),
        ...(properties.success
            ? {}
            : {
                  error_class: errorClass(properties),
                  $mcp_error_type: errorType(properties),
                  ...(code ? { $mcp_error_code: code } : {}),
              }),
        ...(properties.error_status !== undefined
            ? { error_status: properties.error_status, $mcp_error_status: properties.error_status }
            : {}),
    }
}

/**
 * Records one inner `exec` call as `$mcp_tool_call`. An operator key is an ordinary key, so the
 * scout trial launch and result calls are dropped here. The hosted server drops them too, because
 * comparison activity must stay out of scout-readable analytics.
 */
export function trackCliToolCall(
    context: Pick<Context, 'trackEvent'>,
    toolName: string,
    properties: ExecInnerCallProperties
): void {
    if (isPrivateScoutTrialTool(toolName)) {
        return
    }
    void context.trackEvent(AnalyticsEvent.MCP_TOOL_CALL, buildToolCallProperties(toolName, properties))
}

function errorClass(properties: ExecInnerCallProperties): 'validation_error' | 'api_error' | 'error' {
    if (properties.validation_error) {
        return 'validation_error'
    }
    if (properties.error_status !== undefined) {
        return 'api_error'
    }
    return 'error'
}

function errorType(properties: ExecInnerCallProperties): MCPToolResultError['errorType'] | 'api_4xx' {
    if (properties.error instanceof MCPToolResultError) {
        return properties.error.errorType
    }
    if (properties.validation_error) {
        return 'validation'
    }
    const status = properties.error_status
    if (status === undefined) {
        return 'internal'
    }
    if (status === 401 || status === 403) {
        return 'permission'
    }
    if (status === 429 && !(findRecoverableApiError(properties.error) instanceof PostHogRefusalError)) {
        return 'rate_limited'
    }
    return status >= 500 ? 'api_5xx' : 'api_4xx'
}

function errorCode(error: unknown): string | undefined {
    const code = error instanceof MCPToolResultError ? error.errorCode : apiErrorCode(error)
    return code ? sanitizeErrorToken(code) : undefined
}

function apiErrorCode(error: unknown): string | undefined {
    const apiError = findRecoverableApiError(error)
    return apiError instanceof PostHogValidationError || apiError instanceof PostHogRefusalError
        ? apiError.code
        : undefined
}
