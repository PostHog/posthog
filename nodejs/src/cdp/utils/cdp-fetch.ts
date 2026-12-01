import { DateTime } from 'luxon'
import { AsyncLocalStorage } from 'node:async_hooks'
import { Counter, Histogram } from 'prom-client'

import { fetchAttribution } from '~/common/utils/fetch-attribution'
import { logger } from '~/common/utils/logger'
import { FetchOptions, FetchResponse, InvalidRequestError, SecureRequestError, fetch } from '~/common/utils/request'
import { tryCatch } from '~/common/utils/try-catch'

import { PluginsServerConfig } from '../../types'

export const MAX_FETCH_TIMEOUT_MS = 10000
export const MAX_FETCH_RESPONSE_BYTES = 5 * 1024 * 1024

export async function readFetchResponseText(response: FetchResponse | null | undefined): Promise<string> {
    if (!response) {
        return 'unknown'
    }
    try {
        return await response.text()
    } catch (e) {
        if (e.name === 'ResponseTooLargeError' && response.status >= 400) {
            return e.message
        }
        throw e
    }
}

export type CdpFetchConfig = Pick<
    PluginsServerConfig,
    'CDP_FETCH_RETRIES' | 'CDP_FETCH_BACKOFF_BASE_MS' | 'CDP_FETCH_BACKOFF_MAX_MS'
>

const cdpHttpRequests = new Counter({
    name: 'cdp_http_requests',
    help: 'HTTP requests and their outcomes',
    labelNames: ['status', 'template_id'],
})

const cdpHttpRequestTiming = new Histogram({
    name: 'cdp_http_request_timing_ms',
    help: 'Timing of HTTP requests',
    buckets: [0, 10, 20, 50, 100, 200, 500, 1000, 2000, 3000, 5000, 10000],
})

const cdpHttpRequestTimingRetried = new Histogram({
    name: 'cdp_http_request_timing_retried_ms',
    help: 'Timing of HTTP requests that required immediate retry after a connection-level error',
    buckets: [0, 10, 20, 50, 100, 200, 500, 1000, 2000, 3000, 5000, 10000],
})

export function isBlockedRequestError(error: unknown): boolean {
    const name = (error as { name?: string } | null)?.name
    return name === 'SecureRequestError' || name === 'ResolutionError' || name === 'InvalidRequestError'
}

function logBlockedRequest(
    error: Error,
    { url, templateId, teamId, hogFunctionId }: CdpFetchAttribution & { url: string; templateId: string }
): void {
    let hostname: string | undefined
    try {
        hostname = new URL(url).hostname
    } catch {}
    logger.warn('[cdpTrackedFetch] Request blocked by SSRF / URL-validation guard', {
        reason: error.name,
        message: error.message,
        hostname,
        teamId,
        hogFunctionId,
        templateId,
    })
}

export function isConnectionLevelError(error: any): boolean {
    return (
        error?.code === 'UND_ERR_SOCKET' ||
        error?.code === 'ECONNRESET' ||
        error?.code === 'EPIPE' ||
        error?.message === 'other side closed' ||
        error?.message === 'socket hang up'
    )
}

const TIMEOUT_ERROR_NAMES = ['TimeoutError', 'AbortError']

export const isTimeoutError = (error: unknown): boolean => {
    const name = (error as { name?: string } | null)?.name
    const causeName = (error as { cause?: { name?: string } } | null)?.cause?.name
    return TIMEOUT_ERROR_NAMES.includes(name ?? '') || TIMEOUT_ERROR_NAMES.includes(causeName ?? '')
}

export function fetchErrorDetail(error: Error): string {
    const causes =
        error instanceof AggregateError && error.errors.length > 0
            ? error.errors.map((e) => (e instanceof Error ? e.message : String(e))).join('; ')
            : ''
    if (error.message && causes) {
        return `${error.message} (${causes})`
    }
    return error.message || causes
}

export type CdpFetchAttribution = {
    teamId?: number
    hogFunctionId?: string
}

const requestOriginRecorder = new AsyncLocalStorage<Set<string>>()

export function recordRequestOrigins<T>(origins: Set<string>, run: () => Promise<T>): Promise<T> {
    return requestOriginRecorder.run(origins, run)
}

function recordRequestOrigin(url: string): void {
    const origins = requestOriginRecorder.getStore()
    if (!origins || !URL.canParse(url)) {
        return
    }
    origins.add(new URL(url).origin)
}

export function loggableOrigin(url: string): string | undefined {
    return URL.canParse(url) ? new URL(url).origin : undefined
}

function scrubUrlFromError(error: unknown, url: string, replacement: string): void {
    const errors = error instanceof AggregateError ? error.errors : []
    for (const e of [error, (error as { cause?: unknown } | null)?.cause, ...errors]) {
        if (typeof e === 'object' && e !== null) {
            replaceInErrorProperty(e, 'message', url, replacement)
            replaceInErrorProperty(e, 'stack', url, replacement)
        }
    }
}

function replaceInErrorProperty(error: object, key: 'message' | 'stack', url: string, replacement: string): void {
    const value = (error as Partial<Record<typeof key, unknown>>)[key]
    if (typeof value !== 'string' || !value.includes(url)) {
        return
    }
    try {
        Object.defineProperty(error, key, {
            value: value.split(url).join(replacement),
            writable: true,
            configurable: true,
        })
    } catch {}
}

export async function cdpTrackedFetch({
    url,
    fetchParams,
    templateId,
    teamId,
    hogFunctionId,
}: {
    url: string
    fetchParams: FetchOptions
    templateId: string
} & CdpFetchAttribution): Promise<{
    fetchError: Error | null
    fetchResponse: FetchResponse | null
    fetchDuration: number
}> {
    recordRequestOrigin(url)
    const start = performance.now()

    const origin = loggableOrigin(url)
    const doFetch = async () => {
        const result = await fetchAttribution.run({ teamId, hogFunctionId, templateId }, () =>
            tryCatch(async () => await fetch(url, { maxResponseBytes: MAX_FETCH_RESPONSE_BYTES, ...fetchParams }))
        )
        scrubUrlFromError(result[0], url, origin ?? '<url>')
        return result
    }

    let [fetchError, fetchResponse] = await doFetch()

    const fetchDuration = performance.now() - start
    cdpHttpRequestTiming.observe(fetchDuration)
    cdpHttpRequests.inc({ status: fetchResponse?.status?.toString() ?? 'error', template_id: templateId })

    if (fetchError && isConnectionLevelError(fetchError)) {
        logger.warn('🦔', '[cdpTrackedFetch] Connection-level error detected, immediately retrying fetch once', {
            origin,
            error: {
                name: fetchError.name,
                code: (fetchError as { code?: string }).code,
                message: fetchError.message,
            },
            templateId,
            teamId,
            hogFunctionId,
        })
        ;[fetchError, fetchResponse] = await doFetch()
        const retryDuration = performance.now() - start
        cdpHttpRequestTimingRetried.observe(retryDuration)
        cdpHttpRequests.inc({ status: fetchResponse?.status?.toString() ?? 'error', template_id: templateId })
        if (fetchError && isBlockedRequestError(fetchError)) {
            logBlockedRequest(fetchError, { url, templateId, teamId, hogFunctionId })
        }
        return { fetchError, fetchResponse, fetchDuration: retryDuration }
    }

    if (fetchError && isBlockedRequestError(fetchError)) {
        logBlockedRequest(fetchError, { url, templateId, teamId, hogFunctionId })
    }

    return { fetchError, fetchResponse, fetchDuration }
}

export const RETRIABLE_STATUS_CODES = [408, 429, 500, 502, 503, 504]

export const isFetchResponseRetriable = (response: FetchResponse | null, error: any | null): boolean => {
    let canRetry = !!response?.status && RETRIABLE_STATUS_CODES.includes(response.status)

    if (error) {
        if (
            error instanceof SecureRequestError ||
            error instanceof InvalidRequestError ||
            error.name === 'ResponseContentLengthMismatchError'
        ) {
            canRetry = false
        } else {
            canRetry = true
        }
    }

    return canRetry
}

const MAX_RETRY_AFTER_MS = 5 * 60 * 1000

const DELTA_SECONDS = /^(\d+(\.\d*)?|\.\d+)$/
const LEAP_SECOND = /(\d{2}:\d{2}):60(?= )/

function retryAfterDelayMs(header: string): number {
    if (DELTA_SECONDS.test(header)) {
        return Number(header) * 1000
    }
    const leapSecondMs = LEAP_SECOND.test(header) ? 1000 : 0
    const date = DateTime.fromHTTP(header.replace(LEAP_SECOND, '$1:59'))
    return date.isValid ? date.toMillis() + leapSecondMs - Date.now() : NaN
}

export function parseRetryAfterMs(response: FetchResponse | null | undefined): number | undefined {
    const header = response?.headers?.['retry-after']?.trim()
    const delayMs = header ? retryAfterDelayMs(header) : NaN
    return delayMs > 0 ? Math.min(delayMs, MAX_RETRY_AFTER_MS) : undefined
}

export const getNextRetryTime = (
    backoffBaseMs: number,
    backoffMaxMs: number,
    tries: number,
    retryAfterMs?: number
): DateTime => {
    const jitterMs = Math.floor(Math.random() * backoffBaseMs)
    const backoffMs = Math.min(backoffBaseMs * tries + jitterMs, backoffMaxMs)
    const retryAfterWithJitterMs =
        retryAfterMs === undefined ? 0 : Math.min(retryAfterMs + jitterMs, MAX_RETRY_AFTER_MS)
    return DateTime.utc().plus({ milliseconds: Math.max(backoffMs, retryAfterWithJitterMs) })
}
