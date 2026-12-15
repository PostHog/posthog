import dns from 'dns/promises'
import { isIP } from 'net'
import { Counter, Histogram } from 'prom-client'
import { z } from 'zod'

import { logger } from '~/common/utils/logger'
import { FetchResponse, internalFetch } from '~/common/utils/request'
import {
    ItemResult,
    SERVICE_RESPONSE_HEADER,
    SERVICE_RESPONSE_VERSION,
    ServiceResponseError,
    parseItemResults,
    respondedWithItemResults,
} from '~/ingestion/common/service-response'
import { IngestionOverflowMode } from '~/ingestion/config'

import { CymbalRequest, CymbalResponse } from './types'

const CymbalResponseSchema = z.object({
    uuid: z.string(),
    event: z.string(),
    team_id: z.number(),
    timestamp: z.string(),
    properties: z.record(z.string(), z.unknown()),
})

const LegacyResponseSchema = z.array(CymbalResponseSchema.nullable())

export type CymbalResult = ItemResult<CymbalResponse>

/**
 * A Cymbal pod that does not know the item results header answers with an array that holds the
 * event, or `null` for an event it suppressed, and reports processing errors only in `$cymbal_errors`.
 */
function fromLegacyResult(response: CymbalResponse | null): CymbalResult {
    if (response === null) {
        return { result: 'drop', reason: 'suppressed' }
    }
    const errors = response.properties.$cymbal_errors
    if (!Array.isArray(errors) || errors.length === 0) {
        return { result: 'ok', value: response }
    }
    return {
        result: 'ok',
        value: response,
        warnings: [
            {
                type: 'error_tracking_exception_processing_errors',
                details: { eventUuid: response.uuid, errors },
                key: response.uuid,
            },
        ],
    }
}

const cymbalRequestDuration = new Histogram({
    name: 'error_tracking_cymbal_request_duration_ms',
    help: 'Duration of Cymbal API requests in milliseconds',
    labelNames: ['status'],
    buckets: [10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000],
})

const cymbalRequestCounter = new Counter({
    name: 'error_tracking_cymbal_requests_total',
    help: 'Total Cymbal API requests',
    labelNames: ['status'],
})

const cymbalBatchSizeHistogram = new Histogram({
    name: 'error_tracking_cymbal_batch_size',
    help: 'Size of batches sent to Cymbal API',
    buckets: [1, 5, 10, 25, 50, 100, 250, 500],
})

const cymbalChunksPerGroupHistogram = new Histogram({
    name: 'error_tracking_cymbal_chunks_per_routing_group',
    help: 'Number of HTTP requests per routing group (1 = no chunking needed)',
    buckets: [1, 2, 3, 4, 5, 10],
})

const cymbalRoutingGroupsHistogram = new Histogram({
    name: 'error_tracking_cymbal_routing_groups',
    help: 'Number of distinct team routing groups per batch',
    buckets: [1, 2, 3, 5, 10, 20, 50],
})

const cymbalPoisonPillCounter = new Counter({
    name: 'error_tracking_cymbal_poison_pill_total',
    help: 'Events identified as poison pills via per-event fan-out on timeout',
})

/** Function signature for fetch implementation */
export type FetchFunction = (
    url: string,
    options: { method: string; headers: Record<string, string>; body: string; timeoutMs: number }
) => Promise<FetchResponse>

/** Function signature for DNS resolution, injectable for testing */
export type DnsResolveFunction = (hostname: string) => Promise<string[]>

export interface CymbalClientConfig {
    baseUrl: string
    timeoutMs: number
    /** Target max body size in bytes for proactive chunking. */
    maxBodyBytes: number
    /** Custom fetch implementation for testing. Defaults to internalFetch. */
    fetch?: FetchFunction
    /** Custom DNS resolution function for testing. */
    dnsResolve?: DnsResolveFunction
    /** Sent to Cymbal so it can cap a flooding team per lane. Defaults to `disabled`, which sends nothing. */
    overflowMode?: IngestionOverflowMode
}

/** Cymbal sheds a capped event as `retry` when the lane can redirect it, and waits when the lane cannot. */
const CYMBAL_OVERFLOW_MODE_HEADER = 'x-cymbal-overflow-mode'

/**
 * Error class that indicates whether the error is retriable.
 */
export class CymbalError extends Error {
    isRetriable: boolean
    isTimeout: boolean
    status?: number

    constructor(message: string, isRetriable: boolean, isTimeout: boolean = false, status?: number) {
        super(message)
        this.name = 'CymbalError'
        this.isRetriable = isRetriable
        this.isTimeout = isTimeout
        this.status = status
    }
}

/** The code of the `retry` result an event gets when Cymbal could not take its own request. */
export const CYMBAL_UNAVAILABLE_CODE = 'unavailable'

/** A timeout is kept apart from a network error because one slow event can cause it. */
function toCymbalError(error: unknown): CymbalError {
    const isTimeout = error instanceof Error && (error.name === 'TimeoutError' || error.name === 'AbortError')
    return new CymbalError(error instanceof Error ? error.message : String(error), true, isTimeout)
}

/**
 * Cymbal answers 500 when no event of the request resolved, so a 500 can come from the events and
 * gives each of them a `retry`.
 *
 * @throws the error when Cymbal could not take the request (a network error, 429 or 503), or when
 * it is not a request failure.
 */
function resultForFailedRequest(error: unknown): CymbalResult {
    if (error instanceof ServiceResponseError) {
        return { result: 'fail', error: { code: 'invalid_response', message: error.message } }
    }
    if (!(error instanceof CymbalError)) {
        throw error
    }
    if (error.isTimeout) {
        return { result: 'retry', error: { code: 'deadline_exceeded', message: error.message } }
    }
    if (!error.isRetriable) {
        return { result: 'fail', error: { code: 'invalid_request', message: error.message } }
    }
    if (error.status !== undefined && error.status >= 500 && error.status !== 503) {
        return { result: 'retry', error: { code: 'server_error', message: error.message } }
    }
    throw error
}

/**
 * Jump consistent hash — maps a key to one of numBuckets slots with minimal
 * reassignment when the bucket count changes. Based on the algorithm from
 * Lamping & Veach (Google, 2014).
 *
 * Uses a linear congruential generator that stays within 31-bit integers
 * to avoid JavaScript floating-point precision loss.
 */
function jumpConsistentHash(key: number, numBuckets: number): number {
    let b = -1
    let j = 0
    let seed = key >>> 0
    while (j < numBuckets) {
        b = j
        seed = (Math.imul(seed, 1103515245) + 12345) & 0x7fffffff
        j = Math.floor(((b + 1) * 0x80000000) / (seed + 1))
    }
    return b
}

/**
 * HTTP client for communicating with the Cymbal symbolication service.
 *
 * Cymbal is responsible for:
 * - Stack trace symbolication (source maps, debug symbols)
 * - Issue fingerprinting and grouping
 * - Issue suppression based on status
 *
 * Before each batch, the client resolves the base URL hostname via DNS.
 * When the hostname points to a headless K8s Service, DNS returns all pod
 * IPs — the client then groups events by team_id and routes each group to
 * a consistent pod using jump consistent hashing. This improves cache
 * locality since events from the same team always hit the same pod,
 * keeping its source map cache warm.
 *
 * When DNS returns a single IP (e.g., local dev or ClusterIP service),
 * all events are sent to that address — no grouping overhead.
 *
 * The client does not retry. Each event of a failed request gets a `retry` or
 * `fail` result, except when Cymbal could not take the request (a network
 * error, 429 or 503), which throws a retriable CymbalError.
 */
export class CymbalClient {
    private hostname: string
    private port: string
    private timeoutMs: number
    private maxBodyBytes: number
    private fetch: FetchFunction
    private dnsResolve: DnsResolveFunction
    private requestHeaders: Record<string, string>

    constructor(config: CymbalClientConfig) {
        this.timeoutMs = config.timeoutMs
        this.maxBodyBytes = config.maxBodyBytes
        this.fetch = config.fetch ?? internalFetch
        this.dnsResolve = config.dnsResolve ?? defaultDnsResolve
        const overflowMode = config.overflowMode ?? 'disabled'
        this.requestHeaders = {
            'Content-Type': 'application/json',
            [SERVICE_RESPONSE_HEADER]: SERVICE_RESPONSE_VERSION,
            ...(overflowMode !== 'disabled' ? { [CYMBAL_OVERFLOW_MODE_HEADER]: overflowMode } : {}),
        }

        const parsed = new URL(config.baseUrl)
        this.hostname = parsed.hostname
        this.port = parsed.port || '8080'
    }

    /**
     * Resolve the base URL hostname to IP addresses via DNS. For headless
     * K8s Services this returns all pod IPs; for ClusterIP services or
     * localhost it returns a single IP. Returns sorted for deterministic
     * consistent hashing across consumer pods.
     */
    private async resolveEndpoints(): Promise<string[]> {
        const ips = await this.dnsResolve(this.hostname)
        return ips.sort()
    }

    /**
     * Process a batch of exception events through Cymbal.
     *
     * Resolves DNS to discover Cymbal endpoints. When multiple endpoints
     * are found (headless service), groups events by team_id and routes
     * each group to its consistent pod in parallel. Within each group,
     * uses estimated byte sizes (from the original Kafka messages) to
     * proactively split requests that would exceed Cymbal's body size limit.
     *
     * @param items - Array of requests paired with their estimated byte size
     *        (e.g. from Kafka message.value.length).
     * @returns One result per input event, in input order.
     * @throws a retriable error when DNS resolution fails, or when Cymbal cannot take a request
     */
    async processExceptions(items: { request: CymbalRequest; estimatedSize: number }[]): Promise<CymbalResult[]> {
        if (items.length === 0) {
            return []
        }

        cymbalBatchSizeHistogram.observe(items.length)

        const endpoints = await this.resolveEndpoints()

        // Single endpoint (ClusterIP service or local dev) — no grouping needed
        if (endpoints.length === 1) {
            return this.processExceptionsToUrl(`http://${endpoints[0]}:${this.port}`, items)
        }

        // Multiple endpoints (headless service) — route each item to a pod by
        // team_id, then group by destination pod so we make one HTTP call per pod
        const podGroups = new Map<number, { index: number; item: (typeof items)[0] }[]>()
        for (let i = 0; i < items.length; i++) {
            const podIndex = jumpConsistentHash(items[i].request.team_id, endpoints.length)
            let group = podGroups.get(podIndex)
            if (!group) {
                group = []
                podGroups.set(podIndex, group)
            }
            group.push({ index: i, item: items[i] })
        }

        cymbalRoutingGroupsHistogram.observe(podGroups.size)

        // Send each pod's batch in parallel
        const results = new Array<CymbalResult>(items.length)
        await Promise.all(
            Array.from(podGroups.entries()).map(async ([podIndex, group]) => {
                const url = `http://${endpoints[podIndex]}:${this.port}`
                const groupItems = group.map((g) => g.item)
                const responses = await this.processExceptionsToUrl(url, groupItems)
                for (let i = 0; i < responses.length; i++) {
                    results[group[i].index] = responses[i]
                }
            })
        )

        return results
    }

    /**
     * Sends each event in its own request, so that one slow or failing event cannot hold back the
     * others. No request starts at or after `startBefore`, a `Date.now()` time. A request that
     * Cymbal could not take gives its event a `retry` with CYMBAL_UNAVAILABLE_CODE.
     *
     * @returns One result per input event, in input order, or `undefined` for an event not sent.
     * @throws a retriable error when DNS resolution fails
     */
    async processEachException(
        items: { request: CymbalRequest; estimatedSize: number }[],
        { concurrency, startBefore }: { concurrency: number; startBefore: number }
    ): Promise<(CymbalResult | undefined)[]> {
        if (items.length === 0) {
            return []
        }

        const endpoints = await this.resolveEndpoints()
        const results: (CymbalResult | undefined)[] = items.map(() => undefined)
        let next = 0
        const sendNext = async (): Promise<void> => {
            while (next < items.length && Date.now() < startBefore) {
                const index = next++
                results[index] = await this.processAlone(items[index], endpoints)
            }
        }
        await Promise.all(Array.from({ length: Math.min(concurrency, items.length) }, sendNext))
        return results
    }

    private async processAlone(
        item: { request: CymbalRequest; estimatedSize: number },
        endpoints: string[]
    ): Promise<CymbalResult> {
        const endpoint = endpoints[jumpConsistentHash(item.request.team_id, endpoints.length)]
        try {
            const [result] = await this.processChunkOrFanOut(`http://${endpoint}:${this.port}`, [item])
            return result
        } catch (error) {
            if (error instanceof CymbalError && error.isRetriable) {
                return { result: 'retry', error: { code: CYMBAL_UNAVAILABLE_CODE, message: error.message } }
            }
            throw error
        }
    }

    /**
     * Process items against a specific Cymbal URL, with size-based chunking.
     */
    private async processExceptionsToUrl(
        url: string,
        items: { request: CymbalRequest; estimatedSize: number }[]
    ): Promise<CymbalResult[]> {
        const chunks = this.chunkByEstimatedSize(items)
        cymbalChunksPerGroupHistogram.observe(chunks.length)
        const allResults: CymbalResult[] = []

        for (const chunk of chunks) {
            allResults.push(...(await this.processChunkOrFanOut(url, chunk)))
        }

        return allResults
    }

    private async processChunkOrFanOut(
        url: string,
        chunk: { request: CymbalRequest; estimatedSize: number }[]
    ): Promise<CymbalResult[]> {
        try {
            return await this.processChunk(
                url,
                chunk.map((item) => item.request)
            )
        } catch (error) {
            if (error instanceof CymbalError && error.isTimeout && chunk.length > 1) {
                // A timeout can come from one slow event, so fan out to find it and keep the others.
                logger.warn('⚠️', 'cymbal_timeout_fan_out', {
                    url,
                    chunkSize: chunk.length,
                })
                return await this.fanOutOnTimeout(url, chunk)
            }
            const result = resultForFailedRequest(error)
            logger.warn('⚠️', 'cymbal_request_failed', {
                url,
                chunkSize: chunk.length,
                result: result.result,
                error: error instanceof Error ? error.message : String(error),
            })
            return chunk.map(() => result)
        }
    }

    /**
     * Fan out a timed-out chunk to individual events. Each event gets a single
     * attempt through processChunk. An event whose own request fails gets the
     * result of that failure, so a timeout comes back as a `retry`.
     */
    private async fanOutOnTimeout(
        url: string,
        items: { request: CymbalRequest; estimatedSize: number }[]
    ): Promise<CymbalResult[]> {
        const results: CymbalResult[] = []
        const concurrency = 10

        for (let i = 0; i < items.length; i += concurrency) {
            const batch = items.slice(i, i + concurrency)
            const batchResults = await Promise.all(
                batch.map(async (item): Promise<CymbalResult> => {
                    try {
                        const [result] = await this.processChunk(url, [item.request])
                        return result
                    } catch (error) {
                        if (error instanceof CymbalError && error.isTimeout) {
                            cymbalPoisonPillCounter.inc()
                            logger.error('🧪', 'cymbal_poison_pill_identified', {
                                uuid: item.request.uuid,
                                teamId: item.request.team_id,
                            })
                        }
                        return resultForFailedRequest(error)
                    }
                })
            )
            results.push(...batchResults)
        }

        return results
    }

    /**
     * Process a single chunk of requests through Cymbal's HTTP API.
     */
    private async processChunk(url: string, requests: CymbalRequest[]): Promise<CymbalResult[]> {
        const { response, durationMs } = await this.makeRequest(url, requests)

        if (response.status >= 400) {
            this.recordMetrics(`error_${response.status}`, durationMs, requests.length)

            logger.warn('⚠️', 'cymbal_error_response', {
                status: response.status,
                batchSize: requests.length,
            })

            // 5xx errors and 429 are retriable
            const isRetriable = response.status >= 500 || response.status === 429
            throw new CymbalError(`Cymbal returned ${response.status}`, isRetriable, false, response.status)
        }

        let rawResults: unknown
        try {
            rawResults = await response.json()
        } catch (error) {
            if (error instanceof SyntaxError) {
                this.recordMetrics('error_invalid_response', durationMs, requests.length)
                throw new ServiceResponseError(`Invalid Cymbal response body: ${error.message}`, false)
            }
            this.recordMetrics('error', durationMs, requests.length)
            throw toCymbalError(error)
        }

        let results: CymbalResult[]
        try {
            results = respondedWithItemResults(response.headers)
                ? parseItemResults(rawResults, CymbalResponseSchema, requests.length)
                : this.parseLegacyResults(rawResults, requests.length)
        } catch (error) {
            if (error instanceof ServiceResponseError) {
                this.recordMetrics('error_invalid_response', durationMs, requests.length)
            }
            throw error
        }

        this.recordMetrics('success', durationMs, requests.length)
        return results
    }

    private parseLegacyResults(body: unknown, expectedLength: number): CymbalResult[] {
        const parsed = LegacyResponseSchema.safeParse(body)
        if (!parsed.success) {
            throw new ServiceResponseError(`Invalid Cymbal response: ${parsed.error.message}`, false)
        }
        if (parsed.data.length !== expectedLength) {
            throw new ServiceResponseError(
                `Cymbal response length mismatch: got ${parsed.data.length}, expected ${expectedLength}`,
                false
            )
        }
        return parsed.data.map((response) => fromLegacyResult(response as CymbalResponse | null))
    }

    /**
     * Split items into chunks using estimated byte sizes. Greedily fills
     * each chunk until adding the next item would exceed maxBodyBytes.
     * A single item that exceeds the limit gets its own chunk.
     */
    private chunkByEstimatedSize(
        items: { request: CymbalRequest; estimatedSize: number }[]
    ): { request: CymbalRequest; estimatedSize: number }[][] {
        const chunks: { request: CymbalRequest; estimatedSize: number }[][] = []
        let currentChunk: { request: CymbalRequest; estimatedSize: number }[] = []
        let currentSize = 0

        for (const item of items) {
            if (currentChunk.length > 0 && currentSize + item.estimatedSize > this.maxBodyBytes) {
                chunks.push(currentChunk)
                currentChunk = [item]
                currentSize = item.estimatedSize
            } else {
                currentChunk.push(item)
                currentSize += item.estimatedSize
            }
        }

        if (currentChunk.length > 0) {
            chunks.push(currentChunk)
        }

        return chunks
    }

    /**
     * Make HTTP request to Cymbal, wrapping network errors as retriable CymbalErrors.
     */
    private async makeRequest(
        url: string,
        requests: CymbalRequest[]
    ): Promise<{ response: FetchResponse; durationMs: number }> {
        const startTime = performance.now()
        try {
            const response = await this.fetch(`${url}/process`, {
                method: 'POST',
                headers: this.requestHeaders,
                body: JSON.stringify(requests),
                timeoutMs: this.timeoutMs,
            })
            return { response, durationMs: performance.now() - startTime }
        } catch (error) {
            const durationMs = performance.now() - startTime
            this.recordMetrics('error', durationMs, requests.length)
            throw toCymbalError(error)
        }
    }

    private recordMetrics(status: string, durationMs: number, batchSize: number): void {
        cymbalRequestDuration.labels({ status }).observe(durationMs)
        cymbalRequestCounter.labels({ status }).inc()
        logger.debug('📊', 'cymbal_batch_request_complete', {
            status,
            durationMs: Math.round(durationMs),
            batchSize,
        })
    }

    /**
     * Health check for Cymbal service.
     */
    async healthCheck(): Promise<boolean> {
        try {
            const response = await this.fetch(`http://${this.hostname}:${this.port}/_liveness`, {
                method: 'GET',
                headers: {},
                body: '',
                timeoutMs: 5000,
            })

            return response.status >= 200 && response.status < 300
        } catch {
            return false
        }
    }
}

async function defaultDnsResolve(hostname: string): Promise<string[]> {
    // dns.resolve4 only queries DNS, so it fails for an address literal. URL keeps the brackets of an IPv6 one.
    if (isIP(hostname.replace(/^\[|\]$/g, '')) !== 0) {
        return [hostname]
    }
    return dns.resolve4(hostname)
}
