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

/** The highlight filter params under their names from before the rename. */
export const RETIRED_FILTER_PARAM_NAMES = ['watch_group', 'watch_category'] as const

/** Newest first: the sort the table falls back to, and the one the URL leaves out. */
export const DEFAULT_OBSERVATIONS_SORT: ObservationsSorting = { columnKey: 'created_at', order: -1 }

interface ObservationListParams {
    limit?: number
    offset?: number
    status?: string
    triggered_by?: string
    backfill_id?: string
    variant?: string
    highlight_group?: string
    highlight_category?: string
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

function resolveOrderByKey(columnKey: string, scannerType: ScannerType | undefined): string | null {
    if (columnKey === 'result') {
        return (scannerType && RESULT_ORDER_KEY_BY_TYPE[scannerType]) ?? null
    }
    return STATIC_ORDER_KEYS[columnKey] ?? null
}

export interface ObservationTableFilters {
    status: ObservationStatusValue[]
    triggeredBy: ObservationTriggeredByValue[]
    verdict: ObservationVerdictValue[]
    tags: string[]
    minScore: number | null
    maxScore: number | null
    subject: string
    dateFrom: string | null
    dateTo: string | null
    backfillId: string | null
    variant: string | null
    highlightGroup: string | null
    highlightCategory: string | null
}

export const DEFAULT_OBSERVATION_TABLE_FILTERS: ObservationTableFilters = {
    status: [],
    triggeredBy: [],
    verdict: [],
    tags: [],
    minScore: null,
    maxScore: null,
    subject: '',
    dateFrom: null,
    dateTo: null,
    backfillId: null,
    variant: null,
    highlightGroup: null,
    highlightCategory: null,
}

export interface ObservationTableState {
    filters: ObservationTableFilters
    sort: ObservationsSorting | null
    page: number
}

const TYPED_FILTER_KEYS: ReadonlySet<keyof ObservationTableFilters> = new Set(['subject', 'minScore', 'maxScore'])

/** Free-text and number inputs change on every keystroke, so their requests wait for typing to pause. */
export function isTypedFilterChange(filters: Partial<ObservationTableFilters>): boolean {
    const keys = Object.keys(filters) as (keyof ObservationTableFilters)[]
    return keys.length > 0 && keys.every((key) => TYPED_FILTER_KEYS.has(key))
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
    | 'highlight_group'
    | 'highlight_category'

type ObservationFilterParams = Pick<ObservationListParams, ObservationFilterParamKeys>

/** The filter (non-pagination, non-sort) params shared by the list/stats endpoints and the URL query string. */
export function observationFilterParams(filters: ObservationTableFilters): ObservationFilterParams {
    const params: ObservationFilterParams = {}
    if (filters.status.length > 0) {
        params.status = filters.status.join(',')
    }
    if (filters.triggeredBy.length > 0) {
        params.triggered_by = filters.triggeredBy.join(',')
    }
    if (filters.verdict.length > 0) {
        params.verdict = filters.verdict.join(',')
    }
    if (filters.tags.length > 0) {
        params.tags = filters.tags.join(',')
    }
    if (filters.minScore !== null) {
        params.min_score = filters.minScore
    }
    if (filters.maxScore !== null) {
        params.max_score = filters.maxScore
    }
    if (filters.subject.trim()) {
        params.recording_subject = filters.subject.trim()
    }
    if (filters.dateFrom) {
        params.date_from = filters.dateFrom
    }
    if (filters.dateTo) {
        params.date_to = filters.dateTo
    }
    if (filters.backfillId) {
        params.backfill_id = filters.backfillId
    }
    if (filters.variant) {
        params.variant = filters.variant
    }
    if (filters.highlightGroup) {
        params.highlight_group = filters.highlightGroup
    }
    if (filters.highlightCategory) {
        params.highlight_category = filters.highlightCategory
    }
    return params
}

/**
 * The observations table's filter + sort + page as URL query params. The scanner page's URL sync and
 * the observation detail links both build from this, so the view a reader returns to via "back" is by
 * construction the same one the list URL writes.
 */
export function observationListUrlParams({
    filters,
    sort,
    page,
}: ObservationTableState): Record<string, string | number> {
    const params: Record<string, string | number> = { ...observationFilterParams(filters) }
    const sortParam = serializeSortParam(sort, DEFAULT_OBSERVATIONS_SORT)
    if (sortParam) {
        params.sort = sortParam
    }
    if (page > 1) {
        params.page = page
    }
    return params
}

/** Reads old `watch_*` params as their highlight names, since links shared before the rename carry them and URL params are frozen. */
export function withHighlightAliases<T extends Record<string, unknown>>(searchParams: T): T {
    return {
        ...searchParams,
        highlight_group: searchParams.highlight_group ?? searchParams.watch_group,
        highlight_category: searchParams.highlight_category ?? searchParams.watch_category,
    }
}

/** A backend from before the rename ignores the highlight names and returns unfiltered rows, so requests also send the old names. */
export function withRetiredFilterParams<T extends { highlight_group?: string; highlight_category?: string }>(
    params: T
): T & { watch_group?: string; watch_category?: string } {
    return {
        ...params,
        ...(params.highlight_group ? { watch_group: params.highlight_group } : {}),
        ...(params.highlight_category ? { watch_category: params.highlight_category } : {}),
    }
}

/** Translate kea filter + sort state into the query params accepted by the list and stats endpoints. */
export function buildObservationListParams(
    { filters, sort, scanner }: Pick<ObservationTableState, 'filters' | 'sort'> & { scanner: ReplayScanner | null },
    limit?: number,
    offset?: number
): ObservationListParams {
    const params: ObservationListParams = withRetiredFilterParams(observationFilterParams(filters))
    if (limit !== undefined) {
        params.limit = limit
    }
    if (offset !== undefined && offset > 0) {
        params.offset = offset
    }
    if (sort) {
        const orderKey = resolveOrderByKey(sort.columnKey, scanner?.scanner_type)
        if (orderKey) {
            params.order_by = sort.order === -1 ? `-${orderKey}` : orderKey
        }
    }
    return params
}

/** The inverse of observationListUrlParams: reads the table's filter + sort + page back out of the URL. */
export function parseObservationListUrl(searchParams: Record<string, any>): ObservationTableState {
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
    const { highlight_group: highlightGroupRaw, highlight_category: highlightCategoryRaw } =
        withHighlightAliases(searchParams)
    const highlightGroup = typeof highlightGroupRaw === 'string' ? highlightGroupRaw : null
    const highlightCategory = highlightGroup && typeof highlightCategoryRaw === 'string' ? highlightCategoryRaw : null
    return {
        page,
        sort,
        filters: {
            status,
            triggeredBy,
            verdict,
            tags,
            minScore,
            maxScore,
            subject,
            dateFrom,
            dateTo,
            backfillId,
            variant,
            highlightGroup,
            highlightCategory,
        },
    }
}
