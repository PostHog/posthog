import { apiMutator } from '../../../../frontend/src/lib/api-orval-mutator'
/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import type {
    AffectedCohortRequestApi,
    AffectedCohortResponseApi,
    BackfillCreateApi,
    BackfillEstimateResponseApi,
    BackfillWindowApi,
    BulkObserveRequestApi,
    BulkObserveResponseApi,
    ClusterApi,
    ClusterListApi,
    CreateObservationRequestApi,
    CreateTaskFromObservationResponseApi,
    DraftScannerRequestApi,
    DraftScannerResponseApi,
    EstimateRequestApi,
    EstimateResponseApi,
    ExperimentVariantsReadoutApi,
    HighlightFeedImpressionsApi,
    HighlightFeedResponseApi,
    InlineScanRequestApi,
    InlineScanResponseApi,
    ObservationFeedDismissalApi,
    ObservationRequestApi,
    ObservationSearchResponseApi,
    ObservationSignalReportApi,
    ObservationStatsApi,
    ObserveAlreadyScannedApi,
    ObserveRequestApi,
    ObserveResponseApi,
    PaginatedReplayObservationListApi,
    PaginatedReplayScannerBackfillListApi,
    PaginatedReplayScannerListApi,
    PaginatedVisionAlertConfigurationListApi,
    PaginatedVisionAlertEventListApi,
    PatchedReplayScannerApi,
    PatchedVisionAlertConfigurationApi,
    ReplayObservationApi,
    ReplayObservationLabelApi,
    ReplayScannerApi,
    ReplayScannerBackfillApi,
    RetryResponseApi,
    ScannerBreakdownReadoutApi,
    ScannerCreatorsResponseApi,
    ScannerDashboardResponseApi,
    ScannerImpactApi,
    ScannerScoutCreateApi,
    ScannerScoutCreateResponseApi,
    ScannerScoutTemplateApi,
    ScannerSelfDrivingStatsApi,
    ScannerStatsResponseApi,
    ScoutReportApi,
    SearchSuggestionsQueryApi,
    SearchSuggestionsResponseApi,
    VisionAlertConfigurationApi,
    VisionAlertConfigurationDetailApi,
    VisionAlertCreateDestinationApi,
    VisionAlertDeleteDestinationApi,
    VisionAlertDestinationResponseApi,
    VisionAlertsEventsListParams,
    VisionAlertsListParams,
    VisionGroupsListParams,
    VisionGroupsRetrieveParams,
    VisionObservationsListParams,
    VisionObservationsRetrieveParams,
    VisionObservationsSearchRetrieveParams,
    VisionObservationsSearchSuggestionsRetrieveParams,
    VisionObservationsThumbnailRetrieveParams,
    VisionQuotaApi,
    VisionRequestsListParams,
    VisionScannersBackfillsListParams,
    VisionScannersHighlightFeedRetrieveParams,
    VisionScannersImpactRetrieveParams,
    VisionScannersListParams,
    VisionScannersObservationsListParams,
    VisionScannersObservationsRetrieveParams,
    VisionScannersObservationsSignalReportsListParams,
    VisionScannersObservationsStatsRetrieveParams,
    VisionScannersObservationsThumbnailRetrieveParams,
    VisionSpendSeriesApi,
    VisionThemesListParams,
    VisionThemesRetrieveParams,
} from './api.schemas'

// https://stackoverflow.com/questions/49579094/typescript-conditional-types-filter-out-readonly-properties-pick-only-requir/49579497#49579497
type IfEquals<X, Y, A = X, B = never> = (<T>() => T extends X ? 1 : 2) extends <T>() => T extends Y ? 1 : 2 ? A : B

type WritableKeys<T> = {
    [P in keyof T]-?: IfEquals<{ [Q in P]: T[P] }, { -readonly [Q in P]: T[P] }, P>
}[keyof T]

type UnionToIntersection<U> = (U extends any ? (k: U) => void : never) extends (k: infer I) => void ? I : never
type DistributeReadOnlyOverUnions<T> = T extends any ? NonReadonly<T> : never

type Writable<T> = Pick<T, WritableKeys<T>>
type NonReadonly<T> = [T] extends [UnionToIntersection<T>]
    ? {
          [P in keyof Writable<T>]: T[P] extends object ? NonReadonly<NonNullable<T[P]>> : T[P]
      }
    : DistributeReadOnlyOverUnions<T>

export const getVisionAlertsListUrl = (projectId: string, params?: VisionAlertsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/alerts/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/alerts/`
}

export const visionAlertsList = async (
    projectId: string,
    params?: VisionAlertsListParams,
    options?: RequestInit
): Promise<PaginatedVisionAlertConfigurationListApi> => {
    return apiMutator<PaginatedVisionAlertConfigurationListApi>(getVisionAlertsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionAlertsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/alerts/`
}

export const visionAlertsCreate = async (
    projectId: string,
    visionAlertConfigurationApi: NonReadonly<VisionAlertConfigurationApi>,
    options?: RequestInit
): Promise<VisionAlertConfigurationApi> => {
    return apiMutator<VisionAlertConfigurationApi>(getVisionAlertsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(visionAlertConfigurationApi),
    })
}

export const getVisionAlertsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/alerts/${id}/`
}

export const visionAlertsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<VisionAlertConfigurationDetailApi> => {
    return apiMutator<VisionAlertConfigurationDetailApi>(getVisionAlertsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisionAlertsUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/alerts/${id}/`
}

export const visionAlertsUpdate = async (
    projectId: string,
    id: string,
    visionAlertConfigurationApi: NonReadonly<VisionAlertConfigurationApi>,
    options?: RequestInit
): Promise<VisionAlertConfigurationApi> => {
    return apiMutator<VisionAlertConfigurationApi>(getVisionAlertsUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(visionAlertConfigurationApi),
    })
}

export const getVisionAlertsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/alerts/${id}/`
}

export const visionAlertsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedVisionAlertConfigurationApi?: NonReadonly<PatchedVisionAlertConfigurationApi>,
    options?: RequestInit
): Promise<VisionAlertConfigurationApi> => {
    return apiMutator<VisionAlertConfigurationApi>(getVisionAlertsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedVisionAlertConfigurationApi),
    })
}

export const getVisionAlertsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/alerts/${id}/`
}

export const visionAlertsDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getVisionAlertsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getVisionAlertsDestinationsCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/alerts/${id}/destinations/`
}

/**
 * Create a notification destination for this alert. One HogFunction is created per alert event kind atomically.
 */
export const visionAlertsDestinationsCreate = async (
    projectId: string,
    id: string,
    visionAlertCreateDestinationApi: VisionAlertCreateDestinationApi,
    options?: RequestInit
): Promise<VisionAlertDestinationResponseApi> => {
    return apiMutator<VisionAlertDestinationResponseApi>(getVisionAlertsDestinationsCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(visionAlertCreateDestinationApi),
    })
}

export const getVisionAlertsDestinationsDeleteCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/alerts/${id}/destinations/delete/`
}

/**
 * Delete a notification destination by deleting its HogFunction group atomically.
 */
export const visionAlertsDestinationsDeleteCreate = async (
    projectId: string,
    id: string,
    visionAlertDeleteDestinationApi: VisionAlertDeleteDestinationApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionAlertsDestinationsDeleteCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(visionAlertDeleteDestinationApi),
    })
}

export const getVisionAlertsEventsListUrl = (projectId: string, id: string, params?: VisionAlertsEventsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/alerts/${id}/events/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/alerts/${id}/events/`
}

/**
 * Paginated event history for this alert, newest first. Quiet no-op check rows (no state change, no error) are filtered out. Optional `?kind=...` narrows to one kind.
 */
export const visionAlertsEventsList = async (
    projectId: string,
    id: string,
    params?: VisionAlertsEventsListParams,
    options?: RequestInit
): Promise<PaginatedVisionAlertEventListApi> => {
    return apiMutator<PaginatedVisionAlertEventListApi>(getVisionAlertsEventsListUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionAlertsResetCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/alerts/${id}/reset/`
}

/**
 * Reset a broken alert. Clears the consecutive-failure counter and schedules an immediate recheck.
 */
export const visionAlertsResetCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<VisionAlertConfigurationApi> => {
    return apiMutator<VisionAlertConfigurationApi>(getVisionAlertsResetCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisionGroupsListUrl = (projectId: string, params?: VisionGroupsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/groups/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/groups/`
}

/**
 * Groups of near-duplicate issue observations, each one scanner's sessions that tell the same story, such as one bug many people hit. Narrower than themes. Use it to find the issues that reach the most people.
 */
export const visionGroupsList = async (
    projectId: string,
    params?: VisionGroupsListParams,
    options?: RequestInit
): Promise<ClusterListApi> => {
    return apiMutator<ClusterListApi>(getVisionGroupsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionGroupsRetrieveUrl = (projectId: string, id: string, params?: VisionGroupsRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/groups/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/groups/${id}/`
}

/**
 * One group's counts and examples over the window.
 */
export const visionGroupsRetrieve = async (
    projectId: string,
    id: string,
    params?: VisionGroupsRetrieveParams,
    options?: RequestInit
): Promise<ClusterApi> => {
    return apiMutator<ClusterApi>(getVisionGroupsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionObservationsListUrl = (projectId: string, params: VisionObservationsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/observations/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/observations/`
}

/**
 * A session's observations across every scanner the caller can read, plus the team-level semantic
 * `search` action, which resolves its own scanner scope instead of this queryset.
 */
export const visionObservationsList = async (
    projectId: string,
    params: VisionObservationsListParams,
    options?: RequestInit
): Promise<PaginatedReplayObservationListApi> => {
    return apiMutator<PaginatedReplayObservationListApi>(getVisionObservationsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionObservationsRetrieveUrl = (
    projectId: string,
    id: string,
    params?: VisionObservationsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/observations/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/observations/${id}/`
}

/**
 * Retrieve one observation. Any list filters passed along (status, tags, order_by, …) scope the `previous_observation_id`/`next_observation_id` navigation to the matching, identically-ordered set — so prev/next from a filtered table stays within that filtered list.
 */
export const visionObservationsRetrieve = async (
    projectId: string,
    id: string,
    params?: VisionObservationsRetrieveParams,
    options?: RequestInit
): Promise<ReplayObservationApi> => {
    return apiMutator<ReplayObservationApi>(getVisionObservationsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionObservationsCreateTaskCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/observations/${id}/create_task/`
}

/**
 * Create a PostHog Task from this observation's finding so it can be triaged and fixed. Title and description are derived from the scanner and its result. Record-only: this does not start the coding agent. Idempotent per observation: once a task exists, repeat calls return its id with a 200 instead of creating a duplicate.
 */
export const visionObservationsCreateTaskCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<CreateTaskFromObservationResponseApi> => {
    return apiMutator<CreateTaskFromObservationResponseApi>(getVisionObservationsCreateTaskCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisionObservationsFeedDismissalCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/observations/${id}/feed_dismissal/`
}

/**
 * Mark this observation not useful for the calling user, with an optional reason. The Highlights feed stops showing it to that user. Sending it again replaces the reason.
 */
export const visionObservationsFeedDismissalCreate = async (
    projectId: string,
    id: string,
    observationFeedDismissalApi?: ObservationFeedDismissalApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionObservationsFeedDismissalCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(observationFeedDismissalApi),
    })
}

export const getVisionObservationsFeedDismissalDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/observations/${id}/feed_dismissal/`
}

/**
 * Undo the calling user's not-useful mark, so the Highlights feed can show the observation again.
 */
export const visionObservationsFeedDismissalDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionObservationsFeedDismissalDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getVisionObservationsLabelCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/observations/${id}/label/`
}

/**
 * Set or update the observation's shared label: whether the scanner scored the session correctly, plus optional feedback on what it got wrong. One label per observation, shared across the team; these labels feed prompt improvement. Requires editor access to the scanner.
 */
export const visionObservationsLabelCreate = async (
    projectId: string,
    id: string,
    replayObservationLabelApi: ReplayObservationLabelApi,
    options?: RequestInit
): Promise<ReplayObservationLabelApi> => {
    return apiMutator<ReplayObservationLabelApi>(getVisionObservationsLabelCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(replayObservationLabelApi),
    })
}

export const getVisionObservationsLabelDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/observations/${id}/label/`
}

/**
 * Remove the observation's shared label. Requires editor access to the scanner.
 */
export const visionObservationsLabelDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionObservationsLabelDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getVisionObservationsRetryCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/observations/${id}/retry/`
}

/**
 * Delete a failed or ineligible observation and re-run its scanner on the same recording. Returns 202 with the workflow handle.
 */
export const visionObservationsRetryCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<RetryResponseApi> => {
    return apiMutator<RetryResponseApi>(getVisionObservationsRetryCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisionObservationsSignalReportsListUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/observations/${id}/signal_reports/`
}

/**
 * The inbox reports this observation's emitted signals were grouped into, newest first.
 */
export const visionObservationsSignalReportsList = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ObservationSignalReportApi[]> => {
    return apiMutator<ObservationSignalReportApi[]>(getVisionObservationsSignalReportsListUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisionObservationsThumbnailRetrieveUrl = (
    projectId: string,
    id: string,
    params?: VisionObservationsThumbnailRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/observations/${id}/thumbnail/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/observations/${id}/thumbnail/`
}

/**
 * Redirect to the frame that illustrates this observation, so a caller with only the observation id can show it.
 */
export const visionObservationsThumbnailRetrieve = async (
    projectId: string,
    id: string,
    params?: VisionObservationsThumbnailRetrieveParams,
    options?: RequestInit
): Promise<unknown> => {
    return apiMutator<unknown>(getVisionObservationsThumbnailRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionObservationsViewedCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/observations/${id}/viewed/`
}

/**
 * Record that the calling user opened this observation. Idempotent.
 */
export const visionObservationsViewedCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionObservationsViewedCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisionObservationsSearchRetrieveUrl = (
    projectId: string,
    params: VisionObservationsSearchRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/observations/search/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/observations/search/`
}

/**
 * Rank observations by semantic similarity to the search text, optionally filtered by exact outcome
 * (verdict, score, tags).
 */
export const visionObservationsSearchRetrieve = async (
    projectId: string,
    params: VisionObservationsSearchRetrieveParams,
    options?: RequestInit
): Promise<ObservationSearchResponseApi> => {
    return apiMutator<ObservationSearchResponseApi>(getVisionObservationsSearchRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionObservationsSearchSuggestionsRetrieveUrl = (
    projectId: string,
    params?: VisionObservationsSearchSuggestionsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/observations/search_suggestions/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/observations/search_suggestions/`
}

/**
 * Example searches for the Search tab's empty state: the labels of the largest active themes the
 * embedding consumer named from recent issue observations. Reads only, with no side effect.
 */
export const visionObservationsSearchSuggestionsRetrieve = async (
    projectId: string,
    params?: VisionObservationsSearchSuggestionsRetrieveParams,
    options?: RequestInit
): Promise<SearchSuggestionsResponseApi> => {
    return apiMutator<SearchSuggestionsResponseApi>(
        getVisionObservationsSearchSuggestionsRetrieveUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisionObservationsSearchViewedCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/observations/search_viewed/`
}

/**
 * Warm the query vectors for the suggestions the Search tab showed, so a click on one searches at once.
 * It embeds text, so it is a POST rather than part of the read.
 */
export const visionObservationsSearchViewedCreate = async (
    projectId: string,
    searchSuggestionsQueryApi?: SearchSuggestionsQueryApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionObservationsSearchViewedCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(searchSuggestionsQueryApi),
    })
}

export const getEnvironmentVisionQuotaRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/quota/`
}

export const environmentVisionQuotaRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<VisionQuotaApi> => {
    return apiMutator<VisionQuotaApi>(getEnvironmentVisionQuotaRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getEnvironmentVisionQuotaSpendSeriesRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/quota/spend_series/`
}

export const environmentVisionQuotaSpendSeriesRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<VisionSpendSeriesApi> => {
    return apiMutator<VisionSpendSeriesApi>(getEnvironmentVisionQuotaSpendSeriesRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getVisionRequestsListUrl = (projectId: string, params: VisionRequestsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/requests/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/requests/`
}

/**
 * The requests made with one `reference`, newest first, so a caller can find them again by its own id.
 */
export const visionRequestsList = async (
    projectId: string,
    params: VisionRequestsListParams,
    options?: RequestInit
): Promise<ObservationRequestApi[]> => {
    return apiMutator<ObservationRequestApi[]>(getVisionRequestsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionRequestsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/requests/`
}

/**
 * Scan sessions with a saved scanner or an inline question. Poll the returned request for results.
 */
export const visionRequestsCreate = async (
    projectId: string,
    createObservationRequestApi: CreateObservationRequestApi,
    options?: RequestInit
): Promise<ObservationRequestApi> => {
    return apiMutator<ObservationRequestApi>(getVisionRequestsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(createObservationRequestApi),
    })
}

export const getVisionRequestsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/requests/${id}/`
}

/**
 * Start scans for named sessions from code, and read their results back through one request id.
 */
export const visionRequestsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ObservationRequestApi> => {
    return apiMutator<ObservationRequestApi>(getVisionRequestsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersListUrl = (projectId: string, params?: VisionScannersListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/`
}

/**
 * CRUD for Replay Vision scanners.
 */
export const visionScannersList = async (
    projectId: string,
    params?: VisionScannersListParams,
    options?: RequestInit
): Promise<PaginatedReplayScannerListApi> => {
    return apiMutator<PaginatedReplayScannerListApi>(getVisionScannersListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/scanners/`
}

/**
 * CRUD for Replay Vision scanners.
 */
export const visionScannersCreate = async (
    projectId: string,
    replayScannerApi: NonReadonly<ReplayScannerApi>,
    options?: RequestInit
): Promise<ReplayScannerApi> => {
    return apiMutator<ReplayScannerApi>(getVisionScannersCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(replayScannerApi),
    })
}

export const getVisionScannersRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/`
}

/**
 * CRUD for Replay Vision scanners.
 */
export const visionScannersRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ReplayScannerApi> => {
    return apiMutator<ReplayScannerApi>(getVisionScannersRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/`
}

/**
 * CRUD for Replay Vision scanners.
 */
export const visionScannersPartialUpdate = async (
    projectId: string,
    id: string,
    patchedReplayScannerApi?: NonReadonly<PatchedReplayScannerApi>,
    options?: RequestInit
): Promise<ReplayScannerApi> => {
    return apiMutator<ReplayScannerApi>(getVisionScannersPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedReplayScannerApi),
    })
}

export const getVisionScannersDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/`
}

/**
 * CRUD for Replay Vision scanners.
 */
export const visionScannersDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getVisionScannersDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getVisionScannersAffectedCohortCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/affected_cohort/`
}

/**
 * Save the users this scanner matched as a static cohort, for surveys, funnels, and retention analysis.
 */
export const visionScannersAffectedCohortCreate = async (
    projectId: string,
    id: string,
    affectedCohortRequestApi?: AffectedCohortRequestApi,
    options?: RequestInit
): Promise<AffectedCohortResponseApi> => {
    return apiMutator<AffectedCohortResponseApi>(getVisionScannersAffectedCohortCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(affectedCohortRequestApi),
    })
}

export const getVisionScannersBulkObserveCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/bulk_observe/`
}

/**
 * Apply this scanner to many sessions on demand. Starts as many as fit under the in-flight
 * caps and monthly credit quota, reporting the rest as skipped rather than failing the batch.
 */
export const visionScannersBulkObserveCreate = async (
    projectId: string,
    id: string,
    bulkObserveRequestApi: BulkObserveRequestApi,
    options?: RequestInit
): Promise<BulkObserveResponseApi> => {
    return apiMutator<BulkObserveResponseApi>(getVisionScannersBulkObserveCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(bulkObserveRequestApi),
    })
}

export const getVisionScannersCreateDashboardCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/create_dashboard/`
}

/**
 * Create a dashboard that charts this scanner's observations, and link it to the scanner.
 *
 * The tiles depend on the scanner type: who the scanner matched, which accounts they belong to,
 * type-specific breakdowns, and the latest matching recordings. Calling it again returns the
 * existing dashboard rather than a second one.
 */
export const visionScannersCreateDashboardCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ScannerDashboardResponseApi> => {
    return apiMutator<ScannerDashboardResponseApi>(getVisionScannersCreateDashboardCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisionScannersDuplicateCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/duplicate/`
}

/**
 * Copy a scanner into a new disabled scanner named "<name> (copy)".
 *
 * Copies the stored model row rather than the serializer's read representation, so a query
 * that no longer validates survives the copy; duplicating through the create endpoint would
 * silently drop it. Experiment targeting is the exception and follows the read path instead.
 * Unlike create, no digest is provisioned: the copy starts disabled and unreviewed.
 */
export const visionScannersDuplicateCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ReplayScannerApi> => {
    return apiMutator<ReplayScannerApi>(getVisionScannersDuplicateCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisionScannersImpactRetrieveUrl = (
    projectId: string,
    id: string,
    params?: VisionScannersImpactRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/${id}/impact/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/${id}/impact/`
}

/**
 * Affected sessions and users for this scanner over the trailing window.
 */
export const visionScannersImpactRetrieve = async (
    projectId: string,
    id: string,
    params?: VisionScannersImpactRetrieveParams,
    options?: RequestInit
): Promise<ScannerImpactApi> => {
    return apiMutator<ScannerImpactApi>(getVisionScannersImpactRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersObserveCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/observe/`
}

/**
 * Apply this scanner to one specific session, on demand. Returns 202 with the workflow handle.
 */
export const visionScannersObserveCreate = async (
    projectId: string,
    id: string,
    observeRequestApi: ObserveRequestApi,
    options?: RequestInit
): Promise<ObserveAlreadyScannedApi | ObserveResponseApi> => {
    return apiMutator<ObserveAlreadyScannedApi | ObserveResponseApi>(getVisionScannersObserveCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(observeRequestApi),
    })
}

export const getVisionScannersSelfDrivingStatsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${id}/self_driving_stats/`
}

/**
 * What self-driving did with this scanner's signals: reports contributed to and PRs opened.
 */
export const visionScannersSelfDrivingStatsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ScannerSelfDrivingStatsApi> => {
    return apiMutator<ScannerSelfDrivingStatsApi>(getVisionScannersSelfDrivingStatsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersBackfillsListUrl = (
    projectId: string,
    scannerId: string,
    params?: VisionScannersBackfillsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/${scannerId}/backfills/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/${scannerId}/backfills/`
}

/**
 * Historical backfills of a scanner over a closed time window (nested under a scanner).
 */
export const visionScannersBackfillsList = async (
    projectId: string,
    scannerId: string,
    params?: VisionScannersBackfillsListParams,
    options?: RequestInit
): Promise<PaginatedReplayScannerBackfillListApi> => {
    return apiMutator<PaginatedReplayScannerBackfillListApi>(
        getVisionScannersBackfillsListUrl(projectId, scannerId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisionScannersBackfillsCreateUrl = (projectId: string, scannerId: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/backfills/`
}

/**
 * Create a backfill: freeze the scanner config, enumerate the exact candidate set, start the tick schedule.
 *
 * The enumeration reruns here rather than trusting the client-confirmed estimate: the count is
 * billing-relevant, so the authoritative value is computed server-side at creation time. New
 * settled sessions between estimate and confirm can nudge total_count slightly.
 */
export const visionScannersBackfillsCreate = async (
    projectId: string,
    scannerId: string,
    backfillCreateApi: BackfillCreateApi,
    options?: RequestInit
): Promise<ReplayScannerBackfillApi> => {
    return apiMutator<ReplayScannerBackfillApi>(getVisionScannersBackfillsCreateUrl(projectId, scannerId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(backfillCreateApi),
    })
}

export const getVisionScannersBackfillsRetrieveUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/backfills/${id}/`
}

/**
 * Historical backfills of a scanner over a closed time window (nested under a scanner).
 */
export const visionScannersBackfillsRetrieve = async (
    projectId: string,
    scannerId: string,
    id: string,
    options?: RequestInit
): Promise<ReplayScannerBackfillApi> => {
    return apiMutator<ReplayScannerBackfillApi>(getVisionScannersBackfillsRetrieveUrl(projectId, scannerId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersBackfillsCancelCreateUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/backfills/${id}/cancel/`
}

/**
 * Stop an active backfill; already-dispatched observations finish, nothing new dispatches.
 */
export const visionScannersBackfillsCancelCreate = async (
    projectId: string,
    scannerId: string,
    id: string,
    replayScannerBackfillApi?: NonReadonly<ReplayScannerBackfillApi>,
    options?: RequestInit
): Promise<ReplayScannerBackfillApi> => {
    return apiMutator<ReplayScannerBackfillApi>(getVisionScannersBackfillsCancelCreateUrl(projectId, scannerId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(replayScannerBackfillApi),
    })
}

export const getVisionScannersBackfillsResumeCreateUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/backfills/${id}/resume/`
}

/**
 * Restart a backfill that paused when the monthly quota ran out.
 */
export const visionScannersBackfillsResumeCreate = async (
    projectId: string,
    scannerId: string,
    id: string,
    replayScannerBackfillApi?: NonReadonly<ReplayScannerBackfillApi>,
    options?: RequestInit
): Promise<ReplayScannerBackfillApi> => {
    return apiMutator<ReplayScannerBackfillApi>(getVisionScannersBackfillsResumeCreateUrl(projectId, scannerId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(replayScannerBackfillApi),
    })
}

export const getVisionScannersBackfillsEstimateCreateUrl = (projectId: string, scannerId: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/backfills/estimate/`
}

/**
 * Exactly enumerate what a backfill over the given window would dispatch and cost.
 */
export const visionScannersBackfillsEstimateCreate = async (
    projectId: string,
    scannerId: string,
    backfillWindowApi: BackfillWindowApi,
    options?: RequestInit
): Promise<BackfillEstimateResponseApi> => {
    return apiMutator<BackfillEstimateResponseApi>(getVisionScannersBackfillsEstimateCreateUrl(projectId, scannerId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(backfillWindowApi),
    })
}

export const getVisionScannersBreakdownListUrl = (projectId: string, scannerId: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/breakdown/`
}

/**
 * Breakdown for a scanner whose scope labels the sessions it watches: observation counts and distinct people per label, plus the aggregate for the scanner's own answer format. A monitor reports its verdict mix, a classifier its tag shares, a scorer its score spread, and a summarizer none, because prose is compared by its scout rather than counted.
 */
export const visionScannersBreakdownList = async (
    projectId: string,
    scannerId: string,
    options?: RequestInit
): Promise<ScannerBreakdownReadoutApi> => {
    return apiMutator<ScannerBreakdownReadoutApi>(getVisionScannersBreakdownListUrl(projectId, scannerId), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersObservationsListUrl = (
    projectId: string,
    scannerId: string,
    params?: VisionScannersObservationsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/`
}

/**
 * Read-only access to observations produced by a scanner.
 */
export const visionScannersObservationsList = async (
    projectId: string,
    scannerId: string,
    params?: VisionScannersObservationsListParams,
    options?: RequestInit
): Promise<PaginatedReplayObservationListApi> => {
    return apiMutator<PaginatedReplayObservationListApi>(
        getVisionScannersObservationsListUrl(projectId, scannerId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisionScannersObservationsRetrieveUrl = (
    projectId: string,
    scannerId: string,
    id: string,
    params?: VisionScannersObservationsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/`
}

/**
 * Retrieve one observation. Any list filters passed along (status, tags, order_by, …) scope the `previous_observation_id`/`next_observation_id` navigation to the matching, identically-ordered set — so prev/next from a filtered table stays within that filtered list.
 */
export const visionScannersObservationsRetrieve = async (
    projectId: string,
    scannerId: string,
    id: string,
    params?: VisionScannersObservationsRetrieveParams,
    options?: RequestInit
): Promise<ReplayObservationApi> => {
    return apiMutator<ReplayObservationApi>(
        getVisionScannersObservationsRetrieveUrl(projectId, scannerId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisionScannersObservationsCreateTaskCreateUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/create_task/`
}

/**
 * Create a PostHog Task from this observation's finding so it can be triaged and fixed. Title and description are derived from the scanner and its result. Record-only: this does not start the coding agent. Idempotent per observation: once a task exists, repeat calls return its id with a 200 instead of creating a duplicate.
 */
export const visionScannersObservationsCreateTaskCreate = async (
    projectId: string,
    scannerId: string,
    id: string,
    options?: RequestInit
): Promise<CreateTaskFromObservationResponseApi> => {
    return apiMutator<CreateTaskFromObservationResponseApi>(
        getVisionScannersObservationsCreateTaskCreateUrl(projectId, scannerId, id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getVisionScannersObservationsFeedDismissalCreateUrl = (
    projectId: string,
    scannerId: string,
    id: string
) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/feed_dismissal/`
}

/**
 * Mark this observation not useful for the calling user, with an optional reason. The Highlights feed stops showing it to that user. Sending it again replaces the reason.
 */
export const visionScannersObservationsFeedDismissalCreate = async (
    projectId: string,
    scannerId: string,
    id: string,
    observationFeedDismissalApi?: ObservationFeedDismissalApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionScannersObservationsFeedDismissalCreateUrl(projectId, scannerId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(observationFeedDismissalApi),
    })
}

export const getVisionScannersObservationsFeedDismissalDestroyUrl = (
    projectId: string,
    scannerId: string,
    id: string
) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/feed_dismissal/`
}

/**
 * Undo the calling user's not-useful mark, so the Highlights feed can show the observation again.
 */
export const visionScannersObservationsFeedDismissalDestroy = async (
    projectId: string,
    scannerId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionScannersObservationsFeedDismissalDestroyUrl(projectId, scannerId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getVisionScannersObservationsLabelCreateUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/label/`
}

/**
 * Set or update the observation's shared label: whether the scanner scored the session correctly, plus optional feedback on what it got wrong. One label per observation, shared across the team; these labels feed prompt improvement. Requires editor access to the scanner.
 */
export const visionScannersObservationsLabelCreate = async (
    projectId: string,
    scannerId: string,
    id: string,
    replayObservationLabelApi: ReplayObservationLabelApi,
    options?: RequestInit
): Promise<ReplayObservationLabelApi> => {
    return apiMutator<ReplayObservationLabelApi>(
        getVisionScannersObservationsLabelCreateUrl(projectId, scannerId, id),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(replayObservationLabelApi),
        }
    )
}

export const getVisionScannersObservationsLabelDestroyUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/label/`
}

/**
 * Remove the observation's shared label. Requires editor access to the scanner.
 */
export const visionScannersObservationsLabelDestroy = async (
    projectId: string,
    scannerId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionScannersObservationsLabelDestroyUrl(projectId, scannerId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getVisionScannersObservationsRetryCreateUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/retry/`
}

/**
 * Delete a failed or ineligible observation and re-run its scanner on the same recording. Returns 202 with the workflow handle.
 */
export const visionScannersObservationsRetryCreate = async (
    projectId: string,
    scannerId: string,
    id: string,
    options?: RequestInit
): Promise<RetryResponseApi> => {
    return apiMutator<RetryResponseApi>(getVisionScannersObservationsRetryCreateUrl(projectId, scannerId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisionScannersObservationsSignalReportsListUrl = (
    projectId: string,
    scannerId: string,
    id: string,
    params?: VisionScannersObservationsSignalReportsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/signal_reports/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/signal_reports/`
}

/**
 * The inbox reports this observation's emitted signals were grouped into, newest first.
 */
export const visionScannersObservationsSignalReportsList = async (
    projectId: string,
    scannerId: string,
    id: string,
    params?: VisionScannersObservationsSignalReportsListParams,
    options?: RequestInit
): Promise<ObservationSignalReportApi[]> => {
    return apiMutator<ObservationSignalReportApi[]>(
        getVisionScannersObservationsSignalReportsListUrl(projectId, scannerId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisionScannersObservationsThumbnailRetrieveUrl = (
    projectId: string,
    scannerId: string,
    id: string,
    params?: VisionScannersObservationsThumbnailRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/thumbnail/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/thumbnail/`
}

/**
 * Redirect to the frame that illustrates this observation, so a caller with only the observation id can show it.
 */
export const visionScannersObservationsThumbnailRetrieve = async (
    projectId: string,
    scannerId: string,
    id: string,
    params?: VisionScannersObservationsThumbnailRetrieveParams,
    options?: RequestInit
): Promise<unknown> => {
    return apiMutator<unknown>(getVisionScannersObservationsThumbnailRetrieveUrl(projectId, scannerId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersObservationsViewedCreateUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/${id}/viewed/`
}

/**
 * Record that the calling user opened this observation. Idempotent.
 */
export const visionScannersObservationsViewedCreate = async (
    projectId: string,
    scannerId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionScannersObservationsViewedCreateUrl(projectId, scannerId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisionScannersObservationsStatsRetrieveUrl = (
    projectId: string,
    scannerId: string,
    params?: VisionScannersObservationsStatsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/stats/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/${scannerId}/observations/stats/`
}

/**
 * Aggregate counts and per-scanner-type distributions over the filtered observation set. Same filters as the list endpoint apply.
 */
export const visionScannersObservationsStatsRetrieve = async (
    projectId: string,
    scannerId: string,
    params?: VisionScannersObservationsStatsRetrieveParams,
    options?: RequestInit
): Promise<ObservationStatsApi> => {
    return apiMutator<ObservationStatsApi>(
        getVisionScannersObservationsStatsRetrieveUrl(projectId, scannerId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisionScannersScoutReportsListUrl = (projectId: string, scannerId: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/scout_reports/`
}

/**
 * Reports filed by this scanner's scouts, newest first.
 */
export const visionScannersScoutReportsList = async (
    projectId: string,
    scannerId: string,
    options?: RequestInit
): Promise<ScoutReportApi[]> => {
    return apiMutator<ScoutReportApi[]>(getVisionScannersScoutReportsListUrl(projectId, scannerId), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersScoutReportsRetrieveUrl = (projectId: string, scannerId: string, id: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/scout_reports/${id}/`
}

/**
 * One report filed by this scanner's scouts.
 */
export const visionScannersScoutReportsRetrieve = async (
    projectId: string,
    scannerId: string,
    id: string,
    options?: RequestInit
): Promise<ScoutReportApi> => {
    return apiMutator<ScoutReportApi>(getVisionScannersScoutReportsRetrieveUrl(projectId, scannerId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersScoutsCreateUrl = (projectId: string, scannerId: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/scouts/`
}

/**
 * Create a scout that watches this scanner, recorded as belonging to it.
 */
export const visionScannersScoutsCreate = async (
    projectId: string,
    scannerId: string,
    scannerScoutCreateApi: ScannerScoutCreateApi,
    options?: RequestInit
): Promise<ScannerScoutCreateResponseApi> => {
    return apiMutator<ScannerScoutCreateResponseApi>(getVisionScannersScoutsCreateUrl(projectId, scannerId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(scannerScoutCreateApi),
    })
}

export const getVisionScannersScoutsTemplatesListUrl = (projectId: string, scannerId: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/scouts/templates/`
}

/**
 * The scout templates this scanner offers, rendered for it, in the order the picker shows them.
 */
export const visionScannersScoutsTemplatesList = async (
    projectId: string,
    scannerId: string,
    options?: RequestInit
): Promise<ScannerScoutTemplateApi[]> => {
    return apiMutator<ScannerScoutTemplateApi[]>(getVisionScannersScoutsTemplatesListUrl(projectId, scannerId), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersVariantsListUrl = (projectId: string, scannerId: string) => {
    return `/api/projects/${projectId}/vision/scanners/${scannerId}/variants/`
}

/**
 * Per-variant readout for a scanner that watches an experiment: observation counts, distinct people, median session length, sampling rate and latest observations per variant, read live, plus the digests and differences of the scanner's variant analysis scout.
 */
export const visionScannersVariantsList = async (
    projectId: string,
    scannerId: string,
    options?: RequestInit
): Promise<ExperimentVariantsReadoutApi> => {
    return apiMutator<ExperimentVariantsReadoutApi>(getVisionScannersVariantsListUrl(projectId, scannerId), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersCreatorsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/scanners/creators/`
}

/**
 * Distinct creators across the team's scanners — feeds the `Created by` filter dropdown.
 */
export const visionScannersCreatorsRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<ScannerCreatorsResponseApi> => {
    return apiMutator<ScannerCreatorsResponseApi>(getVisionScannersCreatorsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersDraftCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/scanners/draft/`
}

/**
 * Draft a full scanner configuration from a natural-language goal and a monthly credit budget.
 */
export const visionScannersDraftCreate = async (
    projectId: string,
    draftScannerRequestApi: DraftScannerRequestApi,
    options?: RequestInit
): Promise<DraftScannerResponseApi> => {
    return apiMutator<DraftScannerResponseApi>(getVisionScannersDraftCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(draftScannerRequestApi),
    })
}

export const getVisionScannersEstimateCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/scanners/estimate/`
}

/**
 * Estimate the observation volume a proposed scanner would generate, for the pre-save cost preview.
 */
export const visionScannersEstimateCreate = async (
    projectId: string,
    estimateRequestApi?: EstimateRequestApi,
    options?: RequestInit
): Promise<EstimateResponseApi> => {
    return apiMutator<EstimateResponseApi>(getVisionScannersEstimateCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(estimateRequestApi),
    })
}

export const getVisionScannersHighlightFeedRetrieveUrl = (
    projectId: string,
    params?: VisionScannersHighlightFeedRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/scanners/highlight_feed/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/scanners/highlight_feed/`
}

/**
 * Succeeded observations in the window worth watching, ranked for the Highlights tab.
 */
export const visionScannersHighlightFeedRetrieve = async (
    projectId: string,
    params?: VisionScannersHighlightFeedRetrieveParams,
    options?: RequestInit
): Promise<HighlightFeedResponseApi> => {
    return apiMutator<HighlightFeedResponseApi>(getVisionScannersHighlightFeedRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionScannersHighlightFeedImpressionsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/scanners/highlight_feed_impressions/`
}

/**
 * Record that the calling user saw these cards in the Highlights feed, so the feed ranks them lower next time.
 */
export const visionScannersHighlightFeedImpressionsCreate = async (
    projectId: string,
    highlightFeedImpressionsApi: HighlightFeedImpressionsApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisionScannersHighlightFeedImpressionsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(highlightFeedImpressionsApi),
    })
}

export const getVisionScannersInlineScanCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/scanners/inline_scan/`
}

/**
 * Scan named sessions against a prompt without saving a scanner first, for one-off questions.
 *
 * The config resolves to a scanner minted on first use, so asking the same question twice reuses
 * the observations it already has, while a different question about the same session gets its own.
 *
 * With `scanner_type` set to `summarizer`, this is how you get PostHog's own AI summary for a
 * recording ID. It resolves to the Summarize button's own scanner only when the prompt and
 * `scanner_config` match what the button sends, since the config is what the key fingerprints.
 */
export const visionScannersInlineScanCreate = async (
    projectId: string,
    inlineScanRequestApi: InlineScanRequestApi,
    options?: RequestInit
): Promise<InlineScanResponseApi> => {
    return apiMutator<InlineScanResponseApi>(getVisionScannersInlineScanCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(inlineScanRequestApi),
    })
}

export const getVisionScannersStatsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/vision/scanners/stats/`
}

/**
 * Team-wide scanner counts — independent of list filters, so the overview stays stable.
 */
export const visionScannersStatsRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<ScannerStatsResponseApi> => {
    return apiMutator<ScannerStatsResponseApi>(getVisionScannersStatsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getVisionThemesListUrl = (projectId: string, params?: VisionThemesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/themes/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/themes/`
}

/**
 * Recurring kinds of issue in replay observations, each a broad cluster of one scanner's issue observations with a short model-written name. Use it to see what comes up often and what is growing.
 */
export const visionThemesList = async (
    projectId: string,
    params?: VisionThemesListParams,
    options?: RequestInit
): Promise<ClusterListApi> => {
    return apiMutator<ClusterListApi>(getVisionThemesListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisionThemesRetrieveUrl = (projectId: string, id: string, params?: VisionThemesRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/vision/themes/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/vision/themes/${id}/`
}

/**
 * One search theme's counts and examples over the window.
 */
export const visionThemesRetrieve = async (
    projectId: string,
    id: string,
    params?: VisionThemesRetrieveParams,
    options?: RequestInit
): Promise<ClusterApi> => {
    return apiMutator<ClusterApi>(getVisionThemesRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}
