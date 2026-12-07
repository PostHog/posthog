import type { Schemas } from '@/api/generated'
import { hasTimeoutCause, isExpectedApiError, PostHogApiError, PostHogPermissionError } from '@/lib/errors'
import { getPostHogClient } from '@/lib/posthog'
import type { Context } from '@/tools/types'
import {
    HOME_DATA_TOOL_NAME,
    type HOME_TOOL_NAME,
    type HomePartError,
    type HomePartRequest,
} from '@/ui-apps/apps/home-data'

export type HomeToolName = typeof HOME_TOOL_NAME | typeof HOME_DATA_TOOL_NAME

export type HomeProject = Pick<
    Schemas.ProjectBackwardCompat,
    'home_tab_dashboard' | 'primary_dashboard' | 'test_account_filters_default_checked'
>

export type HogQLRefresh = 'blocking' | 'force_blocking'

// A query applies these only where its text has the `{filters}` placeholder.
export interface HogQLFilters {
    filterTestAccounts: boolean
}

export interface Deadline {
    signal: AbortSignal
    expired: () => boolean
    clear: () => void
}

export function homePartError(part: HomePartRequest['part'], message: string): HomePartError {
    return { part, state: 'error', message }
}

// Each section turns its errors into a message or a smaller result, so the page shows what did load. Errors that come
// from a limit, an access rule or a slow query are expected, and the others point to a bug.
export function captureHomeError(
    context: Context,
    part: HomePartRequest['part'],
    error: unknown,
    tool: HomeToolName = HOME_DATA_TOOL_NAME
): void {
    if (
        isExpectedApiError(error) ||
        hasTimeoutCause(error) ||
        (error instanceof Error && error.name === 'AbortError')
    ) {
        return
    }
    void (async () => {
        try {
            const [distinctId, apiKey] = await Promise.all([context.getDistinctId(), context.stateManager.getApiKey()])
            getPostHogClient().captureException(error, {
                distinctId,
                properties: {
                    team: 'growth',
                    tool,
                    home_part: part,
                    suppress_analytics: apiKey.suppress_analytics === true,
                    $exception_fingerprint: `${tool}:${part}`,
                },
            })
        } catch {
            // Error tracking must never change what the page gets.
        }
    })()
}

export function recover<T>(context: Context, part: HomePartRequest['part'], fallback: T): (error: unknown) => T {
    return (error) => {
        captureHomeError(context, part, error)
        return fallback
    }
}

export function projectApiPath(projectId: number, path: string): string {
    return `/api/projects/${projectId}/${path}`
}

export function isAccessDenied(error: unknown): boolean {
    return (
        error instanceof PostHogPermissionError ||
        (error instanceof PostHogApiError && (error.status === 403 || error.status === 404))
    )
}

// A timer rather than `AbortSignal.timeout`, so that fake timers in tests control every budget.
export function startDeadline(ms: number): Deadline {
    const controller = new AbortController()
    const timer = setTimeout(
        () => controller.abort(new DOMException(`No result within ${ms / 1000} seconds`, 'TimeoutError')),
        ms
    )
    return {
        signal: controller.signal,
        expired: () => controller.signal.aborted,
        clear: () => clearTimeout(timer),
    }
}

export function sleep(ms: number, signal: AbortSignal): Promise<void> {
    return new Promise((resolve, reject) => {
        if (signal.aborted) {
            reject(signal.reason)
            return
        }
        const onAbort = (): void => {
            clearTimeout(timer)
            reject(signal.reason)
        }
        const timer = setTimeout(() => {
            signal.removeEventListener('abort', onAbort)
            resolve()
        }, ms)
        signal.addEventListener('abort', onAbort, { once: true })
    })
}

export async function runHogQL(
    context: Context,
    projectId: number,
    query: string,
    values: Record<string, unknown>,
    {
        refresh,
        signal,
        timeoutMs,
        filters,
    }: { refresh: HogQLRefresh; signal: AbortSignal; timeoutMs: number; filters?: HogQLFilters }
): Promise<unknown[][]> {
    const response = await context.api.request<{ results?: unknown }>({
        method: 'POST',
        path: projectApiPath(projectId, 'query/'),
        body: { query: { kind: 'HogQLQuery', query, values, ...(filters ? { filters } : {}) }, refresh },
        idempotent: true,
        timeoutMs,
        signal,
    })
    return Array.isArray(response.results) ? response.results.filter((row): row is unknown[] => Array.isArray(row)) : []
}

export function finiteNumber(value: unknown): number {
    return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

export function textOrNull(value: unknown): string | null {
    return typeof value === 'string' && value !== '' ? value : null
}

export function fractionalChange(value: number | null, previous: number | null): number | null {
    return value === null || previous === null || previous <= 0 ? null : (value - previous) / previous
}
