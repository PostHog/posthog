import { Counter, Histogram } from 'prom-client'

import { InternalFetchService } from '~/common/services/internal-fetch'
import { parseJSON } from '~/common/utils/json-parse'
import { logger, serializeError } from '~/common/utils/logger'
import { Team } from '~/types'

import { HogFunctionFilters } from '../../types'
import { isTimeoutError } from '../../utils/cdp-fetch'

export interface BlastRadiusResponse {
    users_affected: number
    total_users: number
}

export interface AudienceSnapshotPageResponse {
    users_affected: Array<string>
    // The A/B test arm of each member, in the same order, on an A/B test send.
    arms?: Array<'control' | 'test' | 'held'>
    cursor: string | null
    has_more: boolean
}

export interface AudienceSnapshotResponse {
    status: 'resolving' | 'ready' | 'failed'
    audience_size: number | null
    error: string | null
    // Absent from a Django that predates it.
    skipped_test_account_filters?: string[]
}

export interface AccountAudienceResponse {
    accounts: Array<string>
    cursor: string | null
    has_more: boolean
    group_type: string
}

const counterAudienceFetchTimeout = new Counter({
    name: 'cdp_batch_hog_flow_audience_fetch_timeout',
    help: 'An audience fetch for a batch hog flow exceeded its client-side timeout budget',
    labelNames: ['endpoint'],
})

// Bucket edges sit around the fetch budget; instrumented_function_duration_seconds jumps from 25.6s to 102.4s.
const histogramAudienceFetchDuration = new Histogram({
    name: 'cdp_batch_hog_flow_audience_fetch_duration_seconds',
    help: 'Wall time of one audience fetch for a batch hog flow, from request to response body read',
    labelNames: ['endpoint', 'outcome'], // success | timeout | error
    buckets: [1, 2, 5, 10, 20, 30, 40, 50, 60, 90, 120],
})

export type AudienceFetchEndpoint =
    | 'user_blast_radius'
    | 'account_audience'
    | 'audience_snapshot'
    | 'audience_snapshot_page'

/**
 * An audience fetch used its full CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS budget.
 * The client aborted the request. The query behind the endpoint keeps running server-side
 * until the HogQL execution cap, so a timeout means the query is too slow, and not that
 * Django is unreachable. The two failures need different operator action, so they get
 * different error types.
 */
export class AudienceFetchTimeoutError extends Error {
    override name = 'AudienceFetchTimeoutError'

    constructor(
        public readonly endpoint: AudienceFetchEndpoint,
        public readonly timeoutMs: number
    ) {
        super(
            `Audience fetch to ${endpoint} timed out after ${timeoutMs}ms. The audience query did not finish ` +
                `inside CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS.`
        )
    }
}

/**
 * Service for querying persons via Django internal API for batch HogFlow processing.
 * Calls internal endpoints authenticated with INTERNAL_API_SECRET.
 * Endpoints: /internal/hog_flows/user_blast_radius, /internal/hog_flows/account_audience and the batch job audience snapshot endpoints
 */
export class HogFlowBatchPersonQueryService {
    constructor(
        private internalFetchService: InternalFetchService,
        private audienceFetchTimeoutMs: number
    ) {}

    /**
     * Raise the error the caller sees for a transport failure. A timeout gets its own error
     * type and its own counter, because the audience query is too slow for the budget. Any
     * other transport error keeps its original type.
     */
    private failFetch(
        endpoint: AudienceFetchEndpoint,
        urlPath: string,
        fetchError: Error | null,
        durationMs: number
    ): never {
        if (isTimeoutError(fetchError)) {
            counterAudienceFetchTimeout.labels({ endpoint }).inc()
            histogramAudienceFetchDuration.labels({ endpoint, outcome: 'timeout' }).observe(durationMs / 1000)
            logger.error('Audience fetch timed out', {
                endpoint,
                urlPath,
                durationMs,
                timeoutMs: this.audienceFetchTimeoutMs,
                error: serializeError(fetchError),
            })
            throw new AudienceFetchTimeoutError(endpoint, this.audienceFetchTimeoutMs)
        }

        histogramAudienceFetchDuration.labels({ endpoint, outcome: 'error' }).observe(durationMs / 1000)
        logger.error('Error fetching audience from Django', {
            endpoint,
            urlPath,
            durationMs,
            error: serializeError(fetchError),
        })
        throw fetchError ?? new Error(`Audience fetch to ${endpoint} returned no response`)
    }

    private async fetchAudience<T>(
        endpoint: AudienceFetchEndpoint,
        urlPath: `/${string}`,
        body: Record<string, unknown>,
        failureLabel: string
    ): Promise<T> {
        const startedAt = performance.now()
        const { fetchResponse, fetchError } = await this.internalFetchService.fetch({
            urlPath,
            fetchParams: {
                method: 'POST',
                timeoutMs: this.audienceFetchTimeoutMs,
                body: JSON.stringify(body),
            },
        })
        const elapsedMs = (): number => Math.round(performance.now() - startedAt)

        if (!fetchResponse || fetchError) {
            this.failFetch(endpoint, urlPath, fetchError, elapsedMs())
        }

        const text = await fetchResponse.text()
        const durationMs = elapsedMs()

        if (fetchResponse.status !== 200) {
            histogramAudienceFetchDuration.labels({ endpoint, outcome: 'error' }).observe(durationMs / 1000)
            logger.error(`Failed to fetch ${failureLabel} from Django`, {
                status: fetchResponse.status,
                error: text,
                urlPath,
                durationMs,
            })
            throw new Error(`Failed to fetch ${failureLabel}: ${fetchResponse.status} ${text}`)
        }

        histogramAudienceFetchDuration.labels({ endpoint, outcome: 'success' }).observe(durationMs / 1000)
        if (durationMs * 2 > this.audienceFetchTimeoutMs) {
            // The histogram has no team label; the urlPath here does.
            logger.warn('Slow audience fetch', {
                endpoint,
                urlPath,
                durationMs,
                timeoutMs: this.audienceFetchTimeoutMs,
            })
        }
        return parseJSON(text) as T
    }

    /**
     * Get count of users affected by filters
     */
    async getBlastRadius(
        team: Team,
        filters: Pick<HogFunctionFilters, 'properties' | 'filter_test_accounts'>,
        groupTypeIndex?: number
    ): Promise<BlastRadiusResponse> {
        // The /internal endpoints aren't exposed publicly and require INTERNAL_API_SECRET for authentication
        const urlPath = `/api/projects/${team.id}/internal/hog_flows/user_blast_radius` as const

        try {
            return await this.fetchAudience<BlastRadiusResponse>(
                'user_blast_radius',
                urlPath,
                { filters, group_type_index: groupTypeIndex },
                'blast radius'
            )
        } catch (error) {
            logger.error('Error calling blast radius endpoint', { error: serializeError(error), urlPath })
            throw error
        }
    }

    /** The first call starts resolving the run's whole audience; later calls only report its status. */
    async requestAudienceSnapshot(
        team: Team,
        batchJobId: string,
        options: {
            dedupeKey?: 'email'
            maxAudienceSize: number
            // The members to store as the audience instead of resolving it, sent in chunks from `offset`.
            members?: { personIds: string[]; offset: number; done: boolean }
        }
    ): Promise<AudienceSnapshotResponse> {
        const urlPath =
            `/api/projects/${team.id}/internal/hog_flows/batch_jobs/${batchJobId}/audience_snapshot` as const

        try {
            return await this.fetchAudience<AudienceSnapshotResponse>(
                'audience_snapshot',
                urlPath,
                {
                    dedupe_key: options.dedupeKey ?? null,
                    max_audience_size: options.maxAudienceSize,
                    ...(options.members
                        ? {
                              members: {
                                  person_ids: options.members.personIds,
                                  offset: options.members.offset,
                                  done: options.members.done,
                              },
                          }
                        : {}),
                },
                'audience snapshot'
            )
        } catch (error) {
            logger.error('Error calling audience snapshot endpoint', { error: serializeError(error), urlPath })
            throw error
        }
    }

    async getAudienceSnapshotPage(
        team: Team,
        batchJobId: string,
        cursor?: string | null,
        arms?: Array<'control' | 'test' | 'held'>
    ): Promise<AudienceSnapshotPageResponse> {
        const urlPath = `/api/projects/${team.id}/internal/hog_flows/batch_jobs/${batchJobId}/audience_page` as const

        try {
            return await this.fetchAudience<AudienceSnapshotPageResponse>(
                'audience_snapshot_page',
                urlPath,
                { cursor: cursor || null, ...(arms ? { arms } : {}) },
                'audience snapshot page'
            )
        } catch (error) {
            logger.error('Error calling audience snapshot page endpoint', { error: serializeError(error), urlPath })
            throw error
        }
    }

    /**
     * Page a customer analytics account audience (external ids), cursor-paginated.
     */
    async getAccountAudiencePage(
        team: Team,
        filters: unknown,
        cursor?: string | null
    ): Promise<AccountAudienceResponse> {
        const urlPath = `/api/projects/${team.id}/internal/hog_flows/account_audience` as const

        try {
            return await this.fetchAudience<AccountAudienceResponse>(
                'account_audience',
                urlPath,
                { filters, cursor: cursor || null },
                'account audience'
            )
        } catch (error) {
            logger.error('Error calling account audience endpoint', { error: serializeError(error), urlPath })
            throw error
        }
    }
}
