import { ObservationStatusEnumApi, ObservationTriggerEnumApi } from '../generated/api.schemas'
import type { ReplayObservationApi } from '../generated/api.schemas'
import {
    type UrlSorting,
    parseCsvParam,
    parseNumericParam,
    parseSortParam,
    serializeSortParam,
} from '../utils/urlParams'
import type { ObservationVerdictValue } from './replayScannerLogic'
import type { ReplayScanner, ScannerType } from './types'

export type ObservationStatusValue = ReplayObservationApi['status']
export type ObservationTriggeredByValue = ReplayObservationApi['triggered_by']

// Derived from the generated runtime enums so a backend enum change can't strand a stale copy here.
const OBSERVATION_STATUS_VALUES: readonly ObservationStatusValue[] = Object.values(ObservationStatusEnumApi)
const OBSERVATION_TRIGGERED_BY_VALUES: readonly ObservationTriggeredByValue[] = Object.values(ObservationTriggerEnumApi)
const OBSERVATION_VERDICT_VALUES: readonly ObservationVerdictValue[] = ['yes', 'no', 'inconclusive']

/** Newest first: the sort the table falls back to, and the one the URL leaves out. */
export const DEFAULT_OBSERVATIONS_SORT: ObservationsSorting = { columnKey: 'created_at', order: -1 }

export interface ObservationListParams {
    limit?: number
    offset?: number
    status?: string
    triggered_by?: string
    backfill_id?: string
    variant?: string
    watch_group?: string
    watch_category?: string
    verdict?: string
    tags?: string
    min_score?: number
    max_score?: number
    recording_subject?: string
    date_from?: string
    date_to?: string
    order_by?: string
}

export type ObservationsSorting = UrlSorting

const STATIC_ORDER_KEYS: Record<string, string> = {
    created_at: 'created_at',
    version: 'scanner_version',
    recording_subject: 'recording_subject_email',
    confidence: 'result_confidence',
}
// Only monitor and scorer have a JSONB-backed Result sort key on the server.
const RESULT_ORDER_KEY_BY_TYPE: Partial<Record<ScannerType, string>> = {
    scorer: 'result_score',
    monitor: 'result_verdict',
}

export function resolveOrderByKey(columnKey: string, scannerType: ScannerType | undefined): string | null {
    if (columnKey === 'result') {
        return (scannerType && RESULT_ORDER_KEY_BY_TYPE[scannerType]) ?? null
    }
    return STATIC_ORDER_KEYS[columnKey] ?? null
}

export interface ObservationFilterValues {
    observationStatusFilter: ObservationStatusValue[]
    observationTriggeredByFilter: ObservationTriggeredByValue[]
    observationVerdictFilter: ObservationVerdictValue[]
    observationTagFilter: string[]
    observationMinScoreFilter: number | null
    observationMaxScoreFilter: number | null
    observationSubjectFilter: string
    observationDateFrom: string | null
    observationDateTo: string | null
    observationBackfillFilter: string | null
    observationVariantFilter: string | null
    observationWatchGroupFilter: string | null
    observationWatchCategoryFilter: string | null
}

type ObservationFilterParamKeys =
    | 'status'
    | 'triggered_by'
    | 'verdict'
    | 'tags'
    | 'min_score'
    | 'max_score'
    | 'recording_subject'
    | 'date_from'
    | 'date_to'
    | 'backfill_id'
    | 'variant'
    | 'watch_group'
    | 'watch_category'

export type ObservationFilterParams = Pick<ObservationListParams, ObservationFilterParamKeys>

/** The filter (non-pagination, non-sort) params shared by the list/stats endpoints and the URL query string. */
export function observationFilterParams(values: ObservationFilterValues): ObservationFilterParams {
    const params: ObservationFilterParams = {}
    if (values.observationStatusFilter.length > 0) {
        params.status = values.observationStatusFilter.join(',')
    }
    if (values.observationTriggeredByFilter.length > 0) {
        params.triggered_by = values.observationTriggeredByFilter.join(',')
    }
    if (values.observationVerdictFilter.length > 0) {
        params.verdict = values.observationVerdictFilter.join(',')
    }
    if (values.observationTagFilter.length > 0) {
        params.tags = values.observationTagFilter.join(',')
    }
    if (values.observationMinScoreFilter !== null) {
        params.min_score = values.observationMinScoreFilter
    }
    if (values.observationMaxScoreFilter !== null) {
        params.max_score = values.observationMaxScoreFilter
    }
    if (values.observationSubjectFilter.trim()) {
        params.recording_subject = values.observationSubjectFilter.trim()
    }
    if (values.observationDateFrom) {
        params.date_from = values.observationDateFrom
    }
    if (values.observationDateTo) {
        params.date_to = values.observationDateTo
    }
    if (values.observationBackfillFilter) {
        params.backfill_id = values.observationBackfillFilter
    }
    if (values.observationVariantFilter) {
        params.variant = values.observationVariantFilter
    }
    if (values.observationWatchGroupFilter) {
        params.watch_group = values.observationWatchGroupFilter
    }
    if (values.observationWatchCategoryFilter) {
        params.watch_category = values.observationWatchCategoryFilter
    }
    return params
}

/**
 * The observations table's filter + sort + page as URL query params. The scanner page's URL sync and
 * the observation detail links both build from this, so the view a reader returns to via "back" is by
 * construction the same one the list URL writes.
 */
export function observationListUrlParams(
    values: ObservationFilterValues & { observationsSort: ObservationsSorting | null; observationsPage: number }
): Record<string, string | number> {
    const params: Record<string, string | number> = { ...observationFilterParams(values) }
    const sort = serializeSortParam(values.observationsSort, DEFAULT_OBSERVATIONS_SORT)
    if (sort) {
        params.sort = sort
    }
    if (values.observationsPage > 1) {
        params.page = values.observationsPage
    }
    return params
}

/** Translate kea filter + sort state into the query params accepted by the list and stats endpoints. */
export function buildObservationListParams(
    values: ObservationFilterValues & {
        observationsSort: ObservationsSorting | null
        scanner: ReplayScanner | null
    },
    limit?: number,
    offset?: number
): ObservationListParams {
    const params: ObservationListParams = { ...observationFilterParams(values) }
    if (limit !== undefined) {
        params.limit = limit
    }
    if (offset !== undefined && offset > 0) {
        params.offset = offset
    }
    if (values.observationsSort) {
        const orderKey = resolveOrderByKey(values.observationsSort.columnKey, values.scanner?.scanner_type)
        if (orderKey) {
            params.order_by = values.observationsSort.order === -1 ? `-${orderKey}` : orderKey
        }
    }
    return params
}
export type ObservationListUrlState = ObservationFilterValues & {
    observationsSort: ObservationsSorting
    observationsPage: number
}

/** The inverse of observationListUrlParams: reads the table's filter + sort + page back out of the URL. */
export function parseObservationListUrl(searchParams: Record<string, any>): ObservationListUrlState {
    const pageRaw = Number(searchParams.page ?? 1)
    const page = Number.isFinite(pageRaw) ? Math.max(1, pageRaw) : 1
    const sort = parseSortParam(searchParams.sort) ?? DEFAULT_OBSERVATIONS_SORT
    const status = parseCsvParam<ObservationStatusValue>(searchParams.status, OBSERVATION_STATUS_VALUES)
    const triggeredBy = parseCsvParam<ObservationTriggeredByValue>(
        searchParams.triggered_by,
        OBSERVATION_TRIGGERED_BY_VALUES
    )
    const verdict = parseCsvParam<ObservationVerdictValue>(searchParams.verdict, OBSERVATION_VERDICT_VALUES)
    const tags = parseCsvParam<string>(searchParams.tags)
    const minScore = parseNumericParam(searchParams.min_score)
    const maxScore = parseNumericParam(searchParams.max_score)
    const subjectRaw = searchParams.recording_subject
    // String() so a numeric-looking subject (`?recording_subject=12345`) survives the router's coercion.
    const subject =
        typeof subjectRaw === 'string' ? subjectRaw : typeof subjectRaw === 'number' ? String(subjectRaw) : ''
    const dateFrom = typeof searchParams.date_from === 'string' ? searchParams.date_from : null
    const dateTo = typeof searchParams.date_to === 'string' ? searchParams.date_to : null
    const backfillId = typeof searchParams.backfill_id === 'string' ? searchParams.backfill_id : null
    // The new-scanner wizard reads its own `?variant=` for an experiment deep link; this list
    // filter only runs on a saved scanner's page. String() so a numeric key survives the router.
    const variantRaw = searchParams.variant
    const variant = typeof variantRaw === 'string' || typeof variantRaw === 'number' ? String(variantRaw) || null : null
    const watchGroup = typeof searchParams.watch_group === 'string' ? searchParams.watch_group : null
    const watchCategory =
        watchGroup && typeof searchParams.watch_category === 'string' ? searchParams.watch_category : null
    return {
        observationsPage: page,
        observationsSort: sort,
        observationStatusFilter: status,
        observationTriggeredByFilter: triggeredBy,
        observationVerdictFilter: verdict,
        observationTagFilter: tags,
        observationMinScoreFilter: minScore,
        observationMaxScoreFilter: maxScore,
        observationSubjectFilter: subject,
        observationDateFrom: dateFrom,
        observationDateTo: dateTo,
        observationBackfillFilter: backfillId,
        observationVariantFilter: variant,
        observationWatchGroupFilter: watchGroup,
        observationWatchCategoryFilter: watchCategory,
    }
}
