import { DateTime } from 'luxon'

import { parseJSON } from '~/common/utils/json-parse'
import { internalFetch } from '~/common/utils/request'

import { AsyncFunctionContext } from '../async-function-registry'
import { CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult } from '../types'
import { RETRIABLE_STATUS_CODES, fetchErrorDetail, isTimeoutError } from '../utils/cdp-fetch'
import { ScopedServiceJwt } from '../utils/scoped-service-jwt'

export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

const MAX_ATTEMPTS = 3
const BACKOFF_MS = 250
const RETRIABLE_STATUSES = RETRIABLE_STATUS_CODES

export async function callInternalApi(
    context: AsyncFunctionContext,
    result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
    options: {
        jwt: ScopedServiceJwt
        path: `/${string}`
        method: 'GET' | 'PATCH' | 'POST'
        entityClaims: Record<string, string>
        body?: string
        extraHeaders?: Record<string, string>
        retriableStatuses?: number[]
        timeoutMs?: number
        retryOnTimeout?: boolean
    }
): Promise<void> {
    const {
        jwt,
        path,
        method,
        entityClaims,
        body,
        extraHeaders,
        retriableStatuses = [],
        timeoutMs,
        retryOnTimeout = true,
    } = options
    const startedAt = performance.now()

    context.consumeInlineAsyncBudget()

    const parseBody = (text: string | null): unknown => {
        try {
            return text ? parseJSON(text) : undefined
        } catch {
            return text
        }
    }

    let response: { status: number; body: unknown } | null = null

    for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
        const token = jwt.mint({ ...entityClaims, team_id: context.invocation.teamId })

        let fetchError: Error | null = null
        let status: number | null = null
        let text: string | null = null
        try {
            const fetchResponse = await internalFetch(`${context.internalApiBaseUrl}${path}`, {
                method,
                headers: {
                    'Content-Type': 'application/json',
                    ...extraHeaders,
                    Authorization: `Bearer ${token}`,
                },
                ...(body !== undefined ? { body } : {}),
                ...(timeoutMs !== undefined ? { timeoutMs } : {}),
            })
            status = fetchResponse.status
            text = await fetchResponse.text()
        } catch (err) {
            fetchError = err as Error
        }

        const shouldRetry =
            status !== null && (RETRIABLE_STATUSES.includes(status) || retriableStatuses.includes(status))
        const succeeded = fetchError === null && status !== null && !shouldRetry
        if (succeeded) {
            const parsedBody = parseBody(text)
            if (status! >= 400) {
                result.logs.push({
                    level: 'error',
                    timestamp: DateTime.now(),
                    message: `Internal API call failed with status code ${status}.`,
                })
            }
            response = { status: status!, body: parsedBody }
            break
        }

        const willRetry =
            attempt < MAX_ATTEMPTS && (retryOnTimeout || fetchError === null || !isTimeoutError(fetchError))
        result.logs.push({
            level: willRetry ? 'info' : 'error',
            timestamp: DateTime.now(),
            message:
                `Internal API call failed on attempt ${attempt} with status code ${status ?? '(none)'}.` +
                (fetchError ? ` Error: ${fetchErrorDetail(fetchError)}.` : '') +
                (willRetry ? ' Retrying.' : ''),
        })

        if (!willRetry) {
            if (status !== null && fetchError === null) {
                response = { status, body: parseBody(text) }
            } else {
                response = {
                    status: 500,
                    body: fetchError ? `${fetchError.name}: ${fetchErrorDetail(fetchError)}` : undefined,
                }
            }
            break
        }
        await new Promise((resolve) => setTimeout(resolve, BACKOFF_MS * attempt))
    }

    result.invocation.state.timings.push({
        kind: 'async_function',
        duration_ms: Math.round(performance.now() - startedAt),
    })
    result.metrics.push({
        team_id: context.invocation.teamId,
        app_source_id: context.invocation.parentRunId ?? context.invocation.functionId,
        metric_kind: 'other',
        metric_name: 'fetch',
        count: 1,
    })

    result.invocation.state.vmState?.stack.push(response)
}
