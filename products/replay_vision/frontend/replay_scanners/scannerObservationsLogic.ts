import {
    MakeLogicType,
    actions,
    afterMount,
    connect,
    isBreakpoint,
    kea,
    key,
    listeners,
    path,
    props,
    reducers,
    selectors,
} from 'kea'
import { actionToUrl, router, urlToAction } from 'kea-router'

import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { objectsEqual } from 'lib/utils/objects'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import {
    visionScannersObservationsList,
    visionScannersObservationsStatsRetrieve,
    visionScannersObserveCreate,
} from '../generated/api'
import { ObservationStatusEnumApi, ObservationTriggerEnumApi } from '../generated/api.schemas'
import type { ObservationStatsApi, ReplayObservationApi } from '../generated/api.schemas'
import { OBSERVE_POLL_GRACE_MS, scheduleObservationPoll, shouldPollObservations } from '../logics/observationPolling'
import { requestObservationRetry } from '../logics/observationRetry'
import { refreshVisionQuota } from '../logics/visionQuotaLogic'
import { neighborFilterParams } from '../observations/replayObservationLogic'
import { lastObservationsPage } from '../observations/replayObservationSceneLogic'
import { observationClipboardText } from '../utils/observation'
import {
    type UrlSorting,
    parseCsvParam,
    parseNumericParam,
    parseSortParam,
    serializeSortParam,
} from '../utils/urlParams'
import { type ObservationVerdictValue, replayScannerLogic } from './replayScannerLogic'
import { ReplayScannerTab } from './replayScannerSceneLogic'
import type { ObservationStatusStats } from './scannerStats'
import { availableTagsFromStats, daysFromDateRange, deriveObservationStatusStats } from './scannerStats'
import { OBSERVATION_LIST_URL_PARAM_KEYS, ReplayScanner, ScannerType } from './types'
import type { ScannerFormValues } from './types'

export type ObservationStatusValue = ReplayObservationApi['status']
export type ObservationTriggeredByValue = ReplayObservationApi['triggered_by']

// Derived from the generated runtime enums so a backend enum change can't strand a stale copy here.
const OBSERVATION_STATUS_VALUES: readonly ObservationStatusValue[] = Object.values(ObservationStatusEnumApi)
const OBSERVATION_TRIGGERED_BY_VALUES: readonly ObservationTriggeredByValue[] = Object.values(ObservationTriggerEnumApi)
const OBSERVATION_VERDICT_VALUES: readonly ObservationVerdictValue[] = ['yes', 'no', 'inconclusive']

export const OBSERVATIONS_PAGE_SIZE = 50
/** Newest first: the sort the table falls back to, and the one the URL leaves out. */
const DEFAULT_OBSERVATIONS_SORT: ObservationsSorting = { columnKey: 'created_at', order: -1 }
// Past this many rows the clipboard is the wrong tool.
const COPY_ALL_OBSERVATIONS_LIMIT = 500

interface ObservationListParams {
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

interface ObservationFilterValues {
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

/** The filter (non-pagination, non-sort) params shared by the list/stats endpoints and the URL query string. */
function observationFilterParams(
    values: ObservationFilterValues
): Pick<ObservationListParams, ObservationFilterParamKeys> {
    const params: Pick<ObservationListParams, ObservationFilterParamKeys> = {}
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

export interface ScannerObservationsLogicProps {
    id: string
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerObservationsLogicValues {
    scanner: ScannerFormValues // replayScannerLogic
    availableTags: string[]
    chartDateFrom: string | null
    chartDateTo: string | null
    copyingAllObservations: boolean
    hasActiveObservationFilters: boolean
    hasObservationsInFlight: boolean
    observationBackfillFilter: string | null
    observationDateFrom: string | null
    observationDateTo: string | null
    observationDetailLinkParams: Record<string, number | string>
    observationMaxScoreFilter: number | null
    observationMinScoreFilter: number | null
    observationStats: ObservationStatusStats
    observationStatsApi: ObservationStatsApi | null
    observationStatsApiLoading: boolean
    observationStatusFilter: ObservationStatusValue[]
    observationSubjectFilter: string
    observationTagFilter: string[]
    observationTriggeredByFilter: ObservationTriggeredByValue[]
    observationVariantFilter: string | null
    observationVerdictFilter: ObservationVerdictValue[]
    observationWatchCategoryFilter: string | null
    observationWatchGroupFilter: string | null
    observations: ReplayObservationApi[]
    observationsActive: boolean
    observationsLoading: boolean
    observationsPage: number
    observationsSort: ObservationsSorting | null
    observationsTotal: number
    onDemandObservationSuccessCount: number
    pollUntil: number
    retryingObservationIds: string[]
    triggeringOnDemandObservation: boolean
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerObservationsLogicActions {
    loadScannerSuccess: (scanner: ScannerFormValues) => {
        scanner: ScannerFormValues
    } // replayScannerLogic
    clearObservationFilters: () => {
        value: true
    }
    copyAllObservations: () => {
        value: true
    }
    copyAllObservationsFinished: () => {
        value: true
    }
    loadObservationStats: () => {
        value: true
    }
    loadObservationStatsFailure: () => {
        value: true
    }
    loadObservationStatsSuccess: (stats: ObservationStatsApi) => {
        stats: ObservationStatsApi
    }
    loadObservations: (background?: any) => {
        background: any
    }
    loadObservationsFailure: () => {
        value: true
    }
    loadObservationsSuccess: (
        observations: ReplayObservationApi[],
        total: number
    ) => {
        observations: ReplayObservationApi[]
        total: number
    }
    refreshObservations: () => {
        value: true
    }
    restoreObservationsTableState: (state: {
        backfillId: string | null
        dateFrom: string | null
        dateTo: string | null
        maxScore: number | null
        minScore: number | null
        page: number
        sort: ObservationsSorting | null
        status: ObservationStatusValue[]
        subject: string
        tags: string[]
        triggeredBy: ObservationTriggeredByValue[]
        variant: string | null
        verdict: ObservationVerdictValue[]
        watchCategory: string | null
        watchGroup: string | null
    }) => {
        backfillId: string | null
        dateFrom: string | null
        dateTo: string | null
        maxScore: number | null
        minScore: number | null
        page: number
        sort: ObservationsSorting | null
        status: ObservationStatusValue[]
        subject: string
        tags: string[]
        triggeredBy: ObservationTriggeredByValue[]
        variant: string | null
        verdict: ObservationVerdictValue[]
        watchCategory: string | null
        watchGroup: string | null
    }
    retryObservation: (observationId: string) => {
        observationId: string
    }
    retryObservationFailure: (observationId: string) => {
        observationId: string
    }
    retryObservationSuccess: (observationId: string) => {
        observationId: string
    }
    setChartDateRange: (
        dateFrom: string | null,
        dateTo: string | null
    ) => {
        dateFrom: string | null
        dateTo: string | null
    }
    setObservationBackfillFilter: (value: string | null) => {
        value: string | null
    }
    setObservationDateRange: (
        dateFrom: string | null,
        dateTo: string | null
    ) => {
        dateFrom: string | null
        dateTo: string | null
    }
    setObservationScoreRange: (
        minScore: number | null,
        maxScore: number | null
    ) => {
        maxScore: number | null
        minScore: number | null
    }
    setObservationStatusFilter: (values: ObservationStatusValue[]) => {
        values: ObservationStatusEnumApi[]
    }
    setObservationSubjectFilter: (value: string) => {
        value: string
    }
    setObservationTagFilter: (values: string[]) => {
        values: string[]
    }
    setObservationTriggeredByFilter: (values: ObservationTriggeredByValue[]) => {
        values: ObservationTriggerEnumApi[]
    }
    setObservationVariantFilter: (value: string | null) => {
        value: string | null
    }
    setObservationVerdictFilter: (values: ObservationVerdictValue[]) => {
        values: ObservationVerdictValue[]
    }
    setObservationWatchGroupFilter: (value: string | null) => {
        value: string | null
    }
    setObservationsActive: (active: boolean) => {
        active: boolean
    }
    setObservationsPage: (page: number) => {
        page: number
    }
    setObservationsSort: (sorting: ObservationsSorting | null) => {
        sorting: ObservationsSorting | null
    }
    triggerOnDemandObservation: (
        sessionId: string,
        silent?: any
    ) => {
        sessionId: string
        silent: any
    }
    triggerOnDemandObservationFailure: () => {
        value: true
    }
    triggerOnDemandObservationSuccess: () => {
        value: true
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerObservationsLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        hasObservationsInFlight: (observationStatsApi: ObservationStatsApi | null) => boolean
        hasActiveObservationFilters: (
            observationStatusFilter: ObservationStatusEnumApi[],
            observationTriggeredByFilter: ObservationTriggerEnumApi[],
            observationVerdictFilter: ObservationVerdictValue[],
            observationTagFilter: string[],
            observationMinScoreFilter: number | null,
            observationMaxScoreFilter: number | null,
            observationSubjectFilter: string,
            observationDateFrom: string | null,
            observationDateTo: string | null,
            observationBackfillFilter: string | null,
            observationVariantFilter: string | null,
            observationWatchGroupFilter: string | null
        ) => boolean
        observationDetailLinkParams: (
            observationsPage: number,
            observationStatusFilter: ObservationStatusEnumApi[],
            observationTriggeredByFilter: ObservationTriggerEnumApi[],
            observationVerdictFilter: ObservationVerdictValue[],
            observationTagFilter: string[],
            observationMinScoreFilter: number | null,
            observationMaxScoreFilter: number | null,
            observationSubjectFilter: string,
            observationDateFrom: string | null,
            observationDateTo: string | null,
            observationBackfillFilter: string | null,
            observationVariantFilter: string | null,
            observationWatchGroupFilter: string | null,
            observationWatchCategoryFilter: string | null,
            observationsSort: ObservationsSorting | null,
            scanner: ScannerFormValues
        ) => Record<string, number | string>
        availableTags: (observationStatsApi: ObservationStatsApi | null) => string[]
        observationStats: (observationStatsApi: ObservationStatsApi | null) => ObservationStatusStats
    }
}

export type scannerObservationsLogicType = MakeLogicType<
    scannerObservationsLogicValues,
    scannerObservationsLogicActions,
    ScannerObservationsLogicProps,
    scannerObservationsLogicMeta
>

export const scannerObservationsLogic = kea<scannerObservationsLogicType>([
    path(['products', 'replay_vision', 'frontend', 'replay_scanners', 'scannerObservationsLogic']),
    props({} as ScannerObservationsLogicProps),
    key((props) => props.id),
    connect((props: ScannerObservationsLogicProps) => ({
        values: [replayScannerLogic({ id: props.id }), ['scanner']],
        actions: [replayScannerLogic({ id: props.id }), ['loadScannerSuccess']],
    })),

    actions({
        setObservationsActive: (active: boolean) => ({ active }),
        loadObservations: (background = false) => ({ background }),
        loadObservationsSuccess: (observations: ReplayObservationApi[], total: number) => ({ observations, total }),
        loadObservationsFailure: true,
        setObservationsPage: (page: number) => ({ page }),
        setObservationsSort: (sorting: ObservationsSorting | null) => ({ sorting }),
        loadObservationStats: true,
        loadObservationStatsSuccess: (stats: ObservationStatsApi) => ({ stats }),
        loadObservationStatsFailure: true,
        setObservationStatusFilter: (values: ObservationStatusValue[]) => ({ values }),
        setObservationTriggeredByFilter: (values: ObservationTriggeredByValue[]) => ({ values }),
        setObservationVerdictFilter: (values: ObservationVerdictValue[]) => ({ values }),
        setObservationTagFilter: (values: string[]) => ({ values }),
        setObservationScoreRange: (minScore: number | null, maxScore: number | null) => ({ minScore, maxScore }),
        setObservationSubjectFilter: (value: string) => ({ value }),
        setObservationDateRange: (dateFrom: string | null, dateTo: string | null) => ({ dateFrom, dateTo }),
        setObservationBackfillFilter: (value: string | null) => ({ value }),
        setObservationVariantFilter: (value: string | null) => ({ value }),
        setObservationWatchGroupFilter: (value: string | null) => ({ value }),
        clearObservationFilters: true,
        restoreObservationsTableState: (state: {
            page: number
            sort: ObservationsSorting | null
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
            watchGroup: string | null
            watchCategory: string | null
        }) => state,
        setChartDateRange: (dateFrom: string | null, dateTo: string | null) => ({ dateFrom, dateTo }),
        // `silent` skips the success toast, since the list view has its own inline spinner/result feedback.
        triggerOnDemandObservation: (sessionId: string, silent = false) => ({ sessionId, silent }),
        triggerOnDemandObservationSuccess: true,
        triggerOnDemandObservationFailure: true,
        retryObservation: (observationId: string) => ({ observationId }),
        retryObservationSuccess: (observationId: string) => ({ observationId }),
        retryObservationFailure: (observationId: string) => ({ observationId }),
        refreshObservations: true,
        copyAllObservations: true,
        copyAllObservationsFinished: true,
    }),

    reducers({
        observationsActive: [false, { setObservationsActive: (_, { active }) => active }],
        triggeringOnDemandObservation: [
            false,
            {
                triggerOnDemandObservation: () => true,
                triggerOnDemandObservationSuccess: () => false,
                triggerOnDemandObservationFailure: () => false,
            },
        ],
        copyingAllObservations: [
            false,
            {
                copyAllObservations: () => true,
                copyAllObservationsFinished: () => false,
            },
        ],
        onDemandObservationSuccessCount: [
            0,
            {
                triggerOnDemandObservationSuccess: (state: number) => state + 1,
            },
        ],
        pollUntil: [
            0,
            {
                triggerOnDemandObservationSuccess: () => Date.now() + OBSERVE_POLL_GRACE_MS,
                // The replacement row is inserted by the workflow moments after the retry 202 lands.
                retryObservationSuccess: () => Date.now() + OBSERVE_POLL_GRACE_MS,
            },
        ],
        retryingObservationIds: [
            [] as string[],
            {
                retryObservation: (state: string[], { observationId }: { observationId: string }) => [
                    ...state,
                    observationId,
                ],
                retryObservationSuccess: (state: string[], { observationId }: { observationId: string }) =>
                    state.filter((id) => id !== observationId),
                retryObservationFailure: (state: string[], { observationId }: { observationId: string }) =>
                    state.filter((id) => id !== observationId),
            },
        ],
        observations: [
            [] as ReplayObservationApi[],
            {
                loadObservationsSuccess: (_, { observations }) => observations,
            },
        ],
        observationsTotal: [
            0,
            {
                loadObservationsSuccess: (_, { total }) => total,
            },
        ],
        observationsPage: [
            1,
            {
                setObservationsPage: (_, { page }) => Math.max(1, page),
                // Filter / sort changes can shift rows around so the current page may no longer make sense; reset.
                setObservationStatusFilter: () => 1,
                setObservationTriggeredByFilter: () => 1,
                setObservationVerdictFilter: () => 1,
                setObservationTagFilter: () => 1,
                setObservationScoreRange: () => 1,
                setObservationSubjectFilter: () => 1,
                setObservationDateRange: () => 1,
                setObservationBackfillFilter: () => 1,
                setObservationVariantFilter: () => 1,
                setObservationWatchGroupFilter: () => 1,
                setObservationsSort: () => 1,
                clearObservationFilters: () => 1,
                restoreObservationsTableState: (_, { page }) => Math.max(1, page),
            },
        ],
        observationsSort: [
            { columnKey: 'created_at', order: -1 } as ObservationsSorting | null,
            {
                setObservationsSort: (_, { sorting }) => sorting,
                restoreObservationsTableState: (_, { sort }) => sort,
            },
        ],
        observationsLoading: [
            false,
            {
                // Background polls reload silently so the table stays interactable; only foreground loads show the overlay.
                loadObservations: (state, { background }) => (background ? state : true),
                loadObservationsSuccess: () => false,
                loadObservationsFailure: () => false,
            },
        ],
        observationStatsApi: [
            null as ObservationStatsApi | null,
            {
                loadObservationStatsSuccess: (_, { stats }) => stats,
            },
        ],
        observationStatsApiLoading: [
            false,
            {
                loadObservationStats: () => true,
                loadObservationStatsSuccess: () => false,
                loadObservationStatsFailure: () => false,
            },
        ],
        observationStatusFilter: [
            [] as ObservationStatusValue[],
            {
                setObservationStatusFilter: (_, { values }) => values,
                clearObservationFilters: () => [],
                restoreObservationsTableState: (_, { status }) => status,
            },
        ],
        observationTriggeredByFilter: [
            [] as ObservationTriggeredByValue[],
            {
                setObservationTriggeredByFilter: (_, { values }) => values,
                clearObservationFilters: () => [],
                restoreObservationsTableState: (_, { triggeredBy }) => triggeredBy,
            },
        ],
        observationVerdictFilter: [
            [] as ObservationVerdictValue[],
            {
                setObservationVerdictFilter: (_, { values }) => values,
                clearObservationFilters: () => [],
                restoreObservationsTableState: (_, { verdict }) => verdict,
            },
        ],
        observationTagFilter: [
            [] as string[],
            {
                setObservationTagFilter: (_, { values }) => values,
                clearObservationFilters: () => [],
                restoreObservationsTableState: (_, { tags }) => tags,
            },
        ],
        observationMinScoreFilter: [
            null as number | null,
            {
                setObservationScoreRange: (_, { minScore }) => minScore,
                clearObservationFilters: () => null,
                restoreObservationsTableState: (_, { minScore }) => minScore,
            },
        ],
        observationMaxScoreFilter: [
            null as number | null,
            {
                setObservationScoreRange: (_, { maxScore }) => maxScore,
                clearObservationFilters: () => null,
                restoreObservationsTableState: (_, { maxScore }) => maxScore,
            },
        ],
        observationSubjectFilter: [
            '' as string,
            {
                setObservationSubjectFilter: (_, { value }) => value,
                clearObservationFilters: () => '',
                restoreObservationsTableState: (_, { subject }) => subject,
            },
        ],
        observationDateFrom: [
            null as string | null,
            {
                setObservationDateRange: (_, { dateFrom }) => dateFrom,
                clearObservationFilters: () => null,
                restoreObservationsTableState: (_, { dateFrom }) => dateFrom,
            },
        ],
        observationDateTo: [
            null as string | null,
            {
                setObservationDateRange: (_, { dateTo }) => dateTo,
                clearObservationFilters: () => null,
                restoreObservationsTableState: (_, { dateTo }) => dateTo,
            },
        ],
        observationBackfillFilter: [
            null as string | null,
            {
                setObservationBackfillFilter: (_, { value }) => value,
                clearObservationFilters: () => null,
                restoreObservationsTableState: (_, { backfillId }) => backfillId,
            },
        ],
        observationVariantFilter: [
            null as string | null,
            {
                setObservationVariantFilter: (_, { value }) => value,
                clearObservationFilters: () => null,
                restoreObservationsTableState: (_, { variant }) => variant,
            },
        ],
        observationWatchGroupFilter: [
            null as string | null,
            {
                setObservationWatchGroupFilter: (_, { value }) => value,
                clearObservationFilters: () => null,
                restoreObservationsTableState: (_, { watchGroup }) => watchGroup,
            },
        ],
        // Narrows a similar-sessions list to the kinds the Highlights feed showed, so it matches the card's count.
        observationWatchCategoryFilter: [
            null as string | null,
            {
                setObservationWatchGroupFilter: () => null,
                clearObservationFilters: () => null,
                restoreObservationsTableState: (_, { watchCategory }) => watchCategory,
            },
        ],
        chartDateFrom: ['-14d' as string | null, { setChartDateRange: (_, { dateFrom }) => dateFrom }],
        chartDateTo: [null as string | null, { setChartDateRange: (_, { dateTo }) => dateTo }],
    }),

    selectors({
        hasObservationsInFlight: [
            (s) => [s.observationStatsApi],
            (stats: ObservationStatsApi | null): boolean => (stats?.status_counts.in_flight ?? 0) > 0,
        ],
        hasActiveObservationFilters: [
            (s) => [
                s.observationStatusFilter,
                s.observationTriggeredByFilter,
                s.observationVerdictFilter,
                s.observationTagFilter,
                s.observationMinScoreFilter,
                s.observationMaxScoreFilter,
                s.observationSubjectFilter,
                s.observationDateFrom,
                s.observationDateTo,
                s.observationBackfillFilter,
                s.observationVariantFilter,
                s.observationWatchGroupFilter,
            ],
            (
                statusFilter: ObservationStatusValue[],
                triggeredByFilter: ObservationTriggeredByValue[],
                verdictFilter: ObservationVerdictValue[],
                tagFilter: string[],
                minScore: number | null,
                maxScore: number | null,
                subjectFilter: string,
                dateFrom: string | null,
                dateTo: string | null,
                backfillFilter: string | null,
                variantFilter: string | null,
                watchGroupFilter: string | null
            ): boolean =>
                statusFilter.length > 0 ||
                triggeredByFilter.length > 0 ||
                verdictFilter.length > 0 ||
                tagFilter.length > 0 ||
                minScore !== null ||
                maxScore !== null ||
                subjectFilter.trim().length > 0 ||
                dateFrom !== null ||
                dateTo !== null ||
                backfillFilter !== null ||
                variantFilter !== null ||
                watchGroupFilter !== null,
        ],
        // Carried into observation detail links so server-computed prev/next neighbors honor the table's
        // filters + sort, and so the observation page can send the reader back to this exact view.
        observationDetailLinkParams: [
            (s) => [
                s.observationsPage,
                s.observationStatusFilter,
                s.observationTriggeredByFilter,
                s.observationVerdictFilter,
                s.observationTagFilter,
                s.observationMinScoreFilter,
                s.observationMaxScoreFilter,
                s.observationSubjectFilter,
                s.observationDateFrom,
                s.observationDateTo,
                s.observationBackfillFilter,
                s.observationVariantFilter,
                s.observationWatchGroupFilter,
                s.observationWatchCategoryFilter,
                s.observationsSort,
                s.scanner,
            ],
            (
                observationsPage: number,
                observationStatusFilter: ObservationStatusValue[],
                observationTriggeredByFilter: ObservationTriggeredByValue[],
                observationVerdictFilter: ObservationVerdictValue[],
                observationTagFilter: string[],
                observationMinScoreFilter: number | null,
                observationMaxScoreFilter: number | null,
                observationSubjectFilter: string,
                observationDateFrom: string | null,
                observationDateTo: string | null,
                observationBackfillFilter: string | null,
                observationVariantFilter: string | null,
                observationWatchGroupFilter: string | null,
                observationWatchCategoryFilter: string | null,
                observationsSort: ObservationsSorting | null,
                scanner: ReplayScanner | null
            ): Record<string, string | number> => {
                const listValues = {
                    observationStatusFilter,
                    observationTriggeredByFilter,
                    observationVerdictFilter,
                    observationTagFilter,
                    observationMinScoreFilter,
                    observationMaxScoreFilter,
                    observationSubjectFilter,
                    observationDateFrom,
                    observationDateTo,
                    observationBackfillFilter,
                    observationVariantFilter,
                    observationWatchGroupFilter,
                    observationWatchCategoryFilter,
                    observationsSort,
                    observationsPage,
                    scanner,
                }
                // The same filter + sort + page the list URL carries, so "back" restores this exact view.
                const params: Record<string, string | number> = {
                    ...observationListUrlParams(listValues),
                    tab: ReplayScannerTab.Observations,
                }
                // Prev/next reads `order_by` (an API key) to fetch neighbors in the table's order. It
                // rides alongside `sort` because the observation page can't map `sort` to `order_by`
                // itself: resolveOrderByKey needs the scanner type, unknown until the observation loads.
                const orderBy = buildObservationListParams(listValues).order_by
                if (orderBy) {
                    params.order_by = orderBy
                }
                return params
            },
        ],
        // Tag options for the observations-list Tag filter pill. Wrapped in an inline arrow with an
        // explicit return type so kea-typegen can infer it (it can't from bare function references).
        availableTags: [
            (s) => [s.observationStatsApi],
            (stats: ObservationStatsApi | null): string[] => availableTagsFromStats(stats),
        ],
        // The observations metric strip (Total / Succeeded / Failed / Ineligible / In flight).
        // The per-type overview panels (verdict mix, tag rankings, score distribution, coverage) moved
        // to the Overview tab (scannerOverviewLogic), which derives them from the same helpers.
        observationStats: [
            (s) => [s.observationStatsApi],
            (stats: ObservationStatsApi | null): ObservationStatusStats => deriveObservationStatusStats(stats),
        ],
    }),

    listeners(({ actions, props, values, cache }) => {
        const reschedulePoll = (): void => {
            scheduleObservationPoll(
                cache.disposables,
                shouldPollObservations(values.hasObservationsInFlight, values.pollUntil),
                () => reloadObservationsAndStats(true)
            )
        }
        const reloadObservationsAndStats = (background = false): void => {
            if (values.observationsActive) {
                actions.loadObservations(background)
            }
            actions.loadObservationStats()
        }
        return {
            loadScannerSuccess: ({ scanner }) => {
                // A `?sort=result` deep-link can't resolve order_by until the scanner type is known, so refire now.
                if (
                    values.observationsActive &&
                    values.observationsSort?.columnKey === 'result' &&
                    scanner.scanner_type
                ) {
                    actions.loadObservations()
                    actions.loadObservationStats()
                }
            },
            loadObservationsSuccess: ({ observations, total }) => {
                lastObservationsPage.current = {
                    rows: observations,
                    number: values.observationsPage,
                    pageSize: OBSERVATIONS_PAGE_SIZE,
                    total,
                    filterParams: neighborFilterParams(values.observationDetailLinkParams),
                }
            },
            triggerOnDemandObservation: async ({ sessionId, silent }) => {
                if (props.id === 'new') {
                    actions.triggerOnDemandObservationFailure()
                    return
                }
                const teamId = teamLogic.values.currentTeamId
                if (!teamId) {
                    actions.triggerOnDemandObservationFailure()
                    return
                }
                const trimmed = sessionId.trim()
                if (!trimmed) {
                    actions.triggerOnDemandObservationFailure()
                    return
                }
                try {
                    await visionScannersObserveCreate(String(teamId), props.id, { session_id: trimmed })
                    if (!silent) {
                        lemonToast.success(
                            'Scanning recording — the observation will appear on the Observations tab shortly.'
                        )
                    }
                    actions.triggerOnDemandObservationSuccess()
                    actions.refreshObservations()
                } catch (error: any) {
                    lemonToast.error(`Failed to scan session${error.detail ? `: ${error.detail}` : ''}`)
                    actions.triggerOnDemandObservationFailure()
                }
            },

            triggerOnDemandObservationSuccess: () => refreshVisionQuota(),

            retryObservation: async ({ observationId }) => {
                if (props.id === 'new' || !(await requestObservationRetry(observationId))) {
                    actions.retryObservationFailure(observationId)
                    return
                }
                actions.retryObservationSuccess(observationId)
                reloadObservationsAndStats()
            },

            refreshObservations: () => reloadObservationsAndStats(),

            copyAllObservations: async (_, breakpoint) => {
                try {
                    const teamId = teamLogic.values.currentTeamId
                    if (props.id === 'new' || !teamId) {
                        return
                    }
                    // Only succeeded rows have a result body to paste.
                    const params = {
                        ...buildObservationListParams(values, COPY_ALL_OBSERVATIONS_LIMIT, 0),
                        status: 'succeeded',
                    }
                    const response = await visionScannersObservationsList(String(teamId), props.id, params)
                    breakpoint()
                    const results = (response.results ?? []) as ReplayObservationApi[]
                    const texts = results.map(observationClipboardText).filter((text): text is string => text !== null)
                    if (texts.length === 0) {
                        lemonToast.info('No results to copy for the current filters.')
                        return
                    }
                    const count = response.count ?? texts.length
                    const description =
                        count > results.length
                            ? `the latest ${texts.length.toLocaleString()} of ${count.toLocaleString()} results`
                            : `${texts.length.toLocaleString()} result${texts.length === 1 ? '' : 's'}`
                    await copyToClipboard(texts.join('\n\n---\n\n'), description)
                } finally {
                    actions.copyAllObservationsFinished()
                }
            },

            setObservationsActive: ({ active }) => {
                if (active) {
                    actions.loadObservations()
                }
            },

            loadObservations: async (_, breakpoint) => {
                if (props.id === 'new') {
                    actions.loadObservationsSuccess([], 0)
                    return
                }
                const teamId = teamLogic.values.currentTeamId
                if (!teamId) {
                    actions.loadObservationsFailure()
                    return
                }
                try {
                    const offset = (values.observationsPage - 1) * OBSERVATIONS_PAGE_SIZE
                    const params = buildObservationListParams(values, OBSERVATIONS_PAGE_SIZE, offset)
                    const response = await visionScannersObservationsList(String(teamId), props.id, params)
                    // Drop out-of-order responses, since a newer load (filter change, poll, pagination) owns the table.
                    breakpoint()
                    const results = response.results ?? []
                    const count = response.count ?? 0
                    // A shrunken set (narrowed filter, concurrent change) can strand an out-of-range page.
                    if (results.length === 0 && count > 0 && values.observationsPage > 1) {
                        actions.setObservationsPage(Math.ceil(count / OBSERVATIONS_PAGE_SIZE))
                        return
                    }
                    actions.loadObservationsSuccess(results, count)
                } catch (error) {
                    if (error instanceof Error && isBreakpoint(error)) {
                        throw error
                    }
                    actions.loadObservationsFailure()
                }
            },

            setObservationsPage: () => actions.loadObservations(),
            restoreObservationsTableState: () => reloadObservationsAndStats(),
            setObservationsSort: () => actions.loadObservations(),
            // Any change to the filter set has to refresh both the current page and the aggregate cards above it.
            setObservationStatusFilter: () => reloadObservationsAndStats(),
            setObservationTriggeredByFilter: () => reloadObservationsAndStats(),
            setObservationVerdictFilter: () => reloadObservationsAndStats(),
            setObservationTagFilter: () => reloadObservationsAndStats(),
            setObservationScoreRange: async (_, breakpoint) => {
                // Typed into number inputs; debounce so each keystroke of "10" does not fire its own request.
                await breakpoint(300)
                reloadObservationsAndStats()
            },
            setObservationBackfillFilter: () => reloadObservationsAndStats(),
            setObservationVariantFilter: () => reloadObservationsAndStats(),
            setObservationWatchGroupFilter: () => reloadObservationsAndStats(),
            setObservationDateRange: () => reloadObservationsAndStats(),
            setObservationSubjectFilter: async (_, breakpoint) => {
                // Free-text search: debounce so typing doesn't fire a request per keystroke.
                await breakpoint(300)
                reloadObservationsAndStats()
            },
            clearObservationFilters: () => reloadObservationsAndStats(),

            setChartDateRange: () => {
                actions.loadObservationStats()
            },

            loadObservationStats: async (_, breakpoint) => {
                if (props.id === 'new') {
                    actions.loadObservationStatsFailure()
                    return
                }
                const teamId = teamLogic.values.currentTeamId
                if (!teamId) {
                    actions.loadObservationStatsFailure()
                    return
                }
                try {
                    // Stats endpoint accepts the same filters as the list, but `order_by` is meaningless on an aggregate.
                    const { order_by: _ignored, ...params } = buildObservationListParams(values)
                    const recentDays = daysFromDateRange(values.chartDateFrom, values.chartDateTo)
                    const response = await visionScannersObservationsStatsRetrieve(String(teamId), props.id, {
                        ...params,
                        recent_days: recentDays,
                    })
                    // Drop out-of-order responses; the superseding load reschedules the poll itself.
                    breakpoint()
                    actions.loadObservationStatsSuccess(response)
                } catch (error) {
                    if (error instanceof Error && isBreakpoint(error)) {
                        throw error
                    }
                    actions.loadObservationStatsFailure()
                }
            },

            // Rescheduled on failure too, because a transient API hiccup shouldn't permanently kill the polling cycle.
            loadObservationStatsSuccess: reschedulePoll,
            loadObservationStatsFailure: reschedulePoll,
        }
    }),

    actionToUrl(({ values }) => {
        const buildSearchParams = (): Record<string, string | number | undefined> => {
            const next = { ...router.values.searchParams } as Record<string, string | number | undefined>
            // Clear the table's keys, then re-add only the ones the current state sets, so a cleared
            // filter or a return to page 1 drops its param rather than lingering.
            for (const key of OBSERVATION_LIST_URL_PARAM_KEYS) {
                delete next[key]
            }
            Object.assign(next, observationListUrlParams(values))
            return next
        }
        const writeUrl = (): [string, Record<string, string | number | undefined>] => [
            router.values.location.pathname,
            buildSearchParams(),
        ]
        // Replace (not push) so typing in the subject search doesn't spam browser history.
        const writeUrlReplace = (): [
            string,
            Record<string, string | number | undefined>,
            Record<string, string>,
            { replace: boolean },
        ] => [router.values.location.pathname, buildSearchParams(), {}, { replace: true }]
        return {
            setObservationsPage: writeUrl,
            setObservationsSort: writeUrl,
            setObservationStatusFilter: writeUrl,
            setObservationTriggeredByFilter: writeUrl,
            setObservationVerdictFilter: writeUrl,
            setObservationTagFilter: writeUrl,
            setObservationScoreRange: writeUrlReplace,
            setObservationDateRange: writeUrl,
            setObservationBackfillFilter: writeUrl,
            setObservationVariantFilter: writeUrl,
            setObservationWatchGroupFilter: writeUrl,
            setObservationSubjectFilter: writeUrlReplace,
            clearObservationFilters: writeUrl,
        }
    }),

    urlToAction(({ actions, values, props }) => ({
        // Restore as one atomic action (individual setters would reset the page); dispatch only on actual change.
        // A static pattern: url-pattern throws on an id with pattern tokens, e.g. a `)` copied from a Markdown link.
        [urls.replayVision(':id')]: ({ id }, searchParams) => {
            if (id !== props.id) {
                return
            }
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
            const variant =
                typeof variantRaw === 'string' || typeof variantRaw === 'number' ? String(variantRaw) || null : null
            const watchGroup = typeof searchParams.watch_group === 'string' ? searchParams.watch_group : null
            const watchCategory =
                watchGroup && typeof searchParams.watch_category === 'string' ? searchParams.watch_category : null
            const sameAsCurrent =
                page === values.observationsPage &&
                sort.columnKey === values.observationsSort?.columnKey &&
                sort.order === values.observationsSort?.order &&
                objectsEqual(status, values.observationStatusFilter) &&
                objectsEqual(triggeredBy, values.observationTriggeredByFilter) &&
                objectsEqual(verdict, values.observationVerdictFilter) &&
                objectsEqual(tags, values.observationTagFilter) &&
                minScore === values.observationMinScoreFilter &&
                maxScore === values.observationMaxScoreFilter &&
                subject === values.observationSubjectFilter &&
                dateFrom === values.observationDateFrom &&
                dateTo === values.observationDateTo &&
                backfillId === values.observationBackfillFilter &&
                variant === values.observationVariantFilter &&
                watchGroup === values.observationWatchGroupFilter &&
                watchCategory === values.observationWatchCategoryFilter
            if (!sameAsCurrent) {
                actions.restoreObservationsTableState({
                    page,
                    sort,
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
                    watchGroup,
                    watchCategory,
                })
            }
        },
    })),

    afterMount(({ actions, props }) => {
        if (props.id !== 'new') {
            actions.loadObservationStats()
        }
    }),
])
